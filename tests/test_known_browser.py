"""A ban looks at the address and the browser together (R-033): the browser mark and its use."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.time import utcnow
from app.main import create_app
from app.services import ip_bans, known_browser
from app.services.email import get_email_sender
from app.services.ip_bans import SIGNIN, SITE
from app.web.cookies import KNOWN, cookie_name
from tests.support import make_user, post, sign_in

pytestmark = pytest.mark.usefixtures("clean_auth")

SHARED = "8.8.8.8"  # one mobile operator address: the scanner and its neighbours
PROBES = ("/wp-login.php", "/.env", "/phpmyadmin/")
MARK = "mc_known"
PAGE = {"Accept": "text/html,application/xhtml+xml"}
CLOSED = "Вход по паролю с вашего адреса закрыт до"


@pytest.fixture
def app(settings, outbox):  # type: ignore[no-untyped-def]
    app = create_app(settings)
    app.dependency_overrides[get_email_sender] = lambda: outbox
    return app


def browser(app, ip: str = SHARED) -> TestClient:  # type: ignore[no-untyped-def]
    return TestClient(app, client=(ip, 50000), follow_redirects=False, headers=PAGE)


def scan(client: TestClient) -> list[int]:
    return [client.get(path).status_code for path in PROBES]


def press_continue(client: TestClient, next_url: str = "/"):  # type: ignore[no-untyped-def]
    """What the button does: the page has set the CSRF cookie, the form sends it back."""
    assert client.get("/").status_code == 403
    data = {"csrf_token": client.cookies["mc_csrf"], "next": next_url}
    return client.post("/continue", data=data)


def ban(scope: str, ip: str = SHARED) -> None:
    with get_sessionmaker()() as db:
        ip_bans.strike(db, scope, ip)
        db.commit()


def is_banned(scope: str, ip: str = SHARED) -> bool:
    with get_sessionmaker()() as db:
        return ip_bans.banned_until(db, scope, ip) is not None


# --- the mark ---------------------------------------------------------------------------------


def test_a_mark_is_read_back_and_names_no_account_in_plain_text(settings) -> None:  # type: ignore[no-untyped-def]
    value = known_browser.sign(user_id=987654)
    mark = known_browser.read(value)
    assert mark is not None and mark.knows(987654) and not mark.knows(987655)
    assert "987654" not in value


def test_a_mark_without_an_account_knows_nobody(settings) -> None:  # type: ignore[no-untyped-def]
    mark = known_browser.read(known_browser.sign())
    assert mark is not None and not mark.knows(0) and not mark.knows(1)


def test_every_browser_gets_its_own_mark(settings) -> None:  # type: ignore[no-untyped-def]
    first, second = (known_browser.read(known_browser.sign(user_id=1)) for _ in range(2))
    assert first is not None and second is not None and first.id != second.id


def test_a_forged_changed_or_old_mark_is_nothing(settings) -> None:  # type: ignore[no-untyped-def]
    value = known_browser.sign(user_id=1)
    browser_id, account, issued, tag = value.split(".")
    other = known_browser.sign(user_id=2).split(".")[1]
    for bad in (
        None,
        "",
        "x",
        "a.b.c.d",
        "....",
        value + "0",
        f"{browser_id}.{other}.{issued}.{tag}",
        f"{'0' * len(browser_id)}.{account}.{issued}.{tag}",
        f"{browser_id}.{account}.{int(issued) + 1}.{tag}",
        f"{browser_id}.{account}.{'9' * 400}.{tag}",
        "é" * 40,
    ):
        assert known_browser.read(bad) is None
    assert known_browser.read(value, now=utcnow() + known_browser.TTL + timedelta(1)) is None
    assert known_browser.read(value, now=utcnow() - timedelta(1)) is None


# --- the ban from the whole site ----------------------------------------------------------------


def test_a_neighbour_presses_continue_and_gets_in(app) -> None:  # type: ignore[no-untyped-def]
    assert scan(browser(app)) == [404, 404, 403]
    neighbour = browser(app)
    page = neighbour.get("/search?q=плитка")
    assert page.status_code == 403
    assert "Продолжить" in page.text and 'action="/continue"' in page.text
    assert 'value="/search?q=' in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "default-src 'self'" in page.headers["content-security-policy"]
    passed = press_continue(neighbour, "/search?q=1")
    assert passed.status_code == 303 and passed.headers["location"] == "/search?q=1"
    assert neighbour.get("/").status_code == 200
    # Nobody else's ban is lifted by it.
    assert browser(app).get("/").status_code == 403


def test_the_page_has_its_styles(app) -> None:  # type: ignore[no-untyped-def]
    scan(browser(app))
    assert browser(app).get("/static/css/none.css").status_code == 404  # served, not refused


def test_a_program_gets_plain_text_and_no_button(app) -> None:  # type: ignore[no-untyped-def]
    scan(browser(app))
    answer = TestClient(app, client=(SHARED, 1), headers={"Accept": "*/*"}).get("/")
    assert answer.status_code == 403
    assert answer.headers["content-type"].startswith("text/plain")


def test_the_button_needs_the_form_token(app) -> None:  # type: ignore[no-untyped-def]
    scan(browser(app))
    neighbour = browser(app)
    neighbour.get("/")
    assert neighbour.post("/continue", data={"next": "/"}).status_code == 403
    assert MARK not in neighbour.cookies


def test_continue_never_leads_to_another_site(app) -> None:  # type: ignore[no-untyped-def]
    scan(browser(app))
    assert press_continue(browser(app), "//evil.example/").headers["location"] == "/"


def test_a_marked_browser_that_scans_is_banned_itself_and_alone(app) -> None:  # type: ignore[no-untyped-def]
    scan(browser(app))
    scanner = browser(app)
    press_continue(scanner)
    honest = browser(app)
    press_continue(honest)
    assert scan(scanner) == [404, 404, 403]
    page = scanner.get("/")
    assert page.status_code == 403 and "/continue" not in page.text
    assert scanner.get("/static/css/none.css").status_code == 403
    data = {"csrf_token": scanner.cookies["mc_csrf"], "next": "/"}
    assert scanner.post("/continue", data=data).status_code == 403
    assert honest.get("/").status_code == 200


def test_a_marked_scanner_does_not_ban_its_address(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    scanner = browser(app)
    assert sign_in(scanner).status_code == 303
    assert scan(scanner) == [404, 404, 403]
    assert not is_banned(SITE)
    assert browser(app).get("/").status_code == 200


def test_pressing_continue_again_keeps_the_same_mark(app) -> None:  # type: ignore[no-untyped-def]
    """Otherwise two probes, a press, two probes... would never add up."""
    scan(browser(app))
    client = browser(app)
    press_continue(client)
    before = client.cookies[MARK]
    assert post(client, "/continue", {"next": "/"}).status_code == 303
    assert client.cookies[MARK] == before


def test_who_signed_in_before_the_ban_notices_nothing(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    member = browser(app)
    assert sign_in(member).status_code == 303
    scan(browser(app))
    assert member.get("/").status_code == 200


# --- the ban from the password sign-in ----------------------------------------------------------


def test_a_browser_that_signed_in_before_still_signs_in_by_password(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    member = browser(app)
    sign_in(member)
    post(member, "/signout", {})
    ban(SIGNIN)
    assert sign_in(member).status_code == 303
    closed = sign_in(browser(app))
    assert closed.status_code == 429 and CLOSED in closed.text


def test_but_only_to_its_own_account(app) -> None:  # type: ignore[no-untyped-def]
    """An attacker with an account of their own must not get around the ban."""
    make_user("attacker@example.com")
    make_user("victim@example.com")
    attacker = browser(app)
    sign_in(attacker, "attacker@example.com")
    ban(SIGNIN)
    for email in ("victim@example.com", "nobody@example.com"):
        closed = sign_in(attacker, email)
        assert closed.status_code == 429 and CLOSED in closed.text


def test_the_continue_button_does_not_open_the_password_sign_in(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    ban(SITE)
    ban(SIGNIN)
    client = browser(app)
    press_continue(client)
    assert CLOSED in sign_in(client).text


def test_forgetting_ones_own_password_does_not_ban_the_neighbours(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    member = browser(app)
    sign_in(member)
    with get_sessionmaker()() as db:
        for _ in range(ip_bans.SIGNIN_LIMIT - 1):
            ip_bans.count_signin_failure(db, SHARED)
        db.commit()
    assert sign_in(member, password="wrong horse 9").status_code == 401
    assert not is_banned(SIGNIN)
    assert sign_in(browser(app), password="wrong horse 9").status_code == 401
    assert is_banned(SIGNIN)


def test_only_the_last_account_of_a_shared_browser_passes(app) -> None:  # type: ignore[no-untyped-def]
    make_user("first@example.com")
    make_user("last@example.com")
    phone = browser(app)
    sign_in(phone, "first@example.com")
    sign_in(phone, "last@example.com")
    ban(SIGNIN)
    assert sign_in(phone, "first@example.com").status_code == 429
    assert sign_in(phone, "last@example.com").status_code == 303


def test_guessing_the_secret_admin_address_bans_a_marked_browser_alone(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ADMIN_ENTRY_KEY", "k" * 40)
    get_settings.cache_clear()
    make_user()
    guesser = browser(app)
    sign_in(guesser)
    for n in range(ip_bans.PROBE_LIMIT):
        assert guesser.get(f"/admin/enter/{n}").status_code == 404
    mark = known_browser.read(guesser.cookies[MARK])
    assert mark is not None and is_banned(SITE, ip_bans.browser_key(mark.id))
    assert not is_banned(SITE)


def test_the_mark_is_a_protected_cookie(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    header = sign_in(browser(app)).headers.get_list("set-cookie")
    mark = next(h for h in header if h.startswith(f"{MARK}="))
    assert "HttpOnly" in mark and "samesite=lax" in mark.lower()
    assert f"Max-Age={int(known_browser.TTL.total_seconds())}" in mark
    assert cookie_name(KNOWN, get_settings().model_copy(update={"app_env": "production"})) == (
        "__Host-mc_known"
    )
