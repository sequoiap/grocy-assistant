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


def test_slow_requests_are_logged(caplog):
    from app import timing

    async def slow_app(scope, receive, send):
        await asyncio.sleep(0.05)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def call(path):
        scope = {"type": "http", "method": "GET", "path": path}
        await timing.SlowRequestLog(slow_app, threshold=0.01)(scope, None, _discard)

    with caplog.at_level("WARNING", logger="app.timing"):
        asyncio.run(call("/api/trips/1"))
        asyncio.run(call("/assets/app.js"))  # only the API is of interest
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert messages[0].startswith("Slow request: GET /api/trips/1 took ")
    assert messages[0].endswith("s (200)")


async def _discard(message):
    pass
