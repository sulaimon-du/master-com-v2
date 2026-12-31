"""A guest's request kept while they sign in (R-041).

The browser holds a random key in a cookie; the table holds only its hash, so a copy of the
database opens nobody's draft. A draft is checked like a request before it is kept, never holds an
address, and is not linked to an account. It is deleted when the request is published, on
sign-out, or by the worker once it is a day old. Callers commit.
"""

from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.security import hash_token, new_token
from app.core.time import utcnow
from app.models import RequestDraft
from app.schemas.requests import RequestInput
from app.services import rate_limit, requests

KEPT = timedelta(hours=24)
RESUME = "/requests/new?draft=1"  # where the sign-in returns to
# Phones of one mobile operator may share an address, so this is loose: it only keeps one sender
# from filling the table.
IP_DAILY_LIMIT = 50


def save(db: Session, data: RequestInput, *, ip: str, old: str | None = None) -> str:
    """Check and keep the draft; return its key. `old` is the browser's earlier key: that draft
    is replaced. Raises RequestError like publishing does; the caller rolls back."""
    requests.check_input(db, data)
    if not rate_limit.allow(
        db, "request_draft_ip", ip, limit=IP_DAILY_LIMIT, window=timedelta(days=1)
    ):
        raise requests.RequestError("rate_limited_ip")
    discard(db, old)
    raw = new_token()
    db.add(
        RequestDraft(
            token_hash=hash_token(raw),
            data=data.model_dump(mode="json", exclude={"address"}),
            expires_at=utcnow() + KEPT,
        )
    )
    db.flush()
    return raw


def load(db: Session, raw: str | None) -> RequestInput | None:
    if not raw:
        return None
    data = db.scalar(
        select(RequestDraft.data).where(
            RequestDraft.token_hash == hash_token(raw), RequestDraft.expires_at > utcnow()
        )
    )
    try:
        return RequestInput.model_validate(data) if data is not None else None
    except ValidationError:  # kept by another version of the site
        return None


def discard(db: Session, raw: str | None) -> None:
    if raw:
        db.execute(delete(RequestDraft).where(RequestDraft.token_hash == hash_token(raw)))
