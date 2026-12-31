"""Telegram sign-in page, link start and link finish by code. Rules: app/services/telegram.py.

The one-time token sits in the path. The app never logs it, but the HTTP access log records
the path (`/auth/telegram/<token>`); the token is single-use and expires in 10 minutes. Opening
the page does not use it (messengers and scanners preview links); only the POST does.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.core.config import get_settings
from app.core.db import DbSession
from app.models.user import User
from app.services import auth, telegram
from app.web._common import not_found_page
from app.web.auth import _attach_session, forget_next, next_after_signin, notice_page
from app.web.cookies import SESSION, cookie_name
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip, current_lang, current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)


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
        return not_found_page(request, None)
    preview = telegram.signin_preview(db, token)
    if preview is None:
        return _bad_link(request)
    return render(request, "pages/telegram_signin.html", token=token, first_name=preview.first_name)


@router.post("/auth/telegram/{token}", name="telegram_signin_submit", dependencies=[CSRFProtected])
def telegram_signin_submit(request: Request, db: DbSession, token: str) -> Response:
    settings = get_settings()
    if not settings.telegram_enabled:
        return not_found_page(request, None)
    outcome, user = telegram.sign_in_with_telegram(
        db, ip=client_ip(request), raw=token, lang=current_lang(request)
    )
    if outcome is auth.Outcome.RATE_LIMITED:
        return notice_page(
            request, None, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    if outcome is auth.Outcome.LINK_PENDING:
        return notice_page(
            request,
            None,
            status=409,
            title="telegram.signin_title",
            text="telegram.signin_link_pending",
            link=request.url_for("signin_page").path,
        )
    if outcome is not auth.Outcome.OK or user is None:
        return _bad_link(request)
    raw = auth.open_session(db, user, replace=request.cookies.get(cookie_name(SESSION, settings)))
    response = RedirectResponse(next_after_signin(request), status_code=303)
    forget_next(request, response)
    _attach_session(response, raw, settings, user)
    return response


# --- Linking Telegram (week 12, A7 / review I1) ---------------------------------------------
# "Link Telegram" shows a page (in the browser where the user is signed in) with the bot button
# `t.me/<bot>?start=link_<token>` and a form for the code. The bot's "Yes" sends a short code to
# that Telegram chat; the CSRF POST with the code links only for the signed-in owner of the link
# token. No site URL travels through Telegram, so its in-app browser plays no part. The site
# never calls Telegram (R-021): the phone is the next step, in the bot.

CODE_PATH = "/account/telegram/code"
LINKED_PATH = "/account/telegram/linked"
# Where "Continue" on the linked page goes back to (a fixed list, never a URL from the client).
BACK = {"onboarding": "/master/onboarding/phone", "edit": "/master/edit/phone"}


def _back(value: str) -> str:
    return value if value in BACK else ""


def _link_page(
    request: Request,
    user: User,
    *,
    link_raw: str,
    back: str,
    status: int = 200,
    error: str | None = None,
) -> HTMLResponse:
    settings = get_settings()
    return render(
        request,
        "pages/telegram_link.html",
        user=user,
        status=status,
        bot_url=f"https://t.me/{settings.telegram_bot_username}?start=link_{link_raw}",
        link_token=link_raw,
        back=back,
        error=error,
    )


@router.post("/account/telegram/link", name="telegram_link", dependencies=[CSRFProtected])
def telegram_link(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    back: Annotated[str, Form(max_length=32)] = "",
) -> Response:
    if not get_settings().telegram_enabled:
        return not_found_page(request, user)
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    if not telegram.allow_link_start(db, user_id=user.id, ip=client_ip(request)):
        return notice_page(
            request, user, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    raw = telegram.issue_link(db, user)
    return _link_page(request, user, link_raw=raw, back=_back(back))


def _code_notice(request: Request, user: User, status: int, text: str) -> HTMLResponse:
    return notice_page(
        request,
        user,
        status=status,
        title="telegram.link_title",
        text=text,
        link="/account",
        link_text="nav.account",
    )


_CODE_REFUSED = {
    auth.Outcome.BAD_LINK: (400, "telegram.code_link_gone"),
    auth.Outcome.WRONG_ACCOUNT: (403, "telegram.code_wrong_account"),
    auth.Outcome.CODE_LOCKED: (429, "telegram.code_locked"),
    auth.Outcome.RATE_LIMITED: (429, "error.rate_limited"),
    auth.Outcome.TELEGRAM_TAKEN: (409, "telegram.link_taken"),
    auth.Outcome.TELEGRAM_OTHER_LINKED: (409, "telegram.link_other_linked"),
}


@router.post(CODE_PATH, name="telegram_link_code", dependencies=[CSRFProtected])
def telegram_link_code(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    t: Annotated[str, Form(max_length=128)] = "",
    code: Annotated[str, Form(max_length=32)] = "",
    back: Annotated[str, Form(max_length=32)] = "",
) -> Response:
    settings = get_settings()
    if not settings.telegram_enabled:
        return not_found_page(request, user)
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    back = _back(back)
    # Refusals return normally, so `get_db` commits the wrong-code and IP counters.
    outcome = telegram.finish_link(db, user=user, link_raw=t, code=code, ip=client_ip(request))
    if outcome is auth.Outcome.WRONG_CODE:
        return _link_page(
            request, user, link_raw=t, back=back, status=422, error="telegram.code_wrong"
        )
    if outcome is not auth.Outcome.OK:
        status, text = _CODE_REFUSED.get(outcome, (400, "telegram.code_link_gone"))
        return _code_notice(request, user, status, text)
    # A new Telegram on the account is a privilege change: rotate the session (R-011).
    raw = auth.open_session(
        db, user, replace=request.cookies.get(cookie_name(SESSION, settings)), signed_in=False
    )
    target = f"{LINKED_PATH}?back={back}" if back else LINKED_PATH
    response = RedirectResponse(target, status_code=303)
    _attach_session(response, raw, settings, user)
    return response


@router.get(LINKED_PATH, name="telegram_linked_page")
def telegram_linked_page(
    request: Request, user: Annotated[User | None, Depends(current_user)], back: str = ""
) -> Response:
    """After linking: the phone is its own next step, in the bot (`?start=phone`). A master
    who started on the onboarding phone step also gets a way back there."""
    if not get_settings().telegram_enabled:
        return not_found_page(request, user)
    if user is None:
        return RedirectResponse("/signin?next=/account", status_code=303)
    if user.telegram_id is None:
        return RedirectResponse("/account", status_code=303)
    return render(
        request,
        "pages/telegram_linked.html",
        user=user,
        continue_url=BACK.get(back),
    )
