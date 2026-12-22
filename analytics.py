"""Analytics engine for delay distributions, misleading estimations (prediction drift), and platform patterns."""

import csv
import io
import json
import re
import statistics
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any

from config import MINOR_DELAY_SEC, SERVICE_GUARANTEE_SEC, TORONTO_TZ, now_toronto, today_service_date
from db import Database


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt.replace(tzinfo=TORONTO_TZ) if dt.tzinfo is None else dt.astimezone(TORONTO_TZ)
    except Exception:
        return None


def compute_analytics(db: Database, days: int = 30, user_id: str | None = None) -> dict[str, Any]:
    """Compute delay KPIs, prediction-drift ('misleading estimations') buckets, and platform patterns."""
    cutoff = (now_toronto() - timedelta(days=days)).strftime("%Y-%m-%d")
    counts = db.get_counts(user_id=user_id)

    with db.connect() as conn:
        outcomes = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM trip_outcomes WHERE service_date >= ? ORDER BY recorded_at DESC",
                (cutoff,),
            ).fetchall()
        ]
        snapshots = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM trip_snapshots WHERE service_date >= ? ORDER BY captured_at ASC",
                (cutoff,),
            ).fetchall()
        ]

    # Index snapshots by (service_date, trip_number)
    snap_by_trip: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for s in snapshots:
        snap_by_trip.setdefault((s["service_date"], s["trip_number"]), []).append(s)

    # Fallback to latest snapshot per trip if outcomes haven't accumulated yet
    using_fallback = False
    records = outcomes
    if not records and snap_by_trip:
        using_fallback = True
        records = [snaps[-1] for snaps in snap_by_trip.values()]

    delays = [int(r.get("delay_sec") or 0) for r in records if r.get("delay_sec") is not None]
    avg_delay_min = round(statistics.mean(delays) / 60.0, 2) if delays else 0.0
    median_delay_min = round(statistics.median(delays) / 60.0, 2) if delays else 0.0
    max_delay_min = round(max(delays) / 60.0, 1) if delays else 0.0
    on_time_pct = (
        round(100.0 * sum(1 for d in delays if d < MINOR_DELAY_SEC) / len(delays), 1)
        if delays
        else 100.0
    )
    service_guarantee_hits = sum(1 for d in delays if d >= SERVICE_GUARANTEE_SEC)

    # Short train rate from snapshots
    coach_snaps = [
        s for s in snapshots
        if s.get("coach_count") is not None and s.get("scheduled_coach_count") is not None
    ]
    short_trips = {
        (s["service_date"], s["trip_number"])
        for s in coach_snaps
        if s["coach_count"] < s["scheduled_coach_count"]
    }
    all_coach_trips = {(s["service_date"], s["trip_number"]) for s in coach_snaps}
    short_train_pct = (
        round(100.0 * len(short_trips) / len(all_coach_trips), 1)
        if all_coach_trips
        else 0.0
    )

    # Platform announcement lead time (scoped to Union Station where gate drops happen) & schTrack accuracy
    union_lead_secs = [
        int(o["platform_lead_sec"])
        for o in outcomes
        if o.get("stop_code") == "UN" and o.get("platform_lead_sec") is not None and o["platform_lead_sec"] >= 0
    ]
    avg_platform_lead_min = round(statistics.mean(union_lead_secs) / 60.0, 1) if union_lead_secs else None

    track_pairs = [
        (str(o.get("sch_track") or "").strip(), str(o.get("act_track") or "").strip())
        for o in outcomes
        if str(o.get("sch_track") or "").strip() and str(o.get("act_track") or "").strip() not in ("", "-")
    ]
    sch_track_match_pct = (
        round(100.0 * sum(1 for s, a in track_pairs if a in s.split("&") or s == a) / len(track_pairs), 1)
        if track_pairs
        else None
    )

    # Misleading Estimations (Prediction Drift) across lead-time buckets
    buckets_spec = [
        ("T-30m", 25 * 60, 35 * 60),
        ("T-15m", 12 * 60, 18 * 60),
        ("T-10m", 8 * 60, 12 * 60),
        ("T-5m", 3 * 60, 7 * 60),
    ]
    bucket_data: dict[str, list[tuple[int, int]]] = {b[0]: [] for b in buckets_spec}

    for o in outcomes:
        sched_dt = _parse_iso(o.get("scheduled_time"))
        if not sched_dt or o.get("delay_sec") is None:
            continue
        act_delay = int(o["delay_sec"])
        trip_snaps = snap_by_trip.get((o["service_date"], o["trip_number"]), [])
        if not trip_snaps:
            continue

        for label, min_lead, max_lead in buckets_spec:
            win_start = sched_dt - timedelta(seconds=max_lead)
            win_end = sched_dt - timedelta(seconds=min_lead)
            target_dt = sched_dt - timedelta(seconds=(min_lead + max_lead) / 2.0)
            best_snap = None
            best_dist = 1e9
            for s in trip_snaps:
                cap_dt = _parse_iso(s.get("captured_at"))
                if not cap_dt:
                    continue
                end_dt = _parse_iso(s.get("last_seen_at")) or cap_dt
                if end_dt < cap_dt:
                    end_dt = cap_dt
                if cap_dt <= win_end and end_dt >= win_start:
                    if cap_dt <= target_dt <= end_dt:
                        dist = 0.0
                    else:
                        dist = min(
                            abs((target_dt - cap_dt).total_seconds()),
                            abs((target_dt - end_dt).total_seconds()),
                        )
                    if dist < best_dist:
                        best_dist = dist
                        best_snap = s
            if best_snap is not None:
                pred_delay = int(best_snap.get("delay_sec") or 0)
                bucket_data[label].append((pred_delay, act_delay))

    prediction_drift = []
    for label, _, _ in buckets_spec:
        pairs = bucket_data[label]
        if not pairs:
            prediction_drift.append(
                {
                    "bucket": label,
                    "sample_count": 0,
                    "mean_abs_error_min": None,
                    "mean_underestimation_min": None,
                    "phantom_ontime_pct": None,
                }
            )
            continue
        abs_errs = [abs(a - p) / 60.0 for p, a in pairs]
        under = [(a - p) / 60.0 for p, a in pairs]
        pred_ontime = [(p, a) for p, a in pairs if p < 180]
        phantom_pct = (
            round(100.0 * sum(1 for _, a in pred_ontime if a >= 300) / len(pred_ontime), 1)
            if pred_ontime
            else 0.0
        )
        prediction_drift.append(
            {
                "bucket": label,
                "sample_count": len(pairs),
                "mean_abs_error_min": round(statistics.mean(abs_errs), 2),
                "mean_underestimation_min": round(statistics.mean(under), 2),
                "phantom_ontime_pct": phantom_pct,
            }
        )

    # Hourly delay breakdown
    hourly: dict[int, list[int]] = {}
    for r in records:
        dt = _parse_iso(r.get("scheduled_time"))
        if dt and r.get("delay_sec") is not None:
            hourly.setdefault(dt.hour, []).append(int(r["delay_sec"]))
    hourly_breakdown = [
        {
            "hour": h,
            "label": f"{h:02d}:00",
            "samples": len(ds),
            "avg_delay_min": round(statistics.mean(ds) / 60.0, 1),
        }
        for h, ds in sorted(hourly.items())
    ]

    return {
        "days": days,
        "data_source": "snapshots_fallback" if using_fallback else "outcomes",
        "kpis": {
            "total_snapshots": counts["snapshots_count"],
            "snapshot_observations": counts.get("snapshot_observations", counts["snapshots_count"]),
            "total_outcomes": counts["outcomes_count"],
            "outcome_sample_count": len(records),
            "total_events": counts["events_count"],
            "notifications_sent": counts["notified_count"],
            "avg_delay_min": avg_delay_min,
            "median_delay_min": median_delay_min,
            "max_delay_min": max_delay_min,
            "on_time_pct": on_time_pct,
            "service_guarantee_hits": service_guarantee_hits,
            "short_train_pct": short_train_pct,
            "avg_platform_lead_min": avg_platform_lead_min,
            "sch_track_match_pct": sch_track_match_pct,
        },
        "prediction_drift": prediction_drift,
        "hourly_breakdown": hourly_breakdown,
    }


