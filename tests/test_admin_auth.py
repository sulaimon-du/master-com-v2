"""Admin sign-in: password, then a code from the Telegram bot (spec Part 1; Review Focus 1, 2).

Routes commit for real, so these tests start from empty account tables (`clean_auth`). The
worker step runs the real job runner with a fake Telegram transport that captures the code.
"""

import contextlib
import json
import logging
import re
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.models import Job
from app.models.admin import AdminAction, AdminLoginChallenge
from app.models.auth import AuthSession
from app.models.user import User
from app.services import admin_auth, auth, jobs, notifications, rate_limit, telegram_send
from app.web.robots import robots_txt
from tests.support import PASSWORD, csrf_token, make_user, post, production_env, sign_in

pytestmark = pytest.mark.usefixtures("clean_auth")

TOKEN = "123456:TEST-token-not-real"
ADMIN_EMAIL = "boss@example.com"
ADMIN_COOKIE = "admin"
CHALLENGE_COOKIE = "admin_challenge"
CODE_RE = re.compile(r"\b(\d{6})\b")


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def __call__(self, path: str, body: bytes) -> tuple[int, bytes]:
        self.sent.append(json.loads(body))
        return 200, b'{"ok": true}'

    def last_code(self) -> str:
        match = CODE_RE.search(self.sent[-1]["text"])
        assert match is not None
        return match.group(1)


@pytest.fixture
def tg(monkeypatch) -> FakeTelegram:  # type: ignore[no-untyped-def]
    fake = FakeTelegram()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    get_settings.cache_clear()
    monkeypatch.setattr(telegram_send, "transport", fake)
    notifications.install()
    return fake


def make_admin(email: str = ADMIN_EMAIL, *, telegram_id: int = 777001) -> int:
    user_id = make_user(email)
    with get_sessionmaker()() as db:
        user = db.get(User, user_id)
        assert user is not None
        user.is_admin = True
        user.telegram_id = telegram_id
        db.commit()
    return user_id


def run_worker() -> int:
    return jobs.run_once(get_sessionmaker(), jobs.new_worker_id())


def start(client: TestClient, email: str = ADMIN_EMAIL, password: str = PASSWORD):  # type: ignore[no-untyped-def]
    return post(client, "/admin/signin", {"email": email, "password": password})


def send_code(client: TestClient, code: str):  # type: ignore[no-untyped-def]
    return post(client, "/admin/code", {"code": code})


def sign_in_admin(client: TestClient, tg: FakeTelegram, email: str = ADMIN_EMAIL) -> str:
    """Full flow; returns the admin cookie value."""
    assert start(client, email).status_code == 303
    run_worker()
    response = send_code(client, tg.last_code())
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/admin"
    value = client.cookies.get(ADMIN_COOKIE)
    assert value
    return value


def count(model) -> int:  # type: ignore[no-untyped-def]
    with get_sessionmaker()() as db:
        return db.scalar(select(func.count()).select_from(model)) or 0


def admin_sessions() -> int:
    with get_sessionmaker()() as db:
        return (
            db.scalar(
                select(func.count()).select_from(AuthSession).where(AuthSession.kind == "admin")
            )
            or 0
        )


def last_challenge_id() -> int:
    with get_sessionmaker()() as db:
        value = db.scalar(select(func.max(AdminLoginChallenge.id)))
    assert value is not None
    return value


def wrong(code: str) -> str:
    return f"{(int(code) + 1) % 10**6:06d}"


# --- 404 for everyone without an admin session ------------------------------------------------


def _without_address(page: str, path: str) -> str:
    """The page without what differs on every request: its own address and the CSRF token."""
    page = page.replace(f"?next={path}", "?next=")
    return re.sub(r'"X-CSRF-Token": "[^"]*"', "", page)


PATHS = ("/admin", "/admin/", "/admin/anything", "/admin/users/1", "/admin/a/b/c")


