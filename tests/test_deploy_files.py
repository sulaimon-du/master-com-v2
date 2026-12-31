"""Production deploy files (week 12 Task 3): compose.prod.yml, deploy/Caddyfile, deploy/deploy.sh.

The files are checked as text or YAML; deploy.sh is also run against stub `git`, `docker` and
`sleep` commands, so the order of the steps and the stop on a failed migration are real behaviour,
not a grep.
"""

import ipaddress
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.bot.runner import WEBHOOK_PATH
from app.core.body_limit import (
    MULTI_UPLOAD_REQUEST_CAP,
    REQUEST_UPLOAD_REQUEST_CAP,
    UPLOAD_REQUEST_CAP,
)

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "compose.prod.yml"
CADDYFILE = ROOT / "deploy" / "Caddyfile"
DEPLOY = ROOT / "deploy" / "deploy.sh"
ENV_EXAMPLE = ROOT / ".env.prod.example"
DOCKERFILE = ROOT / "Dockerfile"
APP_SERVICES = ("web", "bot", "worker")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


def _env(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    assert isinstance(env, dict), "use the mapping form for environment"
    return {key: "" if value is None else str(value) for key, value in env.items()}


# ---- compose.prod.yml -------------------------------------------------------------------------


def test_only_caddy_publishes_ports_and_only_80_and_443(compose: dict) -> None:
    services = compose["services"]
    published = {name for name, svc in services.items() if svc.get("ports")}
    assert published == {"caddy"}
    host_ports = set()
    for entry in services["caddy"]["ports"]:
        text = str(entry).split("/")[0]
        host_ports.add(int(text.split(":")[-2] if text.count(":") >= 1 else text))
    assert host_ports == {80, 443}
    assert "ports" not in services["db"]
    assert "expose" not in services["db"]


def test_app_services_share_one_image_built_with_the_commit(compose: dict) -> None:
    services = compose["services"]
    images = {services[name]["image"] for name in APP_SERVICES}
    assert len(images) == 1
    build = services["web"]["build"]
    assert build["context"] == "."
    assert "APP_COMMIT" in build["args"]
    assert "${APP_COMMIT" in str(build["args"]["APP_COMMIT"])
    # Only the site builds; the bot and the worker run the very image it built.
    assert "build" not in services["bot"]
    assert "build" not in services["worker"]


def test_web_never_migrates_or_seeds_on_start(compose: dict) -> None:
    env = _env(compose["services"]["web"])
    assert env["RUN_MIGRATIONS"] == "0"
    assert env["RUN_SEED"] == "0"


def test_bot_and_worker_commands(compose: dict) -> None:
    services = compose["services"]
    assert services["bot"]["command"] == ["python", "-m", "app.bot"]
    assert services["worker"]["command"] == ["python", "-m", "app.worker"]


def test_every_service_restarts_unless_stopped(compose: dict) -> None:
    for name, svc in compose["services"].items():
        assert svc.get("restart") == "unless-stopped", name


def test_volumes_for_db_data_and_caddy_data(compose: dict) -> None:
    services = compose["services"]
    assert "db-data:/var/lib/postgresql/data" in services["db"]["volumes"]
    assert "caddy-data:/data" in services["caddy"]["volumes"]
    assert {"db-data", "caddy-data", "caddy-config"} <= set(compose["volumes"])


def test_bot_webhook_url_is_the_site_domain_and_webhook_path(compose: dict) -> None:
    env = _env(compose["services"]["bot"])
    assert env["TELEGRAM_WEBHOOK_URL"] == "https://${SITE_DOMAIN}" + WEBHOOK_PATH


def test_domain_is_one_setting(compose: dict) -> None:
    """SITE_URL, ALLOWED_HOSTS and the webhook URL all come from SITE_DOMAIN in .env.prod."""
    env = _env(compose["services"]["web"])
    assert env["SITE_URL"].startswith("https://${SITE_DOMAIN")
    assert env["ALLOWED_HOSTS"] == '["${SITE_DOMAIN}"]'
    assert _env(compose["services"]["caddy"])["SITE_DOMAIN"] == "${SITE_DOMAIN}"


def test_trusted_proxy_is_the_compose_network_and_no_client_ip_header(compose: dict) -> None:
    """Review Focus 5: uvicorn trusts X-Forwarded-For only from the internal network (Caddy)."""
    subnets = [entry["subnet"] for entry in compose["networks"]["internal"]["ipam"]["config"]]
    for subnet in subnets:
        assert ipaddress.ip_network(subnet).is_private
    web = _env(compose["services"]["web"])
    trusted = [item.strip() for item in web["FORWARDED_ALLOW_IPS"].split(",")]
    assert sorted(trusted) == sorted(subnets)
    assert "*" not in trusted
    for name in APP_SERVICES:
        assert _env(compose["services"][name]).get("CLIENT_IP_HEADER", "") == ""
    for name, svc in compose["services"].items():
        assert svc["networks"] == ["internal"], name


R2_KEYS = ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PUBLIC_URL")
BACKUP_ONLY = (
    "POSTGRES_PASSWORD",
    "AGE_RECIPIENT",
    "BACKUP_S3_ENDPOINT",
    "BACKUP_BUCKET",
    "BACKUP_ACCESS_KEY_ID",
    "BACKUP_SECRET_ACCESS_KEY",
    "BACKUP_PING_URL",
)


def test_secrets_stay_with_the_process_that_needs_them(compose: dict) -> None:
    """R-021: the site gets no bot token; the bot and the worker get no blocklist key and take no
    uploads; the bot gets no media keys and no admin-code key."""
    web = _env(compose["services"]["web"])
    assert web["TELEGRAM_BOT_TOKEN"] == ""
    assert web["TELEGRAM_WEBHOOK_SECRET"] == ""
    for name in ("bot", "worker"):
        env = _env(compose["services"][name])
        assert env["BLOCKLIST_SECRET"] == "", name
        assert env["ADMIN_ENTRY_KEY"] == "", name
        assert env["GOOGLE_CLIENT_SECRET"] == "", name
        assert env["UPLOADS_ENABLED"] == "false", name
    bot = _env(compose["services"]["bot"])
    for key in R2_KEYS:
        assert bot[key] == "", key
    # The bot never makes admin codes; that would need RUN_WORKER, which is off here.
    assert bot["ADMIN_CODE_SECRET"] == ""
    assert bot["RUN_WORKER"] == ""
    # Postgres gets its own three variables only, never the app's env file.
    assert "env_file" not in compose["services"]["db"]


@pytest.mark.parametrize("service", ["web", "worker"])
def test_services_that_delete_files_get_the_media_keys(compose: dict, service: str) -> None:
    """Review C1: the worker's photo purge must delete from R2, so web and worker take the R2
    settings from .env.prod (nothing in compose overrides them)."""
    svc = compose["services"][service]
    assert svc["env_file"] == ".env.prod"
    env = _env(svc)
    for key in R2_KEYS:
        assert key not in env, (service, key)
    assert "ADMIN_CODE_SECRET" not in env, service


@pytest.mark.parametrize("service", APP_SERVICES)
def test_backup_and_postgres_secrets_never_reach_the_app(compose: dict, service: str) -> None:
    """Review I1: the backup token can delete backups; only the backup service gets it."""
    env = _env(compose["services"][service])
    for key in BACKUP_ONLY:
        assert env[key] == "", (service, key)
    assert "${POSTGRES_PASSWORD" in env["DATABASE_URL"]


def test_healthchecks(compose: dict) -> None:
    services = compose["services"]
    assert "pg_isready" in str(services["db"]["healthcheck"]["test"])
    web_check = str(services["web"]["healthcheck"]["test"])
    # The site refuses unknown Host headers, so the check sends the real domain.
    assert "/health" in web_check and "SITE_DOMAIN" in web_check
    assert "/health" in str(services["bot"]["healthcheck"]["test"])
    backup = services["backup"]["healthcheck"]
    assert backup["test"] == ["CMD", "backup-health.sh"]
    # Review M8: "healthy" within seconds of a deploy, not after the first 5-minute interval.
    assert backup["start_interval"] == "5s" and backup["start_period"]
    assert services["worker"]["healthcheck"] == {"disable": True}
    assert services["web"]["depends_on"]["db"]["condition"] == "service_healthy"


def test_backup_service_is_defined(compose: dict) -> None:
    """Task 4 filled the placeholder: tests/test_backup_scripts.py checks the service."""
    assert "backup" in compose["services"]


# ---- deploy/Caddyfile ---------------------------------------------------------------------------


def _caddy() -> str:
    # Drop comments so a commented-out directive never satisfies a check.
    return "\n".join(line.split("#", 1)[0] for line in CADDYFILE.read_text().splitlines())


def _bytes(size: str) -> int:
    match = re.fullmatch(r"(\d+)\s*(B|KB|KiB|MB|MiB|GB|GiB)?", size)
    assert match, size
    units = {"B": 1, "KB": 10**3, "KiB": 2**10, "MB": 10**6, "MiB": 2**20}
    units |= {"GB": 10**9, "GiB": 2**30}
    return int(match.group(1)) * units[match.group(2) or "B"]


def test_caddy_site_address_comes_from_site_domain() -> None:
    assert re.search(r"^\{\$SITE_DOMAIN\}\s*\{", _caddy(), re.MULTILINE)


def test_caddy_sets_hsts_and_encode() -> None:
    text = _caddy()
    assert re.search(r'Strict-Transport-Security\s+"max-age=\d{8,}', text)
    assert re.search(r"^\s*encode\s+\S", text, re.MULTILINE)


def test_caddy_body_limit_fits_the_biggest_upload_form() -> None:
    """Review Focus 1: Caddy must never cut an upload the app accepts (10 photos of 10 MB)."""
    match = re.search(r"request_body\s*\{\s*max_size\s+(\S+)\s*\}", _caddy())
    assert match
    limit = _bytes(match.group(1))
    assert limit >= 12 * 10**6
    assert limit >= max(MULTI_UPLOAD_REQUEST_CAP, REQUEST_UPLOAD_REQUEST_CAP, UPLOAD_REQUEST_CAP)


def test_caddy_proxies_the_site_and_routes_the_webhook_to_the_bot() -> None:
    text = _caddy()
    assert re.search(r"reverse_proxy\s+web:8000", text)
    match = re.search(r"handle\s+(\S+)\s*\{\s*reverse_proxy\s+bot:8000\b", text)
    assert match and match.group(1) == WEBHOOK_PATH
    # The webhook block comes before the catch-all, and the bot gets nothing else (not /health).
    assert text.index("bot:8000") < text.index("web:8000")
    assert text.count("bot:8000") == 1


def test_caddy_trusts_no_forwarded_headers_from_the_internet() -> None:
    assert "trusted_proxies" not in _caddy()
    assert "client_ip_headers" not in _caddy()


def test_caddy_logs_no_visitor_addresses_or_urls() -> None:
    """Review M1: Caddy's error log (every 502 during a deploy) would carry the visitor's IP and
    the full URI with tokens. Checked live with caddy:2.10.2-alpine: the remaining error line
    has the error, status and duration only (prB-fix-report.md)."""
    text = _caddy()
    assert re.search(r"log default \{\s*exclude http\.log\.error http\.stdlib\s*\}", text)
    errors = re.search(r"log errors \{(.*?)\n\t\}", text, re.S)
    assert errors, "the error log is kept, filtered"
    assert "include http.log.error" in errors.group(1)
    assert re.search(r"fields \{\s*request delete\s*\}", errors.group(1))
    # No access log anywhere: a `log` directive in a site block (everything after the global
    # options block, which ends at the first unindented brace) would turn one on, at any depth.
    global_options, sites = text.split("\n}\n", 1)
    assert "log errors" in global_options and "{$SITE_DOMAIN}" in sites
    assert not re.search(r"^\s*(log|log_append|log_name)\b", sites, re.M)


# ---- Dockerfile and env example -------------------------------------------------------------


def test_dockerfile_bakes_app_commit_into_the_runtime_image() -> None:
    runtime = DOCKERFILE.read_text().split("AS runtime", 1)[1]
    assert re.search(r"^ARG APP_COMMIT", runtime, re.MULTILINE)
    assert re.search(r"^ENV APP_COMMIT=\$\{?APP_COMMIT\}?", runtime, re.MULTILINE)


def test_env_prod_example_names_variables_without_secret_values() -> None:
    values = {}
    for line in ENV_EXAMPLE.read_text().splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    for key in ("SITE_DOMAIN", "POSTGRES_PASSWORD", "SECRET_KEY", "TELEGRAM_BOT_TOKEN"):
        assert key in values
    for key in (
        "POSTGRES_PASSWORD",
        "SECRET_KEY",
        "ADMIN_CODE_SECRET",
        "ADMIN_ENTRY_KEY",
        "BLOCKLIST_SECRET",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_WEBHOOK_SECRET",
        "R2_SECRET_ACCESS_KEY",
        "SMTP_PASSWORD",
    ):
        assert values.get(key, "") == "", key
    assert values.get("CLIENT_IP_HEADER", "") == ""
    assert not (ROOT / ".env.prod.example").is_symlink()
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", ".env.prod.example"],  # noqa: S607
        cwd=ROOT,
        check=False,
    )
    assert ignored.returncode == 1, ".env.prod.example must be committed"


