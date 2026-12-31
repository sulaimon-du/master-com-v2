"""Outgoing email through SMTP (week 12 Task 2; audit a1 C1, a1 M2, a3 M2; Review Focus 2).

The sender is checked against a fake `smtplib` (message, STARTTLS/SSL, login, errors) and against
a real socket that never answers (the timeout). The sign-in pages are checked at the ASGI level:
the page is answered before the email is handed to the SMTP server, so a slow or dead server
can never hang a page or reveal by timing whether an account exists.
"""

import email
import logging
import smtplib
import socket
import threading
import time
from collections.abc import Iterator
from email.policy import default as default_policy
from typing import ClassVar
from urllib.parse import parse_qs, urlencode, urlsplit

import anyio
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.email import (
    LogEmailSender,
    OutgoingEmail,
    SmtpEmailSender,
    email_configured,
    get_email_sender,
)
from tests.support import CSRF, make_user, post

LINK = "https://ustoi.example/password/reset?token=secret-token-123"
TO = "ana@example.com"


class FakeSMTP:
    """Stands in for smtplib.SMTP / SMTP_SSL and records what the sender did."""

    instances: ClassVar[list["FakeSMTP"]] = []
    fail_with: Exception | None = None

    def __init__(self, host: str, port: int, timeout: float, **kwargs) -> None:  # type: ignore[no-untyped-def]
        self.host, self.port, self.timeout, self.kwargs = host, port, timeout, kwargs
        self.calls: list[str] = []
        self.messages: list[email.message.EmailMessage] = []
        FakeSMTP.instances.append(self)

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def starttls(self, context=None) -> None:  # type: ignore[no-untyped-def]
        assert context is not None
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login:{user}:{password}")

    def send_message(self, message) -> None:  # type: ignore[no-untyped-def]
        if FakeSMTP.fail_with is not None:
            raise FakeSMTP.fail_with
        self.calls.append("send")
        self.messages.append(message)


class FakeSMTPSSL(FakeSMTP):
    def starttls(self, context=None) -> None:  # type: ignore[no-untyped-def]
        raise AssertionError("no STARTTLS inside an SSL connection")


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.instances = []
    FakeSMTP.fail_with = None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)
    return FakeSMTP


def _sender(**overrides) -> SmtpEmailSender:  # type: ignore[no-untyped-def]
    args = {
        "host": "smtp.example.net",
        "port": 587,
        "user": "smtp-user",
        "password": "smtp-pass",
        "from_addr": "UstoiMan <no-reply@ustoi.example>",
        "security": "starttls",
        "reply_to": "UstoiMan support <support@ustoi.example>",
    }
    args.update(overrides)
    return SmtpEmailSender(**args)


def _parsed(fake: type[FakeSMTP]) -> email.message.EmailMessage:
    """The message as the receiving server would see it (bytes on the wire, parsed back)."""
    (instance,) = fake.instances
    (message,) = instance.messages
    raw = message.as_bytes()
    return email.message_from_bytes(raw, policy=default_policy)  # type: ignore[return-value]


# ---- the message ------------------------------------------------------------------------------


def test_builds_a_utf8_message_with_from_and_reply_to(fake_smtp: type[FakeSMTP]) -> None:
    subject = "Смена пароля: UstoiMan"
    body = f"Чтобы задать новый пароль, откройте ссылку:\n\n{LINK}\n"
    _sender().send(OutgoingEmail(to=TO, subject=subject, body=body))
    parsed = _parsed(fake_smtp)
    assert parsed["To"] == TO
    assert parsed["From"] == "UstoiMan <no-reply@ustoi.example>"
    assert parsed["Reply-To"] == "UstoiMan support <support@ustoi.example>"
    assert parsed["Subject"] == subject
    assert parsed["Message-ID"] and parsed["Message-ID"].endswith("@ustoi.example>")
    assert parsed["Date"]
    assert parsed.get_content_charset() == "utf-8"
    assert parsed.get_content().replace("\r\n", "\n") == body


def test_no_reply_to_header_when_unset(fake_smtp: type[FakeSMTP]) -> None:
    _sender(reply_to=None).send(OutgoingEmail(to=TO, subject="s", body="b"))
    assert _parsed(fake_smtp)["Reply-To"] is None


def test_starttls_comes_before_login_with_a_bounded_timeout(fake_smtp: type[FakeSMTP]) -> None:
    _sender().send(OutgoingEmail(to=TO, subject="s", body="b"))
    (instance,) = fake_smtp.instances
    assert (instance.host, instance.port) == ("smtp.example.net", 587)
    assert 0 < instance.timeout <= 10
    assert instance.calls == ["starttls", "login:smtp-user:smtp-pass", "send", "quit"]


def test_ssl_connects_with_tls_from_the_start(fake_smtp: type[FakeSMTP]) -> None:
    _sender(security="ssl", port=465).send(OutgoingEmail(to=TO, subject="s", body="b"))
    (instance,) = fake_smtp.instances
    assert isinstance(instance, FakeSMTPSSL)
    assert instance.kwargs.get("context") is not None
    assert 0 < instance.timeout <= 10
    assert instance.calls == ["login:smtp-user:smtp-pass", "send", "quit"]


