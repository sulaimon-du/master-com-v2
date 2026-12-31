"""Password guessing bans the address from password sign-in only (R-033)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.main import create_app
from app.models.admin import AdminLoginChallenge
from app.models.user import User
from app.services import admin_auth, ip_bans
from app.services.email import get_email_sender
from app.services.ip_bans import ADMIN, SIGNIN
from tests.support import PASSWORD, make_user, post, sign_in

pytestmark = pytest.mark.usefixtures("clean_auth")

ATTACKER = "8.8.8.8"
NEIGHBOUR = "9.9.9.9"
CLOSED = "Вход по паролю с вашего адреса закрыт до"


@pytest.fixture
def app(settings, outbox, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "ustoi_test_bot")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    get_settings.cache_clear()
    app = create_app(get_settings())
    app.dependency_overrides[get_email_sender] = lambda: outbox
    return app


def visitor(app, ip: str) -> TestClient:  # type: ignore[no-untyped-def]
    return TestClient(app, client=(ip, 50000), follow_redirects=False)


def ban(*scopes: str, ip: str = ATTACKER) -> None:
    with get_sessionmaker()() as db:
        for scope in scopes:
            ip_bans.strike(db, scope, ip)
        db.commit()


def is_banned(ip: str = ATTACKER, scope: str = SIGNIN) -> bool:
    with get_sessionmaker()() as db:
        return ip_bans.banned_until(db, scope, ip) is not None


def forget_limits() -> None:
    """A later quarter of an hour: the ordinary limits reopen, the failures stay counted."""
    with get_sessionmaker()() as db:
        keep = ("ban_signin", "ban_admin")
        keys = [ip_bans.hash_token(f"{k}:{ATTACKER}") for k in keep]
        db.execute(text("DELETE FROM rate_limits WHERE key_hash <> ALL(:k)"), {"k": keys})
        db.commit()


def make_admin() -> None:
    user_id = make_user("boss@example.com")
    with get_sessionmaker()() as db:
        user = db.get(User, user_id)
        assert user is not None
        user.is_admin, user.telegram_id = True, 777001
        db.commit()


def test_twenty_wrong_passwords_close_the_password_sign_in(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    attacker = visitor(app, ATTACKER)
    for n in range(ip_bans.SIGNIN_LIMIT):
        assert not is_banned()
        assert sign_in(attacker, f"guess{n}@example.com", "wrong horse 9").status_code == 401
    closed = sign_in(attacker)  # now even the right password
    assert closed.status_code == 429
    assert CLOSED in closed.text
    assert "mc_session" not in closed.headers.get("set-cookie", "")


def test_a_neighbour_on_the_banned_address_can_do_everything_else(app) -> None:  # type: ignore[no-untyped-def]
    ban(SIGNIN)
    client = visitor(app, ATTACKER)
    assert client.get("/").status_code == 200
    page = client.get("/signin")
    assert page.status_code == 200
    closed = sign_in(client)
    assert "t.me/ustoi_test_bot" in closed.text and "/auth/google" in closed.text
    assert client.get("/auth/google/start").status_code in (302, 303, 307)
    assert client.get("/password/forgot").status_code == 200


def test_someone_else_signs_in_normally(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    ban(SIGNIN)
    assert sign_in(visitor(app, NEIGHBOUR)).status_code == 303


def test_a_banned_address_costs_no_password_check(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ban(SIGNIN, ADMIN)
    calls = []
    monkeypatch.setattr("app.services.auth.verify_password", lambda *a: calls.append(a))
    monkeypatch.setattr("app.services.admin_auth.verify_password", lambda *a: calls.append(a))
    client = visitor(app, ATTACKER)
    sign_in(client)
    post(client, "/admin/signin", {"email": "boss@example.com", "password": PASSWORD})
    assert calls == []


def test_an_email_locked_by_someone_else_does_not_count_against_its_owner(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    attacker = visitor(app, NEIGHBOUR)
    for _ in range(5):
        sign_in(attacker, password="wrong horse 9")
    owner = visitor(app, ATTACKER)
    for _ in range(ip_bans.SIGNIN_LIMIT + 1):
        assert sign_in(owner).status_code == 429
    assert not is_banned()


def test_counting_does_not_tell_a_free_email_from_a_taken_one(app) -> None:  # type: ignore[no-untyped-def]
    """The right password of an unconfirmed account answers "wrong" and must count as wrong:
    otherwise registering an address and waiting for a ban would show whether it was free."""
    make_user("new@example.com", confirmed=False)
    client = visitor(app, ATTACKER)
    for n in range(ip_bans.SIGNIN_LIMIT):
        if n % 5 == 0:
            forget_limits()
        assert sign_in(client, "new@example.com").status_code == 401
    assert is_banned()


def test_signing_in_does_not_count(app) -> None:  # type: ignore[no-untyped-def]
    make_user()
    client = visitor(app, ATTACKER)
    for n in range(ip_bans.SIGNIN_LIMIT + 1):
        if n % 5 == 0:
            forget_limits()
        assert sign_in(client).status_code == 303
    assert not is_banned()


# --- the admin panel --------------------------------------------------------------------------


def admin_password(client: TestClient, password: str):  # type: ignore[no-untyped-def]
    return post(client, "/admin/signin", {"email": "boss@example.com", "password": password})


def test_five_wrong_admin_passwords_close_every_password_sign_in(app) -> None:  # type: ignore[no-untyped-def]
    make_admin()
    attacker = visitor(app, ATTACKER)
    for _ in range(ip_bans.ADMIN_LIMIT):
        assert admin_password(attacker, "wrong horse 9").status_code == 401
    closed = admin_password(attacker, PASSWORD)
    assert closed.status_code == 429
    assert CLOSED in closed.text
    forget_limits()  # the ban outlives the ordinary limit
    assert admin_password(attacker, PASSWORD).status_code == 429
    assert CLOSED in sign_in(attacker, "boss@example.com").text
    # A banned address no longer fills the limit of the admin's email either.
    assert admin_password(visitor(app, NEIGHBOUR), PASSWORD).status_code == 303


def test_wrong_site_passwords_do_not_close_the_admin_panel(app) -> None:  # type: ignore[no-untyped-def]
    """A neighbour on the owner's operator address must not be able to lock the owner out."""
    make_admin()
    neighbour = visitor(app, ATTACKER)
    for n in range(ip_bans.SIGNIN_LIMIT):
        sign_in(neighbour, f"guess{n}@example.com", "wrong horse 9")
    assert is_banned() and not is_banned(scope=ADMIN)
    assert admin_password(visitor(app, ATTACKER), PASSWORD).status_code == 303


