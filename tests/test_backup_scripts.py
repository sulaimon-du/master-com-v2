"""Backups and restore (week 12 Task 4): deploy/backup.sh, deploy/restore.sh, the S3 helper.

The pruning rule is tested on the real function; the shell scripts are checked as text and run
against stub `pg_dump`, `age`, `psql`, `pg_restore` and `python3`, so the refusals and the temp
directory clean-up are real behaviour. The full backup -> restore run against MinIO is the
recorded manual test in docs/LAUNCH.md, section 15 «Проверка восстановления».
"""

import importlib.util
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
BACKUP = DEPLOY / "backup.sh"
RESTORE = DEPLOY / "restore.sh"
LOOP = DEPLOY / "backup-loop.sh"
HEALTH = DEPLOY / "backup-health.sh"
HELPER = DEPLOY / "backup" / "s3_backup.py"
SCRIPTS = (BACKUP, RESTORE, LOOP, HEALTH)


def _helper():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("s3_backup", HELPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


s3_backup = _helper()
NOW = datetime(2026, 12, 20, 3, 0, 5, tzinfo=UTC)


def _key(when: datetime) -> str:
    return f"db/ustoiman-{when:%Y%m%d-%H%M%S}.dump.age"


# ---- pruning (Review Focus 4: an older backup is never pruned by mistake) ----------------------


def test_sixteen_nightly_backups_keep_fourteen_days() -> None:
    """Tonight's backup plus 15 earlier nights: the 14 newest stay, the two oldest go."""
    keys = [_key(NOW - timedelta(days=age, seconds=5)) for age in range(16)]
    doomed = s3_backup.select_prunable(keys, NOW)
    assert sorted(doomed) == sorted(_key(NOW - timedelta(days=age, seconds=5)) for age in (14, 15))
    # Exactly 14 days old, to the second, is still inside the window.
    assert s3_backup.select_prunable([_key(NOW - timedelta(days=14)), _key(NOW)], NOW) == []


def test_judged_by_the_key_date_and_order_does_not_matter() -> None:
    keys = [_key(NOW - timedelta(days=d)) for d in (20, 1, 30, 0, 15)]
    doomed = s3_backup.select_prunable(keys, NOW)
    assert sorted(doomed) == sorted(_key(NOW - timedelta(days=d)) for d in (20, 30, 15))


def test_the_newest_backup_is_never_deleted_even_when_old() -> None:
    """Backups stopped a month ago: the last one stays, whatever its age."""
    keys = [_key(NOW - timedelta(days=d)) for d in (40, 35, 31)]
    doomed = s3_backup.select_prunable(keys, NOW)
    assert _key(NOW - timedelta(days=31)) not in doomed
    assert len(doomed) == 2
    assert s3_backup.select_prunable([keys[0]], NOW) == []


@pytest.mark.parametrize(
    "key",
    [
        "db/ustoiman-20200101-000000.dump",  # not encrypted
        "db/other-20200101-000000.dump.age",
        "db/ustoiman-20201399-000000.dump.age",  # not a date
        "db/notes.txt",
        "ustoiman-20200101-000000.dump.age",  # outside the prefix
        "db/sub/ustoiman-20200101-000000.dump.age",
    ],
)
def test_keys_that_are_not_backups_are_never_touched(key: str) -> None:
    keys = [key, _key(NOW - timedelta(days=1)), _key(NOW)]
    assert s3_backup.select_prunable(keys, NOW) == []


def test_keep_days_must_be_positive() -> None:
    with pytest.raises(ValueError):
        s3_backup.select_prunable([_key(NOW)], NOW, keep_days=0)


def test_latest_is_by_key_date() -> None:
    keys = [_key(NOW - timedelta(days=d)) for d in (3, 0, 7)] + ["db/zzz"]
    assert s3_backup.backups(keys)[-1][1] == _key(NOW)


def test_backup_key_format_matches_the_script() -> None:
    text = BACKUP.read_text()
    assert 'stamp="$(date -u +%Y%m%d-%H%M%S)"' in text
    assert 'name="ustoiman-$stamp.dump.age"' in text
    assert 'key="db/$name"' in text
    assert s3_backup.key_time(_key(NOW)) == NOW.replace(microsecond=0)


# ---- script text --------------------------------------------------------------------------------


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_scripts_are_strict_and_executable(script: Path) -> None:
    lines = [line for line in script.read_text().splitlines() if line and line[0] != "#"]
    assert lines[0] == "set -euo pipefail"
    assert script.stat().st_mode & 0o111


@pytest.mark.parametrize("script", (BACKUP, RESTORE), ids=lambda p: p.name)
def test_temp_area_is_mktemp_and_removed_on_exit(script: Path) -> None:
    text = script.read_text()
    assert "umask 077" in text
    assert 'work="$(mktemp -d)"' in text
    assert "trap 'rm -rf \"$work\"' EXIT" in text
    # Every file the script writes lives under $work.
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for target in re.findall(r"(?:\s-o\s+|[^<\w-]>)\s*\"?([^\s\"]+)", code):
        if target.startswith(("/dev/null", "&2", "$status")):
            continue
        assert target.startswith("$work/"), target


def test_backup_never_writes_a_plain_dump() -> None:
    text = BACKUP.read_text()
    # pg_dump writes to the pipe only, straight into age.
    assert re.search(r"pg_dump [^\n]*\\\n\s*\| age ", text)
    code = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
    assert "pg_dump" in code and " -f " not in code and "--file" not in code
    assert "AGE-SECRET-KEY" not in text  # only public keys here


def test_prune_runs_only_after_the_upload() -> None:
    text = BACKUP.read_text()
    assert text.index('put "$work/$name" "$key"') < text.index("prune --keep-days")


def test_restore_reads_the_key_file_from_age_identity_file() -> None:
    text = RESTORE.read_text()
    assert 'age -d -i "$AGE_IDENTITY_FILE"' in text
    assert "--single-transaction" in text and "--exit-on-error" in text


def test_loop_runs_at_three_dushanbe_time() -> None:
    text = LOOP.read_text()
    assert 'at="${BACKUP_AT:-03:00}"' in text
    assert "TZ=Asia/Dushanbe" in text


# ---- compose and settings -----------------------------------------------------------------------


def test_backup_service_in_production_compose() -> None:
    compose = yaml.safe_load((ROOT / "compose.prod.yml").read_text())
    service = compose["services"]["backup"]
    assert service["build"] == {"context": "./deploy", "dockerfile": "backup/Dockerfile"}
    assert "env_file" not in service, "the backup service gets no app secrets"
    assert "ports" not in service
    env = service["environment"]
    assert env["PGHOST"] == "db"
    for name in (
        "AGE_RECIPIENT",
        "BACKUP_S3_ENDPOINT",
        "BACKUP_BUCKET",
        "BACKUP_ACCESS_KEY_ID",
        "BACKUP_SECRET_ACCESS_KEY",
    ):
        assert env[name].startswith("${" + name + ":?"), name
    assert "AGE_IDENTITY_FILE" not in env, "the private key never goes to the server"
    assert service["depends_on"]["db"]["condition"] == "service_healthy"


def test_env_example_lists_the_backup_settings_without_values() -> None:
    values = {}
    for line in (ROOT / ".env.prod.example").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name] = value
    for name in (
        "BACKUP_S3_ENDPOINT",
        "BACKUP_BUCKET",
        "BACKUP_ACCESS_KEY_ID",
        "BACKUP_SECRET_ACCESS_KEY",
        "AGE_RECIPIENT",
    ):
        assert values[name] == "", name


