"""Asynchronous client for gotracker.ca JSON proxy endpoints."""

import csv
import io
import json
import math
import re
import zipfile
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout

from config import CORRIDOR_BUS_ROUTES, GOTRACKER_BASE, PINS_NAME_MAPPING, TORONTO_TZ, UNION_COORDS, now_toronto

DEFAULT_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
}


async def _get_json(session: ClientSession, path: str, timeout: float = 12.0) -> Any:
    url = f"{GOTRACKER_BASE}{path}"
    async with session.get(url, headers=DEFAULT_HEADERS, timeout=ClientTimeout(total=timeout)) as resp:
        resp.raise_for_status()
        raw = await resp.read()
        # gotracker.ca IIS responses begin with a UTF-8 BOM (\xef\xbb\xbf)
        text = raw.decode("utf-8-sig", errors="replace").strip()
        if not text:
            return {}
        return json.loads(text)


def parse_go_datetime(value: str | None, reference_dt: datetime | None = None) -> datetime | None:
    """Parse ISO timestamps like '2026-11-25T19:50:00' or '18:15' into America/Toronto datetime."""
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s or s == "-":
        return None
    try:
        if "T" in s:
            # Handle optional fractional seconds/offset
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=TORONTO_TZ)
            return dt.astimezone(TORONTO_TZ)
        if ":" in s:
            parts = s.split(":")
            hour = int(parts[0])
            minute = int(parts[1])
            second = int(parts[2]) if len(parts) > 2 else 0
            ref = reference_dt.astimezone(TORONTO_TZ) if reference_dt else now_toronto()
            candidate = ref.replace(hour=hour, minute=minute, second=second, microsecond=0)
            # Roll over midnight for late-night/early-morning service
            if (candidate - ref).total_seconds() < -12 * 3600:
                candidate += timedelta(days=1)
            elif (candidate - ref).total_seconds() > 12 * 3600:
                candidate -= timedelta(days=1)
            return candidate
    except Exception:
        return None
    return None


def resolve_pins_name(station_code: str, station_name: str) -> str:
    """Resolve the station name expected by DeparturesWithCoachCount."""
    code = (station_code or "").upper()
    if code in PINS_NAME_MAPPING:
        return PINS_NAME_MAPPING[code]
    name = (station_name or "").strip()
    if name.lower().endswith(" go"):
        name = name[:-3].strip()
    return name


