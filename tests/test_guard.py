"""The guard in front of the site (R-033): site bans, the scanner trap and the flood limit.

`visitor(ip)` is a browser at that address: the test client sets the connection address, which
is what the site sees behind Caddy in production.
"""

import asyncio
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core import guard
from app.core.config import get_settings
from app.core.db import get_db, get_sessionmaker
from app.main import create_app
from app.services import ip_bans
from app.services.ip_bans import SITE
from app.web.robots import robots_txt
from tests.test_consent import _concrete, _routes

pytestmark = pytest.mark.usefixtures("clean_auth")

SEED_DATA = Path(__file__).parents[1] / "app" / "seed" / "data"
SCANNER = "8.8.8.8"
NEIGHBOUR = "9.9.9.9"
PROBES = ("/wp-login.php", "/.env", "/phpmyadmin/")


@pytest.fixture
def app(settings):  # type: ignore[no-untyped-def]
    return create_app(settings)


def visitor(app, ip: str, **headers: str) -> TestClient:  # type: ignore[no-untyped-def]
    return TestClient(app, client=(ip, 50000), follow_redirects=False, headers=headers)


def scan(client: TestClient) -> list[int]:
    return [client.get(path).status_code for path in PROBES]


# --- which paths are a trap -------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/wp-login.php",
        "/WP-LOGIN.PHP",
        "/blog/wp-login.php",
        "/index.php/admin",
        "/wp-admin/",
        "/wp-json/wp/v2/users",
        "/wordpress",
        "/.env",
        "/.env.production",
        "/api/.env",
        "/.git/config",
        "/phpmyadmin",
        "/phpMyAdmin-5.1/index",
        "/pma/",
        "/administrator/",
        "/cgi-bin/luci",
        "/xmlrpc.php",
        "/adminer",
        "/.aws/credentials",
        "/old/backup.sql",
        "/login.aspx",
        "//.env",
    ],
)
def test_other_softwares_paths_are_a_trap(path: str) -> None:
    assert guard.is_trap(path)


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/admin",
        "/admin/signin",
        "/admin/enter/x",
        "/login",
        "/signin",
        "/register",
        "/wp",
        "/.well-known/security.txt",
        "/robots.txt",
        "/favicon.ico",
        "/sitemap.xml",
        "/m/wp-master",
        "/m/php",
        "/environment",
        "/static/css/app.css",
        "/apple-touch-icon.png",
        "/dushanbe/plitka",
    ],
)
def test_paths_a_visitor_may_open_are_not(path: str) -> None:
    assert not guard.is_trap(path)


def test_no_route_of_the_site_is_a_trap(app) -> None:  # type: ignore[no-untyped-def]
    paths = [_concrete(r.path) for r in _routes(app.routes)]
    # City pages (`/<city>/<specialty>`) take their first segment from the reference data.
    places = json.loads((SEED_DATA / "places.json").read_text())
    cities = re.findall(r'"slug": "([^"]+)"', json.dumps(places))
    assert len(paths) > 100 and len(cities) > 5
    assert [p for p in [*paths, *(f"/{c}" for c in cities)] if guard.is_trap(p)] == []


# --- bans -------------------------------------------------------------------------------------


def test_the_third_probe_bans_the_scanner_from_the_whole_site(app) -> None:  # type: ignore[no-untyped-def]
    scanner = visitor(app, SCANNER)
    assert scan(scanner) == [404, 404, 403]
    page = scanner.get("/")
    assert page.status_code == 403
    assert "Доступ" in page.text and "Дастрасӣ" in page.text
    assert 0 < int(page.headers["retry-after"]) <= 3600
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-content-type-options"] == "nosniff"
    assert scanner.post("/signin", data={}).status_code == 403
    assert scanner.get("/static/css/app.css").status_code == 403


