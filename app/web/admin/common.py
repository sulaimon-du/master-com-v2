"""Helpers shared by the admin panel screens (`deps.panel_router()` routers)."""

from typing import Annotated

from fastapi import Path, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.services import cache
from app.services.moderation import ModerationError

# Ids from a URL: a bigger number than a bigint can never be a row.
RowId = Annotated[int, Path(ge=1, le=2**63 - 1)]
Page = Annotated[int, Query(ge=1, le=10_000)]

# Banners after a full-page action (anything else in `?done=` is ignored).
DONE_CODES = frozenset({"blocked", "unblocked", "hidden", "unhidden", "resolved", "dismissed"})

STATUS = {"not_found": 404, "stale": 409, "protected": 409, "no_owner": 409, "bad_input": 422}


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def error_key(exc: ModerationError) -> str:
    return f"admin.error_{exc.code}"


def error_status(exc: ModerationError) -> int:
    return STATUS[exc.code]


def done_code(value: str | None) -> str | None:
    return value if value in DONE_CODES else None


def see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def commit(db: Session) -> None:
    """Commit a moderation change and drop the in-process cache (sitemap, SEO and home counts),
    so a hidden profile or a blocked master is gone from them at once (Review Focus 3). The
    site runs one process (deploy/entrypoint.sh); another process would catch up within the
    cache TTL (10 min)."""
    db.commit()
    cache.clear()
