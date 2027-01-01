# Master COM redefinition: decisions log

Supersedes the old 14_DECISIONS.md. The new brief is `redefinition/BRIEF.md`. Numbering R-xxx to avoid clashing with D-001..D-100.

## R-001 Backend stack (2026-10-22)
- Python + FastAPI, **sync** routes, SQLAlchemy 2.0 + Alembic, PostgreSQL.
- No async/sync mixing inside the web app.
- No Rust in v1. Revisit only if production profiling shows a concrete bottleneck; then a single PyO3 module or a small separate service.
- Rejected: Django (user's choice), Go (slower to v1: admin and more glue hand-written), Rust (second language, no bottleneck to justify it).

## R-002 Frontend (2026-10-22)
- Server-rendered Jinja2 templates + HTMX + Alpine.js + Tailwind (compiled with CLI). One application, PWA.
- No separate SPA. No public API in v1; JSON endpoints added when a mobile app is needed.

## R-003 Supporting libraries (2026-10-22)
- Admin: SQLAdmin (admin part superseded by R-029).
- Images: Pillow.
- Telegram bot: aiogram, run as a **separate process/container** (it is async-only). The web app sends notifications with plain sync HTTP calls to the Telegram Bot API, so the "no mixing" rule holds per process.

## R-004 Scope and time (round 3)
- Full v1 scope in 3 months at 12–20 h/week.
- Reviews ship in v1 (code ready; reviews appear with the first completed requests).
- If behind schedule, postpone in this order: chat → web push → reviews.

## R-005 Chat (round 3)
- Only between client and master inside a request, after a response.
- v1 content: text, photos, "send address" button.
- Delivery: polling every few seconds while the chat is open + Telegram notification. No WebSocket in v1.
- Chat photos are compressed (WebP, long side 1600 px, EXIF/GPS stripped) like portfolio photos.

## R-006 Moderation (round 3)
- Post-moderation: profiles and requests publish immediately; owner reviews after and on complaints.
- Single moderator (owner).

## R-007 Hosting and data (round 3)
- Before launch: free staging. After launch: one EU VPS (~€6.5/month) with Docker.
- Postgres on the same VPS, nightly backups to object storage, restore tested.
- Images: Cloudflare R2, processed on our server.
- Domain: .tj (foreigners may register through a local registrar; a-z, 0-9, hyphen, 2–63 chars). Defensive .com too, if cheap.

## R-008 Quality without manual review (round 3)
- Mandatory tests on auth, access control, requests, chat.
- CI blocks merge on failing tests, lint or vulnerability scan.
- A separate Claude agent reviews every PR without having seen the code being written.
- Weekly click-through of new features by the owner against a checklist.
- Separate security audit before launch.
- New repository; the old one stays as an archive.

## R-009 Consent and seeding (2026-10-22)
- Consent of surveyed masters is recorded with a one-tap confirmation in the Telegram bot; date and time stored in the database.
- Scraping and publishing other people's data were on hold until a lawyer in Dushanbe was consulted (Law No. 1537 of 3 Aug 2018 "On the Protection of Personal Data"). *Superseded by R-015.*

## R-010 SEO pages in v1 (2026-10-22)
- Generated landing pages `/<city>/<specialty>` and `/<city>/<district>/<specialty>`, in ru and tg.
- Indexed only with ≥ 3 masters; otherwise `noindex`. Sitemap, canonical, hreflang, OG tags.

## R-011 Platform choices confirmed (2026-10-22)
- **Sessions instead of JWT**, with safeguards: 256-bit random ID stored hashed; `__Host-` cookie, HttpOnly, Secure, SameSite=Lax; new ID at sign-in and privilege change; 30-day idle / 90-day absolute lifetime; instant logout and "sign out everywhere"; blocked users' sessions revoked at once; CSRF token on every form and HTMX request.
- Postgres-backed job queue (`FOR UPDATE SKIP LOCKED`) and rate-limit counters; no Redis in v1.
- Caddy as reverse proxy with automatic HTTPS.
- Account deletion removes personal data; reviews stay anonymized.
- Nightly backups kept 14 days; monthly restore test.
- Phone verification optional for clients, mandatory for masters.

## R-012 Look and language (round 4)
- Soft rounded corners. Portfolio: square 1:1 grid, full uncropped photo on tap.
- Dark theme ships in v1 (device setting + manual switch).
- Logo by a designer; Claude writes the designer brief once the name is chosen.
- Brand name in Latin everywhere.
- The owner proofreads Tajik names and the UI translation.
- "Usto" rejected: usto.tj is a live service for finding repair masters in Tajikistan (direct competitor).

## R-013 Open questions resolved (2026-10-22)
- All proposals in `open_questions.md` approved, with these changes:
  - C3: all price units allowed: fixed, per m², per running metre, per piece, per hour.
  - D1/D2: owner runs two design research prompts (`design_research_prompts.md`); round 5 screens follow the findings.
  - E3: no registered business for now.
  - E4: support = email + in-site support question that becomes a temporary chat once the owner answers:
    - signed-in users: thread in the site, polling like request chat; guests: leave an email, replies go by email;
    - owner answers in the admin panel and gets a Telegram alert for each new question;
    - thread closes after 7 days without messages; a new question opens a new thread.
- Competitor analysis skipped by the owner's decision. Positioning moved to round 6.
- "master" as a name: generic word, weak as a trademark and in search; kept as working name; final name in round 6. Domain status of master.tj / mastercom.tj not verified (owner checks via a .tj registrar whois).

## R-014 Visual direction, tentative (2026-10-24)
- Owner's current pick: **variant 6 "Typographic" look** (ink `#111111`, white cards, signal-yellow `#F5C400` accent, black buttons turning yellow on hover, 12 px corners) **with the typefaces of variant 2 "Magazine"**: Inter for the UI, Cormorant Garamond (700) for headings.
- Marked tentative ("for now"); added to the design lab as variant 11 "Pick: 6 + fonts of 2" and set as its default.
- Risks to watch:
  - Cormorant Garamond is thin at small sizes, so keep it for large headings (H1, hero, project titles) and use Inter for small headings;
  - large type takes space from photos on phones.

## R-015 Seeding by scraping approved (2026-10-24)
- The owner's lawyer approved scraping and publishing masters' profiles (supersedes the hold in R-009). The owner keeps the approval in writing, with its scope.
- Flow, per round 2: scraped profiles are published, and the master claims the profile by verifying the phone.
- Safeguards built in:
  - each imported record stores its source URL and import date;
  - unclaimed profiles carry a "Not yet confirmed by the master" label;
  - a "Remove my data" request on every unclaimed profile, handled in the admin panel; removed people are never re-imported;
  - scraping respects each source site's terms and robots.txt, at a low request rate;
  - imported data is limited to what the source shows publicly: name, specialty, city or district, public contact; work photos only where the source allows reuse.
- Scope: an import tool in the admin panel plus the claim flow, about 3–5 extra days, placed in weeks 10–11.

## R-016 Contact for unclaimed profiles (2026-10-24)
- Unclaimed (imported) profiles show a "Call" button with the phone from the source, instead of responses and chat.
- The number is visible to signed-in users only, like all contacts.
- Taps are counted and shown to the master on claiming; a "wrong number" report hides the profile until admin review.

## R-017 Staging live (2026-10-24)
- Staging: Render free web service (Docker, Frankfurt) + Neon free Postgres (Frankfurt), from `render.yaml`. URL: https://master-com-staging.onrender.com
- Push to `main` deploys automatically; migrations run on start. Free service sleeps after 15 minutes idle.
- Week 1 (walking skeleton) done: CI green on GitHub (lint, tests, audit, Docker build), `/health/ready` returns ok with the database.

## R-018 Data model choices (2026-10-24, owner confirmed 2026-12-31)
Week 2. Details in `docs/DATA_MODEL.md`. Points where the brief was silent or needed a reading:
- **Places:** the top level ("city") holds both cities (шаҳр) and rural districts (ноҳия), with a region and a kind; the second level ("district") holds city subdivisions, so far only Dushanbe's four. A request needs a district only when its city has districts. *Alternative:* region → city/nohiya → (district); it would change the SEO URLs, so I did not take it.
- **Complaint reasons:** C7's list plus `wrong_number` for unclaimed profiles (R-016).
- **Request end states:** `closed` = ended by the client or by the 30-day auto-close (C4); `cancelled` = withdrawn by the client.
- **Text limits not in the brief:** response message 500 characters, collection title 120, collection description 1000.
- **Rating constants (BRIEF §4.11):** score = (C·m + sum of ratings) / (C + n), with C = 5 and m = 4.0. Proposal; can be tuned without a migration.
- **Kept in services, not in the database:** at most 10 specialties and 3 primary; collection and photo limits (plan config); no response to one's own request; reviews only by the client of a completed request. These arrive with their features (weeks 5–10).
- **Re-import blocklist:** stores an HMAC-SHA256 (keyed with a server secret) of the phone or source URL of people who asked to be removed, not the value. A plain SHA-256 would not do: all 10^9 local phone numbers can be hashed in seconds.
- **Deleting a profile:** "Remove my data" deletes an unclaimed profile together with its complaints, claims and work data. Unclaimed profiles cannot respond or be reviewed, so nothing else blocks the delete.
- **Later, before week 7:** old place names people still type (Курган-Тюбе, Чкаловск, Кайраккум…) need place synonyms for search. Renaming a seeded slug needs a manual deactivation of the old row.
- **Seed:** reference data loads with `python -m app.seed` on every start (`RUN_SEED=1`); it is idempotent. Until the admin panel can edit these tables (week 10) the seed files are the source of truth: names are overwritten from the files and seeded synonyms are synced. In week 10, switch to insert-only so admin edits win.

## R-019 Sign-in and sessions implementation (2026-10-24, week 3)
Implements BRIEF §4.1 and R-011. Choices and deviations, for the owner to confirm:
- **Password rule:** 10 to 128 characters, no composition rules. Argon2id with argon2-cffi defaults. Sign-in accepts any length so existing passwords keep working.
- **Confirmation before password sign-in:** an unconfirmed account cannot sign in, and its answer is the same 401 and text as a wrong password ("wrong email or password; if you just registered, confirm your email first"). With the right password it also quietly gets a fresh confirmation link (at most 3 per address per hour, on its own counter that never shows as 429). "Resend" has its own per-address limit, also silent: over it nothing is sent and the answer stays the same, so no counter can be observed from outside. A separate "confirm your email" answer would let anyone test an address by registering it and then signing in. Confirmation links are single-use and expire after 48 hours; reset links expire after 1 hour and also confirm the address.
- **Confirmation needs the password (pre-hijack protection):** the confirmation page asks for the account's password and then signs the owner in. A link alone is not enough: a stranger could register someone's address with their own password and wait for the owner to confirm it from the inbox. A wrong password keeps the link valid and points to password reset, which proves the inbox, replaces the stranger's password, confirms the address and burns open confirmation links. Password tries through a link count against the same 5-per-15-minutes limit as sign-in for that address, plus 30 per IP.
- **Google and an unconfirmed account (owner approved 2026-10-25, with admin approval):** if Google returns a verified email that matches an account nobody has confirmed, and the account has no other proven method (no Google, Telegram or verified phone), a request goes to the owner (`google_claims`) and the user sees "request sent". After the owner approves, the next Google sign-in hands the account over: the unproven password, its links and sessions are dropped. The handover re-checks that the account is still unproven and has the same email, so an approval does nothing if the real owner confirmed it meanwhile. Until the admin panel (week 10) the owner decides with `uv run python -m app.cli claims list|approve <id>|reject <id>`, or on staging with one SQL statement in the Neon SQL Editor (see `app/cli.py`). A rejection sticks (the claimant is pointed to password reset, no new request); a decision counts for 30 days. The faster path for the real owner is password reset by email, which needs no approval. Confirmed, blocked or deleted accounts are never handed over (409 or "blocked").
- **Account enumeration:** registration, resend and forgot-password answer the same way for known and unknown addresses. Registration hashes the password in both branches to keep timing equal.
- **Cookie names (deviation in dev only):** staging and production use `__Host-mc_session` / `__Host-mc_csrf` / `__Host-mc_oauth` with Secure. Development and tests use `mc_session` etc. without the prefix or Secure, because the owner works on plain http://localhost. The switch is `Settings.secure_cookies`.
- **CSRF:** double-submit cookie. The page writes the token from `mc_csrf` into forms and into `hx-headers`; a POST passes only if the form field or `X-CSRF-Token` equals the cookie. It is checked per route by a test, so a new POST route without it fails CI. A new token is issued at sign-in.
- **Session rotation:** a new session ID and new CSRF token at every sign-in, Google sign-in and Google link. A password reset ends every existing session and issues none; the user signs in again. Sessions are compared by SHA-256 hash; idle 30 days (touched at most hourly), absolute 90 days.
- **Rate limits in Postgres:** fixed windows, keys hashed, rejected attempts still count. Sign-in: 5 attempts per email and 30 per IP in 15 minutes. Registration: 10 per IP and 3 emails per address per hour (over the address limit nothing is sent, the answer stays the same). Resend and reset: 3 per email and 20 per IP per hour; over the per-email limit both stay silent (nothing is sent, the answer is the same). Expired rows in `rate_limits`, `auth_tokens`, `oauth_flows` and stale `auth_sessions` are not purged yet (follow-up for the worker).
- **Client address for the IP limits:** set by `CLIENT_IP_HEADER`. Staging sets it to `CF-Connecting-IP` (Render serves through Cloudflare, which overwrites that header); unset, the connection address is used. `X-Forwarded-For` is never read directly: Render appends its own proxy address, so its last entry may be shared by every visitor and would lock out the whole site. The Cloudflare and Render behavior rests on community reports, not official docs. **Check after merge:** 31 sign-in POSTs to staging with different emails and forged `X-Forwarded-For` / `CF-Connecting-IP` must end in 429, and the owner must still sign in from another network right after; record the result here. **Result (2026-11-22, after PR #8):** 30 sign-in POSTs with different emails and a forged `X-Forwarded-For` got 401, the next ones 429, so the forged header is ignored and the per-IP limit holds. A forged `CF-Connecting-IP` never reaches the app: Cloudflare answers 403 (error 1000). While that network was still limited (429), the owner's sign-in attempt from a mobile network got the normal answer (401, wrong password), so the limit does not lock out other visitors. Check passed. **Production (VPS + Caddy, no Cloudflare):** leave `CLIENT_IP_HEADER` unset and set `FORWARDED_ALLOW_IPS` to Caddy's address, not `*`, or the first `X-Forwarded-For` entry can be forged.
- **Known trade-offs:** the 5-per-15-minutes limit per email lets a stranger keep a known user out of password sign-in (Google and reset still work). Resend and forgot-password take slightly longer for a known address (one extra insert); the per-address limit makes that impractical to measure.
- **One-time links:** using a confirmation or reset link also uses up every other open link of the same kind for that user, so an older email cannot be replayed. Using a link locks the user row before the link row, the same order as the Google handover, so the two cannot deadlock.
- **Commit before the response:** routes take the database session as `DbSession` (`Depends(get_db, scope="function")`), so the commit happens before the response is sent. With the default scope FastAPI commits afterwards: a sign-in redirect could arrive before its session row exists, and a failed commit would look like success. A test fails on any bare `Depends(get_db)`.
- **CSP `form-action`:** `'self' https://accounts.google.com`. "Link Google" is a POST form answered by a redirect to Google, and browsers check form-action against that redirect. Scripts and styles stay `'self'` only.
- **No caching:** every rendered page and every sign-in redirect sends `Cache-Control: no-store` (pages carry the CSRF token and the user's email).
- **Templates never get the ORM user:** `AccountView` (`app/schemas/account.py`) carries only name, email and yes/no flags.
- **Google:** at most 30 sign-in starts per IP in 15 minutes (each stores a flow row). The `id_token` check allows 60 seconds of clock skew. Authorization code with PKCE (S256), `state` bound to the browser by a cookie and single-use in Postgres, `nonce` checked, `id_token` checked against Google's JWKS with audience, issuer, expiry and `email_verified`. Token exchange and key fetch use the standard library, so no new HTTP dependency.
- **Google linking:** only from settings and only with POST and CSRF, and it shares the per-IP limit of Google sign-in starts (30 in 15 minutes). The callback must come from the same signed-in user who started it. A Google account already linked elsewhere, or whose email belongs to another account, is refused and never merged; the user is sent back to settings with a notice (`taken` or `email_taken`), like every other linking outcome.
- **Email:** one `EmailSender` interface. Development and staging write the message to the log, as the owner asked. This means one-time links appear in staging logs until a real provider is set up (PRODUCT_RULES A4). Production, until a provider is chosen, logs an error without the address or link and does not raise, so every page answers as usual (a 500 would reveal unconfirmed accounts). A provider must be set before launch.
- **Links in pages:** forms and in-site links use paths, not absolute URLs, so a wrong scheme behind the proxy cannot break them. Email links and the Google redirect URI are absolute and rely on uvicorn `--proxy-headers` reading `X-Forwarded-Proto`.
- **Language:** Russian by default and Tajik through `app/locales/{ru,tg}.json`. The owner reviewed the Tajik text (2026-10-25: OK). `account.linked_email_taken` (added 2026-11-22) reviewed by the owner on 2026-11-22: OK. A cookie `mc_lang` chooses the language; the switch returns to the same page. The Accept-Language header is not used yet.
- **Colors:** errors use the `danger` token (R-020).
- **Render variables:** `CLIENT_IP_HEADER=CF-Connecting-IP`, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are listed in `render.yaml`, but a Blueprint change may not reach an existing service; the owner checks them in Render → Environment and adds what is missing (the Google pair is `sync: false`, which Render never creates on an existing service). Google redirect URI: `https://master-com-staging.onrender.com/auth/google/callback`.
- **Out of scope here:** Telegram sign-in (week 4), the admin block UI (week 10; `block_user` service exists and is tested), password change while signed in.

## R-020 Error colour (2026-10-25, owner approved)
- Variant 11 gets a `danger` token for form errors and error notices: `#B3261E` light, `#FF8A80` dark, with a `danger tint` background `#FDECEA` / `#3A1412`. All pairs pass WCAG AA (5.7 to 8.6). Invalid fields get a danger border, field errors danger text, error notices danger text on the tint.
- The brand yellow stays for emphasis; it reads as "attention", not "error".

## R-021 Telegram sign-in, linking and phone verification (2026-11-22, week 4; Claude's call, owner confirmed 2026-12-31)
Implements BRIEF §4.1 (Telegram sign-in) and §4.2 (phone through the bot's "Share contact"). The owner asked Claude to decide; design: `docs/superpowers/specs/2026-11-22-telegram-signin-and-phone-design.md`. Every item below is **Claude's call, owner confirmed 2026-12-31**:
- **D1. Bot, not the Telegram Login Widget:** the widget needs a script from `telegram.org` and an iframe from `oauth.telegram.org`, which break the `'self'`-only CSP exactly on the sign-in page. The bot is needed for the phone anyway.
- **D2. The bot hands out the sign-in link:** the site's "Sign in with Telegram" goes to `t.me/<bot>?start=login` with no token. The bot creates a one-time token for that Telegram user (10 minutes, stored hashed in `telegram_signins`) and sends a button to `/auth/telegram/<token>`. GET only shows "Sign in as <name>?"; the POST (CSRF) signs in with a new session, creating the account if needed (no email). The token only ever exists in the user's own chat, which avoids the "confirm this login in the bot" phishing pattern. Known cost: Telegram may open the link in its in-app browser, so the session lands there; the page says how to open it in the browser.
- **D3. Linking and phone start on the site:** on the account page an unlinked account has one POST button (CSRF) "Link Telegram and verify phone" that makes a one-time `tg_link` token (30 minutes) and redirects to `t.me/<bot>?start=link_<token>`; a linked account without a verified phone gets a plain link to `t.me/<bot>?start=phone` (no token). The bot first shows the masked account ("А*** · a***@gmail.com") with "Yes, it's my account" / "Cancel"; only "Yes" uses the token. A Telegram already linked to another account, or an account already linked to another Telegram, is refused and never merged. Right after linking (and on `/phone` or `/start phone`) the bot asks for the contact; only the user's own contact (`contact.user_id == from_user.id`) counts, normalised to E.164.
- **D4. Sessions:** Telegram sign-in rotates the session and CSRF token like Google. Linking in the bot touches no web session. Blocked or deleted accounts get nothing from the bot and the sign-in link is refused.
- **D5. Where the bot runs:** its own process (`python -m app.bot`, aiogram 3, the only async code; dialog logic is sync and called through `asyncio.to_thread`). Locally: compose service `bot`, long polling. Staging: a second free Render web service `master-com-bot-staging` from the same image in webhook mode (aiogram's aiohttp server, `POST /telegram/webhook` checked against `X-Telegram-Bot-Api-Secret-Token` with `hmac.compare_digest`, `GET /health` for Render). The image's entrypoint runs a given command instead of migrations, seed and uvicorn, so the bot never touches the schema. The web app never imports aiogram (a test checks it). The bot answers in private chats only, so a sign-in link can never land in a group. Production (week 12): decided then.
- **D6. Data:** `auth_tokens.purpose` gains `tg_link`; sign-in tokens get their own table `telegram_signins` because the account may not exist yet (it is created only by the browser POST). No table for bot state.
- **D7. Limits (Postgres):** bot sign-in links 5 per Telegram user per 15 minutes; bot link confirmations and contacts 20 per Telegram user per hour; site "Link Telegram" / "Verify phone" 10 per user per hour and 30 per IP per 15 minutes; POST `/auth/telegram/<token>` shares the sign-in per-IP limit (30 / 15 minutes). CSP `form-action` gains `https://t.me`.
- **D8. Settings and two bots:** `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_WEBHOOK_URL` (unset: polling), `SITE_URL` (base of the links the bot sends). **Amended 2026-11-22 (task review, owner confirmed 2026-12-31):** the site needs only `TELEGRAM_BOT_USERNAME` to show the Telegram buttons; the bot token lives only on the bot service (least privilege), and the bot refuses to start without it. One bot per environment (development: polling from `.env`; staging `MasterComStagingBot`: webhook; production: a third bot), because Telegram refuses polling while a webhook is set.
- **D9. Texts:** `bot.*` and `telegram.*` in `app/locales/{ru,tg}.json`, chosen by the account locale, else Telegram's `language_code` (`tg` → Tajik, anything else → Russian). Drafted by Claude; owner approves (C9).
- **Refused confirmations use up the token:** when "Yes" is refused (`TELEGRAM_TAKEN`, `TELEGRAM_OTHER_LINKED`) the token is spent and the user asks for a new link on the site. Linking the same Telegram again answers "linked". If the account's phone is already verified, the bot does not ask for the contact after linking.
- **Deviation from D7:** the `/start link_...` preview is not rate limited (tokens are 256-bit, so guessing is pointless); only confirmations and contacts are (20 per Telegram user per hour).
- **Shared contact with an unusable number:** a number that does not normalise to a valid E.164 phone (`PHONE_INVALID`) gets the same answer as someone else's contact ("please use the button"); nothing is saved. Both answers send the contact button again (it is a one-time keyboard, so it hid itself after the first tap).
- **"Yes" button data:** the callback carries the token ID and an HMAC-SHA256 (keyed with `SECRET_KEY`, first 16 hex characters) over token ID + Telegram ID, so a button shown to one Telegram user is refused for another and the button carries no raw token. Only the bot process creates and checks this data, so the bot service has its own `SECRET_KEY` (Render generates it); it need not equal the site's.
- **A verified phone cannot be changed in the bot:** sharing a different phone answers "contact support"; sharing the same phone again answers "already verified". A verified phone is what makes a master, so changing it is a support (later admin) action in v1. Unlinking Telegram is also a support action.
- **Two bots, dev and staging:** see D8; production gets its own bot in week 12.
- **Polling refused on staging and production:** with `APP_ENV` `staging` or `production` and no `TELEGRAM_WEBHOOK_URL`, the bot exits with a message before any call to Telegram, so a staging token on a laptop cannot drop the staging webhook. Webhook mode also refuses to start without `TELEGRAM_WEBHOOK_SECRET`.
- **Logs:** the bot logs update types and outcomes only; failed updates log the exception type and stack frames, never the message (a database error can quote a phone). Tokens, phone numbers and the bot token are never logged.
- **`/start` handler:** `CommandStart()`, not `CommandStart(deep_link=True)`, so a bare `/start` gets the welcome text instead of falling through to help. `/phone` is the same as `/start phone`. Callback buttons are always answered, even when handling fails.
- **New dependency (reason for the PR):** `aiogram` 3.31 (brings `aiohttp`), the bot framework named in the stack (R-003), and its aiohttp server for the webhook. aiogram requires `pydantic<2.14`, which forces `pydantic` down from 2.14.0 to 2.13.5 (`pydantic-core` 2.50.0 → 2.46.5); the full test suite passes on it.

## R-022 Master profiles, portfolio and uploads (2026-11-23, weeks 5–6; Claude's calls, owner confirmed 2026-12-31)
Implements BRIEF §4.2–§4.6, §4.13 and PRODUCT_RULES C1, C2. Design: `docs/superpowers/specs/2026-11-23-master-onboarding-profile-portfolio-design.md`. Delivered in two PRs: **PR A** (D1–D8, D10 profile, D11) and **PR B** (D9 portfolio management, onboarding step 5, the public collection grid and gallery page). Every item is **Claude's call, owner confirmed 2026-12-31**:
- **D1. Who is a master:** a user who owns a `master_profiles` row (`origin='self'`); no role column. Creating the profile rotates the session (R-011).
- **D2. Onboarding:** `/master/onboarding/basics|specialties|area|phone`, one server-rendered step per page, each saved on submit; basics creates the draft profile. Step 5 (first collection, optional, skippable) is at `/master/onboarding/collection`.
- **D3. Publishing (C1):** `published_at` is set only with a verified phone, at least 1 specialty, at least 1 area, not hidden and an active owner; it is re-checked after every edit and cleared when a condition stops holding. Drafts are visible only to the owner (404 to others). Photos are optional.
- **D4. Slug (C2):** transliterated from the display name (Russian plus Tajik letters), lowercase, `[a-z0-9-]`, up to 40 characters, minimum 3, `-2`, `-3` on a clash; editable, with a live HTMX check. Uniqueness is final at save (friendly error, never 500). No redirect from an old slug in v1 (no history table).
- **D5. Contacts:** the contact phone is always the verified phone, never typed. Telegram username, WhatsApp number and Instagram handle are optional. Contacts are rendered only for signed-in users; the guest HTML does not contain them.
- **D6. Plan limits** from config (`PLAN_LIMITS`): 30 collections, 60 photos per collection, 10 specialties, 3 primary, 20 areas (the areas limit is a guess).
- **D7. Upload pipeline** (`app/services/images.py`): JPEG, PNG and WebP by magic bytes only, up to 10 MB checked while reading, at most 40 megapixels, EXIF orientation applied, then re-encoded as WebP so all metadata is dropped; originals are never stored. Portfolio images 1600 px plus a 400 px thumbnail; avatar a 400 px centre-cropped square. Storage keys are random and server-made.
- **D8. Storage and serving:** a `Storage` interface with `LocalDiskStorage` (`MEDIA_ROOT`, atomic writes), served at `/media/{key}` with a strict key regex, immutable caching and `nosniff`. R2 is a later drop-in. `UPLOADS_ENABLED` is true in development and test and false on staging and production until R2 exists (Render's free disk is wiped on every deploy); when false, upload controls are hidden and upload POSTs answer 404.
- **D9. Portfolio management** (`/master/portfolio`, as built): limits come from `PLAN_LIMITS` (30 collections, 60 live photos per collection; the count is taken under a row lock on the collection, so two uploads at the limit cannot pass together). Up to 10 files per upload request, with a larger body cap for that route (10 files x 10 MB plus form overhead; other routes keep 64 KiB); each file is processed on its own, bad files are listed and the good ones are saved. Deleting a photo is a soft delete with "Undo" for 30 days; deleted photos are excluded everywhere and do not count toward the limit (a purge job for older ones comes later). Photo and collection positions are ordered but may have gaps after deletes; moves swap neighbours. Collections can be hidden and reordered. Upload controls are off when `UPLOADS_ENABLED` is false (staging by default), uploads then answer 404.
- **Public collections:** the profile shows a grid of square tiles (cover = first visible photo, title, photo count) for collections that are not hidden and have at least one visible photo, plus a "Manage portfolio" link for the owner. `/m/<slug>/c/<id>` is the gallery: a horizontal scroll-snap strip of full photos (lazy, with width and height), a thumbnail row linking to `#photo-<n>`, a counter "n / total" from a small static Alpine CSP component (`assets/js/gallery.js`, copied to `app/static/js` by `scripts/vendor.mjs` and loaded only on this page), the description and the master's card. Without JS the counter reads "1 / N" and thumbnails still jump to the photos. A hidden collection, one with no visible photos, or one of a draft or hidden master answers 404 to everyone but the owner; the owner also sees moderation-hidden photos. The page is `no-store`; a draft master's collection also gets `noindex`.
- **D11. Security:** every write loads the master by the current user, never by an ID from the URL; CSRF on every POST; upload tests for wrong magic bytes, size limit, decompression bomb, EXIF removal and orientation; `/media/` refuses `..` and anything off the key regex.

Decisions taken during the build:
- **Pillow 13.0.0 through a per-package `exclude-newer` exception:** pip-audit reports 42 advisories for 12.3.0, the newest version inside the project's date cutoff, so 13.0.0 is pinned on purpose.
- **Request body cap before parsing** (`app/core/body_limit.py`): 64 KiB for normal POSTs, `MAX_UPLOAD_BYTES` + 64 KiB on upload paths; bigger bodies get 413 (chunked or lying bodies are cut off while reading; FastAPI may answer 400), so a huge body is never buffered.
- **`auth.is_active` is public** (renamed from private) because the profile services need the same "active account" test.
- **Services validate lengths and ranges themselves** (`MasterError` codes), so a database CHECK error never turns into a 500.
- **Animated images keep the first frame, and any unreadable image gives a friendly error,** never a traceback.
- **A district whose city is selected as a whole is dropped,** so an area is never listed twice.
- **The contact phone is always the verified phone; WhatsApp is normalised like the bot's phone** (`normalize_phone`), so both use one format.
- **Profile pages send `Cache-Control: no-store`; drafts also send `noindex`,** so a draft is neither cached nor indexed.
- **R2 adapter (D8, as built):** `R2Storage` in `app/services/storage.py` implements the same `Storage` protocol through the S3 API (`put_object` with `Cache-Control: public, max-age=31536000, immutable`, `delete_object`, URL = `R2_PUBLIC_URL/<key>`); it is used when all five `R2_*` settings are set, otherwise local disk. Both URLs must be `https://` (checked at startup; settings errors never echo values). With R2 on, the CSP `img-src` adds exactly the public bucket origin and `/media/` answers 404. Backend failures become `StorageError` and a friendly "could not save" message, never a 500. `boto3` is the dependency: the standard S3-compatible client, pre-approved by the owner 2026-11-23; `moto[s3]` (dev only) fakes S3 in tests. `UPLOADS_ENABLED` stays false on staging until the owner turns it on after the deploy. The `/media/` key regex now accepts ASCII digits only.
- **R2 review fixes:** the CSP origin is rebuilt from a validated host (`[a-z0-9-]+(\.[a-z0-9-]+)+`) and port, never from the raw URL; `UPLOADS_ENABLED=true` on staging/production with incomplete R2 settings refuses to start (names only in the message); a partial R2 configuration logs one warning; `botocore`/`boto3` loggers are pinned to WARNING so signed headers are never logged; the S3 client uses its own boto3 session.
- **Note for week 7:** search must list only published profiles whose owner is active. `published_at` stays set when an owner is blocked, and `public_master` re-checks the owner at read time; search has to do the same.

## R-023 Working name and translation review (2026-11-23, owner)
- **Working name: UstoiMan** (owner, 2026-11-23: "назовем пока"; "UstoiMan — всегда и с такими регистрами"). Always written exactly `UstoiMan`, in Russian and Tajik texts too; there is no Cyrillic form. It replaces "Master COM" in page titles, texts, emails and the bot; code identifiers and repository/service names stay as they are. The final name and the `.tj` domain are still open. Replacing the brand inside already approved Tajik texts keeps them approved (the owner's own decision, not a translation change).
- **Tajik texts are reviewed in bulk at the end** (owner): `docs/TRANSLATIONS.md` lists every text in ru and tg with a status, generated from the locale files; a test keeps it current. Texts the owner checked are recorded in `app/locales/tg_approved.json`; the week-3 texts (reviewed 2026-10-25 and 2026-11-22) start as approved, everything newer as draft.

## R-024 Error monitoring (Sentry) (2026-11-23; implements PRODUCT_RULES A3, Claude's calls, owner confirmed 2026-12-31)
- **Sentry, free plan, organisation `ustoiman`, EU region** (owner set up Sentry 2026-11-23 and put `SENTRY_DSN` on both Render services). Dependency: **`sentry-sdk`**, the official Sentry client (no alternative needed).
- **Off unless `SENTRY_DSN` is set** (blank counts as unset). `init_sentry(settings, component="web"|"bot")` in `app/core/monitoring.py` is called from `create_app` and from the bot's `main()`; idempotent; it never imports aiogram into the web process. `environment = APP_ENV`, `release = SENTRY_RELEASE` or Render's `RENDER_GIT_COMMIT`, `server_name` and the `component` tag are the component, never the host name.
- **Errors only:** `traces_sample_rate` and `profiles_sample_rate` 0, `send_default_pii=False`, `include_local_variables=False`, `max_request_body_size="never"`, 30 breadcrumbs. Logging: `ERROR` lines become events, `INFO`+ breadcrumbs. FastAPI/Starlette integrations as sentry-sdk enables them.
- **Scrubbing before send** (`scrub`, `scrub_breadcrumb`): request reduced to method and URL path (no query, body, cookies, headers; the `/auth/telegram/<token>` segment and token-like values replaced with `[redacted]`); `user` and `extra` removed, contexts other than runtime/os/trace removed; in exception, log and breadcrumb messages: emails, phone numbers (`+?\d[\d\s()-]{6,}`), 32+ character hex/base64url strings and the values of all secret settings (plus the database password) redacted; query strings dropped from breadcrumb URLs; botocore/urllib3 breadcrumbs dropped. If scrubbing itself fails, the event is sent stripped of request, user, extra, breadcrumbs and messages (or dropped).
- **Not reported:** HTTP errors below 500 (404, 403, 429 …) and `CSRFError`.
- **Review fixes:** access loggers (`uvicorn.access`, `aiohttp.access`) are ignored by Sentry and their breadcrumbs dropped (they carry the visitor's IP and the full query string); messages also lose any `?query` and IPv4/IPv6 addresses. The SQLAlchemy engine uses `hide_parameters=True`, and `redact` cuts `[parameters: ...]` and psycopg `DETAIL:` lines, so SQL statement breadcrumbs and database errors never carry row values. `trace_propagation_targets=[]`: no trace headers on outgoing requests. The URL-decoded database password is redacted too. Sent breadcrumbs: log lines, SQL statements (no parameters), outgoing HTTP (path redacted, no query).
- The bot's error handler keeps logging only the exception type and frames (R-021); with Sentry on, that log line becomes the event.

## R-025 Search (week 7, Claude's calls, owner confirmed 2026-12-31)
Part A: search page and home. Part B: SEO pages, meta tags, robots and sitemap (below).
- **Index (D1):** one row per master in `master_search` (visibility, availability, photo flag, rating score, ids of specialties, categories, cities and districts, and two transliterated texts: `document` for matching, `names` for the name bonus) with GIN trigram indexes (`pg_trgm`). It is refreshed whenever a profile, its specialties, areas, photos or the owner's account change.
- **Free text:** trimmed, at most 100 characters, transliterated to Latin (Russian and Tajik letters), at most 6 words of 2+ characters; every word must match. Final thresholds: **0.4** per word (`word_similarity`), **0.6** for "this text names a specialty", **0.3** for "did you mean".
- **Specialty hint is a hint, not a filter:** when the text names a specialty, the page offers a chip "search only in <specialty>" (the same URL plus `s=`); results still come from word matching. **No hint at 0 results**: there only "did you mean" is offered (one specialty or place; the link sets that filter and drops the text it was guessed from, other filters stay).
- **Filters and sorting:** `s` specialty, `cat` direction, `c` city, `d` district (ignored without `c`), `available=1`, `sort=relevance|rating|newest` (default relevance with text, else rating), `page` 1-50, 20 per page. A district filter matches masters who named it or serve the whole city. Unknown or malformed values are ignored and the page says so; every code of such a notice (`q`, `specialty`, `category`, `city`, `district`, `district_without_city`, `sort`, `page`, `available`) has a Russian and a Tajik text (a test enforces it).
- **Safety:** the owner is re-checked at query time (active, not blocked or deleted), so a block written straight to the database hides the master at once. The query runs under `statement_timeout` 2 s; a timeout shows a friendly message with status 200. Free text is bound as parameters, never a LIKE pattern or a regex. Result cards show no contacts, only a link to the profile.
- **`/search`** carries `noindex, follow`. Cards read availability from the same index row the filter uses.
- **Deviation from BRIEF §4.7** ("Postgres full-text search + pg_trgm"): only pg_trgm word similarity on transliterated text is used, no `tsvector`, because the text is Russian and Tajik Cyrillic with no Postgres dictionary for either, and transliteration to one Latin form (spec D1) makes typo-tolerant trigram matching work across both. The index is rebuilt on every start of the site service (`entrypoint.sh`, after the seed).
- **Place synonyms** (old and Latin names, e.g. Курган-Тюбе for Бохтар) are drafted by Claude in `places.json`: **owner to review**, like the Tajik texts.
- **Home page:** search form (text, specialty grouped by direction, city), 12 direction tiles linking to `/search?cat=<slug>`, "How it works" in 3 steps; all texts from the locale files.

**Part B: SEO pages, meta, robots, sitemap**
- **URL scheme (D4):** Russian `/<city>/<specialty>` and `/<city>/<district>/<specialty>`, Tajik the same under `/tg/`. The language comes from the path and overrides the cookie on these pages (the 404 page too). Slugs are active city, district of that city and specialty; anything else is a 404. A city or district slug can never equal a reserved first segment (`m`, `master`, `search`, `tg`, ...); a test checks the seeded places. The routes are registered last, so every real path wins. Side effect of the catch-all: a `POST` to an unknown two- or three-segment path answers 405 (the path matches a `GET` route) instead of 404; `GET` answers 404.
- **Index thresholds (D5, D11):** a page is `index, follow` with **3 or more** visible masters (`INDEX_MIN`). A city page counts masters serving the whole city or any of its districts. A district page lists masters who named the district or serve the whole city, but its index threshold counts **only masters who named that district**, so district pages never become near-copies of the city page. 0 masters: 200, `noindex, follow`, a short text and a "post a request" link. Page 2 and later: `noindex, follow` with a self-referencing canonical that includes `?page=N`; page 1 canonical is the clean URL. The title count is the number of listed masters.
- **Links (D11.1):** neighbour cities, other specialties in the city and district pills point only to pages with at least 1 visible master. A city page links only to districts that some master named. Inactive cities, districts, specialties and directions are never linked. Counts come from the grouped queries (cached 10 minutes, see below).
- **Meta (D7):** `<title>`, description (at most 160 characters, plain text), Open Graph (title, description, url, type, locale `ru_RU`/`tg_TJ`, image on profiles) and `hreflang` `ru`, `tg`, `x-default` (= ru) on SEO pages; all values autoescaped. Profiles and collections have one URL for both languages, so no hreflang there. Titles use neutral wording ("Specialty - place, masters: N"), with no claims such as "best" or "verified".
- **Robots (D5):** outside production every response (including 404 and `/media`) carries `X-Robots-Tag: noindex, nofollow` and `/robots.txt` disallows everything. Production: allow all except `/search`, `/account`, `/master/`, `/auth/`, `/signin`, `/register`, `/password/`, `/confirm`; media stays crawlable; `Sitemap: <SITE_URL>/sitemap.xml`.
- **Sitemap (D6, D11.5):** `GET /sitemap.xml`, `application/xml; charset=utf-8`, a `urlset` with `xmlns:xhtml`. Contents: SEO pages with 3 or more visible masters (city: city or its districts; district: named only) in ru and tg, each with `xhtml:link rel="alternate"` for `ru`, `tg`, `x-default`; visible profiles `/m/<slug>` (`lastmod` = profile `updated_at`); public collections `/m/<slug>/c/<id>` (visible collection with at least one visible live photo; `lastmod` = newest such photo). SEO pages have **no `lastmod`** (the newest master change would cost one more grouped query; omitted deliberately). Visibility is the search service's (index row plus the owner re-check), so a master blocked straight in SQL leaves the sitemap when the cache expires. Inactive cities, districts, specialties and directions are left out. All URLs are absolute (`SITE_URL`). At most 50 000 URLs; beyond that the list is cut and a warning logged.
- **Cache:** a small in-process TTL cache (`app/services/cache.py`, thread-safe, per worker, no Redis in v1) holds the sitemap body and the grouped counts behind the SEO pages' neighbour and district links for **10 minutes**. So a new master appears in those links and in the sitemap within 10 minutes; the page listing itself, the index meta and the profile pages are never cached.
- **Language sticks (final review):** an SEO page also sets the `mc_lang` cookie to its path language when it differs, so Tajik survives the next click (a Russian URL sets it back to Russian). On a 404 both switch links go to `/`. In production `SITE_URL` must be https and not localhost (the app refuses to start). Sitemap SEO entries use fresh (uncached) counts, so they are at most 10 minutes old.
- **Deviation from BRIEF §4.14** (SEO page with a price range from actual requests): the price range is left out until requests exist (weeks 8-9); the "post a request" link goes to `/` until then.

## R-026 Requests, responses and notifications (weeks 8–9; Claude's calls, owner confirmed 2026-12-31)
Spec `docs/superpowers/specs/2026-11-26-requests-responses-notifications-design.md`. Each line below is a call Claude made where the spec was silent or that deviates from it; the owner confirms or overturns each one.

**Data and migration (Task 1)**
1. **Backfill of old rows:** `opened_at` is filled from `created_at`; an old request with a chosen master gets `master_chosen_at = COALESCE(closed_at, updated_at, created_at)` (an approximate time, instead of refusing to migrate).
2. **Contact phone check:** `client_phone` is required by a CHECK only while a request is `master_chosen` or `completed`.
3. The lists of events and channels live as constants in `app/models/jobs.py` and are enforced by CHECKs.

**Client side (Tasks 2–3)**
4. **Time zone:** dates a client types (a request's "by date", window today..+180 days) are judged in Tajikistan's calendar (`Asia/Dushanbe`, UTC+5, `app.core.time.local_today`), not the UTC date, so a client at 01:00 local time is not told that today is yesterday. Timestamps stay in UTC. Without tzdata in the image the zone falls back to a fixed UTC+5 (Tajikistan has no DST).
5. **Reopen restarts the clock:** reopening a request sets `opened_at` again (the C4 30 days count from the reopen) and clears the reminder mark.
6. **Request photos** are deleted for good when the client removes them (no undo), and are public by an unguessable storage key (R2 public bucket), the same as portfolio photos; the request page itself stays private (404 to anyone who may not see it).
7. **Request pages:** `/requests/new` (prefill `?c=<city-slug>&s=<specialty-slug>`, unknown slugs ignored), `/requests/mine`, `/requests/{id}`. The exact address is rendered only on the client's own request page, never in lists or to masters. The home page and the SEO pages' "post a request" links point to the new-request form (SEO pages pass their city and specialty). Photos (up to 4) are added on the request's own page, not in the create form; the upload route has its own multi-file body cap (4 files) and is a 404 with uploads off. `/requests/` is disallowed in `robots.txt`.
8. **Form errors:** bad input is a 422 with the form shown again, never a 500; a failed save removes the files it had stored.
9. **Budget numbers:** a comma is a decimal separator (Russian usage), so "1,5" is 1.5 and "1,000" is 1.0; spaces inside numbers ("1 000") are allowed.

**Feed, responses and choosing (Tasks 4–6)**
10. **Editing comes back** when every responder has withdrawn (the request has no active responses again).
11. **Withdrawing** is allowed for a master who was not chosen even after the request left `open` (spec D5). The withdraw button is shown only while the request is open: the page stays simpler, the service stays permissive. `/feed` and `/responses/` are disallowed in `robots.txt`.
12. **A request hidden by moderation** cannot have a master chosen (the master would never get the contact).
13. **`responses_count`** still counts responses of masters blocked later. Known limitation; revisit with the admin tools (week 10).
14. **A chosen master whose profile is later hidden by moderation** keeps the client's contact; the client's page always shows the chosen master's card, with the contacts withheld if that account is no longer active.
15. **Client name (deviation from spec D4, conservative):** a master sees the client's name only after being chosen, together with the contact phone; before that a request shows no client identity.
16. **Reopening a paused request** (back in the feed for 15 more responses) does not notify masters again: it is not a new request, and a second fan-out would be spam. Only `create_request` queues `new_request`.

**Worker and notifications (Tasks 7–9)**
17. **One job at a time per row:** the worker holds the job's row lock while its handler runs, so a slow job is never taken over by another worker; old timer jobs (`periodic:*`) are purged, notification jobs never are (their keys stop duplicates).
18. **Notification texts:** messages carry no names of either side (and no address, phone or email); the D10.1 note "the client can be reached through UstoiMan chat later" in the "you were chosen" message is deferred to week 10 (chat).
19. **Every event is one job per recipient and channel**, so a Telegram retry never sends the email twice. The 200-master cap applies to reachable masters who have not opted out (newest published first); the 20-per-day cap counts notifications queued that local day.
20. **Telegram answers:** a wrong or revoked bot token (401/404) fails loudly (an error in the logs and Sentry, retries) instead of passing silently; other 4xx (e.g. chat not found) are not retried.
21. **The "you were chosen" and related messages** check that the account is active, not the profile's moderation flag (consistent with line 14).
22. **The notification settings page** shows all 7 events to everyone (a client may become a master later).
23. **Staging worker placement (Task 9):** the worker runs as a supervised daemon thread inside the bot service (`RUN_WORKER=1`); a crash is logged and the loop restarts after 30 s; a thread that died is started again by the next wake-up. The site's wake-up ping is the bot's existing `GET /health` (no separate path): every `/health` request makes the worker poll at once, but never more than once a second, so outside traffic cannot make it hammer the database.
24. **Wake-up ping rules (Task 9):** sent only after a commit that really queued a new job (a duplicate key queues nothing and pings nothing); at most one ping in flight; plain `GET` with no body, cookies or ids; `WORKER_WAKE_URL` may not carry credentials or a query.
25. **Jobs queued while no worker runs** wait and run when it starts (checked by a test); while the staging bot sleeps, notifications and timers wait for the next wake-up.
26. **At-least-once sends:** a SIGTERM (deploy, restart) while a slow Telegram send is in progress can make that one message arrive twice: the send went out but "done" was never committed, so the job is retried. Accepted; exactly-once would need Telegram-side idempotency, which the Bot API does not offer.
27. **The expiry reminder** says "if you no longer need it, close it; you can create a new one later": an open request has no "extend" action in v1, so the message does not promise one.

## R-027 Demo accounts on staging (2026-11-27; owner request, details Claude's calls, owner confirmed 2026-12-31)
- **What:** `python -m app.cli demo seed [--count 10]` creates up to 10 published demo masters and 3 demo clients with one open request each; `demo remove` deletes them and everything hanging off them (profiles, portfolio rows and their storage files, search rows, sessions, requests, responses, notification settings). Staging only: the command refuses with `APP_ENV=production`, and on staging it refuses without R2 (photos must not land on the laptop's disk). Run from a laptop with `uv run --env-file .env.staging ...` (Render free has no shell; `docs/INFRASTRUCTURE.md`). **They must be removed before any real launch.**
- **Identity:** emails `demo-<n>@ustoiman.invalid` and `demo-client-<n>@ustoiman.invalid` (`.invalid` can never receive mail), email verified, fictional Tajik-style names. One shared random password, written only to the git-ignored `.superpowers/demo-accounts.txt` (mode 600) and reused on re-runs; it is never printed. Re-running creates only missing accounts (idempotent by email).
- **Built through the services** (`masters`, `portfolio`, `requests`, the upload pipeline), so slugs, publishing, the search index and image processing are the real ones. Seed texts are Russian data literals in `app/seed/demo.py`, not locale keys.
- **Images:** avatars are generated initials (never a face). Portfolio photos are real PD/CC0 photos of construction work from Wikimedia Commons, listed in `app/seed/data/demo_photos.json` and credited in `docs/demo_photo_credits.md`; the licences were checked against the Commons API when the manifest was built, and at seed time every entry is checked against the manifest itself: its `license_code` must be `pd` or `cc0` and its recorded `license` text must match (`Public domain` or `CC0`); anything else is skipped. They are downloaded once into the git-ignored `.cache/demo_photos/` (generic User-Agent, 20 s timeout, only over https from Commons' file hosts `upload.wikimedia.org` and `thumb.wikimedia.org`; redirects are followed only to those hosts and the final URL is checked again; cache files are written atomically, and a cached file the pipeline refuses is deleted) and go through magic-byte check, metadata strip and WebP re-encode like any upload. A failed download, a refused file or a topic with no photo falls back to a Pillow-drawn picture labelled "DEMO". Photo files are never committed. The manifest uses 1920 px thumbnails, a standard Commons thumbnail size (non-standard sizes such as 1600 px are refused by Wikimedia's servers); the pipeline scales them to 1600 px.
- **Deviation from the brief ("phone empty"):** publishing needs a verified phone (R-022 D3) and the search index and the start-up rebuild re-check it, so a phoneless demo master would drop out of search on the next deploy. Demo masters therefore get numbers from the UK Ofcom drama range `+44 7700 900000–900999`, which is reserved for fiction and never assigned, so no real person can be reached. Telegram, WhatsApp and Instagram stay empty. Demo clients have no phone and no address.
- **No notifications:** demo users get every notification switched off, and every job about a demo request (`create_request` queues `new_request`) is dropped in the same transaction, so demo data never messages real masters. `demo remove` also deletes every job about demo requests, demo masters' responses and notify jobs addressed to demo users.
- **Timers apply to demo requests too:** the worker's C4 rule auto-closes the demo requests 30 days after seeding (the reminder at day 27 goes nowhere: demo notifications are off). Re-run `demo seed` after `demo remove` to get fresh open requests, or accept closed ones.
- **Remove is always possible, and never breaks real data:** a real request that chose a demo master and is now `closed` or `cancelled` keeps its status; `chosen_master_id` and `master_chosen_at` are cleared (the request CHECKs allow this outside `master_chosen`/`completed`). A real request in `master_chosen` or `completed` with a demo master, or a real review of one, makes `demo remove` refuse, change nothing and print those request and review ids; the owner deletes those test rows (Neon SQL Editor) or has the client close a `master_chosen` request, then runs it again. The command prints the target database host and name (never the user or password) before doing anything. Responses by demo masters on real requests are deleted and those requests' response counters lowered.

## R-028 Home page: equal direction tiles, masters block with quick filters (2026-11-27; owner request, details Claude's calls, owner confirmed 2026-12-31)
- **Direction tiles** are all the same height across every row (`auto-rows-fr` + `h-full`). A name wraps to at most 3 lines (`line-clamp-3`), its full text stays in `title` (catalog data, autoescaped). Tile text is `text-sm` below 640 px so the longest names (about 50 characters) fit 3 lines in the 2-column phone layout.
- **Masters block** ("Мастера", after "Как это работает"): up to **8** visible masters from the search service (`search(..., limit=8)`, sort `rating`), so visibility rules are never duplicated and cards never carry contacts. Compact card: h3 title, headline up to 2 lines, at most 2 specialties and 3 photos. Grid 1 / 2 (md) / 4 (lg) columns; cards are equal height from md up (on one column, equal height would only add empty space). Empty state text and a "Все мастера →" link to `/search` with the same filters.
- **Quick filters:** "Все" + the **top 4 cities by visible masters** (`counts_by_city`, each master counted once, cached 10 minutes like the SEO counts; ties keep catalog order) + a "Свободны сейчас" toggle (`available=1`). Chips are plain links `/?m_city=<slug>&m_available=1#masters` (work without JS), enhanced with HTMX: `hx-get /partials/home-masters?city=&available=`, `hx-push-url` the home URL. The active chip has `aria-current="true"`. A city that is not one of the chips (unknown, inactive or outside the top 4) and any `available` other than `1` fall back to "all", never an error.
- **Fragment** `GET /partials/home-masters` returns the whole block below the heading (chips, tiles, "all masters" link), not only the tiles, so the active chip and the "all masters" link stay in step after a swap. It is `no-store` like every page and disallowed in production `robots.txt` (`/partials/`). The home page itself is not cached (`no-store`), so the filtered view always matches its URL.

## R-029 Admin panel, moderation and week 10 (2026-11-28; owner chose the admin approach, details Claude's calls, owner confirmed 2026-12-31)
Design: `docs/superpowers/specs/2026-11-28-week-10-admin-reviews-chat-import-design.md`. This entry records every call the builder check settled.

**Admin area (owner's choices)**
1. **Own admin pages (Jinja + HTMX), not SQLAdmin** (owner, option C): strict CSP everywhere, one security model, every action through a service. Replaces the "Admin: SQLAdmin" line of the stack and BRIEF §4.12 (CLAUDE.md and the BRIEF note updated). Costs more work and gives fewer table conveniences: only the screens moderation needs.
2. **Second factor (owner, option 2):** password plus a one-time code from our Telegram bot. The sign-in creates a challenge row and a job `admin_code`; only the worker (the bot service, R-021: the only process with the token) makes the 6-digit code, stores its HMAC and sends it, so the code never passes through the site, a log or a job payload. 5 minutes, 5 attempts, constant-time compare. `admin grant` refuses a user without a linked Telegram. Emergency fallback: `python -m app.cli admin emergency-code <email>` (logged in `admin_actions`).
3. **Admin session** is a separate kind of session (`auth_sessions.kind` = `site` / `admin`), its own `__Host-` cookie, 8 h absolute and 30 min idle, rotated at sign-in, independent of site sign-out; blocking or revoking an admin ends both kinds. Non-admins and guests get 404 on every `/admin` path, `X-Robots-Tag: noindex`, `/admin` disallowed in `robots.txt`.

**Claude's calls**
4. **Chat photos** are stored like request photos (unguessable key in the public bucket, R-026 #6) and shown only on the access-checked chat page; no second bucket in v1. "Private" means "never linked outside the thread", not "unreachable by URL". Revisit with a private bucket before launch if needed.
5. **Masters not chosen** keep a read-only thread once the client chooses another master; only the chosen master's thread stays writable (through `completed`).
6. **The admin password** is set by `python -m app.cli admin grant <email>` (prompts for a new password, Argon2id) and **is the site password** of that account: Telegram-only and Google-only accounts gain email sign-in by it, and a site password reset also resets the admin's first factor. The code from the bot is the second factor, not a second password.
7. **"Remove my data"** hides the unclaimed profile at once (like `wrong_number`) until the admin decides; a second pending request for the same profile merges into the first. `data_removal_requests` gets `resolved_by_id` and `resolution_note`.
8. **Import duplicates:** a row is a duplicate if its phone equals any `source_phone`, any verified user phone or any profile contact phone/WhatsApp, or its `source_url` was imported before. The blocklist and duplicate checks run again at confirm.
9. **Stack and brief changes:** BRIEF §4.12 notes that reference-data editing and "add a master manually with consent" move to after the v1 launch (followups); the seed keeps overwriting reference data (R-018's insert-only switch is postponed with admin editing). Reference data is read-only counts in the admin.
10. **Admin alerts:** the `admin_alert` event (a new complaint or a new "Remove my data" request; never an import batch, see #28) goes through the normal notify jobs on both channels (Telegram and email) to every active admin, shows on the dashboard and is not on the prefs page (saving the page never turns it off). Alerts also reach an admin without Telegram by email. The message says only that a complaint (or a removal request) waits and links to `/admin/complaints` (or `/admin/removals`): no reporter, contact, target or text.
11. **Ratings** are recomputed in the same transaction as the change (the old model comment "background job" is outdated).
12. **Blocking or hiding a master does not change `responses_count`** of open requests (R-026 #13 stays as it is): the count means "responses received"; the client's list already leaves such masters out.

**Security notes**
13. **The real exposure is the bot's `DATABASE_URL`:** whoever holds it can read or write the database, admin tables included. `ADMIN_CODE_SECRET` (a dedicated secret, at least 32 characters, on the site and the bot only, and the site fails closed without it) is defence in depth, not the main wall. The bot service keeps its own generated `SECRET_KEY`.
14. **Lockout recovery:** the per-email sign-in limit could be used to lock an admin out, so `python -m app.cli admin unlock <email>` clears the limiter row (audited in `admin_actions`).
15. **System actions:** `admin_actions.admin_id` is NULL for what the system does on its own (an automatic hide after a `wrong_number` complaint or a removal request, `auto_hide_wrong_number` / `auto_hide_removal_request`); the dashboard shows them as "Система".
16. **Public caches** (sitemap, SEO counts, home block) are process-local; every moderation write clears them when its transaction commits (a listener on the session), so a hidden profile leaves the sitemap at once on this process. Another process catches up when its cache entries expire.

**Complaints (public side, Task 4)**
17. **Where:** `GET/POST /report/{target_type}/{target_id}` (a normal site route, signed-in only: a guest goes to sign in and back; CSRF), linked as "Пожаловаться" from the master profile (signed-in visitors only; guests do not see the link, and opening the form as a guest goes to sign-in) and from a request as a master sees it. Reviews get the link when the reviews page ships (Task 6), chat messages in Task 7. The client's own request page has no link: a client cannot report their own request, and no one else can open it.
18. **Rules:** reasons `spam, fraud, insult, fake_photos, other` (`other` needs text; text up to 1000 characters), plus `wrong_number` only on unclaimed (imported) profiles; a target the reporter may not see is a 404 (a request only if it is in their feed or they answered it, a profile only if it is public); own content (own profile, own request, own review) is a 422 in words; one open complaint per (reporter, target) is a 409; **10 complaints a day** per user is a 429 (fixed 24 h window; only valid complaints count, so typos never use it up). The reporter's row is locked while filing, so two clicks cannot both pass.
19. **`wrong_number` on an unclaimed profile hides it at once** through `moderation.hide_profile(db, None, ...)` as the system action `auto_hide_wrong_number`, until an admin decides (R-016): resolving the complaint keeps it hidden; dismissing it unhides the profile again (logged as an admin action) when the latest hide was automatic and nothing else still asks for it (see #33); a profile an admin hid by hand stays hidden. Everything else is post-moderation (BRIEF §4.11): content stays up until the admin acts.
20. **Each new complaint queues `admin_alert {complaint_id}`;** the job does nothing if the complaint is no longer open or the recipient is no longer an active admin when it runs.
21. After sending, the person sees a short "complaint sent" page (`/report/sent`), not the target, because a `wrong_number` complaint has just hidden it.

**Reviews (Task 5)**
22. `completed_requests_count` counts completed requests (backfilled in 0009); hiding a request later does not decrement it.

**Chat (Task 7)**
23. Chat: a hidden request or a moderation-hidden master profile makes the thread read-only; the address can be sent only to the chosen master (BRIEF §4.6).

**CSV import (Task 9)**
24. **Unclaimed imported profiles are public** (R-015): published without an owner once they have a specialty and an area, and shown in search, SEO pages, the sitemap and the home block with the label "Не подтверждено мастером"; never in the feed or anything that acts as the master (`search._visible_owned`). Moderation hides them like any profile.
25. **File:** UTF-8 (a BOM is fine), at most 2 MB and 500 rows (the v1 cap, so the admin can still read the whole preview; was 2000 in the design), the six columns in any order, `,` or `;` as separator (Excel with a Russian locale saves `;`); NUL bytes are dropped; nothing is ever evaluated (a cell starting with `=`, `+`, `-`, `@` is plain text). A file refused as a whole raises `ImportFileError` with a code: `size`, `encoding`, `header`, `rows` or `format` (not readable as CSV); a batch already decided or missing raises `ImportBatchError` (`stale` → a friendly 409, `not_found` → 404). Specialty, city and district by slug, name or synonym, then the closest name at the search hint threshold. Phone: Tajik numbers only (`+992` and 9 digits; a bare 9-digit number, `00992…`, the old trunk form `8` + 9 digits and `+992 (0) …` all become `+992…`); a phone cell over 200 characters is the error `phone`, never cut. `source_url`: https only, no credentials; stored canonical so the same page is one duplicate and one blocklist entry: IDNA host in lower case without a trailing dot or `www.` (`m.facebook.com` is `facebook.com`), no default port, fragment or trailing slash; the path percent-decoded, `//` collapsed, dot segments resolved and re-encoded with upper-case hex (lower case on instagram.com, facebook.com and t.me, whose profile paths ignore case); tracking parameters (`utm_*`, fbclid, gclid, igshid, si, ref) dropped and the rest sorted. An `http://` page is an error, but is first checked against the blocklist as its `https://` twin, and a phone that is not Tajik is still checked too, so a removed person stores nothing. Imported profiles are created with `is_available = false` and show no availability badge: nobody has said they take orders, so they never match "Свободны сейчас".
26. **Blocklist HMAC:** HMAC-SHA256 with a dedicated `BLOCKLIST_SECRET` (at least 32 characters, on the site only; `render.yaml` generates it) over `blocklist:<kind>:<canonical value>`, not `SECRET_KEY`, so rotating the session key never touches the blocklist. Without it the import (preview and confirm) and approving a removal refuse (fail closed). **It is never rotated:** the values are not kept, so a new key would make every stored entry unmatchable and removed people importable again; a change would need a re-hash plan first.
27. **Privacy of the batch:** a row whose phone or URL is on the blocklist is stored as "blocked" with no data at all, even if the rest of the row is invalid; confirm and discard clear the data of every row, so a decided batch keeps only line numbers, statuses and the created profile ids. Confirms take one advisory lock (also for approving a removal, Task 10) so two of them never pass the same checks at once.
28. **Imports send nothing:** no notifications to anyone, and no admin alert for an import batch either: the admin who uploads the batch is the one who confirms it. Previews nobody decides are deleted after 7 days by the worker's purge, since they hold the file's data.
29. **A future "unclaim"** (giving a claimed profile back to the import state) must never set `user_id` back to NULL on a profile that has responses, reviews or chat threads: unclaimed profiles are assumed to have none (R-018's delete on "Remove my data", feed eligibility). Not built in v1.

**Imported profiles, public side (Task 10)**
30. **"Позвонить"** (R-016): signed-in visitors only; guests see "Войдите, чтобы увидеть контакты" and the number is never in a page a GET renders. Each tap POSTs (`/m/<slug>/call`, CSRF) and reveals the `tel:` link; `call_count` counts one tap per visitor per profile per day (fixed 24 h window). No responses, chat or reviews on an unclaimed profile: the page has no such entry points (no reviews block), and the feed never shows it.
31. **"Удалить мои данные"** (`/m/<slug>/remove-my-data`, `noindex` in the header and the page): open to guests (the person may have no account); contact (one line, up to 254 characters) and message (up to 1000, cleaned like review text: CRLF to LF, NUL dropped, other control characters refused, zero-width and bidi control characters removed) are optional; 5 valid requests a day per IP address. The profile is hidden at once (`auto_hide_removal_request`, a system action) and stays reachable for further requests while hidden (the form then shows no name); a second pending request merges into the first (contact kept or filled, messages joined up to 4000 characters, one alert).
32. **Approve** adds the HMACs of the profile's `source_phone` and `source_url` to the blocklist, deletes the profile with its complaints, claims and work data (R-018), clears the request's contact and message, and logs `approve_removal` (the request) plus `delete_profile` (the profile id); a profile claimed meanwhile is refused (`claimed`, 409). **Reject** (with an optional note) logs `reject_removal`. Filing, approving and rejecting all take the import lock (#27) first, so a guest's request racing an admin's decision waits for it instead of deadlocking.
33. **Lifting an automatic hide:** after a rejected removal or a dismissed `wrong_number` complaint the profile is shown again when its latest hide was any automatic one (a second automatic reason finds the profile hidden already and logs nothing), no `wrong_number` complaint about it is open and no removal request is pending. A hide by an admin always wins.
## R-030 Claim, account deletion, consent, support, PWA and legal pages (week 11, 2026-11-30; Claude's calls, owner confirmed 2026-12-31)
Week 11 (spec `docs/superpowers/specs/2026-11-29-week-11-claim-support-pwa-legal-design.md`, its builder-check answers 1–11). Answer by number.

**Claim «Это я» (Task 1, PR A fixes)**
1. **A draft is deleted only on an actual transfer** (the automatic match, or an admin approve), never when a claim is only filed as pending, so a waiting user keeps their draft. Admin "approve" refuses (`has_profile`) when the user's own profile is not a disposable draft; the admin then uses "approve as duplicate".
2. **"Never published" reads as `published_at IS NULL`** plus no activity at all (no portfolio, reviews, responses, chats, complaints, never chosen): there is no column that records "was published once".
3. **An admin cannot approve while the profile is hidden**, in either the normal or the duplicate path: a hide usually comes from a pending removal request, and approving must not bypass the removal blocklist.
4. **Pending claims are limited to 5 a day per user** (429), because each one alerts every admin; only claims actually filed count.
5. **A repeat click changes nothing:** a pending claim answers "pending", a profile already the user's answers "approved"; no second row or alert.
6. **An admin approve does not need the import to be public**; the user's own path does.
7. **Claim notices carry no admin note**; notes stay internal.
8. **Removal pending blocks a claim:** while a "Remove my data" request on the profile waits, the claim, the admin approve and the duplicate approve all refuse (409), even after an admin unhid the profile.
9. **An admin approve refuses a claimant whose phone is no longer verified** (409, with a warning on the admin card).
10. **Approve as duplicate blocklists the import's `source_url` and `source_phone`** (HMAC, as removal does) and fails closed without `BLOCKLIST_SECRET` (503). This overrides builder answer 2 ("blocklists nothing"): the merged import must never come back with the next scrape.
11. **A transfer rotates the session** (keeping the sign-in time), as any privilege change does (R-011).

**Account deletion (Task 2, PR A fixes)**
12. **Migration 0013** relaxes `ck_requests_client_phone_when_chosen` to "a `master_chosen` request has a phone": completed requests must be able to lose `client_phone` (answer 3). The spec expected no or a small migration; this is the small one. Its downgrade refuses when a completed request has no phone.
13. **The deleted client's address chat messages are deleted** (they repeat the cleared address); all other messages and chat photos stay. Complaints filed on those address messages go with them (cascade).
14. **An anonymised master profile** also loses its slug (it may spell the name), specialties and areas; a claimed import becomes `origin='self'` without source fields. Its stored `display_name` is empty and every page shows `t('chat.deleted_user')` («Удалённый пользователь»), so a Tajik page shows the Tajik words.
15. **All of the user's claims are deleted** (they hold the phone), with no notice; the admin notes on those claims' audit rows are blanked, the rows kept.
16. **The blocklist on deletion uses only the verified phone and the claimed import's `source_url`** (answer 4); a URL that no longer canonicalises is blocklisted as stored. The profile's contact phone and WhatsApp are not added (follow-up).
17. **Kept as others' history or moderation records:** reviews (anonymous), chat text, request descriptions, complaints the user filed (with their text). Cleared: an anonymised master's response messages, removal-request contacts and messages.
18. **Re-sign-in "comes back" to `/account/delete` only via the password form** (it carries `next`); Telegram and Google sign-in land on `/account`, where the user clicks «Удалить аккаунт» again (their session is fresh, so it works). The 15-minute window counts from the real sign-in: session rotations (new master profile, Google link, claim) keep the original time.
19. **A deleted master chosen on an open request:** the client already sees the chosen master as unavailable and can close the request; nobody tells them (review M5). Likewise a hidden `master_chosen` request is cancelled without a notice to the chosen master (M10).
20. **Files are deleted best effort after the commit, inline in the request** (answer 11); failures are logged by kind only. The weekly orphan sweep is a follow-up.
21. **A deletion refused for a missing `BLOCKLIST_SECRET`** alerts the admins once a day per user, naming nobody.
22. **Deletion and concurrent writes are serialised:** deletion locks import lock → profile → the client's requests → user; creating a request, a master profile or a support question takes the user row FOR SHARE and refuses a deleted account.

**Terms acceptance (Task 3)**
23. **The gate is a dependency on every site router**, not app-level or a middleware: the admin panel keeps `require_admin` first and is not gated (own session), nor are `/health`, `/media` and the PWA files. A route-table test fails for any site route without it.
24. **The allowlist is by route name:** the acceptance page, `/terms`, `/privacy` and their `/tg/` pages, sign-out, the language switch, every sign-in step (password, email confirm, forgot/reset, Telegram, Google) and account deletion. Sign-in routes only open a session; the gate checks it on the next request.
25. **`robots.txt` and `sitemap.xml` are gated** (the stricter choice; harmless for crawlers, who are never signed in).
26. **A takeover forgets the old consent:** a Google takeover of an unproven sign-up and a password reset of an unconfirmed account clear `terms_*`, so the real owner accepts for themselves. Linking Google needs the current terms.
27. **Tests:** accounts made in tests accept the current terms by default; the gate's own tests opt out with the `terms_unaccepted` mark.

**Support «Задать вопрос» (Task 4, PR B fixes)**
28. At most one `admin_alert` per support thread in 10 minutes (as chat), so a talkative thread does not flood the admins' Telegram.
29. The "10 reply emails a day per thread" limit covers every reply notice, to a user or a guest, on any channel; over it the reply is stored and shown to a signed-in user, nobody is told, and the admin sees a notice.
30. An admin cannot reply to a closed thread (409; closed is final); a guest question nobody answered in 7 days closes unanswered and the guest asks again.
31. A signed-in user's reply notice is a link without the text (as chat); only the guest email carries the reply text.
32. A guest's reply email is in the page language at the time of the question (`support_threads.guest_locale`).
33. The guest always sees the same "sent" answer, so the page never tells whether that email already had a thread.
34. A guest opening a thread URL is sent to sign-in (as chat); another signed-in user gets 404.
35. The admin thread page also opens closed threads, read-only (for the audit links); the list shows only open ones.
36. Polling slows from 10 s to 60 s after 2 idle minutes (as chat) and does not run on a closed thread.
37. Deleting an account also deletes guest threads asked with its email (the deleting person controls that mailbox).
38. **The guest form limit is 10 a day per IP** (Tajik carriers put many people behind one IPv4 address, CGNAT) **and 3 a day per email** (NFKC-normalised, trimmed, lowercased); owner's call on review M5, overriding the spec's 3 per IP.
39. Until an email provider exists (PRODUCT_RULES A4) a reply to a guest is stored, the admin sees «письмо не отправлено (почта не настроена)», and nothing reaches the guest.
40. Migration 0014: the `support_reply` event, the `support_thread` audit target, `guest_locale` and partial unique indexes (one open thread per user and per guest email).

**PWA (Task 5)**
41. The PWA routes (`/manifest.webmanifest`, `/sw.js`, `/offline`) have no dependencies at all: no gate, no database, nothing user-specific.
42. Manifest: name and short name "UstoiMan", `start_url` `/?source=pwa`, standalone, theme and background `#FFFFFF` (variant 11), `theme-color` `#151515` in dark mode; the link has `crossorigin="use-credentials"` so the language cookie reaches it; icons 192, 512 and 512 maskable, a yellow «U» on `#111111` drawn by `scripts/make_icons.py` (Pillow) and committed in `app/static/icons/`.
43. Service worker: cache `ustoiman-<first 7 of APP_COMMIT or RENDER_GIT_COMMIT>` (fallback `app.__version__`); pages load CSS/JS as `/static/...?v=<same version>` (the `versioned` filter), so a deploy changes the URLs; precaches `/offline` and the core CSS/JS under those URLs; `/static/` stale-while-revalidate, storing full 200s only (a failed cache write never fails the request); page navigations go to the network and fall back to the cached `/offline`; nothing else is handled or cached, never a non-GET or `no-store` response; old caches are deleted on activate.

**Legal pages and polish (Task 6)**
44. **The legal texts are Claude's Russian drafts**, each page marked «Черновик. Текст будет проверен юристом.» (E2): operator «владелец сервиса UstoiMan (физическое лицо), г. Душанбе» until a business is registered (then the name or entity goes in); contact and privacy email `dushanbegreen@gmail.com`, also shown in the footer. Hosting worded so it holds for staging and the week 12 VPS: servers and database in the EU (Germany), Cloudflare R2 for photos, Sentry without personal data, backups kept no longer than 14 days (the production policy); the exact providers go in at the week 12 move (follow-up). A removal request deletes the profile only if the check confirms it; after account deletion the complaints filed and request descriptions stay without name or contacts; guest support questions are kept until deleted on request or with the account. **For the lawyer to check**, including the reference to Law No. 1537 of 3 August 2018.
45. **The privacy policy lists every technical cookie** (session, form protection, language, a 10-minute Google sign-in cookie) rather than "session cookie only" as the brief put it: that is what the site actually sets. No ad or analytics trackers.
46. **Tajik legal pages are `/tg/terms` and `/tg/privacy`** (as the SEO pages): the URL names the language and the cookie follows it; they show the Russian text (marked `lang="ru"`) under a Tajik note that the translation is coming. Footer and sign-up links point at the pages in the current language. The Tajik translation is a follow-up (owner or lawyer).
47. **The terms' content rules are the complaint reasons** (C7 plus `wrong_number`); review rules are C6; no payments pass through the site.
48. **`TERMS_VERSION` is `2026-12`:** everyone who accepted the placeholder pages under `2026-11` is asked again on their next request, now that the real texts exist. The edition date on both pages changes with it.
49. **The sign-up box's label links both texts** («Я принимаю условия использования и политику конфиденциальности UstoiMan»), the words around the links as separate keys so each language keeps its word order. The claim and "remove my data" pages link the privacy policy.
50. **An impossible path id is the site's 404 page** (not a number, below 1, past the column's range) for a page load or a form post; HTMX and JSON clients and bad form or query values keep FastAPI's 422.
51. **Rate-limit counters are purged after 30 days** (window start) by the periodic purge; the longest window in use is one day.
52. **Chat mark-read writes only when the marker is at least 30 s old or a message came after it**, so an idle open tab polling every 5 s costs no writes; unread marks and the notification throttle stay exact.
53. **A withdrawn master keeps a link to their read-only chat:** "My responses" lists withdrawn responses whose thread has messages (without request details when the request is no longer available), and the request page links the thread while the request is still open in their feed.

## R-031 Security audit, email, production VPS and backups (week 12, 2026-12-03; Claude's calls, owner confirmed 2026-12-31)
Week 12 (spec `docs/superpowers/specs/2026-12-03-week-12-audit-prod-backups-launch-design.md`, its builder-check answers 1–4). The owner approved the plan («Остальное ок», «почту подключим»); the details below are Claude's calls. Answer by number. PR A's detailed decisions are in `docs/SECURITY_AUDIT.md`, «Decisions for R-031 (PR A)» 1–17 (cited below as A1–A17); lines 21–26 sum up the main ones.

**Email (Task 2)**
1. **SMTP through the standard library, provider Brevo** (free tier, 300 emails a day, EU company): no new dependency, the provider can be swapped by settings (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_SECURITY`, `EMAIL_FROM`, `EMAIL_REPLY_TO`). STARTTLS is required (never plain text); timeout 10 s; errors are logged by type only and never raise. Closes PRODUCT_RULES A4 and audit a1 C1. Brevo is a new data processor, named in privacy §6.
2. **Sign-up, confirmation and reset emails are sent after the response** (`BackgroundTasks`), not inside the request and not as a job: a send inside the request would let response timing reveal whether an account exists, and a job would store the raw one-time link in the `jobs` table and the backups. Trade-off: a crash between the answer and the send loses that email; the user presses "send again". Notification emails stay worker jobs.
3. **Email links and the Google `redirect_uri` are built from `SITE_URL`**, never from the request's Host (a1 M2, a3 M2).

**Startup checks (Tasks 2–3)**
4. **Production refuses to start with unsafe settings**, and the checks are per service: the site needs SMTP, `ADMIN_CODE_SECRET`, `BLOCKLIST_SECRET` and R2; the worker needs SMTP, `ADMIN_CODE_SECRET` and R2 (its jobs delete photo files); the bot needs nothing extra. Production storage fails closed: without R2, `get_storage()` raises instead of falling back to a local disk, where a delete would "succeed" and leave the photo public in R2 (PR B review C1). Every process checks `SECRET_KEY` (≥ 32 bytes, not the example), `SITE_URL` (https, not local), `ALLOWED_HOSTS` (no `*`, contains the `SITE_URL` host) and R2 when uploads are on. Messages name variables, never values. The old "unconfigured" sender stays as a safety net that logs no address or link.
5. **`APP_ENV=development` (also the default) is refused when `SITE_URL` is a public https address** (a1 I3): a production `.env` without `APP_ENV` fails closed. A dev server behind an https tunnel needs `APP_ENV=staging`.
6. **Production refuses `CLIENT_IP_HEADER`** unless `TRUST_CLIENT_IP_HEADER=1` (a1 M3).

**DNS, storage and hosting (builder answers 1 and 4)**
7. **The ustoiman.tj zone moves to Cloudflare DNS (free); the site's A/AAAA records are DNS only (grey cloud)**, so visitors reach Caddy directly, R-019 holds and `CLIENT_IP_HEADER` stays empty. Brevo's SPF, DKIM and DMARC records go in the same zone. If the .tj registrar cannot change nameservers, the fallback is the bucket's `r2.dev` URL (Cloudflare rate-limits it) and records at the registrar; then the privacy text's media address changes and `TERMS_VERSION` is bumped.
8. **Photos are served from `https://media.ustoiman.tj`**, an R2 custom domain; `R2_PUBLIC_URL` feeds the CSP and the startup checks. No `www.` site.
9. **Production buckets (media and backups) use R2's EU jurisdiction**, so privacy §6 says "EU" truthfully. Each token opens one bucket; none can delete a bucket.
10. **Hetzner CX22 in Germany, Docker Compose, Caddy 2 with automatic HTTPS**; services `caddy`, `web`, `bot` (webhook), `worker`, `db`, `backup`; only Caddy publishes ports; the domain is the single setting `SITE_DOMAIN`.
11. **The image is built on the VPS from git** (no registry); `deploy.sh` pulls, builds with `APP_COMMIT`, backs up, migrates in a one-off container and only then restarts. A registry-based deploy (GitHub Actions → GHCR) is a followup. Rollback is "revert the PR and deploy"; `deploy.sh` cannot check out an older commit because it pulls first.
12. **Trusted proxy = the compose network's fixed subnets** (`172.30.0.0/24`, `fd00:30::/64` in `FORWARDED_ALLOW_IPS`); Caddy has no `trusted_proxies`, so a forged `X-Forwarded-For` is replaced (a1 I1). Audit a3 M5's suggestion of `trusted_proxies` in Caddy is declined on purpose: Caddy is the edge.
13. **IPv6 on the compose network (needs Docker 27+)**: without it Docker forwards IPv6 visitors from the gateway address and they would all share one rate-limit key.
14. **Docker logs stay on the VPS disk, rotated** (`local` driver, 5 × 10 MB per container) **with every access log off** (uvicorn `--no-access-log`, no Caddy access log) **and Caddy's error log stripped of the request** (no visitor IP, URI or headers; Go's `http.stdlib` messages dropped; checked live on a 502). This **softens BRIEF §7** ("logs never on disk") so the owner can still debug; the logs hold app messages only, never tokens or visitors' addresses from request lines.

**Backups (Task 4, builder answers 2 and 3)**
15. **Postgres only**: nightly `pg_dump -Fc`, encrypted with `age` (public key on the server, private key generated on and kept by the owner, never on the server), in the R2 EU backup bucket, kept 14 days by the date in the key name, never the newest. The `backup` container turns `unhealthy` after a failed night or when the last good backup is more than 26 hours old. Photos rely on R2's durability; the loss scenarios are residual risks in `docs/SECURITY_AUDIT.md`; a photo copy job is a followup.
16. **Schedule: the compose service `backup` runs a loop at 03:00 Asia/Dushanbe (22:00 UTC)**, not host cron: nothing to set up on the host, it restarts with the stack, gets only the backup settings, and a failed night shows as `unhealthy`. Key names are in UTC. A backup is also taken before every deploy.
17. **The backup token is R2 "Object Read & Write" on its bucket only**: R2 has no write-only token, and pruning needs list and delete. Because it can delete backups, only the `backup` service gets it: compose blanks `BACKUP_*`, `AGE_RECIPIENT` and `POSTGRES_PASSWORD` in `web`, `bot` and `worker` (PR B review I1). The owner's restore uses a separate read-only token.
18. **Restore test: run locally against MinIO** (Chainguard image pinned by digest; MinIO no longer publishes on Docker Hub) with throwaway keys, recorded in `docs/LAUNCH.md` §15. **The owner's restore test on real R2 after the first production backup is a mandatory launch step** (LAUNCH.md §12).
19. **Production starts with an empty database**: reference seed plus the CSV import; no demo accounts or staging data (the demo command refuses production).

**Privacy (Task 5)**
20. **Privacy §6–7 name the production providers**: Hetzner (Germany) with Postgres on the server, Cloudflare R2 (EU) for photos at `media.ustoiman.tj` and for nightly encrypted backups kept 14 days (the newest is never deleted, so if backups stop it stays until the next one), Brevo (EU) for email, server logs rotated with no access log. Edition date 3 December 2026, `TERMS_VERSION` `2026-12-launch`: everyone accepts again. Updates R-030 #44 and #48.

**Audit decisions (Task 1, from the triage)**
21. (A1) **One review per author–master pair counts toward the rating and the review count** — the newest; older ones stay visible. No completion delay (it would hurt same-day jobs) (a2 I1).
22. (A2) **Request limits: 5 created a day per user (counted on success), 10 a day per IP, at most 10 open requests per client**; friendly 429/409, no notification jobs on refusal (a2 I2, a3 I1).
23. (A5–A7) **Portfolio photos soft-deleted more than 30 days ago are purged** with their files by a periodic job; chat and request photos are cached for a day, not "immutable"; hiding a chat message deletes its photo files (a2 I3, a3 I4).
24. (A4) **At most 20 automatic hides a day** (removal requests and `wrong_number` complaints together); past it, requests queue for an admin without hiding and the admins get an alert (a3 I5).
25. (A3) **IPv6 rate limits key on the /64**, through one helper used by every IP limiter (a3 I5, a2 M4).
26. (A11–A13, A17) **Telegram linking finishes on the site, by code**: the bot's "Yes" no longer links; it sends an 8-digit code (10 minutes) to that chat, and the signed-in owner of the link types it on the page where the link started. 5 wrong codes burn the link. The phone request comes after linking (a1 I2, a3 M4). The forwarded Telegram sign-in link (a1 M4) is accepted as a residual risk.

**PR B review fixes**
27. **Sign-up, resend and forgot-password accept only addresses the SMTP sender accepts** (plain ASCII, the `mailbox_address` rule): a Cyrillic or other non-ASCII address gets a friendly ru/tg message on the form instead of an account that never receives its confirmation (review M7). Sign-in keeps the looser check, so nothing stored earlier is locked out.
28. **`deploy.sh` checks more than the site**: a stopped `db` whose data volume exists is started and backed up (only a server without the volume skips the backup), and after the switch `bot` and `worker` must be running and not restarting (review M2, M4).

## R-032 Launch preparation while the server and the domain wait (2026-12-31; Claude's calls, for the owner to confirm)
The owner: «Подготовь все, покупка и настройка сервера и домена пока задержится». Answer by number.
1. **A failed or missing nightly backup alerts the owner through a monitoring service** (healthchecks.io style, `BACKUP_PING_URL`, optional): the backup container calls a URL after every night, `/fail` after a bad one. Chosen over an alert from our own worker because it also notices a dead server. The service receives no site or user data, only the call itself; the URL is a secret and only the `backup` service gets it.
2. **At most 4 password hashes run at once** (audit a1 M7): each takes 64 MiB, so a burst of sign-ins could fill the 4 GB server. The rest wait their turn.
3. **`deploy.sh --commit <version>` rolls back in one command**: it builds the older commit, backs up and switches, never touches the schema, refuses when newer migrations exist (`--allow-newer-schema` overrides) and always returns the checkout to `main`. A PR with a migration is never reverted on GitHub (the revert deletes the file and the next deploy fails); it gets a forward fix. Updates R-031 #11.
4. **`deploy.sh` validates the Caddyfile before the switch and restarts Caddy when it changed**: Compose does not notice a changed mounted file, so the new settings would not have applied.
5. **`deploy/server-setup.sh` sets up the server** instead of commands typed by hand. Root sign-in is switched off last, after the owner confirms that the new user can sign in, so a failed run can always be repeated. It also fixes the guide: the SSH settings file is now `00-ustoiman.conf`, because sshd keeps the first value it reads and the cloud image's `50-cloud-init.conf` could have kept password sign-in on. It adds 2 GB of swap for the image build.
6. **`deploy/env.sh` creates and checks `.env.prod`** (`new`, `check`, `live`); `live` signs in to the mail server, asks Telegram for the bot and writes a test file to each R2 bucket. It prints names and outcomes, never values. The owner may prepare the file on their own computer, outside the repository, before the server exists.

## R-033 Bans, request limits, a secret admin address and closed ports (2026-12-31; asked for and planned with the owner)
The owner: «проверить и закрыть все лишние порты, … ограничить обращений и давать бан тем кто обращается к путям используемым для входа». The owner chose the scope of the bans, their length and the secret address.
1. **Scanners lose the whole site.** Three requests in 10 minutes for pages this site never had (`/wp-login.php`, `/.env`, `/phpmyadmin`, any `*.php`, …; the list is in `app/core/guard.py`) ban the visitor (item 3 says who that is). `/login`, `/admin` and `/.well-known` are not on the list.
2. **Password guessers lose only the password sign-in.** 20 wrong passwords from one address in an hour, or 5 wrong passwords or codes in the admin panel, close it: site failures close `/signin`, admin failures close `/admin/signin`, `/admin/code` and `/signin`. Site failures never close the admin panel, or a neighbour on the same address could lock the owner out. Telegram and Google sign-in and the rest of the site keep working, because one mobile operator address serves many people. Attempts refused by a limit do not count, so attacking somebody's email never gets its owner banned.
3. **A ban looks at the address and the browser together, not at the address alone** (the owner, 2027-01-01: «Бан настрой на ip + mac адрес, … не блокирует только из-за ip»). A site never sees a MAC address: it does not leave the visitor's local network. The browser mark does that job: a signed cookie, `mc_known`, 90 days, with a random id and an HMAC of the account that signed in (`app/services/known_browser.py`).
   - **Whole site:** on a banned address a browser without a mark sees a page with "Продолжить"; pressing it sets the mark and lets the person in. A program gets a plain 403. A marked browser that scans is banned itself: its neighbours are not touched and it gets no button. The button does not stop a person who scans by hand and presses it, or a robot written for this site; the site ban only saves the site from robots, and those pages do not exist anyway. A browser that refuses cookies cannot get past the button and waits for the end of the ban, an hour at most.
   - **Password sign-in:** a browser may still sign in to the account it signed in to last (of several people sharing one phone, only the last one), and its wrong passwords do not count against the address. Any other account is refused until the ban ends, so an attacker's own account does not help. The button does not open the password sign-in, or a guesser would press it too: a new browser on a banned address uses Telegram or Google.
   - **Admin panel, the exception:** its ban still goes by address alone. In production only a browser that knows the secret address (item 9) can reach that form, so a neighbour cannot cause it. On staging the key is empty, so there a neighbour can.
   - **The owner's browser**, having opened the secret admin address, passes every site ban.
   - The privacy page lists the cookie. Its edition and `TERMS_VERSION` stay: it is one more technical cookie, with no new use of anyone's data.
4. **A guesser's ban lasts 1 hour, then 24 hours, then 7 days; a ban from the whole site always 1 hour.** The owner first chose the three steps for both and agreed to the hour on 2027-01-01, after the review showed that anyone on a shared operator address can cause a site ban with three requests. The steps start over 30 days after the last ban.
5. **Only a hash of the address is stored**, at most 30 days, as the privacy page already says; no new terms version. A banned browser is stored as a hash of its random id. Banned visitors therefore cannot be listed, only counted or lifted (`python -m app.cli bans count`, `bans lift --ip <address>`).
6. **Only public addresses are banned or limited by the guard.** A private address means the site sees its own proxy, and a ban would close the site to everyone. If the database does not answer, nobody is banned.
7. **Requests a third site caused are not counted** (`Sec-Fetch-Site`, or a request for a picture): a hidden picture on another page must not get our visitors banned. A scanner can send those headers too; it then only keeps getting 404. `robots.txt` tells search robots to skip the scanner paths.
8. **600 requests a minute from one address, 120 for the search** (closes audit a3 M7 for the site). Static files and health checks are not counted. The counters are in memory: the site runs one process.
9. **The admin sign-in has a secret address in production**, `/admin/enter/<ADMIN_ENTRY_KEY>`. Until a browser has opened it, the sign-in pages are an ordinary 404. The browser is remembered for 30 days and again at every sign-in. The password and the Telegram code are still needed. Staging leaves the key empty and works as before. With the form hidden, audit a1 M6 matters little.
10. **The server opens only SSH, 80 and 443.** `server-setup.sh` refuses everything else, lets only `ustoiman` in by SSH and bans SSH guessers with fail2ban (the same three steps). `deploy/check-ports.sh` proves it on the server and from outside. The Hetzner firewall with the same ports is a second layer.
11. **`/docs` and `/openapi.json` exist only in development and tests**; staging showed them to everyone.
12. **Not covered:** an attacker with many addresses is slowed, not stopped (the limit per email and the Telegram code remain), and a large DDoS would need a proxy such as Cloudflare in front, which R-019 leaves out for now.

## R-034 Search by trade, ways out of dead ends (2027-01-01; owner confirmed items 1 and 9)
From the site audit of 2026-12-31, part "broken, fix first". The owner supplied the first patch and answered «1-3 - Да» on 2027-01-01.
1. **A trade name finds masters of that trade only (changes R-025).** When the text, or one word of it, names a specialty (similarity 0.6 or more), a master matches by having that specialty, or by saying nearly the same word (0.8 or more) in their own name or headline. A word in the profile text or the name of the direction is not enough: «Сантехника» is the direction of pipe installers too. Reason: «сварщик» found a bricklayer, a tiler and a roofer through the shared ending «-щик».
2. **Every other word must match at 0.5** (was 0.4), so «сантехник Ахмад» needs both the trade and the name.
3. **Words like «починить», «замена», «установка», «срочно», «усто» are skipped** when the text has other words: they say nothing about the trade. Two forms of one word («крышу», «крыша») count as the same word. A word that is at least as close to a place name is a place: «Дарвоз» is not «ворота». The chip "search only in…" and the prefilled request use the same reading of the text as the search itself.
4. **Job phrases** («течёт крыша», «поклеить обои») are specialty synonyms in the seed, in Russian. Tajik trade words are still to be supplied by the owner.
5. **An empty result offers a request** with the text, the trade and the city already filled in (through the sign-in too), the number of masters in the whole country, and up to 4 other specialties of the same direction that have masters in that city.
6. **Unknown addresses show the site's 404 page** instead of raw JSON, with a search field, "Home" and "All masters". `/admin` without an admin session answers with the very same page, so R-029 #3 (the panel is never revealed) holds; a test compares the two.
7. **The home block says «Новые мастера», newest first, until 8 visible masters have a rating** (enough to fill it, counted within the chosen city and "available" filter); then it switches by itself to «Лучшие по рейтингу» (R-028).
8. **Telegram and Google sign-in return to the page the visitor came from.** The sign-in page keeps the address in a cookie for 15 minutes (`mc_next`), checked again when it is read. If Telegram opens the link in its own browser, that browser has no cookie and the account page opens, as before. Registration by email returns there too: the address travels in the confirmation link, so it works from another device.
9. **The 15 screen mockups of 2026-12-31 are the new look of the site**: colours and fonts of variant 11 (R-014) with the layouts of the mockups. They are built in five PRs: type scale, header, bottom bar and master card; home and results; profile and gallery; request in 3 steps and sign-in; the master's side.
10. **The number of completed requests is shown** on the master's card and profile, from the first one (audit part 2, item 4). It counts requests finished through the site only.
11. **A request without responses tells the truth** (item 5): how many masters have it in their feed now, or that no suitable master is there yet. It does not promise a message when one appears, because the site sends none; the client is notified about a response, as before.
12. **Words agree with numbers in Russian** (item 9): a text writes the three forms as `{n} {n|год|года|лет}`. Tajik needs no such forms.

## R-035 The frame of the site from the mockups (2027-01-01; the look is approved in R-034 #9, the details below are Claude's)
First of the five design PRs.
1. **Phones get a bottom bar**: Главная, Поиск, Заявка, Чаты, Профиль. A master has «Лента» instead of «Заявка», because a master answers requests far more often than they write one; a new request stays one tap away in the account. There is no bar inside a conversation: the message field needs that place.
2. **«Чаты» is a new page** (`/chats`) with every conversation of the user, as a client and as a master, newest first, and a yellow dot for unread ones. Before, a conversation could be reached only through its request. «Профиль» opens the account; a guest is asked to sign in there.
3. **The theme can be chosen** in the footer: as on the device (default), light or dark. It is kept in a cookie, `mc_theme`, which the privacy page names together with the language. The edition and `TERMS_VERSION` stay: the cookie only remembers a setting.
4. **One type scale**: text 14/20, small text 12/16, fields 16 px (iPhones zoom in on smaller ones), main buttons 48 px high and other targets 44 px.
5. **A master's card is three photos, the name and one line**: trade, place, experience. A rating and completed requests go on a second line once there are any. The headline appears only when the search found the master by it. «Не принимает заказы» is shown as the exception; taking orders is the normal state and is not repeated on every card.
6. **Icons are one file**, `app/static/icons/ui.svg` (Phosphor, MIT), used through `partials/icons.html`.
7. **Wording** (audit part 2, item 8): «профиль» instead of «анкета», «проект» instead of «коллекция» (Tajik «лоиҳа»). The terms and the privacy page still say «анкета»; they change together with the rule about prices, so that people accept a new edition once.

## R-036 Home, results and empty result from the mockups (2027-01-01; the look is approved in R-034 #9, the details below are Claude's)
Second of the five design PRs.
1. **The search asks two things in one frame, what and where**, the same on the home page and above the results. The list of 70 specialties is gone from the home page; it stays among the filters.
2. **All 12 directions are tiles** with a short name; the full name stays in the title and in the filters. The mockup shows 9 and a link "all 12"; twelve fill the rows on every width, so the link is not needed. The photos are public domain (`docs/demo_photo_credits.md`), for «Сварка» and «Двор и сад» there is an icon until the owner supplies photos: a file `app/static/categories/<slug>.webp` (360×432) is enough.
3. **The quick filters by city stay** above the masters (the owner asked for them, R-028); the mockup does not show them. The number of masters and their order do not change.
4. **The heading of the results names the trade and the place** («Сантехник — Душанбе») instead of «2 плиточника в Душанбе»: the catalog has no plural and case forms, and Tajik would need its own.
5. **Filters are a sheet on phones and a column on computers**, one specialty and one district at a time as before, not the tick boxes of the mockup. The sheet is the browser's own (`popover`), without a script; an old browser shows the filters in the page.
6. **New filter «Есть фото работ»** (`photos=1`), from the mockup.
7. **The text of the search is not repeated as a chip**: the field shows it and has a "clear" button.
8. **The mockup's «Сварщиков в Душанбе пока нет» is «Сварщик — Душанбе: пока никого нет»** for the same reason as item 4. It is said only when a trade or direction and a place are the whole search; when a name, a second trade or a filter emptied it, the page says «Пока никого не нашли» and offers to reset the filters. The text promises only what happens: an open request is in the feed of every matching master, new ones too.
9. **The price line of the mockups comes with services and prices**, not here.
10. **The home page has a description and Open Graph tags** for search engines and messengers.
11. **Words from the mockups:** the filter is «Свободны сейчас» (was «Принимают заказы сейчас»), as the quick filter on the home page already said; the block of masters is «Лучшие мастера» (was «Лучшие по рейтингу», R-034 #7). Its order is the same.

## R-037 Services and prices in a profile (2027-01-01; the rules are the owner's, items 7-10 are Claude's)
Site audit part 2, item 3.
1. **A line is a service in the master's own words** (up to 60 characters) and a price: "from", exact, by agreement or free. The sum, in somoni, and its unit belong to the first two only.
2. **Units:** whole job, m², running metre, piece, hour and the new **day**, which requests and responses get too.
3. **Up to 20 lines in the master's order.** Buttons move a line up; no drag and drop, so it works without a script.
4. **A step of the wizard after the specialties** (3 of 6) that can be skipped; later the same form is in the editor.
5. **The block «Услуги и цены» follows the works**, for guests too, and is hidden when empty. The card in the results has one line: the service that matches the text, else the first.
6. **No filter, sorting or average by price.** The names of the services are in the search text. A word that names a trade still finds only masters of that trade (R-034 #1): «смеситель» finds plumbers, not a handyman who lists «Замена смесителя».
7. **A price is a guide, not an offer** (terms §3). The texts say «профиль» instead of «анкета», like the site; `TERMS_VERSION` is `2027-01`, so everyone accepts once more.
8. **Suggested service names of the mockup are not built:** they need a list of usual works per specialty that the owner has not given.
9. **Deleting the account deletes the lines**, also when the profile is kept without personal data.
10. **Rolling the migration back** turns a price per day in a request or a response into "by agreement": older versions have no such unit.
11. **A draft with a price list is not replaced automatically** when its owner claims an imported profile with «Это я»; an admin looks at it, as with a draft that has a portfolio.

## R-038 Profile and gallery from the mockups (2027-01-01; the look is approved in R-034 #9, the details below are Claude's)
Fourth of the design PRs.
1. **Works come first**, two in a row with the photo to the edges on phones; contacts, prices and words about stand beside them on computers and after them on phones. Reviews are last.
2. **The facts under the name are only what the site knows**: experience, number of projects, completed requests from the first one, a phone confirmed through the bot (when it is the one shown). An unclaimed profile has none, only «Не подтверждено мастером».
3. **On phones a contact bar takes the place of the site's bar**, as drawn: «Позвонить» and one messenger (Telegram, else WhatsApp). A guest gets «Войдите, чтобы увидеть контакты», because the numbers are for signed-in people. The owner keeps the usual bar.
4. **«Отправить заявку» and «Хочу так же» of the mockups are not there yet:** a request to one chosen master is the owner's decision (site audit part 2, item 1). Decided and built: R-044.
5. **"Share"** opens the phone's own menu or copies the link; the button is shown only where that works.
6. **The gallery** has arrows, a counter and thumbnails on black. Without a script the photos still scroll and the thumbnails are links.
7. **The picture of a shared link is the first work**, in full size, then the avatar.

## R-039 The owner's icons over the whole site (2027-01-01; the sheet is the owner's, the places below are Claude's)
Fifth of the design PRs, by the sheet «Иконки · весь сайт».
1. **An icon stands for one thing** wherever it appears: account, requests, feed, responses, chat, support, contacts, sign-in, portfolio, reviews, reports, not found, offline. The words stay beside it; an icon alone always has a spoken name.
2. **Sizes of the sheet:** 24 px in menus and icon buttons, 20 px in buttons, fields and facts, 16 px in chips and status labels. The call button has the filled phone.
3. **Messages carry a sign**: a tick for what is done, a triangle for what needs attention, an exclamation mark on red for a refusal, "i" for the rest. A failed Google link was yellow like a success; it is red now.
4. **Links back** are an arrow and words, 44 px high, without the underline.
5. **"Show the password"** is the eye in the field on sign-in, registration, confirmation and reset. It needs a script and is hidden without one; the field turns back to dots before the form is sent.
6. **Not used, because the site has nothing for them:** drag, more, expand, loading, sort, small arrow down, language, settings, the bold pin (list in `tests/test_icons.py`).
7. **Fixed on the way:** the mark of unread chats in the bottom bar was a thin line, not a dot.

## R-040 Choosing a master, taking a request down, the sign-in page (2027-01-01; items 6 and 7 are the owner's audit part 2, the details are Claude's)
Sixth of the design PRs, first half of "request in 3 steps + sign-in".
1. **One «Выбрать» button per response**, then a page of its own: this master, their price and message, the client's phone, and what happens to the other masters. The choice is made only there. A response that is gone meanwhile shows the request with a word about it.
2. **One «Снять заявку»** instead of «Закрыть» and «Отменить». It opens two reasons: not needed any more, posted by mistake. Both are stored as before (`client_closed`, `client_cancelled`), so nothing changes in the database; people see one status, «Закрыта»; a moderator sees the reason. Masters who already responded still see the request, marked as closed.
3. **A client reads «Цена мастера»** above a response's price; it said «Ваша цена».
4. **Sign-in by the mockup:** Telegram first, then Google, then the email form; on computers a photo stands beside it (CC0, `docs/demo_photo_credits.md`).

## R-041 A request in three steps, sign-in last (2027-01-01; item 7 is the owner's audit part 2, the details are Claude's)
Second half of "request in 3 steps + sign-in".
1. **Three steps in one form:** what, where and when, budget with a summary. One page switches between them, so the phone's "back" goes one step back and nothing reloads on a slow connection. Without a script the steps follow each other as one form.
2. **A guest fills in everything; the sign-in comes with "publish".** The checked request is kept for 24 hours in `request_drafts`. The browser holds a random key in an HttpOnly cookie, the table its hash. After the sign-in the request is shown again and **the client publishes it**: nothing is posted by opening a page. Another browser, or a new request in the same one, does not show it, and signing out deletes it. At most 50 drafts a day from one address. The answers also stay in the tab itself (`sessionStorage`), so a reload or "back" does not lose them; publishing clears them.
3. **«Подойдёт»** names up to three trades found in the description, by the same catalog as the search. None is ticked for the client: a wrong guess would send the request to the wrong masters.
4. **The address is not asked for any more** when posting, as in the mockup: nobody saw it anyway. Until the first response it can still be written down on the request's own page; the chat's «Отправить адрес» needs it, so that button must learn to ask for the address (next PR, the chat).
5. **Differs from the mockup:** photos are added after publishing, as before. Uploads from people who are not signed in would open the storage to anyone.
6. **Privacy page:** the cookie and the 24 hours are named. The edition and `TERMS_VERSION` stay: it is one more technical cookie, and the data is what the person is about to post.

## R-042 The master's own pages (2027-01-01; approved by the owner as mockups, the details are Claude's)
1. **An entrance page `/for-masters`**: what a master gets, the steps, what it costs, one button. «Стать мастером» leads there from the home page, the menu and the account; guests and search engines can read it.
2. **The editor is a list of sections** with what each one says now: main things, trades, services and prices, area, contacts, portfolio. One section is one page; saving returns to the list. Before, it was one long page of forms.
3. **Trades are chosen by search**, by name or by the everyday words of the catalog («кафель» finds the tiler). The chosen ones stand below, with a mark for the main ones. The full list stays under «Все специальности»; it is the form itself, so everything works without a script and the server checks the same limits (10 trades, 3 main).
4. **A request's own page shows the request first**; the form to change it opens by a button.
5. **Known and accepted:** a guest who opens `/for-masters` and then signs in with Telegram lands in the wizard, even with a request waiting in another tab (the request is kept for 24 hours). The page is one address for both languages, so search engines see the Russian one.

## R-043 The chat and the feed by the mockups (2027-01-01; approved by the owner as mockups, the details are Claude's)
**Chat**
1. **It fills the screen:** on phones its own top stands in for the site's header, and one row at the bottom has the camera, the message and "send". The top has the other person, their trade and a call button. The number is shown only to those who could see it already: the master's to the client, the client's only to the chosen master.
2. **The yellow line names the request.** The client has «Выбрать» there, which opens the page of R-040; the choice is made only on that page.
3. **«Отправить адрес» asks for the address.** The field has the request's own address when there is one; the client can correct it. What is sent becomes a message and is not written into the request. Only to the chosen master, as before (BRIEF §4.6); the mockup draws the button before the choice too.
4. **Photos are sent as soon as they are chosen**, text typed meanwhile stays. A message that did not arrive says so and stays in the field. With a keyboard Enter sends and Shift+Enter starts a line.
5. **Differs from the mockup:** «Пожаловаться» stays under every message of the other side.

**Feed**
6. **Chips** «Все», «Срочные», «С фото», «С бюджетом», one at a time, and checkboxes for the master's own trades and districts: beside the list on computers, in a sheet on phones. They only narrow the feed. A request for a whole city counts for each of its districts.
7. **A card** has the text, the first photo and two buttons; «Готов взяться» goes straight to the response form, where message and price can be added.
8. **«Добавьте ещё работы»** is shown on computers to masters with fewer than five projects.
9. **Differs from the mockup:** the title of a card is the trade, because a request has no title of its own; the menu stays in the site's header (R-035), not in a column on the left.

## R-044 A request to one chosen master (2027-01-01; the owner said yes to item 1 of the site audit, part 2; the details are Claude's)
1. **«Отправить заявку» on a profile and «Хочу так же» on a project** open the usual three steps (R-041) for this master. The form names them, offers only their trades, and «Хочу так же» starts the description with the project's title. A guest signs in at the end, as with any request.
2. **Only that master sees the request:** not in other masters' feeds, by its address, in a response or a report. Trade and district do not decide here: the client chose the person.
3. **The master** is told «Заявка лично вам» and sees the mark «Лично вам» in the feed; the feed's filters by trade and place keep it in sight. These notices have a limit of their own, 20 a day, apart from the 20 ordinary ones. Response, chat, choice, completion and review stay as they are.
4. **No answer:** the client can press «Показать всем мастерам» at any time. The page says that the text and the photos will be seen too. The request becomes an ordinary one, its 30 days start anew and it comes to the top of the feed (the feed goes by the day a request was opened, so a reopened one comes to the top too); the matching masters are told, the first master keeps it and is not told twice. The site never does this by itself. There is no "decline" button yet. While a moderator hides the request the button is not there.
5. **The button is missing** on an unclaimed profile, on one that takes no orders now, and on one's own. If the master stops taking requests while the form is open, the page says so, also next to any other mistake, and posts nothing; pressing again posts an ordinary request.
6. **When the master's profile is deleted, the request stays private** (`direct_only` is a column of its own); the client is told to show it to all.
7. **Limits** are those of any request: 5 a day, 10 open; and one open request from a client to the same master. A moderator sees whom it was sent to, also after it was shown to all.
8. **The bar on phones** is «Позвонить» and «Отправить заявку», as drawn (changes R-038 #3): the messenger stays with the contacts on the page, and in the bar of a master who takes no orders now. For a guest the first button is «Контакты» and leads to the sign-in.
9. **Going back to a version before this one** would show open private requests to everybody, because it does not know the mark. They must be hidden first (`docs/LAUNCH.md` 13.4). The downgrade of migration 0020 does the same.

## Open
- Final name and positioning (round 6): working name **UstoiMan** (R-023); domain `ustoiman.tj` chosen for launch (week 12, not bought yet; one setting, R-031 #10).
- Visual direction: tentative pick in R-014; final confirmation pending.
- Logo designer: postponed by the owner.
- n8n: not in v1; candidate for post-launch internal ops automation.
