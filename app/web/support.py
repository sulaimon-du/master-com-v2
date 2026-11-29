"""«Задать вопрос» pages (spec Part 2); `app.services.support` has every rule.

- `GET /support` — a signed-in user sees their threads and the question form (a question goes
  into their open thread, or opens a new one); a guest sees the email + question form.
- `POST /support` (CSRF) — asks; a user goes to their thread, a guest back to the page with
  "we will answer by email" (the same answer whether a thread existed or not).
- `GET /support/{id}` — the thread, its owner only; anyone else gets a 404 (a guest goes to
  sign-in: guests never read threads on the site).
- `GET /support/{id}/messages?after=` — the polling fragment (204 when nothing is new);
  `support-poll.js` asks every 10 s, every 60 s after two idle minutes.
- `POST /support/{id}/send` (CSRF) — a message in that open thread of the user's.

Without JavaScript every form is a plain POST answered by a redirect (PRG) or by the page with a
friendly 409/422/429.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.models.support import MAX_TEXT
from app.models.user import User
from app.services import support
from app.services.support import SupportCode, SupportError
from app.web._common import not_found_page, see_other, signin_redirect
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip, current_lang, current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]
# 32-bit ids: a bigger number can never be a row, and the database would refuse it.
ThreadId = Annotated[int, Path(ge=1, le=2_147_483_647)]
After = Annotated[int, Query(ge=0, le=2_147_483_647)]
# Lengths are the service's to check (a friendly 422); the body limit caps the request.
Text = Annotated[str, Form()]
Email = Annotated[str, Form()]

PAGE = "/support"
STATUS: dict[SupportCode, int] = {
    "not_found": 404,
    "text": 422,
    "email": 422,
    "rate_limited": 429,
    "closed": 409,
}
# Thread pages are personal: never in search, never cached.
PRIVATE = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "private, no-store"}


def thread_url(thread_id: int, tail: str = "") -> str:
    return f"{PAGE}/{thread_id}{tail}"


def _text(raw: str) -> str:
    """Browsers send CRLF; the service counts LF. NULs are dropped."""
    return raw.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


# --- the page with the form -------------------------------------------------------------------


def _support_page(
    request: Request,
    db: Session,
    user: User | None,
    *,
    status: int = 200,
    error: str | None = None,
    typed: str = "",
    typed_email: str = "",
    sent: bool = False,
) -> HTMLResponse:
    return render(
        request,
        "pages/support.html",
        user=user,
        status=status,
        threads=support.my_threads(db, user) if user is not None else [],
        has_open=user is not None and support.open_thread_id(db, user) is not None,
        error=error,
        typed=typed,
        typed_email=typed_email,
        sent=sent,
        text_max=MAX_TEXT,
    )


@router.get(PAGE, name="support_page")
def support_page(
    request: Request, db: DbSession, user: CurrentUser, sent: str = ""
) -> HTMLResponse:
    return _support_page(request, db, user, sent=user is None and sent == "1")


@router.post(PAGE, name="support_ask", dependencies=[CSRFProtected])
def support_ask(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    text: Text = "",
    email: Email = "",
) -> Response:
    typed = _text(text)
    try:
        if user is not None:
            message = support.ask(db, user, typed)
        else:
            support.ask_as_guest(
                db, email=email, text=typed, ip=client_ip(request), lang=current_lang(request)
            )
    except SupportError as exc:
        if exc.code != "rate_limited":
            db.rollback()
        # A refused attempt still counts (the request commits its hits; nothing else was
        # written before the limits were checked).
        return _support_page(
            request,
            db,
            user,
            status=STATUS[exc.code],
            error=f"support.err.{exc.code}",
            typed=typed,
            typed_email=email[:254],
        )
    if user is None:
        return see_other(f"{PAGE}?sent=1")
    return see_other(thread_url(message.thread_id, "#support-end"))


# --- one thread -------------------------------------------------------------------------------


def _thread_page(
    request: Request,
    db: Session,
    user: User,
    thread_id: int,
    *,
    status: int = 200,
    error: str | None = None,
    typed: str = "",
) -> HTMLResponse:
    view = support.thread_view(db, user, thread_id)
    response = render(
        request,
        "pages/support_thread.html",
        user=user,
        status=status,
        view=view,
        messages=support.messages_since(db, user, thread_id),
        base=thread_url(thread_id),
        error=error,
        typed=typed,
        text_max=MAX_TEXT,
    )
    response.headers.update(PRIVATE)
    return response


@router.get("/support/{thread_id}", name="support_thread")
def support_thread(
    request: Request, db: DbSession, user: CurrentUser, thread_id: ThreadId
) -> Response:
    if user is None:
        return signin_redirect(thread_url(thread_id))
    try:
        return _thread_page(request, db, user, thread_id)
    except SupportError:
        return not_found_page(request, user)


@router.get("/support/{thread_id}/messages", name="support_messages")
def support_messages(
    request: Request, db: DbSession, user: CurrentUser, thread_id: ThreadId, after: After = 0
) -> Response:
    if user is None:
        return not_found_page(request, user)
    try:
        messages = support.messages_since(db, user, thread_id, after)
    except SupportError:
        return not_found_page(request, user)
    if not messages:
        return Response(status_code=204, headers=PRIVATE)
    response = render(request, "partials/support_messages.html", user=user, messages=messages)
    response.headers.update(PRIVATE)
    return response


@router.post("/support/{thread_id}/send", name="support_send", dependencies=[CSRFProtected])
def support_send(
    request: Request, db: DbSession, user: CurrentUser, thread_id: ThreadId, text: Text = ""
) -> Response:
    if user is None:
        return signin_redirect(thread_url(thread_id))
    typed = _text(text)
    try:
        support.send(db, user, thread_id, typed)
    except SupportError as exc:
        db.rollback()
        if exc.code == "not_found":
            return not_found_page(request, user)
        try:
            return _thread_page(
                request,
                db,
                user,
                thread_id,
                status=STATUS[exc.code],
                error=f"support.err.{exc.code}",
                typed=typed,
            )
        except SupportError:
            return not_found_page(request, user)
    return see_other(thread_url(thread_id, "#support-end"))
