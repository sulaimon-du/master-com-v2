"""Admin sign-in screens: email and password, then the code from the Telegram bot.

Rules live in app/services/admin_auth.py. In production even these two screens are 404 until
the browser has opened the secret address, /admin/enter/<ADMIN_ENTRY_KEY> (R-033). They are the
only admin pages a guest can open; every other /admin path is 404 without an admin session.
"""

from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.db import DbSession
from app.core.security import new_token
from app.schemas.auth import SignInForm
from app.services import admin_auth, auth, ip_bans
from app.web.admin.deps import not_found
from app.web.cookies import (
    ADMIN,
    ADMIN_CHALLENGE,
    ADMIN_ENTRY,
    CSRF,
    CSRF_MAX_AGE,
    cookie_name,
    delete_cookie,
    set_cookie,
)
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip, offender, sent_by_another_site
from app.web.render import render


def require_entry(request: Request) -> None:
    """With ADMIN_ENTRY_KEY set, these pages exist only in a browser that opened the secret
    address (`enter`); anyone else gets the 404 of an unknown page."""
    if not admin_auth.entry_open(request.cookies.get(cookie_name(ADMIN_ENTRY, get_settings()))):
        raise not_found()


class EntryRoute(APIRoute):
    """Checks `require_entry` before FastAPI reads the form: as a dependency it would run after,
    and a broken form would get 400 instead of the 404 of an unknown page."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        if self.name == "admin_enter":
            return handler

        async def checked(request: Request) -> Response:
            require_entry(request)
            return await handler(request)

        return checked


router = APIRouter(prefix="/admin", include_in_schema=False, route_class=EntryRoute)

ADMIN_MAX_AGE = int(auth.ADMIN_SESSION_ABSOLUTE.total_seconds())
CHALLENGE_MAX_AGE = int(admin_auth.CHALLENGE_TTL.total_seconds())
CODE_MAX = 16
ENTRY_MAX_AGE = int(admin_auth.ENTRY_TTL.total_seconds())


def _remember_entry(response: Response) -> None:
    if get_settings().admin_entry_key is not None:
        # Lax, not strict: the owner opens the address from a message or a bookmark.
        value = admin_auth.sign_entry()
        set_cookie(response, ADMIN_ENTRY, value, get_settings(), max_age=ENTRY_MAX_AGE)


@router.get("/enter/{key}", name="admin_enter")
def enter(request: Request, db: DbSession, key: str) -> Response:
    """The secret address of the admin sign-in (R-033). It only makes the sign-in visible: the
    password and the Telegram code are still needed. Guessing it counts as scanning."""
    if not admin_auth.entry_key_matches(key):
        if get_settings().admin_entry_key is not None and not sent_by_another_site(request):
            ip_bans.count_probe(db, offender(request))
            db.commit()  # the 404 below rolls the request back
        raise not_found()
    response = RedirectResponse(request.url_for("admin_signin_page").path, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    _remember_entry(response)
    return response


def _signin_page(
    request: Request,
    *,
    email: str = "",
    error: str | None = None,
    status: int = 200,
    banned_until: datetime | None = None,
) -> HTMLResponse:
    return render(
        request,
        "admin/signin.html",
        status=status,
        email=email,
        error=error,
        banned_until=banned_until,
    )


def _code_page(
    request: Request,
    *,
    error: str | None = None,
    status: int = 200,
    banned_until: datetime | None = None,
) -> HTMLResponse:
    return render(request, "admin/code.html", status=status, error=error, banned_until=banned_until)


@router.get("/signin", name="admin_signin_page")
def signin_page(request: Request) -> HTMLResponse:
    return _signin_page(request)


@router.post("/signin", name="admin_signin_submit", dependencies=[CSRFProtected])
def signin_submit(
    request: Request,
    db: DbSession,
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
) -> Response:
    try:
        form = SignInForm(email=email, password=password)
    except ValidationError:
        # Same answer as wrong credentials: the form says nothing about the account.
        return _signin_page(request, email=email, error="admin.signin_wrong", status=401)
    try:
        challenge = admin_auth.start(
            db, ip=client_ip(request), email=form.email, password=form.password
        )
    except admin_auth.AdminSigninBanned as exc:
        return _signin_page(request, email=form.email, banned_until=exc.until, status=429)
    except admin_auth.AdminRateLimited:
        return _signin_page(request, email=form.email, error="error.rate_limited", status=429)
    if challenge is None:
        return _signin_page(request, email=form.email, error="admin.signin_wrong", status=401)
    settings = get_settings()
    response = RedirectResponse(request.url_for("admin_code_page").path, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    set_cookie(
        response,
        ADMIN_CHALLENGE,
        admin_auth.sign_challenge(challenge.id),
        settings,
        max_age=CHALLENGE_MAX_AGE,
        samesite="strict",
    )
    return response


@router.get("/code", name="admin_code_page")
def code_page(request: Request) -> Response:
    cookie = request.cookies.get(cookie_name(ADMIN_CHALLENGE, get_settings()))
    if admin_auth.read_challenge(cookie) is None:
        return RedirectResponse(request.url_for("admin_signin_page").path, status_code=303)
    return _code_page(request)


@router.post("/code", name="admin_code_submit", dependencies=[CSRFProtected])
def code_submit(request: Request, db: DbSession, code: Annotated[str, Form()] = "") -> Response:
    settings = get_settings()
    challenge_id = admin_auth.read_challenge(
        request.cookies.get(cookie_name(ADMIN_CHALLENGE, settings))
    )
    if challenge_id is None:
        return RedirectResponse(request.url_for("admin_signin_page").path, status_code=303)
    try:
        raw = admin_auth.verify(
            db, ip=client_ip(request), challenge_id=challenge_id, code=code[:CODE_MAX]
        )
    except admin_auth.AdminSigninBanned as exc:
        return _code_page(request, banned_until=exc.until, status=429)
    except admin_auth.AdminRateLimited:
        return _code_page(request, error="error.rate_limited", status=429)
    if raw is None:
        return _code_page(request, error="admin.code_wrong", status=401)
    response = RedirectResponse(request.url_for("admin_dashboard").path, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    set_cookie(response, ADMIN, raw, settings, max_age=ADMIN_MAX_AGE, samesite="strict")
    delete_cookie(response, ADMIN_CHALLENGE, settings, samesite="strict")
    # Renewed at every sign-in, so a regular admin never needs the secret address again.
    _remember_entry(response)
    # A new CSRF token at sign-in: the form tokens from before are no longer trusted.
    set_cookie(response, CSRF, new_token(), settings, max_age=CSRF_MAX_AGE)
    return response


@router.post("/signout", name="admin_signout", dependencies=[CSRFProtected])
def signout(request: Request, db: DbSession) -> RedirectResponse:
    """Ends the admin session only; the site session (if any) stays."""
    settings = get_settings()
    auth.end_session(db, request.cookies.get(cookie_name(ADMIN, settings)), kind="admin")
    response = RedirectResponse(request.url_for("admin_signin_page").path, status_code=303)
    delete_cookie(response, ADMIN, settings, samesite="strict")
    return response