# ---- deploy/deploy.sh -------------------------------------------------------------------------


def test_deploy_script_is_strict() -> None:
    lines = [line for line in DEPLOY.read_text().splitlines() if line and not line.startswith("#")]
    assert lines[0] == "set -euo pipefail"


STUB = """#!/bin/sh
echo "{name} $*" >> "$CALLS"
case "{name} $*" in
  *"$FAIL_ON"*) [ -n "$FAIL_ON" ] && exit 1 ;;
esac
case "$*" in
  *"rev-parse"*) echo abc1234 ;;
  *"printenv APP_COMMIT"*) [ -n "$LIVE_COMMIT" ] || exit 1; echo "$LIVE_COMMIT" ;;
  *"diff --name-only"*) [ -n "$NEW_MIGRATION" ] && echo "$NEW_MIGRATION" ;;
  *"cat /etc/caddy/Caddyfile"*) echo "$CADDY_LIVE" ;;
  *"ps --status running --quiet db"*) [ -n "$DB_RUNNING" ] && echo c0ffee ;;
  *"ps --status running --services"*) for s in $RUNNING_SERVICES; do echo "$s"; done ;;
  *"ps --quiet bot worker"*) echo b07; echo 30c ;;
  *"State.StartedAt"*) if [ -n "$RESTARTING" ]; then wc -l <"$CALLS"; else echo t0; fi ;;
  *"volume ls"*) [ -n "$HAS_DB_VOLUME" ] && echo ustoiman_db-data ;;
esac
exit 0
"""


