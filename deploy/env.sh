#!/usr/bin/env bash
# The production settings file, .env.prod (docs/LAUNCH.md, section 9).
#   ./deploy/env.sh new [file]     create it from .env.prod.example with fresh random secrets
#   ./deploy/env.sh check [file]   say what is missing or looks wrong, by name; never a value
#   ./deploy/env.sh live [file]    really try the mail, Telegram and R2 accounts (deploy/check_live.py)
# The default file is .env.prod in the repository. On your own computer keep it outside the
# repository, e.g. ~/ustoiman-prod/.env.prod, and copy it to the server with scp.
set -euo pipefail
umask 077

root="$(cd "$(dirname "$0")/.." && pwd)"
file="${2:-$root/.env.prod}"
problems=0

die() {
  echo "env: ERROR: $*" >&2
  exit 1
}

bad() {
  echo "  - $*"
  problems=$((problems + 1))
}

value() {
  # The last line wins, as in Docker.
  sed -n "s/^$1=//p" "$file" | tail -1
}

new_file() {
  [ ! -e "$file" ] || die "$file exists already; it is never overwritten (BLOCKLIST_SECRET must not change)."
  mkdir -p "$(dirname "$file")"
  local line name work
  work="$(mktemp "$file.XXXXXX")"
  while IFS= read -r line || [ -n "$line" ]; do
    name="${line%%=*}"
    case "$line" in
      POSTGRES_PASSWORD= | SECRET_KEY= | ADMIN_CODE_SECRET= | ADMIN_ENTRY_KEY= | BLOCKLIST_SECRET= | TELEGRAM_WEBHOOK_SECRET=)
        echo "$name=$(openssl rand -hex 32)"
        ;;
      *) printf '%s\n' "$line" ;;
    esac
  done <"$root/.env.prod.example" >"$work"
  chmod 600 "$work"
  mv "$work" "$file"
  echo "env: created $file with six random secrets. Fill in the rest, then: ./deploy/env.sh check $file"
}

