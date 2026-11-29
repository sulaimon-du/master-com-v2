"""Content moderation: detail pages of master profiles, requests, reviews and chat messages with
hide / unhide.

The four kinds share one shape, so their routes are made from the table below: GET
`/admin/<kind>/<id>`, POST `.../hide` and `.../unhide`, named `admin_<one>`, `admin_<one>_hide`,
`admin_<one>_unhide`.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.models.user import User
from app.services import moderation
from app.services.moderation import ModerationError
from app.services.storage import get_storage
from app.web.admin.common import (
    RowId,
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

Action = Callable[[Session, User, int, str | None], object]


@dataclass(frozen=True)
class Kind:
    path: str  # "profiles"
    one: str  # "profile": route names and template
    detail: Callable[[Session, int], Any]
    hide: Action
    unhide: Action


KINDS = (
    Kind(
        "profiles",
        "profile",
        moderation.profile_detail,
        moderation.hide_profile,
        moderation.unhide_profile,
    ),
    Kind(
        "requests",
        "request",
        moderation.request_detail,
        moderation.hide_request,
        moderation.unhide_request,
    ),
    Kind(
        "reviews",
        "review",
        moderation.review_detail,
        moderation.hide_review,
        moderation.unhide_review,
    ),
    Kind(
        "messages",
        "message",
        moderation.message_detail,
        moderation.hide_message,
        moderation.unhide_message,
    ),
)


def _detail(
    request: Request,
    db: Session,
    kind: Kind,
    target_id: int,
    *,
    fragment: bool = False,
    done: str | None = None,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    view = kind.detail(db, target_id)
    if view is None:
        raise not_found()
    base = f"/admin/{kind.path}/{target_id}"
    box = (
        {"state": "admin.state_hidden", "url": f"{base}/unhide", "button": "admin.unhide"}
        if view.hidden
        else {"state": "admin.state_visible", "url": f"{base}/hide", "button": "admin.hide"}
    )
    return render(
        request,
        "admin/_box.html" if fragment else f"admin/{kind.one}.html",
        status=status,
        view=view,
        box=box,
        box_done=done if fragment else None,
        done=None if fragment else done,
        error=error,
    )


def _act(
    request: Request,
    db: Session,
    admin: User,
    kind: Kind,
    target_id: int,
    note: str,
    hide: bool,
) -> Response:
    done = "hidden" if hide else "unhidden"
    try:
        (kind.hide if hide else kind.unhide)(db, admin, target_id, note)
    except ModerationError as exc:
        db.rollback()
        if exc.code == "not_found":
            raise not_found() from exc
        return _detail(
            request,
            db,
            kind,
            target_id,
            fragment=is_htmx(request),
            error=error_key(exc),
            status=error_status(exc),
        )
    db.commit()
    if is_htmx(request):
        return _detail(request, db, kind, target_id, fragment=True, done=done)
    return see_other(f"/admin/{kind.path}/{target_id}?done={done}")


def _register(kind: Kind) -> None:
    def page(
        request: Request, db: DbSession, target_id: RowId, done: str | None = None
    ) -> HTMLResponse:
        return _detail(request, db, kind, target_id, done=done_code(done))

    def hide(
        request: Request,
        db: DbSession,
        admin: Admin,
        target_id: RowId,
        note: Annotated[str, Form()] = "",
    ) -> Response:
        return _act(request, db, admin, kind, target_id, note, True)

    def unhide(
        request: Request,
        db: DbSession,
        admin: Admin,
        target_id: RowId,
        note: Annotated[str, Form()] = "",
    ) -> Response:
        return _act(request, db, admin, kind, target_id, note, False)

    base = f"/{kind.path}/{{target_id}}"
    router.add_api_route(base, page, methods=["GET"], name=f"admin_{kind.one}")
    router.add_api_route(
        f"{base}/hide",
        hide,
        methods=["POST"],
        name=f"admin_{kind.one}_hide",
        dependencies=[CSRFProtected],
    )
    router.add_api_route(
        f"{base}/unhide",
        unhide,
        methods=["POST"],
        name=f"admin_{kind.one}_unhide",
        dependencies=[CSRFProtected],
    )


for _kind in KINDS:
    _register(_kind)


PHOTO_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


@router.get("/messages/{target_id}/photo/{index}", name="admin_message_photo")
def message_photo(
    db: DbSession,
    target_id: RowId,
    index: Annotated[int, Path(ge=0, le=3)],
    thumb: Annotated[bool, Query()] = False,
) -> Response:
    """A reported chat photo for the moderator (hidden ones too): a redirect never cached."""
    key = moderation.message_photo_key(db, target_id, index, thumb=thumb)
    if key is None:
        raise not_found()
    return RedirectResponse(get_storage().url(key), status_code=302, headers=PHOTO_HEADERS)
