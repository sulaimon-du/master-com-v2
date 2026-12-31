"""Production startup checks (week 12 Task 2; audit a1 C1, a1 I3, a1 M2).

Every process checks the settings all of them share (secret key, SITE_URL, ALLOWED_HOSTS). Each
service then checks what it itself needs: the site and the worker send email, make or check
admin codes and delete photo files from R2; only the site keys the blocklist. The bot runs in
production without SMTP, the blocklist key, the admin-code key or R2 (compose.prod.yml), so it
must still start.
"""

import pytest
import yaml
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from tests.support import production_env


def _settings() -> Settings:
    get_settings.cache_clear()
    return Settings(_env_file=None)  # type: ignore[call-arg]


# ---- shared by every process ------------------------------------------------------------------


def test_production_env_helper_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    production_env(monkeypatch)
    settings = _settings()
    for service in ("web", "worker", "bot"):
        assert settings.startup_problem(service) is None


@pytest.mark.parametrize("key", ["tiny-key", "x" * 31, "я" * 15])
def test_production_refuses_a_short_secret_key(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    production_env(monkeypatch, SECRET_KEY=key)
    with pytest.raises(ValidationError) as info:
        _settings()
    assert "secret_key" in str(info.value).lower() and key not in str(info.value)


def test_production_refuses_the_example_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    production_env(monkeypatch, SECRET_KEY="change-me-to-a-long-random-string-of-48-characters")
    with pytest.raises(ValidationError) as info:
        _settings()
    assert "SECRET_KEY" in str(info.value)


@pytest.mark.parametrize("value", ["http://ustoi.example", "https://localhost"])
def test_production_refuses_a_non_https_site_url(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    production_env(monkeypatch, SITE_URL=value, ALLOWED_HOSTS='["ustoi.example", "localhost"]')
    with pytest.raises(ValidationError) as info:
        _settings()
    assert "SITE_URL" in str(info.value)


@pytest.mark.parametrize(
    "hosts",
    ['["*"]', '["ustoi.example", "*"]', "[]", '["localhost", "testserver"]', '["other.example"]'],
)
def test_production_refuses_allowed_hosts_without_the_site_or_with_a_wildcard(
    monkeypatch: pytest.MonkeyPatch, hosts: str
) -> None:
    production_env(monkeypatch, ALLOWED_HOSTS=hosts)
    with pytest.raises(ValidationError) as info:
        _settings()
    assert "ALLOWED_HOSTS" in str(info.value)


def test_production_accepts_the_compose_allowed_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    production_env(monkeypatch, ALLOWED_HOSTS='["ustoi.example"]')
    assert _settings().allowed_hosts == ["ustoi.example"]


def test_staging_keeps_its_render_host_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("SITE_URL", "https://ustoi-staging.example")
    monkeypatch.setenv("UPLOADS_ENABLED", "false")
    assert _settings().app_env == "staging"


# ---- a1 I3: development must never run on a public https address ------------------------------


@pytest.mark.parametrize("site", ["https://ustoiman.tj", "https://ustoi.example/"])
def test_development_with_a_public_https_site_url_refuses(
    monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """APP_ENV left out of a production .env means development: refuse instead of failing open
    (no __Host- cookies, no HSTS, /docs public, links and addresses printed to the log)."""
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("SITE_URL", site)
    with pytest.raises(ValidationError) as info:
        _settings()
    assert "APP_ENV" in str(info.value) and "SITE_URL" in str(info.value)
    monkeypatch.setenv("APP_ENV", "development")
    with pytest.raises(ValidationError):
        _settings()


@pytest.mark.parametrize(
    "site", ["http://localhost:8000", "https://localhost:8443", "http://127.0.0.1:8000"]
)
def test_development_on_a_local_address_starts(monkeypatch: pytest.MonkeyPatch, site: str) -> None:
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("SITE_URL", site)
    assert _settings().site_url == site


# ---- per service ------------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_FROM"])
@pytest.mark.parametrize("service", ["web", "worker"])
def test_services_that_send_email_need_smtp(
    monkeypatch: pytest.MonkeyPatch, service: str, missing: str
) -> None:
    extra = {missing: ""}
    if missing == "SMTP_HOST":
        # Without a host the other SMTP values are unused; the message must still name the host.
        extra = {"SMTP_HOST": "", "SMTP_USER": "", "SMTP_PASSWORD": "", "EMAIL_FROM": ""}
    production_env(monkeypatch, **extra)
    if missing == "EMAIL_FROM":
        # SMTP without a sender is refused in every environment, before any service check.
        with pytest.raises(ValidationError) as info:
            _settings()
        assert "EMAIL_FROM" in str(info.value)
        return
    problem = _settings().startup_problem(service)
    assert problem is not None and missing in problem
    assert "smtp-test-password" not in problem


def test_smtp_host_needs_email_from_in_any_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.net")
    monkeypatch.setenv("EMAIL_FROM", "")
    with pytest.raises(ValidationError) as info:
        _settings()
    assert "EMAIL_FROM" in str(info.value)


@pytest.mark.parametrize(
    "value",
    [
        "UstoiMan <no-reply@ustoi.example>\r\nBcc: victim@evil.example",
        "no-reply@ustoi.example, victim@evil.example",
        "not an address",
    ],
)
@pytest.mark.parametrize("name", ["EMAIL_FROM", "EMAIL_REPLY_TO"])
def test_email_from_and_reply_to_must_be_one_clean_address(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    production_env(monkeypatch, **{name: value})
    with pytest.raises(ValidationError) as info:
        _settings()
    assert name in str(info.value) and "evil.example" not in str(info.value)


def test_smtp_security_is_starttls_or_ssl(monkeypatch: pytest.MonkeyPatch) -> None:
    production_env(monkeypatch, SMTP_SECURITY="none")
    with pytest.raises(ValidationError):
        _settings()
    production_env(monkeypatch, SMTP_SECURITY="")
    assert _settings().smtp_security == "starttls"


def test_the_bot_starts_without_smtp_blocklist_or_r2(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exactly what compose.prod.yml gives the bot (task 3 report)."""
    production_env(
        monkeypatch,
        SMTP_HOST="",
        SMTP_USER="",
        SMTP_PASSWORD="",
        BLOCKLIST_SECRET="",
        GOOGLE_CLIENT_SECRET="",
        UPLOADS_ENABLED="false",
        R2_ENDPOINT="",
        R2_ACCESS_KEY_ID="",
        R2_SECRET_ACCESS_KEY="",
        R2_BUCKET="",
        R2_PUBLIC_URL="",
        ADMIN_CODE_SECRET="",
    )
    settings = _settings()
    assert settings.startup_problem("bot") is None
    assert "SMTP_HOST" in (settings.startup_problem("web") or "")


def test_the_worker_starts_without_the_blocklist_key(monkeypatch: pytest.MonkeyPatch) -> None:
    production_env(monkeypatch, BLOCKLIST_SECRET="", UPLOADS_ENABLED="false")
    settings = _settings()
    assert settings.startup_problem("worker") is None
    assert "BLOCKLIST_SECRET" in (settings.startup_problem("web") or "")


def test_a_bot_running_the_worker_needs_what_the_worker_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    production_env(monkeypatch, SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="", RUN_WORKER="1")
    assert "SMTP_HOST" in (_settings().startup_problem("bot") or "")


@pytest.mark.parametrize("service", ["web", "worker"])
def test_admin_code_secret_is_needed_by_site_and_worker(
    monkeypatch: pytest.MonkeyPatch, service: str
) -> None:
    production_env(monkeypatch, ADMIN_CODE_SECRET="")
    assert "ADMIN_CODE_SECRET" in (_settings().startup_problem(service) or "")


R2_VARS = ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PUBLIC_URL")


@pytest.mark.parametrize("missing", R2_VARS)
@pytest.mark.parametrize("service", ["web", "worker"])
def test_services_that_delete_files_need_r2(
    monkeypatch: pytest.MonkeyPatch, service: str, missing: str
) -> None:
    """Review C1: the site and the worker delete photo files; without R2 they would "delete"
    from a local disk and leave the files public in R2. Uploads off does not excuse it."""
    production_env(monkeypatch, UPLOADS_ENABLED="false", **{missing: ""})
    settings = _settings()
    problem = settings.startup_problem(service)
    assert problem is not None and missing in problem
    assert "r2-test-secret-key" not in problem
    assert settings.startup_problem("bot") is None


def test_a_bot_running_the_worker_needs_r2(monkeypatch: pytest.MonkeyPatch) -> None:
    production_env(monkeypatch, RUN_WORKER="1", R2_BUCKET="")
    assert "R2_BUCKET" in (_settings().startup_problem("bot") or "")


def test_the_worker_refuses_to_start_without_r2(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.worker import __main__ as worker_main

    production_env(monkeypatch, UPLOADS_ENABLED="false", R2_ACCESS_KEY_ID="")

    def never(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("the loop must not start")

    monkeypatch.setattr(worker_main, "run_loop", never)
    monkeypatch.setattr(worker_main, "init_sentry", lambda *a, **k: None)
    with pytest.raises(SystemExit) as info:
        worker_main.main()
    assert "R2_ACCESS_KEY_ID" in str(info.value.code)


def test_production_storage_never_falls_back_to_local_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed at use too, for any process that skipped the startup check (a CLI one-off)."""
    from app.services.storage import (
        LocalDiskStorage,
        R2Storage,
        StorageError,
        StorageNotConfigured,
        get_storage,
    )

    production_env(monkeypatch, UPLOADS_ENABLED="false", R2_ENDPOINT="", R2_PUBLIC_URL="")
    get_storage.cache_clear()
    try:
        with pytest.raises(StorageNotConfigured) as info:
            get_storage()
        assert not isinstance(info.value, StorageError)  # never swallowed as "try again"
        assert "R2_ENDPOINT" in str(info.value) and "r2-test-secret-key" not in str(info.value)
        production_env(monkeypatch)
        get_storage.cache_clear()
        assert isinstance(get_storage(), R2Storage)
        # Staging, development and tests keep the local disk without R2.
        for env, site in (("staging", "https://ustoi-staging.example"), ("development", "")):
            monkeypatch.setenv("APP_ENV", env)
            monkeypatch.setenv("SITE_URL", site or "http://localhost:8000")
            monkeypatch.setenv("UPLOADS_ENABLED", "false")
            monkeypatch.setenv("R2_ENDPOINT", "")
            get_settings.cache_clear()
            get_storage.cache_clear()
            assert isinstance(get_storage(), LocalDiskStorage), env
    finally:
        get_settings.cache_clear()
        get_storage.cache_clear()


def test_no_service_checks_outside_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("SITE_URL", "https://ustoi-staging.example")
    monkeypatch.setenv("UPLOADS_ENABLED", "false")
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    settings = _settings()
    assert all(settings.startup_problem(s) is None for s in ("web", "worker", "bot"))


# ---- the processes really refuse --------------------------------------------------------------


def test_the_site_refuses_to_start_without_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import create_app

    production_env(monkeypatch, SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="")
    with pytest.raises(RuntimeError) as info:
        create_app(get_settings())
    assert "SMTP_HOST" in str(info.value)


def test_the_site_starts_with_everything_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import create_app

    production_env(monkeypatch)
    assert create_app(get_settings()) is not None


def test_the_worker_refuses_to_start_without_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.worker import __main__ as worker_main

    production_env(monkeypatch, SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="")

    def never(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("the loop must not start")

    monkeypatch.setattr(worker_main, "run_loop", never)
    monkeypatch.setattr(worker_main, "init_sentry", lambda *a, **k: None)
    with pytest.raises(SystemExit) as info:
        worker_main.main()
    assert "SMTP_HOST" in str(info.value.code)


def test_the_bot_refuses_to_start_when_running_the_worker_without_smtp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.bot import runner

    production_env(monkeypatch, SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="", RUN_WORKER="1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setattr(runner, "init_sentry", lambda *a, **k: None)

    def never(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("main() must stop before creating a Bot")

    monkeypatch.setattr(runner, "Bot", never)
    get_settings.cache_clear()
    with pytest.raises(SystemExit) as info:
        runner.main()
    assert "SMTP_HOST" in str(info.value.code)


# ---- compose.prod.yml and .env.prod.example ---------------------------------------------------


def _compose_env(service: str) -> dict[str, str]:
    from tests.test_deploy_files import COMPOSE, _env

    return _env(yaml.safe_load(COMPOSE.read_text())["services"][service])


def test_compose_gives_smtp_to_site_and_worker_only() -> None:
    """SMTP comes from .env.prod (env_file); the bot gets the secret parts blanked (R-021)."""
    bot = _compose_env("bot")
    for name in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"):
        assert bot.get(name) == "", name
    for service in ("web", "worker"):
        env = _compose_env(service)
        for name in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_FROM"):
            assert env.get(name, None) in (None,), (service, name)  # left to .env.prod


def test_env_prod_example_names_the_smtp_settings_without_values() -> None:
    from tests.test_deploy_files import ENV_EXAMPLE

    lines = ENV_EXAMPLE.read_text().splitlines()
    values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
    for name in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_PORT", "SMTP_SECURITY"):
        assert name in values
    assert values["SMTP_PASSWORD"] == "" and values["SMTP_USER"] == ""
    assert values["EMAIL_FROM"] == "UstoiMan <no-reply@ustoiman.tj>"
    assert "EMAIL_REPLY_TO" in values
    # Brevo is named in a comment only; the code has no provider defaults.
    text = ENV_EXAMPLE.read_text()
    assert "smtp-relay.brevo.com" in text
    assert values["SMTP_HOST"] == ""
