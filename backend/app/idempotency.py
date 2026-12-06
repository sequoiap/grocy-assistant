"""Changes that are safe to send twice.

When a change takes a while (a slow server, a phone on a weak signal), the answer
can be lost on the way back even though the change was made: the browser, a
reverse proxy or the phone's network gives up first. The app then sends it again
with the same ``Idempotency-Key`` header. If the first one is still running, the
second waits for it; if it has finished, its answer is replayed. Either way the
change is made only once: a scan counted once, an item added once.
"""

import asyncio
import time
from dataclasses import dataclass, field

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .security import SESSION_COOKIE

HEADER = b"idempotency-key"
# Long enough to cover a phone that retries after a minute in a dead spot.
KEEP_SECONDS = 600.0
_CHANGES = {"POST", "PUT", "PATCH", "DELETE"}


@dataclass
class _Entry:
    expires: float
    done: asyncio.Event = field(default_factory=asyncio.Event)
    messages: list[Message] | None = None


class Idempotency:
    def __init__(self, app: ASGIApp):
        self.app = app
        self._seen: dict[tuple, _Entry] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        key = self._key(scope)
        if key is None:
            await self.app(scope, receive, send)
            return

        while (entry := self._seen.get(key)) is not None:
            await entry.done.wait()
            if entry.messages is not None:
                for message in entry.messages:
                    await send(message)
                return
            # The first attempt crashed without an answer: this one gets a go.
            if self._seen.get(key) is entry:
                del self._seen[key]

        self._prune()
        entry = _Entry(expires=time.monotonic() + KEEP_SECONDS)
        self._seen[key] = entry
        recorded: list[Message] = []
        gone = False

        async def send_and_record(message: Message) -> None:
            nonlocal gone
            recorded.append(message)
            if gone:
                return
            try:
                await send(message)
            except OSError:
                # Whoever asked has gone away; finish anyway, for their retry.
                gone = True

        try:
            await self.app(scope, receive, send_and_record)
            if any(m["type"] == "http.response.start" for m in recorded):
                entry.messages = recorded
        finally:
            if entry.messages is None and self._seen.get(key) is entry:
                del self._seen[key]
            entry.done.set()

    @staticmethod
    def _key(scope: Scope) -> tuple | None:
        if scope["type"] != "http" or scope["method"] not in _CHANGES:
            return None
        path: str = scope["path"]
        if not path.startswith("/api/") or path.startswith("/api/auth/"):
            return None  # signing in and out is never replayed
        value = None
        cookie = b""
        for name, header in scope["headers"]:
            if name == HEADER:
                value = header
            elif name == b"cookie":
                cookie = header
        if not value or len(value) > 100:
            return None
        # Only ever replayed to the same browser session that made the change.
        session = _cookie(cookie.decode("latin-1"), SESSION_COOKIE)
        return (session, value, scope["method"], path)

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [k for k, e in self._seen.items() if e.expires < now and e.done.is_set()]:
            del self._seen[key]


def _cookie(header: str, name: str) -> str:
    for part in header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""
