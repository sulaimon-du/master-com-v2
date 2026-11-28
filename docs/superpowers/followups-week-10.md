# Week 10 follow-ups (deferred review findings and scope moved past v1)

Minor findings from the per-task reviews of week 10, taken from the SDD ledger so nothing is lost. None blocks; each was triaged "can wait". Decisions: R-029.

## PR 1 (Tasks 1–4, `week-10-admin`)
- Task 2 M5: login-code attempts count while the code has not been sent yet (the worker is still waking), so a slow bot can use up attempts.
- Task 2 M6: the sign-in limiter key is a plain hash of the email; a keyed hash would stop a database reader from testing which emails were tried.
- Task 3 M2: admin ids below 1 or above bigint get FastAPI's JSON 422 instead of a friendly 404.
- Task 3 M3: after a no-JS resolve of the last complaint on a page, the redirect keeps `page=N` and shows an empty page; clamp to the last page.
- Task 3 M4: admin user search is a sequential `ILIKE '%…%'` on email and name; add a trigram index if the users table grows.
- Task 3 M5: the admin request and review detail pages show full user text and the client's name (no address or phone); keep it that way when fields are added.
- Task 4: a complaint has no unique database index for "one open complaint per reporter and target"; the service holds it with a lock on the reporter's row. A partial unique index per target column would make it independent of the code path.
- Task 4: no two-session race test for duplicate complaints / the daily limit.
- Task 4: the report link for a review (Task 6) and for a chat message (Task 7) is added with those features; `complaints.file` accepts `chat_message` once Task 7 adds the column.
- Task 4: path ids that are not numbers on `/report/...` give a 404; the app-wide `RequestValidationError` handler (see weeks 8–9) is still open for the other routes.

## Moved past the v1 launch (BRIEF §4.12, R-029)
- Editing reference data (categories, specialties, synonyms, cities, districts) in the admin; the seed keeps overwriting them and R-018's insert-only switch waits for it.
- "Add a master manually with a recorded consent".
