"""Tell a monitoring service how tonight's backup went (deploy/backup-loop.sh).

BACKUP_PING_URL is a check URL in the healthchecks.io style: a GET on it means "fine", a GET on
`<url>/fail` means "failed". The service alerts the owner on a failure and also when no call
comes at all (server down, loop hung). Unset: nothing is sent. Nothing about the backup or the
site is sent, and the URL is never printed: whoever has it can silence the alert.
Never fails the backup loop: a ping that does not get through is one line in the log.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.request

TRIES = 3


def target(base: str, result: str) -> str | None:
    """The URL to call, or None when the setting is not a plain https URL."""
    base = base.strip().rstrip("/")
    if not base.startswith("https://") or "?" in base or "#" in base or " " in base:
        return None
    return base if result == "ok" else f"{base}/fail"


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("ok", "fail"):
        print("usage: ping.py ok|fail", file=sys.stderr)
        return 2
    base = os.environ.get("BACKUP_PING_URL", "")
    if not base.strip():
        return 0
    url = target(base, argv[0])
    if url is None:
        print("ping: ERROR: BACKUP_PING_URL must be a plain https:// URL", file=sys.stderr)
        return 1
    problem = ""
    for attempt in range(TRIES):
        if attempt:
            time.sleep(2)
        try:
            with urllib.request.urlopen(url, timeout=10):  # noqa: S310 (https only, checked)
                return 0
        except Exception as exc:  # the type only: a message could quote the URL
            problem = type(exc).__name__
    print(f"ping: ERROR: the monitoring service was not reached ({problem})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
