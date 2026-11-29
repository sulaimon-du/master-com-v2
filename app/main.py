import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api import health
from app.core.body_limit import BodyLimitMiddleware
from app.core.config import R2_VARS, Settings, get_settings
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
    support,
    telegram,
)
from app.web.csrf import CSRFError
from app.web.deps import TermsGate, TermsNotAccepted
from app.web.render import render

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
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
        # API docs only outside production.
        docs_url=None if settings.app_env == "production" else "/docs",
        redoc_url=None,
        openapi_url=None if settings.app_env == "production" else "/openapi.json",
    )
    app.add_middleware(
        SecurityHeadersMiddleware,
        hsts=settings.is_production_like,
        img_origin=settings.r2_public_origin,
        noindex=settings.app_env != "production",
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    # Added last, so it runs first: the body is capped before anything else sees it.
    app.add_middleware(BodyLimitMiddleware)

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
    return app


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
