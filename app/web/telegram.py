"""Telegram sign-in page, link start and link finish. Rules live in app/services/telegram.py.

The one-time token sits in the path. The app never logs it, but the HTTP access log records
the path (`/auth/telegram/<token>`); the token is single-use and expires in 10 minutes. Opening
the page does not use it (messengers and scanners preview links); only the POST does.
"""

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.core.config import get_settings
from app.core.db import DbSession
from app.models.user import User
from app.services import auth, telegram
from app.web.auth import _attach_session, notice_page
from app.web.cookies import SESSION, cookie_name
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip, current_lang, current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)


def _not_found(request: Request, user: User | None = None) -> HTMLResponse:
    return notice_page(request, user, status=404, title="error.not_found", text="error.not_found")


def _bad_link(request: Request) -> HTMLResponse:
    return notice_page(
        request,
        None,
        status=400,
        title="telegram.signin_title",
        text="telegram.link_bad",
        link=request.url_for("signin_page").path,
    )


@router.get("/auth/telegram/{token}", name="telegram_signin_page")
def telegram_signin_page(request: Request, db: DbSession, token: str) -> Response:
    if not get_settings().telegram_enabled:
        return _not_found(request)
    preview = telegram.signin_preview(db, token)
    if preview is None:
        return _bad_link(request)
    return render(request, "pages/telegram_signin.html", token=token, first_name=preview.first_name)


@router.post("/auth/telegram/{token}", name="telegram_signin_submit", dependencies=[CSRFProtected])
def telegram_signin_submit(request: Request, db: DbSession, token: str) -> Response:
    settings = get_settings()
    if not settings.telegram_enabled:
        return _not_found(request)
    outcome, user = telegram.sign_in_with_telegram(
        db, ip=client_ip(request), raw=token, lang=current_lang(request)
    )
    if outcome is auth.Outcome.RATE_LIMITED:
        return notice_page(
            request, None, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    if outcome is not auth.Outcome.OK or user is None:
        return _bad_link(request)
    raw = auth.open_session(db, user, replace=request.cookies.get(cookie_name(SESSION, settings)))
    response = RedirectResponse("/account", status_code=303)
    _attach_session(response, raw, settings)
    return response


@router.post("/account/telegram/link", name="telegram_link", dependencies=[CSRFProtected])
def telegram_link(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
) -> Response:
    settings = get_settings()
    if not settings.telegram_enabled:
        return _not_found(request, user)
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    if not telegram.allow_link_start(db, user_id=user.id, ip=client_ip(request)):
        return notice_page(
            request, user, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    raw = telegram.issue_link(db, user)
    url = f"https://t.me/{settings.telegram_bot_username}?start=link_{raw}"
    response = RedirectResponse(url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


# --- Finishing a link on the site (week 12, A7) ---------------------------------------------
# The bot's "Yes" only sends `/account/telegram/confirm?t=<token>`. GET shows which Telegram and
# which account; the CSRF POST links only for the signed-in owner of the original link token.
# The site never calls Telegram (R-021): the phone is the next step, in the bot.

CONFIRM_PATH = "/account/telegram/confirm"
LINKED_PATH = "/account/telegram/linked"


def _confirm_bad_link(request: Request, user: User) -> HTMLResponse:
    return notice_page(
        request,
        user,
        status=400,
        title="telegram.confirm_title",
        text="telegram.confirm_bad",
        link="/account",
        link_text="nav.account",
    )


def _wrong_account(request: Request, user: User) -> HTMLResponse:
    return render(
        request, "pages/telegram_link_confirm.html", user=user, status=403, wrong_account=True
    )


_REFUSED = {
    auth.Outcome.TELEGRAM_TAKEN: "telegram.confirm_taken",
    auth.Outcome.TELEGRAM_OTHER_LINKED: "telegram.confirm_other_linked",
}


@router.get(CONFIRM_PATH, name="telegram_link_confirm_page")
def telegram_link_confirm_page(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    t: Annotated[str, Query(max_length=128)] = "",
) -> Response:
    if not get_settings().telegram_enabled:
        return _not_found(request, user)
    if user is None:
        here = quote(f"{CONFIRM_PATH}?t={t}", safe="")
        return RedirectResponse(f"/signin?next={here}", status_code=303)
    preview = telegram.link_confirm_preview(db, t, user)
    if preview is None:
        return _confirm_bad_link(request, user)
    if not preview.own:
        return _wrong_account(request, user)
    return render(
        request,
        "pages/telegram_link_confirm.html",
        user=user,
        token=t,
        telegram_name=preview.telegram_name,
    )


@router.post(CONFIRM_PATH, name="telegram_link_confirm", dependencies=[CSRFProtected])
def telegram_link_confirm(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    t: Annotated[str, Form(max_length=128)] = "",
) -> Response:
    settings = get_settings()
    if not settings.telegram_enabled:
        return _not_found(request, user)
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    outcome = telegram.finish_link(db, user=user, raw=t)
    if outcome is auth.Outcome.WRONG_ACCOUNT:
        return _wrong_account(request, user)
    if outcome in _REFUSED:
        return notice_page(
            request,
            user,
            status=409,
            title="telegram.confirm_title",
            text=_REFUSED[outcome],
            link="/account",
            link_text="nav.account",
        )
    if outcome is not auth.Outcome.OK:
        return _confirm_bad_link(request, user)
    # A new Telegram on the account is a privilege change: rotate the session (R-011).
    raw = auth.open_session(
        db, user, replace=request.cookies.get(cookie_name(SESSION, settings)), signed_in=False
    )
    response = RedirectResponse(LINKED_PATH, status_code=303)
    _attach_session(response, raw, settings)
    return response


@router.get(LINKED_PATH, name="telegram_linked_page")
def telegram_linked_page(
    request: Request, user: Annotated[User | None, Depends(current_user)]
) -> Response:
    """After linking: the phone is its own next step, in the bot (`?start=phone`)."""
    if not get_settings().telegram_enabled:
        return _not_found(request, user)
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    if user.telegram_id is None:
        return RedirectResponse("/account", status_code=303)
    return render(request, "pages/telegram_link_confirm.html", user=user, linked=True)
