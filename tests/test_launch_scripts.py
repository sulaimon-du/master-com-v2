"""Launch helpers: deploy/env.sh (the settings file), deploy/check_live.py, deploy/server-setup.sh.

env.sh really runs here on throwaway files. check_live.py runs with stand-in checks; the real
accounts are tried by the owner (docs/LAUNCH.md). server-setup.sh is checked as text only.
"""

import importlib.util
import re
import socket
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENV_SH = ROOT / "deploy" / "env.sh"
SETUP = ROOT / "deploy" / "server-setup.sh"
CHECK_PORTS = ROOT / "deploy" / "check-ports.sh"
GENERATED = (
    "POSTGRES_PASSWORD",
    "SECRET_KEY",
    "ADMIN_CODE_SECRET",
    "ADMIN_ENTRY_KEY",
    "BLOCKLIST_SECRET",
    "TELEGRAM_WEBHOOK_SECRET",
)
ACCOUNT = "0123456789abcdef" * 2
FILLED = {
    "GOOGLE_CLIENT_ID": "1.apps.googleusercontent.com",
    "GOOGLE_CLIENT_SECRET": "google-value",
    "TELEGRAM_BOT_USERNAME": "UstoiManBot",
    "TELEGRAM_BOT_TOKEN": "123456:" + "A" * 35,
    "SMTP_USER": "login",
    "SMTP_PASSWORD": "smtp-value",
    "EMAIL_REPLY_TO": "help@ustoiman.tj",
    "R2_ENDPOINT": f"https://{ACCOUNT}.eu.r2.cloudflarestorage.com",
    "R2_ACCESS_KEY_ID": "media-id",
    "R2_SECRET_ACCESS_KEY": "media-value",
    "R2_BUCKET": "ustoiman-media",
    "SENTRY_DSN": "https://key@o1.ingest.de.sentry.io/1",
    "BACKUP_S3_ENDPOINT": f"https://{ACCOUNT}.eu.r2.cloudflarestorage.com",
    "BACKUP_BUCKET": "ustoiman-backups",
    "BACKUP_ACCESS_KEY_ID": "backup-id",
    "BACKUP_SECRET_ACCESS_KEY": "backup-value",
    "AGE_RECIPIENT": "age1" + "q" * 58,
}


def _env_sh(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["/usr/bin/env", "bash", str(ENV_SH), *args],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )


def _values(path: Path) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in path.read_text().splitlines() if line[:1].isalpha())
    return dict(pairs)  # type: ignore[arg-type]


def _fill(path: Path, **changes: str) -> None:
    text = path.read_text()
    for name, value in changes.items():
        text, count = re.subn(rf"^{name}=.*$", f"{name}={value}", text, flags=re.M)
        assert count == 1, name
    path.write_text(text)


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    path = tmp_path / "private" / ".env.prod"
    result = _env_sh("new", str(path))
    assert result.returncode == 0, result.stderr
    return path


def test_new_file_has_fresh_secrets_and_is_private(env_file: Path) -> None:
    values = _values(env_file)
    secrets = [values[name] for name in GENERATED]
    assert all(re.fullmatch(r"[0-9a-f]{64}", s) for s in secrets)
    assert len(set(secrets)) == len(secrets)
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert set(values) == set(_values(ROOT / ".env.prod.example"))
    assert list(env_file.parent.iterdir()) == [env_file]  # no temporary copy left behind


def test_new_never_overwrites_and_never_prints_secrets(env_file: Path) -> None:
    before = env_file.read_text()
    result = _env_sh("new", str(env_file))
    assert result.returncode != 0 and "exists already" in result.stderr
    assert env_file.read_text() == before