async def fetch_catalog(session: ClientSession) -> dict[str, Any]:
    """Fetch all train corridors, stations (with lat/lng), and route patterns."""
    raw = await _get_json(session, "/Info/TripPatterns/Train", timeout=15.0)
    corridors_raw = raw if isinstance(raw, list) else raw.get("corridors", raw.get("lines", []))

    corridors = []
    stations_by_code: dict[str, dict[str, Any]] = {
        "UN": {
            "code": UNION_COORDS["code"],
            "name": UNION_COORDS["name"],
            "atlsId": 907,
            "latitude": UNION_COORDS["latitude"],
            "longitude": UNION_COORDS["longitude"],
            "corridors": [],
            "hasBus": True,
        }
    }

    for c in corridors_raw:
        c_code = c.get("code")
        c_name = c.get("name")
        if not c_code:
            continue

        stops_map: dict[str, dict[str, Any]] = {}
        for route in c.get("routes", []):
            for stop in route.get("stops", []):
                s_code = stop.get("code")
                if not s_code:
                    continue
                if s_code not in stops_map:
                    stops_map[s_code] = {
                        "code": s_code,
                        "name": stop.get("name") or s_code,
                        "atlsId": stop.get("atlsId") or stop.get("locationId"),
                        "latitude": stop.get("latitude"),
                        "longitude": stop.get("longitude"),
                        "stopOrder": stop.get("stopOrder", 999),
                        "hasBus": bool(stop.get("hasBus")),
                    }
                if s_code not in stations_by_code:
                    stations_by_code[s_code] = {
                        "code": s_code,
                        "name": stop.get("name") or s_code,
                        "atlsId": stop.get("atlsId") or stop.get("locationId"),
                        "latitude": stop.get("latitude"),
                        "longitude": stop.get("longitude"),
                        "corridors": [],
                        "hasBus": bool(stop.get("hasBus")),
                    }
                if c_code not in stations_by_code[s_code]["corridors"]:
                    stations_by_code[s_code]["corridors"].append(c_code)

        # Ensure Union Station is present in every corridor stop list
        if "UN" not in stops_map:
            stops_map["UN"] = {
                "code": "UN",
                "name": "Union Station",
                "atlsId": 907,
                "latitude": UNION_COORDS["latitude"],
                "longitude": UNION_COORDS["longitude"],
                "stopOrder": 0,
                "hasBus": True,
            }
        if c_code not in stations_by_code["UN"]["corridors"]:
            stations_by_code["UN"]["corridors"].append(c_code)

        ordered_stops = sorted(stops_map.values(), key=lambda s: (s.get("stopOrder", 999), s.get("name", "")))
        pattern_stops = {
            rt.get("patternCode"): [st.get("code") for st in (rt.get("stops") or []) if st.get("code")]
            for rt in (c.get("routes") or [])
            if rt.get("patternCode")
        }
        union_trips = []
        for tr in c.get("trips") or []:
            t_name = str(tr.get("name") or "").strip()
            m = re.match(r"^Union Station\s+(\d{1,2}:\d{2})\s*-\s*(.+)$", t_name)
            if not m:
                continue
            hh, mm = m.group(1).split(":")
            hour_i, min_i = int(hh), int(mm)
            dep_time = f"{hour_i:02d}:{min_i:02d}"
            sort_min = (hour_i + (24 if hour_i < 4 else 0)) * 60 + min_i
            dest_label = re.sub(r"\s+\d{1,2}:\d{2}$", "", m.group(2)).strip()
            union_trips.append(
                {
                    "number": str(tr.get("number") or "").strip(),
                    "dep_time": dep_time,
                    "sort_min": sort_min,
                    "name": t_name,
                    "destination": dest_label,
                    "corridor": c_code,
                    "stops": pattern_stops.get(tr.get("patternCode"), []),
                }
            )
        union_trips.sort(key=lambda x: (x["sort_min"], x["number"]))
        for ut in union_trips:
            ut.pop("sort_min", None)

        corridors.append(
            {
                "code": c_code,
                "name": c_name,
                "corridorId": c.get("corridorId"),
                "stops": ordered_stops,
                "union_trips": union_trips,
            }
        )

    return {
        "schema_version": 2,
        "corridors": sorted(corridors, key=lambda x: x["name"]),
        "stations": stations_by_code,
    }


async def fetch_union_departures(
    session: ClientSession,
    station_code: str,
    station_name: str,
) -> list[dict[str, Any]]:
    """Fetch live Union Station departures toward the specified destination station."""
    pins_name = resolve_pins_name(station_code, station_name)
    data = await _get_json(session, f"/Messages/DeparturesWithCoachCount/{quote(pins_name)}")
    trips = data.get("trips") or []

    if not trips and station_name and pins_name.lower() != station_name.strip().lower():
        fallback = await _get_json(session, f"/Messages/DeparturesWithCoachCount/{quote(station_name.strip())}")
        trips = fallback.get("trips") or []

    out = []
    for t in trips:
        if t.get("serviceType") and t.get("serviceType") != "T":
            continue
        number = str(t.get("number") or "").strip()
        sched_str = t.get("time")
        sched_dt = parse_go_datetime(sched_str)
        if not number or not sched_dt:
            continue

        info_text = str(t.get("info") or "").strip()
        is_cancelled = "cancel" in info_text.lower()
        platform = str(t.get("platform") or "-").strip() or "-"
        stops = [s.get("name", "") for s in (t.get("stops") or []) if s.get("name")]

        out.append(
            {
                "trip_number": number,
                "scheduled_time": sched_dt.isoformat(),
                "predicted_time": sched_dt.isoformat(),
                "delay_sec": 0,
                "platform": platform,
                "info_status": info_text,
                "is_cancelled": is_cancelled,
                "is_express": bool(t.get("isExpress")),
                "coach_count": t.get("coachCount"),
                "scheduled_coach_count": t.get("scheduledCoachCount"),
                "service": t.get("service") or "",
                "stops": stops,
                "remarks": [],
            }
        )
    return out


