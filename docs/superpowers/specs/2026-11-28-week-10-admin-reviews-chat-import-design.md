# Week 10: admin panel and moderation, reviews, chat, CSV import — design

Status: draft for owner approval (2026-11-28), builder check done. Product calls are Claude's (owner delegated them) and go to R-029+ for confirmation.

## Intent

BRIEF §10 week 10: "Moderation and import work end to end". The marketplace now has requests, responses and notifications (weeks 8–9). Before real masters and clients arrive the owner needs:
- a way to act on bad content and bad actors (complaints, block, hide) — post-moderation is the trust model (BRIEF §4.11);
- reviews and a fair rating, so clients can pick masters by track record;
- chat inside a request, so the client and a responding master can agree details without leaving the site;
- a way to seed the catalogue with real masters from a CSV the owner prepares (R-015, owner chose CSV over scraping on 2026-11-28).

Claiming imported profiles ("This is me") is week 11 and out of scope here, except that imported profiles must already show their label, "Call" and "Remove my data".

## Goals
1. Owner-only admin area with its own sign-in, built in our stack (owner chose option C on 2026-11-28: own Jinja + HTMX pages, strict CSP everywhere, every action through services — no SQLAdmin).
2. Complaints from signed-in users on profiles, requests, reviews and chat messages; an admin queue to resolve or dismiss them; admin actions block user / hide content / unhide, all logged.
3. Reviews: the client of a `completed` request leaves 1–5 stars + text; edits for 14 days; the master replies once; ratings update search ranking.
4. Chat per (request, responding master): text, photos, "send address"; polling; throttled notifications.
5. CSV import of masters with preview and confirm; imported profiles public with label, "Call" (signed-in only, counted) and "Remove my data"; blocklist honoured.

## Non-goals
- Claim flow (week 11), support chat (§4.12a — separate, later in week 11 unless time allows), "Verified" badge (v1.1), web push, WebSocket, scraping, payments.
- Editing reference data (categories, specialties, synonyms, places) in the admin: seed files stay the source of truth for v1 (R-018); a read-only view is enough. Revisit when the owner needs it.

## Anti-goals (failure even if it "works")
- Any admin action that bypasses service rules (e.g. hiding a profile without removing it from the search index, blocking a user without killing their sessions).
- Admin reachable with a normal site session alone, or without rate limiting.
- Contacts, addresses or chat content leaking to anyone outside the conversation, to guests, or into notifications/logs.
- Imported people re-appearing after "Remove my data".

## Constraints
- Stack and rules in CLAUDE.md: sync FastAPI, SQLAlchemy 2.0, Jinja2 + HTMX + Alpine CSP build, CSP `'self'` only (no inline scripts/styles anywhere, admin included), CSRF on every POST/HTMX request, ru/tg locales (admin texts too — owner may use tg later; ru is enough to review).
- Existing tables from week 2: `reviews`, `complaints`, `profile_claims`, `data_removal_requests`, `import_blocklist`; `master_profiles` already has `origin`, `source_url`, `source_phone`, `imported_at`, `call_count`, `claimed_at`, `hidden_at`, `reviews_count`, `rating_avg`, `rating_score`; `users.is_admin`, `users.blocked_at`.
- Background work through the jobs queue from weeks 8–9 (`jobs.enqueue`, handlers, `notify` per recipient/channel, prefs).
- Staging is Render free + Neon free: keep polling cheap.
- Rating formula fixed in R-018: score = (C·m + Σ ratings) / (C + n), C = 5, m = 4.0.

## Approaches considered (admin)
- **A. SQLAdmin restricted** (read-only personal data, actions call services, CSP relaxed on `/admin`): cheapest; needs a CSP exception.
- **B. starlette-admin**: same CSP problem, new dependency.
- **C. Own admin pages in our stack — chosen by the owner.** Strict CSP everywhere and one security model; costs more work and offers fewer table conveniences (we build only the screens moderation needs).
- D. No-code tool on the database: rejected (bypasses rules, extra access point).

## Design

