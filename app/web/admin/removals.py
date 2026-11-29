""" "Remove my data" requests (R-015, R-029 #7): pending ones, oldest first; approve deletes the
unclaimed profile and blocks its phone and source URL from any later import, reject keeps it
(and lifts the automatic hide). Full-page forms: the page comes back with a banner, or the
error with its status."""

from typing import Annotated

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, Response

from app.core.db import DbSession
from app.services import imports
from app.services.imports import BlocklistSecretMissing
from app.services.moderation import ModerationError
from app.web.admin.common import (
    Page,
    RowId,
    done_code,
    error_key,
    error_status,
    see_other,
)
from app.web.admin.deps import Admin, not_found, panel_router
from app.web.csrf import CSRFProtected
from app.web.render import render

router = panel_router()


def _url(page: int, done: str | None = None) -> str:
    query = [f"page={page}"] if page > 1 else []
    if done:
        query.append(f"done={done}")
    return "/admin/removals" + ("?" + "&".join(query) if query else "")


def _page(
    request: Request,
    db: DbSession,
    page: int,
    *,
    done: str | None = None,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    view = imports.pending_removals(db, page)
    return render(
        request,
        "admin/removals.html",
        status=status,
        section="admin_removals",
        view=view,
        pager_url=_url,
        done=done,
        error=error,
    )


@router.get("/removals", name="admin_removals")
def removals(
    request: Request, db: DbSession, page: Page = 1, done: str | None = None
) -> HTMLResponse:
    return _page(request, db, page, done=done_code(done))


def _decide(
    request: Request,
    db: DbSession,
    admin: Admin,
    removal_id: int,
    note: str,
    page: int,
    approve: bool,
) -> Response:
    try:
        if approve:
            imports.approve_removal(db, admin, removal_id, note)
        else:
            imports.reject_removal(db, admin, removal_id, note)
    except ModerationError as exc:
        db.rollback()
        if exc.code == "not_found":
            raise not_found() from exc
        return _page(request, db, page, error=error_key(exc), status=error_status(exc))
    except BlocklistSecretMissing:
        db.rollback()
        return _page(request, db, page, error="admin.import.err.secret", status=503)
    db.commit()
    return see_other(_url(page, "removal_approved" if approve else "removal_rejected"))


@router.post(
    "/removals/{removal_id}/approve", name="admin_removal_approve", dependencies=[CSRFProtected]
)
def approve(
    request: Request,
    db: DbSession,
    admin: Admin,
    removal_id: RowId,
    note: Annotated[str, Form()] = "",
    page: Annotated[int, Form(ge=1, le=10_000)] = 1,
) -> Response:
    return _decide(request, db, admin, removal_id, note, page, True)


@router.post(
    "/removals/{removal_id}/reject", name="admin_removal_reject", dependencies=[CSRFProtected]
)
def reject(
    request: Request,
    db: DbSession,
    admin: Admin,
    removal_id: RowId,
    note: Annotated[str, Form()] = "",
    page: Annotated[int, Form(ge=1, le=10_000)] = 1,
) -> Response:
    return _decide(request, db, admin, removal_id, note, page, False)
