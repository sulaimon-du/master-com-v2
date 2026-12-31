"""The first thing every request meets (R-033): bans, the scanner trap and the flood limit.

- A site ban looks at the address and the browser together (services/known_browser.py). On a
  banned address a browser without a mark gets a 403 page with "Continue", which marks it: a
  neighbour behind the same operator address gets in, a scanner does not press buttons. A marked
  browser that scans is banned itself, without its neighbours and without the button. The owner's
  browser, which has opened the secret admin address, always passes.
- A few requests for pages this site never had (`/wp-login.php`, `/.env`, `/phpmyadmin`...)
  ban who sent them: only a scanner looking for another product's sign-in asks for them.
- More than `REQUESTS_PER_MINUTE` from one address get 429 until the next minute.

Only public addresses are looked at. A private one means the site sees its own proxy instead of
the visitor, and then a ban or a shared limit would hit everybody. The address is the key every
other limiter uses (`deps.client_ip`), and it is never logged.

The current bans are kept in memory and read again every few seconds, so a request costs no
query; the counters live in memory too (the site runs one process, deploy/entrypoint.sh). When
the database does not answer, nobody is banned: the guard must never take the site down.
"""

import logging
import re
from datetime import datetime
from math import ceil
from time import monotonic

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import get_settings
from app.core.db import app_session
from app.core.i18n import LANGS, translate
from app.core.time import utcnow
from app.services import admin_auth, ip_bans
from app.web.cookies import ADMIN_ENTRY, cookie_name
from app.web.deps import client_ip, known, offender, sent_by_another_site
from app.web.render import render

log = logging.getLogger(__name__)

REQUESTS_PER_MINUTE = 600
SEARCHES_PER_MINUTE = 120
WINDOW_SECONDS = 60
# How soon a ban lifted by the owner's command (another process) is noticed.
REFRESH_SECONDS = 10
# The button's form (app/web/still_here.py).
CONTINUE_PATH = "/continue"

# Paths of other software. Checked per path segment, lower case. `/login`, `/admin` and
# `/.well-known` are not here: people and honest programs do ask for them.
_FILE_RE = re.compile(r".+\.(php\d?|phtml|aspx?|jspx?|cgi|sql|bak)")
_DOTFILE_RE = re.compile(r"\.(env|git|svn|hg|aws|ssh|htaccess|htpasswd|vscode|idea|ds_store)\b.*")
# As the first segment only: further on it may be a name a person chose (/m/<slug>).
_FIRST_RE = re.compile(
    r"wp-.*|wordpress|xmlrpc|php-?myadmin.*|pma|myadmin|adminer.*|administrator|cgi-bin"
    r"|actuator|server-status|_ignition"
)


def is_trap(path: str) -> bool:
    segments = [s for s in path.lower().split("/") if s]
    if not segments:
        return False
    return _FIRST_RE.fullmatch(segments[0]) is not None or any(
        _FILE_RE.fullmatch(s) or _DOTFILE_RE.fullmatch(s) for s in segments
    )


def _is_under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _is_owner(request: Request) -> bool:
    return admin_auth.passes_ban(request.cookies.get(cookie_name(ADMIN_ENTRY, get_settings())))


class GuardMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._bans: dict[str, datetime] = {}
        self._loaded_at: float | None = None
        self._minute = 0
        self._hits: dict[tuple[str, str], int] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _is_under(scope["path"], "/health"):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        ip = client_ip(request)
        if not ip_bans.bannable(ip):
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        await self._refresh(scope.get("app"))
        static = _is_under(path, "/static")
        if not static and self._flooding(ip, path):
            seconds = ceil(WINDOW_SECONDS - monotonic() % WINDOW_SECONDS)
            await _refuse("guard.flood", 429, seconds)(scope, receive, send)
            return
        who = offender(request)
        until = self._banned_until(who)
        if until is None and is_trap(path) and not sent_by_another_site(request):
            until = await self._count_probe(scope.get("app"), who)
        if until is None or _is_owner(request):
            await self.app(scope, receive, send)
            return
        # Without a mark the ban is the address's: this may be a neighbour.
        neighbour = known(request) is None
        pressed = request.method == "POST" and path == CONTINUE_PATH
        if neighbour and (static or pressed):
            await self.app(scope, receive, send)
            return
        seconds = max(1, ceil((until - utcnow()).total_seconds()))
        if "text/html" in request.headers.get("accept", ""):
            answer = await run_in_threadpool(_page, request, seconds, neighbour)
        else:
            answer = _refuse("guard.banned", 403, seconds)
        await answer(scope, receive, send)

    def _banned_until(self, who: str) -> datetime | None:
        until = self._bans.get(ip_bans.ban_key(ip_bans.SITE, who)) if self._bans else None
        return until if until is not None and until > utcnow() else None

    async def _refresh(self, app: object) -> None:
        """Read the bans again when the copy is old. The time is set first, so one request does
        it and a database that is down is asked only once per period."""
        if self._loaded_at is not None and monotonic() - self._loaded_at < REFRESH_SECONDS:
            return
        self._loaded_at = monotonic()
        before = dict(self._bans)
        try:
            bans = await run_in_threadpool(_read_bans, app)
            # A ban added while the list was being read may be missing from it.
            bans.update({k: v for k, v in self._bans.items() if before.get(k) != v})
            self._bans = bans
        except Exception as exc:
            # The type only: the text may quote the database address.
            log.warning("bans not read: %s", type(exc).__name__)

    async def _count_probe(self, app: object, who: str) -> datetime | None:
        try:
            until = await run_in_threadpool(_count_probe, app, who)
        except Exception as exc:
            log.warning("probe not counted, no ban: %s", type(exc).__name__)
            return None
        if until is not None:
            log.warning("a visitor was banned from the site for scanning")
            self._bans[ip_bans.ban_key(ip_bans.SITE, who)] = until
        return until

    def _flooding(self, ip: str, path: str) -> bool:
        minute = int(monotonic() // WINDOW_SECONDS)
        if minute != self._minute:
            self._minute = minute
            self._hits = {}
        over = self._count("all", ip) > REQUESTS_PER_MINUTE
        if _is_under(path, "/search"):
            over = self._count("search", ip) > SEARCHES_PER_MINUTE or over
        return over

    def _count(self, kind: str, ip: str) -> int:
        hits = self._hits.get((kind, ip), 0) + 1
        self._hits[(kind, ip)] = hits
        return hits


def _read_bans(app: object) -> dict[str, datetime]:
    with app_session(app) as db:
        return ip_bans.active(db, ip_bans.SITE)


def _count_probe(app: object, who: str) -> datetime | None:
    with app_session(app) as db:
        until = ip_bans.count_probe(db, who)
        db.commit()
        return until


def _refuse(key: str, status: int, retry_after: int) -> Response:
    """Plain text in both languages: no template, no cookie."""
    body = "\n".join(translate(lang, key) for lang in LANGS)
    headers = {"Cache-Control": "no-store", "Retry-After": str(retry_after)}
    return PlainTextResponse(body, status_code=status, headers=headers)


def _page(request: Request, retry_after: int, neighbour: bool) -> Response:
    """The same for a person: a neighbour of the offender gets the button. No database."""
    here = "/"
    if request.method == "GET":
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    response = render(
        request, "pages/banned.html", status=403, next_url=here if neighbour else None
    )
    response.headers["Retry-After"] = str(retry_after)
    return response