def test_the_default_timeout_is_at_most_ten_seconds(fake_smtp: type[FakeSMTP]) -> None:
    sender = SmtpEmailSender(
        "smtp.example.net", 587, "u", "p", "UstoiMan <no-reply@ustoi.example>", "starttls"
    )
    assert 0 < sender.timeout <= 10


@pytest.mark.parametrize(
    "message",
    [
        OutgoingEmail(to="ana@example.com\r\nBcc: victim@evil.example", subject="s", body="b"),
        OutgoingEmail(to="ana@example.com\nBcc: victim@evil.example", subject="s", body="b"),
        OutgoingEmail(to="ana@example.com, victim@evil.example", subject="s", body="b"),
        OutgoingEmail(to="Ana <ana@example.com>", subject="s", body="b"),
        OutgoingEmail(to="not-an-address", subject="s", body="b"),
        OutgoingEmail(to=TO, subject="Hi\r\nBcc: victim@evil.example", body="b"),
        OutgoingEmail(to=TO, subject="Hi\nX-Injected: 1", body="b"),
    ],
)
def test_header_injection_is_refused_quietly(
    fake_smtp: type[FakeSMTP], caplog: pytest.LogCaptureFixture, message: OutgoingEmail
) -> None:
    with caplog.at_level(logging.INFO):
        _sender().send(message)  # never raises
    assert fake_smtp.instances == [] or all(not i.messages for i in fake_smtp.instances)
    assert "email not sent" in caplog.text
    assert "evil.example" not in caplog.text and "ana@example.com" not in caplog.text


