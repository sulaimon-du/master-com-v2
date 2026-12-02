# Restore test, run locally (week 12 Task 4)

Task 5 folds this into `docs/LAUNCH.md` § «Проверка восстановления». This file records the local run
with MinIO standing in for R2. The owner's second test on real R2 after the first production backup
is still a **mandatory** launch step (spec, builder-check answer 2).

- **Run:** 2026-12-03, branch `week-12-launch`, on the developer machine with Docker 29 / Compose 5.8.
- **Code under test:** the production scripts and image: `deploy/backup.sh`, `deploy/restore.sh`, `deploy/backup-loop.sh`, `deploy/backup/s3_backup.py`, `deploy/backup/Dockerfile`.
- **Image contents:** `postgres:16-bookworm` with pg_dump 16.16, age 1.1.1 and boto3 1.26.27.
- **Test stack:** `compose.restore-test.yml`:
  - MinIO (Chainguard build RELEASE.2026-11-23, pinned by digest; MinIO has stopped publishing images on Docker Hub);
  - a source and a target `postgres:16-alpine` (16.15), both on tmpfs;
  - no named volumes, and the ports are bound to 127.0.0.1 only.

  The development and production databases were not touched.

## Result

| Check | Result |
|---|---|
| Backup of a seeded database (migrations to head, reference seed, 3 extra users with Cyrillic names) | OK: `db/ustoiman-20261202-205028.dump.age`, 149 048 bytes, size checked after upload |
| Restore into a fresh database | OK, in one transaction |
| `alembic current` on the restored database equals `alembic heads` | `0014 (head)` = `0014 (head)` |
| Row counts, all 39 public tables, source vs restored | identical (users 3, cities 65, specialties 70, synonyms 460…) |
| App smoke on the restored database | `/health/ready` 200, `/` 200, a Cyrillic `/search` 200 |
| Wrong age key | refused: `no identity matched any of the recipients`; exit 1, target still empty |
| Corrupt file (one byte flipped mid-file) | refused: `failed to decrypt and authenticate payload chunk`; exit 1, target still empty |
| Truncated file (first half only) | refused, same error; exit 1, target still empty |
| Non-empty target without `--force` | refused: `the target database is not empty (72 tables, views or sequences)…`; exit 1, nothing downloaded |
| Non-empty target with `--force` | replaced: a row added after the backup is gone, row counts identical to the source again |
| Pruning, 16 fake nightly objects aged 0–15 days, plus 2 keys that are not backups | 2 oldest deleted (ages 14 d 1 min and 15 d 1 min), 14 kept; `db/notes.txt` and `db/ustoiman-20000101-000000.dump` untouched; `--dry-run` listed the same 2 |
| Pruning when backups stopped a month ago (3 objects, all older than 14 days) | the 2 older ones were deleted and the newest (2026-11-01) was kept |
| Schedule loop (`backup-loop.sh`, `BACKUP_AT` set two minutes ahead) | see «Schedule» below |

A wrong key or a damaged file fails before `pg_restore` starts. `restore.sh` decrypts to a temporary file and checks it with `pg_restore --list` before it touches the target. Every age error ends with `restore: ERROR: decryption failed: wrong age key, or the file is corrupt. Nothing was restored.`

## Commands

Run from the repository root. The test needs Docker, `uv` and `psql` on the host. The host runs `alembic` and `app.seed` against the source database, and later the `alembic current` and smoke checks against the restored one.

