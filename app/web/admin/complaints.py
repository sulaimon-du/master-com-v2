"""The complaint queue: open complaints, oldest first; resolve or dismiss, optionally hiding the
target or blocking its owner. HTMX swaps the item in place; without JS the form posts and the
page comes back with a banner (or the error with its status)."""

from typing import Annotated

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, Response

from app.core.db import DbSession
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


def _url(page: int, done: str | None = None) -> str:
    query = [f"page={page}"] if page > 1 else []
    if done:
        query.append(f"done={done}")
    return "/admin/complaints" + ("?" + "&".join(query) if query else "")


def _page(
    request: Request,
    db: DbSession,
    page: int,
    *,
    done: str | None = None,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    view = moderation.open_complaints(db, page)
    return render(
        request,
        "admin/complaints.html",
        status=status,
        section="admin_complaints",
        view=view,
        page_no=view.page,
        pager_url=_url,
        done=done,
        error=error,
    )


@router.get("/complaints", name="admin_complaints")
def complaints(
    request: Request, db: DbSession, page: Page = 1, done: str | None = None
) -> HTMLResponse:
    return _page(request, db, page, done=done_code(done))


@router.post(
    "/complaints/{complaint_id}",
    name="admin_complaint_resolve",
    dependencies=[CSRFProtected],
)
def resolve(
    request: Request,
    db: DbSession,
    admin: Admin,
    complaint_id: RowId,
    status: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    also: Annotated[str, Form()] = "",
    page: Annotated[int, Form(ge=1, le=10_000)] = 1,
) -> Response:
    try:
        moderation.resolve_complaint(
            db,
            admin,
            complaint_id,
            status,  # type: ignore[arg-type]  (checked by the service)
            note,
            also or None,  # type: ignore[arg-type]
        )
    except ModerationError as exc:
        db.rollback()
        if exc.code == "not_found":
            raise not_found() from exc
        code = error_status(exc)
        if not is_htmx(request):
            return _page(request, db, page, error=error_key(exc), status=code)
        row = moderation.complaint_row(db, complaint_id)
        if exc.code == "stale" or row is None:
            return render(
                request,
                "admin/_complaint_done.html",
                status=code,
                complaint_id=complaint_id,
                row_error=error_key(exc),
            )
        return render(
            request,
            "admin/_complaint.html",
            status=code,
            c=row,
            page_no=page,
            row_error=error_key(exc),
        )
    commit(db)
    if is_htmx(request):
        return render(
            request, "admin/_complaint_done.html", complaint_id=complaint_id, row_done=status
        )
    return see_other(_url(page, status))
