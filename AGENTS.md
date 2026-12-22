# GOTracker++ — Agent Context & Architecture Guide

> **Ground Truth Rule:** Treat the **source code as the hard truth**, not this document. Before relying on any route, schema column, constant, threshold, or UI behavior described below, verify it directly in the referenced file and question assumptions whenever code and prose diverge.  
> **Maintenance Rule:** Future agent sessions **must keep `AGENTS.md` up to date** in the same change set whenever architecture, database schemas, endpoints, polling behavior, UI flows, caching strategies, or operational gotchas change.

---

## 1. Project Overview & Stack

**GOTracker++** is a self-hosted GO Transit commuter dashboard, Union Station platform predictor, background notification engine, delay/estimation analytics tracker, and iOS-ready PWA.

* **Backend:** Python 3.11+ (`aiohttp`, `cryptography`, stdlib `sqlite3` in WAL mode). No ORM, no external task queue, no Redis.
* **Frontend:** Vanilla HTML/CSS/JS inside [`static/`](static/) (zero build step, no framework, bundled Lucide SVG sprite in [`static/icons.svg`](static/icons.svg)).
* **Timezone & Service Day:** Operational timezone is `America/Toronto` (`TORONTO_TZ`). GO Transit's operational `service_date` rolls over at **04:00 AM** (`today_service_date()` in [`config.py`](config.py)).
* **Tests:** No test runner directory exists yet; verify backend changes with `python3 -m py_compile` + `tempfile.TemporaryDirectory()` + `aiohttp.test_utils.TestClient`, and frontend changes with `node --check`.

---

## 2. Operations, Runtime & Cache-Busting Gotchas

### Server Daemon (`gotracker.sh` / `gotracker`)
* Runs [`server.py`](server.py) on port **`29843`** as a detached `setsid` supervisor loop (reparented to PID 1, tracked via `.gotracker.pid`) with an auto-restart loop logging to `server.log`.
* Commands: `./gotracker.sh {start|kill|restart|status|logs|open|cron}` (`./gotracker` is symlinked to `./gotracker.sh`).
* Public HTTPS origin (reverse-proxied): `https://gtpp.omidhemmati.com/`.

### Two-Layer Static Asset Cache Busting (CRITICAL)
Whenever modifying any file under `static/`:
1. **Bump `CACHE_NAME`** (e.g. `gotracker-pp-v25` -> `gotracker-pp-v26`) on line 1 of [`static/sw.js`](static/sw.js).
2. **Restart the server** (`./gotracker.sh restart`) — [`compute_asset_version()`](server.py) hashes `styles.css`, `app.js`, `icons.svg`, `icon-192.png`, and `apple-touch-icon.png` once at startup and injects `?v=<hash>` into HTML served at `/`.

### Live Database Safety (`data/gotracker.db`)
* Never pollute the production SQLite file during smoke checks.
* `session_middleware` in [`server.py`](server.py) mints new `users` rows on uncookied mutating requests and non-exempt `GET` routes.
* **Safe uncookied read-only GET probes:** `/static/*`, `/sw.js`, `/manifest.json`, `/api/health`, `/`, `/api/me`, `/api/catalog`, `/api/live`, `/api/events`, `/api/analytics`, `/api/analytics/export`, `/api/settings`, `/api/predict/platform`, `/api/push/vapid-public-key`, `/api/stream`, `/api/trip/*` (`_READ_ONLY_UNCOOKIED_PATHS`); uncookied `POST /api/poll`, `/api/telemetry/client`, and `/api/telemetry/error` also do not mint `users` rows.
* For isolated tests on real production data, use SQLite's read-only `.backup()` API into a `tempfile.TemporaryDirectory()` rather than touching `data/gotracker.db`.

---

## 3. Codebase Map

