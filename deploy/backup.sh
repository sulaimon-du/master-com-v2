#!/usr/bin/env bash
# One encrypted database backup to the R2 backup bucket (docs/LAUNCH.md).
# Runs in the `backup` service image (deploy/backup/Dockerfile: pg_dump 16, age, boto3):
#   nightly from deploy/backup-loop.sh, and before every deploy from deploy/deploy.sh as
#   docker compose -f compose.prod.yml --env-file .env.prod run --rm backup backup.sh
# Steps: pg_dump -Fc | age (public key only) -> upload db/ustoiman-YYYYMMDD-HHMMSS.dump.age (UTC)
# -> check the stored size -> delete backups older than 14 days by the date in the key name,
# never the newest one. Pruning runs only after a successful upload.
# The plain dump never touches the disk: it goes straight from pg_dump into age, and only the
# encrypted file is written, inside a mktemp directory removed on exit.
# Settings (env): PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE, AGE_RECIPIENT (one or more age1...
# public keys, comma separated), BACKUP_S3_ENDPOINT BACKUP_BUCKET BACKUP_ACCESS_KEY_ID
# BACKUP_SECRET_ACCESS_KEY, optional BACKUP_KEEP_DAYS (default 14).
set -euo pipefail
umask 077

die() {
  echo "backup: ERROR: $*" >&2
  exit 1
}

here="$(cd "$(dirname "$0")" && pwd)"
s3=(python3 "$here/backup/s3_backup.py")

: "${PGHOST:?backup: PGHOST is not set}"
: "${PGUSER:?backup: PGUSER is not set}"
: "${PGDATABASE:?backup: PGDATABASE is not set}"
: "${AGE_RECIPIENT:?backup: AGE_RECIPIENT (the age public key) is not set}"
keep_days="${BACKUP_KEEP_DAYS:-14}"

recipients=()
IFS=',' read -r -a keys <<<"$AGE_RECIPIENT"
for r in "${keys[@]}"; do
  r="${r//[[:space:]]/}"
  [ -z "$r" ] && continue
  case "$r" in
    age1*) recipients+=(-r "$r") ;;
    *) die "AGE_RECIPIENT must hold age public keys (age1...), never a private key" ;;
  esac
done
[ "${#recipients[@]}" -gt 0 ] || die "AGE_RECIPIENT holds no age1... public key"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

stamp="$(date -u +%Y%m%d-%H%M%S)"
name="ustoiman-$stamp.dump.age"
key="db/$name"

echo "backup: dumping $PGDATABASE on $PGHOST and encrypting"
pg_dump --format=custom --compress=6 --no-password \
  | age "${recipients[@]}" -o "$work/$name" \
  || die "pg_dump or age failed; nothing was uploaded"
[ -s "$work/$name" ] || die "the encrypted dump is empty; nothing was uploaded"

"${s3[@]}" put "$work/$name" "$key" || die "the upload of $key failed"
"${s3[@]}" prune --keep-days "$keep_days" \
  || die "$key was uploaded, but pruning the old backups failed"
echo "backup: done $key"
