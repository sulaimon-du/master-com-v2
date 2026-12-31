#!/usr/bin/env bash
# Production deploy on the VPS (docs/LAUNCH.md): ./deploy/deploy.sh from any directory.
# Order: git pull, build, backup, migrations (one-off container), switch, health check (the
# site ready, the bot and the worker running).
# If anything fails before the switch, nothing is restarted: the old containers keep serving.
# Everything runs inside main(), so bash has read the whole script before `git pull` can change it.
set -euo pipefail

die() {
  echo "deploy: ERROR: $*" >&2
  exit 1
}

step() {
  echo "deploy: == $*"
}

wait_ready() {
  # /health/ready inside the new site container (it checks the database). The site refuses
  # unknown Host headers, so the request carries the real domain.
  local check='import os,urllib.request as u; u.urlopen(u.Request("http://127.0.0.1:8000/health/ready", headers={"Host": os.environ["SITE_DOMAIN"]}), timeout=3)'
  local _
  for _ in $(seq 1 30); do
    if "${compose[@]}" exec -T web python -c "$check" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

services_steady() {
  # The bot and the worker serve nothing deploy.sh can ask, but a missing setting makes them
  # exit at startup (startup_problem) and Docker restarts them in a loop. Three looks, 5 s apart,
  # after a 10 s wait: each time both must be running and neither restarting.
  local _ running restarting
  sleep 10
  for _ in 1 2 3; do
    running="$("${compose[@]}" ps --status running --services bot worker)" || return 1
    restarting="$("${compose[@]}" ps --status restarting --services bot worker)" || return 1
    if [ -n "$restarting" ] \
      || ! grep -qx bot <<<"$running" \
      || ! grep -qx worker <<<"$running"; then
      return 1
    fi
    sleep 5
  done
  return 0
}

main() {
  cd "$(dirname "$0")/.."
  [ -f .env.prod ] || die ".env.prod not found in $(pwd): copy .env.prod.example and fill it in (docs/LAUNCH.md)."
  compose=(docker compose -f compose.prod.yml --env-file .env.prod)
  # compose.prod.yml: project `ustoiman`, volume `db-data`.
  DB_VOLUME=ustoiman_db-data

  local previous
  previous="$(git rev-parse --short HEAD)"

  step "git pull"
  git pull --ff-only || die "git pull --ff-only failed (local changes or a diverged branch). Nothing was changed."

  # Without the backup script the deploy never runs unprotected.
  [ -f deploy/backup.sh ] || die "deploy/backup.sh is missing, so the pre-deploy backup cannot run. Nothing was changed."

  APP_COMMIT="$(git rev-parse --short HEAD)"
  export APP_COMMIT
  step "build $APP_COMMIT (running: $previous)"
  "${compose[@]}" build --pull || die "the image build failed. Nothing was changed; the old containers keep serving."

  step "pre-deploy backup"
  local db_running db_volume
  db_running="$("${compose[@]}" ps --status running --quiet db)" \
    || die "could not check whether the database runs, so the backup was not taken. Nothing was changed."
  if [ -z "$db_running" ]; then
    # Stopped is not the same as new: only a server without the data volume skips the backup.
    db_volume="$(docker volume ls --quiet --filter "name=^${DB_VOLUME}\$")" \
      || die "could not check for the database volume $DB_VOLUME, so the backup was not taken. Nothing was changed."
    if [ "$db_volume" = "$DB_VOLUME" ]; then
      echo "deploy: the database is stopped but its data exists ($DB_VOLUME): starting it for the backup"
      "${compose[@]}" up -d --wait db \
        || die "the database is stopped and did not start, so the backup was not taken. Nothing else was changed. Check: ${compose[*]} logs --tail 100 db"
      db_running=yes
    fi
  fi
  if [ -n "$db_running" ]; then
    # In the freshly built backup image (compose service `backup`), next to the running database.
    "${compose[@]}" run --rm --no-deps backup backup.sh || die "the pre-deploy backup failed. Nothing was changed; the old containers keep serving."
  else
    echo "deploy: no database volume yet (first deploy): no backup to take"
  fi

  step "migrations"
  "${compose[@]}" run --rm web alembic upgrade head \
    || die "MIGRATION FAILED: nothing was restarted, the old containers keep serving. Read the output above, fix the migration in a PR and deploy again."
  "${compose[@]}" run --rm web python -m app.seed \
    || die "the reference seed failed after the migrations. Nothing was restarted, the old containers keep serving."
  "${compose[@]}" run --rm web python -m app.cli search rebuild \
    || die "the search rebuild failed. Nothing was restarted, the old containers keep serving."

  step "switch to $APP_COMMIT"
  "${compose[@]}" up -d --remove-orphans || die "starting the new containers failed. Check: ${compose[*]} ps"

  step "health check"
  wait_ready || die "the site did not pass /health/ready within 60 seconds. Check: ${compose[*]} logs --tail 100 web. Roll back to $previous: docs/LAUNCH.md, section 13.4 (deploy.sh itself cannot roll back: it pulls first)."
  services_steady || die "the bot or the worker is not running (stopped or restarting). Check: ${compose[*]} ps and ${compose[*]} logs --tail 100 bot worker. Roll back to $previous: docs/LAUNCH.md, section 13.4."

  step "done: $APP_COMMIT is live (was $previous)"
}

main "$@"
exit 0