### Backend Modules
| File | Responsibility |
| :--- | :--- |
| [`config.py`](config.py) | Constants (`DEFAULT_PORT`, `GOTRACKER_BASE`, intervals, delay thresholds, `PINS_NAME_MAPPING`, `UNION_COORDS`), `now_toronto()`, `today_service_date()`. |
| [`gotracker_client.py`](gotracker_client.py) | Async HTTP client for `https://www.gotracker.ca/gotracker/mobile/proxy/web`. Handles `utf-8-sig` BOM JSON payloads, corridor/pattern catalog parsing, PINS station name resolution, Union departures, station signage, notices, and trip details. |
| [`poller.py`](poller.py) | `TrackerPoller` background loop, `evaluate_eligibility()`, `detect_trip_events()`, upstream query deduplication, snapshot logging, per-user notification evaluation, `__global__` network feed monitor, SSE broadcasting, and daily compaction. |
| [`db.py`](db.py) | `Database` repository (SQLite WAL + migrations, settings merge, auth/sessions/pairing, RLE snapshot deduplication, paginated scoped event queries, and `compact_snapshots()`). |
| [`server.py`](server.py) | `aiohttp` routes, `request_timeout_middleware` (15s timeout, exempting SSE `/api/stream`), `session_middleware`, per-user live payload assembly, pairing/device revocation, webhooks, exports, and programmatic PNG icon generation (`ensure_icons()`). |
| [`analytics.py`](analytics.py) | `compute_analytics()`, `collect_historical_platforms()`, `predict_platform()` (day-type/time segmentation with Ontario GO weekend-schedule holidays, rank-based recency decay `λ=0.85`, same-day Union disruption guard, and active platform-closure filtering via `extract_closed_platforms()`), `find_nearest_union_trip()`, and `export_analytics_data()`. |
| [`advisory_ai.py`](advisory_ai.py) | `AdvisoryInterpreter` 3-tier fallback router (`gemini-4-hydrogen` -> `gemini-3.5-flash-lite` -> `gemma-4-31b-it`), local safety boilerplate pre-filter, and `build_structured_advisories()`. |
| [`webpush.py`](webpush.py) | Pure `cryptography` RFC 8291/8292 `aes128gcm` + VAPID JWT Web Push (`VapidManager`) with dual-compatible Declarative Web Push (`web_push: 8030`) + legacy payload fields, `ntfy.sh`, and custom webhook dispatching (`dispatch_notification()`). |

### Frontend Modules (`static/`)
| File | Responsibility |
| :--- | :--- |
| [`static/index.html`](static/index.html) | 4-tab SPA shell (`board`, `alerts`, `analytics`, `system`), first-paint shimmer skeleton markup, help/confirm/analytics-info modals. |
| [`static/app.js`](static/app.js) | App state, SSE auto-refresh, departure board & expandable stop timeline, rules/triggers UI, GPS + Shortcuts webhooks, platform predictor, analytics tables, paginated events (`EVENTS_PAGE_SIZE = 20`), profile pairing & device cleanup, skeleton lifecycle guards, and Service Worker update handling. |
| [`static/styles.css`](static/styles.css) | Dark CARROT-inspired theme, mobile-first layout, `.btn-grid-2` / `.events-pager`, `.skel` shimmer & `prefers-reduced-motion` rules. |
| [`static/sw.js`](static/sw.js) | Network-first shell caching (`CACHE_NAME`), cache-first PNG icon assets (preventing push timeouts), immediate activation (`skipWaiting()` + `clients.claim()`), hardened dual-format Web Push handler (declarative + legacy fallback), `pushsubscriptionchange` auto-resync, and notification click focus/open handling. |
| [`static/manifest.json`](static/manifest.json) | Standalone PWA manifest (`start_url: "/"`, `display: "standalone"`). |

---

## 4. Core Architectural Flows & Invariants

### Multi-User Auth, Cookie Isolation & Pairing
* **Anonymous-first sessions:** Cookies (`gtpp_session`) store raw tokens; `sessions` stores SHA-256 `token_hash`. Legacy data was migrated onto `usr_legacy_0`.
* **Pairing & Device Management:**
  * Users sync another browser / installed iOS PWA via short-lived 6-char codes (`link_codes`, `/api/session/link-code` + `/api/session/claim-link`).
  * `POST /api/session/remove-other-devices` deletes other `sessions` (`token_hash != caller`) and `push_subscriptions` (`endpoint != keep_endpoint`) **strictly scoped to `request["user_id"]`** (caller keeps active cookie + current browser push endpoint).
  * `POST /api/session/reset` revokes only the caller's current cookie and mints a fresh `users` row + session.
* **Admin Gating & Telemetry:**
  * Admin endpoints (`POST /api/system/compact`, `GET /api/admin/users`, `GET /api/admin/errors`, `POST /api/admin/errors/clear`) are gated server-side via `_is_admin_user()` (`_ADMIN_PROFILE_NAME` in [`server.py`](server.py)); only a boolean `is_admin` flag is exposed to the frontend.
  * `sessions` tracks `last_ip` (from `X-Forwarded-For` / `X-Real-IP` / `request.remote`) and `client_info_json` (`POST /api/telemetry/client`), and `client_errors` logs browser JS errors (`POST /api/telemetry/error`, pruned after `14d` in `compact_snapshots()`).

