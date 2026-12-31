"""Sign-in, registration, email confirmation, password reset and Google sign-in.

Routes parse input, call a service and render. Rules live in app/services/auth.py.
"""

import logging
from datetime import datetime
from typing import Annotated
from urllib.parse import quote, unquote, urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.datastructures import URL

from app.core.config import Settings, get_settings
from app.core.db import DbSession
from app.core.i18n import LANGS, normalize_lang
from app.core.security import new_token, tokens_match
from app.models.user import User
from app.schemas.auth import MailableEmailForm, NewPasswordForm, RegisterForm, SignInForm
from app.services import auth, consent, google_oidc, ip_bans, known_browser, request_drafts
from app.services.email import EmailSender, OutgoingEmail, get_email_sender
from app.web.cookies import (
    CSRF,
    CSRF_MAX_AGE,
    DRAFT,
    KNOWN,
    LANG,
    NEXT,
    NEXT_MAX_AGE,
    OAUTH,
    OAUTH_MAX_AGE,
    SESSION,
    THEME,
    THEMES,
    cookie_name,
    delete_cookie,
    set_cookie,
)
from app.web.csrf import CSRFProtected
from app.web.deps import KNOWN_MAX_AGE, client_ip, current_lang, current_user, known
from app.web.render import render

router = APIRouter(include_in_schema=False)
log = logging.getLogger(__name__)

SESSION_MAX_AGE = int(auth.SESSION_ABSOLUTE.total_seconds())
# Notices are keys from a fixed list, never free text from the URL.
NOTICES = {
    "linked": "account.linked_ok",
    "already": "account.linked_already",
    "taken": "account.linked_taken",
    "email_taken": "account.linked_email_taken",
    "failed": "account.linked_failed",
    "signed_out": "account.signed_out",
    "confirmed": "confirm.done_title",
    "reauth": "account.delete.reauth",
    "account_deleted": "account.delete.done",
}
LANG_MAX_AGE = 60 * 60 * 24 * 365


def safe_next(value: str | None, default: str = "/account") -> str:
    """Only same-site paths. Anything else goes to `default` (no open redirect)."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return default


NEXT_LIMIT = 1000  # characters of the encoded address; a longer one is not remembered


def remember_next(request: Request, response: Response, next_url: str) -> None:
    """Telegram and Google come back without the address the visitor wanted, so the sign-in page
    leaves it in a short-lived cookie. A sign-in page without an address forgets the last one."""
    value = quote(next_url, safe="")
    if next_url == safe_next(None) or len(value) > NEXT_LIMIT:
        forget_next(request, response)
    else:
        set_cookie(response, NEXT, value, get_settings(), max_age=NEXT_MAX_AGE)


def next_after_signin(request: Request) -> str:
    """Checked again when it is read: a cookie is the visitor's input like any other."""
    return safe_next(unquote(request.cookies.get(cookie_name(NEXT, get_settings()), "")))


def forget_next(request: Request, response: Response) -> None:
    if cookie_name(NEXT, get_settings()) in request.cookies:
        delete_cookie(response, NEXT, get_settings())


def next_query(next_url: str) -> str:
    """`?next=…` for a link between the sign-in pages; empty when there is nothing to carry."""
    if next_url == safe_next(None) or len(quote(next_url, safe="")) > NEXT_LIMIT:
        return ""
    return "?" + urlencode({"next": next_url})


def site_url_for(request: Request, name: str, **params: str) -> str:
    """Absolute URL of a route under SITE_URL, never the request's Host or scheme (a1 M2, a3 M2):
    a forged Host header cannot put another site into a reset link or Google's redirect_uri."""
    base = get_settings().site_url.rstrip("/")
    url = URL(base + request.app.url_path_for(name))
    return str(url.include_query_params(**params)) if params else str(url)


