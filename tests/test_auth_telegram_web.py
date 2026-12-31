import re
from urllib.parse import quote, unquote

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


def _link_token_from(page: str) -> str:
    match = re.search(r'name="t" value="([^"]+)"', page)
    assert match is not None
    return match.group(1)


def test_link_start_shows_the_bot_button_and_the_code_form(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    r = post(client, "/account/telegram/link")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    raw = _link_token_from(r.text)
    assert len(raw) == 43
    assert f"{BOT}?start=link_{raw}" in r.text
    assert 'action="/account/telegram/code"' in r.text
    assert "Введите код из бота" in r.text


def test_link_start_needs_a_signed_in_user(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    r = post(client, "/account/telegram/link")
    assert r.status_code == 303
    assert r.headers["location"].startswith("/signin")
    assert client.post("/account/telegram/link", data={}).status_code == 403


def test_link_start_is_rate_limited(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    for _ in range(10):
        assert post(client, "/account/telegram/link").status_code == 200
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


# --- Finishing a Telegram link on the site with the bot's code (A7, review I1) ------------

CODE = "/account/telegram/code"


def _start_link(client: TestClient, back: str = "") -> str:
    """The signed-in user presses "Link Telegram"; returns the link token from the page."""
    r = post(client, "/account/telegram/link", {"back": back} if back else None)
    assert r.status_code == 200
    return _link_token_from(r.text)


def _bot_yes(raw: str, telegram_id: int = 777) -> str:
    """Telegram user `telegram_id` opens the link and taps "Yes"; returns the bot's code."""
    with get_sessionmaker()() as db:
        preview = telegram.link_preview(db, raw)
        assert preview is not None
        _, code = telegram.issue_link_confirm(
            db, token_id=preview.token_id, telegram_id=telegram_id
        )
        db.commit()
    assert code is not None
    return code


def _wrong(code: str) -> str:
    return f"{(int(code) + 1) % 10**8:08d}"


def _telegram_ids() -> dict[str, int | None]:
    with get_sessionmaker()() as db:
        rows = db.execute(text("SELECT email, telegram_id FROM users")).all()
    return {email: tid for email, tid in rows}


def test_link_by_code_happy_path(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    raw = _start_link(client)
    code = _bot_yes(raw)
    old_session = client.cookies.get("mc_session")
    r = post(client, CODE, {"t": raw, "code": f"{code[:4]} {code[4:]}"})
    assert r.status_code == 303
    assert r.headers["location"] == "/account/telegram/linked"
    assert _telegram_ids() == {"ana@example.com": 777}
    # Linking is a privilege change: the session is rotated (R-011).
    assert client.cookies.get("mc_session") not in (None, old_session)
    # The phone comes next, as its own step in the bot.
    page = client.get("/account/telegram/linked")
    assert page.status_code == 200
    assert f"{BOT}?start=phone" in page.text
    assert "/master/onboarding/phone" not in page.text
    assert client.get("/account").status_code == 200


@pytest.mark.parametrize(
    "back,page_url",
    [("onboarding", "/master/onboarding/phone"), ("edit", "/master/edit/phone")],
)
def test_link_from_the_phone_step_leads_back_there(
    client: TestClient,
    tg,  # type: ignore[no-untyped-def]
    back: str,
    page_url: str,
) -> None:
    make_user()
    sign_in(client)
    basics = {"display_name": "Али Рахимов", "slug": "ali-rahimov", "is_available": "1"}
    assert post(client, "/master/onboarding/basics", basics).status_code == 303
    assert f'name="back" value="{back}"' in client.get(page_url).text
    raw = _start_link(client, back=back)
    r = post(client, CODE, {"t": raw, "code": _bot_yes(raw), "back": back})
    assert r.status_code == 303
    assert r.headers["location"] == f"/account/telegram/linked?back={back}"
    page = client.get(r.headers["location"])
    assert f'href="{page_url}"' in page.text
    assert f"{BOT}?start=phone" in page.text
    # Only known places: anything else gets no "Continue" link.
    other = client.get("/account/telegram/linked?back=https://evil").text
    assert "Продолжить заполнение профиля" not in other


def test_victim_taps_yes_but_the_attackers_session_cannot_link(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    """The attacker sends their `link_` URL and the victim taps "Yes": the code lands in the
    victim's Telegram. The attacker's session cannot finish without it; five wrong codes burn
    the link token."""
    make_user("attacker@example.com")
    sign_in(client, "attacker@example.com")
    raw = _start_link(client)
    code = _bot_yes(raw, telegram_id=777)  # in the victim's chat only
    for _ in range(4):
        r = post(client, CODE, {"t": raw, "code": _wrong(code)})
        assert r.status_code == 422
        assert 'role="alert"' in r.text and "Код не подошёл" in r.text
        assert _link_token_from(r.text) == raw  # the form is shown again
    r = post(client, CODE, {"t": raw, "code": _wrong(code)})
    assert r.status_code == 429
    assert "Слишком много неверных кодов" in r.text
    assert post(client, CODE, {"t": raw, "code": code}).status_code == 400  # burned
    assert _telegram_ids() == {"attacker@example.com": None}


def test_link_code_in_another_session_links_nothing(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user("owner@example.com")
    make_user("other@example.com")
    sign_in(client, "owner@example.com")
    raw = _start_link(client)
    code = _bot_yes(raw)
    client.cookies.clear()
    sign_in(client, "other@example.com")
    assert post(client, CODE, {"t": raw, "code": code}).status_code == 403
    assert _telegram_ids() == {"owner@example.com": None, "other@example.com": None}


def test_link_code_needs_a_signed_in_user(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    raw = _start_link(client)
    code = _bot_yes(raw)
    client.cookies.clear()
    r = post(client, CODE, {"t": raw, "code": code})
    assert r.status_code == 303 and r.headers["location"].startswith("/signin")
    assert _telegram_ids() == {"ana@example.com": None}


def test_link_code_expired(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    raw = _start_link(client)
    code = _bot_yes(raw)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE telegram_link_confirms SET expires_at = now() - interval '1 s'"))
        db.commit()
    assert post(client, CODE, {"t": raw, "code": code}).status_code == 422
    assert _telegram_ids() == {"ana@example.com": None}


def test_link_code_replayed(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    raw = _start_link(client)
    code = _bot_yes(raw)
    assert post(client, CODE, {"t": raw, "code": code}).status_code == 303
    r = post(client, CODE, {"t": raw, "code": code})
    assert r.status_code == 400
    assert "устарела или уже завершена" in r.text


def test_link_code_for_a_different_link_token(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    first = _start_link(client)
    second = _start_link(client)
    code_first = _bot_yes(first)
    code_second = _bot_yes(second, telegram_id=778)
    if code_first == code_second:  # one in 10^8
        return
    assert post(client, CODE, {"t": second, "code": code_first}).status_code == 422
    assert _telegram_ids() == {"ana@example.com": None}
    assert post(client, CODE, {"t": second, "code": code_second}).status_code == 303
    assert _telegram_ids() == {"ana@example.com": 778}


def test_link_code_needs_csrf(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    raw = _start_link(client)
    code = _bot_yes(raw)
    assert client.post(CODE, data={"t": raw, "code": code}).status_code == 403
    forged = {"t": raw, "code": code, "csrf_token": "forged"}
    assert client.post(CODE, data=forged).status_code == 403
    assert _telegram_ids() == {"ana@example.com": None}
    assert post(client, CODE, {"t": raw, "code": code}).status_code == 303


def test_link_code_telegram_taken_meanwhile(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    other = make_user("other@example.com")
    sign_in(client)
    raw = _start_link(client)
    code = _bot_yes(raw)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET telegram_id = 777 WHERE id = :i"), {"i": other})
        db.commit()
    assert post(client, CODE, {"t": raw, "code": code}).status_code == 409
    assert _telegram_ids()["ana@example.com"] is None


def test_telegram_signin_is_refused_while_a_link_is_in_progress(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    """Review I1: the user who tapped "Yes" tries "Sign in with Telegram" (for example in
    Telegram's in-app browser): no second account is created for that Telegram."""
    make_user()
    sign_in(client)
    raw = _start_link(client)
    code = _bot_yes(raw)
    signin = _issue(telegram_id=777)
    stranger = TestClient(client.app, follow_redirects=False)
    stranger.get(f"/auth/telegram/{signin}")
    r = post(stranger, f"/auth/telegram/{signin}")
    assert r.status_code == 409
    assert "новый аккаунт не создан" in r.text
    assert "mc_session" not in stranger.cookies
    assert _telegram_ids() == {"ana@example.com": None}
    # After the owner finishes with the code, the same sign-in link opens that account.
    assert post(client, CODE, {"t": raw, "code": code}).status_code == 303
    later = TestClient(client.app, follow_redirects=False)
    later.get(f"/auth/telegram/{signin}")
    assert post(later, f"/auth/telegram/{signin}").status_code == 303
    assert _telegram_ids() == {"ana@example.com": 777}


def test_old_confirm_page_is_gone(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    assert client.get("/account/telegram/confirm?t=x").status_code == 404
    assert post(client, "/account/telegram/confirm", {"t": "x"}).status_code in (404, 405)


def test_linked_page_without_telegram_goes_to_account(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    r = client.get("/account/telegram/linked")
    assert r.status_code == 303 and r.headers["location"] == "/account"


def test_link_code_is_404_when_not_configured(client: TestClient) -> None:
    assert client.get("/account/telegram/linked").status_code == 404
    assert post(client, CODE, {"t": "x", "code": "12345678"}).status_code == 404


# --- back to the page the visitor came from (audit 2026-12-31, P0 7) -----------------------------


def test_sign_in_returns_to_the_page_it_was_asked_from(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    client.get("/signin", params={"next": "/requests/new?q=плитка&c=dushanbe"})
    r = post(client, f"/auth/telegram/{_issue()}")
    assert r.status_code == 303
    assert unquote(r.headers["location"]) == "/requests/new?q=плитка&c=dushanbe"
    assert "mc_next" not in client.cookies  # used once
    assert post(client, f"/auth/telegram/{_issue()}").headers["location"] == "/account"


def test_opening_the_sign_in_again_forgets_the_old_page(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    client.get("/signin?next=/requests/mine")
    client.get("/signin")
    assert post(client, f"/auth/telegram/{_issue()}").headers["location"] == "/account"


@pytest.mark.parametrize(
    "value", ["//evil.example", "https://evil.example", "/\\evil", "%2F%2Fevil"]
)
def test_a_planted_cookie_never_leads_to_another_site(client: TestClient, tg, value: str) -> None:  # type: ignore[no-untyped-def]
    client.cookies.set("mc_next", quote(value, safe=""))
    r = post(client, f"/auth/telegram/{_issue()}")
    assert not r.headers["location"].lstrip("/").startswith("evil")
    assert r.headers["location"].startswith("/") and not r.headers["location"].startswith("//")


def test_a_very_long_address_is_not_remembered(client: TestClient, tg) -> None:  # type: ignore[no-untyped-def]
    r = client.get("/signin?next=/" + "x" * 5000)
    assert r.status_code == 200 and "mc_next" not in client.cookies