### Background Poller & Upstream Deduplication ([`poller.py`](poller.py))
* **Intervals:** `POLL_INTERVAL_ACTIVE = 20s` when any saved-route departure is within `-20m..+60m` or any rule/location trigger is eligible; `POLL_INTERVAL_IDLE = 45s` otherwise.
* **Timers:** Catalog refreshes every `6h` (`CATALOG_REFRESH_SEC`), station notices every `5m` (`STATION_MSG_REFRESH_SEC`), snapshot compaction every `24h`.
* **Deduplicated Batch 1 (`asyncio.gather`):**
  1. Unique non-Union `(corridor, station)` pairs across active users (`signage_targets`, `union_targets`, `msg_targets`).
  2. Network-wide monitor (`__global__` feed): `DeparturesWithCoachCount/Union` + `Signage/Rail/{c}/UN` for all catalog corridors (`BR, GT, LE, LW, MI, RH, ST`) not already in `signage_targets`.
* **Batch 2 (Selective Trip Detail):** Up to `6` imminent/recent saved-route trips (`-35m..+45m`) lacking a `trip_outcomes` row fetch `/Schedule/Today/Trip/{trip}` (cached `25s` in `_detail_cache`) for static `schTrack` and final `completeInfo` departure actuals.
* **Alert Evaluation:** Inside `poll_once()`, skips passive stale guests lacking notification targets, custom settings, or recent browser activity; logs both `Sent` (`notified=1`) and `Logged` (`notified=0`, rule inactive/unmatched) events per user, deduplicated by `(service_date, trip_number, event_type, dedup_key)`. Also evaluates route-relevant `critical` advisories (`_evaluate_severe_advisory_alerts()`) at most once per `service_date` per `(user, msg_hash)` when `severe_advisory` is enabled and a rule/location trigger is active. Dead `404`/`410` Web Push subscriptions auto-delete in [`webpush.py`](webpush.py). `POST /api/push/subscribe` accepts optional `replaced_endpoint` to immediately prune a device's prior zombie endpoint on re-subscribe, and [`static/app.js`](static/app.js) runs `syncAndRecoverWebPush()` on boot/`visibilitychange` (respecting `gtpp_push_opted_out`) to re-sync, attempt silent re-subscribe when `Notification.permission === "granted"`, or show `#push-banner` if a user gesture is required.

### Database Schema & Compaction ([`db.py`](db.py))
* **Historical Stations (`station_history` + `app_meta`):** Keyed by `(corridor, station_code)` and updated on every `save_catalog()` (seeded on first boot from `catalog_cache`, `trip_snapshots`, `live_departures`, and a one-time `GO-GTFS.zip` import tracked by `app_meta.gtfs_seeded_at` inside `TrackerPoller.ensure_catalog()` so fresh deployments start with all 7 train corridors and stations with `gotracker.ca`-aligned names). `get_catalog()` and `ensure_catalog()` merge stations seen within `STATION_STALE_DAYS = 14` days back into `corridors[i].stops` and `stations`; stations unserviced for `>= 14` consecutive days are excluded and pruned during `compact_snapshots()`.
* **AI Advisory Cache & Audit History (`advisory_interpretations` + `advisory_history` + `site_notices`):** Keyed by SHA-256 `msg_hash` of whitespace-normalized advisory text (`GEMINI_API_KEY` loaded from `.env` in [`config.py`](config.py)). Combines user-station `gotracker.ca` notices, active corridor-anchor notices (every `5m`), and `gotransit.com` public SSR `staticUpdates` (`site_notices`, refreshed every `6h`). Records daily observations (`advisory_history`, keyed by `(service_date, msg_hash)`) with `sources_json` and `seen_count` for manual category audits, pre-filters static safety disclaimers locally, batches unseen messages via [`advisory_ai.py`](advisory_ai.py), enriches `advisories_by_dir` with `is_relevant` / `suspended_stations` escalation in [`server.py`](server.py), and retains records for `365` days (`ADVISORY_AI_RETENTION_DAYS`).
* **Physical Legs (`live_departures`), Daily GTFS Timetables (`rail_trip_stops`, `bus_trip_stops`), & Overrides (`superseded_rail_trips`):** `live_departures` is keyed by `(service_date, trip_number, origin_code, dest_code)` (`is_live=True`) and shared across all users; UI computes user-relative `"home_to_dest"` vs `"dest_to_home"` in `get_live_departures_for_route()`. `TrackerPoller.ensure_daily_schedules()` downloads `GO-GTFS.zip` on cold start / `service_date` rollover (`app_meta.rail_schedule_date` and `bus_schedule_date`) via `fetch_gtfs_daily_schedules()` + `save_daily_schedules()`, populating today's full rail (`route_type == "2"`) and bus (`route_type == "3"`) stop schedules so far-future trains render as `"Scheduled"` (`is_live=False`, dashed border/pill) until replaced by matching `live_departures` rows (deduplicated via exact `(trip_number, origin_code, dest_code)`, normalized `normalize_trip_number()` base digits for letter-suffixed overrides like `9017Q`, ±180s corridor override windows, and `superseded_rail_trips` for short-turned inbound signage trains missing `dest_code`); `/api/trip/{trip_number}` also falls back to `get_scheduled_rail_trip_detail()` if upstream detail is unavailable.
* **RLE Snapshots (`trip_snapshots`):** Identical consecutive observations (`_snapshot_state_key()`, bucketing delay into ~30s intervals while splitting across `MINOR_DELAY_SEC = 180`) update `last_seen_at` and increment `sample_count` instead of inserting new rows. `compact_snapshots()` merges remaining consecutive RLE runs, prunes snapshots `>180d`, events `>90d`, expired `sessions`/`link_codes`, stale untouched guest users, and orphan rows (running `VACUUM` when `total_cleaned >= 50` or forced).
* **Events Scopes & Pagination ([`db.py`](db.py), [`server.py`](server.py), [`static/app.js`](static/app.js)):**
  * `GET /api/events` supports `limit` (max 500; UI uses `EVENTS_PAGE_SIZE = 20`), `offset`, `type`, and `scope` (`"route"` or `"global"`), returning `{ scope, events, total, limit, offset, has_more }`.
  * `scope="global"` hides `('test_notification', 'location_change')` and deduplicates physical events via `ROW_NUMBER() OVER (PARTITION BY service_date, trip, event_type, station_code, title ...)` prioritizing **caller `user_id` (`0`) → `'__global__'` (`1`) → other users (`2`)**.
  * Frontend renders `Sent`/`Logged` (+ `rule_matched`) **only** when `ev.user_id === myUserId` (or non-global route scope), and renders `Network` (hiding `rule_matched`) for `'__global__'` or any non-caller row.