check_file() {
  [ -f "$file" ] || die "$file not found. Create it: ./deploy/env.sh new"
  local name v other line domain
  echo "env: checking $file"
  [ "$(stat -c %a "$file" 2>/dev/null || stat -f %Lp "$file")" = 600 ] || bad "others may read the file: run chmod 600 $file"
  while IFS= read -r line; do
    name="${line%%=*}"
    v="${line#*=}"
    case "$v" in
      \"* | \'*) bad "$name: remove the quotes around the value" ;;
      ' '* | *' ' | *$'\r' | *$'\t') bad "$name: remove the space or line break around the value" ;;
    esac
    # Compose would replace $... and cut everything from " #" on, so the site would get another
    # value than the one written here.
    case "$v" in
      *'$'* | *' #'* | *$'\t#'*) bad "$name: \$ and \" #\" are not possible in a value, make another one" ;;
    esac
    [ "$(grep -c "^$name=" "$file")" = 1 ] || bad "$name is written more than once"
  done < <(grep -E '^[A-Z0-9_]+=' "$file")
  if grep -qE '^[^#=]*$' <(grep -v '^[[:space:]]*$' "$file"); then
    bad "there is a line without NAME=value (a value broken over two lines?)"
  fi

  for name in SITE_DOMAIN POSTGRES_USER POSTGRES_DB POSTGRES_PASSWORD SECRET_KEY ADMIN_CODE_SECRET \
    ADMIN_ENTRY_KEY BLOCKLIST_SECRET GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET TELEGRAM_BOT_USERNAME TELEGRAM_BOT_TOKEN \
    TELEGRAM_WEBHOOK_SECRET SMTP_HOST SMTP_USER SMTP_PASSWORD EMAIL_FROM EMAIL_REPLY_TO R2_ENDPOINT \
    R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY R2_BUCKET R2_PUBLIC_URL SENTRY_DSN BACKUP_S3_ENDPOINT \
    BACKUP_BUCKET BACKUP_ACCESS_KEY_ID BACKUP_SECRET_ACCESS_KEY AGE_RECIPIENT; do
    [ -n "$(value "$name")" ] || bad "$name is empty"
  done

  looks() {
    # looks NAME REGEX HINT: only for values that are filled in.
    v="$(value "$1")"
    [ -z "$v" ] || [[ "$v" =~ $2 ]] || bad "$1: $3"
  }
  looks SITE_DOMAIN '^[a-z0-9-]+(\.[a-z0-9-]+)+$' "only the domain, without https:// and slashes"
  looks POSTGRES_PASSWORD '^[A-Za-z0-9]{32,}$' "letters and digits only, at least 32"
  for name in SECRET_KEY ADMIN_CODE_SECRET BLOCKLIST_SECRET; do
    looks "$name" '^.{32,}$' "at least 32 characters"
  done
  looks ADMIN_ENTRY_KEY '^[A-Za-z0-9_-]{32,}$' "it is part of a web address: letters, digits, _ and - only, at least 32"
  looks GOOGLE_CLIENT_ID '\.apps\.googleusercontent\.com$' "ends with .apps.googleusercontent.com"
  looks TELEGRAM_BOT_USERNAME '^[A-Za-z0-9_]{5,32}$' "the bot name without @"
  looks TELEGRAM_BOT_TOKEN '^[0-9]+:[A-Za-z0-9_-]{30,}$' "looks like 123456789:AA... from BotFather"
  looks TELEGRAM_WEBHOOK_SECRET '^[A-Za-z0-9_-]{16,256}$' "letters, digits, _ and - only"
  looks SMTP_SECURITY '^(starttls|ssl)$' "starttls or ssl"
  looks R2_ENDPOINT '^https://[0-9a-f]{32}\.eu\.r2\.cloudflarestorage\.com$' "https://<account id>.eu.r2.cloudflarestorage.com (with .eu.)"
  looks BACKUP_S3_ENDPOINT '^https://[0-9a-f]{32}\.eu\.r2\.cloudflarestorage\.com$' "https://<account id>.eu.r2.cloudflarestorage.com (with .eu.)"
  looks R2_PUBLIC_URL '^https://[a-z0-9.-]+$' "https:// and the host, no slash at the end"
  looks SENTRY_DSN '^https://' "starts with https://"
  looks BACKUP_PING_URL '^https://[^ ?#]+$' "a plain https:// URL"
  looks AGE_RECIPIENT '^age1[0-9a-z,]+$' "the PUBLIC key, age1..."
  grep -qE '^[^#]*AGE-SECRET-KEY-' "$file" && bad "AGE_RECIPIENT: the PRIVATE age key must never be here"
  [ -z "$(value CLIENT_IP_HEADER)" ] || bad "CLIENT_IP_HEADER must stay empty"

  same() {
    v="$(value "$1")"
    other="$(value "$2")"
    if [ -n "$v" ] && [ "$v" = "$other" ]; then bad "$1 and $2 must differ"; fi
  }
  same SECRET_KEY ADMIN_CODE_SECRET
  same SECRET_KEY BLOCKLIST_SECRET
  same SECRET_KEY ADMIN_ENTRY_KEY
  same ADMIN_CODE_SECRET ADMIN_ENTRY_KEY
  same BLOCKLIST_SECRET ADMIN_ENTRY_KEY
  same ADMIN_CODE_SECRET BLOCKLIST_SECRET
  same R2_BUCKET BACKUP_BUCKET
  same R2_ACCESS_KEY_ID BACKUP_ACCESS_KEY_ID
  domain="$(value SITE_DOMAIN)"
  case "$(value EMAIL_FROM)" in
    '' | *"@$domain>" | *"@$domain") ;;
    *) bad "EMAIL_FROM: the address is not on $domain" ;;
  esac

  [ -n "$(value BACKUP_PING_URL)" ] || echo "  (optional) BACKUP_PING_URL is empty: nobody is told when a backup fails"
  if [ "$problems" -gt 0 ]; then
    echo "env: $problems to fix"
    exit 1
  fi
  echo "env: OK"
}

live() {
  [ -f "$file" ] || die "$file not found"
  docker image inspect ustoiman-backup:latest >/dev/null 2>&1 \
    || docker build -q -t ustoiman-backup:latest -f "$root/deploy/backup/Dockerfile" "$root/deploy" >/dev/null \
    || die "could not build the check image"
  docker run --rm --env-file "$file" -v "$root/deploy/check_live.py:/check_live.py:ro" \
    ustoiman-backup:latest python3 -I /check_live.py
}

case "${1:-}" in
  new) new_file ;;
  check) check_file ;;
  live) live ;;
  *)
    echo "usage: env.sh new|check|live [file]" >&2
    exit 2
    ;;
esac