```bash
C="docker compose -f compose.restore-test.yml"
# 1. Throwaway age key pair (never the real one). The container runs as uid 999, so the
#    throwaway identity file is made readable; a real key stays mode 600 on the owner's machine.
export AGE_KEY_DIR="$(mktemp -d)"
$C build backup
docker run --rm ustoiman-backup:restore-test age-keygen > "$AGE_KEY_DIR/identity.txt"
chmod 644 "$AGE_KEY_DIR/identity.txt"
export AGE_RECIPIENT="$(grep -o 'age1[0-9a-z]*' "$AGE_KEY_DIR/identity.txt" | head -1)"

# 2. MinIO, source and target databases (tmpfs).
$C up -d --wait

# 3. Seed the source: migrations, reference seed, a few rows.
export DATABASE_URL=postgresql+psycopg://restoretest:restoretest@127.0.0.1:55432/ustoiman
uv run alembic upgrade head && uv run python -m app.seed
PGPASSWORD=restoretest psql -h 127.0.0.1 -p 55432 -U restoretest ustoiman -c "INSERT INTO users
  (email, name, locale, terms_version) VALUES ('restore-a@example.test','Фарход Тест','ru','2026-11'),
  ('restore-b@example.test','Мавзуна Тест','tg','2026-11'), ('restore-c@example.test','Restore C','ru',NULL)"

# 4. Bucket (MinIO only; on R2 the owner creates it in the dashboard), backup, list.
#    (The bucket step is a short boto3 create_bucket call in the backup image, retried until
#    MinIO answers.)
$C run --rm -T backup backup.sh
$C run --rm -T backup python3 /opt/ustoiman-backup/backup/s3_backup.py list

# 5. Restore into the empty target, then compare.
$C run --rm -T backup restore.sh latest postgresql://restoretest:restoretest@db-target:5432/ustoiman
DATABASE_URL=postgresql+psycopg://restoretest:restoretest@127.0.0.1:55433/ustoiman uv run alembic current
uv run alembic heads
#    Row counts: one query over information_schema.tables with query_to_xml(count(*)) per table,
#    run on 55432 and 55433, outputs compared with cmp.

# 6. Failure cases.
#    Wrong key: a second throwaway key pair mounted instead of the real one.
export WRONG_KEY_DIR="$(mktemp -d)"
docker run --rm ustoiman-backup:restore-test age-keygen > "$WRONG_KEY_DIR/identity.txt"
chmod 644 "$WRONG_KEY_DIR/identity.txt"
$C run --rm -T -v "$WRONG_KEY_DIR:/wrongkey:ro" -e AGE_IDENTITY_FILE=/wrongkey/identity.txt \
  backup restore.sh latest postgresql://restoretest:restoretest@db-target:5432/wrongkey
#    Corrupt / truncated: the backup downloaded, one byte flipped (or cut in half), uploaded as
#    db/ustoiman-20200101-000001.dump.age and ...-000002.dump.age, then restored by key.
$C run --rm -T backup restore.sh db/ustoiman-20200101-000001.dump.age postgresql://restoretest:restoretest@db-target:5432/corrupt
#    Non-empty target: the first is refused, the second replaces the contents.
$C run --rm -T backup restore.sh latest postgresql://restoretest:restoretest@db-target:5432/ustoiman
$C run --rm -T backup restore.sh --force latest postgresql://restoretest:restoretest@db-target:5432/ustoiman
#    Pruning: 16 fake keys put with boto3 into a separate bucket, then
$C run --rm -T -e BACKUP_BUCKET=ustoiman-prune-test backup python3 /opt/ustoiman-backup/backup/s3_backup.py prune --dry-run
$C run --rm -T -e BACKUP_BUCKET=ustoiman-prune-test backup python3 /opt/ustoiman-backup/backup/s3_backup.py prune

# 7. Clean up: containers, tmpfs data, the test image, the throwaway keys.
$C --profile tools down -v --remove-orphans
docker rmi ustoiman-backup:restore-test
rm -rf "$AGE_KEY_DIR" "$WRONG_KEY_DIR"
```

## Output, abridged

```text
$ docker compose -f compose.restore-test.yml run --rm -T backup backup.sh
backup: dumping ustoiman on db-source and encrypting
uploaded db/ustoiman-20261202-205028.dump.age (149048 bytes)
prune: 0 deleted, 1 backups kept (keep 14 days)
backup: done db/ustoiman-20261202-205028.dump.age

$ ... restore.sh latest postgresql://restoretest:***@db-target:5432/ustoiman
restore: backup db/ustoiman-20261202-205028.dump.age
downloaded db/ustoiman-20261202-205028.dump.age (149048 bytes)
restore: restoring into the target database (one transaction)
restore: done. alembic revision 0014, 39 tables, 3 users

$ uv run alembic current   (restored)  ->  0014 (head)
$ uv run alembic heads                 ->  0014 (head)
row counts: IDENTICAL (39 tables)
restored names: Фарход Тест / Мавзуна Тест / Restore C

$ ... restore.sh latest .../wrongkey          (second key pair)
age: error: no identity matched any of the recipients
restore: ERROR: decryption failed: wrong age key, or the file is corrupt. Nothing was restored.
[exit 1]   tables in wrongkey: 0

$ ... restore.sh db/ustoiman-20200101-000001.dump.age .../corrupt
age: error: failed to decrypt and authenticate payload chunk
restore: ERROR: decryption failed: wrong age key, or the file is corrupt. Nothing was restored.
[exit 1]   tables in corrupt: 0   (truncated copy: same error, exit 1, 0 tables)

$ ... restore.sh latest .../ustoiman           (already restored)
restore: ERROR: the target database is not empty (72 tables, views or sequences). Restore into a new empty database, or pass --force to replace its contents.
[exit 1]
$ ... restore.sh --force latest .../ustoiman
restore: done. alembic revision 0014, 39 tables, 3 users
row counts after --force: IDENTICAL; the row added after the backup: 0

$ ... s3_backup.py prune          (16 fake nightly keys + db/notes.txt + db/ustoiman-20000101-000000.dump)
deleted db/ustoiman-20261117-205020.dump.age
deleted db/ustoiman-20261118-205020.dump.age
prune: 2 deleted, 14 backups kept (keep 14 days)
16 keys left; 14 backups; others kept: ['db/notes.txt', 'db/ustoiman-20000101-000000.dump']

$ ... s3_backup.py prune          (only 2026-10-20, 10-25, 11-01)
deleted db/ustoiman-20261020-220000.dump.age
deleted db/ustoiman-20261025-220000.dump.age
prune: 2 deleted, 1 backups kept (keep 14 days)

smoke on the restored database: /health/ready 200, / 200, /search?q=сантехник 200
```

