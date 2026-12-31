# Week 12: security audit, email, production VPS, backups, launch — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** after an audit with fixes, UstoiMan can go live on one Hetzner VPS at `https://ustoiman.tj`. Email sending works, nightly encrypted backups are proven to restore, and a Russian guide lets the owner do the launch alone.

**Architecture:**
- **Audit:** three read-only auditors produce findings; implementers fix them with tests.
- **Production:** Docker Compose runs `caddy`, `web`, `bot` (webhook), `worker`, `db` and `backup`. `deploy/*.sh` scripts handle deploy, backup and restore.
- **Email:** `SmtpEmailSender` uses the standard library and is configured from env.

**Tech Stack:** as in weeks 8–11, plus Caddy 2, `age`, the AWS CLI or boto3 for R2 (boto3 already exists), and MinIO for the local restore test only. No new Python dependencies.

**Spec:** `docs/superpowers/specs/2026-12-03-week-12-audit-prod-backups-launch-design.md`. Its "Builder-check answers" are binding.

## Global Constraints
- These rules from weeks 8–11 still apply: CSP `'self'`, CSRF on every POST, ru/tg locales, no `|safe` on user data, R-011/R-015/R-016/R-021, one pytest at a time (`pgrep -af "python.*pytest" | grep -v pgrep`), stay on the task's branch.
- No secret values anywhere in git, images, logs or docs. Docs name the variables only.
- Production (`APP_ENV=production`) refuses to start when any of these is missing or weak: `SECRET_KEY` (≥ 32 bytes), `ADMIN_CODE_SECRET`, `BLOCKLIST_SECRET`, SMTP settings, `SITE_URL` (https), `ALLOWED_HOSTS`, and the R2 settings when uploads are on.
- Postgres is never published to the host. Only Caddy listens on 80/443. Migrations run as a one-off before services restart; if they fail, nothing restarts.
- Backups: nightly `pg_dump -Fc`, encrypted with `age` (public key on the server, private key offline), stored in the R2 EU backup bucket and kept 14 days. A backup is also taken before every deploy.
- Domain `ustoiman.tj` and media `https://media.ustoiman.tj`. Each is one setting, so changing it is a single edit.
- The guide `docs/LAUNCH.md` is in Russian. Code, commands and identifiers stay in English.
- Checks before every commit: `uv run ruff check . && uv run ruff format --check . && uv run pytest -q -o addopts=""` and `uv run alembic check`.
- Two PRs:
  - **A = Task 1** on `week-12-audit`.
  - **B = Tasks 2–5** on `week-12-launch`, branched from main after A is merged.

## Review Focus
1. **Audit fixes that break features:** a hardening change, such as headers, limits or body size, must not break uploads up to 10 MB, HTMX polling, Google/Telegram sign-in or the bot webhook. (Task 1)
2. **Email failures:** a slow or down SMTP server must never turn a page into a 500 or hang a request longer than a few seconds. Sending must not reveal whether an account exists. (Task 2)
3. **Deploy with a failing migration:** old containers keep serving and the script exits non-zero with a clear message. (Task 3)
4. **Restore of a real dump:** the restored database passes `alembic current == head` and the smoke checks. A wrong key or a corrupt file fails loudly, and an older backup is never pruned by mistake. (Task 4)
5. **Client IP behind Caddy:** rate limits key on the real client IP. A spoofed `X-Forwarded-For` from the internet is ignored. (Tasks 1 and 3)

---

### Task 1: Security audit fixes (PR A)
**Inputs:** `.superpowers/sdd/2026-12-03-week-12/audit-1.md`, `audit-2.md` and `audit-3.md`, plus the coordinator's triage of Critical and Important findings to fix and Minor findings to defer.
**Files:** as the findings require. Also `docs/SECURITY_AUDIT.md`: scope, findings with status (fixed, accepted or deferred), residual risks including the R2 photo durability from builder answer 3, and the `pip-audit` result.
- [ ] For each finding to fix: write a RED test, fix it, then make it GREEN. This includes the someone-else-tries tests for any access-control gaps.
- [ ] Run the full checks, then commit `fix(security): audit fixes` (it may be split into several commits by area).

### Task 2: Email sending and production startup checks (PR B)
**Files:** `app/services/email.py`, `app/core/config.py`, `.env.example`, any request-path send sites. **Test:** `tests/test_email_smtp.py`, plus additions to the config tests.
**Interfaces (produces):** `SmtpEmailSender(host, port, user, password, from_addr, security: Literal["starttls","ssl"], timeout=10)`; `get_email_sender()` returns it whenever `SMTP_HOST` is set, in any environment. Settings: `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_SECURITY`, `EMAIL_FROM`, `EMAIL_REPLY_TO`.
- [ ] RED tests:
  - The sender builds a correct `EmailMessage`: UTF-8 subject and body, From/Reply-To, no header injection.
  - On SMTP errors or a timeout the sender logs the error type only (no address, no link) and does not raise.
  - `email_configured()` is true with SMTP set.
  - Production without SMTP fails at startup with a message that names the variable.
  - Production with a short `SECRET_KEY` or a non-https `SITE_URL` fails at startup.
  - Request-path sends use a timeout of 10 s or less, or go through a job.
- [ ] Implement with `smtplib.SMTP`/`SMTP_SSL` and the timeout. Remove the production branch of `UnconfiguredEmailSender`; keep the log sender for dev/staging when SMTP is unset.
- [ ] Run the full checks, then commit `feat(email): send through SMTP; production startup checks`.

