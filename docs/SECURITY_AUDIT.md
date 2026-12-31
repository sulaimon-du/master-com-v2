# UstoiMan security audit before launch (week 12)

## Scope and method
- **When:** 2026-12-03, on branch `week-12-audit` at `234e755` (equal to `main` then).
- **Who:** three independent auditors, each read-only (code reading, grep, git read commands; no tests run, no files changed). Each wrote its own report; a coordinator merged them into one triage.
  - **Audit 1:** authentication, sessions, configuration.
  - **Audit 2:** access control and data exposure (every id-bearing route, contacts, uploads, responses, business logic, mass assignment).
  - **Audit 3:** injection, client side, abuse resistance, import, jobs and the bot.
- **Rules checked:** CLAUDE.md security rules, BRIEF §7 and §9, R-011, R-015, R-016, R-019, R-021, R-025, R-026 and R-029.
- **Dependencies:** `uv run pip-audit`, run by audit 1 and again after the fixes (see the end).
- **Fixes:** made test first ("someone else tries" or abuse test, then the code), except A6: the `ip_key` (IPv6 /64) and auto-hide cap tests were written right after the code, and the fix wave's tests were written alongside its code. Two pull requests:
  - **PR A** (`week-12-audit`): Task 1a in commit `537e0b4`; Task 1b in commit `06166d2`; the review fixes ("fix wave": the Telegram link by code, and minor items) in the commit `fix(security): Telegram link by code; review fixes`.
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
| I2 | Telegram linking can be phished: the victim's Telegram and verified phone land on the attacker's account | **Fixed (`06166d2`, reworked in the fix wave)**, see "Telegram link" below |
| I3 | `APP_ENV` defaults to `development`, which fails open | **In PR B** (Task 2: refuse `development` with a public https `SITE_URL`) |
| M1 | One-time tokens and IPs in access logs written to disk | **In PR B** (Task 3: access log off or query strings stripped; Docker log rotation) |
| M2 | Email links built from the Host header; `ALLOWED_HOSTS` not checked in production | **In PR B** (Task 2: links and Google `redirect_uri` from `SITE_URL`) |
| M3 | `CLIENT_IP_HEADER` has no production guard | **In PR B** (Task 3: production refuses it unless explicitly allowed) |
| M4 | A Telegram sign-in link can be forwarded (one-click login CSRF) | **Accepted**: the victim must press "Sign in" on a page that shows the Telegram first name ("Sign in as <first name>?"; that name is whatever the sender set in Telegram, so it proves nothing), and lands in an account that is not theirs, with no data of theirs in it. The fix (a nonce cookie bound to the browser that started) breaks the common case where Telegram opens the link in its in-app browser. Residual risk below |
| M5 | Some privilege changes do not rotate the session | Partly **Fixed (`06166d2`, fix wave)**: Telegram linking now finishes on the site (by the bot's code) and rotates the session. Phone verification in the bot and admin claim approval: **Deferred** (low risk: `__Host-` cookies plus rotation at sign-in already stop fixation) |
| M6 | The admin's first factor can be guessed through two counters (site and admin sign-in) | **Mitigated (R-033)**: in production the admin form is 404 without the secret address, and failures on it ban the address from both forms (failures on the site form close only that one). The two per-email counters remain; the bot code is still needed |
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
| I3 | Image decoding can take about 0.5 GB per image, with no concurrency limit | **Fixed (`06166d2`, fix wave)**: at most two images decode at once per process (an upload that gets no slot within 20 s answers "busy, try again", 503 for the avatar and chat photos), a cap of 24 MP for PNG and WebP and 50 MP for JPEG, JPEG decoded at the smallest DCT scale that still gives the output size, EXIF turn in place, no RGB copy of RGB data, the thumbnail made from the 1600 px image |
| I4 | Soft-deleted portfolio photos never purged; unbounded storage | **Fixed (`537e0b4`)**, same as audit 2 I3. Storage per master is now bounded by 30 days of churn; no separate cap on delete-and-upload cycles |
| I5 | A guest can hide every imported profile; IP limits do not hold against IPv6 | **Fixed (`537e0b4`)**: IPv6 counted per /64 for every IP limiter, plus the auto-hide cap |
| M1 | URL canonicalisation lets a removed person be re-imported via a variant link | **Fixed (`537e0b4`)**: more tracking parameters and host aliases |
| M2 | Email links built from Host and scheme instead of `SITE_URL` | **In PR B** (Task 2), same as audit 1 M2 |
| M3 | The jobs table only grows; no chat message limits | **Deferred** (purge of done notification jobs and per-user chat limits) |
| M4 | The bot's link flow can be phished | **Fixed (`06166d2`, fix wave)**, same as audit 1 I2 |
| M5 | No production HTTP hardening (uvicorn keep-alive and concurrency, Caddy timeouts and body limits) | **In PR B** (Task 3) |
| M6 | The HTMX history cache keeps page snapshots (with the CSRF token) in localStorage | **Fixed (`06166d2`)**: `historyCacheSize: 0` and `refreshOnHistoryMiss: true` on the site and the admin panel |
| M7 | Search and the bot's text replies have no limits | Site **Fixed (R-033)**: 120 searches and 600 requests a minute per address, scanners banned. The bot's text replies: **Deferred** (help flood only delays notices) |

## Telegram link (audit 1 I2, audit 3 M4)
Before: the site gave a `t.me/<bot>?start=link_<token>` URL, and the bot's "Yes" linked the account. A forwarded URL linked the victim's Telegram (and then their verified phone) to the attacker's account.

The first fix (`06166d2`) sent a site URL from the bot after "Yes". The PR A review (I1) found that Telegram opens such a URL in its in-app browser, which has no session: users landed on sign-in, chose "Sign in with Telegram" there and got a second account that took their Telegram ID. The fix wave replaced the URL with a code. Now:
1. "Link Telegram" (account page, claim page, master onboarding phone step) makes a `tg_link` token (30 minutes) and shows a page in the user's own signed-in browser: a button to `t.me/<bot>?start=link_<token>` and a form «Введите код из бота».
2. The bot shows the masked account and warns: tap "Yes" only if you pressed "Link Telegram" on the site yourself.
3. "Yes" links nothing. It stores a confirmation in `telegram_link_confirms` and sends an **8-digit code** to that Telegram chat: «Никому не сообщайте этот код. Введите его на сайте, где вы начали привязку. Если вы не начинали привязку — ничего не делайте.» The code is stored only as a SHA-256 over link token ID, Telegram ID and code; it lives 10 minutes and never longer than the link token. A new "Yes" burns the previous code (and sends a new one).
4. The site's CSRF POST (`/account/telegram/code`) links only when the signed-in session owns the link token **and** the code matches its live confirmation. The link token row is locked, so attempts are counted one at a time. Five wrong codes per link token burn the token (a new "Yes" does not reset the count); every attempt also counts against the client's IP key (30 per 15 minutes). Input that is not 8 digits is refused without counting.
5. On success the session is rotated and the user goes to `/account/telegram/linked`, which offers the phone step (`t.me/<bot>?start=phone`) and, for a master who started on the onboarding phone step, a "Continue" link back to `/master/onboarding/phone`.
6. Telegram sign-in creates no **new** account for a Telegram ID that has an unused confirmation whose link token is still live; it explains how to finish the link instead and leaves the sign-in link unused, so it opens the right account once the link is done.
7. The old `/account/telegram/confirm` page is removed.

Guessing: one wrong guess has odds of 1 in 10^8, so one "Yes" by a victim gives an attacker at most 5 in 10^8. The site still never calls Telegram and never holds the bot token (R-021). Tests: the victim scenario (attacker's link token, victim's "Yes": the attacker's session cannot finish, five wrong codes burn the token, the phone step refused), the happy path with the phone step afterwards, an expired code, a replayed code, a missing or forged CSRF token, a code for a different link token, another account's session, the IP limit, Telegram sign-in refused while a link is in progress, and a Telegram taken between the bot and the site.

## Residual risks
- **Photo durability in R2.** Photos exist only in the R2 bucket. The nightly backups cover the database, not the bucket, so a deleted bucket or a bad delete loses them. Followup: bucket versioning, or a periodic copy.
- **Public bucket for chat and request photos (R-026 #6, audit 2 M1).** They are reachable by anyone who has the unguessable URL, also after access ends, and edge caches keep them up to a day after deletion. Accepted for launch; a private bucket with signed URLs is a followup.
- **Telegram sign-in link forwarding (audit 1 M4).** Someone who forwards their own sign-in link signs the receiver in to their account. Accepted, see M4.
- **Telegram link, code read out.** A victim who taps "Yes" *and* then reads or forwards the bot's code to the attacker (for example, "support" asks for it) still has their Telegram linked to the attacker's account. That needs two deliberate steps against two warnings (the bot's "Yes" text and «Никому не сообщайте этот код»).
- **Telegram link, sign-in held back.** While someone's Telegram has a pending link (at most the 30 minutes of the link token), that Telegram cannot create a new account through Telegram sign-in. An attacker can cause this only by getting the victim to tap "Yes" on the attacker's link; the victim's existing account (if any) still signs in.
- **Telegram link, extra hop.** Linking is now site → bot → site (type the code) → bot (phone). Check on iOS and Android on staging that returning to the browser tab is clear.
- **Body cap check.** The large body cap needs a live session, so an anonymous script gets 413. A signed-in account can still send up to 100 MB per request; Caddy's body limits and per-IP limits (PR B) are the next line.
- **Respond probing (audit 2 M3)**: a matching master can learn whether a request in their own feed scope is closed or paused.
- **Free text after account deletion (audit 2 M6)**: request descriptions and complaint text stay in the database and the backups.
- **Jobs table growth (audit 3 M3)**: notification jobs are kept forever; a followup purges done jobs older than their dedupe window.
- **Bans and shared addresses (R-033).** People behind one mobile operator address share its bans: a scanner there makes them press "Продолжить" once, or nothing at all if they have signed in before; a password guesser closes the password sign-in there to browsers whose last sign-in was not to that account; the admin sign-in is banned by address alone. The owner's browser passes the site ban (R-033 #3); `bans lift` ends the ban for everyone.
- **Hashes of addresses.** `ip_bans` and `rate_limits` hold plain SHA-256 hashes. There are only about 4 billion IPv4 addresses, so whoever steals the database can work them out. A keyed hash is a followup.
- **Admin first factor (audit 1 M6)** and **Argon2 under load (audit 1 M7)**: followups.

## Decisions for R-031 (PR A)
R-031 is in `docs/DECISIONS.md`; code comments cite it. These are PR A's decisions for it, numbered 1–17. **The owner confirmed all of them on 2026-12-31.** R-031 lines 21–26 sum up the main ones.

**Task 1a (`537e0b4`)**
1. **Rating:** one review per (author, master) counts: the author's newest *visible* review (latest `created_at`, then `id`). Older reviews stay on the profile but no longer count; if the newest is hidden, the previous visible one counts. The header shows the counted numbers, the list shows every visible review, so the two can differ. No delay between choosing and completing. `completed_requests_count` still counts every completed request. Migration 0015 recounts.
2. **Request limits:** 5 a day per client and 10 a day per IP key (fixed 24 h windows from the first counted request); at most 10 `open` requests per client; only requests that pass every check count; 429 for the daily limits (with separate texts for the account and the address limit), 409 for the open cap. The open count is read under the per-client counter lock, so two creates at once cannot pass it.
3. **IP keys:** IPv6 counted per /64, IPv4-mapped IPv6 as IPv4, for every IP limiter.
4. **Automatic hides:** a site-wide cap of 20 a day, shared by "Remove my data" and `wrong_number` complaints; over the cap the case waits for an admin, plus one extra admin alert per day.
5. **Deleted portfolio photos:** row and files removed once more than 30 days old (the undo window). An undo locks the photo row, so a racing purge gives the undo a clean "not found" instead of an error.
6. **Cache lifetime:** chat and request photos 1 day; portfolio photos and avatars 1 year, immutable (new uploads only).
7. **Admin hides a chat photo message:** its files are deleted after the commit; unhiding brings the message back without photos.
8. **Hidden master profile:** the master loses the client's name and phone while hidden.
9. **Phone reveals:** 30 a day per account; every tap counts.
10. **URL canonicalisation:** the new tracking parameters and host aliases; no legacy-form re-check against the blocklist (pre-launch, no production entries).

**Task 1b (`06166d2`) and the fix wave** (the "R-032" proposals of Task 1b, updated)
11. **Telegram link finishes on the site, by code.** The bot's "Yes" sends an 8-digit code (10 minutes, hashed, bound to the link token and the Telegram ID) to that chat; the signed-in owner of the link token types it on the page where the link started (CSRF POST). Linking rotates the session. The phone is asked for afterwards (`?start=phone`). Amends R-021 D3 and D4.
12. **Wrong codes:** 5 wrong codes per link token burn it (a new "Yes" does not reset the count); 30 code attempts per IP key per 15 minutes. A code typed in another account's session is refused (403) and burns nothing. (Replaces 1b's "a POST from the wrong account burns the confirmation", which no longer applies.)
13. **No new account during a link:** Telegram sign-in does not create an account for a Telegram ID with a pending link; the sign-in link stays usable.
14. **Big upload bodies need a live session**, looked up in the middleware; the admin CSV upload needs a live admin session. Everyone else is capped at 64 KB.
15. **Images:** 24 MP for PNG and WebP, 50 MP for JPEG (decoded at reduced scale), at most 2 decodes at once per process, and a 20 s wait for a slot, then "busy, try again".
16. **`admin unlock --ip`** clears the admin IP counters for that address (its /64 for IPv6).
17. **Telegram sign-in link forwarding (a1 M4)** is accepted.

## pip-audit
`uv run pip-audit` on 2026-12-03 after the fixes: **No known vulnerabilities found.** (Audit 1 got the same result before the fixes.)

On 2026-12-31 newly published advisories appeared:
- **filelock** 4.2.4 (used only by `pip-audit` itself, not by the site): updated to 4.3.2.
- **Pillow** 13.0.0, CVE-2026-137940: `ImageMath` integer division can crash the process on a crafted image. There is no fixed release yet. The app never uses `ImageMath`, so uploads cannot reach it. CI ignores this one advisory, and ruff refuses any import of `ImageMath`. **Follow-up:** remove both once a fixed Pillow is out.