### Part 1 — Admin area and moderation (PR 1, branch `week-10-admin`)
**Access**
- `/admin/*` routes only for users with `is_admin` AND a separate admin session: the admin signs in at `/admin/signin` with email + password (Argon2id) plus a one-time code from the Telegram bot (see "Builder-check answers"), even if already signed in on the site. The admin session is its own `__Host-` cookie (shorter life: 8 h absolute, 30 min idle), rotated on sign-in; CSRF as everywhere.
- Rate limit on `/admin/signin` (existing Postgres limiter, stricter than the site's). Failed attempts logged without the email.
- Non-admins and guests get 404 on every `/admin` path (do not reveal the area). `robots.txt` disallows `/admin`. `X-Robots-Tag: noindex`.
- An admin is made by CLI (`python -m app.cli admin grant <email>` / `revoke`), never through the UI.

**Audit log**: new table `admin_actions` (id, admin_id, action, target_type, target_id, note, created_at). Every admin write inserts a row in the same transaction. Shown on the dashboard.

**Screens** (server-rendered, mobile-usable, HTMX for inline actions):
- Dashboard: counts (open complaints, pending removal requests, pending imports), last 20 admin actions.
- Complaints queue: open first, oldest first; each shows reason, text, target summary (link), reporter (name only); actions: resolve (with optional note, optionally together with hide/block), dismiss.
- Users: search by email/phone/name; detail with their profile/requests/reviews counts; actions block / unblock.
- Content: hide / unhide for master profiles, requests, reviews, chat messages (from their detail or from the complaint).
- Removal requests ("Remove my data", Part 4) and Import (Part 4).
- Reference data: read-only lists (categories/specialties/places counts) — no editing in v1.

**Services** (`app/services/moderation.py`), each logs to `admin_actions`:
- `block_user`: sets `blocked_at`, deletes all their sessions (site + admin), hides nothing else directly — existing visibility rules already drop blocked users' profiles/requests/responses; re-indexes their master profile in search; open jobs for them are skipped by send-time checks (already).
- `unblock_user`.
- `hide_profile` / `unhide_profile` (`hidden_at`, search index update), `hide_request` / `unhide_request` (`hidden_at`), `hide_review` / `unhide_review` (rating recomputed), `hide_message` / `unhide_message`.
- `resolve_complaint(status, note)`.
- Fixes the known limitation R-026 #13: blocking a master or hiding their profile recomputes `responses_count` of open requests where they have an active response? **Call: no** — keep counts as "responses received"; instead the client list already hides them. Document, don't change.

**Complaints (public side)**: a "Пожаловаться" link on master profiles, request pages (masters' view and client's view of responders is not a target — the request itself), reviews and chat messages; a small form (reason from the fixed list C7 + R-016 `wrong_number` only on unclaimed profiles; text required for "other"); signed-in only; rate limit 10/day per user; one open complaint per (reporter, target). A `wrong_number` complaint on an unclaimed profile hides it at once (R-016) until the admin reviews. Complaint about a chat message needs a `chat_message_id` column (migration in Part 3; Part 1 ships profiles/requests/reviews targets).
- Telegram alert to admins for each new complaint and each new removal request (reuse notify jobs; new event `admin_alert`, admins only, no prefs page entry).

### Part 2 — Reviews and rating (PR 2, branch `week-10-reviews`)
- Client of a `completed` request (and not blocked) can leave one review: rating 1–5 + text 10–2000 chars. Form on the client's request page after completion; the `review_prompt` notification links there.
- Editable by the author for 14 days after creation (C6); after that read-only. No deletion by anyone except admin hide.
- Master replies once (text ≤ 1000), not editable after 24 h (call: allows fixing typos, prevents rewriting history).
- Recompute on every change (create, edit, hide/unhide): `reviews_count`, `rating_avg` (visible reviews only), `rating_score` (R-018 formula) on the master profile and in the search index row, in the same transaction. Also bump `completed_requests_count` when a request completes (if not already done in weeks 8–9 — builder to check).
- Profile page: rating summary + list of visible reviews (newest first, paginated 10), each with first name of the author only and month/year; master reply under it. Reviews of a deleted user show "Удалённый пользователь" (C8 rule applied to reviews).
- Search card already shows `rating`; sorting by rating uses `rating_score`.
- Demo seed: no fake reviews (they would mislead).

### Part 3 — Chat (PR 3, branch `week-10-chat`)
- New tables: `chat_threads` (id, request_id, master_id, created_at, last_message_at; unique (request_id, master_id)) and `chat_messages` (id, thread_id, sender_id, kind `text|photo|address`, text ≤ 2000, photo_key, created_at, hidden_at, read markers per side via `client_read_at` / `master_read_at` on the thread). `complaints.chat_message_id` column + target CHECK update.
- Who: the request's client and a master with an active (not withdrawn) response, while the request is `open` or `master_chosen` or `completed`; after `closed`/`cancelled` the thread becomes read-only. A withdrawn master's thread becomes read-only. Blocked users: their messages stay, they cannot send; threads with a blocked other side are read-only.
- Page `/requests/{id}/chat/{master_id}` (client picks a responder; master has one thread per request). Messages newest at bottom; HTMX poll every 5 s for new messages since the last id (`hx-trigger="every 5s"`), stops when the tab is hidden (`visibilitychange` via a tiny static JS file) and backs off to 30 s after 2 minutes without new messages.
- Photos: same pipeline as portfolio (magic bytes, metadata strip, WebP), max 10 MB, up to 4 per message, keys `c/<yyyy>/<mm>/<hex>.webp`, served only through an access-checked route (not the public bucket URL) — call: chat photos are private, unlike request/portfolio photos.
- "Отправить адрес": client-only button that posts the request's address as an `address` message (only if set; the master then sees it in the chat).
- Notifications: new event `chat_message` (prefs page gets it). Throttle: at most one notification per thread per recipient per 10 minutes and none while the recipient viewed the thread in the last 2 minutes (read marker). Text: "Новое сообщение по заявке «…»" + link; never the message content.
- History kept while both accounts exist; a deleted user shows as "Удалённый пользователь" (C8).
- Admin can hide a message (shown to both as "Сообщение скрыто модератором").

### Part 4 — CSV import and imported profiles (PR 4, branch `week-10-import`)
- Admin uploads a CSV (UTF-8, ≤ 2 MB, ≤ 2000 rows) with columns: `name, specialty, city, district, phone, source_url` (specialty and city by slug or by name/synonym — resolved with the existing search resolver; `district` optional).
- Preview step: each row validated (name 2–80, phone E.164 Tajik +992 normalized, source_url https, specialty/city resolved, district valid for city); rows marked ok / error (with reason) / blocked (phone or source_url HMAC in `import_blocklist`) / duplicate (phone already on a profile or source_url already imported). The batch is stored (`import_batches`, `import_rows` tables, payload JSON) so the admin can confirm later.
- Confirm creates `master_profiles` with `origin='import'`, `user_id` NULL, `source_url`, `source_phone`, `imported_at`, specialties/area, published at once (R-015: published, label shown), search indexed. No photos imported in v1 (CSV has none).
- Public imported profile: "Не подтверждено мастером" label; "Позвонить" button (signed-in only, guests see "Войдите, чтобы увидеть контакты"); each tap POSTs and increments `call_count` (rate-limited 1 per user per profile per day) then reveals `tel:` link; no responses/chat/reviews possible (feed eligibility already requires a user). "Удалить мои данные" link → form (contact optional, message optional, rate-limited) → `data_removal_requests` + admin alert.
- Admin removal flow: approve → profile deleted (cascade per R-018) + HMAC of phone and source_url added to `import_blocklist` + `admin_actions` row; reject with note.
- "Wrong number" complaint hides the profile at once (Part 1).

## Builder-check answers (2026-11-28)
Owner's answer:
- **Admin second factor (owner chose option 2):** password + a one-time code sent by our Telegram bot. Flow: `/admin/signin` checks email + password (rate limited) → creates an `admin_login_challenges` row (admin_id, created_at, expires_at +5 min, attempts, code_hash NULL, used_at) and enqueues job `admin_code {challenge_id}` (wake ping as usual). The **worker** (bot service, R-021: only it has the token) generates a 6-digit code with `secrets`, stores its HMAC in the row and sends it to the admin's Telegram; the code never passes through the site or a job payload. The site's second screen accepts the code (≤ 5 attempts, constant-time compare), then creates the admin session. Page says "the code can take up to a minute while the bot wakes up". `admin grant` refuses a user without a linked Telegram. Emergency fallback: `python -m app.cli admin emergency-code <email>` (run by the owner with `.env.staging`) prints a one-time code for the current challenge — logged in `admin_actions`.

Claude's calls (owner to confirm in R-029):
- **Chat photos** are stored like request photos (unguessable key in the public bucket, R-026 #6) and shown only on the access-checked chat page; no second bucket in v1. "Private" above means "never linked outside the thread", not "unreachable by URL". Revisit with a private bucket before launch if needed.
- **Masters not chosen** keep a read-only thread once the client chooses another master; only the chosen master's thread stays writable (through `completed`).
- **Admin password:** set by `python -m app.cli admin grant <email>` (prompts for a new password, Argon2id) — works for Telegram/Google-only accounts.
- **"Remove my data"** hides the profile at once (like `wrong_number`) until the admin decides; a second pending request for the same profile is merged into the first. Migration adds `resolved_by_id` and `resolution_note` to `data_removal_requests`.
- **Import duplicates:** a row is a duplicate if its phone equals any `source_phone`, any verified user phone, or any profile contact phone/WhatsApp, or its source_url was imported before. Blocklist and duplicate checks run again at confirm.
- **Stack/brief changes (R-029):** CLAUDE.md "Admin: SQLAdmin" → "Admin: own pages (Jinja + HTMX), R-029"; BRIEF §4.12 notes that reference-data editing and "add a master manually with consent" move to after v1 launch (followups); the seed keeps overwriting reference data (R-018's insert-only switch is postponed with admin editing).
- **Admin alerts** (`admin_alert` event: new complaint, new removal request, pending import batch) go through the normal notify jobs on both channels (Telegram and email) and show on the dashboard; not on the prefs page.
- **Admin session:** a separate kind of session (a `kind` column on the sessions table: `site` / `admin`), own cookie and lifetimes; independent of site sign-out; blocking or revoking admin ends both.
- **Ratings** are recomputed in the same transaction (the model comment "background job" is outdated; fix the comment).

## Order and sizing
Four PRs in the order above (owner agreed). Rough cost: Part 1 large, Part 2 medium, Part 3 large, Part 4 medium. Each PR: tasks → per-task review → whole-branch review → merge, as in weeks 8–9. Cheaper model for templates/docs tasks, strongest for auth/permissions/import.

## Left to the builder
Exact table/column names beyond those above, migration split, template layout details, pagination sizes, exact rate-limit numbers within the stated intent, and test structure — following existing patterns.