def _deploy(
    tmp_path: Path,
    *,
    fail_on: str = "",
    db_running: bool = True,
    db_volume: bool = True,
    backup: bool = True,
    running: str = "bot worker",
    restarting: str = "",
    args: tuple[str, ...] = (),
    new_migration: str = "",
    caddy_live: str = "same",
    live_commit: str = "",
    last_good: str = "",
):
    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    shutil.copy(DEPLOY, repo / "deploy" / "deploy.sh")
    (repo / ".env.prod").write_text("SITE_DOMAIN=example.test\n")
    (repo / "compose.prod.yml").write_text("services: {}\n")
    (repo / "deploy" / "Caddyfile").write_text("same\n")
    (repo / ".git").mkdir()
    if last_good:
        (repo / ".git" / "ustoiman-last-good").write_text(last_good + "\n")
    calls = tmp_path / "calls.log"
    if backup:
        (repo / "deploy" / "backup.sh").write_text(
            f'echo "backup.sh" >> "{calls}"\n'
            'if [ -n "$FAIL_ON" ]; then case "backup.sh" in *"$FAIL_ON"*) exit 1 ;; esac; fi\n'
        )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("git", "docker", "sleep"):
        stub = bin_dir / name
        stub.write_text(STUB.replace("{name}", name))
        stub.chmod(0o755)
    result = subprocess.run(  # noqa: S603
        ["/usr/bin/env", "bash", str(repo / "deploy" / "deploy.sh"), *args],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "CALLS": str(calls),
            "FAIL_ON": fail_on,
            "DB_RUNNING": "1" if db_running else "",
            "HAS_DB_VOLUME": "1" if db_volume else "",
            "RUNNING_SERVICES": running,
            "RESTARTING": restarting,
            "NEW_MIGRATION": new_migration,
            "CADDY_LIVE": caddy_live,
            "LIVE_COMMIT": live_commit,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    return result, lines


def _docker_actions(lines: list[str]) -> list[str]:
    """Docker calls apart from reading which version runs, which changes nothing."""
    return [x for x in lines if x.startswith("docker") and "printenv APP_COMMIT" not in x]


def _index(lines: list[str], fragment: str, start: int = 0) -> int:
    hits = [i for i, line in enumerate(lines) if fragment in line and i >= start]
    assert hits, f"{fragment!r} not called; calls: {lines}"
    return hits[0]


def test_deploy_runs_the_steps_in_order(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path)
    assert result.returncode == 0, result.stderr
    pull = _index(calls, "git pull --ff-only")
    order = [
        pull,
        # The commit is read after the pull (an earlier read only records the running commit).
        _index(calls, "git rev-parse --short HEAD", start=pull),
        _index(calls, " build"),
        _index(calls, "backup.sh"),
        _index(calls, "run --rm web alembic upgrade head"),
        _index(calls, " up -d"),
        _index(calls, "/health/ready"),
    ]
    assert order == sorted(order)
    for line in calls:
        if line.startswith("docker compose"):
            assert "-f compose.prod.yml" in line and "--env-file .env.prod" in line


@pytest.mark.parametrize(("good", "hint"), [("1e55e11", True), ("abc1234", False), ("", False)])
def test_the_way_back_is_the_last_version_that_passed(
    tmp_path: Path, good: str, hint: bool
) -> None:
    """Never the broken version itself, which is what runs when a failed deploy is repeated."""
    result, _ = _deploy(tmp_path, live_commit="bad0bad", last_good=good, fail_on="/health/ready")
    assert result.returncode != 0
    assert ("deploy.sh --commit 1e55e11" in result.stderr) is hint
    assert "--commit bad0bad" not in result.stderr and "--commit abc1234" not in result.stderr
    noted = tmp_path / "repo" / ".git" / "ustoiman-last-good"
    assert (noted.read_text().strip() if noted.exists() else "") == good


def test_a_deploy_that_passes_is_noted_as_good(tmp_path: Path) -> None:
    result, _ = _deploy(tmp_path)
    assert result.returncode == 0, result.stderr
    noted = tmp_path / "repo" / ".git" / "ustoiman-last-good"
    assert noted.read_text().strip() == "abc1234"


def test_deploy_passes_the_commit_to_the_build(tmp_path: Path) -> None:
    text = DEPLOY.read_text()
    assert re.search(r"APP_COMMIT=\"?\$\(git rev-parse --short HEAD\)", text)
    assert re.search(r"export APP_COMMIT", text)


def test_failed_migration_stops_before_anything_restarts(tmp_path: Path) -> None:
    """Review Focus 3: old containers keep serving; the script exits non-zero and says why."""
    result, calls = _deploy(tmp_path, fail_on="alembic upgrade head")
    assert result.returncode != 0
    assert not any(" up " in line or "up -d" in line for line in calls)
    assert not any("/health/ready" in line for line in calls)
    assert "migration" in result.stderr.lower()
    assert "old containers keep serving" in result.stderr.lower()


@pytest.mark.parametrize("fail_on", ["backup.sh", "ps --status running"])
def test_failed_backup_stops_before_migrations(tmp_path: Path, fail_on: str) -> None:
    """A backup that fails, or a database whose state cannot be read, never gets skipped."""
    result, calls = _deploy(tmp_path, fail_on=fail_on)
    assert result.returncode != 0
    assert "backup" in result.stderr.lower()
    assert not any("alembic" in line for line in calls)


def test_missing_backup_script_fails_clearly(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, backup=False)
    assert result.returncode != 0
    assert "deploy/backup.sh" in result.stderr
    assert not any(" build" in line or "alembic" in line for line in calls)


def test_first_deploy_without_a_database_skips_the_backup(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, db_running=False, db_volume=False)
    assert result.returncode == 0, result.stderr
    assert "first deploy" in result.stdout
    assert not any("backup.sh" in line for line in calls)
    assert not any("up -d --wait db" in line for line in calls)
    assert _index(calls, "volume ls") < _index(calls, "alembic upgrade head")
    assert _index(calls, "alembic upgrade head") < _index(calls, " up -d")


def test_a_stopped_database_with_data_is_started_and_backed_up(tmp_path: Path) -> None:
    """Review M2: a stopped db is not a first deploy; its data gets a backup before migrating."""
    result, calls = _deploy(tmp_path, db_running=False, db_volume=True)
    assert result.returncode == 0, result.stderr
    assert "name=^ustoiman_db-data$" in calls[_index(calls, "docker volume ls")]
    start = _index(calls, "up -d --wait db")
    assert start < _index(calls, "backup.sh") < _index(calls, "alembic upgrade head")
    assert "first deploy" not in result.stdout


@pytest.mark.parametrize("fail_on", ["up -d --wait db", "volume ls"])
def test_a_stopped_database_that_cannot_be_checked_or_started_stops_the_deploy(
    tmp_path: Path, fail_on: str
) -> None:
    result, calls = _deploy(tmp_path, db_running=False, db_volume=True, fail_on=fail_on)
    assert result.returncode != 0
    assert "backup was not taken" in result.stderr
    assert not any("backup.sh" in line or "alembic" in line for line in calls)


def test_deploy_checks_that_the_bot_and_the_worker_stay_up(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path)
    assert result.returncode == 0, result.stderr
    ready = _index(calls, "/health/ready")
    bot = _index(calls, "exec -T bot")
    look = "ps --status running --services bot worker"
    checks = [i for i, line in enumerate(calls) if look in line]
    started = [i for i, line in enumerate(calls) if "State.StartedAt" in line]
    assert ready < bot < started[0] < checks[0] and checks[-1] < started[1]
    assert len(checks) == 4 and all("sleep 5" in calls[i - 1] for i in checks)
    assert "is live" in result.stdout


@pytest.mark.parametrize(
    ("running", "restarting", "fail_on"),
    [
        ("bot", "", ""),
        ("worker", "", ""),
        ("", "", ""),
        # Rehearsal 2026-12-31: up at every look, but crashing in between.
        ("bot worker", "bot", ""),
        ("bot worker", "", "exec -T bot"),
    ],
)
def test_a_bot_or_worker_that_is_down_or_restarting_fails_the_deploy(
    tmp_path: Path, running: str, restarting: str, fail_on: str
) -> None:
    """Review M4: a bot or worker stuck on a startup problem must not read as "is live"."""
    result, _ = _deploy(tmp_path, running=running, restarting=restarting, fail_on=fail_on)
    assert result.returncode != 0
    assert "bot or the worker" in result.stderr
    assert "is live" not in result.stdout


def test_health_check_failure_exits_non_zero(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, fail_on="/health/ready")
    assert result.returncode != 0
    assert sum("/health/ready" in line for line in calls) > 1  # it retried
    assert "health" in result.stderr.lower()


def test_an_invalid_caddyfile_stops_before_the_switch(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, fail_on="caddy validate")
    assert result.returncode != 0
    assert "old containers keep serving" in result.stderr
    assert not any(" up -d" in line or "alembic" in line for line in calls)


@pytest.mark.parametrize(("live", "restarts"), [("same", False), ("old", True)])
def test_caddy_restarts_only_for_a_changed_caddyfile(
    tmp_path: Path, live: str, restarts: bool
) -> None:
    """Compose does not see a changed bind-mounted file; Caddy would keep the old settings."""
    result, calls = _deploy(tmp_path, caddy_live=live)
    assert result.returncode == 0, result.stderr
    assert any("--force-recreate caddy" in line for line in calls) is restarts


def test_going_back_builds_the_old_commit_without_migrating(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, args=("--commit", "1234567"))
    assert result.returncode == 0, result.stderr
    order = [
        _index(calls, "git checkout --quiet --detach 1234567"),
        _index(calls, " build"),
        _index(calls, "backup.sh"),
        _index(calls, " up -d"),
        _index(calls, "/health/ready"),
        _index(calls, "git checkout --quiet main"),
    ]
    assert order == sorted(order)
    assert not any("git pull" in line or "alembic" in line or "app.seed" in line for line in calls)


def test_going_back_returns_to_main_after_a_failure(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, args=("--commit", "1234567"), fail_on=" build")
    assert result.returncode != 0
    assert calls[-1] == "git checkout --quiet main"


def test_going_back_past_a_migration_needs_the_explicit_flag(tmp_path: Path) -> None:
    new = "migrations/versions/0099_new.py"
    result, calls = _deploy(tmp_path, args=("--commit", "1234567"), new_migration=new)
    assert result.returncode != 0
    assert new in result.stderr and "--allow-newer-schema" in result.stderr
    assert not any("checkout" in line for line in calls) and _docker_actions(calls) == []
    (tmp_path / "again").mkdir()
    result, _ = _deploy(
        tmp_path / "again",
        args=("--commit", "1234567", "--allow-newer-schema"),
        new_migration=new,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "args", [("--commit",), ("--commit", "main; id"), ("--force",), ("--allow-newer-schema",)]
)
def test_deploy_refuses_unknown_arguments(tmp_path: Path, args: tuple[str, ...]) -> None:
    result, calls = _deploy(tmp_path, args=args)
    assert result.returncode == 2 and "usage" in result.stderr
    assert calls == []


def test_failed_pull_changes_nothing(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, fail_on="git pull")
    assert result.returncode != 0
    assert _docker_actions(calls) == []


# ---- audit additions (triage: a1 I1, M1, M3; a3 M5) -------------------------------------------


def _prod_settings(monkeypatch: pytest.MonkeyPatch, **env: str):  # type: ignore[no-untyped-def]
    from app.core.config import Settings, get_settings

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SITE_URL", "https://ustoi.example")
    monkeypatch.setenv("ALLOWED_HOSTS", '["ustoi.example"]')
    monkeypatch.delenv("CLIENT_IP_HEADER", raising=False)
    monkeypatch.delenv("TRUST_CLIENT_IP_HEADER", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_production_refuses_a_client_ip_header_without_the_opt_in(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """a1 M3: the staging CF-Connecting-IP copied to the VPS would let anyone pick their IP."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as info:
        _prod_settings(monkeypatch, CLIENT_IP_HEADER="CF-Connecting-IP")
    message = str(info.value)
    assert "CLIENT_IP_HEADER" in message and "TRUST_CLIENT_IP_HEADER" in message


def test_production_accepts_a_client_ip_header_with_the_opt_in_or_none(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    opted = _prod_settings(
        monkeypatch, CLIENT_IP_HEADER="CF-Connecting-IP", TRUST_CLIENT_IP_HEADER="1"
    )
    assert opted.client_ip_header == "CF-Connecting-IP"
    assert _prod_settings(monkeypatch, CLIENT_IP_HEADER="").client_ip_header in (None, "")
    assert _prod_settings(monkeypatch).client_ip_header is None


def test_staging_keeps_its_client_ip_header_without_the_opt_in(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    settings = _prod_settings(monkeypatch, APP_ENV="staging", CLIENT_IP_HEADER="CF-Connecting-IP")
    assert settings.client_ip_header == "CF-Connecting-IP"


def _through_uvicorn_proxy_headers(trusted: str, client: str, headers: dict[str, str]):  # type: ignore[no-untyped-def]
    import asyncio

    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    seen: dict = {}

    async def app(scope, receive, send):  # type: ignore[no-untyped-def]
        seen.update(scope)

    scope = {
        "type": "http",
        "scheme": "http",
        "client": (client, 40000),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts=trusted)(scope, None, None))  # type: ignore[arg-type]
    return seen["client"][0], seen["scheme"]


def test_requests_from_caddy_carry_the_real_ip_and_https(compose: dict) -> None:
    """a1 I1: the visitor's address reaches the rate limits and the scheme is https (Google)."""
    trusted = _env(compose["services"]["web"])["FORWARDED_ALLOW_IPS"]
    # Caddy (trusts no proxies) replaces whatever X-Forwarded-For the visitor sent.
    headers = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}
    real = ("203.0.113.9", "https")
    assert _through_uvicorn_proxy_headers(trusted, "172.30.0.7", headers) == real
    assert _through_uvicorn_proxy_headers(trusted, "fd00:30::7", headers) == real
    # Even if a forged entry got through, the rightmost untrusted address wins.
    forged = {"X-Forwarded-For": "6.6.6.6, 203.0.113.9", "X-Forwarded-Proto": "https"}
    assert _through_uvicorn_proxy_headers(trusted, "172.30.0.7", forged)[0] == "203.0.113.9"


def test_forwarded_headers_from_outside_the_network_are_ignored(compose: dict) -> None:
    trusted = _env(compose["services"]["web"])["FORWARDED_ALLOW_IPS"]
    headers = {"X-Forwarded-For": "6.6.6.6", "X-Forwarded-Proto": "https"}
    assert _through_uvicorn_proxy_headers(trusted, "198.51.100.4", headers) == (
        "198.51.100.4",
        "http",
    )


def test_every_service_rotates_its_docker_logs(compose: dict) -> None:
    for name, svc in compose["services"].items():
        logging = svc.get("logging") or {}
        assert logging.get("driver") in {"local", "json-file"}, name
        assert logging["options"]["max-size"], name
        assert int(logging["options"]["max-file"]) <= 5, name


def test_uvicorn_runs_with_timeouts_a_concurrency_limit_and_no_access_log(tmp_path: Path) -> None:
    """a3 M5, a1 M1: no access log (reset tokens and IPs in query strings never reach disk)."""
    log = tmp_path / "calls.log"
    stub = tmp_path / "uvicorn"
    stub.write_text(f'#!/bin/sh\necho "uvicorn $*" >> "{log}"\n')
    stub.chmod(0o755)
    subprocess.run(  # noqa: S603
        ["/bin/sh", str(ROOT / "deploy" / "entrypoint.sh")],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        check=True,
    )
    call = log.read_text()
    assert "--no-access-log" in call
    assert re.search(r"--timeout-keep-alive \d+", call)
    assert re.search(r"--limit-concurrency \d+", call)
    assert "--proxy-headers" in call


def test_caddy_upstream_keepalive_is_shorter_than_uvicorns(tmp_path: Path) -> None:
    """Caddy must drop an idle upstream connection before uvicorn does, or a reuse races to 502."""
    caddy = re.search(r"keepalive\s+(\d+)s", _caddy())
    entry = re.search(
        r"--timeout-keep-alive \"?\$\{UVICORN_KEEP_ALIVE:-(\d+)\}",
        (ROOT / "deploy" / "entrypoint.sh").read_text(),
    )
    assert caddy and entry
    assert int(caddy.group(1)) < int(entry.group(1))


def test_caddy_sets_server_timeouts() -> None:
    text = _caddy()
    match = re.search(r"servers\s*\{\s*timeouts\s*\{([^}]*)\}", text)
    assert match
    timeouts = match.group(1)
    for key in ("read_header", "read_body", "idle"):
        assert re.search(rf"\b{key}\s+\d+[smh]", timeouts), key


@pytest.mark.parametrize(
    "path",
    [
        "/master/avatar",
        "/master/portfolio/collections/12/photos",
        "/master/onboarding/collection",
        "/requests/5/photos",
        "/requests/5/chat/9/photos",
        "/admin/imports",
    ],
)
def test_caddy_small_body_cap_spares_every_upload_route(path: str) -> None:
    """Every route the site accepts a big body on is outside Caddy's small default cap."""
    from fnmatch import fnmatchcase

    from app.core.body_limit import (
        IMPORT_UPLOAD_PATH,
        is_multi_upload_path,
        is_request_upload_path,
        is_upload_path,
    )

    assert (
        is_upload_path(path)
        or is_multi_upload_path(path)
        or is_request_upload_path(path)
        or path == IMPORT_UPLOAD_PATH
    )
    match = re.search(r"@small_body\s*\{\s*not\s+path\s+([^\n]+)\n\s*\}", _caddy())
    assert match
    globs = match.group(1).split()
    assert any(fnmatchcase(path, glob) for glob in globs)


def test_caddy_small_body_cap_fits_every_other_form_and_the_webhook() -> None:
    from app.core.body_limit import DEFAULT_CAP

    match = re.search(r"request_body\s+@small_body\s*\{\s*max_size\s+(\S+)\s*\}", _caddy())
    assert match
    assert _bytes(match.group(1)) >= 1_000_000 > DEFAULT_CAP