def test_deploy_backs_up_in_the_backup_image() -> None:
    text = (DEPLOY / "deploy.sh").read_text()
    assert '"${compose[@]}" run --rm --no-deps backup backup.sh' in text


def test_restore_test_compose_has_no_named_volumes_and_local_ports_only() -> None:
    compose = yaml.safe_load((ROOT / "compose.restore-test.yml").read_text())
    assert "volumes" not in compose
    for name, service in compose["services"].items():
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:"), (name, port)
    assert compose["services"]["backup"]["build"]["dockerfile"] == "backup/Dockerfile"


def test_backup_image_copies_the_scripts() -> None:
    text = (DEPLOY / "backup" / "Dockerfile").read_text()
    assert text.startswith("#") and "FROM postgres:16-" in text
    assert "COPY backup.sh restore.sh backup-loop.sh backup-health.sh /opt/ustoiman-backup/" in text
    assert "USER postgres" in text


# ---- scripts run against stubs ------------------------------------------------------------------

STUB = """#!/bin/sh
echo "{name} $*" >> "$CALLS"
case "{name}" in
  psql) echo "$OBJECTS" ;;
  python3)
    case "$*" in *" latest"*) echo db/ustoiman-20261201-030000.dump.age ;; esac
    case "$*" in *" get "*) echo ciphertext > "$4" ;; esac ;;
  age)
    case "$*" in *"-d "*)
      [ -n "$AGE_FAIL" ] && exit 1
      out=""; prev=""
      for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done
      echo plain > "$out"; echo "$out" >> "$PLAIN_PATHS" ;;
    esac ;;
esac
exit 0
"""


