# Week 12: security audit, email, production VPS, backups, launch — design

Status: approved by the owner (2026-12-03, «Остальное ок»; email: «почту подключим»). Product calls are Claude's (owner delegated them) and go to R-031 for confirmation.

## Intent
BRIEF §10 week 12: "Security audit, backups and restore test, production VPS, launch — live on the `.tj` domain". After week 12 UstoiMan can go live: the owner buys the server and the domain, follows a Russian step-by-step guide, and the site runs at `https://ustoiman.tj` with nightly backups that are proven to restore. Before that, an independent audit of the whole codebase catches what per-PR reviews missed.

## Owner's answers (2026-12-03)
- Server: **Hetzner CX22, Germany** (EU; matches the privacy page). The owner buys it later.
- Domain: **ustoiman.tj**, not bought yet; the name lives in one setting (`SITE_URL`/`ALLOWED_HOSTS`/Caddy site address), so a change is one edit.
- Email: **connected at launch** (A4 closes). Without it email sign-up confirmation, password reset and guest support replies cannot work.
- Data: **empty production database** + reference seed + CSV import of masters; no demo accounts, no staging data.

## Goals
1. Security audit of the whole app (not just diffs) against BRIEF §7/§9, CLAUDE.md security rules, R-011, R-015/R-016, R-021; every Critical/Important finding fixed with a test.
2. Real email sending in production through a provider; staging keeps logging.
3. Production deployment files: one VPS, Docker Compose, Caddy (automatic HTTPS), Postgres on the VPS, site + bot (webhook) + worker as separate containers, migrations as a one-off step before switching.
4. Nightly encrypted backups of Postgres to Cloudflare R2, kept 14 days; a restore script; a restore test that is run and recorded.
5. A Russian launch guide (`docs/LAUNCH.md`) the owner can follow alone: buy server/domain, DNS, server hardening, secrets, first deploy, checks, updates, rollback, restore.
6. Launch readiness: privacy §6–7 rewritten for the VPS (TERMS_VERSION bump, edition date), `APP_COMMIT` in the image, production refuses to start with unsafe settings, demo tooling refused in production (exists).

## Non-goals
Buying anything, touching a real server or DNS, Kubernetes/managed DB, a CDN beyond R2, monitoring beyond Sentry + health checks + Docker restart policies (a simple uptime check is described in the guide as optional), zero-downtime blue/green (a short restart window is acceptable), web push, Tajik legal translation.

## Anti-goals
- Secrets in git, images, logs or the guide (the guide names variables, never values).
- A backup that has never been restored, or backups readable by anyone holding the R2 bucket alone (they are encrypted).
- A production that starts with debug settings, open Postgres port, missing secrets or a staging robots policy.
- Losing data on deploy (migrations fail → old containers keep running).

## Approaches considered
- **Email transport:** (A) provider HTTP API with a new client dependency — rejected: dependency for one call; (B) **SMTP through the standard library (`smtplib`, STARTTLS/SSL) against any provider's SMTP relay — chosen**: no new dependency, provider can be swapped by settings. Provider call (Claude's, R-031): **Brevo free tier** (300 emails/day, EU company, SMTP relay; needs SPF/DKIM DNS records on ustoiman.tj — in the guide).
- **Process layout on the VPS:** (A) everything in one container — rejected (R-003: bot never shares a process with the web app); (B) **compose services `caddy`, `web`, `bot`, `worker`, `db`, plus a `backup` one-shot/cron container — chosen**; the worker runs as its own process (no `RUN_WORKER` thread, no wake URL ping needed beyond the existing in-process path).
- **Backups:** (A) Postgres WAL archiving/PITR — rejected for v1 (complexity on 1 VPS); (B) **nightly `pg_dump -Fc`, encrypted (`age` public key; private key kept offline by the owner), uploaded to R2 with a dated name, prune older than 14 days — chosen**. Restore = download, decrypt, `pg_restore` into a fresh database, smoke checks.
- **Deploy:** (A) build on the VPS from git — chosen for v1 simplicity (CX22 can build; no registry); (B) GitHub Actions → GHCR image pulled on the VPS — noted as a followup. Deploy script: `git pull` → build → run migrations in a one-off container → restart services → health check; on migration failure nothing restarts.

