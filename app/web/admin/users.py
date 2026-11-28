"""Users: search by email, phone or name; a detail page with block / unblock."""

from collections.abc import Callable
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Form, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.models.user import User
from app.schemas.admin import UserDetail
from app.services import moderation
from app.services.moderation import ModerationError
from app.web.admin.common import (
    Page,
    RowId,
    commit,
    done_code,
    error_key,
    error_status,
    is_htmx,
    see_other,
)
from app.web.admin.deps import Admin, not_found, panel_router
from app.web.csrf import CSRFProtected
from app.web.render import render

router = panel_router()

Note = Annotated[str, Form()]


@router.get("/users", name="admin_users")
def users(
    request: Request,
    db: DbSession,
    q: Annotated[str, Query(max_length=200)] = "",
    page: Page = 1,
) -> HTMLResponse:
    view = moderation.search_users(db, q, page)

    def pager_url(number: int) -> str:
        return "/admin/users?" + urlencode({"q": view.q, "page": number})

    return render(
        request, "admin/users.html", section="admin_users", view=view, pager_url=pager_url
    )


def _box(view: UserDetail) -> dict[str, str | None]:
    if view.is_admin:
        return {"state": "admin.state_admin", "url": None, "hint": "admin.hint_admin_cli"}
    if view.blocked:
        return {
            "state": "admin.state_blocked",
            "url": f"/admin/users/{view.id}/unblock",
            "button": "admin.unblock",
        }
    return {
        "state": "admin.state_active",
        "url": f"/admin/users/{view.id}/block",
        "button": "admin.block",
    }


def _detail(
    request: Request,
    db: Session,
    user_id: int,
    *,
    fragment: bool = False,
    done: str | None = None,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    view = moderation.user_detail(db, user_id)
    if view is None:
        raise not_found()
    template = "admin/_box.html" if fragment else "admin/user.html"
    return render(
        request,
        template,
        status=status,
        section="admin_users",
        view=view,
        box=_box(view),
        box_done=done if fragment else None,
        done=None if fragment else done,
        error=error,
    )


@router.get("/users/{user_id}", name="admin_user")
def user_page(
    request: Request, db: DbSession, user_id: RowId, done: str | None = None
) -> HTMLResponse:
    return _detail(request, db, user_id, done=done_code(done))


def _act(
    request: Request,
    db: Session,
    admin: User,
    user_id: int,
    note: str,
    action: Callable[[Session, User, int, str | None], object],
    done: str,
) -> Response:
    try:
        action(db, admin, user_id, note)
    except ModerationError as exc:
        db.rollback()
        if exc.code == "not_found":
            raise not_found() from exc
        return _detail(
            request,
            db,
            user_id,
            fragment=is_htmx(request),
            error=error_key(exc),
            status=error_status(exc),
        )
    commit(db)
    if is_htmx(request):
        return _detail(request, db, user_id, fragment=True, done=done)
    return see_other(f"/admin/users/{user_id}?done={done}")


@router.post("/users/{user_id}/block", name="admin_user_block", dependencies=[CSRFProtected])
def block(
    request: Request, db: DbSession, admin: Admin, user_id: RowId, note: Note = ""
) -> Response:
    return _act(request, db, admin, user_id, note, moderation.block_user, "blocked")


@router.post("/users/{user_id}/unblock", name="admin_user_unblock", dependencies=[CSRFProtected])
def unblock(
    request: Request, db: DbSession, admin: Admin, user_id: RowId, note: Note = ""
) -> Response:
    return _act(request, db, admin, user_id, note, moderation.unblock_user, "unblocked")
