"""S3 side of the database backups (deploy/backup.sh, deploy/restore.sh).

Runs inside the backup image (Debian's python3 + python3-boto3), never imports the app. Works
with Cloudflare R2 (EU endpoint `https://<account>.eu.r2.cloudflarestorage.com`) and with MinIO
for the local restore test (compose.restore-test.yml).

Settings, from the environment only (never printed):
  BACKUP_S3_ENDPOINT, BACKUP_BUCKET, BACKUP_ACCESS_KEY_ID, BACKUP_SECRET_ACCESS_KEY,
  BACKUP_S3_REGION (default "auto", what R2 expects).

Commands:
  put <file> <key>     upload, then check the stored size
  get <key> <file>     download
  latest               print the newest backup key (by the date in its name)
  list                 print the backup keys, oldest first
  prune [--keep-days N] [--dry-run]
                       delete backups older than N days (default 14), judged by the date in
                       the key name; the newest backup is never deleted, and keys that do not
                       look like a backup are never touched
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import UTC, datetime, timedelta

PREFIX = "db/"
KEY_RE = re.compile(r"^db/ustoiman-(\d{8}-\d{6})\.dump\.age$")
KEEP_DAYS = 14


def key_time(key: str) -> datetime | None:
    """The UTC time written in a backup key, or None when the key is not a backup."""
    match = KEY_RE.match(key)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def backups(keys: list[str]) -> list[tuple[datetime, str]]:
    """Backup keys with their dates, oldest first. Anything else is left out."""
    dated = [(when, key) for key in keys if (when := key_time(key)) is not None]
    return sorted(dated)


def select_prunable(keys: list[str], now: datetime, keep_days: int = KEEP_DAYS) -> list[str]:
    """Keys to delete: backups dated before now - keep_days, except the newest backup."""
    if keep_days < 1:
        raise ValueError("keep_days must be at least 1")
    dated = backups(keys)
    if not dated:
        return []
    newest = dated[-1][1]
    cutoff = now - timedelta(days=keep_days)
    return [key for when, key in dated if when < cutoff and key != newest]


def _require(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"s3_backup: {name} is not set")
    return value


def _client():  # type: ignore[no-untyped-def]
    import boto3  # in the backup image: Debian's python3-boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=_require("BACKUP_S3_ENDPOINT"),
        aws_access_key_id=_require("BACKUP_ACCESS_KEY_ID"),
        aws_secret_access_key=_require("BACKUP_SECRET_ACCESS_KEY"),
        region_name=os.environ.get("BACKUP_S3_REGION") or "auto",
        config=Config(
            s3={"addressing_style": "path"},
            retries={"max_attempts": 5, "mode": "standard"},
            connect_timeout=10,
            read_timeout=120,
        ),
    )


def _list_keys(client, bucket: str) -> list[str]:  # type: ignore[no-untyped-def]
    keys: list[str] = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=PREFIX):
        keys.extend(item["Key"] for item in page.get("Contents", []))
    return keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="s3_backup.py")
    commands = parser.add_subparsers(dest="command", required=True)
    put = commands.add_parser("put")
    put.add_argument("file")
    put.add_argument("key")
    get = commands.add_parser("get")
    get.add_argument("key")
    get.add_argument("file")
    commands.add_parser("latest")
    commands.add_parser("list")
    prune = commands.add_parser("prune")
    prune.add_argument("--keep-days", type=int, default=KEEP_DAYS)
    prune.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    bucket = _require("BACKUP_BUCKET")
    client = _client()

    if args.command == "put":
        if key_time(args.key) is None:
            sys.exit(f"s3_backup: {args.key!r} is not a backup key (db/ustoiman-YYYYMMDD-HHMMSS)")
        size = os.path.getsize(args.file)
        client.upload_file(args.file, bucket, args.key)
        stored = client.head_object(Bucket=bucket, Key=args.key)["ContentLength"]
        if stored != size:
            sys.exit(f"s3_backup: uploaded {size} bytes but the bucket holds {stored}")
        print(f"uploaded {args.key} ({size} bytes)")
    elif args.command == "get":
        client.download_file(bucket, args.key, args.file)
        print(f"downloaded {args.key} ({os.path.getsize(args.file)} bytes)")
    elif args.command == "latest":
        dated = backups(_list_keys(client, bucket))
        if not dated:
            sys.exit(f"s3_backup: no backups under {PREFIX} in the bucket")
        print(dated[-1][1])
    elif args.command == "list":
        for when, key in backups(_list_keys(client, bucket)):
            print(f"{when:%Y-%m-%d %H:%M:%S} UTC  {key}")
    else:
        keys = _list_keys(client, bucket)
        doomed = select_prunable(keys, datetime.now(UTC), args.keep_days)
        for key in doomed:
            if args.dry_run:
                print(f"would delete {key}")
            else:
                client.delete_object(Bucket=bucket, Key=key)
                print(f"deleted {key}")
        kept = len(backups(keys)) - len(doomed)
        print(f"prune: {len(doomed)} deleted, {kept} backups kept (keep {args.keep_days} days)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
