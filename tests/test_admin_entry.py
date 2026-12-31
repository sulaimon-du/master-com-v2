"""The secret address of the admin sign-in (R-033): without it the panel does not exist."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.time import utcnow
from app.main import create_app
from app.services import admin_auth, ip_bans
from app.services.ip_bans import SITE
from tests.support import production_env, without_address

pytestmark = pytest.mark.usefixtures("clean_auth")

KEY = "3f" * 32
OTHER_KEY = "a7" * 32
IP = "8.8.8.8"
COOKIE = "admin_entry"
NOWHERE = "/admin/no-such-page"
HIDDEN = [
    ("GET", "/admin/signin"),
    ("POST", "/admin/signin"),
    ("HEAD", "/admin/signin"),
    ("PUT", "/admin/signin"),
    ("GET", "/admin/code"),
    ("POST", "/admin/code"),
    ("POST", "/admin/signout"),
    ("GET", "/admin/signout"),
    ("GET", "/admin/enter"),
    ("POST", f"/admin/enter/{KEY}"),
]


def use_key(monkeypatch, key: str) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ADMIN_ENTRY_KEY", key)
    get_settings.cache_clear()


@pytest.fixture
def browser(monkeypatch) -> TestClient:  # type: ignore[no-untyped-def]
    use_key(monkeypatch, KEY)
    return TestClient(create_app(get_settings()), client=(IP, 5000), follow_redirects=False)


@pytest.mark.parametrize(("method", "path"), HIDDEN)
def test_without_the_secret_link_the_admin_sign_in_does_not_exist(
    browser: TestClient, method: str, path: str
) -> None:
    answer = browser.request(method, path)
    browser.cookies.clear()  # both answers are a first visit
    unknown = browser.request(method, NOWHERE)
    assert answer.status_code == unknown.status_code == 404
    assert without_address(answer.text, path) == without_address(unknown.text, NOWHERE)
    names = [{c.split("=")[0] for c in r.headers.get_list("set-cookie")} for r in (answer, unknown)]
    assert names[0] == names[1] and COOKIE not in names[0]


@pytest.mark.parametrize("path", ["/admin/signin", "/admin/code", "/admin/signout"])
def test_a_broken_form_does_not_reveal_the_hidden_page(browser: TestClient, path: str) -> None:
    """The form is parsed before any dependency runs, so the check must come even earlier."""
    broken = {"Content-Type": "multipart/form-data"}
    answer = browser.post(path, content=b"x", headers=broken)
    unknown = browser.post(NOWHERE, content=b"x", headers=broken)
    assert answer.status_code == unknown.status_code == 404
    assert without_address(answer.text, path) == without_address(unknown.text, NOWHERE)


def test_a_neighbours_scan_does_not_lock_the_owner_out(browser: TestClient) -> None:
    """One mobile operator address serves many people: whoever scans from it bans the owner's
    phone too, but not a browser that has opened the secret address."""
    browser.get(f"/admin/enter/{KEY}")
    neighbour = TestClient(browser.app, client=(IP, 6000), follow_redirects=False)
    for path in ("/a.php", "/b.php", "/c.php"):
        neighbour.get(path)
    assert neighbour.get("/").status_code == 403
    assert browser.get("/").status_code == 200
    assert browser.get("/admin/signin").status_code == 200
    forged = {"Cookie": f"{COOKIE}=1.{'0' * 64}"}
    assert neighbour.get("/", headers=forged).status_code == 403


def test_without_a_key_no_cookie_passes_a_ban(settings) -> None:  # type: ignore[no-untyped-def]
    scanner = TestClient(create_app(settings), client=(IP, 6000), follow_redirects=False)
    for path in ("/a.php", "/b.php", "/c.php"):
        scanner.get(path)
    assert scanner.get("/", headers={"Cookie": f"{COOKIE}=1.x"}).status_code == 403


def test_the_secret_link_opens_the_sign_in_and_nothing_more(browser: TestClient) -> None:
    answer = browser.get(f"/admin/enter/{KEY}")
    assert answer.status_code == 303
    assert answer.headers["location"] == "/admin/signin"
    assert answer.headers["cache-control"] == "no-store"
    assert answer.headers["referrer-policy"] == "no-referrer"
    cookie = answer.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert f"max-age={30 * 24 * 3600}" in cookie
    assert KEY not in cookie
    assert browser.get("/admin/signin").status_code == 200
    assert browser.get("/admin").status_code == 404  # still not signed in


def test_the_cookie_is_host_only_and_secure_in_production(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    production_env(monkeypatch, ADMIN_ENTRY_KEY=KEY)
    try:
        client = TestClient(create_app(get_settings()), base_url="https://testserver")
        answer = client.get(f"/admin/enter/{KEY}", follow_redirects=False)
        cookie = answer.headers["set-cookie"]
        assert cookie.startswith("__Host-admin_entry=") and "Secure" in cookie
        assert client.get("/admin/signin").status_code == 200
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_a_wrong_key_is_404_and_three_of_them_ban_the_address(browser: TestClient) -> None:
    for _ in range(ip_bans.PROBE_LIMIT):
        answer = browser.get(f"/admin/enter/{OTHER_KEY}")
        assert answer.status_code == 404
        assert "Страница не найдена" in answer.text
    with get_sessionmaker()() as db:
        assert ip_bans.banned_until(db, SITE, IP) is not None


def test_a_picture_on_another_site_cannot_ban_with_wrong_keys(browser: TestClient) -> None:
    for _ in range(ip_bans.PROBE_LIMIT + 1):
        browser.get(f"/admin/enter/{OTHER_KEY}", headers={"Sec-Fetch-Site": "cross-site"})
    with get_sessionmaker()() as db:
        assert ip_bans.banned_until(db, SITE, IP) is None


@pytest.mark.parametrize("value", ["", "1", "1.x", "x.y.z", "99999999999999999999.aa", "é.é"])
def test_a_made_up_cookie_opens_nothing(browser: TestClient, value: str) -> None:
    raw = f"{COOKIE}={value}".encode()
    assert browser.get("/admin/signin", headers={"Cookie": raw}).status_code == 404


def test_changing_the_key_closes_the_door_for_old_cookies(browser: TestClient, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    browser.get(f"/admin/enter/{KEY}")
    use_key(monkeypatch, OTHER_KEY)
    assert browser.get("/admin/signin").status_code == 404


def test_the_cookie_ends_after_30_days_whatever_the_browser_keeps(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    use_key(monkeypatch, KEY)
    now = utcnow()
    value = admin_auth.sign_entry(now=now)
    assert admin_auth.entry_open(value, now=now + timedelta(days=29, hours=23))
    assert not admin_auth.entry_open(value, now=now + timedelta(days=30, seconds=1))
    assert not admin_auth.entry_open(value, now=now - timedelta(hours=1))  # from the future


def test_without_the_setting_the_sign_in_is_open_as_before(client: TestClient) -> None:
    assert get_settings().admin_entry_key is None
    assert client.get("/admin/signin").status_code == 200
    assert client.get(f"/admin/enter/{KEY}").status_code == 404


def test_the_key_must_be_long(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ADMIN_ENTRY_KEY", "short")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="admin_entry_key"):
        get_settings()


def test_only_the_site_refuses_to_start_without_the_key_in_production(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    production_env(monkeypatch, ADMIN_ENTRY_KEY=" ")
    settings = get_settings()
    assert "ADMIN_ENTRY_KEY" in (settings.startup_problem("web") or "")
    assert settings.startup_problem("worker") is None
    assert settings.startup_problem("bot") is None


def test_sentry_never_gets_the_key(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.core import monitoring

    use_key(monkeypatch, "short-words-but-long-enough:key.01")  # not caught as a random token
    try:
        monitoring.sentry_options(get_settings(), component="web")
        text = monitoring.redact("GET /admin/enter/short-words-but-long-enough:key.01 failed")
        assert "short-words" not in text and "key.01" not in text
    finally:
        monitoring._reset_for_tests()


def test_signing_in_renews_the_cookie(browser: TestClient, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A regular admin never has to look for the link again, and can always sign out."""
    browser.get(f"/admin/enter/{KEY}")
    browser.get("/admin/signin")
    token = browser.cookies.get("mc_csrf")
    browser.cookies.set("admin_challenge", admin_auth.sign_challenge(1))
    monkeypatch.setattr(admin_auth, "verify", lambda db, **kwargs: "session")
    answer = browser.post("/admin/code", data={"code": "123456", "csrf_token": token})
    assert answer.status_code == 303
    assert any(c.startswith("admin_entry=") for c in answer.headers.get_list("set-cookie"))