async def fetch_station_signage(
    session: ClientSession,
    corridor_code: str,
    station_code: str,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch Inbound and Outbound live station signage for a corridor/station."""
    data = await _get_json(session, f"/Messages/Signage/Rail/{quote(corridor_code)}/{quote(station_code)}")
    parsed: dict[str, list[dict[str, Any]]] = {"Inbound": [], "Outbound": []}

    for d in data.get("directions") or []:
        dir_key = d.get("direction") or "Inbound"
        bucket = parsed.setdefault(dir_key, [])
        for tm in d.get("tripMessages") or []:
            trip_num = str(tm.get("tripName") or "").strip()
            sched_dt = parse_go_datetime(tm.get("scheduled"))
            actual_dt = parse_go_datetime(tm.get("actual")) or sched_dt
            if not trip_num or not sched_dt:
                continue

            delay_sec = int((actual_dt - sched_dt).total_seconds()) if actual_dt else 0

            remarks = []
            for r in tm.get("remarks") or []:
                if isinstance(r, str):
                    remarks.append(r)
                elif isinstance(r, dict):
                    txt = r.get("text") or r.get("message") or ""
                    if isinstance(txt, list):
                        en = next((x.get("text") for x in txt if x.get("language") == "English"), "")
                        if en:
                            remarks.append(en)
                    elif txt:
                        remarks.append(str(txt))

            msgs = []
            for m in tm.get("messages") or []:
                if isinstance(m, str):
                    msgs.append(m)
                elif isinstance(m, dict) and m.get("text"):
                    msgs.append(str(m.get("text")))

            all_notes = remarks + msgs
            is_cancelled = any("cancel" in note.lower() for note in all_notes)
            stops = []
            for s in tm.get("stopsList") or []:
                stops.append(
                    {
                        "code": s.get("stopCode") or "",
                        "name": s.get("stopName") or "",
                        "statusCode": s.get("statusCode") or "",
                    }
                )
                if "cancel" in str(s.get("statusCode") or "").lower():
                    is_cancelled = True

            track = str(tm.get("track") or "-").strip() or "-"
            info_status = "Cancelled" if is_cancelled else (f"+{round(delay_sec/60)}m" if delay_sec >= 180 else "On Time")

            bucket.append(
                {
                    "trip_number": trip_num,
                    "scheduled_time": sched_dt.isoformat(),
                    "predicted_time": actual_dt.isoformat() if actual_dt else sched_dt.isoformat(),
                    "delay_sec": delay_sec,
                    "platform": track,
                    "info_status": info_status,
                    "is_cancelled": is_cancelled,
                    "is_express": bool(tm.get("isExpress")),
                    "coach_count": tm.get("coachCount"),
                    "scheduled_coach_count": tm.get("scheduledCoachCount"),
                    "destination": tm.get("destination") or "",
                    "stops": stops,
                    "remarks": all_notes,
                }
            )
    return parsed


async def fetch_station_messages(
    session: ClientSession,
    corridor_code: str,
    station_code: str,
) -> list[str]:
    """Fetch English operational announcements for a station."""
    data = await _get_json(session, f"/Messages/Signage/Rail/Messages/{quote(corridor_code)}/{quote(station_code)}")
    out = []
    for msg in data.get("messages") or []:
        texts = msg.get("text") or []
        en = next((t.get("text") for t in texts if t.get("language") == "English"), None)
        if en and en not in out:
            out.append(en)
    return out


async def fetch_trip_detail(session: ClientSession, trip_number: str) -> dict[str, Any] | None:
    """Fetch stop-by-stop schedule, scheduled tracks, engine ID, and completed stop actuals."""
    data = await _get_json(session, f"/Schedule/Today/Trip/{quote(str(trip_number))}")
    trips = data.get("commitmentTrip") or []
    if not trips:
        return None
    trip = trips[0]
    stops = []
    engine_id = None
    for s in trip.get("stop") or []:
        if s.get("engineId") and not engine_id:
            engine_id = str(s.get("engineId"))
        ci = s.get("completeInfo") or None
        stops.append(
            {
                "order": s.get("order"),
                "id": s.get("id"),
                "name": s.get("name") or "",
                "schArrival": s.get("schArrival") or "",
                "revisedArrival": s.get("revisedArrival"),
                "schDeparture": s.get("schDeparture") or "",
                "schTrack": str(s.get("schTrack") or "").strip(),
                "actualTime": s.get("actualTime") or "",
                "engineId": s.get("engineId"),
                "isStopping": s.get("isStopping") == "1",
                "isCancelled": s.get("isCancelled") == "1",
                "isOverride": s.get("isOverride") == "1",
                "completeInfo": {
                    "actArrival": ci.get("actArrival"),
                    "actDeparture": ci.get("actDeparture"),
                    "delaySecond": ci.get("delaySecond"),
                    "delayStatus": ci.get("delayStatus"),
                    "actTrack": str(ci.get("actTrack") or "").strip(),
                    "updateTime": ci.get("updateTime"),
                }
                if ci
                else None,
            }
        )
    return {
        "tripNumber": str(trip.get("tripNumber") or trip_number),
        "tripName": trip.get("tripName") or "",
        "updateTime": trip.get("updateTime"),
        "engineId": engine_id,
        "stops": stops,
    }


GO_GTFS_URL = "https://assets.metrolinx.com/raw/upload/Documents/Metrolinx/Open%20Data/GO-GTFS.zip"
_GTFS_NAME_OVERRIDES = {
    "UN": UNION_COORDS["name"],
    "NI": "Niagara Falls GO (VIA Station)",
    "SCTH": "St. Catharines GO (VIA Station)",
}


async def fetch_gtfs_train_stops(session: ClientSession) -> list[dict[str, Any]]:
    """Download Metrolinx's official GO-GTFS.zip and extract all GO Train (route_type=2) stops."""
    async with session.get(GO_GTFS_URL, headers=DEFAULT_HEADERS, timeout=ClientTimeout(total=30.0)) as resp:
        resp.raise_for_status()
        raw = await resp.read()

    zf = zipfile.ZipFile(io.BytesIO(raw))
    with zf.open("routes.txt") as f:
        train_rids = {
            row["route_id"]: row["route_id"].split("-")[-1]
            for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
            if row.get("route_type") == "2" and row.get("route_id")
        }

    with zf.open("trips.txt") as f:
        trip_to_corr = {
            row["trip_id"]: train_rids[row["route_id"]]
            for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
            if row.get("route_id") in train_rids and row.get("trip_id")
        }

    corr_stops: dict[str, set[str]] = {}
    with zf.open("stop_times.txt") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            corr = trip_to_corr.get(row.get("trip_id", ""))
            sid = row.get("stop_id")
            if corr and sid:
                corr_stops.setdefault(corr, set()).add(sid)

    with zf.open("stops.txt") as f:
        stops_meta = {
            row["stop_id"]: row
            for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
            if row.get("stop_id")
        }

    results: list[dict[str, Any]] = []
    for corr, sids in sorted(corr_stops.items()):
        for sid in sorted(sids):
            meta = stops_meta.get(sid)
            if not meta:
                continue
            name = _GTFS_NAME_OVERRIDES.get(sid) or meta.get("stop_name") or sid
            try:
                lat = float(meta["stop_lat"]) if meta.get("stop_lat") else None
                lon = float(meta["stop_lon"]) if meta.get("stop_lon") else None
            except ValueError:
                lat, lon = None, None
            results.append(
                {
                    "corridor": corr,
                    "station_code": sid,
                    "name": name,
                    "latitude": lat,
                    "longitude": lon,
                }
            )
    return results


def _gtfs_haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _gtfs_time_to_iso(service_date: str, hhmmss: str) -> str | None:
    parts = (hhmmss or "").strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hh, mm = int(parts[0]), int(parts[1])
        ss = int(parts[2]) if len(parts) > 2 else 0
        base = datetime.strptime(service_date, "%Y-%m-%d").replace(tzinfo=TORONTO_TZ)
        dt = base + timedelta(hours=hh, minutes=mm, seconds=ss)
        return dt.isoformat()
    except Exception:
        return None


async def fetch_gtfs_daily_schedules(
    session: ClientSession,
    service_date: str,
    stations_by_code: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Download GO-GTFS.zip once and extract today's scheduled GO Rail and GO Bus stop times."""
    async with session.get(GO_GTFS_URL, headers=DEFAULT_HEADERS, timeout=ClientTimeout(total=30.0)) as resp:
        resp.raise_for_status()
        raw = await resp.read()

    bus_to_corridor: dict[str, str] = {}
    for corr, routes in CORRIDOR_BUS_ROUTES.items():
        for rcode in routes:
            bus_to_corridor[rcode] = corr

    zf = zipfile.ZipFile(io.BytesIO(raw))
    target_gtfs_date = service_date.replace("-", "")
    active_sids: set[str] = set()
    with zf.open("calendar_dates.txt") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            if row.get("date") == target_gtfs_date and row.get("exception_type") == "1":
                active_sids.add(row["service_id"])
    if not active_sids:
        return [], []

    rail_rids: dict[str, str] = {}
    bus_rids: dict[str, str] = {}
    with zf.open("routes.txt") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            rid = row.get("route_id") or ""
            rtype = row.get("route_type")
            sname = (row.get("route_short_name") or "").strip()
            if rtype == "2" and rid:
                corr = rid.split("-")[-1].strip().upper()
                if corr:
                    rail_rids[rid] = corr
            elif rtype == "3" and sname in bus_to_corridor and rid:
                bus_rids[rid] = sname
    if not rail_rids and not bus_rids:
        return [], []

    active_rail_trips: dict[str, dict[str, str]] = {}
    active_bus_trips: dict[str, dict[str, str]] = {}
    with zf.open("trips.txt") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            if row.get("service_id") not in active_sids:
                continue
            rid = row.get("route_id", "")
            tid = row.get("trip_id", "")
            if not tid:
                continue
            t_num = (row.get("trip_short_name") or "").strip() or tid.split("-")[-1]
            headsign = (row.get("trip_headsign") or "").strip()
            if rid in rail_rids:
                active_rail_trips[tid] = {
                    "corridor": rail_rids[rid],
                    "trip_number": t_num,
                    "headsign": headsign,
                }
            elif rid in bus_rids:
                b_route = bus_rids[rid]
                active_bus_trips[tid] = {
                    "corridor": bus_to_corridor[b_route],
                    "bus_route": b_route,
                    "trip_number": t_num,
                    "headsign": headsign,
                }
    if not active_rail_trips and not active_bus_trips:
        return [], []

    # Build lookup structures for mapping GTFS stop_id -> rail station_code
    name_to_code: dict[str, str] = {}
    station_coords: list[tuple[str, float, float, set[str]]] = []
    for code, st in (stations_by_code or {}).items():
        st_name = (st.get("name") or "").strip()
        if st_name:
            name_to_code[st_name.lower()] = code
            name_to_code[f"{st_name.lower()} bus"] = code
        if st.get("latitude") is not None and st.get("longitude") is not None:
            station_coords.append(
                (code, float(st["latitude"]), float(st["longitude"]), set(st.get("corridors") or []))
            )

    stop_to_station: dict[str, str] = {"02300": "UN"}
    with zf.open("stops.txt") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            sid = (row.get("stop_id") or "").strip()
            if not sid or sid in stop_to_station:
                continue
            if sid in stations_by_code:
                stop_to_station[sid] = sid
                continue
            sname = (row.get("stop_name") or "").strip().lower()
            if sname in name_to_code:
                stop_to_station[sid] = name_to_code[sname]
                continue
            paren = re.search(r"\(([^)]+)\)", sname)
            if paren and paren.group(1).strip() in name_to_code:
                stop_to_station[sid] = name_to_code[paren.group(1).strip()]
                continue
            try:
                lat = float(row.get("stop_lat") or "")
                lon = float(row.get("stop_lon") or "")
            except ValueError:
                continue
            best_code = None
            best_dist = 0.35
            for scode, slat, slon, _ in station_coords:
                d = _gtfs_haversine_km(lat, lon, slat, slon)
                if d < best_dist:
                    best_dist = d
                    best_code = scode
            if best_code:
                stop_to_station[sid] = best_code

    rail_rows: list[dict[str, Any]] = []
    bus_rows: list[dict[str, Any]] = []
    seen_rail_stop: set[tuple[str, str]] = set()
    seen_bus_stop: set[tuple[str, str]] = set()
    with zf.open("stop_times.txt") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            tid = row.get("trip_id", "")
            is_rail = tid in active_rail_trips
            is_bus = tid in active_bus_trips
            if not is_rail and not is_bus:
                continue
            raw_sid = (row.get("stop_id") or "").strip()
            station_code = raw_sid if (is_rail and raw_sid in stations_by_code) else stop_to_station.get(raw_sid)
            if not station_code:
                continue
            dep_iso = _gtfs_time_to_iso(service_date, row.get("departure_time") or row.get("arrival_time") or "")
            if not dep_iso:
                continue
            if is_rail:
                if (tid, station_code) in seen_rail_stop:
                    continue
                seen_rail_stop.add((tid, station_code))
                meta = active_rail_trips[tid]
                rail_rows.append(
                    {
                        "service_date": service_date,
                        "corridor": meta["corridor"],
                        "trip_id": tid,
                        "trip_number": meta["trip_number"],
                        "headsign": meta["headsign"],
                        "station_code": station_code,
                        "stop_sequence": int(row.get("stop_sequence") or 0),
                        "departure_time": dep_iso,
                    }
                )
            else:
                if (tid, station_code) in seen_bus_stop:
                    continue
                seen_bus_stop.add((tid, station_code))
                meta = active_bus_trips[tid]
                bus_rows.append(
                    {
                        "service_date": service_date,
                        "corridor": meta["corridor"],
                        "bus_route": meta["bus_route"],
                        "trip_id": tid,
                        "trip_number": meta["trip_number"],
                        "headsign": meta["headsign"],
                        "station_code": station_code,
                        "stop_sequence": int(row.get("stop_sequence") or 0),
                        "departure_time": dep_iso,
                    }
                )
    return rail_rows, bus_rows


async def fetch_gtfs_bus_schedules(
    session: ClientSession,
    service_date: str,
    stations_by_code: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compatibility wrapper returning only today's scheduled GO Bus stop times."""
    _, bus_rows = await fetch_gtfs_daily_schedules(session, service_date, stations_by_code)
    return bus_rows


GOTRANSIT_UPDATES_URL = "https://www.gotransit.com/en/service-updates/service-updates"


def _extract_rich_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return " ".join(part for x in node if (part := _extract_rich_text(x).strip()))
    if isinstance(node, dict):
        if "text" in node:
            return str(node.get("text") or "")
        if "rich_text_component_complex" in node:
            return _extract_rich_text(node["rich_text_component_complex"])
        children = node.get("children")
        if isinstance(children, list):
            if node.get("type") in ("doc", "ul", "ol"):
                return " ".join(part for c in children if (part := _extract_rich_text(c).strip()))
            inner = "".join(_extract_rich_text(c) for c in children)
            return inner
        return ""
    return ""


def _truncate_text(text: str, max_len: int = 420) -> str:
    clean = " ".join((text or "").replace("\xa0", " ").split())
    if len(clean) <= max_len:
        return clean
    cut = clean[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or clean[: max_len - 1]) + "…"


async def fetch_gotransit_static_updates(session: ClientSession) -> list[dict[str, Any]]:
    """Fetch public SSR staticUpdates (constructionNotices + scheduleChanges) from gotransit.com."""
    headers = {
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
        "Accept": "text/html,application/xhtml+xml",
    }
    async with session.get(GOTRANSIT_UPDATES_URL, headers=headers, timeout=ClientTimeout(total=15.0)) as resp:
        resp.raise_for_status()
        html = await resp.text(errors="replace")

    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.DOTALL)
    if not m:
        return []
    nd = json.loads(m.group(1))
    su = ((nd.get("props") or {}).get("pageProps") or {}).get("content", {}).get("staticUpdates") or {}

    out: list[dict[str, Any]] = []
    for bucket, notice_type in (("constructionNotices", "station"), ("scheduleChanges", "route")):
        for entry in su.get(bucket) or []:
            code = str(entry.get("code") or "").strip().upper()
            title = " ".join(str(entry.get("title") or code).split())
            if not code:
                continue
            messages: list[str] = []
            for alert in entry.get("alerts") or []:
                atitle = " ".join(str(alert.get("title") or "").split())
                desc = _truncate_text(_extract_rich_text(alert.get("description")), max_len=420)
                if atitle and desc:
                    msg = f"{title} — {atitle}: {desc}"
                elif atitle:
                    msg = f"{title} — {atitle}"
                elif desc:
                    msg = f"{title}: {desc}"
                else:
                    continue
                if msg not in messages:
                    messages.append(msg)
            if messages:
                out.append(
                    {
                        "code": code,
                        "notice_type": notice_type,
                        "title": title,
                        "messages": messages,
                    }
                )
    return out