def export_analytics_data(db: Database, table: str = "snapshots", fmt: str = "csv") -> tuple[str, str]:
    """Export snapshots, outcomes, or events as CSV or JSON string. Returns (content_type, body)."""
    table_map = {
        "snapshots": "SELECT * FROM trip_snapshots ORDER BY captured_at DESC LIMIT 10000",
        "outcomes": "SELECT * FROM trip_outcomes ORDER BY recorded_at DESC LIMIT 10000",
        "events": "SELECT * FROM events ORDER BY created_at DESC LIMIT 10000",
    }
    sql = table_map.get(table, table_map["snapshots"])
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(sql).fetchall()]

    if fmt == "json":
        import json
        return "application/json", json.dumps(rows, indent=2)

    output = io.StringIO()
    if rows:
        writer = csv.DictWriter(output, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    return "text/csv", output.getvalue()


def _to_minutes(val: str | None) -> int | None:
    if not val or not isinstance(val, str):
        return None
    dt = _parse_iso(val)
    if dt:
        return dt.hour * 60 + dt.minute
    s = val.strip()
    if ":" in s:
        try:
            parts = s.split(":")
            return int(parts[0]) * 60 + int(parts[1])
        except Exception:
            return None
    return None


def _circ_min_diff(m1: int, m2: int) -> int:
    d = abs(m1 - m2)
    return min(d, 1440 - d)


_CLOSURE_RE = re.compile(
    r"\bplatforms?\s+(\d+(?:\s*(?:&|and)\s*\d+)?)\b[^.?!]{0,40}\b(?:will be|is|are)\s+(?:temporarily\s+)?(?:out of service|closed|unavailable)\b",
    re.IGNORECASE,
)
_NON_PLATFORM_SUBJECTS = ("elevator", "escalator", "tunnel", "stair", "entrance", "exit")
_FUTURE_START_RE = re.compile(r"\b(?:starting|beginning|effective)\b", re.IGNORECASE)


def _easter_sunday(year: int) -> date:
    """Compute Gregorian Easter Sunday using the Meeus/Jones/Butcher algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _ontario_weekend_schedule_holidays(year: int) -> set[date]:
    easter = _easter_sunday(year)
    good_friday = easter - timedelta(days=2)
    # Victoria Day: Monday preceding May 25
    may25 = date(year, 5, 25)
    victoria_day = may25 - timedelta(days=(may25.weekday() - 0) % 7 or 7)
    return {
        date(year, 1, 1),                        # New Year's Day
        _nth_weekday_of_month(year, 2, 0, 3),    # Family Day (3rd Mon Feb)
        good_friday,                             # Good Friday
        victoria_day,                            # Victoria Day
        date(year, 7, 1),                        # Canada Day
        _nth_weekday_of_month(year, 8, 0, 1),    # Civic Holiday (1st Mon Aug)
        _nth_weekday_of_month(year, 9, 0, 1),    # Labour Day (1st Mon Sep)
        _nth_weekday_of_month(year, 10, 0, 2),   # Thanksgiving (2nd Mon Oct)
        date(year, 12, 25),                      # Christmas Day
        date(year, 12, 26),                      # Boxing Day
    }


def is_go_weekend_schedule(service_date: str) -> bool:
    """Return True if service_date is a weekend or Ontario GO weekend-schedule holiday."""
    try:
        dt = date.fromisoformat(str(service_date)[:10])
    except Exception:
        return False
    if dt.weekday() >= 5:
        return True
    return dt in _ontario_weekend_schedule_holidays(dt.year)


def schedule_day_type(service_date: str) -> str:
    return "weekend" if is_go_weekend_schedule(service_date) else "weekday"


def _tokenize_track(val: str | None) -> set[str]:
    if not val:
        return set()
    return {tok.strip() for tok in re.split(r"[&/]", str(val)) if tok.strip() and tok.strip() != "-"}


def extract_closed_platforms(advisory_texts: list[str]) -> set[str]:
    """Extract currently closed Union platform numbers, ignoring elevators/tunnels and future notices."""
    closed: set[str] = set()
    for text in advisory_texts:
        s = str(text or "")
        for m in _CLOSURE_RE.finditer(s):
            prefix = s[max(0, m.start() - 50):m.start()]
            prefix_low = prefix.lower()
            if any(subj in prefix_low for subj in _NON_PLATFORM_SUBJECTS):
                continue
            if _FUTURE_START_RE.search(prefix):
                continue
            raw = m.group(1)
            for tok in re.split(r"\s*(?:&|and)\s*", raw, flags=re.IGNORECASE):
                tok = tok.strip()
                if tok.isdigit():
                    closed.add(tok)
    return closed


def collect_historical_platforms(
    db: Database,
    days: int = 90,
    target_date: str | None = None,
) -> dict[str, Any]:
    """Aggregate day-type-segmented platform history, closure advisories, and same-day Union drift."""
    resolved_target = target_date or today_service_date()
    try:
        target_dt_obj = datetime.strptime(resolved_target[:10], "%Y-%m-%d")
    except Exception:
        resolved_target = today_service_date()
        target_dt_obj = datetime.strptime(resolved_target[:10], "%Y-%m-%d")
    cutoff = (target_dt_obj - timedelta(days=days)).strftime("%Y-%m-%d")

    with db.connect() as conn:
        outcomes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT service_date, trip_number, stop_code, corridor, scheduled_time,
                       sch_track, act_track, platform_lead_sec
                FROM trip_outcomes
                WHERE service_date >= ? AND service_date <= ?
                  AND act_track IS NOT NULL AND act_track NOT IN ('', '-')
                """,
                (cutoff, resolved_target),
            ).fetchall()
        ]
        snapshots = [
            dict(r)
            for r in conn.execute(
                """
                SELECT captured_at, service_date, trip_number, station_code, corridor,
                       scheduled_time, platform, sch_track
                FROM trip_snapshots
                WHERE service_date >= ? AND service_date <= ?
                  AND platform IS NOT NULL AND platform NOT IN ('', '-')
                ORDER BY captured_at ASC
                """,
                (cutoff, resolved_target),
            ).fetchall()
        ]
        notice_texts: list[str] = []
        try:
            sm_rows = conn.execute(
                "SELECT messages_json FROM station_messages WHERE station_code = 'UN' AND messages_json IS NOT NULL"
            ).fetchall()
            for r in sm_rows:
                parsed = json.loads(r["messages_json"] or "[]")
                if isinstance(parsed, list):
                    notice_texts.extend(str(m) for m in parsed if m)
        except Exception:
            pass
        try:
            sn_rows = conn.execute(
                "SELECT messages_json FROM site_notices WHERE code = 'UN' AND messages_json IS NOT NULL"
            ).fetchall()
            for r in sn_rows:
                parsed = json.loads(r["messages_json"] or "[]")
                if isinstance(parsed, list):
                    notice_texts.extend(str(m) for m in parsed if m and "platform" in str(m).lower())
        except Exception:
            pass

    closed_union_platforms = extract_closed_platforms(notice_texts)

    # One observation per (service_date, trip_number, origin_code), preferring ground-truth outcomes
    obs_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    first_seen_at: dict[tuple[str, str, str], datetime] = {}

    for s in snapshots:
        key = (s["service_date"], str(s["trip_number"]), s["station_code"])
        cap_dt = _parse_iso(s.get("captured_at"))
        if cap_dt and key not in first_seen_at:
            first_seen_at[key] = cap_dt
        sched_dt = _parse_iso(s.get("scheduled_time"))
        lead_sec = None
        if sched_dt and key in first_seen_at:
            lead_sec = max(0, int((sched_dt - first_seen_at[key]).total_seconds()))
        obs_map[key] = {
            "service_date": s["service_date"],
            "day_type": schedule_day_type(s["service_date"]),
            "trip_number": str(s["trip_number"]),
            "origin_code": s["station_code"],
            "corridor": s["corridor"],
            "scheduled_time": s.get("scheduled_time"),
            "dep_min": _to_minutes(s.get("scheduled_time")),
            "platform": str(s["platform"]).strip(),
            "sch_track": str(s.get("sch_track") or "").strip(),
            "lead_sec": lead_sec,
        }

    for o in outcomes:
        key = (o["service_date"], str(o["trip_number"]), o["stop_code"])
        obs_map[key] = {
            "service_date": o["service_date"],
            "day_type": schedule_day_type(o["service_date"]),
            "trip_number": str(o["trip_number"]),
            "origin_code": o["stop_code"],
            "corridor": o["corridor"],
            "scheduled_time": o.get("scheduled_time"),
            "dep_min": _to_minutes(o.get("scheduled_time")),
            "platform": str(o["act_track"]).strip(),
            "sch_track": str(o.get("sch_track") or "").strip(),
            "lead_sec": o.get("platform_lead_sec"),
        }

    by_trip: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_trip_dt: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    by_corridor: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_corridor_dt: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    track_pairs: list[tuple[str, str]] = []
    same_day_union: list[dict[str, Any]] = []

    for row in obs_map.values():
        if row["service_date"] == resolved_target:
            if row["origin_code"] == "UN":
                same_day_union.append(row)
            continue
        if row["service_date"] > resolved_target:
            continue
        dt_key = row["day_type"]
        by_trip.setdefault((row["origin_code"], row["trip_number"]), []).append(row)
        by_trip_dt.setdefault((row["origin_code"], row["trip_number"], dt_key), []).append(row)
        by_corridor.setdefault((row["origin_code"], row["corridor"]), []).append(row)
        by_corridor_dt.setdefault((row["origin_code"], row["corridor"], dt_key), []).append(row)
        st = row.get("sch_track", "")
        pl = row.get("platform", "")
        if st and st != "-" and pl and pl != "-":
            track_pairs.append((st, pl))

    # Same-day Union disruption drift check against prior same-day-type historical modes
    drift_checked = 0
    drift_mismatched = 0
    drift_by_plat: dict[str, dict[str, int]] = {}
    for row in same_day_union:
        hist_rows = by_trip_dt.get(("UN", row["trip_number"], row["day_type"]), [])
        if len(hist_rows) < 2:
            continue
        exp_plat = Counter(r["platform"] for r in hist_rows).most_common(1)[0][0]
        is_miss = exp_plat != row["platform"]
        drift_checked += 1
        if is_miss:
            drift_mismatched += 1
        bucket = drift_by_plat.setdefault(exp_plat, {"checked": 0, "mismatched": 0})
        bucket["checked"] += 1
        if is_miss:
            bucket["mismatched"] += 1

    same_day_drift = {
        "service_date": resolved_target,
        "checked": drift_checked,
        "mismatched": drift_mismatched,
        "by_platform": drift_by_plat,
    }

    sch_match_pct = (
        round(100.0 * sum(1 for s, a in track_pairs if a in s.split("&") or s == a) / len(track_pairs), 1)
        if len(track_pairs) >= 3
        else None
    )
    return {
        "by_trip": by_trip,
        "by_trip_dt": by_trip_dt,
        "by_corridor": by_corridor,
        "by_corridor_dt": by_corridor_dt,
        "sch_track_match_pct": sch_match_pct,
        "target_date": resolved_target,
        "closed_union_platforms": closed_union_platforms,
        "same_day_drift": same_day_drift,
    }


