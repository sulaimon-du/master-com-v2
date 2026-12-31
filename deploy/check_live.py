"""Try the accounts named in .env.prod before the launch: ./deploy/env.sh live (docs/LAUNCH.md).

Runs in the backup image (python3 + boto3). Signs in to the mail server (sends nothing), asks
Telegram who the bot is, and writes, reads and deletes one small test object in each R2 bucket.
It also checks that each R2 token opens only its own bucket. Works from any computer: neither
the server nor the domain is needed, except for the public photo address.
Prints names and outcomes only, never a value or an exception text (they can quote secrets).
"""

from __future__ import annotations

import json
import os
import smtplib
import ssl
import sys
import urllib.request
from collections.abc import Callable
from uuid import uuid4

env = os.environ


class Wrong(Exception):
    """A finding whose text is safe to print."""


def mail() -> str:
    host, port = env["SMTP_HOST"], int(env.get("SMTP_PORT") or 0)
    context = ssl.create_default_context()
    if env.get("SMTP_SECURITY") == "ssl":
        client: smtplib.SMTP = smtplib.SMTP_SSL(host, port or 465, timeout=15, context=context)
    else:
        client = smtplib.SMTP(host, port or 587, timeout=15)
    with client:
        if env.get("SMTP_SECURITY") != "ssl":
            client.starttls(context=context)
        client.login(env["SMTP_USER"], env["SMTP_PASSWORD"])
    return "signed in (no email sent)"


def telegram() -> str:
    url = f"https://api.telegram.org/bot{env['TELEGRAM_BOT_TOKEN']}/getMe"
    with urllib.request.urlopen(url, timeout=15) as answer:
        name = json.load(answer)["result"]["username"]
    if name.lower() != env["TELEGRAM_BOT_USERNAME"].lower():
        raise Wrong("the token belongs to another bot than TELEGRAM_BOT_USERNAME")
    return "the token and the name match"


def _s3(endpoint: str, key: str, secret: str):  # type: ignore[no-untyped-def]
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=env[endpoint],
        aws_access_key_id=env[key],
        aws_secret_access_key=env[secret],
        region_name="auto",
        config=Config(s3={"addressing_style": "path"}, connect_timeout=10, read_timeout=20),
    )


def _media():  # type: ignore[no-untyped-def]
    return _s3("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")


def _backup():  # type: ignore[no-untyped-def]
    return _s3("BACKUP_S3_ENDPOINT", "BACKUP_ACCESS_KEY_ID", "BACKUP_SECRET_ACCESS_KEY")


def _round_trip(client, bucket: str, look: Callable[[str], None] | None = None) -> None:  # type: ignore[no-untyped-def]
    # Not under db/ and not a backup name, so the backup scripts never look at it.
    key = f"launch-check/{uuid4().hex}.txt"
    client.put_object(Bucket=bucket, Key=key, Body=b"ok", ContentType="text/plain")
    try:
        if client.get_object(Bucket=bucket, Key=key)["Body"].read() != b"ok":
            raise Wrong("the test object came back changed")
        if look is not None:
            look(key)
    finally:
        client.delete_object(Bucket=bucket, Key=key)


def photos() -> str:
    _round_trip(_media(), env["R2_BUCKET"])
    return "write, read and delete work"


def photos_public() -> str:
    def look(key: str) -> None:
        # Cloudflare refuses Python's default agent name on some zones.
        request = urllib.request.Request(  # noqa: S310
            f"{env['R2_PUBLIC_URL'].rstrip('/')}/{key}", headers={"User-Agent": "launch-check"}
        )
        with urllib.request.urlopen(request, timeout=15) as answer:  # noqa: S310
            if answer.read() != b"ok":
                raise Wrong("R2_PUBLIC_URL does not show the photo bucket")

    _round_trip(_media(), env["R2_BUCKET"], look)
    return "a file in the bucket opens at R2_PUBLIC_URL"


def backups() -> str:
    client = _backup()
    _round_trip(client, env["BACKUP_BUCKET"])
    client.list_objects_v2(Bucket=env["BACKUP_BUCKET"], MaxKeys=1)
    return "write, read, list and delete work"


def tokens_apart() -> str:
    from botocore.exceptions import ClientError

    for client, bucket, name in (
        (_media(), env["BACKUP_BUCKET"], "the photo token opens the backup bucket"),
        (_backup(), env["R2_BUCKET"], "the backup token opens the photo bucket"),
    ):
        try:
            client.list_objects_v2(Bucket=bucket, MaxKeys=1)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 403:
                raise
        else:
            raise Wrong(name + ": make a token for one bucket only")
    return "each token opens only its own bucket"


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("Mail (SMTP)", mail),
    ("Telegram bot", telegram),
    ("R2 photos", photos),
    ("R2 photos, public address", photos_public),
    ("R2 backups", backups),
    ("R2 tokens", tokens_apart),
]


def run(checks: list[tuple[str, Callable[[], str]]]) -> int:
    failed = 0
    for name, check in checks:
        try:
            print(f"OK    {name}: {check()}")
        except Wrong as exc:
            failed += 1
            print(f"FAIL  {name}: {exc}")
        except KeyError as exc:
            failed += 1
            missing = exc.args[0] if exc.args and exc.args[0] in env_names() else "a setting"
            print(f"FAIL  {name}: {missing} is not set")
        except Exception as exc:  # the type only: the text may quote a secret or a URL with one
            failed += 1
            print(f"FAIL  {name}: {type(exc).__name__}{_code(exc)}")
    return 1 if failed else 0


def env_names() -> set[str]:
    return {
        *("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "TELEGRAM_BOT_TOKEN"),
        *("TELEGRAM_BOT_USERNAME", "R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"),
        *("R2_BUCKET", "R2_PUBLIC_URL", "BACKUP_S3_ENDPOINT", "BACKUP_BUCKET"),
        *("BACKUP_ACCESS_KEY_ID", "BACKUP_SECRET_ACCESS_KEY"),
    }


def _code(exc: Exception) -> str:
    """The numeric status of an HTTP, SMTP or S3 error, which is safe and says what is wrong."""
    code = getattr(exc, "code", None) or getattr(exc, "smtp_code", None)
    if code is None and isinstance(getattr(exc, "response", None), dict):
        code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")  # type: ignore[attr-defined]
    return f" {code}" if isinstance(code, int) else ""


if __name__ == "__main__":
    sys.exit(run(CHECKS))
