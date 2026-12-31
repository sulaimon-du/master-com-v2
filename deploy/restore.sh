#!/usr/bin/env bash
# Restore an encrypted backup into a database (docs/LAUNCH.md, «Проверка восстановления»).
#   restore.sh [--force] <key|latest> <target-db-url>
# <key> is a key in the backup bucket (db/ustoiman-YYYYMMDD-HHMMSS.dump.age); `latest` is the
# newest by the date in its name. <target-db-url> is a libpq URL such as
# postgresql://ustoiman@db:5432/ustoiman_restore (put the password in PGPASSWORD, not the URL).
# The database must exist and be empty: a database with tables is refused unless --force is
# given, and then its objects are dropped and replaced by the backup's.
# The private age key is read from the file named by AGE_IDENTITY_FILE. It belongs on the
# owner's machine, not on the server.
# Runs in the backup image (deploy/backup/Dockerfile). The plain dump exists only inside a
# mktemp directory (mode 700) that is removed on exit, also on failure.
set -euo pipefail
umask 077

die() {
  echo "restore: ERROR: $*" >&2
  exit 1
}

usage() {
  echo "usage: restore.sh [--force] <key|latest> <target-db-url>" >&2
  exit 2
}

force=0
args=()
for arg in "$@"; do
  case "$arg" in
    --force) force=1 ;;
    -h | --help) usage ;;
    -*) usage ;;
    *) args+=("$arg") ;;
  esac
done
[ "${#args[@]}" -eq 2 ] || usage
source_key="${args[0]}"
# The app's SQLAlchemy URL works too: drop the driver suffix for libpq.
target="${args[1]/postgresql+psycopg:/postgresql:}"

here="$(cd "$(dirname "$0")" && pwd)"
s3=(python3 "$here/backup/s3_backup.py")

: "${AGE_IDENTITY_FILE:?restore: AGE_IDENTITY_FILE (path to the private age key) is not set}"
[ -r "$AGE_IDENTITY_FILE" ] || die "cannot read the age key file AGE_IDENTITY_FILE"

psql_target=(psql "$target" --no-password --no-psqlrc -v ON_ERROR_STOP=1 -At)
objects="$("${psql_target[@]}" -c "
  SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S')
    AND n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'")" \
  || die "cannot connect to the target database"
if [ "$objects" != "0" ] && [ "$force" != "1" ]; then
  die "the target database is not empty ($objects tables, views or sequences). Restore into a new empty database, or pass --force to replace its contents."
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

if [ "$source_key" = "latest" ]; then
  source_key="$("${s3[@]}" latest)" || die "could not find the newest backup in the bucket"
fi
echo "restore: backup $source_key"
"${s3[@]}" get "$source_key" "$work/backup.age" || die "the download of $source_key failed"

age -d -i "$AGE_IDENTITY_FILE" -o "$work/backup.dump" "$work/backup.age" \
  || die "decryption failed: wrong age key, or the file is corrupt. Nothing was restored."
pg_restore --list "$work/backup.dump" >/dev/null \
  || die "the decrypted file is not a readable pg_dump archive. Nothing was restored."

clean=()
if [ "$force" = "1" ]; then
  clean=(--clean --if-exists)
fi
echo "restore: restoring into the target database (one transaction)"
pg_restore --dbname="$target" --no-password --no-owner --no-privileges \
  --single-transaction --exit-on-error "${clean[@]}" "$work/backup.dump" \
  || die "pg_restore failed; the transaction was rolled back, the target is unchanged"

# Smoke checks: the schema revision and the size of the main tables.
revision="$("${psql_target[@]}" -c "SELECT version_num FROM alembic_version")" \
  || die "restored, but alembic_version cannot be read"
tables="$("${psql_target[@]}" -c "
  SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")"
users="$("${psql_target[@]}" -c "SELECT count(*) FROM users")" || users="?"
echo "restore: done. alembic revision $revision, $tables tables, $users users"
echo "restore: next, compare with the code: alembic current must equal alembic heads"
