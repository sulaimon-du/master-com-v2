"""The "Пожаловаться" pages: `GET/POST /report/{target_type}/{target_id}` (spec Part 1, R-029).

Signed-in users only (a guest is sent to sign in and back). A target the person may not see is a
404; their own content, a missing reason, a duplicate or the daily limit are answered in words on
the form again, never with a bare error. All rules live in `app.services.complaints`.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.models.user import User
from app.services import complaints
from app.services.complaints import MAX_TEXT, ComplaintCode, ComplaintError
from app.web._common import not_found_page, see_other, signin_redirect
from app.web.auth import notice_page
from app.web.csrf import CSRFProtected
from app.web.deps import current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]

MAX_ID = 2**63 - 1  # ids are bigint; a bigger number can never be a row
MAX_ID_DIGITS = 19
SENT = "/report/sent"
STATUS: dict[ComplaintCode, int] = {
    "not_found": 404,
    "own": 422,
    "reason": 422,
    "text": 422,
    "wrong_number": 422,
    "duplicate": 409,
    "rate_limited": 429,
}
# Spelled out so the translation-key checks can see them.
REASON_KEYS = {
    "spam": "report.reason.spam",
    "fraud": "report.reason.fraud",
    "insult": "report.reason.insult",
    "fake_photos": "report.reason.fake_photos",
    "wrong_number": "report.reason.wrong_number",
    "other": "report.reason.other",
}
ERROR_KEYS: dict[ComplaintCode, str] = {
    "not_found": "error.not_found",
    "own": "report.err.own",
    "reason": "report.err.reason",
    "text": "report.err.text",
    "wrong_number": "report.err.wrong_number",
    "duplicate": "report.err.duplicate",
    "rate_limited": "report.err.rate_limited",
}
TITLE_KEYS = {
    "master_profile": "report.title.master_profile",
    "request": "report.title.request",
    "review": "report.title.review",
    "chat_message": "report.title.chat_message",
}


def _id(raw: str) -> int | None:
    raw = raw.strip()
    ok = raw.isascii() and raw.isdigit() and len(raw) <= MAX_ID_DIGITS
    return int(raw) if ok and 1 <= int(raw) <= MAX_ID else None


def _path(target_type: str, target_id: str) -> str:
    return f"/report/{target_type}/{target_id}"


def _form_page(
    request: Request,
    db: Session,
    user: User,
    target_type: str,
    target_id: int,
    *,
    status: int = 200,
    error: str | None = None,
    reason: str = "",
    text: str = "",
) -> Response:
    try:
        target = complaints.resolve(db, user, target_type, target_id)
    except ComplaintError as exc:
        if exc.code == "own":
            return notice_page(
                request, user, status=422, title="report.title", text=ERROR_KEYS["own"]
            )
        return not_found_page(request, user)
    return render(
        request,
        "pages/report.html",
        user=user,
        status=status,
        target=target,
        title_key=TITLE_KEYS[target_type],
        reasons=[(r, REASON_KEYS[r]) for r in target.reasons],
        reason=reason,
        text=text,
        error=error,
        text_max=MAX_TEXT,
    )


@router.get("/report/sent", name="report_sent")
def report_sent(request: Request, user: CurrentUser) -> Response:
    if user is None:
        return signin_redirect(SENT)
    return notice_page(
        request,
        user,
        title="report.sent_title",
        text="report.sent_text",
        link="/",
        link_text="report.to_site",
    )


@router.get("/report/{target_type}/{target_id}", name="report_form")
def report_form(
    request: Request, db: DbSession, user: CurrentUser, target_type: str, target_id: str
) -> Response:
    if user is None:
        return signin_redirect(_path(target_type, target_id))
    number = _id(target_id)
    if number is None:
        return not_found_page(request, user)
    return _form_page(request, db, user, target_type, number)


@router.post(
    "/report/{target_type}/{target_id}", name="report_submit", dependencies=[CSRFProtected]
)
def report_submit(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    target_type: str,
    target_id: str,
    reason: Annotated[str, Form()] = "",
    text: Annotated[str, Form()] = "",
) -> Response:
    if user is None:
        return signin_redirect(_path(target_type, target_id))
    number = _id(target_id)
    if number is None:
        return not_found_page(request, user)
    try:
        complaints.file(db, user, target_type, number, reason.strip(), text)  # type: ignore[arg-type]
        db.commit()
    except ComplaintError as exc:
        db.rollback()
        if exc.code == "not_found":
            return not_found_page(request, user)
        return _form_page(
            request,
            db,
            user,
            target_type,
            number,
            status=STATUS[exc.code],
            error=ERROR_KEYS[exc.code],
            reason=reason.strip(),
            text=text.replace("\x00", ""),
        )
    except SQLAlchemyError:
        db.rollback()
        return _form_page(
            request,
            db,
            user,
            target_type,
            number,
            status=422,
            error="report.err.save",
            reason=reason.strip(),
            text=text.replace("\x00", ""),
        )
    return see_other(SENT)