### Task 3: Production compose, Caddy, deploy (PR B)
**Files:**
- `compose.prod.yml`
- `deploy/Caddyfile`
- `deploy/deploy.sh`
- `.env.prod.example`
- `Dockerfile`: `ARG APP_COMMIT` → `ENV APP_COMMIT`
- `deploy/entrypoint.sh`, only if needed

**Test:** `tests/test_deploy_files.py`, which checks the files as text or YAML.
- [ ] RED tests:
  - `compose.prod.yml`:
    - `db` publishes no ports, and only `caddy` publishes ports, and only 80/443.
    - `web`, `bot` and `worker` use the same image built with `APP_COMMIT`.
    - `web` has `RUN_MIGRATIONS=0`.
    - The `bot` command is `python -m app.bot`, and the `worker` command is `python -m app.worker`.
    - Every service has `restart: unless-stopped`.
    - Volumes exist for db data and Caddy data.
  - `Caddyfile`:
    - The site address comes from `{$SITE_DOMAIN}`.
    - It sets HSTS and encode.
    - The `request_body` max is ≥ 12 MB: the 10 MB upload plus the form.
    - It reverse-proxies to `web:8000`.
    - The bot webhook path is routed to the bot.
  - Trusted proxy: `FORWARDED_ALLOW_IPS` in prod is set to the compose network, so the real client IP is used, and `CLIENT_IP_HEADER` is unset.
  - `deploy.sh` runs in this order:
    1. `set -euo pipefail`
    2. `git pull --ff-only`
    3. `docker compose build` with `APP_COMMIT=$(git rev-parse --short HEAD)`
    4. a pre-deploy backup
    5. `docker compose run --rm web alembic upgrade head`; on failure, exit non-zero and do not run step 6
    6. `up -d`
    7. a health check loop on `/health/ready`
- [ ] Implement. Run `docker compose -f compose.prod.yml config` locally with a dummy env file and check that it validates.
- [ ] Run the full checks, then commit `feat(deploy): production compose, Caddy and deploy script`.

### Task 4: Backups and restore, with a recorded test (PR B)
**Files:**
- `deploy/backup.sh`, `deploy/restore.sh`
- the `backup` service in `compose.prod.yml`: a loop that runs nightly at 03:00 Asia/Dushanbe, or host cron as described in the guide; the builder picks one and says which
- `compose.restore-test.yml`: MinIO + Postgres + scripts

**Test:** `tests/test_backup_scripts.py`, which checks the script text, plus a manual recorded run.
**Interfaces:**
- `backup.sh` writes `ustoiman-YYYYMMDD-HHMMSS.dump.age` to `s3://$BACKUP_BUCKET/db/` and deletes objects in that prefix older than 14 days, judged by the date in the key name.
- `restore.sh <key-or-latest> <target-db-url>` takes the private key from the `AGE_IDENTITY_FILE` path.
- [ ] RED tests:
  - The scripts use `set -euo pipefail`.
  - No plaintext dump touches the disk outside a `mktemp` area that is cleaned up on exit.
  - Pruning uses the key date and never deletes the newest backup.
  - `restore.sh` refuses a target database that is not empty unless `--force` is given.
- [ ] Implement.
- [ ] Run the restore test locally:
  1. Run the compose file with MinIO.
  2. Seed a database (reference seed plus a few rows).
  3. Back up with a throwaway age key.
  4. Restore into a fresh database.
  5. Check `alembic current` = head and compare row counts.
  6. Test the failure cases: the wrong key, a corrupt file, and pruning with 16 fake dated objects.
- [ ] Record the commands and their output summary in `docs/LAUNCH.md` § «Проверка восстановления».
- [ ] Commit `feat(backup): nightly encrypted backups to R2 and tested restore`.

### Task 5: Privacy rewrite, launch guide, docs (PR B)
**Files:**
- `app/templates/pages/legal/privacy.html` §6–7 and `facts.html` (the edition date)
- `app/services/consent.py`: bump `TERMS_VERSION` to "2026-12-b", or to the launch month
- `docs/LAUNCH.md`, new, in Russian
- `docs/INFRASTRUCTURE.md`, production section
- `docs/DECISIONS.md`: R-031 with numbered lines for the owner covering the week 12 calls: SMTP/Brevo, DNS on Cloudflare with the grey cloud, `media.` subdomain, EU buckets, MinIO restore test plus the owner's real R2 test, Postgres-only backups, `age`, build on the VPS, the backup schedule, and the audit's accepted risks
- `docs/superpowers/followups-week-12.md`

**Test:** `tests/test_legal.py` updates.
- [ ] RED tests:
  - privacy §6 names Hetzner (Germany) and Postgres on the server;
  - §7 names nightly encrypted backups kept 14 days in Cloudflare R2 (EU);
  - the version bump asks users again.
- [ ] Write `LAUNCH.md` with these sections:
  1. what to buy: Hetzner CX22 and ustoiman.tj; check the .tj registration rules
  2. Cloudflare DNS: nameservers; A/AAAA records set to DNS only; the `media` R2 custom domain; Brevo SPF/DKIM/DMARC; the r2.dev fallback
  3. R2: EU buckets; tokens limited to one bucket each
  4. Brevo: account, sender domain, SMTP key
  5. server setup: user, SSH keys, ufw, unattended-upgrades, Docker
  6. `.env.prod`: each variable, how to generate the secrets, and where they live
  7. the age key, generated on the owner's machine
  8. first deploy and the checks list
  9. Telegram bot webhook in production
  10. Google OAuth redirect URIs for the domain
  11. the CSV import
  12. **real R2 restore test after the first backup (mandatory)**
  13. updates and rollback
  14. what to do if something breaks
- [ ] Run the full checks, then commit `docs(launch): guide, privacy for production, R-031`.