## Schedule

Chosen: the compose service `backup` with a sleep loop (`deploy/backup-loop.sh`), not host cron.

Why:
- It needs nothing on the host beyond Docker: no crontab to set up or forget.
- It restarts with the stack and gets only the backup settings from compose, never `.env.prod`'s app secrets.
- Its log goes to `docker compose logs backup`.
- A failed night shows as `unhealthy` in `docker compose ps`.
- The same image takes the pre-deploy backup.

Asia/Dushanbe is UTC+5 all year, so 03:00 local is 22:00 UTC.

The loop was run with `BACKUP_AT` set a minute or two ahead:

```text
$ docker compose -f compose.restore-test.yml run -d --name rt-loop -e BACKUP_AT=01:54 backup
backup-loop: next backup at 2026-12-03 01:54 +05
backup: dumping ustoiman on db-source and encrypting
uploaded db/ustoiman-20261202-205400.dump.age (149048 bytes)
prune: 0 deleted, 3 backups kept (keep 14 days)
backup: done db/ustoiman-20261202-205400.dump.age
backup-loop: next backup at 2026-12-04 01:54 +05
/tmp/backup-status: ok ...                   docker stop: 215 ms (SIGTERM trap)

$ ... same, with -e PGPASSWORD=wrong
pg_dump: error: ... password authentication failed for user "restoretest"
backup: ERROR: pg_dump or age failed; nothing was uploaded
backup-loop: ERROR: tonight's backup failed, see the lines above
backup-loop: next backup at 2026-12-04 01:55 +05
/tmp/backup-status: failed ...               healthcheck command exit 1 -> unhealthy
```

An earlier loop run, the first one after the corrupt-file test, also pruned the two fake objects dated 2020. They were older than 14 days and not the newest, so that was the expected result.

## On the real server (for LAUNCH.md)

- **Nightly backup.** The `backup` service in `compose.prod.yml` runs `backup-loop.sh`: one backup at 03:00 Asia/Dushanbe.
  - After a failed night the container shows `unhealthy` in `docker compose ps`, and the log has `backup-loop: ERROR`.
  - `deploy.sh` also takes one before every deploy: `docker compose -f compose.prod.yml --env-file .env.prod run --rm --no-deps backup backup.sh`.
- **Manual backup:** the same command.
- **List the backups:** `docker compose -f compose.prod.yml --env-file .env.prod run --rm backup python3 /opt/ustoiman-backup/backup/s3_backup.py list`.
- **Restore.** The private key is needed, and it never stays on the server. Restore on the owner's machine from the repository:
  1. Build the image: `docker build -t ustoiman-backup -f deploy/backup/Dockerfile deploy`.
  2. Run `restore.sh` in it with:
     - the four `BACKUP_*` variables;
     - `-v ~/ustoiman-age:/keys:ro -e AGE_IDENTITY_FILE=/keys/identity.txt`;
     - a target database URL. Pass its password in `PGPASSWORD`, not in the URL.
- **Real R2 test (mandatory after the first production backup).** Restore `latest` into a new empty local database. Check:
  - `alembic current` equals head;
  - `/health/ready` returns 200;
  - the user count looks right.
