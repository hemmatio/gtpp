# Metrolinx Open Data API Compliance & GO Bus Live Data Plan

> **Disclaimer:** This document is a technical engineering checklist comparing the GOTracker++ codebase against the **OPEN DATA - GO API Access and Use Agreement**. It is not formal legal advice.

---

## 1. Open Data API Compliance Checklist

To comply with the Metrolinx **OPEN DATA - GO API Access and Use Agreement** before registering and enabling a `METROLINX_API_KEY`:

### Required Code & Branding Changes

1. **Remove Non-API Scraping / Proxy Usage (Section 7c)**
   * *Requirement:* *"You must not employ scraping or similar techniques to aggregate, repurpose, republish or otherwise make use of any data from the GO Transit platform, other than the Data that is legitimately accessible to you via the GO Transit API."*
   * *Current gap:* [`gotracker_client.py`](gotracker_client.py) fetches rail data from `https://www.gotracker.ca/gotracker/mobile/proxy/web/...` (an undocumented frontend proxy).
   * *Action:* Migrate [`gotracker_client.py`](gotracker_client.py) rail polling to the official `api.openmetrolinx.com/OpenDataAPI/api/V1/` endpoints (`ServiceataGlance/Trains`, `ServiceUpdate/UnionDepartures/All`, `Stop/NextService/{StopCode}`, and GTFS-RT `TripUpdates`) combined with static `GO-GTFS.zip`.

2. **Remove Metrolinx / GO / GOTracker Trademarks & Add Unofficial Disclaimer (Sections 3 & 4)**
   * *Requirement:* *"the Metrolinx trademarks may not and shall not be used in association with the Data"* and *"You must not use the Metrolinx or GO Transit name in any way, and you must not make any suggestion, directly or indirectly, that your app is an official GO Transit app."*
   * *Current gap:*
     * App title/manifest uses **GOTracker++** (a variant of Metrolinx's **GOTracker** mark) in [`static/index.html`](static/index.html) and [`static/manifest.json`](static/manifest.json).
     * UI copy, `<meta>` tags, footer, and analytics descriptions reference `"GO Transit"` and `"GOTracker"` without an independent/unofficial disclaimer.
   * *Action:*
     * Rebrand the app name to an independent name without `"GO"`, `"GO Transit"`, or `"GOTracker"`.
     * Replace `"GO Transit"` / `"GOTracker"` in [`static/index.html`](static/index.html), [`static/manifest.json`](static/manifest.json), and [`static/app.js`](static/app.js) with neutral commuter terminology (e.g., *"Greater Toronto Area rail & bus tracker"*).
     * Add an explicit footer/guide notice: *"Independent, unofficial commuter tool — not affiliated with or endorsed by Metrolinx."*

3. **Prevent Public API / Feed Redistribution (Section 7a)**
   * *Requirement:* *"You must not redistribute Data within your own API, or other feed."*
   * *Current gap:* [`server.py`](server.py) exposes unauthenticated read-only JSON/CSV/SSE endpoints (`/api/live`, `/api/catalog`, `/api/stream`, `/api/trip/*`, `/api/analytics/export`) via `_READ_ONLY_UNCOOKIED_PATHS`.
   * *Action:* Require a valid browser session cookie (`gtpp_session`) or CSRF/origin check on `/api/live`, `/api/catalog`, `/api/stream`, and `/api/trip/*`, and restrict or remove raw schedule/live data exports if serving external users.

4. **Already Compliant**
   * **Section 7b (Non-commercial):** Free, self-hosted, no selling or licensing of Data.
   * **Section 7d (Distinct UI):** Custom dark theme, alert rules, platform predictor, and programmatically generated icons (no Metrolinx logos or look-alike design).
   * **Section 6 (Quotas):** [`TrackerPoller`](poller.py) deduplicates upstream requests across all users rather than polling per user.

---

## 2. Implementing Live GO Bus Data (`api.openmetrolinx.com`)

GOTracker++'s **Phase 1** (static `GO-GTFS.zip` bus schedules) displays scheduled off-peak bus departures (`mode = "bus"`) on rail corridors (`RH` Bus 61, `ST` Bus 70/71, `MI` Bus 21, etc.) with `info_status = "Scheduled"`.

**Phase 2** overlays real-time delays, cancellations, vehicle GPS, and Union Station Bus Terminal (USBT) / terminal bus bay assignments using the official Metrolinx Open Data API:

### A. Configuration
* Add `METROLINX_API_KEY = os.environ.get("METROLINX_API_KEY", "").strip()` in [`config.py`](config.py).
* When `METROLINX_API_KEY` is unset, the poller cleanly stays in Phase 1 (`Scheduled` GTFS bus departures only).

### B. Low-Overhead Global Polling (`poller.py` + `gotracker_client.py`)
Instead of polling per user or per bus stop, make **1–2 global requests** per active poll cycle:

1. **Live Bus Fleet / Delays (`ServiceataGlance/Buses.json` or GTFS-RT `Fleet/TripUpdates.json`)**
   * Endpoint:
     `GET https://api.openmetrolinx.com/OpenDataAPI/api/V1/ServiceataGlance/Buses.json?key={METROLINX_API_KEY}`
     *(or `Gtfs/Feed/TripUpdates.json?key={METROLINX_API_KEY}`)*
   * Returns all currently active in-service GO Buses, including route number, trip number, schedule adherence / delay seconds, cancellation status, and vehicle coordinates.
   * **Matching:** Match against today's `live_departures` rows where `mode = 'bus'` by `(bus_route, trip_number)` (or GTFS `trip_id`), updating:
     * `predicted_time`
     * `delay_sec`
     * `is_cancelled`
     * `info_status` (`"On Time"`, `"Delayed +Xm"`, or `"Cancelled"`)

2. **Live Bus Bays (`Stop/NextService/{StopCode}.json`)**
   * Endpoint:
     `GET https://api.openmetrolinx.com/OpenDataAPI/api/V1/Stop/NextService/02300.json?key={METROLINX_API_KEY}` *(for Union Station Bus Terminal `02300`, plus any major bus terminal with active user demand)*.
   * Extracts `ScheduledPlatform` / `ActualPlatform` (e.g., `"Bay 4"`) and `ComputedDepartureTime`.
   * Updates `platform` and `sch_track` on matching `live_departures` rows where `mode = 'bus'`.

### C. Notifications & UI Behavior
* **Live vs. Scheduled:** Only emit `delay`, `cancellation`, or `platform_assigned` (bus bay) notifications for `mode = 'bus'` trips when live Open Data API updates are present (never fire false `On Time` or `Bay` alerts for static GTFS-only rows).
* **User Preference:** Provide a per-user `include_buses` setting in Alerts so commuters can opt in or out of bus notifications independently of rail alerts.
