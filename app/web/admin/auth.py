"""Admin sign-in screens: email and password, then the code from the Telegram bot.

Rules live in app/services/admin_auth.py. These two screens are the only admin pages a guest can
open; every other /admin path is 404 without an admin session.
"""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.db import DbSession
from app.core.security import new_token
from app.schemas.auth import SignInForm
from app.services import admin_auth, auth
from app.web.cookies import (
    ADMIN,
    ADMIN_CHALLENGE,
    CSRF,
    CSRF_MAX_AGE,
    cookie_name,
    delete_cookie,
    set_cookie,
)
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip
from app.web.render import render

router = APIRouter(prefix="/admin", include_in_schema=False)

ADMIN_MAX_AGE = int(auth.ADMIN_SESSION_ABSOLUTE.total_seconds())
CHALLENGE_MAX_AGE = int(admin_auth.CHALLENGE_TTL.total_seconds())
CODE_MAX = 16


def _signin_page(
    request: Request, *, email: str = "", error: str | None = None, status: int = 200
) -> HTMLResponse:
    return render(request, "admin/signin.html", status=status, email=email, error=error)


def _code_page(request: Request, *, error: str | None = None, status: int = 200) -> HTMLResponse:
    return render(request, "admin/code.html", status=status, error=error)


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
    except admin_auth.AdminRateLimited:
        return _code_page(request, error="error.rate_limited", status=429)
    if raw is None:
        return _code_page(request, error="admin.code_wrong", status=401)
    response = RedirectResponse(request.url_for("admin_dashboard").path, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    set_cookie(response, ADMIN, raw, settings, max_age=ADMIN_MAX_AGE, samesite="strict")
    delete_cookie(response, ADMIN_CHALLENGE, settings, samesite="strict")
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