def _summarize_candidates(
    rows: list[dict[str, Any]],
    decay: float = 0.85,
    closed_platforms: set[str] | None = None,
) -> dict[str, Any]:
    ordered = sorted(rows, key=lambda r: (r.get("service_date") or "", r.get("scheduled_time") or ""))
    closed = closed_platforms or set()
    dropped_closed_set: set[str] = set()
    filtered: list[dict[str, Any]] = []
    if closed:
        for r in ordered:
            hit = _tokenize_track(r.get("platform")) & closed
            if hit:
                dropped_closed_set.update(hit)
            else:
                filtered.append(r)
    else:
        filtered = ordered

    all_closed = bool(closed) and len(ordered) > 0 and len(filtered) == 0
    dropped_closed_platforms = sorted(dropped_closed_set, key=lambda x: (len(x), x))
    use_rows = filtered if filtered else ordered

    weights_by_plat: dict[str, float] = {}
    counts_by_plat: dict[str, int] = {}
    all_weights: list[float] = []
    leads: list[int] = []
    n_use = len(use_rows)
    for idx, r in enumerate(use_rows):
        rank = (n_use - 1) - idx  # 0 for newest run
        w = decay ** rank
        p = r["platform"]
        weights_by_plat[p] = weights_by_plat.get(p, 0.0) + w
        counts_by_plat[p] = counts_by_plat.get(p, 0) + 1
        all_weights.append(w)
        if r.get("lead_sec") is not None and r["lead_sec"] >= 0:
            leads.append(int(r["lead_sec"]))

    w_total = sum(all_weights)
    w_sq = sum(w * w for w in all_weights)
    n_eff = (w_total * w_total / w_sq) if w_sq > 0 else 0.0
    sorted_w = sorted(weights_by_plat.items(), key=lambda x: (-x[1], -counts_by_plat[x[0]], x[0]))
    top_plat, top_w = sorted_w[0]
    p_top = top_w / w_total if w_total > 0 else 0.0

    candidates = [
        {
            "platform": p,
            "count": counts_by_plat[p],
            "pct": round(100.0 * w / w_total, 1) if w_total > 0 else 0.0,
        }
        for p, w in sorted_w[:5]
    ]
    avg_lead = round(statistics.mean(leads) / 60.0, 1) if leads else None
    last_disagreed = bool(use_rows and use_rows[-1]["platform"] != top_plat)
    recent_disagree = sum(1 for r in use_rows[-2:] if r["platform"] != top_plat)

    return {
        "top_plat": top_plat,
        "p_top": p_top,
        "n_raw": n_use,
        "n_eff": n_eff,
        "candidates": candidates,
        "avg_lead": avg_lead,
        "dropped_closed_platforms": dropped_closed_platforms,
        "all_closed": all_closed,
        "last_disagreed": last_disagreed,
        "recent_disagree": recent_disagree,
    }


