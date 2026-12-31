import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

# Test defaults; CI and local runs can override DATABASE_URL.
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-that-is-long-enough-123456")
os.environ.setdefault("ADMIN_CODE_SECRET", "test-admin-code-secret-long-enough-654321")
os.environ.setdefault("BLOCKLIST_SECRET", "test-blocklist-secret-long-enough-987654")
os.environ.setdefault("ADMIN_ENTRY_KEY", "")  # tests of the secret address set it
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://mc:mc@localhost:5432/mastercom_test")
# Process env wins over a developer's .env, so a local .env cannot drop the test host.
os.environ.setdefault("ALLOWED_HOSTS", '["testserver", "localhost", "127.0.0.1"]')
# Telegram off in tests whatever a developer's .env says; tests that need it set it themselves.
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")
os.environ.setdefault("TELEGRAM_BOT_USERNAME", "")
os.environ.setdefault("TELEGRAM_WEBHOOK_SECRET", "")
os.environ.setdefault("TELEGRAM_WEBHOOK_URL", "")
# Local-disk storage in tests whatever a developer's .env says; R2 tests set these themselves.
os.environ.setdefault("R2_ENDPOINT", "")
os.environ.setdefault("R2_ACCESS_KEY_ID", "")
os.environ.setdefault("R2_SECRET_ACCESS_KEY", "")
os.environ.setdefault("R2_BUCKET", "")
os.environ.setdefault("R2_PUBLIC_URL", "")

from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import get_engine
from app.main import create_app
from app.models.user import User
from app.services import cache, consent
from app.services.email import OutgoingEmail, get_email_sender
from app.services.storage import get_storage

ALEMBIC_INI = os.path.join(os.path.dirname(__file__), "..", "alembic.ini")


@pytest.fixture(autouse=True)
def media_root_tmp(tmp_path, monkeypatch) -> None:
    """Every test writes uploads under its own tmp dir, never into the repo's ./media."""
    monkeypatch.setenv("MEDIA_ROOT", str(tmp_path / "media"))
    get_settings.cache_clear()
    get_storage.cache_clear()
    yield
    get_settings.cache_clear()
    get_storage.cache_clear()


@pytest.fixture(autouse=True)
def terms_accepted_by_default(request: pytest.FixtureRequest) -> Iterator[None]:
    """Accounts made in tests have accepted the current terms, so the site's terms gate
    (`app.web.deps.require_terms`) stays out of tests about other things. Tests of the gate
    itself are marked `terms_unaccepted` and see accounts exactly as the app creates them."""
    if request.node.get_closest_marker("terms_unaccepted"):
        yield
        return

    def accepted(_mapper, _connection, user: User) -> None:  # type: ignore[no-untyped-def]
        if user.terms_version is None:
            consent.mark_accepted(user)

    event.listen(User, "before_insert", accepted)
    yield
    event.remove(User, "before_insert", accepted)


@pytest.fixture(autouse=True)
def empty_ttl_cache() -> Iterator[None]:
    """The in-process cache (sitemap, SEO counts) never leaks from one test into the next."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()


class RecordingSender:
    """Keeps sent emails in memory so tests can open the links they contain."""

    def __init__(self) -> None:
        self.sent: list[OutgoingEmail] = []

    def send(self, message: OutgoingEmail) -> None:
        self.sent.append(message)


@pytest.fixture
def outbox() -> RecordingSender:
    return RecordingSender()


@pytest.fixture
def client(settings: Settings, outbox: RecordingSender) -> TestClient:
    app = create_app(settings)
    app.dependency_overrides[get_email_sender] = lambda: outbox
    # Redirects are asserted on directly (status, Location, Set-Cookie).
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def clean_auth(migrated_engine) -> None:
    """Start from empty account tables. Routes commit for real, so tests cannot roll back."""
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE auth_sessions, auth_tokens, oauth_flows, rate_limits, ip_bans, "
                "telegram_signins, jobs, master_profiles, users RESTART IDENTITY CASCADE"
            )
        )


@pytest.fixture(scope="session")
def migrated_engine():
    """The test database at the latest migration (the schema the app really runs on)."""
    command.upgrade(Config(ALEMBIC_INI), "head")
    return get_engine()


@pytest.fixture
def db(migrated_engine) -> Iterator[Session]:
    """A session whose work is rolled back after the test; commits become savepoints."""
    with migrated_engine.connect() as conn:
        outer = conn.begin()
        session = Session(bind=conn, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            outer.rollback()
