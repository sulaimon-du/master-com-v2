# Week 12 follow-ups (deferred audit findings and launch work)

Minor audit findings triaged "can wait" (`.superpowers/sdd/2026-12-03-week-12/triage.md`, "Deferred"), and work moved past week 12. Decisions: R-031. Audit report: `docs/SECURITY_AUDIT.md`.

## Deferred audit findings
- **a2 M1 — private bucket and signed URLs.** Chat and request photos live in the public R2 bucket under unguessable keys (R-026 #6, R-029 #4) and stay valid after access ends (a master who withdrew or was blocked keeps working URLs). Move them to a private bucket with short-lived signed URLs if that is wanted.
- **a2 M3 — probing a request's status.** The respond POST renders a 409 "closed/paused" notice for a request whose GET is a 404, so a matching master can learn which requests exist and their status (own specialty and area only). Fix: in `respond`, map `state` and `paused` to `not_found` for a master with no response row.
- **a2 M4 — anyone can hide an unclaimed profile at once.** Covered by the IPv6 /64 keys and the cap of 20 automatic hides a day (R-031 #24, #25); revisit only if abuse shows up.
- **a2 M6 — free text kept after account deletion.** `JobRequest.description`, the complaint texts the user wrote and admin notes about the user stay in the database (and in the 14-day backups); descriptions often hold names or phone numbers typed into the text. Fix: blank the deleted client's descriptions and complaint texts (R-030 #17 kept them on purpose, so this needs the owner's call).
- **a2 M7 — a hidden imported profile shows it exists** through `/m/{slug}/remove-my-data` and the claim error page. Deliberate (the person must be able to file further requests); listed for completeness.
- **a3 M3 — the `jobs` table only grows.** Delete done notification jobs older than about 30 days (longer than any dedupe window) and add per-user chat limits (for example 60 messages a minute or 500 a day, 50 photo messages a day).
- **a3 M7 — the bot's text replies have no limit** (the site part is done, R-033). The bot answers help at most once a minute per Telegram ID.
- **a1 M5 — some privilege changes do not rotate the session** (Telegram link and phone verification happen in the bot; an admin claim approval changes the claimant's rights from another browser). Low risk: `__Host-` cookies and rotation at sign-in. Record the deviation from R-011, or revoke the claimant's sessions on an admin approve.
- **a1 M6 — the admin's first factor can be guessed through two counters** (site `/signin` and `/admin/signin` each allow 5 per 15 minutes, and the admin password is the site password). Mostly closed by R-033 (hidden form, shared ban of the address). Left: for admin accounts, also count site sign-in failures on `admin_signin_email`, against an attacker with many addresses.
- **a1 M8 — the staging email log holds personal data and live tokens** (log sender, R-019 trade-off). Log the body only on `development` and mask the address on staging.

- **R-033 — keyed hashes for addresses.** `ip_bans` and `rate_limits` use plain SHA-256, which can be reversed for IPv4 by trying every address. Use an HMAC with `SECRET_KEY`; the owner's `bans lift` from a laptop then needs the site's key in `.env.staging`.

## Launch and operations
- **Registry-based deploy (GHCR).** Build the image in GitHub Actions, push it to GHCR and have the VPS pull it, instead of building on the CX22 (spec "Approaches considered"). Makes deploys faster and rollbacks a matter of choosing an image tag.
- **Photo copy job.** v1 backs up Postgres only and relies on R2's durability (R-031 #15). Add a periodic copy of the media bucket to a second bucket (other account or provider), and make any future orphan sweep dry-run first.
- **A dev server behind an https tunnel needs `APP_ENV=staging`** (Task 2, a1 I3): `APP_ENV=development` with a public https `SITE_URL` is refused at startup. Mention it in the README's development notes, or allow known tunnel hosts if it gets in the way.
- **Pillow CVE-2026-137940:** once a fixed Pillow is out, update it and remove the `--ignore-vuln` in `ci.yml` and the ruff ban on `ImageMath`.
- **Backup image size** (Task 4): about 810 MB on `postgres:16-bookworm`; it could drop to `postgres:16-alpine` plus `age` and `py3-boto3` if disk space matters.

## Done before the launch (R-032)
Argon2 limited to 4 at once (a1 M7, without the rehash: the parameters have not changed), the alert for a failed backup, the worker's blocklist re-check, the Sentry release on the VPS, `deploy.sh --commit`.