def test_five_wrong_admin_codes_ban_and_the_right_one_no_longer_helps(app) -> None:  # type: ignore[no-untyped-def]
    make_admin()
    attacker = visitor(app, ATTACKER)
    good = "123456"
    for round_ in range(2):
        forget_limits()
        assert admin_password(attacker, PASSWORD).status_code == 303
        with get_sessionmaker()() as db:
            challenge = db.scalars(
                select(AdminLoginChallenge).order_by(AdminLoginChallenge.id.desc()).limit(1)
            ).one()
            challenge.code_hmac = admin_auth.code_hmac(challenge.id, good)
            db.commit()
        for _ in range(3 if round_ == 0 else 2):
            assert post(attacker, "/admin/code", {"code": "000000"}).status_code == 401
    closed = post(attacker, "/admin/code", {"code": good})
    assert closed.status_code == 429
    assert CLOSED in closed.text
    assert attacker.get("/admin").status_code == 404


def test_an_expired_admin_code_is_not_a_guess(app) -> None:  # type: ignore[no-untyped-def]
    make_admin()
    client = visitor(app, ATTACKER)
    assert admin_password(client, PASSWORD).status_code == 303
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE admin_login_challenges SET expires_at = now() - interval '1 s'"))
        db.commit()
    for _ in range(ip_bans.ADMIN_LIMIT + 1):
        assert post(client, "/admin/code", {"code": "123456"}).status_code == 401
    assert not is_banned()