### Frontend UX Invariants ([`static/index.html`](static/index.html), [`static/styles.css`](static/styles.css), [`static/app.js`](static/app.js))
* **Zero-Shift Skeletons:** Initial HTML ships shimmer placeholders using the real card/table/row CSS classes (`line-height` and borders match loaded DOM); JS clears `aria-busy`, avoids re-flashing skeletons on background polls or repeat tab visits (`analyticsLoaded`, `eventsLoaded`, `systemLoaded`, `predLoaded`), locks `#pred-result` `minHeight` during interactive predictor fetches, and disables `#events-pagination` controls instead of hiding `#events-pagination` during filter/page loads inside the fixed-`400px` `#events-list`.
* **CSS Specificity Trap:** `.pill.muted.skel`, `.btn-small.secondary.skel`, `.cand-bar > .skel.skel-bar`, etc. must stay listed with equal/higher specificity than base component rules so shimmer backgrounds aren't overridden by solid component backgrounds. Also keep `width: auto` on `.btn-row > .btn-{primary,secondary,danger}` and use `.btn-grid-2` for balanced multi-row action grids on iOS WebKit.

---

## 5. Known Platform & Scaling Constraints

* **Upstream Rate-Limit Exposure (`gotracker.ca`):** Upstream is `Microsoft-IIS/10.0` behind Azure Application Gateway (no Cloudflare challenge headers observed). Currently hits ~10–16 concurrent requests every 20s (~40k–55k/day) with no `asyncio.Semaphore` and no exponential backoff on `429`/`503`. Adding tiered idle intervals (e.g. slower Global Scope polling / slower polling without armed rules or SSE viewers), a small semaphore, and failure backoff are high-leverage improvements if needed.
* **User Scaling Envelope (as currently built):** ~50–150 active users / ≤15–20 distinct stations comfortably; degrades past ~250–500 users due to sequential `await dispatch_notification()` inside `poll_once()`, `O(legs × users)` alert scanning, per-`/api/live` calls running `collect_historical_platforms(days=90)` simultaneously on SSE broadcasts, per-call SQLite connections/PRAGMAs, and `candidates[:6]` global detail cap.
* **iOS PWA / App Store Reality:** Browser Web Push (`PushManager`) works on iOS 16.4+ **only inside installed Home Screen PWAs**, not browser tabs or `WKWebView` wrappers (shipping to the iOS App Store would require native APNs + bearer token auth + Apple Developer Program / Xcode + App Review guideline 4.2/5.2 changes).

---

## 6. Verification Checklist After Edits

```bash
# 1. Static checks
python3 -m py_compile *.py && node --check static/app.js && node --check static/sw.js

# 2. Bump CACHE_NAME in static/sw.js if static/* changed, then restart daemon
./gotracker.sh restart && sleep 4

# 3. Verify live server health, SW cache name, and safe read-only endpoints
curl -fsS https://gtpp.omidhemmati.com/api/health
curl -fsS https://gtpp.omidhemmati.com/sw.js | head -n 5
curl -fsS "https://gtpp.omidhemmati.com/api/events?scope=global&limit=5&offset=0"
```