# ---- failures: logged by type, never raised ---------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPRecipientsRefused({TO: (550, b"no such user " + TO.encode())}),
        smtplib.SMTPAuthenticationError(535, b"bad credentials for smtp-user"),
        smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
        ConnectionRefusedError(111, "Connection refused"),
        TimeoutError("timed out"),
    ],
)
def test_smtp_errors_are_logged_by_type_only_and_not_raised(
    fake_smtp: type[FakeSMTP], caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    fake_smtp.fail_with = error
    with caplog.at_level(logging.INFO):
        _sender().send(OutgoingEmail(to=TO, subject="Смена пароля", body=f"Ссылка: {LINK}"))
    assert type(error).__name__ in caplog.text
    for secret in (TO, LINK, "secret-token-123", "smtp-pass", "smtp-user"):
        assert secret not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.fixture
def sleeping_smtp() -> Iterator[int]:
    """A TCP server that accepts and then says nothing: the SMTP greeting never comes."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                continue
            held.append(conn)

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join(timeout=2)
    for conn in held:
        conn.close()
    server.close()


def test_a_server_that_never_answers_times_out_and_is_logged(
    sleeping_smtp: int, caplog: pytest.LogCaptureFixture
) -> None:
    sender = _sender(host="127.0.0.1", port=sleeping_smtp, timeout=1)
    started = time.monotonic()
    with caplog.at_level(logging.INFO):
        sender.send(OutgoingEmail(to=TO, subject="s", body=LINK))
    assert time.monotonic() - started < 3
    assert "email not sent" in caplog.text and "TimeoutError" in caplog.text
    assert TO not in caplog.text and LINK not in caplog.text


# ---- choosing the sender ----------------------------------------------------------------------


def test_smtp_host_selects_smtp_in_development(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.net")
    monkeypatch.setenv("SMTP_USER", "u")
    monkeypatch.setenv("SMTP_PASSWORD", "p")
    monkeypatch.setenv("EMAIL_FROM", "UstoiMan <no-reply@ustoi.example>")
    monkeypatch.delenv("SMTP_PORT", raising=False)
    monkeypatch.delenv("SMTP_SECURITY", raising=False)
    get_settings.cache_clear()
    sender = get_email_sender()
    assert isinstance(sender, SmtpEmailSender)
    # No provider defaults in the code: the port follows the security mode.
    assert (sender.host, sender.port, sender.security) == ("smtp.example.net", 587, "starttls")
    assert 0 < sender.timeout <= 10
    assert email_configured()
    monkeypatch.setenv("SMTP_SECURITY", "ssl")
    get_settings.cache_clear()
    assert get_email_sender().port == 465  # type: ignore[attr-defined]


def test_smtp_host_selects_smtp_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support import production_env

    production_env(monkeypatch, SMTP_PORT="2525")
    sender = get_email_sender()
    assert isinstance(sender, SmtpEmailSender)
    assert sender.port == 2525
    assert email_configured()


def test_development_without_smtp_keeps_the_log_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "")
    get_settings.cache_clear()
    assert isinstance(get_email_sender(), LogEmailSender)
    assert email_configured()


def test_production_process_without_smtp_never_logs_links(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The bot runs in production without SMTP (it sends no email). Should anything there try,
    nothing is sent and neither the address nor the link reaches the log."""
    from tests.support import production_env

    production_env(monkeypatch, SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="")
    with caplog.at_level(logging.INFO):
        get_email_sender().send(OutgoingEmail(to=TO, subject="s", body=LINK))
    assert not email_configured()
    assert TO not in caplog.text and LINK not in caplog.text


# ---- pages: the email goes out after the answer -----------------------------------------------


class Recorder:
    """Wraps a sender and notes when the send started and ended."""

    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.started: float | None = None
        self.ended: float | None = None

    def send(self, message: OutgoingEmail) -> None:
        self.started = time.monotonic()
        self.inner.send(message)  # type: ignore[attr-defined]
        self.ended = time.monotonic()


def _asgi_post(app, path: str, form: dict[str, str], cookie: str) -> dict[str, float | int]:  # type: ignore[no-untyped-def]
    """POST through the raw ASGI interface and note when the last body byte left the app."""
    body = urlencode(form).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
            (b"cookie", cookie.encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    seen: dict[str, float | int] = {}

    async def run() -> None:
        answered = anyio.Event()
        request_sent = False

        async def receive():  # type: ignore[no-untyped-def]
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await answered.wait()
            return {"type": "http.disconnect"}

        async def send(message) -> None:  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                seen["answered"] = time.monotonic()
                answered.set()

        await app(scope, receive, send)
        seen["finished"] = time.monotonic()

    anyio.run(run)
    return seen


@pytest.mark.usefixtures("clean_auth")
@pytest.mark.parametrize(
    ("path", "form", "confirmed"),
    [
        ("/password/forgot", {"email": TO}, True),
        ("/confirm/resend", {"email": TO}, False),
        (
            "/register",
            {"name": "Ана", "email": TO, "password": "correct horse 9", "terms": "1"},
            True,
        ),
    ],
)
def test_pages_answer_before_a_slow_smtp_server_is_contacted(
    sleeping_smtp: int,
    caplog: pytest.LogCaptureFixture,
    path: str,
    form: dict[str, str],
    confirmed: bool,
) -> None:
    make_user(TO, confirmed=confirmed)
    settings = get_settings()
    app = create_app(settings)
    recorder = Recorder(_sender(host="127.0.0.1", port=sleeping_smtp, timeout=1))
    app.dependency_overrides[get_email_sender] = lambda: recorder
    browser = TestClient(app)
    browser.get("/signin")
    token = browser.cookies.get(CSRF)
    assert token
    with caplog.at_level(logging.INFO):
        seen = _asgi_post(app, path, {**form, "csrf_token": token}, f"{CSRF}={token}")
    assert seen["status"] == 200
    assert recorder.started is not None and recorder.ended is not None
    # The whole page left the app before the SMTP conversation began ...
    assert seen["answered"] <= recorder.started
    # ... and that conversation then hung until the timeout, without an error on the page.
    assert recorder.ended - recorder.started >= 0.9
    assert "TimeoutError" in caplog.text and TO not in caplog.text


@pytest.mark.usefixtures("clean_auth")
def test_a_failing_sender_never_turns_a_page_into_an_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, fake_smtp: type[FakeSMTP]
) -> None:
    make_user(TO)
    fake_smtp.fail_with = smtplib.SMTPServerDisconnected("gone")
    client.app.dependency_overrides[get_email_sender] = lambda: _sender()  # type: ignore[attr-defined]
    r = post(client, "/password/forgot", {"email": TO})
    assert r.status_code == 200
    assert "Проверьте почту" in r.text


# ---- links come from SITE_URL, never from the Host header (a1 M2, a3 M2) ----------------------


@pytest.mark.usefixtures("clean_auth")
@pytest.mark.parametrize("host", ["testserver", "localhost", "127.0.0.1"])
def test_email_links_start_with_site_url_whatever_the_host(
    monkeypatch: pytest.MonkeyPatch, outbox, host: str
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SITE_URL", "https://ustoi.example")
    get_settings.cache_clear()
    app = create_app(get_settings())
    app.dependency_overrides[get_email_sender] = lambda: outbox
    browser = TestClient(app, base_url=f"http://{host}")
    make_user(TO)
    make_user("new@example.com", confirmed=False)
    post(browser, "/password/forgot", {"email": TO})
    post(browser, "/confirm/resend", {"email": "new@example.com"})
    post(
        browser,
        "/register",
        {"name": "A", "email": TO, "password": "correct horse 9", "terms": "1"},
    )
    bodies = [m.body for m in outbox.sent]
    assert len(bodies) == 3
    assert "https://ustoi.example/password/reset?token=" in bodies[0]
    assert "https://ustoi.example/confirm?token=" in bodies[1]
    assert "https://ustoi.example/signin" in bodies[2]
    assert "https://ustoi.example/password/forgot" in bodies[2]
    for body in bodies:
        assert f"://{host}" not in body


@pytest.mark.usefixtures("clean_auth")
def test_google_redirect_uri_comes_from_site_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SITE_URL", "https://ustoi.example")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-google-secret")
    get_settings.cache_clear()
    browser = TestClient(create_app(get_settings()), base_url="http://localhost")
    r = browser.get("/auth/google/start", follow_redirects=False)
    assert r.status_code == 303
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert query["redirect_uri"] == ["https://ustoi.example/auth/google/callback"]
