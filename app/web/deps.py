from typing import Annotated

from fastapi import Depends, Request

from app.core.config import get_settings
from app.core.db import DbSession
from app.core.i18n import LANGS, normalize_lang
from app.models.user import User
from app.services import auth, consent, ip_bans, known_browser, rate_limit
from app.web.cookies import KNOWN, LANG, SESSION, cookie_name

KNOWN_MAX_AGE = int(known_browser.TTL.total_seconds())


def current_lang(request: Request) -> str:
    """The page language: the one its URL names (SEO pages, spec D4), else the cookie's."""
    path_lang = getattr(request.state, "path_lang", None)
    if path_lang in LANGS:
        return path_lang
    return normalize_lang(request.cookies.get(cookie_name(LANG, get_settings())))


def use_path_lang(request: Request, lang: str) -> None:
    """Render this request in `lang` whatever the cookie says (the URL is in that language)."""
    request.state.path_lang = normalize_lang(lang)


def client_ip(request: Request) -> str:
    """The address the IP rate limits count.

    With `CLIENT_IP_HEADER` set (staging: CF-Connecting-IP, which Cloudflare in front of Render
    overwrites), that header is used. X-Forwarded-For is never read directly: Render appends its
    own proxy address to it. Otherwise the connection address is used; behind uvicorn's
    --proxy-headers with FORWARDED_ALLOW_IPS="*" that is the first X-Forwarded-For entry, which a
    client can forge, so production must set FORWARDED_ALLOW_IPS to its proxy (R-019).

    The value is the rate-limit key (`rate_limit.ip_key`): an IPv6 address counts as its /64,
    so one subscriber cannot rotate through 2^64 addresses (audit week 12 A6). Every IP limiter
    gets its key here.
    """
    header = get_settings().client_ip_header
    if header:
        value = request.headers.get(header, "").strip()
        if value:
            return rate_limit.ip_key(value)
    return rate_limit.ip_key(request.client.host) if request.client else "unknown"


def known(request: Request) -> known_browser.Browser | None:
    """The mark of this browser, if it has one (R-033)."""
    return known_browser.read(request.cookies.get(cookie_name(KNOWN, get_settings())))


def offender(request: Request) -> str:
    """Whom a probe counts against and a site ban stops: the marked browser alone, or else the
    address, with everybody on it who has no mark."""
    browser = known(request)
    return ip_bans.browser_key(browser.id) if browser else client_ip(request)


def sent_by_another_site(request: Request) -> bool:
    """A picture or a link on another site made the visitor's browser ask for this. Such requests
    never count towards a ban: anyone could get our visitors banned with a hidden picture. Old
    browsers send no Sec-Fetch-Site, but they do say that they want a picture.
    (A scanner may send these headers too; it then only keeps getting 404.)"""
    return request.headers.get("sec-fetch-site") in (
        "cross-site",
        "same-site",
    ) or request.headers.get("accept", "").startswith("image/")


def current_user(request: Request, db: DbSession) -> User | None:
    raw = request.cookies.get(cookie_name(SESSION, get_settings()))
    return auth.user_for_session(db, raw)


class TermsNotAccepted(Exception):
    """Raised by `require_terms`; `app.web.consent.terms_required` answers with the redirect."""


# Routes a signed-in user who has not accepted the current terms may still use: the acceptance
# flow and the texts it links to, sign-out, the language switch, finishing a sign-in (the re-auth
# for deletion goes through /signin and its forgot-password link; Telegram, Google and the email
# link open a new session, which the gate then checks) and deleting the account (refusing the
# terms must not trap anyone). Everything else on a gated router redirects to /terms/accept.
TERMS_OPEN_ROUTES = frozenset(
    {"terms_accept_page", "terms_accept_submit", "terms_page", "privacy_page"}
    | {"terms_page_tg", "privacy_page_tg"}
    | {
        "still_here",
        "signout",
        "set_lang",
        "set_theme",
        "signin_page",
        "signin_submit",
        "confirm_page",
        "confirm_submit",
    }
    | {"forgot_page", "forgot_submit", "reset_page", "reset_submit"}
    | {"google_start", "google_callback", "telegram_signin_page", "telegram_signin_submit"}
    | {"account_delete_page", "account_delete_submit"}
)


def require_terms(
    request: Request, db: DbSession, user: Annotated[User | None, Depends(current_user)]
) -> None:
    """The site gate: nobody uses the site signed in without accepting the current terms.

    Added to every site router in `app.main` (not the admin panel, which has its own session,
    nor /health and /media), so it runs before the route's own dependencies, CSRF included.
    FastAPI caches `current_user`, so the route gets the same user without a second lookup.
    """
    if user is None or not consent.needs_acceptance(user):
        return
    route = request.scope.get("route")
    if getattr(route, "name", None) in TERMS_OPEN_ROUTES:
        return
    # Keep the session's idle-time touch: raising rolls the request back.
    db.commit()
    raise TermsNotAccepted


TermsGate = Depends(require_terms)
