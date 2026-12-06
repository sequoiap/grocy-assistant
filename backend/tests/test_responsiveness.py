"""A slow Grocy (or a slow server) mustn't hold up people's scans and edits."""

import asyncio
import threading
import time

import httpx
import pytest

from app.grocy import client as grocy_client

from .conftest import GROCY
from .test_api_flow import MILK, stock_walmart_products

API = f"{GROCY}/api"
PRODUCTS = "/api/objects/products"


def cache_ages():
    """The copy in memory is now older than GA_GROCY_CACHE_SECONDS."""
    grocy_client._cache[API].fetched_at = float("-inf")


class SlowGrocy:
    """Holds Grocy's product list until released, like a Grocy on a busy little box."""

    def __init__(self, client, grocy):
        self.release = threading.Event()
        self.waiting = threading.Event()

        async def handler(request):
            if request.url.path.endswith("/objects/products"):
                self.waiting.set()
                await asyncio.to_thread(self.release.wait, 10)
            return grocy.handler(request)

        client.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))


def eventually(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("never happened")


def cereal_names(client):
    hits = client.get("/api/grocy/products", params={"q": "cereal"}).json()
    return [h["name"] for h in hits if "Cereal" in h["name"]]


@pytest.fixture
def trip_id(authed, grocy):
    stock_walmart_products(grocy)
    return authed.post("/api/trips", json={}).json()["id"]


def test_an_old_copy_is_answered_with_at_once_and_refreshed_behind_the_scenes(
    authed, grocy, trip_id
):
    grocy.add_product("Brand New Cereal")
    cache_ages()
    slow = SlowGrocy(authed, grocy)

    started = time.monotonic()
    scan = authed.post(f"/api/trips/{trip_id}/scan", json={"barcode": MILK})
    trip = authed.get(f"/api/trips/{trip_id}")
    names = cereal_names(authed)
    assert time.monotonic() - started < 2
    assert scan.status_code == 200 and trip.status_code == 200
    assert names == []  # still the old copy
    assert slow.waiting.is_set()

    slow.release.set()
    eventually(lambda: cereal_names(authed) == ["Brand New Cereal"])


def test_devices_asking_together_share_one_refresh(authed, grocy, trip_id):
    grocy.add_product("Brand New Cereal")  # or the refresh finds nothing to fetch
    cache_ages()
    slow = SlowGrocy(authed, grocy)
    before = grocy.count("GET", PRODUCTS)
    for _ in range(5):
        assert authed.get(f"/api/trips/{trip_id}").status_code == 200
    slow.release.set()
    eventually(lambda: grocy_client._cache[API].fetched_at > float("-inf"))
    assert grocy.count("GET", PRODUCTS) == before + 1


def test_after_changing_grocy_the_next_answer_waits_for_the_fresh_copy(authed, grocy):
    store = authed.post("/api/grocy/stores", json={"name": "Aldi"})
    assert store.status_code in (200, 201)
    names = [s["name"] for s in authed.get("/api/grocy/meta").json()["stores"]]
    assert "Aldi" in names


def test_an_old_copy_is_only_downloaded_again_when_grocy_changed(authed, grocy, trip_id):
    before = grocy.count("GET", PRODUCTS)
    cache_ages()
    authed.get(f"/api/trips/{trip_id}")
    eventually(lambda: grocy_client._cache[API].fetched_at > float("-inf"))
    assert grocy.count("GET", PRODUCTS) == before  # Grocy said nothing changed

    grocy.add_product("Brand New Cereal")
    cache_ages()
    authed.get(f"/api/trips/{trip_id}")
    eventually(lambda: cereal_names(authed) == ["Brand New Cereal"])
    assert grocy.count("GET", PRODUCTS) == before + 1


def test_a_grocy_that_cant_say_when_it_changed_is_downloaded_again(authed, grocy, trip_id):
    grocy.no_changed_time = True
    before = grocy.count("GET", PRODUCTS)
    asked = grocy.count("GET", "/api/system/db-changed-time")
    for _ in range(2):
        cache_ages()
        authed.get(f"/api/trips/{trip_id}")
        eventually(lambda: grocy_client._cache[API].fetched_at > float("-inf"))
    assert grocy.count("GET", PRODUCTS) == before + 2
    # Asked once more, found missing, and not asked again.
    assert grocy.count("GET", "/api/system/db-changed-time") == asked + 1


def test_a_copy_the_app_outdated_itself_is_always_downloaded_again(authed, grocy):
    before = grocy.count("GET", PRODUCTS)
    grocy_client.invalidate_cache(API)  # as after the app created something in Grocy
    authed.get("/api/grocy/meta")
    assert grocy.count("GET", PRODUCTS) == before + 1


def test_slow_requests_are_logged(caplog):
    from app import timing

    async def slow_app(scope, receive, send):
        await asyncio.sleep(0.05)
        if scope["path"] == "/api/trips/2/submit":
            timing.note_grocy_call(0.75)
            timing.note_grocy_call(0.5)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def call(path):
        scope = {"type": "http", "method": "GET", "path": path}
        await timing.SlowRequestLog(slow_app, threshold=0.01)(scope, None, _discard)

    with caplog.at_level("WARNING", logger="app.timing"):
        asyncio.run(call("/api/trips/1"))
        asyncio.run(call("/assets/app.js"))  # only the API is of interest
        asyncio.run(call("/api/trips/2/submit"))
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2
    assert messages[0].startswith("Slow request: GET /api/trips/1 took ")
    assert messages[0].endswith("s (200)")
    # How much of it was spent waiting on Grocy.
    assert messages[1].endswith("s (200); 2 Grocy requests took 1.2s")


async def _discard(message):
    pass


# --- changes sent again after a lost answer ---------------------------------------


def test_a_scan_sent_again_with_the_same_key_counts_once(authed, grocy, trip_id):
    key = {"Idempotency-Key": "scan-1"}
    first = authed.post(f"/api/trips/{trip_id}/scan", json={"barcode": MILK}, headers=key)
    again = authed.post(f"/api/trips/{trip_id}/scan", json={"barcode": MILK}, headers=key)
    assert again.status_code == first.status_code == 200
    assert again.json() == first.json()
    items = authed.get(f"/api/trips/{trip_id}").json()["items"]
    assert [i["scan_count"] for i in items] == [1]

    other = {"Idempotency-Key": "scan-2"}
    authed.post(f"/api/trips/{trip_id}/scan", json={"barcode": MILK}, headers=other)
    items = authed.get(f"/api/trips/{trip_id}").json()["items"]
    assert [i["scan_count"] for i in items] == [2]


def test_an_answer_is_only_replayed_to_the_session_that_made_the_change(client, grocy):
    from .conftest import ALEX, SAM, another_device, sign_in

    stock_walmart_products(grocy)
    sam = another_device(client)
    sign_in(client, ALEX)
    sign_in(sam, SAM)
    trip_id = client.post("/api/trips", json={}).json()["id"]
    key = {"Idempotency-Key": "same-key"}
    client.post(f"/api/trips/{trip_id}/scan", json={"barcode": MILK}, headers=key)
    sam.post(f"/api/trips/{trip_id}/scan", json={"barcode": MILK}, headers=key)
    items = client.get(f"/api/trips/{trip_id}").json()["items"]
    assert [i["scan_count"] for i in items] == [2]


def test_a_retry_arriving_while_the_first_is_still_running_waits_for_it():
    from app.idempotency import Idempotency

    calls = 0
    release = asyncio.Event()

    async def slow_app(scope, receive, send):
        nonlocal calls
        calls += 1
        await release.wait()
        await send({"type": "http.response.start", "status": 201, "headers": []})
        await send({"type": "http.response.body", "body": f"call {calls}".encode()})

    def request():
        return {
            "type": "http",
            "method": "POST",
            "path": "/api/trips/1/items",
            "headers": [(b"idempotency-key", b"k"), (b"cookie", b"ga_session=abc")],
        }

    async def run():
        app = Idempotency(slow_app)
        answers: list[list] = [[], []]

        async def ask(i):
            async def send(message):
                answers[i].append(message)

            await app(request(), None, send)

        first = asyncio.create_task(ask(0))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(ask(1))
        await asyncio.sleep(0.01)
        release.set()
        await asyncio.gather(first, second)
        return answers

    first, second = asyncio.run(run())
    assert calls == 1
    assert first == second
    assert first[1]["body"] == b"call 1"


def test_grocys_data_is_fetched_as_the_server_starts(authed, grocy, monkeypatch):
    """After a restart, the first person to open the app doesn't wait for it."""
    from fastapi.testclient import TestClient

    from app import main

    grocy_client.reset_cache()  # as a restart would
    before = grocy.count("GET", PRODUCTS)
    monkeypatch.setattr(
        main,
        "shared_http_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(grocy.handler)),
    )
    with TestClient(main.create_app()):
        eventually(lambda: API in grocy_client._cache)
    assert grocy.count("GET", PRODUCTS) == before + 1


def test_grocys_version_isnt_asked_for_on_every_page_load(authed, grocy):
    for _ in range(3):
        assert authed.get("/api/grocy/meta").json()["grocy_version"] == "4.7.1"
    assert grocy.count("GET", "/api/system/info") == 1


# --- what the phone saw ------------------------------------------------------------


REPORT = {
    "method": "GET",
    "path": "/trips/6",
    "attempt": 1,
    "outcome": "answered",
    "status": 200,
    "ms": 32100,
    "started_at": "2026-12-06T19:17:57.400Z",
    "since_visible_ms": 4200,
    "timing": {
        "protocol": "h2",
        "reused_connection": True,
        "dns_ms": 0,
        "connect_ms": 0,
        "before_request_ms": 3,
        "wait_ms": 32050,
        "download_ms": 40,
    },
}


def test_the_phones_slow_requests_are_logged(authed, caplog):
    timeout = {**REPORT, "attempt": 2, "outcome": "timeout", "status": None, "timing": None}
    with caplog.at_level("WARNING", logger="app.timing"):
        r = authed.post("/api/client-timing", json={"reports": [REPORT, timeout]})
    assert r.status_code == 204
    lines = [rec.getMessage() for rec in caplog.records if rec.getMessage().startswith("Phone")]
    assert lines == [
        "Phone (alex): GET /trips/6 try 1 took 32.1s, answered 200; started"
        " 2026-12-06T19:17:57.400Z; 4.2s after the app came to the front; h2, reused connection,"
        " before sending 3ms, waiting for first byte 32050ms, download 40ms",
        "Phone (alex): GET /trips/6 try 2 took 32.1s, gave up waiting (timeout); started"
        " 2026-12-06T19:17:57.400Z; 4.2s after the app came to the front; no browser timing",
    ]


def test_reports_from_someone_not_signed_in_are_ignored(client, caplog):
    with caplog.at_level("WARNING", logger="app.timing"):
        r = client.post("/api/client-timing", json={"reports": [REPORT]})
    assert r.status_code == 204
    assert not [rec for rec in caplog.records if rec.getMessage().startswith("Phone")]


def test_a_report_cant_add_lines_to_the_log(authed, caplog):
    sneaky = {**REPORT, "path": "/trips/6\nFAKE: everything is fine"}
    with caplog.at_level("WARNING", logger="app.timing"):
        authed.post("/api/client-timing", json={"reports": [sneaky]})
    [line] = [rec.getMessage() for rec in caplog.records if rec.getMessage().startswith("Phone")]
    assert "\n" not in line