def _run(tmp_path: Path, script: Path, *args: str, objects: str = "0", age_fail: bool = False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("psql", "pg_restore", "pg_dump", "python3", "age"):
        stub = bin_dir / name
        stub.write_text(STUB.replace("{name}", name))
        stub.chmod(0o755)
    key = tmp_path / "identity.txt"
    key.write_text("throwaway\n")
    calls = tmp_path / "calls.log"
    plain = tmp_path / "plain.log"
    result = subprocess.run(  # noqa: S603
        ["/usr/bin/env", "bash", str(script), *args],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "CALLS": str(calls),
            "PLAIN_PATHS": str(plain),
            "OBJECTS": objects,
            "AGE_FAIL": "1" if age_fail else "",
            "AGE_IDENTITY_FILE": str(key),
            "TMPDIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    paths = plain.read_text().splitlines() if plain.exists() else []
    return result, lines, paths


def test_restore_refuses_a_non_empty_database_without_force(tmp_path: Path) -> None:
    result, calls, _ = _run(tmp_path, RESTORE, "latest", "postgresql://u@h/db", objects="12")
    assert result.returncode != 0
    assert "not empty" in result.stderr and "--force" in result.stderr
    assert not any(line.startswith(("python3", "age", "pg_restore")) for line in calls)


def test_restore_with_force_replaces_the_contents(tmp_path: Path) -> None:
    result, calls, paths = _run(
        tmp_path, RESTORE, "--force", "latest", "postgresql+psycopg://u@h/db", objects="12"
    )
    assert result.returncode == 0, result.stderr
    restore = next(line for line in calls if line.startswith("pg_restore --dbname"))
    assert "--clean --if-exists" in restore
    assert "--dbname=postgresql://u@h/db" in restore  # driver suffix dropped for libpq
    # The plain dump was only inside the temp directory, which is gone now.
    assert paths and all(not Path(p).exists() for p in paths)
    assert all(Path(p).parent.parent == tmp_path for p in paths)


def test_restore_into_an_empty_database(tmp_path: Path) -> None:
    result, calls, _ = _run(tmp_path, RESTORE, "db/ustoiman-20261201-030000.dump.age", "pg://x")
    assert result.returncode == 0, result.stderr
    restore = next(line for line in calls if line.startswith("pg_restore --dbname"))
    assert "--clean" not in restore


def test_failed_decryption_restores_nothing_and_cleans_up(tmp_path: Path) -> None:
    result, calls, _ = _run(tmp_path, RESTORE, "latest", "pg://x", age_fail=True)
    assert result.returncode != 0
    assert "wrong age key" in result.stderr
    assert not any(line.startswith("pg_restore") for line in calls)
    assert [p for p in tmp_path.iterdir() if p.name.startswith("tmp.")] == []


def test_restore_needs_two_arguments(tmp_path: Path) -> None:
    result, _, _ = _run(tmp_path, RESTORE, "latest")
    assert result.returncode == 2
    assert "usage" in result.stderr


def test_backup_refuses_a_private_key_as_recipient(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    result = subprocess.run(  # noqa: S603
        ["/usr/bin/env", "bash", str(BACKUP)],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "PGHOST": "db",
            "PGUSER": "u",
            "PGDATABASE": "d",
            "AGE_RECIPIENT": "AGE-SECRET-KEY-1XYZ",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "public key" in result.stderr
    assert "AGE-SECRET-KEY-1XYZ" not in result.stderr


# ---- healthcheck (review M3: a missed or hung night also turns the container unhealthy) -------

HOUR = 3600


def _health(tmp_path: Path, status: str | None):  # type: ignore[no-untyped-def]
    path = tmp_path / "backup-status"
    if status is not None:
        path.write_text(status + "\n")
    return subprocess.run(  # noqa: S603
        ["/usr/bin/env", "bash", str(HEALTH)],
        env={"PATH": "/usr/bin:/bin", "BACKUP_STATUS_FILE": str(path)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("state", "age", "healthy"),
    [
        ("ok", 0, True),
        ("ok", 25 * HOUR, True),  # last night's backup, checked just before tonight's
        ("ok", 26 * HOUR + 60, False),  # a night was missed, or tonight's backup hangs
        ("ok", 30 * 24 * HOUR, False),
        ("starting", 60, True),
        ("starting", 23 * HOUR, True),  # the first night is at most 24 h after the start
        ("starting", 27 * HOUR, False),
        ("failed", 0, False),
        ("failed", 30 * HOUR, False),
        ("running", 0, False),
    ],
)
def test_backup_health(tmp_path: Path, state: str, age: int, healthy: bool) -> None:
    import time

    result = _health(tmp_path, f"{state} {int(time.time()) - age}")
    assert (result.returncode == 0) is healthy, result.stdout


@pytest.mark.parametrize("status", [None, "", "ok", "ok soon", "ok 12x"])
def test_backup_health_fails_without_a_readable_status(tmp_path: Path, status: str | None) -> None:
    assert _health(tmp_path, status).returncode != 0


# ---- the ping after each night (BACKUP_PING_URL) -------------------------------------------------

PING = DEPLOY / "backup" / "ping.py"


def _ping():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("backup_ping", PING)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("result", "path"), [("ok", "/uuid"), ("fail", "/uuid/fail")])
def test_ping_reports_the_night(monkeypatch, result: str, path: str) -> None:  # type: ignore[no-untyped-def]
    import contextlib

    ping, urls = _ping(), []

    def urlopen(url: str, timeout: int):  # type: ignore[no-untyped-def]
        urls.append(url)
        return contextlib.nullcontext()

    monkeypatch.setattr(ping.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("BACKUP_PING_URL", " https://hc.example.test/uuid/ ")
    assert ping.main([result]) == 0
    assert urls == ["https://hc.example.test" + path]


def test_ping_is_off_without_a_url_and_never_prints_it(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    ping, tries = _ping(), []

    def refuse(url: str, timeout: int):  # type: ignore[no-untyped-def]
        tries.append(url)
        raise OSError(f"no route to {url}")

    monkeypatch.setattr(ping.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(ping.time, "sleep", lambda _s: None)
    monkeypatch.setenv("BACKUP_PING_URL", "")
    assert ping.main(["ok"]) == 0 and tries == []
    monkeypatch.setenv("BACKUP_PING_URL", "http://hc.example.test/uuid-1")
    assert ping.main(["ok"]) == 1 and tries == []
    monkeypatch.setenv("BACKUP_PING_URL", "https://hc.example.test/uuid-1")
    assert ping.main(["ok"]) == 1 and len(tries) == ping.TRIES
    err = capsys.readouterr().err
    assert "OSError" in err and "uuid-1" not in err


def test_loop_pings_after_each_result_and_survives_a_failed_ping() -> None:
    loop = LOOP.read_text()
    ok, failed = loop.index('echo "ok '), loop.index('echo "failed ')
    assert ok < loop.index('backup/ping.py" ok || true') < failed
    assert failed < loop.index('backup/ping.py" fail || true')
    assert "backup/ping.py" in (DEPLOY / "backup" / "Dockerfile").read_text()


def test_loop_and_healthcheck_share_the_status_file() -> None:
    for script in (LOOP, HEALTH):
        assert 'status="${BACKUP_STATUS_FILE:-/tmp/backup-status}"' in script.read_text()
    loop = LOOP.read_text()
    assert 'echo "ok $(date -u +%s)" >"$status"' in loop
    assert 'echo "failed $(date -u +%s)" >"$status"' in loop
    assert 'echo "starting $(date -u +%s)" >"$status"' in loop