def test_check_names_what_is_empty_then_passes(env_file: Path) -> None:
    result = _env_sh("check", str(env_file))
    assert result.returncode == 1
    for name in FILLED:
        assert f"{name} is empty" in result.stdout, name
    _fill(env_file, **FILLED)
    result = _env_sh("check", str(env_file))
    assert result.returncode == 0, result.stdout
    assert "env: OK" in result.stdout


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SITE_DOMAIN", "https://ustoiman.tj"),
        ("POSTGRES_PASSWORD", "p@ss/word-with-signs-0123456789abcdef"),
        ("SECRET_KEY", "short"),
        ("TELEGRAM_BOT_USERNAME", "@UstoiManBot"),
        ("TELEGRAM_BOT_TOKEN", "not-a-token"),
        ("SMTP_PASSWORD", '"quoted-value"'),
        ("SMTP_USER", "login "),
        ("SMTP_PASSWORD", "ab$cd-value"),  # Compose would replace $cd
        ("SMTP_PASSWORD", "ab #x-value"),  # and cut from " #" on
        ("EMAIL_FROM", "UstoiMan <no-reply@other.example>"),
        ("R2_ENDPOINT", f"https://{ACCOUNT}.r2.cloudflarestorage.com"),  # not the EU address
        ("R2_PUBLIC_URL", "https://media.ustoiman.tj/"),
        ("BACKUP_BUCKET", "ustoiman-media"),
        ("BACKUP_ACCESS_KEY_ID", "media-id"),
        ("AGE_RECIPIENT", "AGE-SECRET-KEY-1ABC"),
        ("CLIENT_IP_HEADER", "CF-Connecting-IP"),
        ("BACKUP_PING_URL", "http://hc.example.test/x"),
    ],
)
def test_check_finds_a_wrong_value_and_prints_only_its_name(
    env_file: Path, name: str, value: str
) -> None:
    _fill(env_file, **{**FILLED, name: value})
    result = _env_sh("check", str(env_file))
    assert result.returncode == 1, result.stdout
    assert name in result.stdout
    if name not in ("SITE_DOMAIN", "BACKUP_BUCKET"):
        assert value.strip() not in result.stdout + result.stderr


def test_check_finds_open_permissions_and_double_lines(env_file: Path) -> None:
    _fill(env_file, **FILLED)
    env_file.write_text(env_file.read_text() + "SMTP_USER=second\n")
    env_file.chmod(0o644)
    result = _env_sh("check", str(env_file))
    assert result.returncode == 1
    assert "chmod 600" in result.stdout and "SMTP_USER is written more than once" in result.stdout


def _live():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("check_live", ROOT / "deploy" / "check_live.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_live_check_runs_everything_and_prints_no_error_text(capsys, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    live = _live()
    monkeypatch.delenv("SMTP_HOST", raising=False)

    def leak() -> str:
        raise RuntimeError("GET https://api.telegram.org/bot123:SECRET/getMe failed")

    def wrong() -> str:
        raise live.Wrong("safe text")

    checks = [("a", leak), ("b", wrong), ("c", live.mail), ("d", lambda: "fine")]
    assert live.run(checks) == 1
    out = capsys.readouterr().out
    assert "SECRET" not in out
    assert "FAIL  a: RuntimeError" in out and "FAIL  b: safe text" in out
    assert "FAIL  c: SMTP_HOST is not set" in out and "OK    d: fine" in out
    assert live.run([("d", lambda: "fine")]) == 0


@pytest.mark.parametrize("opens_both", [False, True])
def test_live_check_wants_one_bucket_per_token(monkeypatch, opens_both: bool) -> None:  # type: ignore[no-untyped-def]
    from botocore.exceptions import ClientError

    live = _live()
    monkeypatch.setenv("R2_BUCKET", "media")
    monkeypatch.setenv("BACKUP_BUCKET", "backups")

    class Client:
        def list_objects_v2(self, **_kw: object) -> None:
            if not opens_both:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 403}}, "ListObjectsV2")  # type: ignore[arg-type]

    monkeypatch.setattr(live, "_media", Client)
    monkeypatch.setattr(live, "_backup", Client)
    if opens_both:
        with pytest.raises(live.Wrong, match="one bucket only"):
            live.tokens_apart()
    else:
        assert "only its own bucket" in live.tokens_apart()


