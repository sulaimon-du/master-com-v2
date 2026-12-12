"""Cap request bodies before anything parses them.

Starlette spools every multipart file part to a temp file with no total limit, and FastAPI parses
the body before any dependency (sign-in, CSRF, feature flags) runs. Without a cap, an anonymous
client could fill the disk. This pure-ASGI middleware refuses an oversized Content-Length with 413
before the body is read, and counts the bytes of bodies that have no (or a false) length.

A cap above 64 KB is given only to requests with a live session (the admin session for the CSV
import), week 12 A4: otherwise anyone could make the server spool up to 100 MB per request before
sign-in and CSRF are checked. The cookie is looked up (one indexed, read-only query, only on the
upload routes), because a made-up cookie value costs an attacker nothing. The route still checks
the session itself.
"""

import re
from collections.abc import Mapping

from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings
from app.core.db import get_db
from app.models.request import MAX_REQUEST_PHOTOS
from app.services.auth import session_alive
from app.services.images import MAX_UPLOAD_BYTES
from app.web.cookies import ADMIN, SESSION, cookie_name

CHECKED_METHODS = {"POST", "PUT", "PATCH"}
DEFAULT_CAP = 64 * 1024
# One image plus multipart framing and the other form fields.
UPLOAD_REQUEST_CAP = MAX_UPLOAD_BYTES + 64 * 1024
# Portfolio forms take several photos at once: the route refuses more than this many files, and
# the body cap is that many full-size files plus framing.
MAX_FILES_PER_UPLOAD = 10
MULTI_UPLOAD_REQUEST_CAP = MAX_FILES_PER_UPLOAD * MAX_UPLOAD_BYTES + 64 * 1024
# A request (and a chat message) takes up to 4 photos: that many full-size files plus framing.
REQUEST_UPLOAD_REQUEST_CAP = MAX_REQUEST_PHOTOS * MAX_UPLOAD_BYTES + 64 * 1024
# Single-image routes (prefixes) and multi-image routes (patterns); extend when routes are added.
UPLOAD_PATH_PREFIXES = ("/master/avatar",)
MULTI_UPLOAD_PATHS = (
    re.compile(r"/master/portfolio/collections/[0-9]+/photos"),
    re.compile(r"/master/onboarding/collection"),
)
# A request's photos and a chat message's photos: both up to four.
REQUEST_UPLOAD_PATHS = (
    re.compile(r"/requests/[0-9]+/photos"),
    re.compile(r"/requests/[0-9]+/chat/[0-9]+/photos"),
)


# The admin's CSV upload (Task 10): the service refuses a file over 2 MB in words, so the body
# cap is twice that plus framing; only a much bigger body gets this middleware's plain 413.
# Not tied to UPLOADS_ENABLED (no image storage involved). Kept equal to imports.MAX_BYTES by a
# test rather than imported, so this module does not load the import service (it uses only
# `auth.session_alive`, for the live-session check).
IMPORT_CSV_BYTES = 2 * 1024 * 1024
IMPORT_UPLOAD_PATH = "/admin/imports"
IMPORT_REQUEST_CAP = 2 * IMPORT_CSV_BYTES + 64 * 1024


def is_upload_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in UPLOAD_PATH_PREFIXES)


def is_multi_upload_path(path: str) -> bool:
    return any(pattern.fullmatch(path) for pattern in MULTI_UPLOAD_PATHS)


def is_request_upload_path(path: str) -> bool:
    return any(pattern.fullmatch(path) for pattern in REQUEST_UPLOAD_PATHS)


def _session_cookie(path: str, cookies: Mapping[str, str]) -> tuple[str, str]:
    """(kind, cookie value) of the session a big body on `path` needs."""
    settings = get_settings()
    if path == IMPORT_UPLOAD_PATH:
        return "admin", cookies.get(cookie_name(ADMIN, settings), "")
    return "site", cookies.get(cookie_name(SESSION, settings), "")


def _session_alive(app: object, kind: str, raw: str) -> bool:
    """Look the cookie up with the routes' own database dependency (so an override, as in
    tests, applies here too). Read-only; the session is closed without a commit."""
    overrides = getattr(app, "dependency_overrides", {})
    made = overrides.get(get_db, get_db)()
    if isinstance(made, Session):
        return session_alive(made, raw, kind=kind)
    try:
        return session_alive(next(made), raw, kind=kind)
    finally:
        made.close()


def request_cap(path: str, cookies: Mapping[str, str]) -> int:
    """The cap for `path`, assuming the session cookie (if any) is live; the middleware then
    checks it before allowing more than `DEFAULT_CAP`."""
    settings = get_settings()
    if path == IMPORT_UPLOAD_PATH:
        return IMPORT_REQUEST_CAP if cookies.get(cookie_name(ADMIN, settings)) else DEFAULT_CAP
    # With uploads off the upload routes answer 404, so nobody gets to send them big bodies.
    # Without a session cookie they answer a redirect to sign-in: no big body either.
    if not settings.uploads_enabled or not cookies.get(cookie_name(SESSION, settings)):
        return DEFAULT_CAP
    if is_request_upload_path(path):
        return REQUEST_UPLOAD_REQUEST_CAP
    if is_multi_upload_path(path):
        return MULTI_UPLOAD_REQUEST_CAP
    return UPLOAD_REQUEST_CAP if is_upload_path(path) else DEFAULT_CAP


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in CHECKED_METHODS:
            await self.app(scope, receive, send)
            return
        cookies = _cookies(scope)
        cap = request_cap(scope["path"], cookies)
        if cap > DEFAULT_CAP:
            kind, raw = _session_cookie(scope["path"], cookies)
            alive = await run_in_threadpool(_session_alive, scope.get("app"), kind, raw)
            if not alive:
                cap = DEFAULT_CAP
        for name, value in scope["headers"]:
            if name == b"content-length":
                try:
                    too_big = int(value) > cap
                except ValueError:
                    too_big = True
                if too_big:
                    await _too_large(send)
                    return
        seen = 0
        tripped = False
        started = False

        async def counting_receive() -> Message:
            nonlocal seen, tripped
            if tripped:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > cap:
                    tripped = True
                    return {"type": "http.disconnect"}
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except Exception:
            if not (tripped and not started):
                raise
        if tripped and not started:
            await _too_large(send)


def _cookies(scope: Scope) -> dict[str, str]:
    for name, value in scope["headers"]:
        if name == b"cookie":
            return cookie_parser(value.decode("latin-1"))
    return {}


async def _too_large(send: Send) -> None:
    body = b"Request body too large"
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