def predict_platform(
    db: Database | None,
    trip_number: str | None,
    corridor: str,
    origin_code: str = "UN",
    scheduled_time: str | None = None,
    sch_track: str = "",
    days: int = 90,
    hist_cache: dict[str, Any] | None = None,
    service_date: str | None = None,
    decay: float = 0.85,
) -> dict[str, Any]:
    """Predict likely boarding platform with day-type/time segmentation, recency decay, and drift/closure guards."""
    hist = (
        hist_cache
        if hist_cache is not None
        else collect_historical_platforms(db, days=days, target_date=service_date)
    )
    target_date = service_date or hist.get("target_date") or today_service_date()
    target_dt = schedule_day_type(target_date)
    closed: set[str] = set(hist.get("closed_union_platforms") or set()) if origin_code == "UN" else set()
    same_day_drift = hist.get("same_day_drift") or {}

    clean_sch = str(sch_track or "").strip()
    if clean_sch == "-":
        clean_sch = ""

    trip_str = str(trip_number) if trip_number else ""
    target_min = _to_minutes(scheduled_time)

    by_trip = hist.get("by_trip") or {}
    by_corridor = hist.get("by_corridor") or {}
    by_trip_dt = hist.get("by_trip_dt")
    by_corridor_dt = hist.get("by_corridor_dt")
    if by_trip_dt is None:
        by_trip_dt = {}
        for (oc, tn), rows in by_trip.items():
            for r in rows:
                rdt = r.get("day_type") or schedule_day_type(r.get("service_date", ""))
                by_trip_dt.setdefault((oc, tn, rdt), []).append(r)
    if by_corridor_dt is None:
        by_corridor_dt = {}
        for (oc, cr), rows in by_corridor.items():
            for r in rows:
                rdt = r.get("day_type") or schedule_day_type(r.get("service_date", ""))
                by_corridor_dt.setdefault((oc, cr, rdt), []).append(r)

    same_trip_all = by_trip.get((origin_code, trip_str), []) if trip_str else []
    same_trip_dt = by_trip_dt.get((origin_code, trip_str, target_dt), []) if trip_str else []
    same_trip_dt_time = (
        [
            r for r in same_trip_dt
            if r.get("dep_min") is not None and _circ_min_diff(r["dep_min"], target_min) <= 10
        ]
        if (target_min is not None and same_trip_dt)
        else []
    )
    same_corr_all = by_corridor.get((origin_code, corridor), [])
    same_corr_dt = by_corridor_dt.get((origin_code, corridor, target_dt), [])
    same_corr_dt_time = (
        [
            r for r in same_corr_dt
            if r.get("dep_min") is not None and _circ_min_diff(r["dep_min"], target_min) <= 20
        ]
        if (target_min is not None and same_corr_dt)
        else []
    )

    chosen_rows: list[dict[str, Any]] | None = None
    source = "none"
    source_label = ""
    base_scale = 100.0
    prior_k = 1.5
    max_cap = 98
    cross_day_fallback = False

    if same_trip_dt_time:
        chosen_rows = same_trip_dt_time
        source = "exact_trip"
        n_lbl = len(chosen_rows)
        source_label = f"Exact trip #{trip_str} {target_dt} history ({n_lbl} day{'s' if n_lbl != 1 else ''})"
        base_scale, prior_k, max_cap = 100.0, 1.5, 98
    elif same_trip_dt:
        chosen_rows = same_trip_dt
        source = "exact_trip"
        n_lbl = len(chosen_rows)
        source_label = f"Exact trip #{trip_str} {target_dt} history ({n_lbl} day{'s' if n_lbl != 1 else ''})"
        base_scale, prior_k, max_cap = 100.0, 1.5, 98
    elif same_corr_dt_time:
        chosen_rows = same_corr_dt_time
        source = "corridor_time"
        n_lbl = len(chosen_rows)
        source_label = f"{corridor} {target_dt} departures within +/-20m ({n_lbl} sample{'s' if n_lbl != 1 else ''})"
        base_scale, prior_k, max_cap = 75.0, 2.0, 75
    elif same_trip_all:
        chosen_rows = same_trip_all
        source = "exact_trip"
        cross_day_fallback = True
        other_dt = "weekday" if target_dt == "weekend" else "weekend"
        n_lbl = len(chosen_rows)
        source_label = f"{other_dt.capitalize()} fallback for trip #{trip_str} ({n_lbl} sample{'s' if n_lbl != 1 else ''}; no {target_dt} history yet)"
        base_scale, prior_k, max_cap = 65.0, 2.0, 40
    elif same_corr_dt:
        chosen_rows = same_corr_dt
        source = "corridor"
        n_lbl = len(chosen_rows)
        source_label = f"{corridor} {target_dt} corridor baseline ({n_lbl} sample{'s' if n_lbl != 1 else ''})"
        base_scale, prior_k, max_cap = 55.0, 2.5, 60
    elif same_corr_all:
        chosen_rows = same_corr_all
        source = "corridor"
        cross_day_fallback = True
        other_dt = "weekday" if target_dt == "weekend" else "weekend"
        n_lbl = len(chosen_rows)
        source_label = f"{corridor} {other_dt} baseline ({n_lbl} sample{'s' if n_lbl != 1 else ''}; no {target_dt} history yet)"
        base_scale, prior_k, max_cap = 50.0, 2.5, 40

    if not chosen_rows:
        sch_closed = bool(closed and (_tokenize_track(clean_sch) & closed))
        if clean_sch and not sch_closed:
            base_pct = hist["sch_track_match_pct"] if hist.get("sch_track_match_pct") is not None else 38.0
            conf_pct = max(20, min(70, round(base_pct)))
            return {
                "platform": clean_sch,
                "confidence_pct": conf_pct,
                "sample_days": 0,
                "source": "schedule_hint",
                "source_label": "Scheduled track hint (no historical runs logged yet)",
                "candidates": [{"platform": clean_sch, "count": 0, "pct": conf_pct}],
                "scheduled_track": clean_sch,
                "avg_lead_min": None,
                "day_type": target_dt,
                "cross_day_fallback": False,
                "warning": None,
                "low_confidence": conf_pct < 50,
            }
        warn = (
            f"Platform {', '.join(sorted(_tokenize_track(clean_sch) & closed))} out of service"
            if sch_closed
            else None
        )
        return {
            "platform": None,
            "confidence_pct": 0,
            "sample_days": 0,
            "source": "none",
            "source_label": "No historical platform data collected for this line yet",
            "candidates": [],
            "scheduled_track": clean_sch or None,
            "avg_lead_min": None,
            "day_type": target_dt,
            "cross_day_fallback": False,
            "warning": warn,
            "low_confidence": True,
        }

    summ = _summarize_candidates(chosen_rows, decay=decay, closed_platforms=closed)
    top_plat = summ["top_plat"]
    dropped_closed = summ["dropped_closed_platforms"]

    if summ["all_closed"]:
        return {
            "platform": None,
            "confidence_pct": 0,
            "sample_days": 0,
            "source": "none",
            "source_label": f"Platform {', '.join(dropped_closed)} out of service",
            "candidates": [],
            "scheduled_track": clean_sch or None,
            "avg_lead_min": None,
            "day_type": target_dt,
            "cross_day_fallback": cross_day_fallback,
            "warning": f"Platform {', '.join(dropped_closed)} out of service",
            "low_confidence": True,
        }

    conf = summ["p_top"] * (summ["n_eff"] / (summ["n_eff"] + prior_k)) * base_scale
    if clean_sch and (top_plat == clean_sch or top_plat in clean_sch.split("&")):
        conf += 8.0

    warning: str | None = None
    if dropped_closed:
        max_cap = min(max_cap, 55)
        warning = f"Platform {', '.join(dropped_closed)} out of service — showing alternate history"

    if summ["last_disagreed"]:
        max_cap = min(max_cap, 45 if summ["recent_disagree"] >= 2 else 60)

    if origin_code == "UN" and same_day_drift.get("service_date") == target_date:
        by_plat_drift = same_day_drift.get("by_platform") or {}
        plat_drift = by_plat_drift.get(top_plat)
        total_chk = int(same_day_drift.get("checked") or 0)
        total_miss = int(same_day_drift.get("mismatched") or 0)
        if plat_drift and plat_drift["mismatched"] >= 2 and (plat_drift["mismatched"] / plat_drift["checked"]) >= 0.5:
            max_cap = min(max_cap, 45)
            if not warning:
                warning = f"Platform {top_plat} trains shifted today — watch departure boards"
        elif total_chk >= 4 and (total_miss / total_chk) >= 0.30:
            max_cap = min(max_cap, 50)
            if not warning:
                warning = "Unusual track assignments at Union today — watch departure boards"

    conf_pct = max(5, min(max_cap, round(conf)))
    return {
        "platform": top_plat,
        "confidence_pct": conf_pct,
        "sample_days": summ["n_raw"],
        "source": source,
        "source_label": source_label,
        "candidates": summ["candidates"],
        "scheduled_track": clean_sch or None,
        "avg_lead_min": summ["avg_lead"],
        "day_type": target_dt,
        "cross_day_fallback": cross_day_fallback,
        "warning": warning,
        "low_confidence": conf_pct < 50,
    }