def test_live_check_test_files_are_never_taken_for_backups() -> None:
    text = (ROOT / "deploy" / "check_live.py").read_text()
    assert 'key = f"launch-check/' in text


# ---- server-setup.sh ----------------------------------------------------------------------------


def test_setup_checks_for_a_key_before_turning_passwords_off() -> None:
    text = SETUP.read_text()
    key_check = text.index("/root/.ssh/authorized_keys 2>/dev/null")
    assert key_check < text.index("PasswordAuthentication no")
    # Read before the cloud image's 50-cloud-init.conf: sshd keeps the first value it finds.
    assert "sshd_config.d/00-ustoiman.conf" in text
    assert text.index("sshd -t") < text.index("effective=") < text.index("systemctl restart ssh")


def test_setup_turns_root_off_last_and_only_after_a_yes() -> None:
    text = SETUP.read_text()
    harden = text.index('step "SSH by key only"')
    for earlier in ('step "firewall"', 'step "swap"', 'step "Docker"', 'step "GitHub key'):
        assert text.index(earlier) < harden, earlier
    assert harden < text.index('[ "$answer" = yes ] || die') < text.index("PermitRootLogin no")


def test_setup_opens_only_ssh_and_the_web() -> None:
    allowed = re.findall(r"^\s*ufw allow (\S+)", SETUP.read_text(), re.M)
    assert allowed == ["OpenSSH", "80/tcp", "443/tcp", "443/udp"]
    text = SETUP.read_text()
    # Said out loud, so an image with another default is closed too, and before it is enabled.
    assert text.index("ufw default deny incoming") < text.index("ufw --force enable")


def test_setup_bans_ssh_guessers_with_the_agreed_steps() -> None:
    text = SETUP.read_text()
    assert re.search(r"apt-get .*install .*fail2ban", text)
    for line in ("enabled = true", "maxretry = 5", "findtime = 10m", "bantime = 1h"):
        assert line in text, line
    assert "bantime.multipliers = 1 24 168" in text  # 1 hour, 24 hours, 7 days (R-033)
    assert text.index('step "SSH guessers"') < text.index('step "SSH by key only"')


def test_setup_lets_only_the_app_user_in_by_ssh() -> None:
    text = SETUP.read_text()
    assert '"AllowUsers $APP_USER"' in text and '"X11Forwarding no"' in text
    assert '"allowusers $APP_USER"' in text and '"x11forwarding no"' in text  # and is verified
    assert "AllowTcpForwarding" not in text  # the restore needs a tunnel (LAUNCH.md 14.2)


# ---- check-ports.sh -----------------------------------------------------------------------------

GOOD_SS = """\
udp UNCONN 0 0 127.0.0.53%lo:53 0.0.0.0:*
udp UNCONN 0 0 203.0.113.5%eth0:68 0.0.0.0:*
udp UNCONN 0 0 0.0.0.0:443 0.0.0.0:*
tcp LISTEN 0 4096 0.0.0.0:80 0.0.0.0:*
tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:*
tcp LISTEN 0 4096 [::]:443 [::]:*
tcp LISTEN 0 4096 *:22 *:*
tcp LISTEN 0 4096 127.0.0.1:6010 0.0.0.0:*
tcp LISTEN 0 4096 [::1]:6010 [::]:*
"""
GOOD_DOCKER = """\
ustoiman-caddy-1 0.0.0.0:80->80/tcp, [::]:80->80/tcp, 0.0.0.0:443->443/udp, 2019/tcp
ustoiman-web-1 8000/tcp
ustoiman-db-1 5432/tcp
"""


