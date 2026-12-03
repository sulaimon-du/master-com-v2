import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.services import telegram
from tests.support import csrf_token, make_user, post, sign_in

pytestmark = pytest.mark.usefixtures("clean_auth")

BOT = "https://t.me/MasterComTestBot"


@pytest.fixture
def tg(monkeypatch, settings):  # type: ignore[no-untyped-def]
    """Telegram sign-in on. The site needs only the username; the token stays unset (R-021)."""
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "MasterComTestBot")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _issue(telegram_id: int = 555, first_name: str = "Дилшод") -> str:
    with get_sessionmaker()() as db:
        raw = telegram.issue_signin(
            db, telegram_id=telegram_id, first_name=first_name, language_code="ru"
        )
        db.commit()
    assert raw is not None
    return raw


def test_telegram_button_hidden_when_not_configured(client: TestClient) -> None:
    assert "t.me" not in client.get("/signin").text
    assert "t.me" not in client.get("/register").text
    assert client.get("/auth/telegram/abc").status_code == 404


def test_telegram_button_links_to_the_bot(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    assert f"{BOT}?start=login" in client.get("/signin").text
    assert f"{BOT}?start=login" in client.get("/register").text


def test_signin_page_get_does_not_use_the_token(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    raw = _issue()
    for _ in range(2):
        r = client.get(f"/auth/telegram/{raw}")
        assert r.status_code == 200
        assert "Дилшод" in r.text
        assert r.headers["cache-control"] == "no-store"
        assert "mc_session" not in r.headers.get("set-cookie", "")
    r = post(client, f"/auth/telegram/{raw}")
    assert r.status_code == 303
    assert r.headers["location"] == "/account"


def test_signin_post_needs_csrf(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    raw = _issue()
    client.get(f"/auth/telegram/{raw}")
    assert client.post(f"/auth/telegram/{raw}", data={}).status_code == 403
    assert post(client, f"/auth/telegram/{raw}").status_code == 303


def test_signin_post_rotates_the_session(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    old = client.cookies.get("mc_session")
    old_csrf = client.cookies.get("mc_csrf")
    assert old
    r = post(client, f"/auth/telegram/{_issue()}")
    assert r.status_code == 303
    assert r.headers["location"] == "/account"
    new = client.cookies.get("mc_session")
    assert new and new != old
    assert client.cookies.get("mc_csrf") != old_csrf
    assert client.get("/account").status_code == 200
    # The old session ID no longer works.
    client.cookies.set("mc_session", old)
    r = client.get("/account")
    assert r.status_code == 303
    assert r.headers["location"].startswith("/signin")


def test_bad_or_used_signin_link_shows_a_friendly_page(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    r = client.get("/auth/telegram/not-a-token")
    assert r.status_code == 400
    assert "Ссылка устарела" in r.text
    assert post(client, "/auth/telegram/not-a-token").status_code == 400
    raw = _issue()
    assert post(client, f"/auth/telegram/{raw}").status_code == 303
    r = post(client, f"/auth/telegram/{raw}")
    assert r.status_code == 400
    assert client.get(f"/auth/telegram/{raw}").status_code == 400


def test_link_start_redirects_to_the_bot_with_a_token(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    r = post(client, "/account/telegram/link")
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith(f"{BOT}?start=link_")
    assert len(location.removeprefix(f"{BOT}?start=link_")) == 43


def test_link_start_needs_a_signed_in_user(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    r = post(client, "/account/telegram/link")
    assert r.status_code == 303
    assert r.headers["location"].startswith("/signin")
    assert client.post("/account/telegram/link", data={}).status_code == 403


def test_link_start_is_rate_limited(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    for _ in range(10):
        assert post(client, "/account/telegram/link").status_code == 303
    assert post(client, "/account/telegram/link").status_code == 429


def test_routes_are_404_when_not_configured(client: TestClient) -> None:
    assert post(client, "/account/telegram/link").status_code == 404  # guest too
    assert post(client, "/auth/telegram/x").status_code == 404
    make_user()
    sign_in(client)
    assert post(client, "/account/telegram/link").status_code == 404


def test_empty_telegram_settings_count_as_unset(settings) -> None:  # type: ignore[no-untyped-def]
    assert settings.telegram_enabled is False


def test_site_needs_only_the_username(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "MasterComTestBot")
    get_settings.cache_clear()
    try:
        assert get_settings().telegram_enabled is True
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")
        monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "")
        get_settings.cache_clear()
        assert get_settings().telegram_enabled is False
    finally:
        get_settings.cache_clear()


def test_signin_post_hits_the_rate_limit(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    for _ in range(30):
        assert post(client, "/auth/telegram/bad").status_code == 400
    assert post(client, "/auth/telegram/bad").status_code == 429


def test_account_shows_telegram_and_phone_state(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    uid = make_user()
    sign_in(client)
    page = client.get("/account").text
    assert "/account/telegram/link" in page
    assert "+992900000001" not in page
    with get_sessionmaker()() as db:
        db.execute(
            text("UPDATE users SET telegram_id = 77, phone = '+992900000001' WHERE id = :i"),
            {"i": uid},
        )
        db.commit()
    page = client.get("/account").text
    assert "/account/telegram/link" not in page
    assert "+992900000001" in page
    assert f"{BOT}?start=phone" in page
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET phone_verified_at = now() WHERE id = :i"), {"i": uid})
        db.commit()
    page = client.get("/account").text
    assert "+992900000001" in page
    assert f"{BOT}?start=phone" not in page
    assert csrf_token(client)


# --- Finishing a Telegram link on the site (A7, audit-1 I2 / audit-3 M4) -------------------

CONFIRM = "/account/telegram/confirm"


def _bot_yes(client: TestClient, telegram_id: int = 777, name: str = "@ana_tg") -> str:
    """The signed-in user presses "Link Telegram"; Telegram user `telegram_id` taps "Yes"."""
    location = post(client, "/account/telegram/link").headers["location"]
    raw = location.removeprefix(f"{BOT}?start=link_")
    with get_sessionmaker()() as db:
        preview = telegram.link_preview(db, raw)
        assert preview is not None
        _, confirm = telegram.issue_link_confirm(
            db, token_id=preview.token_id, telegram_id=telegram_id, telegram_name=name
        )
        db.commit()
    assert confirm is not None
    return confirm


def _telegram_ids() -> dict[str, int | None]:
    with get_sessionmaker()() as db:
        rows = db.execute(text("SELECT email, telegram_id FROM users")).all()
    return {email: tid for email, tid in rows}


def test_link_confirm_happy_path(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    confirm = _bot_yes(client)
    old_session = client.cookies.get("mc_session")
    page = client.get(f"{CONFIRM}?t={confirm}")
    assert page.status_code == 200
    assert "@ana_tg" in page.text
    assert "ana@example.com" in page.text  # the account it will be linked to
    assert page.headers["cache-control"] == "no-store"
    assert _telegram_ids() == {"ana@example.com": None}  # GET changes nothing
    r = post(client, CONFIRM, {"t": confirm})
    assert r.status_code == 303
    assert r.headers["location"] == "/account/telegram/linked"
    assert _telegram_ids() == {"ana@example.com": 777}
    # Linking is a privilege change: the session is rotated (R-011).
    assert client.cookies.get("mc_session") not in (None, old_session)
    # The phone comes next, as its own step in the bot.
    page = client.get("/account/telegram/linked")
    assert page.status_code == 200
    assert f"{BOT}?start=phone" in page.text
    assert client.get("/account").status_code == 200


def test_link_confirm_in_the_victims_session_links_nothing(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    """Attacker's link, victim's Telegram, victim's browser: nothing is linked."""
    make_user("attacker@example.com")
    make_user("victim@example.com")
    sign_in(client, "attacker@example.com")
    confirm = _bot_yes(client, telegram_id=777)  # the victim tapped "Yes" in the bot
    client.cookies.clear()
    sign_in(client, "victim@example.com")
    page = client.get(f"{CONFIRM}?t={confirm}")
    assert page.status_code == 403
    assert 'name="t"' not in page.text  # no form to submit
    r = post(client, CONFIRM, {"t": confirm})
    assert r.status_code == 403
    assert _telegram_ids() == {"attacker@example.com": None, "victim@example.com": None}
    # Burned: the attacker cannot use it either.
    client.cookies.clear()
    sign_in(client, "attacker@example.com")
    assert post(client, CONFIRM, {"t": confirm}).status_code == 400
    assert _telegram_ids()["attacker@example.com"] is None


def test_link_confirm_needs_a_signed_in_user(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    confirm = _bot_yes(client)
    client.cookies.clear()
    r = client.get(f"{CONFIRM}?t={confirm}")
    assert r.status_code == 303
    assert r.headers["location"].startswith("/signin?next=")
    r = post(client, CONFIRM, {"t": confirm})
    assert r.status_code == 303 and r.headers["location"].startswith("/signin")
    assert _telegram_ids() == {"ana@example.com": None}
    # After signing in (as the owner) the same link still works.
    sign_in(client)
    assert post(client, CONFIRM, {"t": confirm}).status_code == 303
    assert _telegram_ids() == {"ana@example.com": 777}


def test_link_confirm_expired(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    confirm = _bot_yes(client)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE telegram_link_confirms SET expires_at = now() - interval '1 s'"))
        db.commit()
    page = client.get(f"{CONFIRM}?t={confirm}")
    assert page.status_code == 400
    assert post(client, CONFIRM, {"t": confirm}).status_code == 400
    assert _telegram_ids() == {"ana@example.com": None}


def test_link_confirm_replayed(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    confirm = _bot_yes(client)
    assert post(client, CONFIRM, {"t": confirm}).status_code == 303
    assert post(client, CONFIRM, {"t": confirm}).status_code == 400
    assert client.get(f"{CONFIRM}?t={confirm}").status_code == 400


def test_link_confirm_needs_csrf(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    confirm = _bot_yes(client)
    assert client.post(CONFIRM, data={"t": confirm}).status_code == 403
    assert client.post(CONFIRM, data={"t": confirm, "csrf_token": "forged"}).status_code == 403
    assert _telegram_ids() == {"ana@example.com": None}
    assert post(client, CONFIRM, {"t": confirm}).status_code == 303


def test_link_confirm_telegram_taken_meanwhile(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    other = make_user("other@example.com")
    sign_in(client)
    confirm = _bot_yes(client)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET telegram_id = 777 WHERE id = :i"), {"i": other})
        db.commit()
    r = post(client, CONFIRM, {"t": confirm})
    assert r.status_code == 409
    assert _telegram_ids()["ana@example.com"] is None


def test_linked_page_without_telegram_goes_to_account(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    r = client.get("/account/telegram/linked")
    assert r.status_code == 303 and r.headers["location"] == "/account"


def test_link_confirm_is_404_when_not_configured(client: TestClient) -> None:
    assert client.get(f"{CONFIRM}?t=x").status_code == 404
    assert client.get("/account/telegram/linked").status_code == 404
    assert post(client, CONFIRM, {"t": "x"}).status_code == 404