## Design
### Part 1 — Security audit (PR A `week-12-audit`)
Independent opus auditors (read-only) split by area: auth/sessions/CSRF/admin; access control on every write (someone-else matrix); uploads/storage; templates/CSP/XSS/headers; rate limits and abuse; imports/R-015/R-016/blocklist; jobs/notifications/bot (R-021); secrets/config/logging/Sentry PII; dependencies (`pip-audit`). Findings consolidated, then fixed by implementers with tests. Audit report committed as `docs/SECURITY_AUDIT.md` (findings, status, residual risks).

### Part 2 — Email (PR B `week-12-email-prod`)
`SmtpEmailSender` chosen when `SMTP_HOST` etc. are set; production without SMTP settings refuses to start (it would silently break sign-up). Sending happens off the request where it already goes through jobs; any direct send in a request path is moved to a job or bounded by a short timeout (builder checks which). `EMAIL_FROM` like `UstoiMan <no-reply@ustoiman.tj>`. Guest support replies and sign-up/reset now really go out.

### Part 3 — Production files, backups, guide (same PR B or PR C `week-12-launch` as the builder sizes it)
- `compose.prod.yml`, `deploy/Caddyfile` (HTTPS, HSTS, compression, request size limit, `/static` cache headers), `.env.prod.example`, `deploy/deploy.sh`, `deploy/backup.sh`, `deploy/restore.sh`, server setup steps (non-root user, SSH keys only, ufw 22/80/443, unattended-upgrades, Docker).
- Postgres not published to the host; volumes for db data and Caddy certs.
- `APP_COMMIT` passed at build; `cache_version()` already reads it.
- Startup safety checks for `APP_ENV=production` (secrets set and long enough, `SITE_URL` https, SMTP set, R2 set when uploads on, `ALLOWED_HOSTS` set) — extend what exists.
- Privacy §6–7 rewrite, edition date, `TERMS_VERSION` bump (R-030 #44 followup).
- Restore test: run backup → restore into a scratch database locally with the real scripts (compose), record the result in `docs/LAUNCH.md`.
- `docs/LAUNCH.md` (Russian) and INFRASTRUCTURE.md updated.

## Left to the builder
PR split and sizes, exact compose details, cron mechanism for backups (container with a loop vs host cron), `age` vs `gpg` (prefer `age`), how the bot gets its webhook in production (existing settings), which week 11 followups are cheap enough to fold in.

## Builder-check answers (2026-12-03, Claude's calls; owner confirms in R-031)
1. **DNS and media address:** the guide moves the ustoiman.tj zone to Cloudflare DNS (free), with the site's A/AAAA records **DNS only (grey cloud)**, so the "no Cloudflare in front" setup from R-019 holds and `CLIENT_IP_HEADER` stays unset. Photos are served from `https://media.ustoiman.tj`, an R2 custom domain. Brevo's SPF and DKIM records go in the same zone. If the .tj registrar does not allow changing nameservers, the fallback is the bucket's `r2.dev` URL, with a note that Cloudflare rate-limits it. The guide covers both paths. New production buckets (media and backups) use R2's **EU jurisdiction**, so privacy §6 can say the EU truthfully. CSP `img-src` and the startup checks follow `R2_PUBLIC_URL`.
2. **Restore test:** run locally under compose against **MinIO** as an S3 stand-in, with a throwaway `age` keypair. This proves the scripts, encryption, retention and `pg_restore`, and the result is recorded in LAUNCH.md. The guide makes a **second restore test on real R2 after the first production backup** a mandatory launch step for the owner, using their real key generated on their own machine; the private key never goes to the server.
3. **Photo backups:** v1 backs up Postgres only. R2's durability is accepted, and the loss scenarios (bucket deleted, leaked token, a bad delete) are listed as residual risks in `docs/SECURITY_AUDIT.md` and the guide. Mitigations:
   - the app's R2 token can read and write only the media bucket, and cannot delete the bucket;
   - the backup token can write only to the backup bucket;
   - any future orphan sweep must run in dry-run mode first.

   A photo copy job is a followup.
4. **Builder's own calls, noted:** PR split, how backups are scheduled, webhook routing, Caddy limits, rollback, `Reply-To` on guest emails (support address), a backup taken before every deploy, and which followups to fold in.
