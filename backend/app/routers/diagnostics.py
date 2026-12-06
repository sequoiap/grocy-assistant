"""What the app saw of its own slow or failed requests (see frontend/src/lib/diagnostics.ts).

The server's own logs can only say how long it took to answer. When a phone waits
half a minute for an answer the server sent in 20 ms, only the phone knows where
the time went. Its reports are logged here, next to the "Slow request" lines, and
not stored anywhere.
"""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..db import get_db
from ..security import SESSION_COOKIE
from ..services.accounts import session_user

router = APIRouter(prefix="/api", tags=["diagnostics"])
log = logging.getLogger("app.timing")


class ResourceTiming(BaseModel):
    protocol: str | None = Field(default=None, max_length=20)
    reused_connection: bool
    dns_ms: int = Field(ge=0)
    connect_ms: int = Field(ge=0)
    before_request_ms: int = Field(ge=0)
    wait_ms: int = Field(ge=0)
    download_ms: int = Field(ge=0)


class AttemptReport(BaseModel):
    method: str = Field(max_length=10)
    path: str = Field(max_length=300)
    attempt: int = Field(ge=1, le=10)
    outcome: Literal["answered", "timeout", "network"]
    status: int | None = None
    ms: int = Field(ge=0)
    started_at: str = Field(max_length=40)
    since_visible_ms: int | None = None
    timing: ResourceTiming | None = None


class ClientTiming(BaseModel):
    reports: list[AttemptReport] = Field(max_length=50)


def _clean(text: str) -> str:
    """One log line per report, whatever the phone sent."""
    return "".join(c if c.isprintable() else "?" for c in text)


def describe(r: AttemptReport) -> str:
    what = {
        "answered": f"answered {r.status}",
        "timeout": "gave up waiting (timeout)",
        "network": "failed: no answer",
    }[r.outcome]
    parts = [
        f"{_clean(r.method)} {_clean(r.path)} try {r.attempt} took {r.ms / 1000:.1f}s, {what}",
        f"started {_clean(r.started_at)}",
    ]
    if r.since_visible_ms is not None:
        parts.append(f"{r.since_visible_ms / 1000:.1f}s after the app came to the front")
    t = r.timing
    if t is None:
        parts.append("no browser timing")
    else:
        parts.append(
            f"{_clean(t.protocol or '?')}, "
            + ("reused connection" if t.reused_connection else f"new connection {t.connect_ms}ms")
            + (f", DNS {t.dns_ms}ms" if t.dns_ms else "")
            + f", before sending {t.before_request_ms}ms"
            + f", waiting for first byte {t.wait_ms}ms"
            + f", download {t.download_ms}ms"
        )
    return "; ".join(parts)


@router.post("/client-timing", status_code=204, include_in_schema=False)
def client_timing(body: ClientTiming, request: Request, db: Session = Depends(get_db)):
    user = session_user(db, request.cookies.get(SESSION_COOKIE))
    if user is None:
        return Response(status_code=204)  # only signed-in people's reports are logged
    for report in body.reports:
        log.warning("Phone (%s): %s", user.username, describe(report))
    return Response(status_code=204)
