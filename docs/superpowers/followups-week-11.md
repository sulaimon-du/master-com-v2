# Week 11 follow-ups (deferred review findings)

Minor findings from the week 11 reviews, triaged "can wait", and work moved past week 11. Decisions: R-030. Items marked «Resolved, week 12» were closed in week 12 (R-031); the rest stay open.

## PR A (Tasks 1–3, `week-11-claim`)
- Task 1 M6: N+1 in the admin claims list: `claims.pending_claims` looks up each claimant's own profile (`masters.master_for_user`) once per row. Fine at 20 a page; join it in if the list grows.
- Task 1 M8: no two-session race tests for two users claiming the same profile at once, or a claim racing a "Remove my data" approval; the lock order (`imports.lock` → profile → user) is reasoned, not tested for these pairs.
- Task 2 M5: a client whose chosen master deleted their account is not told; the request shows the master as unavailable and the client can close it (R-030 #19). A notice could be added.
- Task 2 M7: `rate_limits` keys are an unsalted SHA-256 of `scope:identity` (email, phone, Telegram id, IP), which a database reader can brute-force for phones and Telegram ids. Week 11 purges rows after 30 days (R-030 #51); a keyed hash (as the blocklist's HMAC) is still open, together with week 10 Task 2 M6.
- Task 2 M9: deleting a client's address chat messages cascades away complaints filed on them (R-030 #13); the moderation record is lost. Keep the complaint with a NULL message if it matters.
- Task 2 M10: a hidden `master_chosen` request is cancelled on deletion, but `_live_request` drops the `request_cancelled` notice because the request is hidden, so the chosen master is not told.
- Task 2 M11: `DeletedFiles.remove()` runs inline in the request after the commit; many R2 deletes add latency. Move it to a job if deletions get slow.
- Task 2 decision 5: the deletion blocklist could also take the profile's `contact_phone` and `contact_whatsapp`.
- Builder answer 11: a weekly storage orphan sweep (files in R2 or on disk with no row) for deletions that failed after the commit.

## PR B (Task 4, `week-11-support`)
- Review M2: a global cap on guest support alerts (for example one `admin_alert` per 10 minutes across all guest threads). Today each new guest thread pages the admins once; the per-thread throttle and the per-IP/per-email limits bound it, but many IPs (an IPv6 /64) with many addresses could still page often.
- Review M2: the per-email counter treats `+tag` and Gmail-dot variants as different addresses (NFKC, trim and lowercase only). Strip `+tag` for the counter key if abuse shows up; no mail is sent without an admin's reply either way.
- **[Resolved, week 12: IPv6 rate limits key on the /64 for every IP limiter, R-031 #25 (PR A)]** Review M2: the per-IP key is the raw address; an IPv6 client could key on its /64.
- Review M4 (skipped by the coordinator): signed-in users have no support message limit, as in chat. If wanted, `rate_limit.allow(db, "support_user", str(user.id), limit=30, window=WINDOW)` in `ask` and `send`, mapping to `rate_limited`.

## PR C (Tasks 5–6, `week-11-pwa-legal`)
- Tajik translation of the legal texts (`app/templates/pages/legal/privacy.html`, `terms.html`): the `/tg/` pages show the Russian text with a note until the owner or a lawyer provides it. A lawyer should also check the Russian drafts (PRODUCT_RULES E2).
- When a business is registered, put its name or entity in `app/templates/pages/legal/facts.html` (operator), change the edition date there and bump `TERMS_VERSION`.
- **[Resolved, week 12: privacy §6–7 name Hetzner (Germany), Postgres on the server, R2 EU, nightly encrypted backups kept 14 days and Brevo; edition 3 December 2026; `TERMS_VERSION` `2026-12-launch`; R-031 #20]** Review I1, **week 12 production move**: rewrite privacy §6–§7 (`app/templates/pages/legal/privacy.html`) to the real hosting: the Hetzner VPS (provider and location; §6 now says only «серверы и база данных в Евросоюзе (Германия)», so pick a German location or change it), Postgres on the VPS, nightly backups to R2 kept 14 days. Then change the edition date in `pages/legal/facts.html` and bump `TERMS_VERSION` (`app/services/consent.py`), and update R-030 #44.
- **[Resolved, week 12: `Dockerfile` `ARG`/`ENV APP_COMMIT`, set by `deploy/deploy.sh` from `git rev-parse --short HEAD`]** Review I2, **week 12 VPS image**: pass the deploy commit into the container as `APP_COMMIT` (a build arg turned env in the `Dockerfile`, or set by the deploy script from `git rev-parse HEAD`). `pwa.cache_version()` reads `APP_COMMIT`, then `RENDER_GIT_COMMIT`, then falls back to the constant `app.__version__`; without it the SW cache name and the `?v=` static URLs never change across VPS deploys.
- Review M4: guest support threads (`guest_email`, text) have no retention purge; they go only on request by email or with an account of that email (privacy §7 says so). Add a periodic purge (for example closed guest threads older than 12 months) and update §7.

## Carried to later weeks
- **[Resolved, week 12: SMTP through Brevo in production, R-031 #1; staging stays log-only]** Email provider (PRODUCT_RULES A4): until it exists, guest support replies and email notifications are only logged; staging stays log-only.
- Global cap on guest support alerts (see PR B, Review M2 above).
- Message limits for signed-in support users (see PR B, Review M4 above).
