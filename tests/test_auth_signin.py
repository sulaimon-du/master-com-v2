import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.db import get_sessionmaker
from tests.support import PASSWORD, make_user, post, sign_in

pytestmark = pytest.mark.usefixtures("clean_auth")


def test_confirmed_user_signs_in_with_a_hardened_cookie(client: TestClient) -> None:
    make_user()
    r = sign_in(client)
    assert r.status_code == 303
    assert r.headers["location"] == "/account"
    cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith("mc_session="))
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Path=/" in cookie
    assert client.get("/account").status_code == 200


def test_wrong_password_and_unknown_email_get_the_same_message(client: TestClient) -> None:
    make_user()
    wrong = sign_in(client, password="wrong horse 9")
    unknown = sign_in(client, email="nobody@example.com")
    assert wrong.status_code == unknown.status_code == 401
    assert "Неверная почта или пароль." in wrong.text
    assert "Неверная почта или пароль." in unknown.text
    assert "mc_session" not in wrong.headers.get("set-cookie", "")


def test_unconfirmed_account_looks_exactly_like_a_wrong_password(
    client: TestClient, outbox
) -> None:
    make_user(confirmed=False)
    wrong = sign_in(client, password="wrong horse 9")
    right = sign_in(client)
    assert wrong.status_code == right.status_code == 401
    assert _main(wrong) == _main(right)
    assert "подтвердите почту" in right.text
    assert "mc_session" not in right.headers.get("set-cookie", "")
    # Only the right password quietly sends the owner a fresh confirmation link.
    assert [m.to for m in outbox.sent] == ["ana@example.com"]
    assert "/confirm?token=" in outbox.sent[0].body


def test_register_then_sign_in_does_not_reveal_an_existing_address(
    client: TestClient,
) -> None:
    # The trick: register an address with a known password, then try to sign in with it.
    make_user("taken@example.com")
    answers = []
    for address in ("taken@example.com", "free@example.com"):
        post(client, "/register", {"name": "X", "email": address, "password": "probe pass 123"})
        answers.append(sign_in(client, address, "probe pass 123"))
    assert answers[0].status_code == answers[1].status_code == 401
    assert _main(answers[0]).replace("taken@", "@") == _main(answers[1]).replace("free@", "@")


def test_resend_after_sign_in_does_not_reveal_an_existing_address(client: TestClient) -> None:
    # The reviewer's probe: register with a known password, sign in three times, then resend.
    # A free address gets confirmation emails from sign-in, a taken one does not; the resend
    # answer must not show the difference.
    make_user("taken@example.com")
    answers = []
    for address in ("taken@example.com", "free@example.com"):
        post(client, "/register", {"name": "X", "email": address, "password": "probe pass 123"})
        for _ in range(3):
            sign_in(client, address, "probe pass 123")
        answers.append(post(client, "/confirm/resend", {"email": address}))
    assert answers[0].status_code == answers[1].status_code == 200
    assert _main(answers[0]) == _main(answers[1])


