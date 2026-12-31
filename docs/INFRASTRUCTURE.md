# Master COM: infrastructure

Status: 2026-12-03 (week 12). Staging on Render + Neon (R-017); production on one Hetzner VPS (R-007, R-031), see "Production (VPS)". The owner's step-by-step launch guide, in Russian: `docs/LAUNCH.md`.
**No secrets in this file or anywhere in git.** Secret values live only in the Render dashboard (staging), in `.env.prod` on the VPS (production) and in your local `.env`.

## Overview

| Part | Staging | Production (R-007, R-031) |
|---|---|---|
| App | Render, free web service, Docker, Frankfurt | Hetzner Cloud CX22, Germany; Docker Compose (`compose.prod.yml`) behind Caddy 2, `https://ustoiman.tj` |
| Telegram bot | Render, second free web service from the same image, webhook mode (R-021) | compose service `bot` (webhook), same image |
| Worker | thread in the bot service (`RUN_WORKER=1`) | compose service `worker`, its own process |
| Database | Neon, free Postgres, AWS Frankfurt (`aws-eu-central-1`) | `postgres:16-alpine` on the VPS, never published; nightly encrypted backups to R2 (EU), 14 days |
| Images | Cloudflare R2, bucket `master-com-staging-media`, public `r2.dev` URL | Cloudflare R2, EU jurisdiction bucket, served from `https://media.ustoiman.tj` |
| Email | none (log sender) | Brevo SMTP relay (EU) |
| DNS | Render subdomain | Cloudflare DNS, site records DNS only (grey cloud) |
| Code | GitHub `sulaimon-du/master-com-v2`, branch `main` | same |
| CI | GitHub Actions: lint, tests on Postgres, migration round trip, seed twice, audit, Docker build | same |

Staging URL: https://master-com-staging.onrender.com

## How a change reaches staging

1. A PR is merged into `main`.
2. Render sees the push (`autoDeploy: true` in `render.yaml`), builds the `Dockerfile` and starts the container.
3. `deploy/entrypoint.sh` runs `alembic upgrade head` (because `RUN_MIGRATIONS=1`), then `python -m app.seed` (because `RUN_SEED=1`; the seed is idempotent), then `python -m app.cli search rebuild` (same `RUN_SEED` guard: the search index is rebuilt on every start of the site service, so existing masters are indexed after a deploy; the bot service never runs it), then starts uvicorn.
4. Render checks `GET /health`. When it answers, traffic switches to the new container.

Check after a deploy:
- https://master-com-staging.onrender.com/health/ready returns `{"status":"ok","database":"ok"}`.
- Render → service → **Logs** shows `seed done: SeedStats(...)` and no tracebacks.
- The search index is rebuilt on every start of the site service (`python -m app.cli search rebuild`, run by `entrypoint.sh` right after the seed); to rebuild by hand, run the same command in the service shell.

## Search engines (robots and sitemap)
- Staging (any `APP_ENV` other than `production`) is **never indexed**: every response carries `X-Robots-Tag: noindex, nofollow` and `https://master-com-staging.onrender.com/robots.txt` disallows everything.
- Production `robots.txt` allows crawling except private and search paths and points to `<SITE_URL>/sitemap.xml`. `SITE_URL` must be the public address, because every sitemap and canonical URL is built from it.
- `/sitemap.xml` is built from the database and cached in each web process for 10 minutes; a new or blocked master shows up (or disappears) within that time.

## Render (app)

