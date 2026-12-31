#!/usr/bin/env bash
# The `backup` service in compose.prod.yml: one backup every night at 03:00 Asia/Dushanbe.
# Each night's result is written to /tmp/backup-status as "<state> <epoch seconds>". The
# container's healthcheck (deploy/backup-health.sh) turns it "unhealthy" (docker compose ps)
# after a failed night, or when the last good backup is more than 26 hours old (a missed or hung
# night), until the next good one; the loop keeps running. With BACKUP_PING_URL set, a monitoring
# service hears about every night too and alerts the owner when a night fails or stays silent.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
status="${BACKUP_STATUS_FILE:-/tmp/backup-status}"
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
    python3 "$here/backup/ping.py" ok || true
  else
    echo "failed $(date -u +%s)" >"$status"
    echo "backup-loop: ERROR: tonight's backup failed, see the lines above" >&2
    python3 "$here/backup/ping.py" fail || true
  fi
done
