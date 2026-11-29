# Week 11: claim, account deletion, consent, support, PWA, legal pages — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A real master can take over their imported profile; users can delete their account and have accepted the terms; anyone can ask support; the site is installable; privacy and terms pages exist (Russian drafts).

**Architecture:** Services own rules (`app/services/claims.py`, `accounts.py`, `consent.py`, `support.py`); thin routers (`app/web/claims.py`, `account.py` additions, `support.py`, `legal.py`, `pwa.py`, admin `claims.py`/`support.py` on `panel_router`); notifications through the existing jobs/notify pipeline; static JS for SW registration and support polling.

**Tech Stack:** as weeks 8–10. No new dependencies (icons generated with Pillow).

**Spec:** `docs/superpowers/specs/2026-11-29-week-11-claim-support-pwa-legal-design.md` — its "Builder-check answers" are binding.

## Global Constraints
- CSP `'self'`, CSRF on every POST, ru/tg locales (tg drafts), no `|safe` on user data, contacts only for signed-in users, R-015/R-016/R-021, one pytest at a time (`pgrep -af "python.*pytest" | grep -v pgrep`), stay on the task's branch.
- Claim auto-approves only when the user's Telegram-verified phone equals `source_phone`; never otherwise.
- Account deletion leaves no personal data in rows or storage (best effort for files, logged), keeps others' history consistent, needs a session opened ≤ 15 min ago, refuses admins, adds blocklist HMACs (fail closed without `BLOCKLIST_SECRET`).
- Consent: `users.terms_accepted_at` + `terms_version`; `TERMS_VERSION` constant; nobody uses the site signed in without accepting the current version (redirect to the acceptance page, except the acceptance page, sign-out and static).
- Support limits: guest form 3/day per IP and per email; admin reply emails 10/day per thread; one open thread per signed-in user; close after 7 days without any message.
- Service worker caches only `/static/` and `/offline`; cache name includes the deploy commit; never caches non-GET or `no-store` responses.
- Legal pages carry «Черновик. Текст будет проверен юристом.»; operator «владелец сервиса UstoiMan (физическое лицо), г. Душанбе», email `dushanbegreen@gmail.com`.
- Checks before every commit: `uv run ruff check . && uv run ruff format --check . && uv run pytest -q -o addopts=""` and `uv run alembic check`.
- Three PRs: **A = Tasks 1–3** (`week-11-claim`), **B = Task 4** (`week-11-support`), **C = Tasks 5–6** (`week-11-pwa-legal`).

## Review Focus
1. **Claim by the wrong person**: unverified phone, different phone, NULL source phone, hidden profile, already-claimed profile, two users racing → never an auto-transfer; one winner. Task 1.
2. **Deletion completeness**: after delete, the user's name/email/phone/telegram/google/avatar/photos appear nowhere (profile page, search, reviews, chat, admin pages, storage) and other users' requests/reviews/chats still render. Task 2.
3. **Consent gate bypass**: a signed-in user without current acceptance cannot reach any page or POST except the acceptance flow and sign-out. Task 3.
4. **Support mail abuse**: a guest form cannot be used to send mail to a third party beyond the limits; replies never leak another thread. Task 4.
5. **SW caching personal pages**: no HTML page, fragment, CSRF token or contact is ever cached. Task 5.

---

### Task 1: Claim service and pages (PR A)
**Files:** `app/services/claims.py`, `app/web/claims.py` (`GET/POST /m/{slug}/claim`), `app/web/admin/claims.py` (`/admin/claims`, approve / approve-as-duplicate / reject), templates, locales; migration `0012_claims_consent` (adds `profile_claims.resolution_note`, `resolved_by` exists; `users.terms_accepted_at`, `users.terms_version` — consent columns used in Task 3). **Test:** `tests/test_claims.py`.
**Interfaces (produces):** `claims.start(db, user, profile_id) -> ClaimOutcome` (`approved|pending|need_phone`); `claims.approve(db, admin, claim_id, *, duplicate: bool, note)`; `claims.reject(db, admin, claim_id, note)`.
- Rules exactly per spec Part 1 + builder answers 2 and 8 (draft auto-delete, duplicate path adds `call_count`, hidden profiles refused, other pending claims rejected with notice, admin sees both phones, source URL, account age). Notifications: `claim_result` event (prefs) for the user; `admin_alert` for pending claims.
- [ ] RED tests for Review Focus 1 incl. a two-session race (two users with the same verified phone? impossible — race two claims by the same phone owner vs an admin approve), draft auto-delete, duplicate approve, notices → implement → migration up/down/check → full checks → commit `feat(claim): take over an imported profile`.