def _check_server(
    tmp_path: Path, *, ss: str = GOOD_SS, docker: str = GOOD_DOCKER, **other: str
) -> subprocess.CompletedProcess[str]:
    """`check-ports.sh server` with stand-in system commands that print the given text."""
    answers = {
        "id": "0",
        "ss": ss,
        "docker": docker,
        "ufw": "Status: active\nDefault: deny (incoming), allow (outgoing), deny (routed)",
        "fail2ban-client": "Status for the jail: sshd",
        "sshd": "passwordauthentication no\npermitrootlogin no",
        **other,
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in answers.items():
        (bin_dir / f"{name}.txt").write_text(text)
        script = bin_dir / name.replace("_", "-")
        script.write_text(f'#!/bin/sh\ncat "{bin_dir}/{name}.txt"\n')
        script.chmod(0o755)
    return subprocess.run(  # noqa: S603
        ["/usr/bin/env", "bash", str(CHECK_PORTS), "server"],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_ports_check_passes_on_a_server_set_up_as_planned(tmp_path: Path) -> None:
    result = _check_server(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"ss": GOOD_SS + "tcp LISTEN 0 244 0.0.0.0:5432 0.0.0.0:*\n"}, "5432"),
        ({"ss": GOOD_SS + "tcp LISTEN 0 244 [::]:6379 [::]:*\n"}, "6379"),
        ({"ss": GOOD_SS + "udp UNCONN 0 0 *:5353 *:*\n"}, "5353"),
        ({"docker": GOOD_DOCKER + "test-db 0.0.0.0:5433->5432/tcp\n"}, "5433"),
        ({"docker": GOOD_DOCKER + "test-db :::5433->5432/tcp\n"}, "5433"),
        ({"docker": GOOD_DOCKER + "x 0.0.0.0:8000-8002->8000-8002/tcp\n"}, "8000-8002"),
        ({"ufw": "Status: inactive"}, "firewall"),
        ({"ufw": "Status: active\nDefault: allow (incoming), allow (outgoing)"}, "firewall"),
        ({"fail2ban-client": "ERROR no such jail"}, "fail2ban"),
        ({"sshd": "passwordauthentication yes\npermitrootlogin no"}, "password"),
        ({"sshd": "passwordauthentication no\npermitrootlogin yes"}, "root"),
        ({"ss": ""}, "ports"),
    ],
)
def test_ports_check_names_what_is_open(
    tmp_path: Path, changes: dict[str, str], named: str
) -> None:
    result = _check_server(tmp_path, **changes)
    assert result.returncode == 1
    assert named in result.stdout


def test_ports_check_accepts_a_database_published_only_inside(tmp_path: Path) -> None:
    result = _check_server(
        tmp_path, docker=GOOD_DOCKER + "test-db 127.0.0.1:5433->5432/tcp, [::1]:5433->5432/tcp\n"
    )
    assert result.returncode == 0, result.stdout


def _check_outside(*hosts: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["/usr/bin/env", "bash", str(CHECK_PORTS), "outside", *hosts],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_outside_check_tells_an_open_port_from_a_closed_one() -> None:
    with socket.socket() as wanted, socket.socket() as extra, socket.socket() as free:
        for s in (wanted, extra, free):
            s.bind(("127.0.0.1", 0))
        wanted.listen()
        extra.listen()
        ports = [str(s.getsockname()[1]) for s in (wanted, extra, free)]
        good = _check_outside("127.0.0.1", WANT_OPEN=ports[0], WANT_CLOSED=ports[2])
        assert good.returncode == 0, good.stdout + good.stderr
        bad = _check_outside("127.0.0.1", WANT_OPEN=ports[2], WANT_CLOSED=ports[1])
    assert bad.returncode == 1
    assert f"{ports[1]} is open" in bad.stdout and f"{ports[2]} does not answer" in bad.stdout


@pytest.mark.parametrize("args", [(), ("https://ustoiman.tj/",), ("a;id",), ("-x",)])
def test_outside_check_wants_a_plain_host(args: tuple[str, ...]) -> None:
    assert _check_outside(*args).returncode == 2
