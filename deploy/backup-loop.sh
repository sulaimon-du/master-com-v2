#!/usr/bin/env bash
# The `backup` service in compose.prod.yml: one backup every night at 03:00 Asia/Dushanbe.
# A failed night is logged and marked in /tmp/backup-status, so the container's healthcheck
# turns it "unhealthy" (docker compose ps) until the next good night; the loop keeps running.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
status=/tmp/backup-status
at="${BACKUP_AT:-03:00}"
echo "starting $(date -u +%s)" >"$status"
# Stop at once on `docker compose stop`: sleep in the background and wait, so the trap runs.
trap 'kill "${sleeper:-}" 2>/dev/null; exit 0' TERM INT

while true; do
  now="$(date +%s)"
  next="$(TZ=Asia/Dushanbe date -d "today $at" +%s)"
  if [ "$next" -le "$now" ]; then
    next="$(TZ=Asia/Dushanbe date -d "tomorrow $at" +%s)"
  fi
  echo "backup-loop: next backup at $(TZ=Asia/Dushanbe date -d "@$next" '+%Y-%m-%d %H:%M %Z')"
  sleep "$((next - now))" &
  sleeper=$!
  wait "$sleeper"
  if "$here/backup.sh"; then
    echo "ok $(date -u +%s)" >"$status"
  else
    echo "failed $(date -u +%s)" >"$status"
    echo "backup-loop: ERROR: tonight's backup failed, see the lines above" >&2
  fi
done