def url_builder(request: Request, next_url: str = "/account") -> auth.UrlFor:
    """Links for the emails. `next_url` is the page the visitor wanted: it goes into the links
    that end with a sign-in, so registering by email also brings them back (R-034)."""
    keep = {"next": next_url} if next_query(next_url) else {}

    def build(name: str, params: dict[str, str]) -> str:
        if name in ("confirm_page", "signin_page"):
            params = {**params, **keep}
        return site_url_for(request, name, **params)

    return build


class AfterResponseSender:
    """Hands each email to the real sender only after the page has been answered.

    Review Focus 2: an SMTP conversation takes from a fraction of a second to the 10-second
    timeout, and only some answers send one (a reset for a known address, not for an unknown
    one). Done inside the request, that time would show whether an account exists, and a slow
    server would hang the page. Not a job: the message carries a one-time sign-in link, which
    must not sit in the jobs table (kept for weeks, and in the backups). Lost on a crash, which
    the user fixes with "send again".
    """

    def __init__(self, tasks: BackgroundTasks, inner: EmailSender) -> None:
        self.tasks = tasks
        self.inner = inner

    def send(self, message: OutgoingEmail) -> None:
        self.tasks.add_task(self.inner.send, message)


def page_email_sender(
    tasks: BackgroundTasks, sender: Annotated[EmailSender, Depends(get_email_sender)]
) -> EmailSender:
    return AfterResponseSender(tasks, sender)


def form_errors(error: ValidationError) -> dict[str, str]:
    errors: dict[str, str] = {}
    for item in error.errors():
        field = str(item["loc"][0]) if item["loc"] else "form"
        if field == "password" and item["type"] == "string_too_short" and item.get("input") == "":
            errors[field] = "validation.password_required"
        elif item["type"] == "email_latin":
            errors[field] = "validation.email_latin"
        else:
            errors[field] = f"validation.{field}"
    return errors


def notice_page(
    request: Request,
    user: User | None,
    *,
    title: str,
    text: str,
    status: int = 200,
    link: str | None = None,
    link_text: str = "nav.signin",
    lang_links: dict[str, str] | None = None,
) -> HTMLResponse:
    return render(
        request,
        "pages/auth/notice.html",
        user=user,
        status=status,
        title_key=title,
        text_key=text,
        link=link,
        link_text=link_text,
        lang_links=lang_links,
    )


def signin_page_response(
    request: Request,
    *,
    email: str = "",
    next_url: str = "/account",
    error: str | None = None,
    show_resend: bool = False,
    status: int = 200,
    errors: dict[str, str] | None = None,
    notice: str | None = None,
    banned_until: datetime | None = None,
) -> HTMLResponse:
    return render(
        request,
        "pages/auth/signin.html",
        status=status,
        banned_until=banned_until,
        email=email,
        next_url=next_url,
        next_query=next_query(next_url),
        draft_waits=next_url == request_drafts.RESUME,
        error=error,
        notice=notice,
        show_resend=show_resend,
        errors=errors or {},
    )


def _attach_session(response: Response, raw: str, settings: Settings, user: User) -> None:
    response.headers["Cache-Control"] = "no-store"
    set_cookie(response, SESSION, raw, settings, max_age=SESSION_MAX_AGE)
    # A new CSRF token at sign-in too: the pre-login form is no longer trusted.
    set_cookie(response, CSRF, new_token(), settings, max_age=CSRF_MAX_AGE)
    # A ban of this address will not stop the browser from now on (R-033).
    mark = known_browser.sign(user_id=user.id)
    set_cookie(response, KNOWN, mark, settings, max_age=KNOWN_MAX_AGE)


# --- Sign-in and sign-out ----------------------------------------------------------------


@router.get("/signin", name="signin_page")
def signin_page(request: Request, next: str | None = None, notice: str = "") -> HTMLResponse:
    next_url = safe_next(next)
    response = signin_page_response(request, next_url=next_url, notice=NOTICES.get(notice))
    remember_next(request, response, next_url)
    return response