- Services: `master-com-staging` (site) and `master-com-bot-staging` (Telegram bot, `dockerCommand: python -m app.bot`, no migrations or seed), both from `render.yaml`. Plan: free, region Frankfurt, branch `main`.
- Signed in with the owner's GitHub account; Render has access to `master-com-v2` only.
- **Free-plan limits** (checked 2026-10-24, [render.com/docs/free](https://render.com/docs/free)):
  - sleeps after 15 minutes without traffic; the first request then takes about a minute;
  - 750 instance hours per month per workspace, shared by the site and the bot (both sleep when idle, so this is enough for staging);
  - Hobby workspace: 5 GB outbound traffic per month since the August 2026 plan change; over the limit, free services are suspended if no card is on file;
  - build minutes are limited; failed builds count too.
- Not used: Render's free Postgres. It is deleted 30 days after creation.

### Environment variables on Render

| Name | Value | Where set | Secret |
|---|---|---|---|
| `APP_ENV` | `staging` | `render.yaml` | no |
| `RUN_MIGRATIONS` | `1` | `render.yaml` | no |
| `RUN_SEED` | `1` | `render.yaml` | no |
| `FORWARDED_ALLOW_IPS` | `*` (only Render's proxy reaches the container) | `render.yaml` | no |
| `CLIENT_IP_HEADER` | `CF-Connecting-IP` (address for the IP rate limits; R-019, checked 2026-11-22) | `render.yaml` | no |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google sign-in; redirect URI `https://master-com-staging.onrender.com/auth/google/callback` | Render dashboard | **yes** (secret) |
| `TELEGRAM_BOT_USERNAME` | `MasterComStagingBot` (shows the Telegram buttons) | `render.yaml` | no |
| `SITE_URL` | `https://master-com-staging.onrender.com` | `render.yaml` | no |
| `UPLOADS_ENABLED` | `false` until the owner checks R2 after the deploy, then `true`; see "Photos on staging" | `render.yaml`, then Render dashboard | no |
| `R2_ENDPOINT` | R2 S3 API endpoint, `https://<account-id>.r2.cloudflarestorage.com` (Cloudflare → R2 → bucket → Settings) | Render dashboard | **yes** (keep private) |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | R2 API token with **Object Read & Write** on `master-com-staging-media` only | Render dashboard | **yes** (secret) |
| `R2_BUCKET` | `master-com-staging-media` | `render.yaml` | no |
| `R2_PUBLIC_URL` | `https://pub-d77c5213c3b64bc789186e39de9fbe9e.r2.dev` (the bucket's public URL, no trailing slash; also added to the CSP `img-src`) | `render.yaml` | no |
| `MEDIA_ROOT` | folder for uploaded images when R2 is not configured; default `media`. Render's free disk is wiped on every deploy | default (not set) | no |
| `SECRET_KEY` | generated by Render | `render.yaml` (`generateValue`) | **yes** |
| `ADMIN_CODE_SECRET` | generated by Render; keys the HMAC of the admin sign-in code, which the worker (bot service) makes and the site checks. Unset: admin sign-in is refused (see "Admin sign-in") | `render.yaml` (`generateValue`) | **yes** |
| `ADMIN_ENTRY_KEY` | not set on staging: `/admin/signin` is open. Set (32+ characters) it hides the admin sign-in behind `/admin/enter/<key>`, as in production (R-033) | default (not set) | **yes** |
| `BLOCKLIST_SECRET` | generated by Render; keys the HMACs of the re-import blocklist ("Remove my data", R-029). Site only: the bot never gets it. Unset: the CSV import and approving a removal are refused (see "CSV import"). **Never regenerate it**: the stored hashes would stop matching and removed people could be imported again | `render.yaml` (`generateValue`) | **yes** |
| `DATABASE_URL` | Neon direct connection string | Render dashboard | **yes** |
| `RENDER_EXTERNAL_HOSTNAME` | set by Render automatically; the app trusts it as an allowed host | Render | no |
| `SENTRY_DSN` | Sentry DSN for error monitoring; empty = off (see "Sentry") | Render dashboard | **yes** (keep private) |
| `RENDER_GIT_COMMIT` | set by Render automatically; used as the Sentry release | Render | no |
| `WORKER_WAKE_URL` | `https://master-com-bot-staging.onrender.com/health`: after a commit that queued a job the site GETs it so the worker polls at once (see "Background jobs") | `render.yaml` | no |

The site never gets `TELEGRAM_BOT_TOKEN`: it only builds `t.me` links (R-021, least privilege). The bot never gets the `R2_*` variables: it stores no images.

### Photos on staging

Photos are stored in Cloudflare R2 when all five `R2_*` variables are set on the site service; otherwise the site falls back to local disk, which Render wipes on every deploy. Production (`APP_ENV=production`, the VPS) has no local fallback: the site and the worker refuse to start without all five `R2_*`, and `get_storage()` raises instead of returning the local disk. With R2 on, images are served from `R2_PUBLIC_URL` and `/media/...` answers 404. A wrong `R2_ENDPOINT` or `R2_PUBLIC_URL` (not `https://`, not a plain host name, a bad port) stops the site at startup with a message naming the variable, never its value. With `UPLOADS_ENABLED=true` on staging or production, the site also refuses to start unless all five `R2_*` variables are set (the message lists the missing names). If only some are set while uploads are off, the site starts on local disk and logs one warning naming the missing ones.

Turning uploads on after the deploy:
1. Render → `master-com-staging` → Environment: check that `R2_ENDPOINT`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` are filled in (they are `sync: false`, so Render does not create them from `render.yaml` on an existing service) and that `R2_BUCKET` and `R2_PUBLIC_URL` are there.
2. Set `UPLOADS_ENABLED` to `true` and save (the service restarts).
3. Upload an avatar: the image address on the profile must start with `R2_PUBLIC_URL`. Redeploy and check that the photo is still there.
If an upload fails, the user sees "could not save, try again"; check the R2 token's permissions and the endpoint.

### Demo accounts on staging (R-027)

Ten filled, clearly fake master profiles (plus three demo clients with one open request each) so search, the SEO pages and the feed have content. Render free has no shell, so the command runs on your laptop against the staging database and R2:

1. Create `.env.staging` in the repo root (git-ignored, never paste it into a chat) with the staging `DATABASE_URL` (Neon → Connection string), `APP_ENV=staging`, `SECRET_KEY` (any 32+ characters; only the site's own must stay secret), `SITE_URL=https://master-com-staging.onrender.com` and all five `R2_*` values from the Render dashboard.
2. Seed: `uv run --env-file .env.staging python -m app.cli demo seed` (optional `--count 1..10`). The first line shows the target (`APP_ENV`, the database host and name, `storage=R2`; never the database user or password): check it is the staging database before going on. Without the R2 values it refuses. It downloads the public-domain/CC0 work photos listed in `app/seed/data/demo_photos.json` once into `.cache/demo_photos/` (credits: `docs/demo_photo_credits.md`); a photo that cannot be downloaded is replaced by a generated picture. Running it again creates only what is missing.
3. Sign in as any demo master or client: emails and the shared password are in `.superpowers/demo-accounts.txt` (git-ignored; the command never prints the password). Demo emails end in `@ustoiman.invalid`, which can never receive mail; demo masters show phone numbers from the range reserved for films (`+44 7700 900xxx`), which belong to nobody.
4. New masters appear in search at once and in the SEO links and sitemap within 10 minutes (cache).
5. Remove everything: `uv run --env-file .env.staging python -m app.cli demo remove` deletes the demo users, their profiles, portfolio photos (rows and R2 files), requests, responses, sessions and search rows. A real request that chose a demo master and is now closed or cancelled keeps its status; only its link to the demo master is cleared. If a real request still has a demo master chosen (status `master_chosen`) or completed with one, or a real review points at one, it refuses, changes nothing and lists those request and review ids. Then either delete those test rows in the Neon SQL Editor, or, for a `master_chosen` request, have the client close it on the site and run `demo remove` again.

**Remove the demo accounts before any real launch.** The command refuses to run with `APP_ENV=production`.

### Admin sign-in (week 10)

The admin panel is at `/admin/signin`: email and password, then a 6-digit code the bot sends to the admin's Telegram (5 minutes, at most 5 tries). Owner commands run from the laptop with `.env.staging` (as for the demo accounts); for these add `ADMIN_CODE_SECRET` with **the site's value** (Render dashboard → `master-com-staging` → Environment), or an emergency code will not match.

- Make an admin: `uv run --env-file .env.staging python -m app.cli admin grant <email>` (asks for the new admin password twice; the account must have Telegram linked). It also becomes the account's site password, and every session of the account ends. Take the rights away: `admin revoke <email>`.
- **Locked out** ("too many attempts" on the right password: a stranger can keep the per-email limit full with five wrong tries every 15 minutes), or **the bot does not send the code**:
  1. `uv run --env-file .env.staging python -m app.cli admin unlock <email>` (clears the per-email limit; prints `unlocked`). Go straight to step 2: the limit fills again after five more wrong tries.
  2. Sign in at `/admin/signin` with the email and password; the code screen opens.
  3. If no code arrives within a minute or two: `uv run --env-file .env.staging python -m app.cli admin emergency-code <email>` prints a code for that sign-in (shown once). Type it on the same code screen within the 5 minutes.
  All three commands are recorded in the audit log (`admin_actions`). The per-address limit and a ban of your address (5 wrong tries in an hour, R-033) are cleared only with `admin unlock <email> --ip <your address>`.
- The site logs "key mismatch" when the bot service's `ADMIN_CODE_SECRET` differs from the site's: copy the site's value to the bot service.

### CSV import and "Remove my data" (week 10)

- `/admin/imports`: upload a CSV (UTF-8, at most **2 MB and 500 rows**, columns `name, specialty, city, district, phone, source_url`), read the preview table, then confirm or discard. The upload path alone accepts bodies up to about 4 MB, so a file just over 2 MB gets a message in words instead of a bare 413. Previews nobody decides are deleted after 7 days by the worker's purge (they hold the file's data).
- An imported profile shows "Не подтверждено мастером", a "Позвонить" button for signed-in visitors (each visitor's tap counts once a day) and "Удалить мои данные" for anyone. A removal request hides the profile at once and alerts the admins; `/admin/removals` approves (deletes the profile and adds its phone and source URL to the blocklist) or rejects (shows it again).
- Both need `BLOCKLIST_SECRET` on the site service (`render.yaml` generates it). **Never rotate it:** the blocklist keeps only keyed hashes, so a new key would let removed people be imported again. If it ever leaks, keep it anyway (the hashes only say "this phone asked to be removed") and plan a re-hash before changing it.

### Telegram bot service (`master-com-bot-staging`)

| Name | Value | Where set | Secret |
|---|---|---|---|
| `APP_ENV` | `staging` (the bot refuses polling here) | `render.yaml` | no |
| `DATABASE_URL` | the same Neon string as the site | Render dashboard | **yes** |
| `SECRET_KEY` | generated by Render; signs only the bot's own buttons, need not match the site's | `render.yaml` (`generateValue`) | **yes** |
| `ADMIN_CODE_SECRET` | the site's value: the worker here makes the admin sign-in code and stores its HMAC, the site checks it | `render.yaml` (`fromService` → the site's `ADMIN_CODE_SECRET`) | **yes** |
| `TELEGRAM_BOT_TOKEN` | token of the **staging** bot from BotFather (never the development bot) | Render dashboard | **yes** |
| `TELEGRAM_WEBHOOK_SECRET` | random; Telegram sends it with every update, the bot checks it | Render dashboard | **yes** |
| `TELEGRAM_BOT_USERNAME` | `MasterComStagingBot` | `render.yaml` | no |
| `TELEGRAM_WEBHOOK_URL` | `https://master-com-bot-staging.onrender.com/telegram/webhook` (the bot registers it on every start) | `render.yaml` | no |
| `SITE_URL` | `https://master-com-staging.onrender.com` | `render.yaml` | no |
| `RUN_WORKER` | `1`: the job worker runs in a thread of this service (see "Background jobs") | `render.yaml` | no |
| `SENTRY_DSN` | Sentry DSN, the same project as the site; events are tagged `component=bot` | Render dashboard | **yes** (keep private) |

Render does not create new `sync: false` variables from `render.yaml` on an existing service, and a Blueprint change may not reach an existing service at all: after a PR that adds variables, check Environment by hand.

### Background jobs (worker)

Notifications and the request timers (C4 reminder and auto-close, C5 "is the job done?" and close; spec 2026-11-26 D6, D7) run in the worker: `python -m app.worker`, plain sync code that claims jobs from the `jobs` table with `FOR UPDATE SKIP LOCKED`.

- **Staging:** Render's free plan has no background workers, so the worker runs as a **daemon thread inside the bot service** (`RUN_WORKER=1` on `master-com-bot-staging` only). That service already holds `TELEGRAM_BOT_TOKEN` (R-021: the site never gets it) and already reaches the database. A loop that crashes is logged (type and stack frames only; Sentry gets it as an `ERROR` from the bot service) and restarted after 30 seconds; the bot keeps answering whatever the worker does. On shutdown the thread stops after the job in progress (at most 10 seconds; a job cut off is retried after 10 minutes).
- **Wake-up ping:** after a commit that queued a job, the site sends `GET WORKER_WAKE_URL` (the bot's `/health`) from a background thread: no body, no cookies, no ids, 1 second timeout, failures ignored, at most one ping in flight. Every `GET /health` on the bot makes the worker poll at once (never more than once a second); otherwise it polls every 5 seconds. Render's own health checks hit `/health` too, so while the bot is awake the worker may poll up to once a second, not only every 5 seconds (each poll is one small query).
- **While the bot service sleeps** (15 minutes without traffic), jobs and timers wait. The site's ping wakes it (about a minute), and so does any Telegram update. Timers (C4/C5) run only while it is awake; on staging that is acceptable: the rules count days from stored timestamps, so a late run closes nothing early (a request already past 30 days is closed without the late reminder). While the bot is awake the worker queries the database every 5 seconds, so Neon's compute does not suspend then; it counts against Neon's 100 compute hours only while the bot service is awake.
- **Production (VPS) and locally:** the worker is its own process (compose service `worker` in `compose.prod.yml`; locally `docker compose --profile worker up` or `uv run python -m app.worker`); `RUN_WORKER` and `WORKER_WAKE_URL` stay empty (compose.prod.yml forces them empty).
- **Check it works:** create a request on staging, then in the Neon SQL Editor `SELECT kind, attempts, done_at, failed_at, last_error FROM jobs ORDER BY id DESC LIMIT 10;` shows the `new_request` job with `done_at` set within seconds (or about a minute when the bot was asleep). The bot service log shows `worker started` after each deploy.

The blocklist key is `BLOCKLIST_SECRET` (week 10); the email provider is configured by the `SMTP_*` settings (week 12, production only; staging keeps the log sender).

Changing a variable restarts the service. Sessions do not depend on `SECRET_KEY`: they are random IDs stored hashed in Postgres (R-011, R-019), so changing it signs nobody out. Keep it stable anyway, because later features may key hashes with it (for example the re-import blocklist, R-018). To sign everyone out, delete the rows in `auth_sessions`.

## Production (VPS)

Built in week 12 (spec `docs/superpowers/specs/2026-12-03-week-12-audit-prod-backups-launch-design.md`, decisions R-031). How to set it up and run it, step by step: `docs/LAUNCH.md` (Russian). This section describes what is built.

### Layout

One Hetzner Cloud VPS (CX22, Germany, Ubuntu 24.04, IPv4 + IPv6), Docker 27 or later, the repository checked out in `~/ustoiman` of the user `ustoiman`. `compose.prod.yml` (project name `ustoiman`) runs:

| Service | Image | Role |
|---|---|---|
| `caddy` | `caddy:2.10.2-alpine` | the only service with published ports (80, 443, 443/udp). Automatic HTTPS for `{$SITE_DOMAIN}`, HSTS, zstd/gzip, timeouts (`read_header 10s`, `read_body 5m`, `idle 2m`), body caps (1 MB everywhere except the upload paths `/master/*`, `/requests/*`, `/admin/imports*`, which get 110 MB; the app's per-route caps are the exact limits), a year's cache for `/static/*?v=`. `/telegram/webhook` goes to `bot:8000`, everything else to `web:8000`. No access log, no `trusted_proxies` |
| `web` | `ustoiman-app:latest`, built on the VPS with `APP_COMMIT` | the site (uvicorn, `--no-access-log`, keep-alive 65 s, `--limit-concurrency 200`); `RUN_MIGRATIONS=0`, `RUN_SEED=0` |
| `bot` | same image | `python -m app.bot`, webhook `https://$SITE_DOMAIN/telegram/webhook`, registered on every start |
| `worker` | same image | `python -m app.worker`; no healthcheck, `stop_grace_period: 30s` |
| `db` | `postgres:16-alpine` | volume `db-data`; gets only the three `POSTGRES_*` variables; no published port |
| `backup` | `ustoiman-backup:latest` (`deploy/backup/Dockerfile`: `postgres:16-bookworm` + `age` + `python3-boto3`) | `deploy/backup-loop.sh`: one backup every night at 03:00 Asia/Dushanbe (22:00 UTC); also the pre-deploy backup |

- Every service: `restart: unless-stopped`; Docker's `local` log driver, `max-size 10m`, `max-file 5` (at most 50 MB per container, on the VPS disk). With the access logs off they hold app messages only (R-031 softens BRIEF §7 here).
- Volumes: `db-data`, `caddy-data` (certificates), `caddy-config`.
- One network `internal` with fixed subnets `172.30.0.0/24` and `fd00:30::/64` and `enable_ipv6: true`, so IPv6 visitors reach Caddy with their own address (Docker 27+ has ip6tables on by default).

### Domain and settings

- `SITE_DOMAIN` in `.env.prod` is the only place the domain is written. compose builds from it `SITE_URL=https://$SITE_DOMAIN`, `ALLOWED_HOSTS=["$SITE_DOMAIN"]`, the Caddy site address and the bot's webhook URL. The media address is `R2_PUBLIC_URL` (`https://media.ustoiman.tj`), which also feeds the CSP `img-src`.
- `.env.prod` (on the VPS only, mode 600; template `.env.prod.example`) is read by `web`, `bot` and `worker` as `env_file`. compose adds `APP_ENV=production`, `DATABASE_URL` (built from the `POSTGRES_*` values), `CLIENT_IP_HEADER=""`, empty `RUN_WORKER` and `WORKER_WAKE_URL`.
- Least privilege (R-021): `web` gets empty `TELEGRAM_BOT_TOKEN` and `TELEGRAM_WEBHOOK_SECRET`; `bot` and `worker` get empty `BLOCKLIST_SECRET`, `ADMIN_ENTRY_KEY` and `GOOGLE_CLIENT_SECRET` with `UPLOADS_ENABLED=false`; `bot` also gets empty `R2_*`, `ADMIN_CODE_SECRET`, `SMTP_HOST`, `SMTP_USER` and `SMTP_PASSWORD`. The worker keeps `R2_*`: its jobs delete photo files (purged portfolio photos, hidden chat photos). `web`, `bot` and `worker` all get empty `BACKUP_*`, `AGE_RECIPIENT` and `POSTGRES_PASSWORD` (the backup token can delete backups; the database password is already in `DATABASE_URL`). `backup` gets only the PG login, `AGE_RECIPIENT` and `BACKUP_*`, never `.env.prod`.
- `BACKUP_*` and `AGE_RECIPIENT` are interpolated with `${VAR:?}`: every compose command, `deploy.sh` included, refuses to run until backups are configured.
- `deploy/env.sh new` creates `.env.prod` with fresh secrets, `check` finds empty or wrong values (names only), `live` tries the mail, Telegram and R2 accounts (`deploy/check_live.py`, in the backup image). `POSTGRES_PASSWORD` must be letters and digits (it goes into a URL).
- The server itself is set up by `deploy/server-setup.sh` (LAUNCH.md 7.2).

### Client IP and proxies

- Visitors connect straight to Caddy: the Cloudflare records for the site are **DNS only** (grey cloud), as R-019 requires.
- Caddy has no `trusted_proxies`, so it replaces any `X-Forwarded-For` from the internet with the real address. `web` trusts the header only from the internal network: `FORWARDED_ALLOW_IPS=172.30.0.0/24,fd00:30::/64` (a test keeps it equal to the network's subnets). The scheme comes through as https, so the Google `redirect_uri` is https.
- `CLIENT_IP_HEADER` stays empty. Production refuses to start with it set unless `TRUST_CLIENT_IP_HEADER=1` (only for a proxy that overwrites the header).
- Live checks after the first deploy (LAUNCH.md 10.3): 31 requests to `/auth/google/start` with forged `X-Forwarded-For` values get a 429; an IPv6 visitor's address shows in `netstat` inside the `caddy` container.

### Bans, limits and ports (R-033)

- `app/core/guard.py` runs before everything else: a 403 page with "Продолжить" for a browser without a mark on a banned address (the signed `mc_known` cookie, R-033 #3), a plain 403 for a browser that was banned itself, a site ban after 3 requests in 10 minutes for other software's pages, 429 above 600 requests (120 searches) a minute per address. The bans are in `ip_bans` and read again every 10 s. It also runs on staging, with the address from `CLIENT_IP_HEADER`.
- 20 wrong passwords in an hour close only the site's password sign-in for the address (a browser whose last sign-in was to that account still can); 5 in the admin panel close that sign-in too. A browser that opened the secret admin address passes a site ban. These bans last 1 h, 24 h, 7 days; a ban from the whole site always 1 h.
- Lift one: `python -m app.cli bans lift --ip <address>` (staging: with `uv run --env-file .env.staging`); `bans count` shows how many are active. A ban of one browser cannot be lifted by address: it ends within the hour, or at once when its cookies are cleared.
- The guard ignores private addresses. If the site ever sees only its proxy (a wrong `FORWARDED_ALLOW_IPS`), nobody is banned, and the checks in LAUNCH.md 10.3 (items 9 and 10) show it.
- Ports: `deploy/check-ports.sh server` on the VPS, `check-ports.sh outside <host>` from another computer. Postgres, the site, the bot and the worker publish nothing.

### Startup checks (`APP_ENV=production`)

Every process (`Settings` validation) refuses to start when: `SITE_URL` is not https or is local; `SECRET_KEY` is shorter than 32 bytes or the example value; `ALLOWED_HOSTS` is empty, has `*` or lacks the `SITE_URL` host; `CLIENT_IP_HEADER` is set without the opt-in; uploads are on without all five `R2_*`; `SMTP_HOST` is set without `EMAIL_FROM`. In any environment, `APP_ENV=development` (also the default) with a public https `SITE_URL` is refused, so a production `.env` without `APP_ENV` fails closed (a dev server behind an https tunnel needs `APP_ENV=staging`).

Per service (`Settings.startup_problem(service)`): `web` needs `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`, `ADMIN_CODE_SECRET`, `ADMIN_ENTRY_KEY`, `BLOCKLIST_SECRET` and all five `R2_*` (even with uploads off: it deletes photo files); `worker` needs the SMTP four, `ADMIN_CODE_SECRET` and all five `R2_*` (its jobs delete photo files); `bot` needs nothing extra (with `RUN_WORKER=1` what the worker needs). The message names the variables, never the values.

### Email

`SmtpEmailSender` (standard library `smtplib`, STARTTLS required or implicit TLS, 10 s timeout) whenever `SMTP_HOST` is set, in any environment. It sends only to plain ASCII addresses (`mailbox_address`); registration, resend and forgot-password check the same rule, so a Cyrillic address is refused on the form with a message instead of an email that never goes out. Provider: Brevo (`smtp-relay.brevo.com:587`, starttls), domain `ustoiman.tj` authenticated with SPF, DKIM and DMARC in Cloudflare DNS; `EMAIL_FROM=UstoiMan <no-reply@ustoiman.tj>`, optional `EMAIL_REPLY_TO`. Page emails (sign-up, confirmation, reset) go out after the response (`BackgroundTasks`), so a slow SMTP server never delays a page and the timing never tells whether an account exists; notification emails go through worker jobs. Errors are logged by type only. Without `SMTP_HOST`, staging and development log the email instead.

### Deploy (`deploy/deploy.sh`)

Built on the VPS from git, no registry. In order: `set -euo pipefail` → `git pull --ff-only` → `docker compose build --pull` with `APP_COMMIT=$(git rev-parse --short HEAD)` → backup (`run --rm --no-deps backup backup.sh`; when `db` is stopped but the `ustoiman_db-data` volume exists, `db` is started first; skipped only when that volume does not exist, i.e. the first deploy) → `caddy validate` → one-off `alembic upgrade head`, `python -m app.seed`, `python -m app.cli search rebuild` on the new image → `up -d --remove-orphans` (Caddy is recreated when its Caddyfile changed) → up to 60 s of `/health/ready` inside `web` → `/health` of the bot (it answers only after Telegram accepted the webhook), then 20 s in which `bot` and `worker` run without a restart (their start times are compared). A version that passes is noted in `.git/ustoiman-last-good`, and a failed deploy names it as the way back. A failure before the switch restarts nothing: the old containers keep serving. The Caddy and Postgres images are not pulled by the script (LAUNCH.md 13.3). Rollback: LAUNCH.md 13.4 (revert the PR and deploy, but never a PR with a migration: the revert deletes the migration file, the database keeps its number and `alembic upgrade head` fails; such a change needs a forward fix; in a hurry, `deploy.sh --commit <version>`, which runs no migrations and refuses when newer ones exist, unless `--allow-newer-schema`).

### Backups and restore

- `deploy/backup.sh`: `pg_dump -Fc | age -r $AGE_RECIPIENT` (plain dump never on disk), upload to `s3://$BACKUP_BUCKET/db/ustoiman-YYYYMMDD-HHMMSS.dump.age` (UTC), size check, then prune backups older than 14 days by the date in the key, never the newest, never keys of another shape.
- Bucket: R2, EU jurisdiction, endpoint `https://<account id>.eu.r2.cloudflarestorage.com`, token "Object Read & Write" on that bucket only (R2 has no write-only token; pruning needs list and delete). Postgres only; photos rely on R2's durability (R-031, `docs/SECURITY_AUDIT.md` residual risks).
- The private age key exists only on the owner's machine. `deploy/restore.sh [--force] <key|latest> <target-db-url>` runs there in the backup image, reads the key from `AGE_IDENTITY_FILE`, refuses a non-empty target without `--force`, checks the decrypted file with `pg_restore --list` and restores in one transaction.
- Health (`deploy/backup-health.sh`): the `backup` container is `unhealthy` after a failed night, or when the last good backup is more than 26 hours old (a missed or hung night), until the next good one; checked every 5 s in the first minute after start, then every 5 minutes. With `BACKUP_PING_URL` set, `deploy/backup/ping.py` tells a monitoring service (healthchecks.io style) about every night, and that service alerts the owner (R-032).
- Tested locally against MinIO (LAUNCH.md section 15). The owner's restore test on real R2 after the first production backup is mandatory (LAUNCH.md section 12).

### Production secrets

| Name | Where | Rotate |
|---|---|---|
| `POSTGRES_PASSWORD` | `.env.prod` | `ALTER ROLE` in `db`, then `.env.prod`, then `deploy.sh` |
| `SECRET_KEY`, `ADMIN_CODE_SECRET` | `.env.prod` | new value, `deploy.sh` |
| `ADMIN_ENTRY_KEY` | `.env.prod` | new value, `deploy.sh`: the old address and every browser that opened it stop working |
| `BLOCKLIST_SECRET` | `.env.prod` | **never** (see "CSV import") |
| `GOOGLE_CLIENT_SECRET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `SMTP_PASSWORD` (Brevo SMTP key), `R2_*`, `BACKUP_*`, `SENTRY_DSN` | `.env.prod` | at the provider, then `.env.prod`, then `deploy.sh` |
| age private key | owner's machine only (two offline copies) | a new key pair only encrypts new backups; keep the old key until its backups are pruned (14 days) |

A full copy of `.env.prod` lives in the owner's password manager.

## Sentry (error monitoring)

- Organisation `ustoiman`, **EU region** (data stays in Sentry's EU data centre), free plan (PRODUCT_RULES A3, R-024). Set up by the owner 2026-11-23.
- On only when `SENTRY_DSN` is set; both services use it, told apart by the `component` tag (`web` or `bot`) and `server_name`. `environment` is `APP_ENV`, `release` is `RENDER_GIT_COMMIT` (or `SENTRY_RELEASE`). On the VPS neither is set, so production events have no release yet (followup: fall back to `APP_COMMIT`). Use a separate Sentry project (DSN) for production.
- **What is sent:** unhandled exceptions (type, stack trace with source lines, a redacted message), `ERROR` log lines as events, the last 30 `INFO`+ log lines as breadcrumbs (redacted), SQL statement breadcrumbs (the statement text only, never the bound values), outgoing HTTP request breadcrumbs (URL without the query string, token-like path parts redacted), the request method and URL path, runtime and OS versions.
- **What is never sent** (removed in `app/core/monitoring.py` before anything leaves the process): request bodies, cookies, headers and query strings; user IDs, emails and IP addresses; access-log lines (`uvicorn.access`, `aiohttp.access` are not recorded at all); local variables; `extra` and other contexts; SQL bound values (the engine runs with `hide_parameters=True`, and `[parameters: ...]` and psycopg `DETAIL:` lines are cut from messages); outgoing `sentry-trace`/`baggage` headers (`trace_propagation_targets=[]`); in messages: query strings, IPv4/IPv6 addresses, email addresses, phone numbers, 32+ character tokens and the value of every secret setting (`SECRET_KEY`, `ADMIN_CODE_SECRET`, bot token, webhook secret, R2 keys, Google secret, the DSN, the database password) inside messages; the sign-in token in `/auth/telegram/...`; botocore and urllib3 breadcrumbs. No performance tracing or profiling.
- **Not reported:** expected answers (404 and other 4xx, CSRF failures, rate limits).
- **Rotating the DSN:** Sentry → Settings → Projects → the project → Client Keys (DSN) → Generate New Key, paste the new DSN into `SENTRY_DSN` on both services, then disable and delete the old key. A leaked DSN only lets someone send events into the project; it gives no read access.

## Neon (database)

- Project: `master-com-staging`, region AWS Europe Central 1 (Frankfurt), the same city as the Render service.
- Only the Postgres service is enabled. Neon object storage, functions, AI gateway, realtime and Neon Auth are **not used** (images go to R2, sign-in is our own, R-011).
- Database `neondb`, default role. The app uses the **direct** (not pooled) connection string with `sslmode=require`; the app converts `postgresql://` to the psycopg 3 driver itself.
- **Free-plan limits** (checked 2026-10-22, [neon.com/pricing](https://neon.com/pricing)):
  - 1 GB storage per project; writes are blocked above it;
  - 100 compute hours per project per month; compute suspends after 5 minutes idle (first query then takes a moment);
  - 5 GB outbound transfer per month;
  - restore window 6 hours, one manual snapshot, no scheduled backups.
- Staging data is disposable. Do not put real users' data on staging.

### Useful checks in the Neon SQL Editor

```sql
SELECT count(*) FROM categories;            -- 12 directions
SELECT version_num FROM alembic_version;    -- current migration
SELECT pg_size_pretty(pg_database_size(current_database()));  -- stay well under 1 GB
```

## Local development

- `cp .env.example .env`, set `SECRET_KEY` (48+ random characters), then `docker compose up --build`.
- Postgres from compose listens on `127.0.0.1:5432` only. Never point local `.env` at the Neon database.
- Telegram bot locally: the **development** bot's token and username in `.env`, `TELEGRAM_WEBHOOK_URL` empty, then `docker compose --profile bot up --build` (see README, "Telegram bot"). Never put the staging bot's token in `.env`.

## Secrets policy

- Secrets never go into git, chats, issues, PR descriptions or logs.
- Staging secrets: Render dashboard only. Local secrets: `.env` (gitignored).
- If a secret leaks: rotate it at the source (Neon: reset the role password; Render: regenerate `SECRET_KEY`, or `ADMIN_CODE_SECRET` on the site service and redeploy both services, since the bot copies it; never `BLOCKLIST_SECRET`, see "CSV import"; to end all sessions, `DELETE FROM auth_sessions;` in the Neon SQL Editor; Google: regenerate in the Google console; Telegram bot: BotFather → `/mybots` → the bot → API Token → Revoke, paste the new token into the bot service only; webhook secret: generate a new one in Render; R2: Cloudflare → R2 → Manage API tokens → roll or delete the token, paste the new pair into the site service only; Sentry DSN: see "Sentry"), update Render, redeploy.

## When something breaks

| Symptom | Likely cause | Fix |
|---|---|---|
| First page load takes ~1 minute | the free service was asleep | normal on staging |
| Deploy fails at `alembic upgrade head` | migration error or Neon unreachable | read Render logs; fix in a PR; Neon status page |
| `/health/ready` returns 503 | database down, wrong `DATABASE_URL`, or Neon over its limits | check Neon dashboard (compute hours, storage) and the variable |
| Free services suspended | 5 GB traffic or build minutes used up | wait for the next month or add a card; review what is serving traffic |
| `400 Invalid host header` | a new domain is not in allowed hosts | add it to `ALLOWED_HOSTS` |
| No Telegram button on `/signin` | `TELEGRAM_BOT_USERNAME` missing on the site service | add it in Render → Environment |
| The bot does not answer | bot service asleep (first reply takes ~1 minute), wrong token or webhook secret, or `TELEGRAM_WEBHOOK_URL` does not match the service address | read the bot service Logs; check the variables |
| Bot logs `refusing polling` | `TELEGRAM_WEBHOOK_URL` unset on staging | set it (see the table above) |
| No notifications; jobs stay without `done_at` | `RUN_WORKER` missing on the bot service, bot service asleep, or `TELEGRAM_BOT_TOKEN` wrong (jobs then show `last_error`) | check the bot service Environment and Logs (`worker started`, `worker loop crashed`) |
| Notifications arrive only after minutes | `WORKER_WAKE_URL` missing on the site service, or the bot service was asleep | add it (see the site table) |
| Notifications failed for good (`failed_at` set, `last_error` `TelegramNotConfigured` or `TelegramUnavailable`) after a wrong token or a Telegram outage | the job used up its 5 attempts | fix the cause first, then re-queue them (below) |

Re-queuing notifications that failed for good, once the token or Telegram problem is fixed (Neon SQL Editor). It only touches the last day's `notify` jobs that failed for those two reasons:

```sql
UPDATE jobs SET failed_at = NULL, attempts = 0, run_at = now(), locked_at = NULL, locked_by = NULL
WHERE kind = 'notify' AND last_error IN ('TelegramNotConfigured','TelegramUnavailable') AND failed_at > now() - interval '1 day';
```

This is safe: `handle_notify` re-checks everything before sending (the request is still live, the recipient is still active and reachable, the setting is still on), so a re-queued message about something that changed meanwhile is skipped, not sent.
