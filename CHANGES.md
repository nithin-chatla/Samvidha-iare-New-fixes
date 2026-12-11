# Samvidha-iare-New-fixes: what changed

Base: the code that runs in production today (Render commit `72a12bc`, Sept 13) of
`samvidha-advanced-backend`. Status: both portals were moved to this repo and are serving commit
`f54eb6f` since Dec 11, 2026. The old repo and its Render settings are recorded below so the change
can be undone.
Problem numbers (A1, B1, ...) are from the code review document of Dec 4.

## server1_portal (the one that hangs)

| Review item | Fix | File |
|---|---|---|
| A1 no rate limiting | Login: 6/min per user+IP, 20/min per user. API: 120/min per login session. Loose per-IP caps (600 login, 3000 api per min) because campus Wi-Fi shares one IP. Answer is HTTP 429 + `Retry-After`. | guard.py, app.py |
| A2 8 slots, nothing protects them | At most 12 calls to IARE at once. A call that cannot get a slot in 6 s fails fast (HTTP 503) instead of piling up. IARE timeouts capped to 12 s (was 15-20 s). Procfile: 1 worker x 24 threads, so health and cached answers still get a thread when IARE is slow. | guard.py, Procfile |
| A3 retry/relogin storm | Server side: identical logins in the same moment share ONE IARE login; a successful login is reused for 30 s; the same wrong password is answered from memory for 60 s (no IARE call). IARE failures return 503 `upstream_unavailable`, no longer a fake 401 "invalid_credentials". (The app itself still has to stop looping, see below.) | app.py `/login`, guard.py `LoginGate` |
| A4 fan-out | `/home_summary` and `/all` use one shared bounded pool instead of a new pool per request. | app.py |
| A5 duplicated cache and pingers per worker | One worker, one cache, one pinger (Procfile). Render start command must match, see rollout. | Procfile |
| B1-B5, B8-B10 N+1 / repeated scraping | The "try many URLs" loops (memos, timetable, question papers) remember the URL that worked and stop after a 10 s budget. Course content link is remembered. Profile page fetched once for both parsers. AAT per-subject calls use a shared bounded pool. One pooled connection adapter shared by all sessions (was a new TLS session per request). | app.py |
| B6 lab per subject | New `GET /lab_all`: lab list + every subject in one call (cached). Old routes still work and are cached. The app can switch to it. | app.py |
| B7, B9 same data scraped by several routes | attendance, biometric, timetable, profile, marks, results are cached per session under one name, so `/attendance`, `/home_summary`, `/all` share a single IARE call. Test proves it. | app.py |
| C caching | Every data route cached per login session (attendance 3 min, timetable 15 min, profile 30 min, course 10 min, results 15 min, QP 1 h ...), thread safe, identical in-flight requests merged, old data served (header `X-Cache: stale`) when IARE is down, failures never cached. `?fresh=1` = pull to refresh (only bypasses data older than 20 s). Uploads/deletes clear that student's cache. | guard.py `TTLCache` |
| D1 cross pinging | Only pings itself (`RENDER_EXTERNAL_URL`) every 13 min. `KEEP_ALIVE=0` lets it sleep. | app.py |
| D2 health | `/health` does no IARE call. Set Render health check path to `/health`. `/health/stats` shows counters. | app.py |
| D3 forgeable token | Cache and rate limits are keyed by the IARE session cookie, not the claimed roll number, so a made-up token cannot read someone else's cache (tested). Optional signed tokens: set `TOKEN_SECRET` (same value on portal-1 and portal-2). Old tokens keep working until you set `REQUIRE_SIGNED_TOKENS=1`. | guard.py |
| D4 CORS | Configurable with `CORS_ORIGINS`. Default stays `*` (the app uses Bearer tokens, not cookies, and mobile apps ignore CORS). | app.py |
| D5 debug files | `qp_debug*.txt` writes removed. The `debug` field that returned raw page data in `/qp_data` removed. Upload size limit 12 MB. | app.py |
| D6 errors | Timetable now returns 401 on an expired session like every other route. IARE down = 503, rate limit = 429, JSON bodies. Partial answers carry `"partial": true`. | app.py |
| D7 AI route in portal | Dead code (never called) removed from the portal. | app.py |
| D8 faculty scraper | Checks 2 min after start and every 6 h whether `faculty_data.json` is older than 3 days (old code slept 3 days first). Atomic write. | app.py |
| real-server test | `/qp_data` no longer answers 503 "portal is slow or down" when one of its speculative probe endpoints returns 5xx. A scrape that finishes and finds no papers for that exam code stays a 200 with an empty list, exactly as production answered. A scrape that really failed still returns 503. (Found by testing against the real portal; the 8x6 probe loop itself is unchanged and inherited from production.) | app.py, tests |
| live check, Dec 11 | `/lab_subject_data` and `/lab_all` answer 200 with `ok: false` when the college lab endpoint hiccups, the same answer the old code gave. As a 503 the app read it as a dead session and sent the student back to the login screen; the lab screen can just show the error. Session expiry still returns 401, and cached lab data is still served. (Seen in the live logs: the college lab endpoint fails in short bursts, 19 times on each portal in the window sampled.) | app.py, tests |

Also fixed: `fitz`/`Image` were used but never imported (PDF shrinking silently failed); now optional import.

## server2_notifications
- Every `/api/*` push route (no login) now limited to 60/min per IP.
- Optional `NOTIFY_ADMIN_KEY` env: when set, `/api/notify_admin_alert` needs header `X-Admin-Key`.
- Cross pinging replaced by self ping. Procfile 1 worker x 8 threads.

## server3_ai_engine
- `/chatbot`, `/aat_solve`: 120/min per IP, input capped (4000 / 12000 chars), body capped 2 MB.
- Gemini key moved from the URL into the `x-goog-api-key` header (URLs end up in logs).

## Tests
`cd server1_portal && pytest` (33 tests, uses a fake IARE, never the real site). Also `server2_notifications/test_server2_limits.py`, `server3_ai_engine/test_server3_limits.py`.
Besides unit tests: every route's JSON was compared with the production code on the same fake IARE (14 routes identical), and a 100-user load test with a 1 s slow IARE: with 16 threads all 300 requests succeeded (slowly, IARE was the limit); with 40 threads 35 of 300 were shed with a fast 503 and the rest succeeded, no hang.

## Rollout (needs the owner, nothing is automatic)
1. Deploy to a NEW Render service first, point a test build at it, check.
2. Render start command (it overrides Procfile): `gunicorn app:app --workers 1 --threads 24 --worker-class gthread --timeout 60`; health check path `/health`.
3. Before switching production find out why the Sept 17-18 deploys failed (`update_failed`).
4. Optional env: `TOKEN_SECRET`, `CORS_ORIGINS`, `KEEP_ALIVE`, `IARE_MAX_CONCURRENT`, `NOTIFY_ADMIN_KEY`.

## Not fixed here (needs the Dart app)
- The app must stop relogin loops: back off on 429/503 (read `Retry-After`), one relogin per 401, no parallel duplicate calls. Check how the app treats 503 (earlier review found 503 treated as session expiry) before switching.
- Use `/lab_all` instead of one call per subject.
- Passwords in Firestore, public Firestore rules: separate security audit (his decision).