@router.post("/signin", name="signin_submit", dependencies=[CSRFProtected])
def signin_submit(
    request: Request,
    db: DbSession,
    sender: Annotated[EmailSender, Depends(page_email_sender)],
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/account",
) -> Response:
    next_url = safe_next(next)
    try:
        form = SignInForm(email=email, password=password)
    except ValidationError as exc:
        return signin_page_response(
            request, email=email, next_url=next_url, status=422, errors=form_errors(exc)
        )

    outcome, user = auth.sign_in_with_password(
        db,
        sender,
        ip=client_ip(request),
        email=form.email,
        password=form.password,
        url_for=url_builder(request, next_url),
        browser=known(request),
    )
    if outcome in (auth.Outcome.RATE_LIMITED, auth.Outcome.BANNED):
        # A banned address (R-033) can still use Telegram, Google and the rest of the site.
        banned = outcome is auth.Outcome.BANNED
        return signin_page_response(
            request,
            email=form.email,
            next_url=next_url,
            error=None if banned else "error.rate_limited",
            banned_until=ip_bans.banned_until(db, ip_bans.SIGNIN, client_ip(request))
            if banned
            else None,
            status=429,
        )
    if outcome is not auth.Outcome.OK or user is None:
        # One answer for every failure, unconfirmed accounts included (no enumeration).
        return signin_page_response(
            request,
            email=form.email,
            next_url=next_url,
            error="signin.wrong",
            show_resend=True,
            status=401,
        )

    settings = get_settings()
    raw = auth.open_session(db, user, replace=request.cookies.get(cookie_name(SESSION, settings)))
    response = RedirectResponse(next_url, status_code=303)
    _attach_session(response, raw, settings, user)
    return response


@router.post("/signout", name="signout", dependencies=[CSRFProtected])
def signout(request: Request, db: DbSession) -> RedirectResponse:
    settings = get_settings()
    auth.end_session(db, request.cookies.get(cookie_name(SESSION, settings)))
    response = RedirectResponse("/signin?notice=signed_out", status_code=303)
    delete_cookie(response, SESSION, settings)
    drop_draft(request, response, db)
    return response


def drop_draft(request: Request, response: Response, db: Session) -> None:
    """Signed out: the next person at this computer must not find a request typed here (R-041)."""
    settings = get_settings()
    draft = request.cookies.get(cookie_name(DRAFT, settings))
    if draft:
        request_drafts.discard(db, draft)
        delete_cookie(response, DRAFT, settings)


# --- Registration and confirmation --------------------------------------------------------


@router.get("/register", name="register_page")
def register_page(request: Request, next: str | None = None) -> HTMLResponse:
    next_url = safe_next(next)
    response = _register_form(request, next_url)
    if next is not None:  # without an address the sign-in page's cookie stays as it is
        remember_next(request, response, next_url)
    return response


def _register_form(
    request: Request,
    next_url: str,
    *,
    status: int = 200,
    errors: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
) -> HTMLResponse:
    return render(
        request,
        "pages/auth/register.html",
        status=status,
        next_url=next_url,
        next_query=next_query(next_url),
        errors=errors or {},
        form=form or {},
    )


@router.post("/register", name="register_submit", dependencies=[CSRFProtected])
def register_submit(
    request: Request,
    db: DbSession,
    sender: Annotated[EmailSender, Depends(page_email_sender)],
    name: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    terms: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/account",
) -> HTMLResponse:
    next_url = safe_next(next)
    errors: dict[str, str] = {}
    form: RegisterForm | None = None
    try:
        form = RegisterForm(name=name, email=email, password=password)
    except ValidationError as exc:
        errors = form_errors(exc)
    # The terms box is required (spec builder answer 6); checked here, not only in the browser.
    if terms != "1":
        errors["terms"] = "validation.terms"
    if errors or form is None:
        return _register_form(
            request,
            next_url,
            status=422,
            errors=errors,
            form={"name": name, "email": email},
        )
    lang = current_lang(request)
    outcome = auth.register(
        db,
        sender,
        ip=client_ip(request),
        name=form.name,
        email=form.email,
        password=form.password,
        lang=lang,
        url_for=url_builder(request, next_url),
        terms_accepted=True,
    )
    if outcome is auth.Outcome.RATE_LIMITED:
        return notice_page(
            request,
            None,
            status=429,
            title="error.rate_limited_title",
            text="error.rate_limited",
        )
    # Same page whether or not the address was already registered.
    return notice_page(
        request,
        None,
        title="register.sent_title",
        text="register.sent_text",
        link=request.url_for("signin_page").path + next_query(next_url),
    )


