"""Helpers shared by the auth tests."""

import json
import re
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_sessionmaker
from app.core.security import hash_password
from app.core.time import utcnow
from app.models.user import User

TOKEN_RE = re.compile(r"token=([A-Za-z0-9_-]+)")
SESSION = "mc_session"
CSRF = "mc_csrf"
PASSWORD = "correct horse 9"


def make_user(
    email: str = "ana@example.com",
    password: str = PASSWORD,
    *,
    confirmed: bool = True,
    name: str = "Ана",
    google_sub: str | None = None,
    blocked: bool = False,
) -> int:
    """Create an account directly in the database (committed, like the app would)."""
    with get_sessionmaker()() as db:
        user = User(
            email=email,
            name=name,
            password_hash=hash_password(password),
            email_verified_at=utcnow() if confirmed else None,
            google_sub=google_sub,
            blocked_at=utcnow() if blocked else None,
            locale="ru",
        )
        db.add(user)
        db.commit()
        return user.id


def csrf_token(client: TestClient) -> str:
    token = client.cookies.get(CSRF)
    if token is None:
        client.get("/signin")
        token = client.cookies.get(CSRF)
    assert token is not None
    return token


def post(client: TestClient, url: str, data: dict[str, str] | None = None, **kwargs):  # type: ignore[no-untyped-def]
    """POST a form with the CSRF token the browser would send."""
    return client.post(url, data={**(data or {}), "csrf_token": csrf_token(client)}, **kwargs)


def sign_in(client: TestClient, email: str = "ana@example.com", password: str = PASSWORD):  # type: ignore[no-untyped-def]
    return post(client, "/signin", {"email": email, "password": password, "next": "/account"})


def link_from(outbox) -> str:  # type: ignore[no-untyped-def]
    """The token in the last email sent, e.g. from a confirmation or reset link."""
    match = TOKEN_RE.search(outbox.sent[-1].body)
    assert match is not None, outbox.sent[-1].body
    return match.group(1)


def production_env(
    monkeypatch: pytest.MonkeyPatch, site: str = "https://ustoi.example", **extra: str
) -> None:
    """Fake values for everything a production site process needs (week 12 startup checks), so
    a test can build production `Settings` and `create_app`. `extra` overrides or adds; the
    SMTP port is closed, so a real send fails at once (and is only logged)."""
    from app.core.config import get_settings

    host = urlsplit(site).hostname
    env = {
        "APP_ENV": "production",
        "SITE_URL": site,
        "ALLOWED_HOSTS": json.dumps([host, "testserver", "localhost"]),
        "CLIENT_IP_HEADER": "",
        "ADMIN_ENTRY_KEY": "test-admin-entry-key-long-enough-0123456789",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "9",
        "SMTP_USER": "smtp-user",
        "SMTP_PASSWORD": "smtp-test-password",
        "EMAIL_FROM": "UstoiMan <no-reply@ustoi.example>",
        # Production storage fails closed without R2 (review C1). Fake values: building the
        # client opens no connection, and these tests never store or delete a file.
        "R2_ENDPOINT": "https://0123456789abcdef.r2.cloudflarestorage.com",
        "R2_ACCESS_KEY_ID": "r2-test-access-key",
        "R2_SECRET_ACCESS_KEY": "r2-test-secret-key",
        "R2_BUCKET": "ustoi-test-media",
        "R2_PUBLIC_URL": "https://media.ustoi.example",
        **extra,
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def without_address(page: str, path: str) -> str:
    """The page without what differs on every request: its own address and the CSRF token."""
    page = page.replace(f"?next={path}", "?next=")
    return re.sub(r'"X-CSRF-Token": "[^"]*"', "", page)
