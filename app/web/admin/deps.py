"""Who may see the admin panel: an admin with a live admin session. Everyone else gets 404."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.config import get_settings
from app.core.db import DbSession
from app.models.user import User
from app.services import admin_auth, auth
from app.web.cookies import ADMIN, cookie_name


def not_found() -> HTTPException:
    """The same 404 as any unknown site path: the admin area is never revealed."""
    return HTTPException(status_code=404)


def require_admin(request: Request, db: DbSession) -> User:
    """The admin of this request. A site session alone, a guest, a revoked or blocked admin and
    an expired admin session all raise 404 (an expired or dead session row is deleted)."""
    raw = request.cookies.get(cookie_name(ADMIN, get_settings()))
    user = auth.user_for_session(db, raw, kind="admin")
    if not admin_auth.may_be_admin(user):
        if user is not None:
            # Admin rights or Telegram gone since sign-in: this session is over.
            auth.end_session(db, raw, kind="admin")
        # Commit before raising (an exception rolls the request back): an expired, idle or
        # blocked admin's session row is deleted, never left behind for a replay.
        db.commit()
        raise not_found()
    assert user is not None  # noqa: S101  (may_be_admin)
    request.state.admin_panel = True  # `main.http_error`: the panel's own 404 from here on
    return user


Admin = Annotated[User, Depends(require_admin)]


def panel_router() -> APIRouter:
    """A router for admin pages under /admin (route paths are relative to it).

    `require_admin` runs first on every route: router-level dependencies come before the
    route's own, CSRF included, so a guest's POST is 404. Routes still take `Admin` to get the
    user; FastAPI caches the dependency, so it runs once per request.
    """
    return APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
