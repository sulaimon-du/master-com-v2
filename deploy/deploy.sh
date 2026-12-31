#!/usr/bin/env bash
# Production deploy on the VPS (docs/LAUNCH.md): ./deploy/deploy.sh from any directory.
# Roll back to an earlier version (LAUNCH.md 13.4): ./deploy/deploy.sh --commit <version>. It
# builds that commit, backs up and switches; the database keeps its schema, so it refuses when
# newer migrations exist, unless --allow-newer-schema is added.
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

answers() {
  # $1: the service, $2: the address inside its container. Up to 60 s. The site refuses unknown
  # Host headers, so the request carries the real domain.
  local check='import sys,urllib.request as u; u.urlopen(u.Request(sys.argv[1], headers={"Host": sys.argv[2]}), timeout=3)'
  local _
  for _ in $(seq 1 30); do
    if "${compose[@]}" exec -T "$1" python -c "$check" "$2" "$SITE_HOST" </dev/null >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

started_at() {
  # When the bot and the worker last started. It changes with every restart, so a container that
  # crashes and comes back between two looks is still caught.
  local ids
  ids="$("${compose[@]}" ps --quiet bot worker)" || return 1
  # shellcheck disable=SC2086 # one word per container
  docker inspect --format '{{.State.StartedAt}}' $ids
}

services_steady() {
  # A missing setting or a refused token makes the bot or the worker exit soon after the start,
  # and Docker restarts them in a loop. So: the bot must answer (it does only after Telegram has
  # accepted the webhook), then for 20 s both must run without a single restart.
  local before after _
  local running
  answers bot http://127.0.0.1:8000/health || return 1
  before="$(started_at)" || return 1
  for _ in 1 2 3 4; do
    sleep 5
    running="$("${compose[@]}" ps --status running --services bot worker)" || return 1
    grep -qx bot <<<"$running" && grep -qx worker <<<"$running" || return 1
  done
  after="$(started_at)" || return 1
  [ "$before" = "$after" ]
}

usage() {
  echo "usage: deploy.sh [--commit <version> [--allow-newer-schema]]" >&2
  exit 2
}

check_out_older() {
  # $1: the version to go back to, $2: non-empty when newer migrations are accepted.
  local newer
  git rev-parse --verify --quiet "$1^{commit}" >/dev/null \
    || die "no version $1 in this repository. See: git log --oneline -10. Nothing was changed."
  newer="$(git diff --name-only --diff-filter=A "$1" HEAD -- migrations/versions)" \
    || die "could not compare the migrations of $1. Nothing was changed."
  if [ -n "$newer" ] && [ -z "$2" ]; then
    echo "$newer" >&2
    die "the database has migrations that $1 does not know (above), so the old code may not work with it. Ask the developer: either they confirm that the old code fits, then add --allow-newer-schema, or they send a fix. Do not press Revert on GitHub for this change: it would delete the migration file and the next deploy would fail. Nothing was changed."
  fi
  # Whatever happens next, the checkout goes back to main, so the next deploy can pull.
  trap 'git checkout --quiet main || echo "deploy: ERROR: run: git checkout main" >&2' EXIT
  git checkout --quiet --detach "$1" || die "git checkout $1 failed. Nothing was changed."
}

main() {
  local older="" newer_ok=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --commit)
        [[ "${2:-}" =~ ^[0-9a-f]{7,40}$ ]] || usage
        older="$2"
        shift 2
        ;;
      --allow-newer-schema)
        newer_ok=yes
        shift
        ;;
      *) usage ;;
    esac
  done
  [ -n "$older" ] || [ -z "$newer_ok" ] || usage

  cd "$(dirname "$0")/.."
  [ -f .env.prod ] || die ".env.prod not found in $(pwd): copy .env.prod.example and fill it in (docs/LAUNCH.md)."
  compose=(docker compose -f compose.prod.yml --env-file .env.prod)
  SITE_HOST="$(sed -n 's/^SITE_DOMAIN=//p' .env.prod | tail -1)"
  # compose.prod.yml: project `ustoiman`, volume `db-data`.
  DB_VOLUME=ustoiman_db-data
  # The last version that passed the health check. Inside .git, so git never sees it as a change.
  GOOD_FILE=.git/ustoiman-last-good

  local previous
  # What the running site was built from; for the messages only.
  previous="$("${compose[@]}" exec -T web printenv APP_COMMIT </dev/null 2>/dev/null)" \
    || previous="$(git rev-parse --short HEAD)"

  if [ -n "$older" ]; then
    step "going back to $older"
    check_out_older "$older" "$newer_ok"
  else
    step "git pull"
    git pull --ff-only || die "git pull --ff-only failed (local changes or a diverged branch). Nothing was changed."
  fi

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

  # A broken Caddyfile would take the site down: check it before anything changes.
  "${compose[@]}" run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null \
    || die "deploy/Caddyfile is not valid. Nothing was restarted, the old containers keep serving."

  if [ -n "$older" ]; then
    echo "deploy: going back: the database keeps its schema and data, no migrations are run"
  else
    step "migrations"
    "${compose[@]}" run --rm web alembic upgrade head \
      || die "MIGRATION FAILED: nothing was restarted, the old containers keep serving. Read the output above, fix the migration in a PR and deploy again."
    "${compose[@]}" run --rm web python -m app.seed \
      || die "the reference seed failed after the migrations. Nothing was restarted, the old containers keep serving."
    "${compose[@]}" run --rm web python -m app.cli search rebuild \
      || die "the search rebuild failed. Nothing was restarted, the old containers keep serving."
  fi

  step "switch to $APP_COMMIT"
  "${compose[@]}" up -d --remove-orphans || die "starting the new containers failed. Check: ${compose[*]} ps"
  # Compose does not notice a changed Caddyfile, and the running Caddy still sees the old file
  # (git replaced it): start Caddy again only when the two differ.
  if ! "${compose[@]}" exec -T caddy cat /etc/caddy/Caddyfile </dev/null | cmp -s - deploy/Caddyfile; then
    step "new Caddyfile: restarting Caddy"
    "${compose[@]}" up -d --no-deps --force-recreate caddy || die "Caddy did not start with the new Caddyfile. Check: ${compose[*]} logs --tail 100 caddy"
  fi

  # The way back is the last version that passed this check, not whatever ran before: after a
  # failed deploy and a second try that would be the broken version itself.
  local good="" back="See docs/LAUNCH.md, section 14."
  [ ! -f "$GOOD_FILE" ] || good="$(cat "$GOOD_FILE")"
  if [ -n "$good" ] && [ "$good" != "$APP_COMMIT" ]; then
    back="Roll back: ./deploy/deploy.sh --commit $good (docs/LAUNCH.md, section 13.4)."
  fi
  step "health check"
  answers web http://127.0.0.1:8000/health/ready || die "the site did not pass /health/ready within 60 seconds. Check: ${compose[*]} logs --tail 100 web. $back"
  services_steady || die "the bot or the worker is not running (stopped or restarting; a wrong Telegram token looks like this). Check: ${compose[*]} ps and ${compose[*]} logs --tail 100 bot worker. $back"

  echo "$APP_COMMIT" >"$GOOD_FILE"
  step "done: $APP_COMMIT is live (was $previous)"
}

main "$@"
exit 0
