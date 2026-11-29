# Week 11: profile claim, account deletion, support, PWA, legal pages — design

Status: draft for owner approval (2026-11-29). Product calls are Claude's (owner delegated them) and go to R-030 for confirmation. Owner's answers so far: legal texts — Claude drafts them in Russian, marked "draft, to be checked by a lawyer" (2026-11-29).

## Intent
BRIEF §10 week 11: "Claim flow, Tajik translation, PWA, privacy page, polishing — native speaker approved; a master can claim an imported profile". Week 10 put imported masters on the site; week 11 lets the real person take over their profile, gives users the rights the law and BRIEF §7 promise (privacy page, terms, account deletion), adds the support channel (§4.12a, R-013 E4) and makes the site installable (§4.16). Tajik translation review is the owner's (TRANSLATIONS.md); this week only keeps keys complete.

## Goals
1. «Это я» on an unclaimed profile: a signed-in user whose Telegram-verified phone equals the imported phone takes the profile at once; otherwise a claim goes to the admin.
2. A user can delete their account: personal data removed, reviews stay anonymous (BRIEF §7).
3. Privacy policy and terms pages (Russian drafts, tg pages show the Russian text with a note until translated), linked in the footer and at sign-up.
4. Support: «Задать вопрос» for signed-in users and guests; the owner answers in the admin; Telegram alert to admins; guests get replies by email; a thread closes after 7 days of silence.
5. PWA: manifest, icons, service worker caching static assets and an offline page; dynamic data never cached.

## Non-goals
Native apps, web push (v1.1), "Verified" badge (v1.1), translation of legal texts to Tajik (owner/lawyer), a real email provider (A4 — staging stays log-only), visual redesign.

## Anti-goals
- A claim that hands a profile to the wrong person (phone mismatch must never auto-approve).
- Account deletion that leaves personal data (name, email, phone, Telegram id, Google id, photos) anywhere public or in storage, or that breaks other people's history (reviews, chats, requests of others).
- A service worker that caches personal pages, CSRF tokens or contacts.
- Legal pages presented as final legal advice.

## Constraints
Same as weeks 8–10 (CLAUDE.md): sync FastAPI, services own rules, CSP `'self'`, CSRF, ru/tg locales, contacts only for signed-in users, R-015/R-016 for imported data, jobs/notify pipeline, worker sends Telegram (R-021). Existing tables: `profile_claims`, `support_threads`, `support_messages`, `users.deleted_at`, `master_profiles.claimed_at/call_count/source_phone`.

## Approaches considered
- **Claim verification:** (A) reuse the existing Telegram phone verification — the user's verified phone must equal `source_phone` — **chosen**: no new channel, R-015 says exactly this; (B) SMS code — rejected: paid gateway (A5 off).
- **Support chat:** (A) reuse the request-chat code — rejected: different parties (owner vs anyone, guests by email), different lifecycle; (B) **own small module on the existing `support_*` tables, polling like chat — chosen**.
- **Service worker:** (A) Workbox — rejected: npm build not available locally and a dependency for ~60 lines; (B) **hand-written SW, cache-first for `/static/` with a versioned cache name, network-only for everything else, offline page on navigation failure — chosen**.

## Design

