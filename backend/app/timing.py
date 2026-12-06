"""Logs that show where a slow server spends its time.

On a small home server the app can be slow to answer, and a phone or a reverse
proxy that gives up waiting reports that as "can't reach the server". These two
logs tell the cases apart: one request that is slow by itself, or every request
held up because something blocked the event loop that answers them all.
"""

import asyncio
import logging
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("app.timing")

# How long the event loop may go without getting to its next turn before that's
# logged. Normal work between two turns takes milliseconds.
LOOP_STALL_SECONDS = 0.5
_TICK = 0.25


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

        async def send_and_note(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
        finally:
            took = time.monotonic() - started
            if took >= self.threshold and scope["path"].startswith("/api/"):
                log.warning(
                    "Slow request: %s %s took %.1fs (%s)",
                    scope["method"],
                    scope["path"],
                    took,
                    status or "no answer",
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
