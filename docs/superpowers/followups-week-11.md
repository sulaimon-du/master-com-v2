# Week 11 follow-ups (deferred review findings)

Minor findings from the week 11 reviews, triaged "can wait". Decisions: R-030.

## PR B (Task 4, `week-11-support`)
- Review M2: a global cap on guest support alerts (for example one `admin_alert` per 10 minutes across all guest threads). Today each new guest thread pages the admins once; the per-thread throttle and the per-IP/per-email limits bound it, but many IPs (an IPv6 /64) with many addresses could still page often.
- Review M2: the per-email counter treats `+tag` and Gmail-dot variants as different addresses (NFKC, trim and lowercase only). Strip `+tag` for the counter key if abuse shows up; no mail is sent without an admin's reply either way.
- Review M2: the per-IP key is the raw address; an IPv6 client could key on its /64.
- Review M4 (skipped by the coordinator): signed-in users have no support message limit, as in chat. If wanted, `rate_limit.allow(db, "support_user", str(user.id), limit=30, window=WINDOW)` in `ask` and `send`, mapping to `rate_limited`.
