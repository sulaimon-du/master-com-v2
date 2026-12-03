# UstoiMan security audit before launch (week 12)

## Scope and method
- **When:** 2026-12-03, on branch `week-12-audit` at `234e755` (equal to `main` then).
- **Who:** three independent auditors, each read-only (code reading, grep, git read commands; no tests run, no files changed). Each wrote its own report; a coordinator merged them into one triage.
  - **Audit 1:** authentication, sessions, configuration.
  - **Audit 2:** access control and data exposure (every id-bearing route, contacts, uploads, responses, business logic, mass assignment).
  - **Audit 3:** injection, client side, abuse resistance, import, jobs and the bot.
- **Rules checked:** CLAUDE.md security rules, BRIEF §7 and §9, R-011, R-015, R-016, R-019, R-021, R-025, R-026 and R-029.
- **Dependencies:** `uv run pip-audit`, run by audit 1 and again after the fixes (see the end).
- **Fixes:** made test first ("someone else tries" or abuse test, then the code), in two pull requests.
  - **PR A** (`week-12-audit`): Task 1a in commit `537e0b4`; Task 1b in commit `06166d2` (this report's companion).
  - **PR B** (`week-12-launch`): email provider, proxy and uvicorn settings, absolute links from `SITE_URL`, the `APP_ENV` guard.

Status words below:
- **Fixed (commit):** changed and covered by tests.
- **Accepted (reason):** kept as it is on purpose.
- **Deferred:** listed in `followups-week-12`, not needed before launch.
- **In PR B:** fixed in the launch PR (Tasks 2 and 3), not in this branch.

Severity counts: Critical 1, Important 11, Minor 23 (35 findings; four pairs are the same issue seen by two auditors: audit 2 I2 and audit 3 I1, audit 2 I3 and audit 3 I4, audit 1 I2 and audit 3 M4, audit 1 M2 and audit 3 M2).

## Findings

### Audit 1: authentication, sessions, configuration

| # | Finding | Status |
|---|---|---|
| C1 | Production sends no email, so confirmation and password reset cannot work | **In PR B** (Task 2: SMTP provider; production refuses to start without it) |
| I1 | Production proxy config missing; the image default puts every visitor on one IP, and `admin unlock` cannot clear the admin IP counter | Proxy part **In PR B** (Task 3: fixed compose subnet in `FORWARDED_ALLOW_IPS`, `X-Forwarded-Proto`). Unlock part **Fixed (`06166d2`)**: `admin unlock <email> --ip <address>` also clears `admin_signin_ip` and `admin_code_ip`, keyed with `rate_limit.ip_key` (IPv6 /64) |
| I2 | Telegram linking can be phished: the victim's Telegram and verified phone land on the attacker's account | **Fixed (`06166d2`)**, see "Telegram link" below |
| I3 | `APP_ENV` defaults to `development`, which fails open | **In PR B** (Task 2: refuse `development` with a public https `SITE_URL`) |
| M1 | One-time tokens and IPs in access logs written to disk | **In PR B** (Task 3: access log off or query strings stripped; Docker log rotation) |
| M2 | Email links built from the Host header; `ALLOWED_HOSTS` not checked in production | **In PR B** (Task 2: links and Google `redirect_uri` from `SITE_URL`) |
| M3 | `CLIENT_IP_HEADER` has no production guard | **In PR B** (Task 3: production refuses it unless explicitly allowed) |
| M4 | A Telegram sign-in link can be forwarded (one-click login CSRF) | **Accepted**: the victim must press "Sign in" on a page that names the account ("Sign in as <name>?"), and lands in an account that is not theirs, with no data of theirs in it. The fix (a nonce cookie bound to the browser that started) breaks the common case where Telegram opens the link in its in-app browser. Residual risk below |
| M5 | Some privilege changes do not rotate the session | Partly **Fixed (`06166d2`)**: Telegram linking now finishes on the site and rotates the session. Phone verification in the bot and admin claim approval: **Deferred** (low risk: `__Host-` cookies plus rotation at sign-in already stop fixation) |
| M6 | The admin's first factor can be guessed through two counters (site and admin sign-in) | **Deferred** (the bot code is still needed) |
| M7 | Argon2 memory under concurrent load; no rehash | **Deferred** |
| M8 | The staging email log holds personal data and live tokens | **Deferred** (goes away when the provider from C1 is on; staging only, R-019) |
| M9 | The CSRF route test covers POST only | **Fixed (`06166d2`)**: the walk checks every route whose methods include anything beyond GET, HEAD and OPTIONS, with a self-test on PUT, PATCH and DELETE |

### Audit 2: access control and data exposure
No IDOR and no missing ownership check was found: every id-bearing route resolves the id through the signed-in user, and foreign ids return 404 (the audit's route matrix lists the tests).

| # | Finding | Status |
|---|---|---|
| I1 | One client account can post unlimited reviews of a master (farming and sabotage) | **Fixed (`537e0b4`)**: only the newest visible review per (author, master) counts toward the rating (R-031); migration 0015 recounts |
| I2 | No limit on creating requests (notification exhaustion, feed flood) | **Fixed (`537e0b4`)**: 5 per client and 10 per IP a day, at most 10 open requests; refusals queue nothing |
| I3 | Deleted portfolio photos never purged; every image cached a year | **Fixed (`537e0b4`)**: purge after 30 days, files deleted after commit; chat and request photos cached 1 day; an admin hide deletes the chat photo files |
| M1 | Chat and request photos sit in the public bucket and stay reachable after access ends | **Deferred** (private bucket with signed URLs). Accepted for launch by R-026 #6 and R-029 #4; residual risk below |
| M2 | A chosen master whose profile is hidden still sees the client's name and phone | **Fixed (`537e0b4`)** |
| M3 | The respond POST tells request status (409) where GET says 404 | **Deferred** (only requests in the master's own specialty and area) |
| M4 | Any user (or guest, by "Remove my data") can hide unclaimed profiles at once | **Fixed (`537e0b4`)**: site-wide cap of 20 automatic hides a day plus IPv6 /64 keys; over the cap requests wait for an admin and the admins get an alert. A verified phone for `wrong_number` was not adopted |
| M5 | Unlimited source-phone reveals on imported profiles | **Fixed (`537e0b4`)**: 30 a day per account |
| M6 | Account deletion keeps free text (request descriptions, complaint text) | **Deferred**; residual risk below |
| M7 | A hidden imported profile's existence shows through remove-my-data and claim pages | **Accepted**: deliberate, the person keeps the right to ask for removal; only the slug leaks |

### Audit 3: injection, client side, abuse, import, jobs, bot

| # | Finding | Status |
|---|---|---|
| I1 | Request creation has no limit | **Fixed (`537e0b4`)**, same as audit 2 I2 |
| I2 | Anonymous clients can send 40–100 MB multipart bodies, spooled to disk before sign-in or CSRF | **Fixed (`06166d2`)**: a body over 64 KB is accepted only with a live session cookie (the admin cookie for the CSV import); anything else gets 413 before the body is read. The 10 MB photo and the 10-photo portfolio form still fit |
| I3 | Image decoding can take about 0.5 GB per image, with no concurrency limit | **Fixed (`06166d2`)**: at most two images decode at once per process, `MAX_PIXELS` 24 MP, JPEG decoded at the smallest DCT scale that still gives the output size, EXIF turn in place, no RGB copy of RGB data, the thumbnail made from the 1600 px image |
| I4 | Soft-deleted portfolio photos never purged; unbounded storage | **Fixed (`537e0b4`)**, same as audit 2 I3. Storage per master is now bounded by 30 days of churn; no separate cap on delete-and-upload cycles |
| I5 | A guest can hide every imported profile; IP limits do not hold against IPv6 | **Fixed (`537e0b4`)**: IPv6 counted per /64 for every IP limiter, plus the auto-hide cap |
| M1 | URL canonicalisation lets a removed person be re-imported via a variant link | **Fixed (`537e0b4`)**: more tracking parameters and host aliases |
| M2 | Email links built from Host and scheme instead of `SITE_URL` | **In PR B** (Task 2), same as audit 1 M2 |
| M3 | The jobs table only grows; no chat message limits | **Deferred** (purge of done notification jobs and per-user chat limits) |
| M4 | The bot's link flow can be phished | **Fixed (`06166d2`)**, same as audit 1 I2 |
| M5 | No production HTTP hardening (uvicorn keep-alive and concurrency, Caddy timeouts and body limits) | **In PR B** (Task 3) |
| M6 | The HTMX history cache keeps page snapshots (with the CSRF token) in localStorage | **Fixed (`06166d2`)**: `historyCacheSize: 0` and `refreshOnHistoryMiss: true` on the site and the admin panel |
| M7 | Search and the bot's text replies have no limits | **Deferred** (bounded queries; bot help flood only delays notices) |

## Telegram link (audit 1 I2, audit 3 M4)
Before: the site gave a `t.me/<bot>?start=link_<token>` URL, and the bot's "Yes" linked the account. A forwarded URL linked the victim's Telegram (and then their verified phone) to the attacker's account.

Now:
1. "Link Telegram" on the account page works as before and makes a `tg_link` token (30 minutes).
2. The bot shows the masked account and warns: tap "Yes" only if you pressed "Link Telegram" on the site yourself.
3. "Yes" links nothing. It stores a one-time confirmation in `telegram_link_confirms` (hashed, 10 minutes and never longer than the link token, bound to that Telegram user and that link token) and replies with a button to `/account/telegram/confirm?t=<token>`. A new "Yes" burns the previous confirmation.
4. The site's GET shows "Link Telegram @name to this account?" and the signed-in account. A guest is sent to sign-in first; another account gets a 403 page with no form.
5. The CSRF POST links only when the signed-in account owns the original link token. Any POST with a live confirmation uses it up, so a confirmation opened in the wrong account is gone. The session is rotated after linking.
6. Only then is the phone asked for, as its own step: the linked page sends the user to `t.me/<bot>?start=phone`.

The site still never calls Telegram and never holds the bot token (R-021). Tests: the victim scenario (attacker's token, victim's session: nothing linked, the phone step refused, the confirmation burned), the happy path, an expired confirmation, an expired link token, a replay, a missing or forged CSRF token, a guest, and a Telegram taken between the bot and the site.

## Residual risks
- **Photo durability in R2.** Photos exist only in the R2 bucket. The nightly backups cover the database, not the bucket, so a deleted bucket or a bad delete loses them. Followup: bucket versioning, or a periodic copy.
- **Public bucket for chat and request photos (R-026 #6, audit 2 M1).** They are reachable by anyone who has the unguessable URL, also after access ends, and edge caches keep them up to a day after deletion. Accepted for launch; a private bucket with signed URLs is a followup.
- **Telegram sign-in link forwarding (audit 1 M4).** Someone who forwards their own sign-in link signs the receiver in to their account. Accepted, see M4.
- **Telegram link, second step.** A victim who taps "Yes" *and* then forwards the bot's site link to the attacker can still have their Telegram linked to the attacker's account. That needs two deliberate steps, against the bot's warning and the site page that names the account.
- **Body cap check.** The large body cap needs a live session, so an anonymous script gets 413. A signed-in account can still send up to 100 MB per request; Caddy's body limits and per-IP limits (PR B) are the next line.
- **Respond probing (audit 2 M3)**: a matching master can learn whether a request in their own feed scope is closed or paused.
- **Free text after account deletion (audit 2 M6)**: request descriptions and complaint text stay in the database and the backups.
- **Jobs table growth (audit 3 M3)**: notification jobs are kept forever; a followup purges done jobs older than their dedupe window.
- **Admin first factor (audit 1 M6)** and **Argon2 under load (audit 1 M7)**: followups.

## pip-audit
`uv run pip-audit` on 2026-12-03 after the fixes: **No known vulnerabilities found.** (Audit 1 got the same result before the fixes.)
