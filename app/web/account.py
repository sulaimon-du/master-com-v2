"""Account settings: linked sign-in methods, Google linking, sign out everywhere, and deleting
the account (`/account/delete`: a sign-in in the last 15 minutes, the typed word «УДАЛИТЬ»;
the rules are in `app.services.accounts`).

Everything here acts on the signed-in user only. There is no URL that takes another user's ID.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import DbSession
from app.core.i18n import translate
from app.models.user import User
from app.services import accounts, auth, masters
from app.services.storage import get_storage
from app.web.auth import NOTICES, drop_draft, google_redirect, notice_page
from app.web.cookies import SESSION, cookie_name, delete_cookie
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip, current_lang, current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)


@router.get("/account", name="account_page")
def account_page(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    notice: str = "",
) -> Response:
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    master = masters.master_for_user(db, user)
    return render(
        request,
        "pages/account.html",
        user=user,
        master_slug=master.slug if master else None,
        notice=NOTICES.get(notice),
        bot_blocked=user.telegram_blocked_at is not None,
    )


@router.post("/account/google/link", name="google_link", dependencies=[CSRFProtected])
def google_link(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
) -> Response:
    settings = get_settings()
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    if not settings.google_enabled:
        return notice_page(
            request, user, status=404, title="error.not_found", text="error.not_found"
        )
    if not auth.allow_google_start(db, ip=client_ip(request)):
        return notice_page(
            request, user, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    # POST with CSRF: a link started from another site would attach the attacker's Google account.
    return google_redirect(request, db, user_id=user.id)


@router.post("/account/sessions/revoke", name="revoke_sessions", dependencies=[CSRFProtected])
def revoke_sessions(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
) -> Response:
    settings = get_settings()
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    auth.revoke_all_sessions(db, user.id)
    response = RedirectResponse("/signin?notice=signed_out", status_code=303)
    delete_cookie(response, SESSION, settings)
    drop_draft(request, response, db)
    return response


# --- «Удалить аккаунт» (spec Part 1; builder answers 3, 4, 7, 11) ----------------------------

DELETE_PATH = "/account/delete"
REAUTH_URL = f"/signin?next={DELETE_PATH}&notice=reauth"
# HTTP status per refusal (app.services.accounts.AccountError).
DELETE_STATUS: dict[accounts.AccountCode, int] = {"inactive": 403, "admin": 403, "try_later": 503}


def _confirm_word_ok(typed: str, request: Request) -> bool:
    """The user typed the confirmation word: «УДАЛИТЬ», or the word of the page's language."""
    word = " ".join(typed.split()).upper()
    lang = current_lang(request)
    return word in {translate("ru", "account.delete.word"), translate(lang, "account.delete.word")}


def _delete_page(
    request: Request, user: User, *, error: str | None = None, status: int = 200
) -> Response:
    code = accounts.refusal(user)
    return render(
        request,
        "pages/account_delete.html",
        user=user,
        status=status,
        refused=f"account.delete.err.{code}" if code else None,
        error=error,
    )


def _fresh(request: Request, db: Session) -> bool:
    raw = request.cookies.get(cookie_name(SESSION, get_settings()))
    return auth.session_opened_recently(db, raw)


@router.get(DELETE_PATH, name="account_delete_page")
def account_delete_page(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
) -> Response:
    if user is None:
        return RedirectResponse(f"/signin?next={DELETE_PATH}", status_code=303)
    if accounts.refusal(user) is None and not _fresh(request, db):
        return RedirectResponse(REAUTH_URL, status_code=303)
    return _delete_page(request, user)


@router.post(DELETE_PATH, name="account_delete_submit", dependencies=[CSRFProtected])
def account_delete_submit(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    confirm: Annotated[str, Form()] = "",
) -> Response:
    settings = get_settings()
    if user is None:
        return RedirectResponse(f"/signin?next={DELETE_PATH}", status_code=303)
    code = accounts.refusal(user)
    if code is not None:
        return _delete_page(request, user, status=DELETE_STATUS[code])
    if not _fresh(request, db):
        return RedirectResponse(REAUTH_URL, status_code=303)
    if not _confirm_word_ok(confirm, request):
        return _delete_page(request, user, error="account.delete.err.word", status=422)
    try:
        files = accounts.delete_account(db, get_storage(), user)
    except accounts.AccountError as exc:
        if exc.code == "try_later":
            db.commit()  # nothing but the admins' alert was written
        else:
            db.rollback()
        return _delete_page(
            request, user, error=f"account.delete.err.{exc.code}", status=DELETE_STATUS[exc.code]
        )
    db.commit()
    files.remove()  # after the commit: a failed commit never loses a file (answer 11)
    response = RedirectResponse("/signin?notice=account_deleted", status_code=303)
    delete_cookie(response, SESSION, settings)
    return response