def test_someone_else_is_not_touched_by_the_scanners_ban(app) -> None:  # type: ignore[no-untyped-def]
    scan(visitor(app, SCANNER))
    assert visitor(app, NEIGHBOUR).get("/").status_code == 200
    assert visitor(app, NEIGHBOUR).get("/signin").status_code == 200


def test_two_probes_are_forgiven(app) -> None:  # type: ignore[no-untyped-def]
    scanner = visitor(app, SCANNER)
    scanner.get("/.env")
    scanner.get("/wp-login.php")
    assert scanner.get("/").status_code == 200


def test_the_ban_survives_a_restart_of_the_site(app, settings) -> None:  # type: ignore[no-untyped-def]
    scan(visitor(app, SCANNER))
    assert visitor(create_app(settings), SCANNER).get("/").status_code == 403


def test_a_ban_ends_by_itself(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    scanner = visitor(app, SCANNER)
    scan(scanner)
    later = guard.utcnow() + timedelta(hours=1, seconds=1)
    monkeypatch.setattr(guard, "utcnow", lambda: later)
    assert scanner.get("/").status_code == 200


def test_a_lifted_ban_is_noticed_within_seconds(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    scanner = visitor(app, SCANNER)
    scan(scanner)
    with get_sessionmaker()() as db:
        ip_bans.lift(db, SCANNER)
        db.commit()
    clock = guard.monotonic() + guard.REFRESH_SECONDS + 1
    monkeypatch.setattr(guard, "monotonic", lambda: clock)
    assert scanner.get("/").status_code == 200


def test_a_hidden_picture_on_another_site_cannot_ban_our_visitor(app) -> None:  # type: ignore[no-untyped-def]
    """<img src="https://ustoiman.tj/.env"> on someone's page: the victim's browser asks for it."""
    victim = visitor(app, SCANNER, **{"Sec-Fetch-Site": "cross-site"})
    assert scan(victim) + scan(victim) == [404] * 6
    assert visitor(app, SCANNER).get("/").status_code == 200


def test_a_hidden_picture_cannot_ban_an_old_phone_either(app) -> None:  # type: ignore[no-untyped-def]
    """Safari before 16.4 sends no Sec-Fetch-Site, but it still says that it wants a picture."""
    victim = visitor(app, SCANNER, Accept="image/webp,image/avif,image/*;q=0.8,video/*;q=0.8")
    assert scan(victim) + scan(victim) == [404] * 6


def test_honest_search_robots_are_told_to_keep_out_of_the_trap() -> None:
    """Links to these paths on other sites must not get a search robot banned."""
    rules = robots_txt(production=True).splitlines()
    for rule in ("/*.php", "/wp-", "/.env", "/phpmyadmin", "/administrator"):
        assert f"Disallow: {rule}" in rules


def test_a_ban_added_while_the_list_is_being_read_is_kept(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    middleware = guard.GuardMiddleware(app=None)  # type: ignore[arg-type]
    until = guard.utcnow() + timedelta(hours=1)
    middleware._bans = {"lifted": until, "again": until}

    def slow_read(_app: object) -> dict:  # type: ignore[type-arg]
        middleware._bans["fresh"] = until
        middleware._bans["again"] = until + timedelta(hours=23)
        return {}

    monkeypatch.setattr(guard, "_read_bans", slow_read)
    asyncio.run(middleware._refresh(None))
    assert middleware._bans == {"fresh": until, "again": until + timedelta(hours=23)}


@pytest.mark.parametrize("ip", ["testclient", "172.30.0.1", "127.0.0.1"])
def test_our_own_proxy_is_never_banned(app, ip: str) -> None:  # type: ignore[no-untyped-def]
    proxy = visitor(app, ip)
    assert scan(proxy) + scan(proxy) == [404] * 6
    assert proxy.get("/").status_code == 200


def test_a_forged_forwarded_header_bans_nobody_else(app) -> None:  # type: ignore[no-untyped-def]
    scan(visitor(app, SCANNER, **{"X-Forwarded-For": NEIGHBOUR}))
    assert visitor(app, NEIGHBOUR).get("/").status_code == 200
    assert visitor(app, SCANNER).get("/").status_code == 403


def test_health_checks_answer_even_a_banned_address(app) -> None:  # type: ignore[no-untyped-def]
    scanner = visitor(app, SCANNER)
    scan(scanner)
    assert scanner.get("/health").status_code == 200
    assert scanner.get("/health/ready").status_code == 200


def test_the_site_stays_open_when_the_bans_cannot_be_read(app, caplog) -> None:  # type: ignore[no-untyped-def]
    def broken():  # type: ignore[no-untyped-def]
        raise RuntimeError("password=hunter2")
        yield

    app.dependency_overrides[get_db] = broken
    scanner = visitor(app, SCANNER)
    assert scan(scanner) == [404] * 3
    assert scanner.get("/static/css/none.css").status_code == 404
    assert "ban" in caplog.text and "RuntimeError" in caplog.text
    assert "hunter2" not in caplog.text and SCANNER not in caplog.text


def test_the_ban_is_logged_without_the_address(app, caplog) -> None:  # type: ignore[no-untyped-def]
    with caplog.at_level("INFO", logger="app.core.guard"):
        scan(visitor(app, SCANNER))
    records = [r.getMessage() for r in caplog.records if r.name == "app.core.guard"]
    assert any("banned" in message for message in records)
    assert not any(SCANNER in message for message in records)


# --- flood limit ------------------------------------------------------------------------------


def test_a_flood_gets_429_until_the_next_minute(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(guard, "REQUESTS_PER_MINUTE", 3)
    clock = [6000.0]
    monkeypatch.setattr(guard, "monotonic", lambda: clock[0])
    flood = visitor(app, SCANNER)
    assert [flood.get("/robots.txt").status_code for _ in range(5)] == [200] * 3 + [429] * 2
    answer = flood.get("/robots.txt")
    assert "Слишком много" in answer.text and 0 < int(answer.headers["retry-after"]) <= 60
    assert visitor(app, NEIGHBOUR).get("/robots.txt").status_code == 200
    clock[0] += 60
    assert flood.get("/robots.txt").status_code == 200


def test_search_has_a_smaller_limit_of_its_own(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(guard, "SEARCHES_PER_MINUTE", 2)
    monkeypatch.setattr(guard, "monotonic", lambda: 6000.0)
    client = visitor(app, SCANNER)
    assert [client.get("/search").status_code for _ in range(3)] == [200, 200, 429]
    assert client.get("/robots.txt").status_code == 200


def test_static_files_and_health_are_not_counted(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(guard, "REQUESTS_PER_MINUTE", 1)
    monkeypatch.setattr(guard, "monotonic", lambda: 6000.0)
    client = visitor(app, SCANNER)
    for _ in range(3):
        assert client.get("/static/css/none.css").status_code == 404
        assert client.get("/health").status_code == 200
    assert client.get("/robots.txt").status_code == 200


def test_the_limits_agreed_with_the_owner() -> None:
    assert (guard.REQUESTS_PER_MINUTE, guard.SEARCHES_PER_MINUTE) == (600, 120)
    assert (ip_bans.PROBE_LIMIT, ip_bans.SIGNIN_LIMIT, ip_bans.ADMIN_LIMIT) == (3, 20, 5)


# --- the staging address header ---------------------------------------------------------------


def test_the_guard_counts_the_same_address_as_the_other_limits(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("CLIENT_IP_HEADER", "CF-Connecting-IP")
    get_settings.cache_clear()
    scan(visitor(app, "10.0.0.1", **{"CF-Connecting-IP": SCANNER}))
    with get_sessionmaker()() as db:
        keys = [row[0] for row in db.execute(text("SELECT key_hash FROM ip_bans"))]
    assert keys == [ip_bans.ban_key(SITE, SCANNER)]
