#!/usr/bin/env bash
# Healthcheck of the `backup` service (compose.prod.yml): healthy only while the last state the
# loop wrote (deploy/backup-loop.sh) is not "failed" and is at most 26 hours old. So a failed
# night, a missed night (a reboot just before 03:00) and a backup that hangs all turn the
# container "unhealthy". Right after start the state is "starting": the first night is at most
# 24 hours away.
set -euo pipefail

status="${BACKUP_STATUS_FILE:-/tmp/backup-status}"
max_age="${BACKUP_MAX_AGE_SECONDS:-93600}" # 26 h

if ! read -r state at <"$status" 2>/dev/null; then
  echo "backup-health: no status yet ($status)"
  exit 1
fi
case "$at" in
  '' | *[!0-9]*)
    echo "backup-health: unreadable status"
    exit 1
    ;;
esac
if [ "$state" = failed ]; then
  echo "backup-health: the last backup failed"
  exit 1
fi
if [ "$state" != ok ] && [ "$state" != starting ]; then
  echo "backup-health: unknown state"
  exit 1
fi
age=$(($(date -u +%s) - at))
if [ "$age" -gt "$max_age" ]; then
  echo "backup-health: no good backup for ${age}s (more than ${max_age}s)"
  exit 1
fi
echo "backup-health: $state ${age}s ago"