def test_production_without_mail_provider_answers_normally(monkeypatch, caplog) -> None:
    # Production has no provider yet: pages must behave as usual (no 500 that would reveal an
    # unconfirmed account), and the log gets an error without the address or the link.
    from app.core.config import get_settings
    from app.main import create_app

    make_user("ana@example.com")
    make_user("new@example.com", confirmed=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SITE_URL", "https://ustoi.example")
    get_settings.cache_clear()
    try:
        browser = TestClient(create_app(get_settings()), base_url="https://testserver")
        browser.get("/signin")
        token = browser.cookies.get("__Host-mc_csrf")
        assert token

        def attempt(email: str, password: str):  # type: ignore[no-untyped-def]
            data = {"email": email, "password": password, "csrf_token": token}
            return browser.post("/signin", data=data, follow_redirects=False)

        with caplog.at_level("ERROR"):
            unconfirmed = attempt("new@example.com", PASSWORD)
        wrong = attempt("new@example.com", "wrong horse 9")
        assert unconfirmed.status_code == wrong.status_code == 401
        assert "email not sent" in caplog.text
        assert "new@example.com" not in caplog.text
        assert attempt("ana@example.com", PASSWORD).status_code == 303
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def _main(response) -> str:  # type: ignore[no-untyped-def]
    return response.text.split("<main")[1].split("</main>")[0]


def test_password_sign_in_is_rate_limited_per_email(client: TestClient) -> None:
    make_user()
    for _ in range(5):
        assert sign_in(client, password="wrong horse 9").status_code == 401
    # The sixth attempt is refused even with the right password.
    blocked = sign_in(client)
    assert blocked.status_code == 429
    assert "Слишком много попыток" in blocked.text
    assert "mc_session" not in blocked.headers.get("set-cookie", "")


def test_rate_limit_window_reopens_after_fifteen_minutes(client: TestClient) -> None:
    make_user()
    for _ in range(6):
        sign_in(client, password="wrong horse 9")
    with get_sessionmaker()() as db:
        db.execute(
            text("UPDATE rate_limits SET window_start = window_start - interval '16 minutes'")
        )
        db.commit()
    assert sign_in(client).status_code == 303


def test_blocked_account_cannot_sign_in_and_gets_no_hint(client: TestClient) -> None:
    make_user(blocked=True)
    r = sign_in(client)
    assert r.status_code == 401
    assert "Неверная почта или пароль." in r.text


@pytest.mark.parametrize("target", ["//evil.example/x", "https://evil.example", "/\\evil.example"])
def test_next_parameter_cannot_leave_the_site(client: TestClient, target: str) -> None:
    make_user()
    r = post(client, "/signin", {"email": "ana@example.com", "password": PASSWORD, "next": target})
    assert r.headers["location"] == "/account"


def test_sign_out_ends_the_session_on_the_server(client: TestClient) -> None:
    make_user()
    sign_in(client)
    assert client.get("/account").status_code == 200
    out = post(client, "/signout")
    assert out.status_code == 303
    with get_sessionmaker()() as db:
        assert db.execute(text("SELECT count(*) FROM auth_sessions")).scalar_one() == 0
    assert client.get("/account").status_code == 303


def test_client_ip_reads_only_the_configured_header(monkeypatch) -> None:
    from starlette.requests import Request

    from app.core.config import get_settings
    from app.web.deps import client_ip

    def request(headers: list[tuple[bytes, bytes]]) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": headers,
            "client": ("10.0.0.1", 1234),
        }
        return Request(scope)

    spoofed = [
        (b"x-forwarded-for", b"6.6.6.6, 203.0.113.9"),
        (b"cf-connecting-ip", b"198.51.100.7"),
    ]
    # Not configured (development, a VPS without Cloudflare): headers are ignored.
    assert client_ip(request(spoofed)) == "10.0.0.1"

    monkeypatch.setenv("CLIENT_IP_HEADER", "CF-Connecting-IP")
    get_settings.cache_clear()
    try:
        assert client_ip(request(spoofed)) == "198.51.100.7"
        # Header missing: back to the connection address, never X-Forwarded-For.
        assert client_ip(request(spoofed[:1])) == "10.0.0.1"
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_ipv6_clients_are_counted_by_their_64(monkeypatch) -> None:
    """Audit week 12 A6: one IPv6 subscriber holds a /64; each /128 must not be a fresh key."""
    from starlette.requests import Request

    from app.core.config import get_settings
    from app.services.rate_limit import ip_key
    from app.web.deps import client_ip

    def request(host: str, headers: list[tuple[bytes, bytes]] | None = None) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": headers or [],
            "client": (host, 1234),
        }
        return Request(scope)

    assert (
        client_ip(request("2001:db8::1")) == client_ip(request("2001:db8::2")) == ("2001:db8::/64")
    )
    assert client_ip(request("2001:db8:0:1::1")) != client_ip(request("2001:db8::1"))
    assert client_ip(request("203.0.113.5")) == "203.0.113.5"
    assert ip_key("::ffff:203.0.113.5") == "203.0.113.5"
    assert ip_key("fe80::1%eth0") == "fe80::/64"
    assert ip_key("not an address") == "not an address"
    assert len(ip_key("x" * 500)) == 64
    monkeypatch.setenv("CLIENT_IP_HEADER", "CF-Connecting-IP")
    get_settings.cache_clear()
    try:
        header = [(b"cf-connecting-ip", b"2001:db8:aaaa:bbbb:1:2:3:4")]
        assert client_ip(request("10.0.0.1", header)) == "2001:db8:aaaa:bbbb::/64"
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