def find_nearest_union_trip(
    catalog: dict[str, Any] | None,
    corridor: str,
    station_code: str,
    time_hhmm: str | None = None,
    trip_number: str | None = None,
) -> tuple[dict[str, Any] | None, int | None, list[dict[str, Any]]]:
    """Find valid Union->station trains and snap an input time to the closest scheduled departure."""
    corridors = (catalog or {}).get("corridors") or []
    corr_obj = next((c for c in corridors if c.get("code") == corridor), None)
    if not corr_obj:
        return None, None, []

    all_union = corr_obj.get("union_trips") or []
    if station_code and station_code != "UN":
        valid = [t for t in all_union if not t.get("stops") or station_code in t["stops"]]
    else:
        valid = list(all_union)

    if not valid:
        return None, None, []

    if trip_number:
        exact = next((t for t in valid if str(t.get("number")) == str(trip_number)), None)
        if exact:
            return exact, 0, valid

    target_min = _to_minutes(time_hhmm)
    if target_min is not None:
        best_trip = None
        best_diff = 10**9
        for t in valid:
            tm = _to_minutes(t.get("dep_time"))
            if tm is None:
                continue
            diff = _circ_min_diff(tm, target_min)
            if diff < best_diff:
                best_diff = diff
                best_trip = t
        if best_trip is not None:
            return best_trip, int(best_diff), valid

    return valid[0], 0, valid
