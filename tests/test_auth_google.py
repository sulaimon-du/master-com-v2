import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.db import get_sessionmaker
from app.services import google_oidc
from tests.support import make_user, post, sign_in

pytestmark = pytest.mark.usefixtures("clean_auth")

CLIENT_ID = "test-client.apps.googleusercontent.com"


@pytest.fixture(scope="module")
def signing_key():  # type: ignore[no-untyped-def]
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJWKS:
    def __init__(self, public_key) -> None:  # type: ignore[no-untyped-def]
        self.key = public_key

    def get_signing_key_from_jwt(self, token: str):  # type: ignore[no-untyped-def]
        return type("Key", (), {"key": self.key})()


@pytest.fixture
def google(monkeypatch, signing_key, settings):  # type: ignore[no-untyped-def]
    """Google sign-in on, with Google's keys and token endpoint replaced by test doubles."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-google-secret")
    from app.core.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(google_oidc, "jwk_client", FakeJWKS(signing_key.public_key()))
    state = {"id_token": None}

    def fake_exchange(**kwargs):  # type: ignore[no-untyped-def]
        assert kwargs["client_secret"] == "test-google-secret"
        return state["id_token"]

    monkeypatch.setattr(google_oidc, "exchange_code", fake_exchange)
    yield state
    get_settings.cache_clear()


def _id_token(signing_key, nonce: str, **overrides) -> str:  # type: ignore[no-untyped-def]
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "google-sub-1",
        "email": "ana@gmail.com",
        "email_verified": True,
        "name": "Ана",
        "nonce": nonce,
        "iat": now,
        "exp": now + 300,
    }
    claims.update(overrides)
    return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "test"})


def _start(client: TestClient) -> tuple[str, str]:
    r = client.get("/auth/google/start")
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    state = client.cookies.get("mc_oauth")
    assert state is not None
    return state, location


def _nonce_of(client: TestClient) -> str:
    with get_sessionmaker()() as db:
        return db.execute(
            text("SELECT nonce FROM oauth_flows ORDER BY id DESC LIMIT 1")
        ).scalar_one()


def test_google_button_is_hidden_when_not_configured(client: TestClient) -> None:
    r = client.get("/signin")
    assert "/auth/google/start" not in r.text
    assert client.get("/auth/google/start").status_code == 404


def test_google_button_appears_when_configured(client: TestClient, google) -> None:  # type: ignore[no-untyped-def]
    assert "/auth/google/start" in client.get("/signin").text


def test_start_uses_state_nonce_and_pkce(client: TestClient, google) -> None:  # type: ignore[no-untyped-def]
    state, location = _start(client)
    assert "state=" + state in location
    assert "code_challenge_method=S256" in location
    assert "nonce=" in location
    assert "prompt=select_account" in location


def test_sign_in_with_a_verified_google_account_creates_a_confirmed_user(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    r = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert r.status_code == 303
    assert r.headers["location"] == "/account"
    assert client.get("/account").status_code == 200
    with get_sessionmaker()() as db:
        row = db.execute(text("SELECT email, google_sub, email_verified_at FROM users")).one()
        assert row.email == "ana@gmail.com"
        assert row.google_sub == "google-sub-1"
        assert row.email_verified_at is not None


def test_callback_with_a_different_state_is_refused(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    r = client.get("/auth/google/callback?state=forged&code=abc")
    assert r.status_code == 400
    assert "Не удалось войти через Google" in r.text
    assert "mc_session" not in r.headers.get("set-cookie", "")


def test_callback_cannot_be_replayed(client: TestClient, google, signing_key) -> None:  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    assert client.get(f"/auth/google/callback?state={state}&code=abc").status_code == 303
    assert client.get(f"/auth/google/callback?state={state}&code=abc").status_code == 400


def test_wrong_nonce_is_refused(client: TestClient, google, signing_key) -> None:  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, "not-the-nonce")
    assert client.get(f"/auth/google/callback?state={state}&code=abc").status_code == 400


def test_wrong_audience_is_refused(client: TestClient, google, signing_key) -> None:  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client), aud="someone-else")
    assert client.get(f"/auth/google/callback?state={state}&code=abc").status_code == 400


def test_unverified_google_email_is_refused(client: TestClient, google, signing_key) -> None:  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client), email_verified=False)
    assert client.get(f"/auth/google/callback?state={state}&code=abc").status_code == 400


def test_expired_id_token_is_refused(client: TestClient, google, signing_key) -> None:  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client), exp=int(time.time()) - 120)
    assert client.get(f"/auth/google/callback?state={state}&code=abc").status_code == 400


def test_small_clock_skew_with_google_is_tolerated(client: TestClient, google, signing_key) -> None:  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client), iat=int(time.time()) + 30)
    r = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert r.headers["location"] == "/account"


def test_google_email_matching_a_password_account_is_not_merged(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@gmail.com")
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    r = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert r.status_code == 409
    assert "Аккаунт с этой почтой уже есть" in r.text
    assert "mc_session" not in r.headers.get("set-cookie", "")
    with get_sessionmaker()() as db:
        assert (
            db.execute(text("SELECT count(*) FROM users WHERE google_sub IS NOT NULL")).scalar_one()
            == 0
        )


def test_linking_from_settings_attaches_google_to_the_signed_in_user(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@example.com")
    sign_in(client)
    r = post(client, "/account/google/link")
    assert r.status_code == 303
    state = client.cookies.get("mc_oauth")
    google["id_token"] = _id_token(signing_key, _nonce_of(client), email="other@gmail.com")
    done = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert done.headers["location"] == "/account?notice=linked"
    with get_sessionmaker()() as db:
        row = db.execute(text("SELECT email, google_sub FROM users")).one()
        assert row.email == "ana@example.com"
        assert row.google_sub == "google-sub-1"


def test_link_start_needs_csrf_so_another_site_cannot_start_it(client: TestClient, google) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    r = client.post("/account/google/link")
    assert r.status_code == 403


def test_link_start_needs_a_signed_in_user(client: TestClient, google) -> None:  # type: ignore[no-untyped-def]
    make_user()
    r = post(client, "/account/google/link")
    assert r.headers["location"] == "/signin?next=/account"


def test_linking_a_google_account_used_elsewhere_is_refused(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@example.com")
    make_user("bo@example.com", google_sub="google-sub-1")
    sign_in(client)
    post(client, "/account/google/link")
    state = client.cookies.get("mc_oauth")
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    done = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert done.headers["location"] == "/account?notice=taken"
    with get_sessionmaker()() as db:
        assert (
            db.execute(
                text("SELECT google_sub FROM users WHERE email='ana@example.com'")
            ).scalar_one()
            is None
        )


def test_linking_a_google_account_whose_email_belongs_to_another_user_is_refused(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@example.com")
    make_user("bo@example.com")
    sign_in(client)
    post(client, "/account/google/link")
    state = client.cookies.get("mc_oauth")
    google["id_token"] = _id_token(signing_key, _nonce_of(client), email="Bo@example.com")
    done = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert done.headers["location"] == "/account?notice=email_taken"
    with get_sessionmaker()() as db:
        rows = db.execute(text("SELECT google_sub FROM users")).scalars().all()
        assert rows == [None, None]


def test_link_callback_for_a_different_signed_in_user_is_refused(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@example.com")
    make_user("bo@example.com")
    sign_in(client)
    post(client, "/account/google/link")
    state = client.cookies.get("mc_oauth")
    # The browser signs in as someone else before the callback arrives.
    client.cookies.clear()
    sign_in(client, "bo@example.com")
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    client.cookies.set("mc_oauth", state)
    r = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert r.status_code == 403
    with get_sessionmaker()() as db:
        assert (
            db.execute(text("SELECT count(*) FROM users WHERE google_sub IS NOT NULL")).scalar_one()
            == 0
        )


def _google_sign_in(client: TestClient, google, signing_key):  # type: ignore[no-untyped-def]
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    return client.get(f"/auth/google/callback?state={state}&code=abc")


def _approve_all() -> None:
    from app.cli import main

    with get_sessionmaker()() as db:
        ids = db.execute(text("SELECT id FROM google_claims WHERE status = 'pending'")).scalars()
        ids = list(ids)
    for claim_id in ids:
        assert main(["claims", "approve", str(claim_id)]) == 0


def test_google_claim_on_an_unconfirmed_account_waits_for_the_owner(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    # A stranger registered ana@gmail.com with their own password but never confirmed it.
    make_user("ana@gmail.com", password="stranger pass 1", confirmed=False, name="Stranger")
    first = _google_sign_in(client, google, signing_key)
    assert first.status_code == 200
    assert "Заявка отправлена" in first.text
    assert "mc_session" not in first.headers.get("set-cookie", "")
    # Asking again does not add a second request, and nothing changed on the account.
    _google_sign_in(client, google, signing_key)
    with get_sessionmaker()() as db:
        assert db.execute(text("SELECT count(*) FROM google_claims")).scalar_one() == 1
        row = db.execute(text("SELECT google_sub, password_hash FROM users")).one()
    assert row.google_sub is None and row.password_hash is not None


def test_approved_claim_hands_the_account_over_at_the_next_sign_in(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@gmail.com", password="stranger pass 1", confirmed=False, name="Stranger")
    _google_sign_in(client, google, signing_key)
    _approve_all()
    r = _google_sign_in(client, google, signing_key)
    assert r.status_code == 303
    assert r.headers["location"] == "/account"
    with get_sessionmaker()() as db:
        row = db.execute(
            text("SELECT google_sub, password_hash, email_verified_at, name FROM users")
        ).one()
    assert row.google_sub == "google-sub-1"
    assert row.password_hash is None
    assert row.email_verified_at is not None
    assert row.name == "Ана"
    stranger = TestClient(client.app, follow_redirects=False)
    assert sign_in(stranger, "ana@gmail.com", "stranger pass 1").status_code == 401


def test_rejected_claim_sticks_and_points_to_password_reset(
    client: TestClient, google, signing_key, capsys
) -> None:  # type: ignore[no-untyped-def]
    from app.cli import main

    make_user("ana@gmail.com", confirmed=False)
    _google_sign_in(client, google, signing_key)
    with get_sessionmaker()() as db:
        claim_id = db.execute(text("SELECT id FROM google_claims")).scalar_one()
    assert main(["claims", "reject", str(claim_id)]) == 0
    assert "ana@gmail.com: rejected" in capsys.readouterr().out
    assert main(["claims", "reject", str(claim_id)]) == 1  # already decided
    r = _google_sign_in(client, google, signing_key)
    assert r.status_code == 403
    assert "Заявка отклонена" in r.text
    assert "/password/forgot" in r.text
    with get_sessionmaker()() as db:
        assert db.execute(text("SELECT count(*) FROM google_claims")).scalar_one() == 1
        assert db.execute(text("SELECT google_sub FROM users")).scalar_one() is None


def test_an_old_approval_no_longer_counts(client: TestClient, google, signing_key) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@gmail.com", confirmed=False)
    _google_sign_in(client, google, signing_key)
    _approve_all()
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE google_claims SET resolved_at = now() - interval '31 days'"))
        db.commit()
    r = _google_sign_in(client, google, signing_key)
    assert "Заявка отправлена" in r.text
    with get_sessionmaker()() as db:
        assert db.execute(text("SELECT google_sub FROM users")).scalar_one() is None


def test_approval_does_not_apply_once_the_owner_confirmed_the_account(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    user_id = make_user("ana@gmail.com", confirmed=False)
    _google_sign_in(client, google, signing_key)
    _approve_all()
    # Meanwhile the real owner proves the inbox (e.g. by password reset).
    with get_sessionmaker()() as db:
        db.execute(
            text("UPDATE users SET email_verified_at = now() WHERE id = :id"), {"id": user_id}
        )
        db.commit()
    assert _google_sign_in(client, google, signing_key).status_code == 409


def test_takeover_burns_the_squatters_confirmation_link(
    client: TestClient, google, signing_key, outbox
) -> None:  # type: ignore[no-untyped-def]
    post(
        client,
        "/register",
        {"name": "S", "email": "ana@gmail.com", "password": "stranger pass 1", "terms": "1"},
    )
    old_link = outbox.sent[-1].body.split("token=")[1].split()[0]
    _google_sign_in(client, google, signing_key)
    _approve_all()
    assert _google_sign_in(client, google, signing_key).status_code == 303
    other = TestClient(client.app, follow_redirects=False)
    r = post(other, "/confirm", {"token": old_link, "password": "stranger pass 1"})
    assert r.status_code == 400


def test_claims_list_shows_pending_requests(
    client: TestClient, google, signing_key, capsys
) -> None:  # type: ignore[no-untyped-def]
    from app.cli import main

    make_user("ana@gmail.com", confirmed=False)
    _google_sign_in(client, google, signing_key)
    assert main(["claims", "list"]) == 0
    assert "ana@gmail.com" in capsys.readouterr().out


def test_google_start_is_rate_limited(client: TestClient, google) -> None:  # type: ignore[no-untyped-def]
    for _ in range(30):
        assert client.get("/auth/google/start").status_code == 303
    assert client.get("/auth/google/start").status_code == 429


def test_google_link_start_shares_the_start_limit(client: TestClient, google) -> None:  # type: ignore[no-untyped-def]
    make_user()
    sign_in(client)
    for _ in range(30):
        assert post(client, "/account/google/link").status_code == 303
    assert post(client, "/account/google/link").status_code == 429
    assert client.get("/auth/google/start").status_code == 429


def test_blocked_unconfirmed_account_is_not_taken_over(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    make_user("ana@gmail.com", confirmed=False, blocked=True)
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    r = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert r.status_code == 403
    with get_sessionmaker()() as db:
        assert db.execute(text("SELECT google_sub FROM users")).scalar_one() is None


def test_unconfirmed_account_with_another_proven_method_is_not_taken_over(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    # A Telegram account (week 4) that added an email it has not confirmed yet still belongs
    # to its Telegram owner.
    user_id = make_user("ana@gmail.com", confirmed=False)
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE users SET telegram_id = 42 WHERE id = :id"), {"id": user_id})
        db.commit()
    state, _ = _start(client)
    google["id_token"] = _id_token(signing_key, _nonce_of(client))
    assert client.get(f"/auth/google/callback?state={state}&code=abc").status_code == 409


def test_linking_google_does_not_make_an_old_session_fresh_for_deletion(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    """Review I1: the link rotates the session ID but is not a sign-in (re-auth, answer 7)."""
    uid = make_user("ana@example.com")
    sign_in(client)
    with get_sessionmaker()() as db:
        db.execute(
            text(
                "UPDATE auth_sessions SET created_at = now() - interval '1 hour' WHERE user_id = :u"
            ),
            {"u": uid},
        )
        db.commit()
    assert client.get("/account/delete").headers["location"].endswith("notice=reauth")
    post(client, "/account/google/link")
    state = client.cookies.get("mc_oauth")
    google["id_token"] = _id_token(signing_key, _nonce_of(client), email="other@gmail.com")
    done = client.get(f"/auth/google/callback?state={state}&code=abc")
    assert done.headers["location"] == "/account?notice=linked"
    assert "mc_session=" in done.headers["set-cookie"]  # rotated (R-011)
    r = client.get("/account/delete")
    assert r.status_code == 303 and r.headers["location"].endswith("notice=reauth")
    with get_sessionmaker()() as db:
        assert (
            db.execute(text("SELECT deleted_at FROM users WHERE id = :u"), {"u": uid}).scalar()
            is None
        )


def test_google_sign_in_returns_to_the_page_it_was_asked_from(
    client: TestClient, google, signing_key
) -> None:  # type: ignore[no-untyped-def]
    client.get("/signin?next=/requests/mine")
    r = _google_sign_in(client, google, signing_key)
    assert r.status_code == 303 and r.headers["location"] == "/requests/mine"
    assert "mc_next" not in client.cookies


def test_the_sign_in_page_offers_the_quick_ways_first(client, google, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.core.config import get_settings

    page = client.get("/signin").text
    assert "Войти через Google" in page and "Войти через Telegram" not in page
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "MasterComTestBot")
    get_settings.cache_clear()
    page = client.get("/signin?next=/m/ali").text
    marks = ["Войти через Telegram", "Войти через Google", "или по почте", 'name="password"']
    places = [page.index(m) for m in marks]
    assert places == sorted(places)
    assert 'href="/register?next=%2Fm%2Fali"' in page
