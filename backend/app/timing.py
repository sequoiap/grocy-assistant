"""Logs that show where a slow server spends its time.

On a small home server the app can be slow to answer, and a phone or a reverse
proxy that gives up waiting reports that as "can't reach the server". These two
logs tell the cases apart: one request that is slow by itself, or every request
held up because something blocked the event loop that answers them all.
"""

import asyncio
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass

from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("app.timing")

# How long the event loop may go without getting to its next turn before that's
# logged. Normal work between two turns takes milliseconds.
LOOP_STALL_SECONDS = 0.5
_TICK = 0.25


@dataclass
class _GrocyCalls:
    count: int = 0
    seconds: float = 0.0


# The Grocy requests made on behalf of the request being answered.
_grocy_calls: ContextVar[_GrocyCalls | None] = ContextVar("grocy_calls", default=None)


def note_grocy_call(seconds: float) -> None:
    """Called for every request to Grocy, so a slow answer can say how much of its
    time went to Grocy."""
    calls = _grocy_calls.get()
    if calls is not None:
        calls.count += 1
        calls.seconds += seconds


class SlowRequestLog:
    """Logs every API request that took longer than `threshold` seconds to answer."""

    def __init__(self, app: ASGIApp, threshold: float):
        self.app = app
        self.threshold = threshold

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.threshold <= 0:
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        status = 0
        calls = _GrocyCalls()
        token = _grocy_calls.set(calls)

        async def send_and_note(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
        finally:
            _grocy_calls.reset(token)
            took = time.monotonic() - started
            if took >= self.threshold and scope["path"].startswith("/api/"):
                grocy = ""
                if calls.count:
                    grocy = f"; {calls.count} Grocy requests took {calls.seconds:.1f}s"
                log.warning(
                    "Slow request: %s %s took %.1fs (%s)%s",
                    scope["method"],
                    scope["path"],
                    took,
                    status or "no answer",
                    grocy,
                )


async def watch_event_loop() -> None:
    """Logs whenever the event loop was kept from answering anyone for a while:
    some code ran on it for too long instead of on a worker thread."""
    while True:
        before = time.monotonic()
        await asyncio.sleep(_TICK)
        late = time.monotonic() - before - _TICK
        if late >= LOOP_STALL_SECONDS:
            log.warning("The server was busy and answered nobody for %.1fs", late)