### Task 2: Account deletion (PR A)
**Files:** `app/services/accounts.py`, `app/web/account.py` (`GET/POST /account/delete`), template, locales, `app/services/auth.py` (session age helper). **Test:** `tests/test_account_delete.py`.
**Interfaces:** `accounts.delete_account(db, storage, user) -> DeletedFiles`; route deletes files after commit.
- Branches per builder answer 3; blocklist per answer 4; support threads deleted (answer 1); re-auth per answer 7; admins refused.
- [ ] RED tests for Review Focus 2 (both profile branches, client requests by status, chosen master notified, reviews/chat show «Удалённый пользователь», storage files gone, blocklist rows added, fail closed without secret, session older than 15 min → re-sign-in) → implement → full checks → commit `feat(account): delete my account`.

### Task 3: Terms acceptance (PR A)
**Files:** `app/services/consent.py` (`TERMS_VERSION = "2026-11"`, `needs_acceptance(user)`, `accept(db, user)`), middleware or dependency in `app/web/deps.py`, `GET/POST /terms/accept`, sign-up form checkbox, Telegram/Google new-account redirect, locales. **Test:** `tests/test_consent.py`.
- Legal pages themselves come in Task 6; until then the acceptance page links to `/terms` and `/privacy` routes that Task 6 fills (Task 3 adds minimal placeholder routes returning the draft banner only).
- [ ] RED tests for Review Focus 3 (every authenticated GET/POST redirects or 403s, HTMX gets `HX-Redirect`, sign-out works, admin routes too) → implement → full checks → commit `feat(consent): store terms acceptance`.

### Task 4: Support (PR B)
**Files:** `app/services/support.py`, `app/web/support.py` (`/support`, thread page, poll fragment), `app/web/admin/support.py`, templates, static `support-poll.js`, `app/worker/periodic.py` (7-day close), notifications (`support_reply` event + `admin_alert`), email sender use, locales, footer link. **Test:** `tests/test_support.py`.
- Rules per spec Part 2 + builder answer 9.
- [ ] RED tests for Review Focus 4, ownership (someone-else-tries), close job edges with a frozen clock, guest append to open thread, closed final → implement → full checks → commit `feat(support): ask a question`.

### Task 5: PWA (PR C)
**Files:** `app/web/pwa.py` (`/manifest.webmanifest`, `/sw.js` rendered with the commit, `/offline`), `assets/js/sw-register.js` (+ vendor copy), icons generated by `scripts/make_icons.py` (Pillow) into `app/static/icons/` (committed PNGs are fine — small), base.html links. **Test:** `tests/test_pwa.py`.
- [ ] RED tests: manifest fields (name, short_name, start_url, display standalone, theme/background colors, icons 192/512/maskable), SW headers (`Service-Worker-Allowed: /`, `Cache-Control: no-cache`), SW text contains the commit-based cache name and only `/static/` + `/offline` in its cache rules, offline page renders without DB (Review Focus 5) → implement → full checks → commit `feat(pwa): installable site with offline page`.

### Task 6: Legal pages and polish (PR C)
**Files:** `app/web/legal.py` (`/privacy`, `/terms`, tg variants), templates with the Russian draft texts (Claude writes them per spec Part 3 + builder answer 5), footer links + support email, links from sign-up, claim and remove-my-data pages; polish items: app-wide friendly 404 for out-of-range path ids (`RequestValidationError` on path params → HTML 404), purge of `rate_limits` older than 30 days in the periodic purge, chat mark-read only when the marker is older than 30 s, withdrawn master's link to their read-only chat thread; docs (R-030 complete, followups). **Test:** `tests/test_legal.py`, additions to existing tests.
- [ ] RED tests (pages render with the draft banner and the operator/email, links present, 404 HTML for `/requests/99999999999`, purge edges, mark-read throttle) → implement → full checks → commit `feat(legal): privacy and terms drafts; polish`.
