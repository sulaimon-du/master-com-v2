"""«Это я» on an unclaimed imported profile (spec Part 1; `app.services.claims` has the rules).

- `GET /m/{slug}/claim` — signed-in only (a guest goes to sign-in and back). Explains the rule,
  sends a user without a verified phone to the Telegram bot first, shows a pending claim, and
  after the transfer "Профиль ваш. Здесь вам звонили N раз" with a link to the editor.
- `POST /m/{slug}/claim` (CSRF) — files the claim; the page shows the outcome (PRG).
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import DbSession
from app.models import MasterProfile
from app.models.user import User
from app.services import auth, claims, masters
from app.services.claims import ClaimCode, ClaimError
from app.services.storage import StorageError, get_storage
from app.web._common import not_found_page, see_other, signin_redirect
from app.web.auth import _attach_session
from app.web.cookies import SESSION, cookie_name
from app.web.csrf import CSRFProtected
from app.web.deps import current_user
from app.web.render import render

log = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]

# The page names a person: never in search.
NOINDEX = "noindex, nofollow"
STATUS: dict[ClaimCode, int] = {
    "not_found": 404,
    "claimed": 409,
    "hidden": 409,
    "inactive": 403,
    "stale": 409,
    "has_profile": 409,
    "no_profile": 409,
    "rate_limited": 429,
    "bad_input": 422,
    "removal_pending": 409,
    "phone_unverified": 409,
    "no_secret": 503,
}


def _own_claimed(db: Session, user: User, slug: str) -> MasterProfile | None:
    """The imported profile this user now owns, for the "Профиль ваш" page."""
    master = db.scalar(select(MasterProfile).where(MasterProfile.slug == slug))
    if master is None or master.origin != "import" or master.user_id != user.id:
        return None
    return master


def _page(
    request: Request,
    db: Session,
    user: User,
    slug: str,
    *,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    owned = _own_claimed(db, user, slug)
    master = owned or claims.claimable_profile(db, slug)
    if master is None and error is not None:
        return _error_page(request, db, user, slug, error=error, status=status)
    if master is None:
        return not_found_page(request, user)
    if owned is not None:
        state = "approved"
    elif claims.pending_claim(db, user, master.id) is not None:
        state = "pending"
    elif claims.verified_phone(user) is None:
        state = "need_phone"
    else:
        state = "ready"
    response = render(
        request,
        "pages/claim.html",
        user=user,
        status=status,
        slug=master.slug,
        name=master.display_name,
        state=state,
        call_count=master.call_count,
        error=error,
    )
    response.headers["X-Robots-Tag"] = NOINDEX
    return response


def _error_page(
    request: Request, db: Session, user: User, slug: str, *, error: str, status: int
) -> HTMLResponse:
    """A refused claim on a profile that is no longer claimable (taken meanwhile, hidden): the
    reason in words. Only for imported profiles; anything else stays a 404. The name is shown
    only while the profile is public, as on "Удалить мои данные"."""
    master = db.scalar(select(MasterProfile).where(MasterProfile.slug == slug))
    if master is None or master.origin != "import":
        return not_found_page(request, user)
    public = masters.public_master(db, slug, user) is not None
    response = render(
        request,
        "pages/claim.html",
        user=user,
        status=status,
        slug=master.slug,
        name=master.display_name if public else None,
        state="refused",
        call_count=0,
        error=error,
    )
    response.headers["X-Robots-Tag"] = NOINDEX
    return response


@router.get("/m/{slug}/claim", name="claim_page")
def claim_page(slug: str, request: Request, db: DbSession, user: CurrentUser) -> Response:
    if user is None:
        return signin_redirect(f"/m/{slug}/claim")
    return _page(request, db, user, slug)


def delete_files(keys: tuple[str, ...]) -> None:
    storage = get_storage()
    for key in keys:
        try:
            storage.delete(key)
        except (StorageError, OSError, ValueError):
            log.warning("could not delete a file of a deleted draft profile")


@router.post("/m/{slug}/claim", name="claim_submit", dependencies=[CSRFProtected])
def claim_submit(slug: str, request: Request, db: DbSession, user: CurrentUser) -> Response:
    if user is None:
        return signin_redirect(f"/m/{slug}/claim")
    master_id = db.scalar(select(MasterProfile.id).where(MasterProfile.slug == slug))
    if master_id is None:
        return not_found_page(request, user)
    try:
        outcome = claims.start(db, user, master_id)
        db.commit()
    except ClaimError as exc:
        db.rollback()
        if exc.code == "not_found":
            return not_found_page(request, user)
        return _page(
            request, db, user, slug, error=f"claim.err.{exc.code}", status=STATUS[exc.code]
        )
    delete_files(outcome.orphan_keys)
    response = see_other(f"/m/{outcome.slug}/claim")
    if outcome.transferred:
        # Becoming the owner of a profile is a privilege change: new session ID and CSRF
        # token, keeping the sign-in time (R-011; as when a master profile is created).
        settings = get_settings()
        raw = auth.open_session(
            db, user, replace=request.cookies.get(cookie_name(SESSION, settings)), signed_in=False
        )
        db.commit()
        _attach_session(response, raw, settings, user)
    return response