@pytest.mark.parametrize("path", PATHS)
def test_guest_gets_404_everywhere(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 404
    # The same page as an unknown path that no site route takes: nothing reveals the panel.
    unknown = client.get("/no-such-page")
    assert unknown.status_code == 404
    assert response.headers["content-type"] == unknown.headers["content-type"]
    assert _without_address(response.text, path) == _without_address(unknown.text, "/no-such-page")
    assert client.post(path).status_code == 404


@pytest.mark.parametrize("path", PATHS)
def test_site_session_alone_gets_404_even_for_an_admin(
    client: TestClient, path: str, tg: FakeTelegram
) -> None:
    make_admin()
    assert sign_in(client, ADMIN_EMAIL).status_code == 303
    assert client.get("/account").status_code == 200
    assert client.get(path).status_code == 404


def test_non_admin_cannot_get_an_admin_session(client: TestClient, tg: FakeTelegram) -> None:
    make_user("plain@example.com")
    response = start(client, "plain@example.com")
    assert response.status_code == 401
    assert CHALLENGE_COOKIE not in client.cookies
    assert count(AdminLoginChallenge) == 0
    assert count(Job) == 0
    assert client.get("/admin").status_code == 404


def test_site_cookie_value_in_the_admin_cookie_is_not_an_admin_session(
    client: TestClient, tg: FakeTelegram
) -> None:
    make_admin()
    sign_in(client, ADMIN_EMAIL)
    site = client.cookies.get("mc_session")
    assert site
    client.cookies.set(ADMIN_COOKIE, site)
    assert client.get("/admin").status_code == 404


def test_admin_cookie_value_in_the_site_cookie_is_not_a_site_session(
    client: TestClient, tg: FakeTelegram
) -> None:
    make_admin()
    raw = sign_in_admin(client, tg)
    other = TestClient(client.app, follow_redirects=False)
    other.cookies.set("mc_session", raw)
    assert other.get("/account").status_code == 303


# --- the full flow ----------------------------------------------------------------------------


def test_full_flow_password_worker_code_dashboard(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    response = start(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/code"
    page = client.get("/admin/code")
    assert page.status_code == 200
    # No code exists before the worker runs.
    with get_sessionmaker()() as db:
        challenge = db.scalars(select(AdminLoginChallenge)).one()
        assert challenge.code_hmac is None
        job = db.scalars(select(Job).where(Job.kind == "admin_code")).one()
        assert job.payload == {"challenge_id": challenge.id}
        assert job.dedupe_key == f"admin_code:{challenge.id}"
    assert run_worker() == 1
    assert tg.sent[-1]["chat_id"] == 777001
    code = tg.last_code()
    with get_sessionmaker()() as db:
        stored = db.scalars(select(AdminLoginChallenge)).one().code_hmac
    assert stored is not None and code not in stored
    response = send_code(client, code)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin"
    dashboard = client.get("/admin")
    assert dashboard.status_code == 200
    assert code not in dashboard.text
    assert admin_sessions() == 1
    # Still 404 for unknown admin paths, signed in or not.
    assert client.get("/admin/anything").status_code == 404


def test_admin_cookie_flags(client: TestClient, tg: FakeTelegram, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    make_admin()
    assert start(client).status_code == 303
    run_worker()
    response = send_code(client, tg.last_code())
    cookies = response.headers.get_list("set-cookie")
    admin = next(c for c in cookies if c.startswith(f"{ADMIN_COOKIE}="))
    lowered = admin.lower()
    assert "httponly" in lowered and "samesite=strict" in lowered and "path=/" in lowered
    assert "max-age=28800" in lowered
    assert any(c.startswith("mc_csrf=") for c in cookies)  # CSRF token rotated
    # In staging/production it is `__Host-admin` and Secure.
    from app.web.cookies import ADMIN, cookie_name

    monkeypatch.setenv("APP_ENV", "staging")
    get_settings.cache_clear()
    assert cookie_name(ADMIN, get_settings()) == "__Host-admin"


def test_code_page_without_a_challenge_goes_back_to_sign_in(client: TestClient) -> None:
    response = client.get("/admin/code")
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/signin"
    client.cookies.set(CHALLENGE_COOKIE, "1.forged")
    assert client.get("/admin/code").status_code == 303
    csrf_token(client)
    assert send_code(client, "123456").status_code == 303


def test_signin_page_is_open_but_noindex(client: TestClient) -> None:
    page = client.get("/admin/signin")
    assert page.status_code == 200
    assert page.headers["x-robots-tag"].startswith("noindex")
    assert '<meta name="robots" content="noindex, nofollow">' in page.text


def test_admin_responses_carry_noindex_in_production(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.core.security_headers import SecurityHeadersMiddleware
    from app.main import create_app

    production_env(monkeypatch, site="https://ustoiman.example", SECRET_KEY="x" * 40)
    app = create_app(get_settings())
    assert any(m.cls is SecurityHeadersMiddleware for m in app.user_middleware)
    client = TestClient(app, base_url="http://localhost")
    assert client.get("/admin").headers["x-robots-tag"] == "noindex, nofollow"
    assert client.get("/admin/signin").headers["x-robots-tag"] == "noindex, nofollow"
    assert "x-robots-tag" not in client.get("/robots.txt").headers


def test_robots_disallows_admin() -> None:
    assert "Disallow: /admin\n" in robots_txt(production=True)


# --- wrong credentials look the same ----------------------------------------------------------


def test_wrong_password_unknown_email_and_non_admin_get_the_same_page(
    client: TestClient, tg: FakeTelegram
) -> None:
    make_admin()
    make_user("plain@example.com")
    make_user("blocked-admin@example.com", blocked=True)
    no_tg = make_user("notg@example.com")
    with get_sessionmaker()() as db:
        user = db.get(User, no_tg)
        assert user is not None
        user.is_admin = True
        db.commit()
    bodies = []
    for email, password in (
        (ADMIN_EMAIL, "wrong password 1"),
        ("nobody@example.com", PASSWORD),
        ("plain@example.com", PASSWORD),
        ("blocked-admin@example.com", PASSWORD),
        ("notg@example.com", PASSWORD),
    ):
        response = start(client, email, password)
        assert response.status_code == 401
        bodies.append(response.text.replace(email, "EMAIL"))
    assert len(set(bodies)) == 1
    assert count(AdminLoginChallenge) == 0


def test_signin_is_rate_limited_per_email_and_per_ip(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    for _ in range(5):
        assert start(client, password="wrong password 1").status_code == 401
    # Even the right password is refused now, without a challenge.
    assert start(client).status_code == 429
    assert count(AdminLoginChallenge) == 0
    # Another email from the same address: the per-IP counter is spent too.
    assert start(client, "other@example.com").status_code == 429


def test_code_tries_are_rate_limited_per_ip(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    with get_sessionmaker()() as db:
        for _ in range(admin_auth.CODE_IP_LIMIT):
            assert admin_auth.verify(db, ip="9.9.9.9", challenge_id=999, code="000000") is None
        with pytest.raises(admin_auth.AdminRateLimited):
            admin_auth.verify(db, ip="9.9.9.9", challenge_id=999, code="000000")
        db.rollback()


# --- brute force and replay (Review Focus 2) --------------------------------------------------


def test_five_wrong_codes_then_the_right_one_is_refused(
    client: TestClient, tg: FakeTelegram
) -> None:
    make_admin()
    start(client)
    run_worker()
    code = tg.last_code()
    for _ in range(5):
        assert send_code(client, wrong(code)).status_code == 401
    assert send_code(client, code).status_code == 401
    assert admin_sessions() == 0
    assert client.get("/admin").status_code == 404
    with get_sessionmaker()() as db:
        assert db.scalars(select(AdminLoginChallenge)).one().attempts == 5


def test_expired_code_is_refused(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    start(client)
    run_worker()
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE admin_login_challenges SET expires_at = now() - interval '1 s'"))
        db.commit()
    assert send_code(client, tg.last_code()).status_code == 401
    assert admin_sessions() == 0


def test_used_challenge_cannot_be_replayed(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    start(client)
    run_worker()
    code = tg.last_code()
    challenge_cookie = client.cookies.get(CHALLENGE_COOKIE)
    assert send_code(client, code).status_code == 303
    first = client.cookies.get(ADMIN_COOKIE)
    other = TestClient(client.app, follow_redirects=False)
    other.cookies.set(CHALLENGE_COOKIE, challenge_cookie or "")
    csrf_token(other)
    assert send_code(other, code).status_code == 401
    assert admin_sessions() == 1
    client.cookies.set(ADMIN_COOKIE, first or "")
    assert client.get("/admin").status_code == 200


def test_another_admins_challenge_is_refused(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    make_admin("second@example.com", telegram_id=777002)
    start(client)
    run_worker()
    mine = tg.last_code()
    other = TestClient(client.app, follow_redirects=False)
    start(other, "second@example.com")
    run_worker()
    theirs_id = last_challenge_id()
    # A browser that names the other admin's challenge with its own code: no session.
    with get_sessionmaker()() as db:
        assert admin_auth.verify(db, ip="1.1.1.1", challenge_id=theirs_id, code=mine) is None
        db.commit()
    # The challenge cookie is signed: it cannot be pointed at another challenge either.
    client.cookies.set(CHALLENGE_COOKIE, f"{theirs_id}.{'0' * 64}")
    assert send_code(client, mine).status_code == 303  # forged cookie: back to sign-in
    assert admin_sessions() == 0


def test_code_is_bound_to_its_challenge() -> None:
    assert admin_auth.code_hmac(1, "123456") != admin_auth.code_hmac(2, "123456")
    assert admin_auth.read_challenge(admin_auth.sign_challenge(5)) == 5
    assert admin_auth.read_challenge("5." + admin_auth.challenge_tag(6)) is None
    assert admin_auth.read_challenge("x.y") is None
    assert admin_auth.read_challenge(None) is None


def test_a_new_sign_in_spends_the_older_challenge(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    start(client)
    run_worker()
    old_code = tg.last_code()
    old_cookie = client.cookies.get(CHALLENGE_COOKIE)
    start(client)
    other = TestClient(client.app, follow_redirects=False)
    other.cookies.set(CHALLENGE_COOKIE, old_cookie or "")
    csrf_token(other)
    assert send_code(other, old_code).status_code == 401


def test_code_before_the_worker_sent_it_is_refused(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    start(client)
    assert send_code(client, "000000").status_code == 401
    assert admin_sessions() == 0


def test_admin_rights_removed_in_the_database_end_the_admin_session(
    client: TestClient, tg: FakeTelegram
) -> None:
    user_id = make_admin()
    sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET is_admin = false WHERE id = :id"), {"id": user_id})
        db.commit()
    assert client.get("/admin").status_code == 404
    assert admin_sessions() == 0


def test_admin_rights_lost_after_the_code_was_sent(client: TestClient, tg: FakeTelegram) -> None:
    user_id = make_admin()
    start(client)
    run_worker()
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET is_admin = false WHERE id = :id"), {"id": user_id})
        db.commit()
    assert send_code(client, tg.last_code()).status_code == 401
    assert admin_sessions() == 0


def test_worker_skips_expired_used_or_already_coded_challenges(tg: FakeTelegram) -> None:
    make_admin()
    with get_sessionmaker()() as db:
        challenge = admin_auth.start(db, ip="1.2.3.4", email=ADMIN_EMAIL, password=PASSWORD)
        assert challenge is not None
        challenge_id = challenge.id
        db.execute(text("UPDATE admin_login_challenges SET expires_at = now() - interval '1 s'"))
        db.commit()
    run_worker()
    assert tg.sent == []
    with get_sessionmaker()() as db:
        assert db.get(AdminLoginChallenge, challenge_id).code_hmac is None  # type: ignore[union-attr]
        admin_auth.handle_admin_code(db, {"challenge_id": "1"})  # malformed: ignored
        admin_auth.handle_admin_code(db, {})
    assert tg.sent == []


def test_failed_send_keeps_no_code_and_retries(tg: FakeTelegram, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    make_admin()

    def down(path: str, body: bytes) -> tuple[int, bytes]:
        raise telegram_send.NotSent

    monkeypatch.setattr(telegram_send, "transport", down)
    with get_sessionmaker()() as db:
        challenge = admin_auth.start(db, ip="1.2.3.4", email=ADMIN_EMAIL, password=PASSWORD)
        assert challenge is not None
        db.commit()
    run_worker()
    with get_sessionmaker()() as db:
        assert db.scalars(select(AdminLoginChallenge)).one().code_hmac is None
        job = db.scalars(select(Job).where(Job.kind == "admin_code")).one()
        assert job.done_at is None and job.last_error == "TelegramUnavailable"


# --- the code never leaks ---------------------------------------------------------------------


def test_code_never_in_logs_job_payloads_or_pages(
    client: TestClient, tg: FakeTelegram, caplog
) -> None:  # type: ignore[no-untyped-def]
    make_admin()
    caplog.set_level(logging.DEBUG)
    start(client)
    send_code(client, "000000")  # one wrong try before the code exists
    run_worker()
    code = tg.last_code()
    wrong_page = send_code(client, wrong(code))
    ok = send_code(client, code)
    dashboard = client.get("/admin")
    assert code not in caplog.text
    for response in (wrong_page, ok, dashboard):
        assert code not in response.text
        assert all(code not in value for value in response.headers.values())
    with get_sessionmaker()() as db:
        for job in db.scalars(select(Job)):
            assert code not in json.dumps(job.payload)
            assert code not in (job.last_error or "")
        dump = db.execute(text("SELECT row_to_json(c)::text FROM admin_login_challenges c"))
        assert all(code not in row for row in dump.scalars())
    # Failed attempts are logged without the email.
    assert ADMIN_EMAIL not in caplog.text


# --- sessions: rotation, sign-out, block, revoke (Review Focus 1) -----------------------------


def test_sign_in_again_ends_the_previous_admin_session(
    client: TestClient, tg: FakeTelegram
) -> None:
    make_admin()
    first = sign_in_admin(client, tg)
    other = TestClient(client.app, follow_redirects=False)
    second = sign_in_admin(other, tg)
    assert first != second
    stolen = TestClient(client.app, follow_redirects=False)
    stolen.cookies.set(ADMIN_COOKIE, first)
    assert stolen.get("/admin").status_code == 404
    assert other.get("/admin").status_code == 200
    assert admin_sessions() == 1


def test_site_sign_out_keeps_the_admin_session(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    sign_in(client, ADMIN_EMAIL)
    sign_in_admin(client, tg)
    assert post(client, "/signout").status_code == 303
    assert client.get("/account").status_code == 303
    assert client.get("/admin").status_code == 200


def test_admin_sign_out_keeps_the_site_session(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    sign_in(client, ADMIN_EMAIL)
    raw = sign_in_admin(client, tg)
    response = post(client, "/admin/signout")
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/signin"
    assert client.get("/account").status_code == 200
    client.cookies.set(ADMIN_COOKIE, raw)
    assert client.get("/admin").status_code == 404
    assert admin_sessions() == 0


def test_block_user_kills_the_admin_session(client: TestClient, tg: FakeTelegram) -> None:
    user_id = make_admin()
    raw = sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        user = db.get(User, user_id)
        assert user is not None
        auth.block_user(db, user)
        db.commit()
    assert admin_sessions() == 0
    replay = TestClient(client.app, follow_redirects=False)
    replay.cookies.set(ADMIN_COOKIE, raw)
    assert replay.get("/admin").status_code == 404


def test_blocked_in_the_database_directly_is_404_and_the_row_is_deleted(
    client: TestClient, tg: FakeTelegram
) -> None:
    user_id = make_admin()
    sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET blocked_at = now() WHERE id = :id"), {"id": user_id})
        db.commit()
    assert client.get("/admin").status_code == 404
    assert admin_sessions() == 0


def test_revoke_all_sessions_covers_both_kinds(client: TestClient, tg: FakeTelegram) -> None:
    user_id = make_admin()
    sign_in(client, ADMIN_EMAIL)
    sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        auth.revoke_all_sessions(db, user_id)
        db.commit()
    assert count(AuthSession) == 0
    assert client.get("/admin").status_code == 404


def test_cli_revoke_ends_the_admin_session_and_rights(client: TestClient, tg: FakeTelegram) -> None:
    from app import cli

    make_admin()
    raw = sign_in_admin(client, tg)
    assert cli.main(["admin", "revoke", ADMIN_EMAIL]) == 0
    replay = TestClient(client.app, follow_redirects=False)
    replay.cookies.set(ADMIN_COOKIE, raw)
    assert replay.get("/admin").status_code == 404
    assert count(AuthSession) == 0
    with get_sessionmaker()() as db:
        user = db.scalars(select(User).where(User.email == ADMIN_EMAIL)).one()
        assert user.is_admin is False
        action = db.scalars(select(AdminAction)).one()
        assert (action.action, action.target_type, action.target_id) == ("revoke", "user", user.id)


def test_admin_session_idle_and_absolute_limits(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE auth_sessions SET last_seen_at = now() - interval '31 minutes'"))
        db.commit()
    assert client.get("/admin").status_code == 404
    assert admin_sessions() == 0
    sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE auth_sessions SET expires_at = now() - interval '1 s'"))
        db.commit()
    assert client.get("/admin").status_code == 404
    # 29 minutes idle is still fine, and the visit counts as activity.
    sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE auth_sessions SET last_seen_at = now() - interval '29 minutes'"))
        db.commit()
    assert client.get("/admin").status_code == 200
    with get_sessionmaker()() as db:
        seen = db.scalar(
            text("SELECT now() - last_seen_at < interval '1 minute' FROM auth_sessions")
        )
    assert seen is True


def test_admin_session_lifetime_is_eight_hours(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    sign_in_admin(client, tg)
    with get_sessionmaker()() as db:
        life = db.scalar(text("SELECT expires_at - created_at FROM auth_sessions"))
    assert life is not None and abs(life.total_seconds() - 8 * 3600) < 5


# --- CSRF -------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/admin/signin", "/admin/code", "/admin/signout"])
def test_posts_need_the_csrf_token(client: TestClient, tg: FakeTelegram, path: str) -> None:
    make_admin()
    csrf_token(client)
    response = client.post(path, data={"email": ADMIN_EMAIL, "password": PASSWORD, "code": "1"})
    assert response.status_code == 403
    response = client.post(
        path,
        data={"email": ADMIN_EMAIL, "password": PASSWORD, "code": "1", "csrf_token": "wrong"},
    )
    assert response.status_code == 403
    assert count(AdminLoginChallenge) == 0


# --- the owner's CLI --------------------------------------------------------------------------


def test_cli_grant_asks_twice_and_refuses_without_telegram(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    from app import cli

    user_id = make_user("new@example.com")
    answers = iter(["brand new pass 1", "brand new pass 1"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    assert cli.main(["admin", "grant", "new@example.com"]) == 1
    assert "Telegram" in capsys.readouterr().err
    with get_sessionmaker()() as db:
        assert db.get(User, user_id).is_admin is False  # type: ignore[union-attr]

    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET telegram_id = 5 WHERE id = :id"), {"id": user_id})
        db.commit()
    answers = iter(["brand new pass 1", "different pass 1"])
    assert cli.main(["admin", "grant", "new@example.com"]) == 1

    answers = iter(["brand new pass 1", "brand new pass 1"])
    assert cli.main(["admin", "grant", "new@example.com"]) == 0
    out = capsys.readouterr().out
    assert "brand new pass 1" not in out
    with get_sessionmaker()() as db:
        user = db.get(User, user_id)
        assert user is not None and user.is_admin
        assert user.password_hash and "brand new pass 1" not in user.password_hash
        assert db.scalars(select(AdminAction.action)).all() == ["grant"]
        challenge = admin_auth.start(
            db, ip="1.2.3.4", email="new@example.com", password="brand new pass 1"
        )
        assert challenge is not None
        db.rollback()


def test_cli_grant_unknown_email(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app import cli

    answers = iter(["brand new pass 1", "brand new pass 1"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    assert cli.main(["admin", "grant", "ghost@example.com"]) == 1


def test_cli_emergency_code_signs_in_on_the_same_code_screen(
    client: TestClient, tg: FakeTelegram, capsys, caplog
) -> None:  # type: ignore[no-untyped-def]
    from app import cli

    user_id = make_admin()
    # No sign-in waiting: refused.
    assert cli.main(["admin", "emergency-code", ADMIN_EMAIL]) == 1
    capsys.readouterr()
    start(client)
    caplog.set_level(logging.DEBUG)
    assert cli.main(["admin", "emergency-code", ADMIN_EMAIL]) == 0
    out = capsys.readouterr().out
    match = CODE_RE.search(out)
    assert match is not None
    code = match.group(1)
    assert code not in caplog.text
    # The bot job runs later and does not overwrite the emergency code.
    run_worker()
    assert tg.sent == []
    assert send_code(client, code).status_code == 303
    assert client.get("/admin").status_code == 200
    with get_sessionmaker()() as db:
        action = db.scalars(select(AdminAction)).one()
        assert (action.action, action.target_id, action.admin_id) == (
            "emergency_code",
            user_id,
            user_id,
        )


def test_cli_emergency_code_refused_for_non_admin() -> None:
    from app import cli

    make_user("plain@example.com")
    assert cli.main(["admin", "emergency-code", "plain@example.com"]) == 1


# --- fix round 1 ------------------------------------------------------------------------------


def test_lockout_by_a_stranger_is_recovered_with_unlock(
    client: TestClient, tg: FakeTelegram, capsys
) -> None:  # type: ignore[no-untyped-def]
    from app import cli

    make_admin()
    # A stranger with many addresses keeps the per-email counter full: the per-IP limit
    # never stops them.
    with get_sessionmaker()() as db:
        for n in range(6):
            with contextlib.suppress(admin_auth.AdminRateLimited):
                admin_auth.start(db, ip=f"198.51.100.{n}", email=ADMIN_EMAIL, password="nope 12345")
        db.commit()
    assert start(client).status_code == 429
    # No challenge exists, so the emergency code has nothing to work on.
    assert cli.main(["admin", "emergency-code", ADMIN_EMAIL]) == 1
    capsys.readouterr()
    assert cli.main(["admin", "unlock", ADMIN_EMAIL]) == 0
    assert capsys.readouterr().out.strip() == "unlocked"
    assert start(client).status_code == 303
    assert cli.main(["admin", "emergency-code", ADMIN_EMAIL]) == 0
    code = CODE_RE.search(capsys.readouterr().out)
    assert code is not None
    assert send_code(client, code.group(1)).status_code == 303
    assert client.get("/admin").status_code == 200
    with get_sessionmaker()() as db:
        actions = db.scalars(select(AdminAction.action).order_by(AdminAction.id)).all()
    assert actions == ["unlock", "emergency_code"]


def test_unlock_with_ip_also_clears_the_address_counter(capsys) -> None:  # type: ignore[no-untyped-def]
    """audit-1 I1: five wrong passwords from the owner's address lock that address too; the
    owner's unlock clears it, keyed like the limiter (an IPv6 /64, week 12 A6)."""
    from app import cli

    make_admin()
    with get_sessionmaker()() as db:
        for n in range(6):
            with contextlib.suppress(admin_auth.AdminRateLimited):
                ip = rate_limit.ip_key(f"2001:db8::{n}")  # as `client_ip` gives it
                admin_auth.start(db, ip=ip, email=f"x{n}@example.com", password="no")
        db.commit()

    def try_start(ip: str) -> bool:
        with get_sessionmaker()() as db:
            try:
                admin_auth.start(db, ip=ip, email=ADMIN_EMAIL, password=PASSWORD)
            except admin_auth.AdminRateLimited:
                return False
            finally:
                db.rollback()
        return True

    assert not try_start(rate_limit.ip_key("2001:db8::77"))
    # Without --ip only the email counter is cleared.
    assert cli.main(["admin", "unlock", ADMIN_EMAIL]) == 0
    assert not try_start(rate_limit.ip_key("2001:db8::77"))
    # Any address of the same /64 names the counter.
    assert cli.main(["admin", "unlock", ADMIN_EMAIL, "--ip", "2001:db8::abcd"]) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "unlocked"
    assert try_start(rate_limit.ip_key("2001:db8::77"))


def test_unlock_refuses_unknown_and_non_admin_accounts(capsys) -> None:  # type: ignore[no-untyped-def]
    from app import cli

    make_user("plain@example.com")
    assert cli.main(["admin", "unlock", "ghost@example.com"]) == 1
    assert cli.main(["admin", "unlock", "plain@example.com"]) == 1
    assert count(AdminAction) == 0


@pytest.fixture
def no_code_secret(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ADMIN_CODE_SECRET", "")
    get_settings.cache_clear()


def test_sign_in_fails_closed_without_the_code_secret(
    client: TestClient, tg: FakeTelegram, no_code_secret: None, caplog
) -> None:  # type: ignore[no-untyped-def]
    make_admin()
    assert get_settings().admin_code_secret is None
    caplog.set_level(logging.ERROR)
    assert start(client).status_code == 401
    assert count(AdminLoginChallenge) == 0
    assert "AdminCodeSecretMissing" in caplog.text


def test_worker_and_cli_refuse_without_the_code_secret(
    client: TestClient, tg: FakeTelegram, monkeypatch, capsys
) -> None:  # type: ignore[no-untyped-def]
    from app import cli

    make_admin()
    assert start(client).status_code == 303
    monkeypatch.setenv("ADMIN_CODE_SECRET", "")
    get_settings.cache_clear()
    run_worker()
    assert tg.sent == []
    with get_sessionmaker()() as db:
        job = db.scalars(select(Job).where(Job.kind == "admin_code")).one()
        assert job.last_error == "AdminCodeSecretMissing" and job.done_at is None
        assert db.scalars(select(AdminLoginChallenge)).one().code_hmac is None
        with pytest.raises(admin_auth.AdminCodeSecretMissing):
            admin_auth.handle_admin_code(db, {"challenge_id": job.payload["challenge_id"]})
        db.rollback()
    assert cli.main(["admin", "emergency-code", ADMIN_EMAIL]) == 1
    assert "ADMIN_CODE_SECRET" in capsys.readouterr().err
    csrf_token(client)
    assert send_code(client, "123456").status_code == 401


def test_code_secret_is_short_or_blank_refused_by_settings(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pydantic import ValidationError

    monkeypatch.setenv("ADMIN_CODE_SECRET", "too-short")
    get_settings.cache_clear()
    with pytest.raises(ValidationError) as exc:
        get_settings()
    assert "too-short" not in str(exc.value)
    monkeypatch.setenv("ADMIN_CODE_SECRET", "   ")
    get_settings.cache_clear()
    assert get_settings().admin_code_secret is None


def test_code_uses_its_own_secret_not_the_site_key(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    before_code = admin_auth.code_hmac(1, "123456")
    before_tag = admin_auth.challenge_tag(1)
    monkeypatch.setenv("SECRET_KEY", "another-site-key-that-is-long-enough-000000")
    get_settings.cache_clear()
    assert admin_auth.code_hmac(1, "123456") == before_code
    assert admin_auth.challenge_tag(1) != before_tag
    monkeypatch.setenv("ADMIN_CODE_SECRET", "another-admin-code-secret-long-enough-000")
    get_settings.cache_clear()
    assert admin_auth.code_hmac(1, "123456") != before_code


def test_key_mismatch_between_worker_and_site_is_logged(
    client: TestClient, tg: FakeTelegram, monkeypatch, caplog
) -> None:  # type: ignore[no-untyped-def]
    make_admin()
    start(client)
    run_worker()  # the worker's key
    with get_sessionmaker()() as db:
        assert len(db.scalars(select(AdminLoginChallenge)).one().code_key_fp or "") == 8
    monkeypatch.setenv("ADMIN_CODE_SECRET", "a-different-admin-code-secret-on-the-site")
    get_settings.cache_clear()
    caplog.set_level(logging.WARNING)
    assert send_code(client, tg.last_code()).status_code == 401
    assert "key mismatch" in caplog.text
    assert admin_sessions() == 0


def test_only_ascii_digits_count() -> None:
    assert admin_auth._ascii_code("012345")
    assert not admin_auth._ascii_code("١٢٣٤٥٦")  # Arabic-Indic digits pass str.isdigit
    assert not admin_auth._ascii_code("12345")
    tag = admin_auth.challenge_tag(5)
    assert admin_auth.read_challenge(f"٥.{tag}") is None
    assert admin_auth.read_challenge(f"5.{tag}") == 5


def test_unicode_digits_of_the_right_code_are_refused(client: TestClient, tg: FakeTelegram) -> None:
    make_admin()
    start(client)
    run_worker()
    code = tg.last_code()
    arabic = "".join(chr(0x0660 + int(d)) for d in code)
    assert send_code(client, arabic).status_code == 401
    assert send_code(client, code).status_code == 303


# --- concurrency (two real sessions) ----------------------------------------------------------


def _in_thread(fn):  # type: ignore[no-untyped-def]
    import threading

    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:  # surfaced by the test
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def test_parallel_code_tries_wait_on_the_lock_and_see_the_count(tg: FakeTelegram) -> None:
    make_admin()
    with get_sessionmaker()() as db:
        challenge = admin_auth.start(db, ip="1.1.1.1", email=ADMIN_EMAIL, password=PASSWORD)
        assert challenge is not None
        challenge_id = challenge.id
        db.commit()
    run_worker()
    code = tg.last_code()
    first = get_sessionmaker()()
    try:
        refused = admin_auth.verify(
            first, ip="1.1.1.2", challenge_id=challenge_id, code=wrong(code)
        )
        assert refused is None
        seen: list[int] = []

        def second() -> str | None:
            with get_sessionmaker()() as db:
                raw = admin_auth.verify(db, ip="1.1.1.3", challenge_id=challenge_id, code=code)
                row = db.get(AdminLoginChallenge, challenge_id)
                assert row is not None
                seen.append(row.attempts)
                db.commit()
                return raw

        thread, box = _in_thread(second)
        thread.join(0.5)
        assert thread.is_alive(), "the second try must wait for the first one's lock"
        first.commit()
    finally:
        first.close()
    thread.join(10)
    assert "error" not in box, box.get("error")
    assert seen == [2]  # it saw the first try's count
    assert box["value"] is not None
    assert admin_sessions() == 1


def test_parallel_sign_ins_leave_one_live_challenge(tg: FakeTelegram) -> None:
    make_admin()
    first = get_sessionmaker()()
    try:
        assert admin_auth.start(first, ip="1.1.1.1", email=ADMIN_EMAIL, password=PASSWORD)

        def second() -> int:
            with get_sessionmaker()() as db:
                challenge = admin_auth.start(db, ip="1.1.1.2", email=ADMIN_EMAIL, password=PASSWORD)
                assert challenge is not None
                db.commit()
                return challenge.id

        thread, box = _in_thread(second)
        thread.join(0.5)
        assert thread.is_alive(), "the second sign-in must wait for the first one's user lock"
        first.commit()
    finally:
        first.close()
    thread.join(10)
    assert "error" not in box, box.get("error")
    with get_sessionmaker()() as db:
        live = db.scalars(
            select(AdminLoginChallenge.id).where(AdminLoginChallenge.used_at.is_(None))
        ).all()
    assert live == [box["value"]]


# --- routes: methods, order, admin check before CSRF ------------------------------------------

METHOD_PATHS = (
    "/admin",
    "/admin/",
    "/admin/signin/",
    "/admin/code/",
    "/admin/signout/",
    "/admin/anything",
)


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS", "PUT", "PATCH", "DELETE", "TRACE"])
@pytest.mark.parametrize("path", METHOD_PATHS)
def test_every_method_is_404_never_405(client: TestClient, method: str, path: str) -> None:
    assert client.request(method, path).status_code == 404


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS", "PUT", "DELETE", "TRACE", "CONNECT"])
@pytest.mark.parametrize("path", ["/admin/signin", "/admin/code", "/admin/signout"])
def test_methods_the_sign_in_screens_do_not_take_are_404(
    client: TestClient, method: str, path: str
) -> None:
    assert client.request(method, path).status_code == 404


def test_connect_on_admin_is_404(client: TestClient) -> None:
    assert client.request("CONNECT", "/admin").status_code == 404
    assert client.request("CONNECT", "/admin/anything").status_code == 404


def _flat_routes(routes) -> list[Any]:  # type: ignore[no-untyped-def]
    """Every route in matching order, included routers expanded in place."""
    found: list[Any] = []
    for route in routes:
        if hasattr(route, "original_router"):
            found.extend(_flat_routes(route.original_router.routes))
        else:
            found.append(route)
    return found


def _admin_routes(client: TestClient) -> list[Any]:
    return [
        r
        for r in _flat_routes(client.app.routes)  # type: ignore[attr-defined]
        if getattr(r, "path", "") == "/admin" or getattr(r, "path", "").startswith("/admin/")
    ]


def test_every_named_admin_route_comes_before_the_catch_alls(client: TestClient) -> None:
    from app.web.admin import CATCH_ALLS

    routes = _admin_routes(client)
    names = [r.name for r in routes]
    first_catch_all = min(names.index(n) for n in CATCH_ALLS)
    assert set(names[first_catch_all:]) == set(CATCH_ALLS), names
    assert {"admin_dashboard", "admin_signin_page", "admin_code_submit"} <= set(names)


def test_every_non_public_admin_route_checks_the_admin_first(client: TestClient) -> None:
    from fastapi.routing import APIRoute

    from app.web.admin import CATCH_ALLS, PUBLIC_ROUTES
    from app.web.admin.deps import require_admin
    from app.web.csrf import verify_csrf

    checked = 0
    for route in _admin_routes(client):
        if route.name in PUBLIC_ROUTES | CATCH_ALLS:
            continue
        assert isinstance(route, APIRoute)
        calls = [d.call for d in route.dependant.dependencies]
        assert calls and calls[0] is require_admin, f"{route.name}: require_admin must run first"
        if verify_csrf in calls:
            assert calls.index(require_admin) < calls.index(verify_csrf)
        checked += 1
    assert checked >= 1


def test_guest_post_to_an_admin_route_is_404_not_a_csrf_403(client: TestClient) -> None:
    from fastapi import FastAPI

    from app.web.admin.deps import panel_router
    from app.web.csrf import CSRFError, CSRFProtected

    router = panel_router()

    @router.post("/probe", dependencies=[CSRFProtected])
    def probe() -> dict[str, str]:
        return {"ok": "yes"}

    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(CSRFError, lambda request, exc: None)  # type: ignore[arg-type,return-value]
    guest = TestClient(app)
    assert guest.post("/admin/probe").status_code == 404
    assert guest.post("/admin/probe", data={"csrf_token": "x"}).status_code == 404