@router.get("/confirm", name="confirm_page")
def confirm_page(request: Request, token: str = "", next: str | None = None) -> HTMLResponse:
    return render(
        request, "pages/auth/confirm.html", token=token, next_url=safe_next(next), errors={}
    )


@router.post("/confirm", name="confirm_submit", dependencies=[CSRFProtected])
def confirm_submit(
    request: Request,
    db: DbSession,
    token: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/account",
) -> Response:
    next_url = safe_next(next)
    if not token:
        return render(
            request,
            "pages/auth/confirm.html",
            status=400,
            token="",
            error="confirm.invalid",
            errors={},
        )
    outcome, user = auth.confirm_email(db, ip=client_ip(request), raw=token, password=password)
    if outcome is auth.Outcome.RATE_LIMITED:
        return notice_page(
            request, None, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    if outcome is auth.Outcome.WRONG_CREDENTIALS:
        # The link stays valid; the page points to password reset for an owner who never set it.
        return render(
            request,
            "pages/auth/confirm.html",
            status=401,
            token=token,
            next_url=next_url,
            error="confirm.wrong_password",
            errors={},
        )
    if outcome is not auth.Outcome.OK or user is None:
        return render(
            request,
            "pages/auth/confirm.html",
            status=400,
            token="",
            error="confirm.invalid",
            errors={},
        )
    # Address and password both proven: sign the owner in (a new session ID, R-011).
    settings = get_settings()
    raw = auth.open_session(db, user, replace=request.cookies.get(cookie_name(SESSION, settings)))
    target = "/account?notice=confirmed" if next_url == safe_next(None) else next_url
    response = RedirectResponse(target, status_code=303)
    _attach_session(response, raw, settings, user)
    return response


@router.get("/confirm/resend", name="resend_page")
def resend_page(request: Request) -> HTMLResponse:
    return render(request, "pages/auth/email_form.html", mode="resend", email="", errors={})


@router.post("/confirm/resend", name="resend_submit", dependencies=[CSRFProtected])
def resend_submit(
    request: Request,
    db: DbSession,
    sender: Annotated[EmailSender, Depends(page_email_sender)],
    email: Annotated[str, Form()] = "",
) -> HTMLResponse:
    try:
        form = MailableEmailForm(email=email)
    except ValidationError as exc:
        return render(
            request,
            "pages/auth/email_form.html",
            mode="resend",
            status=422,
            email=email,
            errors={"email": form_errors(exc).get("email", "validation.email")},
        )
    outcome = auth.resend_confirmation(
        db,
        sender,
        ip=client_ip(request),
        email=form.email,
        lang=current_lang(request),
        # The form asks for the address only; the wanted page is in the sign-in page's cookie.
        url_for=url_builder(request, next_after_signin(request)),
    )
    if outcome is auth.Outcome.RATE_LIMITED:
        return notice_page(
            request, None, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    return notice_page(request, None, title="confirm.resend_title", text="confirm.resend_text")


# --- Password reset -----------------------------------------------------------------------


@router.get("/password/forgot", name="forgot_page")
def forgot_page(request: Request) -> HTMLResponse:
    return render(request, "pages/auth/email_form.html", mode="forgot", email="", errors={})


@router.post("/password/forgot", name="forgot_submit", dependencies=[CSRFProtected])
def forgot_submit(
    request: Request,
    db: DbSession,
    sender: Annotated[EmailSender, Depends(page_email_sender)],
    email: Annotated[str, Form()] = "",
) -> HTMLResponse:
    try:
        form = MailableEmailForm(email=email)
    except ValidationError as exc:
        return render(
            request,
            "pages/auth/email_form.html",
            mode="forgot",
            status=422,
            email=email,
            errors={"email": form_errors(exc).get("email", "validation.email")},
        )
    outcome = auth.request_password_reset(
        db,
        sender,
        ip=client_ip(request),
        email=form.email,
        lang=current_lang(request),
        url_for=url_builder(request),
    )
    if outcome is auth.Outcome.RATE_LIMITED:
        return notice_page(
            request, None, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    return notice_page(request, None, title="forgot.sent_title", text="forgot.sent_text")


@router.get("/password/reset", name="reset_page")
def reset_page(request: Request, token: str = "") -> HTMLResponse:
    return render(request, "pages/auth/reset.html", token=token, errors={})


@router.post("/password/reset", name="reset_submit", dependencies=[CSRFProtected])
def reset_submit(
    request: Request,
    db: DbSession,
    token: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
) -> HTMLResponse:
    try:
        form = NewPasswordForm(token=token, password=password)
    except ValidationError as exc:
        return render(
            request, "pages/auth/reset.html", status=422, token=token, errors=form_errors(exc)
        )
    outcome = auth.reset_password(db, ip=client_ip(request), raw=form.token, password=form.password)
    if outcome is auth.Outcome.RATE_LIMITED:
        return notice_page(
            request, None, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    if outcome is not auth.Outcome.OK:
        return render(
            request, "pages/auth/reset.html", status=400, token="", errors={}, error="reset.invalid"
        )
    return notice_page(
        request,
        None,
        title="reset.done_title",
        text="reset.done_text",
        link=request.url_for("signin_page").path,
    )


# --- Google ------------------------------------------------------------------------------


def google_redirect(request: Request, db: Session, user_id: int | None) -> RedirectResponse:
    settings = get_settings()
    state, url = google_oidc.begin_flow(
        db,
        redirect_uri=site_url_for(request, "google_callback"),
        client_id=settings.google_client_id or "",
        user_id=user_id,
    )
    response = RedirectResponse(url, status_code=303)
    set_cookie(response, OAUTH, state, settings, max_age=OAUTH_MAX_AGE)
    return response


@router.get("/auth/google/start", name="google_start")
def google_start(request: Request, db: DbSession) -> Response:
    if not get_settings().google_enabled:
        return notice_page(
            request, None, status=404, title="error.not_found", text="error.not_found"
        )
    if not auth.allow_google_start(db, ip=client_ip(request)):
        return notice_page(
            request, None, status=429, title="error.rate_limited_title", text="error.rate_limited"
        )
    return google_redirect(request, db, user_id=None)


def _google_fail(request: Request, user: User | None, status: int = 400) -> HTMLResponse:
    response = notice_page(
        request, user, status=status, title="google.failed", text="google.failed"
    )
    delete_cookie(response, OAUTH, get_settings())
    return response


@router.get("/auth/google/callback", name="google_callback")
def google_callback(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    state: Annotated[str, Query()] = "",
    code: Annotated[str, Query()] = "",
    error: Annotated[str, Query()] = "",
) -> Response:
    settings = get_settings()
    if not settings.google_enabled:
        return notice_page(
            request, user, status=404, title="error.not_found", text="error.not_found"
        )
    bound = request.cookies.get(cookie_name(OAUTH, settings))
    if error or not code or not state or not bound or not tokens_match(bound, state):
        return _google_fail(request, user)
    flow = google_oidc.take_flow(db, state)
    if flow is None:
        return _google_fail(request, user)
    try:
        id_token = google_oidc.exchange_code(
            code=code,
            code_verifier=flow.code_verifier,
            client_id=settings.google_client_id or "",
            client_secret=settings.google_client_secret.get_secret_value()
            if settings.google_client_secret
            else "",
            redirect_uri=site_url_for(request, "google_callback"),
        )
        identity = google_oidc.verify_id_token(
            id_token, client_id=settings.google_client_id or "", nonce=flow.nonce
        )
    except google_oidc.GoogleError:
        log.info("google sign-in rejected")
        return _google_fail(request, user)

    if flow.user_id is not None:
        # Linking from settings: the signed-in user must be the one who started the flow.
        if user is None or user.id != flow.user_id:
            return _google_fail(request, user, status=403)
        # The callback is open to finish sign-ins; linking is a settings change, which needs
        # the current terms (a flow started before a TERMS_VERSION bump can end after it).
        if consent.needs_acceptance(user):
            response = RedirectResponse("/terms/accept?next=%2Faccount", status_code=303)
            delete_cookie(response, OAUTH, settings)
            return response
        outcome = auth.link_google(db, user, identity)
        notice = {
            auth.Outcome.OK: "linked",
            auth.Outcome.GOOGLE_ALREADY_LINKED: "already",
            auth.Outcome.GOOGLE_TAKEN: "taken",
            auth.Outcome.GOOGLE_EMAIL_TAKEN: "email_taken",
        }.get(outcome, "failed")
        response = RedirectResponse(f"/account?notice={notice}", status_code=303)
        delete_cookie(response, OAUTH, settings)
        if outcome is auth.Outcome.OK:
            # A privilege change, not a sign-in: the sign-in time stays (re-auth for deletion).
            raw = auth.open_session(
                db,
                user,
                replace=request.cookies.get(cookie_name(SESSION, settings)),
                signed_in=False,
            )
            _attach_session(response, raw, settings, user)
        return response

    outcome, account = auth.sign_in_with_google(db, identity, lang=current_lang(request))
    if outcome is auth.Outcome.CLAIM_PENDING:
        response = notice_page(
            request,
            None,
            title="google.claim_title",
            text="google.claim_text",
            link=request.url_for("forgot_page").path,
            link_text="signin.forgot",
        )
    elif outcome is auth.Outcome.CLAIM_REJECTED:
        response = notice_page(
            request,
            None,
            status=403,
            title="google.claim_refused_title",
            text="google.claim_refused_text",
            link=request.url_for("forgot_page").path,
            link_text="signin.forgot",
        )
    elif outcome is auth.Outcome.EMAIL_TAKEN:
        response = signin_page_response(
            request, next_url="/account", error="signin.google_taken", status=409
        )
    elif outcome is not auth.Outcome.OK or account is None:
        response = notice_page(
            request, None, status=403, title="google.failed", text="google.blocked"
        )
    else:
        raw = auth.open_session(
            db, account, replace=request.cookies.get(cookie_name(SESSION, settings))
        )
        response = RedirectResponse(next_after_signin(request), status_code=303)
        forget_next(request, response)
        _attach_session(response, raw, settings, account)
    delete_cookie(response, OAUTH, settings)
    return response


# --- Language -----------------------------------------------------------------------------


@router.get("/lang/{code}", name="set_lang")
def set_lang(code: str, next: str | None = None) -> RedirectResponse:
    if code not in LANGS:
        code = normalize_lang(None)
    # Back to the page the visitor was on, if it is on this site.
    response = RedirectResponse(safe_next(next, default="/"), status_code=303)
    set_cookie(response, LANG, code, get_settings(), max_age=LANG_MAX_AGE)
    return response


@router.get("/theme/{code}", name="set_theme")
def set_theme(request: Request, code: str, next: str | None = None) -> RedirectResponse:
    """Light, dark, or (any other value) whatever the device asks for."""
    settings = get_settings()
    response = RedirectResponse(safe_next(next, default="/"), status_code=303)
    if code in THEMES:
        set_cookie(response, THEME, code, settings, max_age=LANG_MAX_AGE)
    elif cookie_name(THEME, settings) in request.cookies:
        delete_cookie(response, THEME, settings)
    return response
