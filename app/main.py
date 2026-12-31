import logging
from collections.abc import Iterator
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api import health
from app.core.body_limit import BodyLimitMiddleware
from app.core.config import R2_VARS, Settings, get_settings
from app.core.db import get_db
from app.core.guard import GuardMiddleware
from app.core.monitoring import init_sentry
from app.core.security_headers import SecurityHeadersMiddleware
from app.web import (
    account,
    admin,
    auth,
    chat,
    claims,
    complaints,
    consent,
    feed,
    imported,
    legal,
    master,
    media,
    notifications,
    pages,
    portfolio,
    profile,
    pwa,
    requests,
    reviews,
    robots,
    search,
    seo,
    sitemap,
    still_here,
    support,
    telegram,
)
from app.web._common import not_found_page
from app.web.csrf import CSRFError
from app.web.deps import TermsGate, TermsNotAccepted, current_user
from app.web.render import render

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    # Production refuses to start without what the site needs (SMTP, secrets), naming them.
    problem = settings.startup_problem("web")
    if problem:
        raise RuntimeError(problem)
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # At DEBUG botocore logs request headers, including the signed Authorization header.
    for name in ("botocore", "boto3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    init_sentry(settings, component="web")
    missing = settings.r2_missing
    if 0 < len(missing) < len(R2_VARS):
        log.warning("R2 is partly configured, using local disk; missing: %s", ", ".join(missing))

    app = FastAPI(
        title=settings.app_name,
        # API docs only on a developer's machine: they list every route (R-033).
        docs_url=None if settings.is_production_like else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production_like else "/openapi.json",
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    # The body is capped before anything parses it.
    app.add_middleware(BodyLimitMiddleware)
    # Runs before all of the above: a banned visitor or a flood costs nothing further (R-033).
    app.add_middleware(GuardMiddleware)
    # Added last, so it is outermost: the guard's own pages get the headers too.
    app.add_middleware(
        SecurityHeadersMiddleware,
        hsts=settings.is_production_like,
        img_origin=settings.r2_public_origin,
        noindex=settings.app_env != "production",
    )

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(health.router)
    # Every site router goes through the terms gate (spec builder answer 6); the admin panel
    # (own session), /health and /media do not. tests/test_consent.py walks the route table.
    gated = [TermsGate]
    for module in (
        pages,
        legal,
        consent,
        auth,
        account,
        notifications,
        telegram,
        master,
        portfolio,
        profile,
        imported,
        claims,
        search,
        requests,
        reviews,
        chat,
        feed,
        complaints,
        support,
        still_here,
    ):
        app.include_router(module.router, dependencies=gated)
    app.include_router(media.router)
    # Fetched by the browser on its own (manifest, service worker, offline page): no gate, no
    # dependencies at all, nothing user-specific (week 11 PWA).
    app.include_router(pwa.router)
    app.include_router(robots.router, dependencies=gated)
    app.include_router(sitemap.router, dependencies=gated)
    app.include_router(admin.router)
    # Last: `/<city>/<specialty>` would otherwise shadow any two-segment path (spec D4).
    app.include_router(seo.router, dependencies=gated)
    app.add_exception_handler(CSRFError, csrf_failed)
    app.add_exception_handler(TermsNotAccepted, consent.terms_required)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, invalid_input)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_error)  # type: ignore[arg-type]
    return app


ADMIN_PREFIX = "/admin"  # app.web.admin.deps.panel_router


def _is_page(request: Request) -> bool:
    """A browser loading a page or posting a form: not HTMX, not a client asking for JSON."""
    if "hx-request" in request.headers:
        return False
    accept = request.headers.get("accept", "")
    return "application/json" not in accept or "text/html" in accept


def _is_admin_path(request: Request) -> bool:
    path = request.url.path
    return path == ADMIN_PREFIX or path.startswith(ADMIN_PREFIX + "/")


def invalid_input(request: Request, exc: RequestValidationError) -> Response:
    """A path id that cannot be a row (not a number, below 1, past the column's range) names a
    page that does not exist: a page request gets the site's 404, not FastAPI's JSON 422. Bad
    form or query values, HTMX and JSON clients keep the 422 (week 8-10 follow-up)."""
    on_path = any(error.get("loc", ())[:1] == ("path",) for error in exc.errors())
    if not on_path or not _is_page(request):
        # FastAPI's own answer, unchanged.
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(exc.errors())})
    if _is_admin_path(request):
        # The admin panel's own 404 (`admin.deps.not_found`), not the site's page with the site
        # header and footer. `require_admin` has already run, so only an admin gets here.
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    return _site_not_found(request)


def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    """An address no route knows gets the site's 404 page. `/admin` for anyone without an admin
    session gets the very same page, so the panel is never revealed (R-029 #3). Other errors,
    HTMX and JSON clients, media and static files keep the framework's own answer."""
    path = request.url.path
    asset = path.startswith(("/media/", "/static/"))
    # An admin at work keeps the panel's own 404 (week 11, PR C review M5).
    in_panel = getattr(request.state, "admin_panel", False)
    if exc.status_code == 404 and _is_page(request) and not asset and not in_panel:
        return _site_not_found(request)
    return JSONResponse(
        status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers
    )


def _site_not_found(request: Request) -> Response:
    # The page header shows who is signed in; a failed lookup only costs that. The session comes
    # from the same `get_db` provider the routes use (tests override it).
    provider = request.app.dependency_overrides.get(get_db, get_db)
    opened = provider()
    sessions = opened if isinstance(opened, Iterator) else iter([opened])
    try:
        try:
            user = current_user(request, next(sessions))
        except Exception:  # the 404 page must render even without the database
            user = None
        return not_found_page(request, user)
    finally:
        if hasattr(sessions, "close"):
            sessions.close()  # get_db's cleanup: the session closes without a commit


def csrf_failed(request: Request, exc: CSRFError) -> HTMLResponse:
    """A form whose token is missing or wrong: say so in words, never a bare 403."""
    return render(
        request,
        "pages/auth/notice.html",
        status=403,
        title_key="error.csrf_title",
        text_key="error.csrf",
        link=None,
    )
