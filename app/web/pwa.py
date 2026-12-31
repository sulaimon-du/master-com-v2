"""The installable site (week 11, spec Part 3 PWA and builder answer 10).

`/manifest.webmanifest`, `/sw.js` and `/offline` are fetched by the browser without anyone
asking for them, so they sit outside the terms gate (`app.main`) and take no dependencies at
all: no database, no session, no CSRF token. Nothing they return depends on who is signed in.
"""

import json
import os
import re
from functools import lru_cache, partial

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from app import __version__
from app.core.config import get_settings
from app.core.i18n import LANGS, translate
from app.web.deps import current_lang
from app.web.templating import TEMPLATES_DIR, templates

router = APIRouter(include_in_schema=False)

# Variant 11 (docs/design_tokens.md, R-014): the light surface and background. base.html's
# theme-color meta tags use the same values (light) and the dark surface.
THEME_COLOR = "#FFFFFF"
BACKGROUND_COLOR = "#FFFFFF"
CACHE_PREFIX = "ustoiman-"
OFFLINE = "/offline"
# What the SW stores on install besides the offline page: the files every page loads. Only
# `/offline` and `/static/` belong in the precache (tests/test_pwa.py). They are stored under
# their versioned URLs (`static_url`), the same ones the pages load.
PRECACHE_STATIC = (
    "/static/css/fonts.css",
    "/static/css/app.css",
    "/static/js/htmx.min.js",
    "/static/js/alpine-csp.min.js",
    "/static/js/sw-register.js",
    "/static/icons/ui.svg",
)
ICONS = (
    ("/static/icons/icon-192.png", "192x192", "any"),
    ("/static/icons/icon-512.png", "512x512", "any"),
    ("/static/icons/icon-maskable-512.png", "512x512", "maskable"),
)
# The browser re-checks these on every load; a deploy is seen at once.
REVALIDATE = {"Cache-Control": "no-cache"}


def cache_version() -> str:
    """The deploy commit, short: APP_COMMIT (set by the VPS image, week 12) or Render's
    RENDER_GIT_COMMIT; else the app version. Only [0-9A-Za-z] gets through."""
    raw = os.environ.get("APP_COMMIT") or os.environ.get("RENDER_GIT_COMMIT", "")
    commit = re.sub(r"[^0-9A-Za-z]", "", raw)[:7]
    return commit or __version__


def static_url(path: str, version: str | None = None) -> str:
    """`/static/...` with `?v=<cache_version>`: a deploy changes the URL, so neither the SW's
    stale-while-revalidate nor the browser cache can serve the previous CSS or JS (review I2)."""
    return f"{path}?v={version or cache_version()}"


def precache(version: str) -> list[str]:
    return [OFFLINE, *(static_url(path, version) for path in PRECACHE_STATIC)]


# Pages write `{{ url_for('static', path=...).path | versioned }}`.
templates.env.filters["versioned"] = static_url


@lru_cache
def _sw_source() -> str:
    return (TEMPLATES_DIR / "pwa" / "sw.js").read_text(encoding="utf-8")


def service_worker_js(version: str) -> str:
    # json.dumps writes JS string and array literals; `version` is already [0-9A-Za-z.].
    return (
        _sw_source()
        .replace("__CACHE_NAME__", json.dumps(CACHE_PREFIX + version))
        .replace("__PRECACHE__", json.dumps(precache(version)))
    )


@router.get("/manifest.webmanifest", name="manifest")
def manifest(request: Request) -> Response:
    lang = current_lang(request)
    name = get_settings().app_name
    body = {
        "id": "/",
        "name": name,
        "short_name": name,
        "description": translate(lang, "pwa.description"),
        "lang": lang,
        "start_url": "/?source=pwa",
        "scope": "/",
        "display": "standalone",
        "theme_color": THEME_COLOR,
        "background_color": BACKGROUND_COLOR,
        "icons": [
            {"src": src, "sizes": sizes, "type": "image/png", "purpose": purpose}
            for src, sizes, purpose in ICONS
        ],
    }
    return Response(
        json.dumps(body, ensure_ascii=False),
        media_type="application/manifest+json",
        headers=REVALIDATE,
    )


@router.get("/sw.js", name="service_worker")
def service_worker() -> Response:
    return Response(
        service_worker_js(cache_version()),
        media_type="application/javascript",
        headers={**REVALIDATE, "Service-Worker-Allowed": "/"},
    )


@router.get(OFFLINE, name="offline")
def offline(request: Request) -> HTMLResponse:
    """Shown by the SW when a page cannot load. Static only, in both languages: the SW keeps one
    copy, fetched without cookies, whatever language the visitor picks later."""
    context = {
        "app_name": get_settings().app_name,
        "texts": [(code, partial(translate, code)) for code in LANGS],
    }
    response = templates.TemplateResponse(request, "pwa/offline.html", context)
    response.headers.update(REVALIDATE)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response
