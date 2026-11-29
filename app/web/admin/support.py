"""Support in the admin panel (spec Part 2): open threads, newest activity first; a thread page
with every message and the reply form. A reply is audited (`admin_actions`, target
`support_thread`, without the text) and tells the asker, unless the thread's 10 reply notices
for the day are used up: then the reply is stored (a signed-in user sees it on the site) and the
admin is told nobody was notified. The guest's email is shown here only."""

from typing import Annotated

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.models.support import MAX_TEXT
from app.services import support
from app.services.support import SupportError
from app.web.admin.common import Page, RowId, done_code, see_other
from app.web.admin.deps import Admin, not_found, panel_router
from app.web.csrf import CSRFProtected
from app.web.render import render

router = panel_router()

Text = Annotated[str, Form()]
STATUS = {"text": 422, "closed": 409}


def _list_url(page: int) -> str:
    return "/admin/support" + (f"?page={page}" if page > 1 else "")


def _thread_url(thread_id: int, done: str | None = None) -> str:
    return f"/admin/support/{thread_id}" + (f"?done={done}" if done else "")


@router.get("/support", name="admin_support")
def support_list(request: Request, db: DbSession, page: Page = 1) -> HTMLResponse:
    return render(
        request,
        "admin/support.html",
        section="admin_support",
        view=support.open_threads(db, page),
        pager_url=_list_url,
    )


def _thread_page(
    request: Request,
    db: Session,
    thread_id: int,
    *,
    done: str | None = None,
    error: str | None = None,
    typed: str = "",
    status: int = 200,
) -> HTMLResponse:
    try:
        view = support.admin_thread(db, thread_id)
    except SupportError:
        raise not_found() from None
    response = render(
        request,
        "admin/support_thread.html",
        status=status,
        section="admin_support",
        view=view,
        done=done,
        error=error,
        typed=typed,
        text_max=MAX_TEXT,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.get("/support/{thread_id}", name="admin_support_thread")
def support_thread(
    request: Request, db: DbSession, thread_id: RowId, done: str | None = None
) -> HTMLResponse:
    return _thread_page(request, db, thread_id, done=done_code(done))


@router.post("/support/{thread_id}/reply", name="admin_support_reply", dependencies=[CSRFProtected])
def support_reply(
    request: Request, db: DbSession, admin: Admin, thread_id: RowId, text: Text = ""
) -> Response:
    typed = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    try:
        outcome = support.reply(db, admin, thread_id, typed)
    except SupportError as exc:
        db.rollback()
        if exc.code == "not_found":
            raise not_found() from None
        return _thread_page(
            request,
            db,
            thread_id,
            error=f"admin.support.err.{exc.code}",
            typed=typed,
            status=STATUS[exc.code],
        )
    if not outcome.notified:
        done = "support_reply_not_sent"
    elif outcome.mail_unavailable:
        done = "support_reply_no_mail"
    else:
        done = "support_replied"
    return see_other(_thread_url(thread_id, done))