### Part 1 — Claim and account deletion (PR A, `week-11-claim`)
**Claim («Это я»)**
- Button on an unclaimed imported profile (signed-in only; guests go to sign-in and back). Page explains: "Подтвердите номер через Telegram-бота; если он совпадёт с номером в профиле, профиль станет вашим".
- If the user has no verified phone → link to the existing bot phone verification, then back.
- Service `claims.claim(db, user, profile_id)`: lock order imports.lock → profile → user. Refuse when the profile is not an unclaimed import, hidden by a pending removal request, or the user is inactive; refuse when the user already owns a master profile (`has_profile` — one profile per user; the admin can sort out exceptions).
- Verified phone == `source_phone` → approve at once: `user_id = user`, `claimed_at = now`, keep `origin='import'` and `source_url`, clear `source_phone` (contact moves to the user's own phone), `contact_phone` = user's verified phone, publication re-checked through the existing rules (`refresh_publication`), search reindexed, cache cleared, audit row (system action), Telegram/email notice to the user. The page then shows "Профиль ваш. Здесь вам звонили N раз" (call_count) and links to the profile editor.
- Mismatch or no phone match → `profile_claims` row `pending` (one per user per profile, existing partial unique index), admin alert, page says "Заявка отправлена; администратор проверит". Admin screen `/admin/claims`: approve (same transfer as above, phone not required to match) / reject with note; both audited; the user is notified.
- A profile with a pending claim stays public as before.

**Account deletion**
- Account page → «Удалить аккаунт» → confirmation page: explains what is removed and what stays; the user types «УДАЛИТЬ» and submits (CSRF). Admins must be revoked first (refuse with message).
- Service `accounts.delete_account(db, user)` in one transaction:
  - personal columns cleared: name → NULL (shown as «Удалённый пользователь»), email, password hash, phone + verified_at, telegram_id, google_sub, avatar; `deleted_at = now`; all sessions (site + admin) and tokens deleted; notification prefs deleted; pending jobs for the user skipped by existing send-time checks.
  - Master profile: deleted with portfolio, photos (storage files deleted after commit), areas, specialties, search row — **unless** it has reviews or was chosen in a request; then it is unpublished, hidden, its personal fields (display name → «Удалённый пользователь», headline, about, contacts, avatar, photos) cleared and files deleted, so other people's reviews and request history stay consistent.
  - Client side: open requests are cancelled (existing close with reason `client_cancelled`, masters notified as usual); request addresses and `client_phone` cleared on all their requests; request photos deleted.
  - Reviews they wrote stay, shown with «Удалённый пользователь» (already supported).
  - Chat messages stay; their name shows «Удалённый пользователь» (already supported); their chat photos stay (the other side's history) — call: deletion keeps messages, removes identity.
  - Support threads: guest email/user link removed.
  - Audit: no admin row (user action); a log line with the user id only.
- Email/Telegram goodbye notice is **not** sent (contacts are already gone).

### Part 2 — Support (PR B, `week-11-support`)
- Footer link «Задать вопрос» → `/support`: signed-in users see their threads and a form; guests give an email + question (rate limited by IP, email format checked).
- Messages: text ≤ 2000, no attachments in v1. Signed-in thread page polls like chat (reuse the static polling script pattern, 10 s → 60 s idle).
- Admin `/admin/support`: open threads, newest activity first; thread page with reply form; replies are audited (`admin_actions` target `support_thread`).
- Notifications: new question/message from a user → `admin_alert` (both channels); admin reply → the user's `support_reply` event (prefs page) or, for a guest, an email to `guest_email` through the existing sender (staging logs it). Reply emails contain the text (the guest asked for it) but no other personal data.
- A thread closes after 7 days without messages (periodic job); a new question opens a new thread; closed threads stay readable for the user.
- Guests cannot read threads on the site (no account); their whole conversation is by email.

### Part 3 — PWA, legal pages, polish (PR C, `week-11-pwa-legal`)
- **Legal pages:** `/privacy` and `/terms` (ru drafts, Claude writes them: who we are, what data we collect and why — accounts, masters' profiles, imported public profiles (R-015 source, label, "remove my data"), requests, chat, reviews, cookies/sessions, Sentry without PII, storage locations (Neon EU, R2), retention, user rights incl. deletion, contact; terms: roles, no payments through the site, content rules = complaint reasons, moderation, liability limits). Banner on both: «Черновик. Текст будет проверен юристом.» tg routes show the Russian text with a tg note. Footer links on every page; sign-up forms get "Регистрируясь, вы соглашаетесь с условиями и политикой" with links; the claim page and "remove my data" page link to the privacy page.
- **PWA:** `manifest.webmanifest` (name "UstoiMan", theme colors from design tokens, icons 192/512 + maskable, generated from the existing logo mark or a simple monogram in the build), `/sw.js` served from the root with `Service-Worker-Allowed`, versioned cache of `/static/` assets, network-only for all other requests, `/offline` page on navigation failure, never caches responses with `Cache-Control: no-store` or any non-GET. Registration from a static JS file. Lighthouse-style installability checks in tests (manifest fields, SW route headers).
- **Polish (bounded):** from the followups: friendly 404 HTML instead of FastAPI JSON 422 for out-of-range path ids app-wide (weeks 8–10 deferred item), purge of old `rate_limits` rows, mark-read write only when the marker is older than 30 s (chat), the chat's withdrawn-master link. Visual 375 px/dark review stays with the owner.

## Order and sizing
PR A (claim + deletion, security-critical, Opus), PR B (support, medium), PR C (PWA + legal + polish, medium; legal drafts written by Claude). Same process as weeks 8–10.

## Left to the builder
Exact service/route names beyond those above, template layout, rate-limit numbers within intent, migration details (expected: none or small — support may need nothing; claims may need `resolved_note`), icon generation method without npm (Pillow script is fine).

## Builder-check answers (2026-11-29, Claude's calls unless marked; owner confirms in R-030)
1. **Support threads on account deletion:** the user's support threads and messages are deleted (they are personal correspondence); no CHECK change.
2. **Claim when the user already has a profile:** if the user's own profile is a draft (never published) with no portfolio, reviews, responses or chats, it is deleted automatically and the claim proceeds. Otherwise the claim goes to the admin; admin "approve as duplicate" deletes the imported profile, adds its `call_count` to the user's own profile and blocklists nothing (the person is on the site). Admin "approve" on a user without a profile transfers as in the auto path.
3. **Deletion branches:** the master profile is deleted only if it has no responses, reviews, chat threads and was never chosen; otherwise it is anonymised (name «Удалённый пользователь», texts/contacts/avatar/photos cleared, unpublished, hidden). Client requests: `open` and `master_chosen` are cancelled (`client_cancelled`, chosen master notified as usual); `completed`/`closed`/`cancelled` untouched; addresses, `client_phone` and request photos cleared on all of them.
4. **Blocklist on deletion:** when an account with a master profile is deleted, the HMACs of the user's verified phone and (for a claimed import) the profile's `source_url` are added to the import blocklist, so scraping never brings the person back; requires `BLOCKLIST_SECRET` (fail closed: refuse deletion with a friendly "try later" and alert admins). The privacy policy says so.
5. **Legal facts (owner, 2026-11-29):** no registered business yet; the operator is named "владелец сервиса UstoiMan (физическое лицо), г. Душанбе" until registration (then the name/entity goes in, R-030); contact and privacy email `dushanbegreen@gmail.com`, also shown in the footer as the support email. Hosting facts used as deployed: Neon Postgres and Render in Frankfurt (EU), Cloudflare R2 storage, Sentry without personal data, nightly backups kept 14 days (week 12) — the policy states deleted data may remain in backups up to 14 days.
6. **Consent:** stored, not just shown: `users.terms_accepted_at` + `terms_version` (migration). Email sign-up has a required checkbox; a new Telegram or Google account sees a one-time acceptance page before continuing; existing users accept on their next sign-in. Bumping the version later re-asks.
7. **Re-authentication for deletion:** the session must have been opened in the last 15 minutes; otherwise the user is asked to sign in again (any method) and comes back.
8. **Claim edges:** `source_phone` NULL → admin path; a hidden profile (any reason) cannot be claimed until unhidden; on approval other pending claims on that profile are rejected with a notice; the admin claim page shows the profile's source phone and the user's verified phone side by side, the source URL and the user's account age.
9. **Support details:** a guest's thread = their question(s) + admin replies by email; a new question from the same email while a thread is open is appended to it; limits: guest form 3/day per IP and per email, admin reply emails 10/day per thread; a signed-in user has at most one open thread (a new question appends); the 7-day close counts any message; closed threads are final (a new question opens a new one).
10. **PWA cache version:** the service worker is rendered by the app with the deploy commit (`RENDER_GIT_COMMIT`, fallback app version) in its cache name; static assets use stale-while-revalidate within that cache; old caches are deleted on activate; nothing outside `/static/` and `/offline` is cached.
11. **Storage deletion failures:** best effort after commit, logged by type; a weekly orphan sweep is a followup, not week 11.
