"""SQLite database layer for GOTracker++ with cookie-backed multi-user profiles."""

import copy
import hashlib
import json
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config import (
    ADVISORY_AI_RETENTION_DAYS,
    DB_PATH,
    MINOR_DELAY_SEC,
    STATION_STALE_DAYS,
    TORONTO_TZ,
    now_toronto,
    today_service_date,
)


def normalize_trip_number(trip_number: str) -> str:
    """Normalize trip numbers by stripping leading zeros and trailing override letter suffixes."""
    raw = str(trip_number or "").strip()
    m = re.match(r"^0*(\d+)[A-Za-z]*$", raw)
    if m:
        return m.group(1)
    return raw.upper()


def _has_override_suffix(trip_number: str) -> bool:
    """Return True if a numeric trip number carries a dispatch override suffix (e.g. '9017Q')."""
    raw = str(trip_number or "").strip()
    return bool(re.match(r"^0*\d+[A-Za-z]+$", raw))


def hash_advisory_text(text: str) -> str:
    """Return a deterministic SHA-256 hash of whitespace-normalized advisory text."""
    norm = " ".join(str(text or "").split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=TORONTO_TZ)
    except Exception:
        return None


def _default_settings() -> dict[str, Any]:
    return {
        "route": {
            "home_corridor": "ST",
            "home_station": "AG",
            "dest_corridor": "ST",
            "dest_station": "UN",
        },
        "rules": [
            {
                "id": "morning-in",
                "name": "Morning to Union",
                "enabled": True,
                "days": [0, 1, 2, 3, 4],
                "start": "06:30",
                "end": "09:30",
                "direction": "home_to_dest",
            },
            {
                "id": "evening-out",
                "name": "Evening from Union",
                "enabled": True,
                "days": [0, 1, 2, 3, 4],
                "start": "16:00",
                "end": "19:30",
                "direction": "dest_to_home",
            },
        ],
        "alert_prefs": {
            "platform_announced": True,
            "platform_changed": True,
            "boarding_proceed": True,
            "delay_threshold_min": 3,
            "delay_change_step_min": 3,
            "cancelled": True,
            "short_train": True,
            "severe_advisory": True,
            "lead_window_min": 90,
        },
        "channels": {
            "web_push_enabled": True,
            "ntfy_server": "https://ntfy.sh",
            "ntfy_topic": "",
            "webhook_url": "",
        },
        "location_state": {
            "mode": "auto",
            "override_direction": None,
            "zone": None,
            "updated_at": None,
            "expires_at": None,
            "webhook_token": secrets.token_urlsafe(18),
        },
    }


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _snapshot_state_key(row: dict[str, Any]) -> tuple[Any, ...]:
    d_sec = int(row.get("delay_sec") or 0)
    # Bucket sub-30s prediction jitter while always splitting across the On-Time threshold
    d_bucket = round(d_sec / 30.0)
    is_late_minor = 1 if d_sec >= MINOR_DELAY_SEC else 0
    return (
        d_bucket,
        is_late_minor,
        str(row.get("platform") or "-").strip() or "-",
        str(row.get("sch_track") or "").strip(),
        str(row.get("info_status") or "").strip(),
        1 if row.get("is_cancelled") else 0,
        row.get("coach_count"),
        row.get("scheduled_coach_count"),
    )


def _is_default_guest_settings(settings: dict[str, Any]) -> bool:
    defaults = _default_settings()
    if settings.get("route") != defaults["route"]:
        return False
    ch = settings.get("channels") or {}
    if (ch.get("ntfy_topic") or "").strip() or (ch.get("webhook_url") or "").strip():
        return False
    loc = settings.get("location_state") or {}
    if loc.get("override_direction"):
        return False
    if settings.get("alert_prefs") != defaults["alert_prefs"]:
        return False
    if settings.get("rules") != defaults["rules"]:
        return False
    return True


class Database:
    """Thread/async-safe SQLite repository using WAL mode."""

    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS catalog_cache (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL DEFAULT 'Commuter',
                    email TEXT UNIQUE,
                    password_hash TEXT,
                    auth_provider TEXT NOT NULL DEFAULT 'anonymous',
                    auth_subject TEXT,
                    is_legacy_unclaimed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_users_provider_subject
                    ON users (auth_provider, auth_subject)
                    WHERE auth_subject IS NOT NULL;

                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    user_agent TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_user
                    ON sessions (user_id);

                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, key)
                );

                CREATE TABLE IF NOT EXISTS link_codes (
                    code TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    endpoint TEXT PRIMARY KEY,
                    user_id TEXT,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    user_agent TEXT,
                    created_at TEXT NOT NULL,
                    last_ok_at TEXT,
                    fail_count INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS trip_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    captured_at TEXT NOT NULL,
                    service_date TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    station_code TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    trip_number TEXT NOT NULL,
                    scheduled_time TEXT NOT NULL,
                    predicted_time TEXT,
                    delay_sec INTEGER DEFAULT 0,
                    platform TEXT,
                    sch_track TEXT,
                    info_status TEXT,
                    is_cancelled INTEGER DEFAULT 0,
                    is_express INTEGER DEFAULT 0,
                    coach_count INTEGER,
                    scheduled_coach_count INTEGER,
                    source TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_trip
                    ON trip_snapshots (service_date, trip_number, captured_at);
                CREATE INDEX IF NOT EXISTS idx_snapshots_captured
                    ON trip_snapshots (captured_at);

                CREATE TABLE IF NOT EXISTS trip_outcomes (
                    service_date TEXT NOT NULL,
                    trip_number TEXT NOT NULL,
                    stop_code TEXT NOT NULL,
                    stop_name TEXT,
                    corridor TEXT,
                    direction TEXT,
                    scheduled_time TEXT,
                    actual_time TEXT,
                    delay_sec INTEGER,
                    sch_track TEXT,
                    act_track TEXT,
                    engine_id TEXT,
                    is_cancelled INTEGER DEFAULT 0,
                    first_platform_at TEXT,
                    platform_lead_sec INTEGER,
                    platform_changes INTEGER DEFAULT 0,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (service_date, trip_number, stop_code)
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    user_id TEXT,
                    service_date TEXT NOT NULL,
                    trip_number TEXT,
                    corridor TEXT,
                    station_code TEXT,
                    direction TEXT,
                    event_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    notified INTEGER DEFAULT 0,
                    rule_matched TEXT,
                    channel_results_json TEXT,
                    payload_json TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_events_created
                    ON events (created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_dedup
                    ON events (service_date, trip_number, event_type);

                CREATE TABLE IF NOT EXISTS station_messages (
                    corridor TEXT NOT NULL,
                    station_code TEXT NOT NULL,
                    messages_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (corridor, station_code)
                );

                CREATE TABLE IF NOT EXISTS site_notices (
                    code TEXT NOT NULL,
                    notice_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    messages_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (code, notice_type)
                );

                CREATE TABLE IF NOT EXISTS advisory_interpretations (
                    msg_hash TEXT PRIMARY KEY,
                    raw_text TEXT NOT NULL,
                    category TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    affected_corridors_json TEXT NOT NULL DEFAULT '[]',
                    affected_stations_json TEXT NOT NULL DEFAULT '[]',
                    suspended_stations_json TEXT NOT NULL DEFAULT '[]',
                    summary TEXT NOT NULL,
                    action_needed TEXT NOT NULL DEFAULT '',
                    model_used TEXT NOT NULL,
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    seen_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS advisory_history (
                    service_date TEXT NOT NULL,
                    msg_hash TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'service_adjustment',
                    severity TEXT NOT NULL DEFAULT 'info',
                    affected_corridors_json TEXT NOT NULL DEFAULT '[]',
                    affected_stations_json TEXT NOT NULL DEFAULT '[]',
                    suspended_stations_json TEXT NOT NULL DEFAULT '[]',
                    summary TEXT NOT NULL DEFAULT '',
                    action_needed TEXT NOT NULL DEFAULT '',
                    model_used TEXT NOT NULL DEFAULT 'raw',
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    seen_count INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    PRIMARY KEY (service_date, msg_hash)
                );
                CREATE INDEX IF NOT EXISTS idx_adv_hist_date
                    ON advisory_history (service_date DESC, severity);
                DELETE FROM advisory_interpretations
                WHERE model_used = 'local_filter' AND length(raw_text) > 180;
                UPDATE advisory_interpretations
                SET suspended_stations_json = '[]'
                WHERE suspended_stations_json = '["UN"]'
                  AND lower(raw_text) LIKE '%to union%'
                  AND lower(raw_text) NOT LIKE '%at union%'
                  AND lower(raw_text) NOT LIKE '%from union%';
                UPDATE advisory_history
                SET suspended_stations_json = '[]'
                WHERE suspended_stations_json = '["UN"]'
                  AND lower(raw_text) LIKE '%to union%'
                  AND lower(raw_text) NOT LIKE '%at union%'
                  AND lower(raw_text) NOT LIKE '%from union%';
                """
            )

            # Non-destructive column migrations for existing tables
            ps_cols = {r["name"] for r in conn.execute("PRAGMA table_info(push_subscriptions)").fetchall()}
            if "user_id" not in ps_cols:
                conn.execute("ALTER TABLE push_subscriptions ADD COLUMN user_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_push_subs_user ON push_subscriptions (user_id)")

            sess_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "last_ip" not in sess_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN last_ip TEXT")
            if "client_info_json" not in sess_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN client_info_json TEXT")

            usr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            for col in (
                "first_ip",
                "first_user_agent",
                "first_client_info_json",
                "last_ip",
                "last_user_agent",
                "last_client_info_json",
            ):
                if col not in usr_cols:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS client_errors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    user_id TEXT,
                    ip TEXT,
                    user_agent TEXT,
                    kind TEXT NOT NULL,
                    message TEXT NOT NULL,
                    source TEXT,
                    stack TEXT
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_client_errors_created ON client_errors (created_at DESC)"
            )

            ev_cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
            if "user_id" not in ev_cols:
                conn.execute("ALTER TABLE events ADD COLUMN user_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_user ON events (user_id, created_at DESC)")

            snap_cols = {r["name"] for r in conn.execute("PRAGMA table_info(trip_snapshots)").fetchall()}
            if "last_seen_at" not in snap_cols:
                conn.execute("ALTER TABLE trip_snapshots ADD COLUMN last_seen_at TEXT")
                conn.execute("UPDATE trip_snapshots SET last_seen_at = captured_at WHERE last_seen_at IS NULL")
            if "sample_count" not in snap_cols:
                conn.execute("ALTER TABLE trip_snapshots ADD COLUMN sample_count INTEGER NOT NULL DEFAULT 1")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_snapshots_latest ON trip_snapshots (service_date, trip_number, station_code, id DESC)"
            )

            # Recreate live_departures with canonical physical-leg PK if legacy schema has 'direction'
            ld_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='live_departures'"
            ).fetchone()
            if ld_row and "direction" in ld_row["sql"]:
                conn.execute("DROP TABLE live_departures")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_departures (
                    service_date TEXT NOT NULL,
                    trip_number TEXT NOT NULL,
                    origin_code TEXT NOT NULL,
                    dest_code TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    scheduled_time TEXT NOT NULL,
                    predicted_time TEXT,
                    delay_sec INTEGER DEFAULT 0,
                    platform TEXT DEFAULT '-',
                    sch_track TEXT DEFAULT '',
                    info_status TEXT DEFAULT '',
                    is_cancelled INTEGER DEFAULT 0,
                    is_express INTEGER DEFAULT 0,
                    coach_count INTEGER,
                    scheduled_coach_count INTEGER,
                    stops_json TEXT,
                    remarks_json TEXT,
                    first_platform_at TEXT,
                    platform_changes INTEGER DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (service_date, trip_number, origin_code, dest_code)
                )
                """
            )

            # Preserve legacy global settings into an unclaimed legacy user on upgrade
            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if user_count == 0:
                legacy_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
                ).fetchone()
                if legacy_tbl:
                    legacy_rows = conn.execute("SELECT key, value_json, updated_at FROM settings").fetchall()
                    if legacy_rows:
                        now_iso = now_toronto().isoformat()
                        legacy_id = "usr_legacy_0"
                        conn.execute(
                            """
                            INSERT INTO users (id, display_name, auth_provider, is_legacy_unclaimed, created_at, last_seen_at)
                            VALUES (?, 'Commuter', 'anonymous', 1, ?, ?)
                            """,
                            (legacy_id, now_iso, now_iso),
                        )
                        existing_keys = set()
                        for r in legacy_rows:
                            existing_keys.add(r["key"])
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO user_settings (user_id, key, value_json, updated_at)
                                VALUES (?, ?, ?, ?)
                                """,
                                (legacy_id, r["key"], r["value_json"], r["updated_at"]),
                            )
                        for key, val in _default_settings().items():
                            if key not in existing_keys:
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO user_settings (user_id, key, value_json, updated_at)
                                    VALUES (?, ?, ?, ?)
                                    """,
                                    (legacy_id, key, json.dumps(val), now_iso),
                                )
                        conn.execute(
                            "UPDATE push_subscriptions SET user_id = ? WHERE user_id IS NULL",
                            (legacy_id,),
                        )
                        conn.execute(
                            "UPDATE events SET user_id = ? WHERE user_id IS NULL",
                            (legacy_id,),
                        )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS station_history (
                    corridor TEXT NOT NULL,
                    station_code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    atls_id INTEGER,
                    latitude REAL,
                    longitude REAL,
                    stop_order INTEGER NOT NULL DEFAULT 999,
                    has_bus INTEGER NOT NULL DEFAULT 0,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    PRIMARY KEY (corridor, station_code)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bus_trip_stops (
                    service_date TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    bus_route TEXT NOT NULL,
                    trip_id TEXT NOT NULL,
                    trip_number TEXT NOT NULL,
                    headsign TEXT NOT NULL DEFAULT '',
                    station_code TEXT NOT NULL,
                    stop_sequence INTEGER NOT NULL,
                    departure_time TEXT NOT NULL,
                    PRIMARY KEY (service_date, trip_id, station_code)
                );
                CREATE INDEX IF NOT EXISTS idx_bus_stops_station
                    ON bus_trip_stops (service_date, station_code, trip_id);

                CREATE TABLE IF NOT EXISTS rail_trip_stops (
                    service_date TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    trip_id TEXT NOT NULL,
                    trip_number TEXT NOT NULL,
                    headsign TEXT NOT NULL DEFAULT '',
                    station_code TEXT NOT NULL,
                    stop_sequence INTEGER NOT NULL,
                    departure_time TEXT NOT NULL,
                    PRIMARY KEY (service_date, trip_id, station_code)
                );
                CREATE INDEX IF NOT EXISTS idx_rail_stops_station
                    ON rail_trip_stops (service_date, station_code, trip_id);

                CREATE TABLE IF NOT EXISTS superseded_rail_trips (
                    service_date TEXT NOT NULL,
                    trip_number TEXT NOT NULL,
                    origin_code TEXT NOT NULL,
                    dest_code TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (service_date, trip_number, origin_code, dest_code)
                );
                """
            )
            if not conn.execute("SELECT 1 FROM app_meta WHERE key = 'short_turn_cleanup_v1'").fetchone():
                now_iso = now_toronto().isoformat()
                bad_rows = conn.execute(
                    """
                    SELECT service_date, trip_number, origin_code, dest_code, stops_json
                    FROM live_departures
                    WHERE origin_code != 'UN' AND dest_code = 'UN'
                    """
                ).fetchall()
                for r in bad_rows:
                    try:
                        stops = json.loads(r["stops_json"] or "[]")
                    except Exception:
                        stops = []
                    codes = {s.get("code") for s in stops if isinstance(s, dict) and s.get("code")}
                    if codes and "UN" not in codes:
                        raw_t = str(r["trip_number"])
                        for t_key in dict.fromkeys((raw_t, normalize_trip_number(raw_t))):
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO superseded_rail_trips (
                                    service_date, trip_number, origin_code, dest_code, reason, updated_at
                                )
                                VALUES (?, ?, ?, ?, 'short_turn', ?)
                                """,
                                (r["service_date"], t_key, r["origin_code"], r["dest_code"], now_iso),
                            )
                        conn.execute(
                            """
                            DELETE FROM live_departures
                            WHERE service_date = ? AND trip_number = ? AND origin_code = ? AND dest_code = ?
                            """,
                            (r["service_date"], raw_t, r["origin_code"], r["dest_code"]),
                        )
                conn.execute(
                    "INSERT INTO app_meta (key, value) VALUES ('short_turn_cleanup_v1', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (now_iso,),
                )
            if conn.execute("SELECT COUNT(*) FROM station_history").fetchone()[0] == 0:
                self._seed_station_history(conn)

            adv_cols = {r["name"] for r in conn.execute("PRAGMA table_info(advisory_interpretations)").fetchall()}
            if "suspended_stations_json" not in adv_cols:
                conn.execute(
                    "ALTER TABLE advisory_interpretations ADD COLUMN suspended_stations_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "sources_json" not in adv_cols:
                conn.execute(
                    "ALTER TABLE advisory_interpretations ADD COLUMN sources_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "seen_count" not in adv_cols:
                conn.execute(
                    "ALTER TABLE advisory_interpretations ADD COLUMN seen_count INTEGER NOT NULL DEFAULT 1"
                )

            # One-time invalidation when advisory prompt categories/fields expand
            adv_ver = conn.execute("SELECT value FROM app_meta WHERE key = 'advisory_schema_v'").fetchone()
            if not adv_ver or adv_ver["value"] != "3":
                conn.execute("DELETE FROM advisory_interpretations WHERE model_used != 'local_filter'")
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('advisory_schema_v', '3')
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """
                )

    def get_meta(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    # ---- Users & Cookie Sessions ----
    def create_user(
        self,
        display_name: str = "Commuter",
        auth_provider: str = "anonymous",
        email: str | None = None,
        auth_subject: str | None = None,
    ) -> dict[str, Any]:
        now_iso = now_toronto().isoformat()
        user_id = f"usr_{secrets.token_hex(8)}"
        defaults = _default_settings()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO users (id, display_name, email, auth_provider, auth_subject, is_legacy_unclaimed, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (user_id, display_name, email, auth_provider, auth_subject, now_iso, now_iso),
            )
            for key, val in defaults.items():
                conn.execute(
                    "INSERT INTO user_settings (user_id, key, value_json, updated_at) VALUES (?, ?, ?, ?)",
                    (user_id, key, json.dumps(val), now_iso),
                )
        return self.get_user(user_id)  # type: ignore[return-value]

    def claim_legacy_or_create_user(self) -> dict[str, Any]:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE users SET is_legacy_unclaimed = 0, last_seen_at = ?
                WHERE id = 'usr_legacy_0' AND is_legacy_unclaimed = 1
                """,
                (now_iso,),
            )
            if cur.rowcount == 1:
                row = conn.execute("SELECT * FROM users WHERE id = 'usr_legacy_0'").fetchone()
                if row:
                    return dict(row)
        return self.create_user()

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def update_user_profile(self, user_id: str, display_name: str) -> dict[str, Any] | None:
        clean = (display_name or "").strip()[:48] or "Commuter"
        with self.connect() as conn:
            conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (clean, user_id))
        return self.get_user(user_id)

    def create_session(
        self,
        user_id: str,
        user_agent: str = "",
        ip: str | None = None,
        ttl_days: int = 365,
    ) -> str:
        raw = secrets.token_urlsafe(32)
        thash = hash_token(raw)
        now = now_toronto()
        now_iso = now.isoformat()
        exp = now + timedelta(days=ttl_days)
        clean_ip = (ip or "").strip()[:64] or None
        clean_ua = (user_agent or "").strip()[:240] or None
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (token_hash, user_id, created_at, last_used_at, expires_at, user_agent, last_ip)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (thash, user_id, now_iso, now_iso, exp.isoformat(), clean_ua or "", clean_ip),
            )
            conn.execute(
                """
                UPDATE users
                SET last_seen_at = ?,
                    first_ip = COALESCE(first_ip, ?),
                    first_user_agent = COALESCE(first_user_agent, ?),
                    last_ip = COALESCE(?, last_ip),
                    last_user_agent = COALESCE(?, last_user_agent)
                WHERE id = ?
                """,
                (now_iso, clean_ip, clean_ua, clean_ip, clean_ua, user_id),
            )
        return raw

    def resolve_session(self, raw_token: str | None, ip: str | None = None) -> dict[str, Any] | None:
        if not raw_token:
            return None
        thash = hash_token(raw_token)
        now = now_toronto()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT u.*, s.expires_at, s.user_agent AS session_ua FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (thash,),
            ).fetchone()
            if not row:
                return None
            try:
                exp_dt = datetime.fromisoformat(row["expires_at"])
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=TORONTO_TZ)
                if now >= exp_dt:
                    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (thash,))
                    return None
            except Exception:
                return None

            now_iso = now.isoformat()
            clean_ip = (ip or "").strip()[:64] or None
            clean_ua = (row["session_ua"] or "").strip()[:240] or None
            if clean_ip:
                conn.execute(
                    "UPDATE sessions SET last_used_at = ?, last_ip = ? WHERE token_hash = ?",
                    (now_iso, clean_ip, thash),
                )
            else:
                conn.execute("UPDATE sessions SET last_used_at = ? WHERE token_hash = ?", (now_iso, thash))
            conn.execute(
                """
                UPDATE users
                SET last_seen_at = ?,
                    first_ip = COALESCE(first_ip, ?),
                    first_user_agent = COALESCE(first_user_agent, ?),
                    last_ip = COALESCE(?, last_ip),
                    last_user_agent = COALESCE(?, last_user_agent)
                WHERE id = ?
                """,
                (now_iso, clean_ip, clean_ua, clean_ip, clean_ua, row["id"]),
            )
            user = dict(row)
            user.pop("expires_at", None)
            user.pop("session_ua", None)
            return user

    def update_session_client_info(self, token_hash: str | None, client_info: dict[str, Any]) -> None:
        if not token_hash:
            return
        payload = json.dumps(client_info)[:1024]
        with self.connect() as conn:
            row = conn.execute(
                "SELECT user_id FROM sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            conn.execute(
                "UPDATE sessions SET client_info_json = ? WHERE token_hash = ?",
                (payload, token_hash),
            )
            if row:
                conn.execute(
                    """
                    UPDATE users
                    SET first_client_info_json = COALESCE(first_client_info_json, ?),
                        last_client_info_json = ?
                    WHERE id = ?
                    """,
                    (payload, payload, row["user_id"]),
                )

    def record_client_error(
        self,
        *,
        user_id: str | None,
        ip: str | None,
        user_agent: str,
        kind: str,
        message: str,
        source: str = "",
        stack: str = "",
    ) -> None:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO client_errors (created_at, user_id, ip, user_agent, kind, message, source, stack)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    user_id,
                    (ip or "").strip()[:64] or None,
                    (user_agent or "")[:240],
                    (kind or "error")[:32],
                    (message or "")[:500],
                    (source or "")[:240],
                    (stack or "")[:2000],
                ),
            )

    def list_client_errors(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 200))
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT ce.id, ce.created_at, ce.user_id, u.display_name, ce.ip,
                       ce.user_agent, ce.kind, ce.message, ce.source, ce.stack
                FROM client_errors ce
                LEFT JOIN users u ON u.id = ce.user_id
                ORDER BY ce.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_client_errors(self) -> int:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM client_errors")
            return int(cur.rowcount or 0)

    def revoke_session(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(raw_token),))

    def revoke_other_devices(
        self,
        user_id: str,
        keep_token_hash: str | None = None,
        keep_endpoint: str | None = None,
    ) -> dict[str, int]:
        """Remove all other sessions, push subscriptions, and pending link codes tied strictly to user_id."""
        with self.connect() as conn:
            if keep_token_hash:
                sess_cur = conn.execute(
                    "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                    (user_id, keep_token_hash),
                )
            else:
                sess_cur = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

            if keep_endpoint:
                sub_cur = conn.execute(
                    "DELETE FROM push_subscriptions WHERE user_id = ? AND endpoint != ?",
                    (user_id, keep_endpoint),
                )
            else:
                sub_cur = conn.execute(
                    "DELETE FROM push_subscriptions WHERE user_id = ?",
                    (user_id,),
                )

            link_cur = conn.execute("DELETE FROM link_codes WHERE user_id = ?", (user_id,))
        return {
            "sessions_removed": int(sess_cur.rowcount or 0),
            "push_subs_removed": int(sub_cur.rowcount or 0),
            "link_codes_removed": int(link_cur.rowcount or 0),
        }

    def count_user_sessions(self, user_id: str) -> int:
        with self.connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user_id,)).fetchone()[0])

    def create_link_code(self, user_id: str, ttl_min: int = 10) -> tuple[str, str]:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        exp_iso = (now_toronto() + timedelta(minutes=ttl_min)).isoformat()
        with self.connect() as conn:
            conn.execute("DELETE FROM link_codes WHERE expires_at < ?", (now_toronto().isoformat(),))
            conn.execute(
                "INSERT OR REPLACE INTO link_codes (code, user_id, expires_at) VALUES (?, ?, ?)",
                (code, user_id, exp_iso),
            )
        return code, exp_iso

    def consume_link_code(self, code: str) -> str | None:
        clean = (code or "").strip().upper()
        if not clean:
            return None
        now = now_toronto()
        with self.connect() as conn:
            row = conn.execute("SELECT user_id, expires_at FROM link_codes WHERE code = ?", (clean,)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM link_codes WHERE code = ?", (clean,))
            try:
                exp_dt = datetime.fromisoformat(row["expires_at"])
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=TORONTO_TZ)
                if now >= exp_dt:
                    return None
            except Exception:
                return None
            return row["user_id"]

    # ---- Catalog & Historical Stations ----
    def _seed_station_history(self, conn: sqlite3.Connection) -> None:
        """One-time backfill of station_history from catalog_cache, trip_snapshots, and live_departures."""
        cat_row = conn.execute("SELECT payload_json, updated_at FROM catalog_cache WHERE id = 1").fetchone()
        if cat_row:
            try:
                self._upsert_station_history(conn, json.loads(cat_row["payload_json"]), cat_row["updated_at"])
            except Exception:
                pass

        cutoff_dt = now_toronto() - timedelta(days=STATION_STALE_DAYS)

        def _seed_code(corridor: str, code: str, first_ts: str, last_ts: str) -> None:
            if not corridor or not code:
                return
            last_dt = _parse_iso_dt(last_ts)
            if not last_dt or last_dt < cutoff_dt:
                return
            conn.execute(
                """
                INSERT INTO station_history (
                    corridor, station_code, name, stop_order, has_bus, first_seen_at, last_seen_at
                )
                VALUES (?, ?, ?, 999, 0, ?, ?)
                ON CONFLICT(corridor, station_code) DO UPDATE SET
                    first_seen_at = MIN(station_history.first_seen_at, excluded.first_seen_at),
                    last_seen_at = MAX(station_history.last_seen_at, excluded.last_seen_at)
                """,
                (corridor, code, code, first_ts or last_ts, last_ts),
            )

        for r in conn.execute(
            """
            SELECT corridor, station_code, MIN(captured_at) AS first_ts,
                   MAX(COALESCE(last_seen_at, captured_at)) AS last_ts
            FROM trip_snapshots
            WHERE corridor != '' AND station_code != ''
            GROUP BY corridor, station_code
            """
        ).fetchall():
            _seed_code(r["corridor"], r["station_code"], r["first_ts"], r["last_ts"])

        for col in ("origin_code", "dest_code"):
            for r in conn.execute(
                f"""
                SELECT corridor, {col} AS station_code, MIN(updated_at) AS first_ts, MAX(updated_at) AS last_ts
                FROM live_departures
                WHERE corridor != '' AND {col} != ''
                GROUP BY corridor, {col}
                """
            ).fetchall():
                _seed_code(r["corridor"], r["station_code"], r["first_ts"], r["last_ts"])

    def _upsert_station_history(self, conn: sqlite3.Connection, payload: dict[str, Any], seen_at: str) -> None:
        """Record all currently serviced corridor/station pairs in station_history."""
        rows: list[tuple[Any, ...]] = []
        for corr in payload.get("corridors") or []:
            c_code = corr.get("code")
            if not c_code:
                continue
            for stop in corr.get("stops") or []:
                s_code = stop.get("code")
                if not s_code:
                    continue
                rows.append(
                    (
                        c_code,
                        s_code,
                        stop.get("name") or s_code,
                        stop.get("atlsId"),
                        stop.get("latitude"),
                        stop.get("longitude"),
                        int(stop.get("stopOrder", 999)),
                        1 if stop.get("hasBus") else 0,
                        seen_at,
                        seen_at,
                    )
                )
        if not rows:
            return
        conn.executemany(
            """
            INSERT INTO station_history (
                corridor, station_code, name, atls_id, latitude, longitude,
                stop_order, has_bus, first_seen_at, last_seen_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(corridor, station_code) DO UPDATE SET
                name = excluded.name,
                atls_id = COALESCE(excluded.atls_id, station_history.atls_id),
                latitude = COALESCE(excluded.latitude, station_history.latitude),
                longitude = COALESCE(excluded.longitude, station_history.longitude),
                stop_order = excluded.stop_order,
                has_bus = excluded.has_bus,
                last_seen_at = MAX(station_history.last_seen_at, excluded.last_seen_at)
            """,
            rows,
        )

    def _enrich_catalog_with_history(
        self,
        conn: sqlite3.Connection,
        payload: dict[str, Any] | None,
        max_stale_days: int = STATION_STALE_DAYS,
    ) -> dict[str, Any] | None:
        """Merge recently-seen historical stations (seen within max_stale_days) into catalog."""
        if not payload:
            return None
        out = copy.deepcopy(payload)
        corridors_by_code = {c.get("code"): c for c in (out.get("corridors") or []) if c.get("code")}
        stations_map = out.setdefault("stations", {})
        cutoff_dt = now_toronto() - timedelta(days=max_stale_days)

        dirty_corridors: set[str] = set()
        for r in conn.execute(
            """
            SELECT corridor, station_code, name, atls_id, latitude, longitude,
                   stop_order, has_bus, last_seen_at
            FROM station_history
            """
        ).fetchall():
            last_dt = _parse_iso_dt(r["last_seen_at"])
            if not last_dt or last_dt < cutoff_dt:
                continue
            c_code = r["corridor"]
            s_code = r["station_code"]
            corr_obj = corridors_by_code.get(c_code)
            if not corr_obj:
                continue

            stops = corr_obj.setdefault("stops", [])
            if not any(s.get("code") == s_code for s in stops):
                stops.append(
                    {
                        "code": s_code,
                        "name": r["name"] or s_code,
                        "atlsId": r["atls_id"],
                        "latitude": r["latitude"],
                        "longitude": r["longitude"],
                        "stopOrder": int(r["stop_order"] if r["stop_order"] is not None else 999),
                        "hasBus": bool(r["has_bus"]),
                        "historical": True,
                    }
                )
                dirty_corridors.add(c_code)

            if s_code not in stations_map:
                stations_map[s_code] = {
                    "code": s_code,
                    "name": r["name"] or s_code,
                    "atlsId": r["atls_id"],
                    "latitude": r["latitude"],
                    "longitude": r["longitude"],
                    "corridors": [c_code],
                    "hasBus": bool(r["has_bus"]),
                    "historical": True,
                }
            else:
                st_corrs = stations_map[s_code].setdefault("corridors", [])
                if c_code not in st_corrs:
                    st_corrs.append(c_code)

        for c_code in dirty_corridors:
            corridors_by_code[c_code]["stops"].sort(
                key=lambda s: (s.get("stopOrder", 999), s.get("name", ""))
            )

        return out

    def enrich_catalog_with_history(
        self,
        payload: dict[str, Any] | None,
        max_stale_days: int = STATION_STALE_DAYS,
    ) -> dict[str, Any] | None:
        if not payload:
            return None
        with self.connect() as conn:
            return self._enrich_catalog_with_history(conn, payload, max_stale_days=max_stale_days)

    def get_catalog(self) -> tuple[dict[str, Any] | None, str | None]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT payload_json, updated_at FROM catalog_cache WHERE id = 1"
            ).fetchone()
            if not row:
                return None, None
            enriched = self._enrich_catalog_with_history(conn, json.loads(row["payload_json"]))
            return enriched, row["updated_at"]

    def save_catalog(self, payload: dict[str, Any]) -> None:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO catalog_cache (id, payload_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(payload), now_iso),
            )
            self._upsert_station_history(conn, payload, now_iso)

    def seed_gtfs_stations(self, stops: list[dict[str, Any]]) -> int:
        """Insert/enrich station_history from GTFS without overwriting gotracker names or timestamps."""
        if not stops:
            return 0
        now_iso = now_toronto().isoformat()
        changed = 0
        with self.connect() as conn:
            for st in stops:
                corr = st.get("corridor")
                code = st.get("station_code")
                name = st.get("name") or code
                lat = st.get("latitude")
                lon = st.get("longitude")
                if not corr or not code:
                    continue
                cur = conn.execute(
                    """
                    INSERT INTO station_history (
                        corridor, station_code, name, latitude, longitude,
                        stop_order, has_bus, first_seen_at, last_seen_at
                    )
                    VALUES (?, ?, ?, ?, ?, 999, 0, ?, ?)
                    ON CONFLICT(corridor, station_code) DO UPDATE SET
                        name = CASE
                            WHEN station_history.name = station_history.station_code THEN excluded.name
                            ELSE station_history.name
                        END,
                        latitude = COALESCE(station_history.latitude, excluded.latitude),
                        longitude = COALESCE(station_history.longitude, excluded.longitude)
                    WHERE station_history.name = station_history.station_code
                       OR (station_history.latitude IS NULL AND excluded.latitude IS NOT NULL)
                    """,
                    (corr, code, name, lat, lon, now_iso, now_iso),
                )
                changed += int(cur.rowcount or 0)
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('gtfs_seeded_at', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (now_iso,),
            )
        return changed

    # ---- Per-User Settings ----
    def _merge_user_settings_rows(self, rows: list[sqlite3.Row]) -> dict[str, Any]:
        out = _default_settings()
        for row in rows:
            try:
                loaded = json.loads(row["value_json"])
                if isinstance(out.get(row["key"]), dict) and isinstance(loaded, dict):
                    merged = dict(out[row["key"]])
                    merged.update(loaded)
                    out[row["key"]] = merged
                else:
                    out[row["key"]] = loaded
            except Exception:
                pass
        return out

    def get_settings(self, user_id: str | None) -> dict[str, Any]:
        if not user_id:
            return _default_settings()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT key, value_json FROM user_settings WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            return self._merge_user_settings_rows(rows)

    def update_settings(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        now_iso = now_toronto().isoformat()
        current = self.get_settings(user_id)
        valid_keys = {"route", "rules", "alert_prefs", "channels", "location_state"}
        with self.connect() as conn:
            for key, val in updates.items():
                if key not in valid_keys:
                    continue
                if isinstance(current.get(key), dict) and isinstance(val, dict):
                    merged = dict(current[key])
                    merged.update(val)
                    new_val = merged
                else:
                    new_val = val
                conn.execute(
                    """
                    INSERT INTO user_settings (user_id, key, value_json, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id, key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (user_id, key, json.dumps(new_val), now_iso),
                )
        return self.get_settings(user_id)

    def find_user_by_webhook_token(self, token: str) -> str | None:
        if not token:
            return None
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT user_id, value_json FROM user_settings WHERE key = 'location_state'"
            ).fetchall()
            for r in rows:
                try:
                    loc = json.loads(r["value_json"])
                    if loc.get("webhook_token") == token:
                        return r["user_id"]
                except Exception:
                    pass
        return None

    def list_active_users_with_settings(self, active_days: int = 30) -> list[dict[str, Any]]:
        now = now_toronto()
        cutoff = (now - timedelta(days=active_days)).isoformat()
        recent_cutoff_dt = now - timedelta(hours=48)
        with self.connect() as conn:
            user_rows = conn.execute(
                """
                SELECT u.id, u.last_seen_at,
                       MAX(CASE WHEN ps.user_id IS NOT NULL THEN 1 ELSE 0 END) AS has_push
                FROM users u
                LEFT JOIN push_subscriptions ps ON ps.user_id = u.id
                WHERE u.last_seen_at >= ? OR ps.user_id IS NOT NULL
                GROUP BY u.id
                """,
                (cutoff,),
            ).fetchall()
            if not user_rows:
                return []

            uids = [r["id"] for r in user_rows]
            by_uid: dict[str, list[sqlite3.Row]] = {uid: [] for uid in uids}
            for i in range(0, len(uids), 500):
                chunk = uids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                s_rows = conn.execute(
                    f"SELECT user_id, key, value_json FROM user_settings WHERE user_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for sr in s_rows:
                    by_uid.setdefault(sr["user_id"], []).append(sr)

        result: list[dict[str, Any]] = []
        for ur in user_rows:
            uid = ur["id"]
            has_push = bool(ur["has_push"])
            settings = self._merge_user_settings_rows(by_uid.get(uid, []))
            ch = settings.get("channels") or {}
            loc = settings.get("location_state") or {}
            has_override = False
            if loc.get("override_direction") and loc.get("expires_at"):
                try:
                    exp_dt = datetime.fromisoformat(loc["expires_at"])
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=TORONTO_TZ)
                    has_override = now < exp_dt
                except Exception:
                    has_override = False
            has_target = bool(
                has_push
                or (ch.get("ntfy_topic") or "").strip()
                or (ch.get("webhook_url") or "").strip()
                or has_override
            )
            recent_browser = False
            try:
                seen_dt = datetime.fromisoformat(ur["last_seen_at"])
                if seen_dt.tzinfo is None:
                    seen_dt = seen_dt.replace(tzinfo=TORONTO_TZ)
                recent_browser = seen_dt >= recent_cutoff_dt
            except Exception:
                recent_browser = False

            result.append(
                {
                    "user_id": uid,
                    "settings": settings,
                    "has_push": has_push,
                    "has_notification_target": has_target,
                    "has_custom_settings": not _is_default_guest_settings(settings),
                    "recent_browser": recent_browser,
                }
            )
        return result

    # ---- Push Subscriptions ----
    def save_push_subscription(
        self,
        user_id: str,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str = "",
    ) -> None:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO push_subscriptions (endpoint, user_id, p256dh, auth, user_agent, created_at, fail_count)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(endpoint) DO UPDATE SET
                    user_id = excluded.user_id,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = excluded.user_agent,
                    fail_count = 0
                """,
                (endpoint, user_id, p256dh, auth, user_agent, now_iso),
            )

    def delete_push_subscription(self, endpoint: str, user_id: str | None = None) -> None:
        with self.connect() as conn:
            if user_id:
                conn.execute(
                    "DELETE FROM push_subscriptions WHERE endpoint = ? AND user_id = ?",
                    (endpoint, user_id),
                )
            else:
                conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def list_push_subscriptions(self, user_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if user_id:
                rows = conn.execute(
                    "SELECT endpoint, user_id, p256dh, auth, user_agent, created_at, last_ok_at, fail_count FROM push_subscriptions WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT endpoint, user_id, p256dh, auth, user_agent, created_at, last_ok_at, fail_count FROM push_subscriptions"
                ).fetchall()
            return [dict(r) for r in rows]

    def mark_push_result(self, endpoint: str, ok: bool) -> None:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            if ok:
                conn.execute(
                    "UPDATE push_subscriptions SET last_ok_at = ?, fail_count = 0 WHERE endpoint = ?",
                    (now_iso, endpoint),
                )
            else:
                conn.execute(
                    "UPDATE push_subscriptions SET fail_count = fail_count + 1 WHERE endpoint = ?",
                    (endpoint,),
                )

    # ---- Canonical Live Departures ----
    def get_live_departures_map(self, service_date: str) -> dict[tuple[str, str, str, str], dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_departures WHERE service_date = ?",
                (service_date,),
            ).fetchall()
            result = {}
            for r in rows:
                d = dict(r)
                key = (d["service_date"], d["trip_number"], d["origin_code"], d["dest_code"])
                result[key] = d
            return result

    def get_live_departures(self, service_date: str | None = None) -> list[dict[str, Any]]:
        sdate = service_date or today_service_date()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM live_departures
                WHERE service_date = ?
                ORDER BY scheduled_time ASC, trip_number ASC
                """,
                (sdate,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["stops"] = json.loads(d.pop("stops_json") or "[]")
                d["remarks"] = json.loads(d.pop("remarks_json") or "[]")
                d["is_cancelled"] = bool(d["is_cancelled"])
                d["is_express"] = bool(d["is_express"])
                out.append(d)
            return out

    def save_bus_schedules(self, service_date: str, rows: list[dict[str, Any]]) -> int:
        """Replace cached daily bus stop schedules for service_date and record metadata."""
        _, b_count = self.save_daily_schedules(service_date, None, rows)
        return b_count

    def save_daily_schedules(
        self,
        service_date: str,
        rail_rows: list[dict[str, Any]] | None,
        bus_rows: list[dict[str, Any]] | None,
    ) -> tuple[int, int]:
        """Replace cached daily GTFS rail and bus stop schedules for service_date."""
        r_count = 0
        b_count = 0
        with self.connect() as conn:
            if rail_rows is not None:
                conn.execute("DELETE FROM rail_trip_stops WHERE service_date != ?", (service_date,))
                conn.execute("DELETE FROM rail_trip_stops WHERE service_date = ?", (service_date,))
                if rail_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO rail_trip_stops (
                            service_date, corridor, trip_id, trip_number,
                            headsign, station_code, stop_sequence, departure_time
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                r["service_date"],
                                r["corridor"],
                                r["trip_id"],
                                r["trip_number"],
                                r.get("headsign", ""),
                                r["station_code"],
                                int(r["stop_sequence"]),
                                r["departure_time"],
                            )
                            for r in rail_rows
                        ],
                    )
                r_count = len(rail_rows)
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('rail_schedule_date', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (service_date,),
                )
            if bus_rows is not None:
                conn.execute("DELETE FROM bus_trip_stops WHERE service_date != ?", (service_date,))
                conn.execute("DELETE FROM bus_trip_stops WHERE service_date = ?", (service_date,))
                if bus_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO bus_trip_stops (
                            service_date, corridor, bus_route, trip_id, trip_number,
                            headsign, station_code, stop_sequence, departure_time
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                r["service_date"],
                                r["corridor"],
                                r["bus_route"],
                                r["trip_id"],
                                r["trip_number"],
                                r.get("headsign", ""),
                                r["station_code"],
                                int(r["stop_sequence"]),
                                r["departure_time"],
                            )
                            for r in bus_rows
                        ],
                    )
                b_count = len(bus_rows)
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('bus_schedule_date', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (service_date,),
                )
        return r_count, b_count

    def _query_gtfs_departures_for_route(
        self,
        conn: sqlite3.Connection,
        route: dict[str, Any],
        sdate: str,
        mode: str,
        skip_keys: set[tuple[str, str, str]] | None = None,
        override_windows: list[tuple[str, str, str, datetime]] | None = None,
    ) -> list[dict[str, Any]]:
        h_code = route.get("home_station", "AG")
        d_code = route.get("dest_station", "UN")
        is_bus = mode == "bus"
        table = "bus_trip_stops" if is_bus else "rail_trip_stops"
        extra_col = "a.bus_route," if is_bus else "'' AS bus_route,"
        rows = conn.execute(
            f"""
            SELECT a.service_date, a.corridor, {extra_col} a.trip_id, a.trip_number,
                   a.headsign, a.station_code AS origin_code, b.station_code AS dest_code,
                   a.departure_time AS scheduled_time, b.departure_time AS arrival_time
            FROM {table} a
            JOIN {table} b
              ON a.service_date = b.service_date
             AND a.trip_id = b.trip_id
             AND a.stop_sequence < b.stop_sequence
            WHERE a.service_date = ?
              AND ((a.station_code = ? AND b.station_code = ?)
                OR (a.station_code = ? AND b.station_code = ?))
            ORDER BY a.departure_time ASC, a.trip_number ASC
            """,
            (sdate, h_code, d_code, d_code, h_code),
        ).fetchall()
        out: list[dict[str, Any]] = []
        skip_set: set[tuple[str, str, str]] = set(skip_keys or ())
        seen: set[tuple[str, str, str]] = set()
        for r in rows:
            orig = r["origin_code"]
            dest = r["dest_code"]
            raw_num = str(r["trip_number"])
            key = (raw_num, orig, dest)
            norm_key = (normalize_trip_number(raw_num), orig, dest)
            if key in seen or key in skip_set or (not is_bus and norm_key in skip_set):
                continue
            if not is_bus and override_windows:
                gtfs_dt = _parse_iso_dt(r["scheduled_time"])
                if gtfs_dt and any(
                    corr == r["corridor"]
                    and o_orig == orig
                    and o_dest == dest
                    and abs((gtfs_dt - ov_dt).total_seconds()) <= 180
                    for corr, o_orig, o_dest, ov_dt in override_windows
                ):
                    continue
            seen.add(key)
            out.append(
                {
                    "service_date": r["service_date"],
                    "trip_number": str(r["trip_number"]),
                    "origin_code": orig,
                    "dest_code": dest,
                    "corridor": r["corridor"],
                    "mode": mode,
                    "is_live": False,
                    "bus_route": r["bus_route"],
                    "headsign": r["headsign"],
                    "scheduled_time": r["scheduled_time"],
                    "predicted_time": r["scheduled_time"],
                    "arrival_time": r["arrival_time"],
                    "delay_sec": 0,
                    "platform": ("USBT" if orig == "UN" else "Bus") if is_bus else "-",
                    "sch_track": "",
                    "info_status": "Scheduled",
                    "is_cancelled": False,
                    "is_express": False,
                    "coach_count": None,
                    "scheduled_coach_count": None,
                    "stops": [],
                    "remarks": [],
                    "first_platform_at": None,
                    "platform_changes": 0,
                    "updated_at": r["scheduled_time"],
                    "direction": "home_to_dest" if (orig == h_code and dest == d_code) else "dest_to_home",
                }
            )
        return out

    def get_scheduled_rail_trip_detail(
        self,
        trip_number: str,
        stations_by_code: dict[str, dict[str, Any]] | None = None,
        service_date: str | None = None,
    ) -> dict[str, Any] | None:
        """Return GTFS scheduled stop list for a rail trip when upstream trip detail is unavailable."""
        sdate = service_date or today_service_date()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT corridor, headsign, station_code, stop_sequence, departure_time
                FROM rail_trip_stops
                WHERE service_date = ? AND trip_number = ?
                ORDER BY stop_sequence ASC
                """,
                (sdate, str(trip_number)),
            ).fetchall()
            if not rows:
                return None
            stops = []
            for r in rows:
                dt = _parse_iso_dt(r["departure_time"])
                hhmm = dt.strftime("%H:%M") if dt else ""
                code = r["station_code"]
                name = ((stations_by_code or {}).get(code) or {}).get("name") or code
                stops.append(
                    {
                        "order": r["stop_sequence"],
                        "id": None,
                        "code": code,
                        "name": name,
                        "schArrival": hhmm,
                        "schDeparture": hhmm,
                        "schTrack": "",
                        "actualTime": "",
                        "engineId": None,
                        "isStopping": True,
                        "isCancelled": False,
                        "isOverride": False,
                        "completeInfo": None,
                    }
                )
            return {
                "tripNumber": str(trip_number),
                "tripName": rows[0]["headsign"] or f"Train {trip_number}",
                "updateTime": None,
                "engineId": None,
                "is_live": False,
                "stops": stops,
            }

    def get_live_departures_for_route(
        self,
        route: dict[str, Any],
        service_date: str | None = None,
    ) -> list[dict[str, Any]]:
        sdate = service_date or today_service_date()
        h_code = route.get("home_station", "AG")
        d_code = route.get("dest_station", "UN")
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM live_departures
                WHERE service_date = ?
                  AND ((origin_code = ? AND dest_code = ?) OR (origin_code = ? AND dest_code = ?))
                ORDER BY scheduled_time ASC, trip_number ASC
                """,
                (sdate, h_code, d_code, d_code, h_code),
            ).fetchall()
            out = []
            live_keys: set[tuple[str, str, str]] = set()
            override_windows: list[tuple[str, str, str, datetime]] = []
            for r in rows:
                d = dict(r)
                d["mode"] = "rail"
                d["is_live"] = True
                d["stops"] = json.loads(d.pop("stops_json") or "[]")
                d["remarks"] = json.loads(d.pop("remarks_json") or "[]")
                d["is_cancelled"] = bool(d["is_cancelled"])
                d["is_express"] = bool(d["is_express"])
                d["direction"] = (
                    "home_to_dest"
                    if (d["origin_code"] == h_code and d["dest_code"] == d_code)
                    else "dest_to_home"
                )
                raw_num = str(d["trip_number"])
                live_keys.add((raw_num, d["origin_code"], d["dest_code"]))
                live_keys.add((normalize_trip_number(raw_num), d["origin_code"], d["dest_code"]))
                if _has_override_suffix(raw_num):
                    ov_dt = _parse_iso_dt(d.get("scheduled_time"))
                    if ov_dt is not None:
                        override_windows.append((d.get("corridor") or "", d["origin_code"], d["dest_code"], ov_dt))
                out.append(d)

            sup_rows = conn.execute(
                """
                SELECT trip_number, origin_code, dest_code
                FROM superseded_rail_trips
                WHERE service_date = ?
                  AND ((origin_code = ? AND dest_code = ?) OR (origin_code = ? AND dest_code = ?))
                """,
                (sdate, h_code, d_code, d_code, h_code),
            ).fetchall()
            for sr in sup_rows:
                raw_num = str(sr["trip_number"])
                live_keys.add((raw_num, sr["origin_code"], sr["dest_code"]))
                live_keys.add((normalize_trip_number(raw_num), sr["origin_code"], sr["dest_code"]))

            out.extend(
                self._query_gtfs_departures_for_route(
                    conn,
                    route,
                    sdate,
                    "rail",
                    skip_keys=live_keys,
                    override_windows=override_windows,
                )
            )
            out.extend(self._query_gtfs_departures_for_route(conn, route, sdate, "bus"))
            out.sort(key=lambda x: (x.get("scheduled_time") or "", str(x.get("trip_number") or "")))
            return out

    def upsert_live_departure(self, row: dict[str, Any]) -> None:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO live_departures (
                    service_date, trip_number, origin_code, dest_code,
                    corridor, scheduled_time, predicted_time, delay_sec, platform,
                    sch_track, info_status, is_cancelled, is_express, coach_count,
                    scheduled_coach_count, stops_json, remarks_json,
                    first_platform_at, platform_changes, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(service_date, trip_number, origin_code, dest_code) DO UPDATE SET
                    corridor = excluded.corridor,
                    scheduled_time = excluded.scheduled_time,
                    predicted_time = excluded.predicted_time,
                    delay_sec = excluded.delay_sec,
                    platform = excluded.platform,
                    sch_track = CASE
                        WHEN excluded.sch_track != '' THEN excluded.sch_track
                        ELSE live_departures.sch_track
                    END,
                    info_status = excluded.info_status,
                    is_cancelled = excluded.is_cancelled,
                    is_express = excluded.is_express,
                    coach_count = COALESCE(excluded.coach_count, live_departures.coach_count),
                    scheduled_coach_count = COALESCE(excluded.scheduled_coach_count, live_departures.scheduled_coach_count),
                    stops_json = excluded.stops_json,
                    remarks_json = excluded.remarks_json,
                    first_platform_at = COALESCE(live_departures.first_platform_at, excluded.first_platform_at),
                    platform_changes = excluded.platform_changes,
                    updated_at = excluded.updated_at
                """,
                (
                    row["service_date"],
                    row["trip_number"],
                    row["origin_code"],
                    row["dest_code"],
                    row["corridor"],
                    row["scheduled_time"],
                    row.get("predicted_time"),
                    row.get("delay_sec", 0),
                    row.get("platform", "-"),
                    row.get("sch_track", ""),
                    row.get("info_status", ""),
                    1 if row.get("is_cancelled") else 0,
                    1 if row.get("is_express") else 0,
                    row.get("coach_count"),
                    row.get("scheduled_coach_count"),
                    json.dumps(row.get("stops", [])),
                    json.dumps(row.get("remarks", [])),
                    row.get("first_platform_at"),
                    row.get("platform_changes", 0),
                    now_iso,
                ),
            )
            raw_num = str(row["trip_number"])
            for t_key in dict.fromkeys((raw_num, normalize_trip_number(raw_num))):
                conn.execute(
                    """
                    DELETE FROM superseded_rail_trips
                    WHERE service_date = ? AND trip_number = ? AND origin_code = ? AND dest_code = ?
                    """,
                    (row["service_date"], t_key, row["origin_code"], row["dest_code"]),
                )

    def mark_superseded_rail_trips(
        self,
        service_date: str,
        entries: list[tuple[str, str, str, str]],
    ) -> None:
        """Record short-turned or override-superseded legs and remove bogus matching live legs."""
        if not entries:
            return
        now_iso = now_toronto().isoformat()
        seen_entries: set[tuple[str, str, str, str]] = set()
        with self.connect() as conn:
            for raw_trip, orig, dest, reason in entries:
                raw_t = str(raw_trip or "").strip()
                if not raw_t or not orig or not dest:
                    continue
                k = (raw_t, orig, dest, reason)
                if k in seen_entries:
                    continue
                seen_entries.add(k)
                conn.execute(
                    """
                    DELETE FROM live_departures
                    WHERE service_date = ? AND trip_number = ? AND origin_code = ? AND dest_code = ?
                    """,
                    (service_date, raw_t, orig, dest),
                )
                for t_key in dict.fromkeys((raw_t, normalize_trip_number(raw_t))):
                    conn.execute(
                        """
                        INSERT INTO superseded_rail_trips (
                            service_date, trip_number, origin_code, dest_code, reason, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(service_date, trip_number, origin_code, dest_code) DO UPDATE SET
                            reason = excluded.reason,
                            updated_at = excluded.updated_at
                        """,
                        (service_date, t_key, orig, dest, reason, now_iso),
                    )

    def prune_stale_live_departures(self, keep_since_date: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM live_departures WHERE service_date < ?",
                (keep_since_date,),
            )
            conn.execute(
                "DELETE FROM superseded_rail_trips WHERE service_date < ?",
                (keep_since_date,),
            )

    # ---- Station Messages ----
    def save_station_messages(self, corridor: str, station_code: str, messages: list[str]) -> None:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO station_messages (corridor, station_code, messages_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(corridor, station_code) DO UPDATE SET
                    messages_json = excluded.messages_json,
                    updated_at = excluded.updated_at
                """,
                (corridor, station_code, json.dumps(messages), now_iso),
            )

    def get_station_messages(self, corridor: str, station_code: str) -> list[str]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT messages_json FROM station_messages WHERE corridor = ? AND station_code = ?",
                (corridor, station_code),
            ).fetchone()
            if not row:
                return []
            return json.loads(row["messages_json"])

    def save_site_notices(self, items: list[dict[str, Any]]) -> None:
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            conn.execute("DELETE FROM site_notices")
            if items:
                conn.executemany(
                    """
                    INSERT INTO site_notices (code, notice_type, title, messages_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            str(it["code"]).upper(),
                            str(it.get("notice_type") or "station"),
                            str(it.get("title") or it["code"]),
                            json.dumps(list(it.get("messages") or [])),
                            now_iso,
                        )
                        for it in items
                    ],
                )
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('site_notices_updated_at', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (now_iso,),
            )

    def get_site_notices_for_codes(self, codes: list[str] | set[str]) -> list[str]:
        norm_codes = sorted({str(c).strip().upper() for c in (codes or []) if c})
        if not norm_codes:
            return []
        placeholders = ",".join("?" for _ in norm_codes)
        out: list[str] = []
        seen: set[str] = set()
        with self.connect() as conn:
            for r in conn.execute(
                f"SELECT messages_json FROM site_notices WHERE code IN ({placeholders})",
                tuple(norm_codes),
            ).fetchall():
                for msg in json.loads(r["messages_json"] or "[]"):
                    if msg not in seen:
                        seen.add(msg)
                        out.append(msg)
        return out

    # ---- AI Advisory Interpretations ----
    def get_advisory_interpretations(self, messages: list[str]) -> dict[str, dict[str, Any]]:
        """Read-only lookup of cached advisory interpretations keyed by msg_hash."""
        hashes = list({hash_advisory_text(m) for m in messages if str(m or "").strip()})
        if not hashes:
            return {}
        out: dict[str, dict[str, Any]] = {}
        with self.connect() as conn:
            for i in range(0, len(hashes), 200):
                chunk = hashes[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"""
                    SELECT msg_hash, raw_text, category, severity,
                           affected_corridors_json, affected_stations_json,
                           suspended_stations_json,
                           summary, action_needed, model_used, created_at, last_seen_at
                    FROM advisory_interpretations
                    WHERE msg_hash IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall():
                    out[r["msg_hash"]] = {
                        "msg_hash": r["msg_hash"],
                        "raw_text": r["raw_text"],
                        "category": r["category"],
                        "severity": r["severity"],
                        "affected_corridors": json.loads(r["affected_corridors_json"] or "[]"),
                        "affected_stations": json.loads(r["affected_stations_json"] or "[]"),
                        "suspended_stations": json.loads(r["suspended_stations_json"] or "[]"),
                        "summary": r["summary"],
                        "action_needed": r["action_needed"],
                        "model_used": r["model_used"],
                    }
        return out

    def save_advisory_interpretations(self, items: list[dict[str, Any]]) -> int:
        """Upsert interpreted advisories into the content-hashed cache."""
        if not items:
            return 0
        now_iso = now_toronto().isoformat()
        rows = []
        for it in items:
            raw = str(it.get("raw_text") or "").strip()
            if not raw:
                continue
            mhash = it.get("msg_hash") or hash_advisory_text(raw)
            rows.append(
                (
                    mhash,
                    raw,
                    str(it.get("category") or "service_adjustment"),
                    str(it.get("severity") or "info"),
                    json.dumps(list(it.get("affected_corridors") or [])),
                    json.dumps(list(it.get("affected_stations") or [])),
                    json.dumps(list(it.get("suspended_stations") or [])),
                    str(it.get("summary") or raw),
                    str(it.get("action_needed") or ""),
                    str(it.get("model_used") or "unknown"),
                    now_iso,
                    now_iso,
                )
            )
        if not rows:
            return 0
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO advisory_interpretations (
                    msg_hash, raw_text, category, severity,
                    affected_corridors_json, affected_stations_json, suspended_stations_json,
                    summary, action_needed, model_used, created_at, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(msg_hash) DO UPDATE SET
                    category = excluded.category,
                    severity = excluded.severity,
                    affected_corridors_json = excluded.affected_corridors_json,
                    affected_stations_json = excluded.affected_stations_json,
                    suspended_stations_json = excluded.suspended_stations_json,
                    summary = excluded.summary,
                    action_needed = excluded.action_needed,
                    model_used = excluded.model_used,
                    last_seen_at = excluded.last_seen_at
                """,
                rows,
            )
            sdate = today_service_date()
            for r in rows:
                (
                    mhash, raw, cat, sev, corrs_j, stats_j, susp_j,
                    summ, act, model_u, created_at, last_seen_at
                ) = r
                conn.execute(
                    """
                    INSERT INTO advisory_history (
                        service_date, msg_hash, raw_text, category, severity,
                        affected_corridors_json, affected_stations_json, suspended_stations_json,
                        summary, action_needed, model_used, first_seen_at, last_seen_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service_date, msg_hash) DO UPDATE SET
                        category = excluded.category,
                        severity = excluded.severity,
                        affected_corridors_json = excluded.affected_corridors_json,
                        affected_stations_json = excluded.affected_stations_json,
                        suspended_stations_json = excluded.suspended_stations_json,
                        summary = excluded.summary,
                        action_needed = excluded.action_needed,
                        model_used = excluded.model_used,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        sdate, mhash, raw, cat, sev, corrs_j, stats_j, susp_j,
                        summ, act, model_u, created_at, last_seen_at,
                    ),
                )
        return len(rows)

    def record_advisory_observations(
        self,
        observations: list[tuple[str, str]],
        service_date: str | None = None,
    ) -> None:
        """Record (source, raw_text) observations in advisory_history & advisory_interpretations for audits."""
        if not observations:
            return
        sdate = service_date or today_service_date()
        now_iso = now_toronto().isoformat()
        by_hash: dict[str, dict[str, Any]] = {}
        for src, raw in observations:
            text = str(raw or "").strip()
            if not text:
                continue
            mhash = hash_advisory_text(text)
            entry = by_hash.setdefault(mhash, {"raw_text": text, "sources": set()})
            if src:
                entry["sources"].add(src)
        if not by_hash:
            return

        with self.connect() as conn:
            hashes = list(by_hash.keys())
            existing_ai: dict[str, sqlite3.Row] = {}
            existing_hist: dict[str, sqlite3.Row] = {}
            for i in range(0, len(hashes), 200):
                chunk = hashes[i : i + 200]
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT * FROM advisory_interpretations WHERE msg_hash IN ({ph})",
                    tuple(chunk),
                ).fetchall():
                    existing_ai[r["msg_hash"]] = r
                for r in conn.execute(
                    f"SELECT msg_hash, sources_json, seen_count FROM advisory_history WHERE service_date = ? AND msg_hash IN ({ph})",
                    (sdate, *chunk),
                ).fetchall():
                    existing_hist[r["msg_hash"]] = r

            for mhash, info in by_hash.items():
                ai_row = existing_ai.get(mhash)
                hist_row = existing_hist.get(mhash)
                src_set = set(info["sources"])
                if ai_row:
                    try:
                        ai_sources = set(json.loads(ai_row["sources_json"] or "[]"))
                    except Exception:
                        ai_sources = set()
                    merged_ai_src = json.dumps(sorted(ai_sources | src_set))
                    conn.execute(
                        """
                        UPDATE advisory_interpretations
                        SET sources_json = ?, seen_count = seen_count + 1, last_seen_at = ?
                        WHERE msg_hash = ?
                        """,
                        (merged_ai_src, now_iso, mhash),
                    )
                    cat = ai_row["category"]
                    sev = ai_row["severity"]
                    corrs_j = ai_row["affected_corridors_json"]
                    stats_j = ai_row["affected_stations_json"]
                    susp_j = ai_row["suspended_stations_json"]
                    summ = ai_row["summary"]
                    act = ai_row["action_needed"]
                    model_u = ai_row["model_used"]
                else:
                    cat = "service_adjustment"
                    sev = "info"
                    corrs_j = "[]"
                    stats_j = "[]"
                    susp_j = "[]"
                    summ = info["raw_text"]
                    act = ""
                    model_u = "raw"

                prev_hist_src: set[str] = set()
                if hist_row:
                    try:
                        prev_hist_src = set(json.loads(hist_row["sources_json"] or "[]"))
                    except Exception:
                        prev_hist_src = set()
                merged_hist_src = json.dumps(sorted(prev_hist_src | src_set))

                conn.execute(
                    """
                    INSERT INTO advisory_history (
                        service_date, msg_hash, raw_text, category, severity,
                        affected_corridors_json, affected_stations_json, suspended_stations_json,
                        summary, action_needed, model_used, sources_json, seen_count,
                        first_seen_at, last_seen_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(service_date, msg_hash) DO UPDATE SET
                        category = excluded.category,
                        severity = excluded.severity,
                        affected_corridors_json = excluded.affected_corridors_json,
                        affected_stations_json = excluded.affected_stations_json,
                        suspended_stations_json = excluded.suspended_stations_json,
                        summary = excluded.summary,
                        action_needed = excluded.action_needed,
                        model_used = excluded.model_used,
                        sources_json = excluded.sources_json,
                        seen_count = advisory_history.seen_count + 1,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        sdate, mhash, info["raw_text"], cat, sev, corrs_j, stats_j, susp_j,
                        summ, act, model_u, merged_hist_src, now_iso, now_iso,
                    ),
                )

    def touch_advisory_interpretations(self, msg_hashes: list[str]) -> None:
        """Refresh last_seen_at for active cached advisories during 5m message polls."""
        hashes = list({h for h in msg_hashes if h})
        if not hashes:
            return
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            for i in range(0, len(hashes), 200):
                chunk = hashes[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE advisory_interpretations SET last_seen_at = ? WHERE msg_hash IN ({placeholders})",
                    (now_iso, *chunk),
                )

    # ---- Snapshots, Outcomes, Events ----
    def record_snapshot(self, snap: dict[str, Any]) -> tuple[str, int]:
        """Insert a snapshot or coalesce into the latest interval if state is unchanged."""
        cap_ts = snap.get("captured_at") or now_toronto().isoformat()
        last_ts = snap.get("last_seen_at") or cap_ts
        new_key = _snapshot_state_key(snap)

        with self.connect() as conn:
            latest = conn.execute(
                """
                SELECT id, predicted_time, delay_sec, platform, sch_track, info_status,
                       is_cancelled, coach_count, scheduled_coach_count, last_seen_at
                FROM trip_snapshots
                WHERE service_date = ? AND trip_number = ? AND station_code = ?
                ORDER BY id DESC LIMIT 1
                """,
                (snap["service_date"], snap["trip_number"], snap["station_code"]),
            ).fetchone()

            if latest and _snapshot_state_key(dict(latest)) == new_key:
                prev_last = latest["last_seen_at"] or ""
                merged_last = last_ts if last_ts >= prev_last else prev_last
                conn.execute(
                    """
                    UPDATE trip_snapshots
                    SET last_seen_at = ?, sample_count = COALESCE(sample_count, 1) + 1
                    WHERE id = ?
                    """,
                    (merged_last, latest["id"]),
                )
                return "coalesced", int(latest["id"])

            cur = conn.execute(
                """
                INSERT INTO trip_snapshots (
                    captured_at, last_seen_at, sample_count, service_date, corridor, station_code,
                    direction, trip_number, scheduled_time, predicted_time, delay_sec,
                    platform, sch_track, info_status, is_cancelled, is_express,
                    coach_count, scheduled_coach_count, source
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cap_ts,
                    last_ts,
                    int(snap.get("sample_count", 1)),
                    snap["service_date"],
                    snap["corridor"],
                    snap["station_code"],
                    snap["direction"],
                    snap["trip_number"],
                    snap["scheduled_time"],
                    snap.get("predicted_time"),
                    snap.get("delay_sec", 0),
                    snap.get("platform", "-"),
                    snap.get("sch_track", ""),
                    snap.get("info_status", ""),
                    1 if snap.get("is_cancelled") else 0,
                    1 if snap.get("is_express") else 0,
                    snap.get("coach_count"),
                    snap.get("scheduled_coach_count"),
                    snap.get("source", "poll"),
                ),
            )
            return "inserted", int(cur.lastrowid)

    def insert_snapshot(self, snap: dict[str, Any]) -> None:
        self.record_snapshot(snap)

    def compact_snapshots(
        self,
        max_age_days: int = 180,
        events_max_age_days: int = 60,
        guest_max_age_days: int = 7,
        vacuum: bool = False,
    ) -> dict[str, Any]:
        """Prune old snapshots/events/stale guests, merge consecutive identical-state snapshots, and truncate WAL."""
        now = now_toronto()
        now_iso = now.isoformat()
        cutoff = (now - timedelta(days=max_age_days)).strftime("%Y-%m-%d")
        ev_cutoff = (now - timedelta(days=events_max_age_days)).isoformat()
        guest_cutoff = (now - timedelta(days=guest_max_age_days)).isoformat()

        with self.connect() as conn:
            rows_before = int(conn.execute("SELECT COUNT(*) FROM trip_snapshots").fetchone()[0])
            del_cur = conn.execute("DELETE FROM trip_snapshots WHERE service_date < ?", (cutoff,))
            pruned_old_count = int(del_cur.rowcount or 0)

            rows = conn.execute(
                """
                SELECT id, captured_at, last_seen_at, sample_count, service_date, trip_number,
                       station_code, predicted_time, delay_sec, platform, sch_track,
                       info_status, is_cancelled, coach_count, scheduled_coach_count
                FROM trip_snapshots
                ORDER BY service_date ASC, trip_number ASC, station_code ASC, captured_at ASC, id ASC
                """
            ).fetchall()

            keep_id: int | None = None
            keep_group: tuple[str, str, str] | None = None
            keep_state: tuple[Any, ...] | None = None
            keep_last: str = ""
            keep_samples: int = 1
            dirty = False

            updates: list[tuple[str, int, int]] = []
            delete_ids: list[int] = []

            for r in rows:
                rd = dict(r)
                grp = (rd["service_date"], rd["trip_number"], rd["station_code"])
                st = _snapshot_state_key(rd)
                r_last = rd.get("last_seen_at") or rd["captured_at"]
                r_samples = int(rd.get("sample_count") or 1)

                if keep_id is not None and grp == keep_group and st == keep_state:
                    if r_last > keep_last:
                        keep_last = r_last
                    keep_samples += r_samples
                    delete_ids.append(int(rd["id"]))
                    dirty = True
                else:
                    if keep_id is not None and dirty:
                        updates.append((keep_last, keep_samples, keep_id))
                    keep_id = int(rd["id"])
                    keep_group = grp
                    keep_state = st
                    keep_last = r_last
                    keep_samples = r_samples
                    dirty = False

            if keep_id is not None and dirty:
                updates.append((keep_last, keep_samples, keep_id))

            if updates:
                conn.executemany(
                    "UPDATE trip_snapshots SET last_seen_at = ?, sample_count = ? WHERE id = ?",
                    updates,
                )
            for i in range(0, len(delete_ids), 500):
                chunk = delete_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM trip_snapshots WHERE id IN ({placeholders})", chunk)

            rows_after = int(conn.execute("SELECT COUNT(*) FROM trip_snapshots").fetchone()[0])

            # Prune expired sessions/link codes, old events, stale default guests, and orphan rows
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso,))
            conn.execute("DELETE FROM link_codes WHERE expires_at < ?", (now_iso,))
            err_cutoff = (now - timedelta(days=14)).isoformat()
            conn.execute("DELETE FROM client_errors WHERE created_at < ?", (err_cutoff,))
            events_pruned = int(
                conn.execute("DELETE FROM events WHERE created_at < ?", (ev_cutoff,)).rowcount or 0
            )

            # Prune stale untouched guest users inactive >= guest_max_age_days
            cand_rows = conn.execute(
                """
                SELECT u.id FROM users u
                WHERE u.id != 'usr_legacy_0'
                  AND u.display_name = 'Commuter'
                  AND u.last_seen_at < ?
                  AND NOT EXISTS (SELECT 1 FROM push_subscriptions ps WHERE ps.user_id = u.id)
                  AND NOT EXISTS (SELECT 1 FROM link_codes lc WHERE lc.user_id = u.id)
                  AND NOT EXISTS (
                      SELECT 1 FROM events e WHERE e.user_id = u.id
                      AND e.event_type IN ('test_notification', 'location_change')
                  )
                """,
                (guest_cutoff,),
            ).fetchall()
            prune_uids: list[str] = []
            if cand_rows:
                cand_ids = [r["id"] for r in cand_rows]
                settings_by_uid: dict[str, list[sqlite3.Row]] = {uid: [] for uid in cand_ids}
                for i in range(0, len(cand_ids), 500):
                    chunk = cand_ids[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    for sr in conn.execute(
                        f"SELECT user_id, key, value_json FROM user_settings WHERE user_id IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall():
                        settings_by_uid.setdefault(sr["user_id"], []).append(sr)
                for uid in cand_ids:
                    if _is_default_guest_settings(self._merge_user_settings_rows(settings_by_uid.get(uid, []))):
                        prune_uids.append(uid)

            users_pruned = 0
            for i in range(0, len(prune_uids), 500):
                chunk = prune_uids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                events_pruned += int(
                    conn.execute(f"DELETE FROM events WHERE user_id IN ({placeholders})", chunk).rowcount or 0
                )
                users_pruned += int(
                    conn.execute(f"DELETE FROM users WHERE id IN ({placeholders})", chunk).rowcount or 0
                )

            orphans_cleaned = 0
            orphans_cleaned += int(
                conn.execute("DELETE FROM user_settings WHERE user_id NOT IN (SELECT id FROM users)").rowcount or 0
            )
            orphans_cleaned += int(
                conn.execute("DELETE FROM sessions WHERE user_id NOT IN (SELECT id FROM users)").rowcount or 0
            )
            orphans_cleaned += int(
                conn.execute(
                    """
                    DELETE FROM events
                    WHERE user_id IS NOT NULL
                      AND user_id != '__global__'
                      AND user_id NOT IN (SELECT id FROM users)
                      AND user_id NOT IN (SELECT user_id FROM push_subscriptions WHERE user_id IS NOT NULL)
                    """
                ).rowcount
                or 0
            )

            station_cutoff_dt = now - timedelta(days=STATION_STALE_DAYS)
            stale_stations = [
                (r["corridor"], r["station_code"])
                for r in conn.execute("SELECT corridor, station_code, last_seen_at FROM station_history").fetchall()
                if (dt := _parse_iso_dt(r["last_seen_at"])) is None or dt < station_cutoff_dt
            ]
            stations_pruned = 0
            if stale_stations:
                conn.executemany(
                    "DELETE FROM station_history WHERE corridor = ? AND station_code = ?",
                    stale_stations,
                )
                stations_pruned = len(stale_stations)

            adv_cutoff_dt = now - timedelta(days=ADVISORY_AI_RETENTION_DAYS)
            adv_hist_cutoff = (now - timedelta(days=ADVISORY_AI_RETENTION_DAYS)).strftime("%Y-%m-%d")
            stale_adv = [
                (r["msg_hash"],)
                for r in conn.execute("SELECT msg_hash, last_seen_at FROM advisory_interpretations").fetchall()
                if (dt := _parse_iso_dt(r["last_seen_at"])) is None or dt < adv_cutoff_dt
            ]
            advisories_pruned = 0
            if stale_adv:
                conn.executemany("DELETE FROM advisory_interpretations WHERE msg_hash = ?", stale_adv)
                advisories_pruned = len(stale_adv)
            advisories_pruned += int(
                conn.execute("DELETE FROM advisory_history WHERE service_date < ?", (adv_hist_cutoff,)).rowcount or 0
            )

        merged_count = len(delete_ids)
        total_cleaned = merged_count + pruned_old_count + events_pruned + users_pruned + orphans_cleaned + stations_pruned + advisories_pruned
        maint_conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        try:
            maint_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            if vacuum or total_cleaned >= 50:
                maint_conn.execute("VACUUM;")
                maint_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            maint_conn.close()

        return {
            "rows_before": rows_before,
            "rows_after": rows_after,
            "merged_count": merged_count,
            "pruned_old_count": pruned_old_count,
            "events_pruned": events_pruned,
            "users_pruned": users_pruned,
            "orphans_cleaned": orphans_cleaned,
            "db_size_kb": self.get_db_size_kb(),
        }

    def get_db_size_kb(self) -> float:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                total += p.stat().st_size
        return round(total / 1024.0, 1)

    def upsert_outcome(self, outcome: dict[str, Any]) -> None:
        now_iso = outcome.get("recorded_at") or now_toronto().isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO trip_outcomes (
                    service_date, trip_number, stop_code, stop_name, corridor, direction,
                    scheduled_time, actual_time, delay_sec, sch_track, act_track,
                    engine_id, is_cancelled, first_platform_at, platform_lead_sec,
                    platform_changes, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(service_date, trip_number, stop_code) DO UPDATE SET
                    stop_name = COALESCE(excluded.stop_name, trip_outcomes.stop_name),
                    corridor = COALESCE(excluded.corridor, trip_outcomes.corridor),
                    direction = COALESCE(excluded.direction, trip_outcomes.direction),
                    scheduled_time = COALESCE(excluded.scheduled_time, trip_outcomes.scheduled_time),
                    actual_time = COALESCE(excluded.actual_time, trip_outcomes.actual_time),
                    delay_sec = COALESCE(excluded.delay_sec, trip_outcomes.delay_sec),
                    sch_track = CASE WHEN excluded.sch_track != '' THEN excluded.sch_track ELSE trip_outcomes.sch_track END,
                    act_track = CASE WHEN excluded.act_track != '' THEN excluded.act_track ELSE trip_outcomes.act_track END,
                    engine_id = COALESCE(excluded.engine_id, trip_outcomes.engine_id),
                    is_cancelled = excluded.is_cancelled,
                    first_platform_at = COALESCE(trip_outcomes.first_platform_at, excluded.first_platform_at),
                    platform_lead_sec = COALESCE(trip_outcomes.platform_lead_sec, excluded.platform_lead_sec),
                    platform_changes = MAX(trip_outcomes.platform_changes, excluded.platform_changes),
                    recorded_at = excluded.recorded_at
                """,
                (
                    outcome["service_date"],
                    outcome["trip_number"],
                    outcome["stop_code"],
                    outcome.get("stop_name"),
                    outcome.get("corridor"),
                    outcome.get("direction"),
                    outcome.get("scheduled_time"),
                    outcome.get("actual_time"),
                    outcome.get("delay_sec"),
                    outcome.get("sch_track", ""),
                    outcome.get("act_track", ""),
                    outcome.get("engine_id"),
                    1 if outcome.get("is_cancelled") else 0,
                    outcome.get("first_platform_at"),
                    outcome.get("platform_lead_sec"),
                    outcome.get("platform_changes", 0),
                    now_iso,
                ),
            )

    def has_outcome(self, service_date: str, trip_number: str, stop_code: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM trip_outcomes WHERE service_date = ? AND trip_number = ? AND stop_code = ?",
                (service_date, trip_number, stop_code),
            ).fetchone()
            return row is not None

    def insert_event(self, event: dict[str, Any]) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (
                    created_at, user_id, service_date, trip_number, corridor, station_code,
                    direction, event_type, title, body, notified, rule_matched,
                    channel_results_json, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.get("created_at") or now_toronto().isoformat(),
                    event.get("user_id"),
                    event["service_date"],
                    event.get("trip_number"),
                    event.get("corridor"),
                    event.get("station_code"),
                    event.get("direction"),
                    event["event_type"],
                    event["title"],
                    event["body"],
                    1 if event.get("notified") else 0,
                    event.get("rule_matched"),
                    json.dumps(event.get("channel_results")) if event.get("channel_results") is not None else None,
                    json.dumps(event.get("payload")) if event.get("payload") is not None else None,
                ),
            )
            return int(cur.lastrowid)

    def has_recent_notified_event(
        self,
        user_id: str | None,
        service_date: str,
        trip_number: str,
        event_type: str,
        dedup_value: str | None = None,
        notified_only: bool = True,
    ) -> bool:
        notified_clause = "AND notified = 1" if notified_only else ""
        with self.connect() as conn:
            if user_id:
                rows = conn.execute(
                    f"""
                    SELECT payload_json FROM events
                    WHERE user_id = ? AND service_date = ? AND trip_number = ? AND event_type = ? {notified_clause}
                    """,
                    (user_id, service_date, trip_number, event_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT payload_json FROM events
                    WHERE user_id IS NULL AND service_date = ? AND trip_number = ? AND event_type = ? {notified_clause}
                    """,
                    (service_date, trip_number, event_type),
                ).fetchall()
            if not rows:
                return False
            if dedup_value is None:
                return True
            for r in rows:
                if not r["payload_json"]:
                    continue
                try:
                    payload = json.loads(r["payload_json"])
                    if str(payload.get("dedup_key", "")) == str(dedup_value):
                        return True
                except Exception:
                    pass
            return False

    def has_severe_advisory_for_corridor(
        self,
        user_id: str,
        service_date: str,
        corridor: str,
        notified_only: bool = True,
    ) -> bool:
        """Check whether a severe_advisory event has already been notified/logged for this line today."""
        notified_clause = "AND notified = 1" if notified_only else ""
        with self.connect() as conn:
            row = conn.execute(
                f"""
                SELECT 1 FROM events
                WHERE user_id = ? AND service_date = ? AND COALESCE(corridor, '') = ?
                  AND event_type = 'severe_advisory' {notified_clause}
                LIMIT 1
                """,
                (user_id, service_date, corridor or ""),
            ).fetchone()
            return row is not None

    def has_global_event(
        self,
        service_date: str,
        trip_number: str,
        station_code: str,
        event_type: str,
        dedup_value: str | None = None,
    ) -> bool:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM events
                WHERE user_id = '__global__' AND service_date = ? AND trip_number = ?
                  AND COALESCE(station_code, '') = ? AND event_type = ?
                """,
                (service_date, trip_number, station_code or "", event_type),
            ).fetchall()
            if not rows:
                return False
            if dedup_value is None:
                return True
            for r in rows:
                if not r["payload_json"]:
                    continue
                try:
                    payload = json.loads(r["payload_json"])
                    if str(payload.get("dedup_key", "")) == str(dedup_value):
                        return True
                except Exception:
                    pass
            return False

    def list_events_page(
        self,
        user_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
        event_type: str | None = None,
        scope: str = "route",
        include_total: bool = True,
    ) -> dict[str, Any]:
        limit = max(1, int(limit))
        offset = max(0, int(offset))
        clauses = []
        params: list[Any] = []
        if scope == "global":
            clauses.append("event_type NOT IN ('test_notification', 'location_change')")
        elif user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        else:
            clauses.append("COALESCE(user_id, '') != '__global__'")
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            if scope == "global":
                caller_uid = user_id if user_id and user_id != "__global__" else ""
                cte_sql = f"""
                    WITH deduped AS (
                        SELECT * FROM (
                            SELECT *,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY service_date,
                                                    COALESCE(NULLIF(trip_number, ''), CAST(id AS TEXT)),
                                                    event_type,
                                                    COALESCE(station_code, ''),
                                                    title
                                       ORDER BY (CASE
                                                     WHEN ? != '' AND user_id = ? THEN 0
                                                     WHEN user_id = '__global__' THEN 1
                                                     ELSE 2
                                                 END) ASC,
                                                notified DESC,
                                                created_at DESC,
                                                id DESC
                                   ) AS _rn
                            FROM events
                            {where}
                        )
                        WHERE _rn = 1
                    )
                """
                base_params = [caller_uid, caller_uid, *params]
                total = (
                    int(conn.execute(f"{cte_sql} SELECT COUNT(*) FROM deduped", tuple(base_params)).fetchone()[0])
                    if include_total
                    else 0
                )
                rows = conn.execute(
                    f"{cte_sql} SELECT * FROM deduped ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    tuple([*base_params, limit, offset]),
                ).fetchall()
            else:
                total = (
                    int(conn.execute(f"SELECT COUNT(*) FROM events {where}", tuple(params)).fetchone()[0])
                    if include_total
                    else 0
                )
                rows = conn.execute(
                    f"SELECT * FROM events {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    tuple([*params, limit, offset]),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d.pop("_rn", None)
                d["notified"] = bool(d["notified"])
                d["channel_results"] = json.loads(d.pop("channel_results_json") or "null")
                d["payload"] = json.loads(d.pop("payload_json") or "null")
                out.append(d)
            if not include_total:
                total = offset + len(out)
            return {
                "events": out,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": (offset + len(out)) < total,
            }

    def list_events(
        self,
        user_id: str | None = None,
        limit: int = 100,
        event_type: str | None = None,
        scope: str = "route",
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return self.list_events_page(
            user_id=user_id,
            limit=limit,
            offset=offset,
            event_type=event_type,
            scope=scope,
            include_total=False,
        )["events"]

    def get_counts(self, user_id: str | None = None) -> dict[str, int]:
        with self.connect() as conn:
            if user_id:
                events_cnt = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
                notified_cnt = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE user_id = ? AND notified = 1", (user_id,)
                ).fetchone()[0]
                subs_cnt = conn.execute(
                    "SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
            else:
                events_cnt = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                notified_cnt = conn.execute("SELECT COUNT(*) FROM events WHERE notified = 1").fetchone()[0]
                subs_cnt = conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]

            return {
                "snapshots_count": conn.execute("SELECT COUNT(*) FROM trip_snapshots").fetchone()[0],
                "snapshot_observations": int(
                    conn.execute("SELECT COALESCE(SUM(COALESCE(sample_count, 1)), 0) FROM trip_snapshots").fetchone()[0]
                ),
                "outcomes_count": conn.execute("SELECT COUNT(*) FROM trip_outcomes").fetchone()[0],
                "events_count": events_cnt,
                "notified_count": notified_cnt,
                "push_subs_count": subs_cnt,
                "users_count": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                "db_size_kb": self.get_db_size_kb(),
            }

    def list_user_profiles(
        self,
        limit: int = 50,
        offset: int = 0,
        query: str = "",
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        q = (query or "").strip()
        now_iso = now_toronto().isoformat()
        with self.connect() as conn:
            where = "WHERE u.id != '__global__'"
            params: list[Any] = []
            if q:
                like = f"%{q}%"
                where += (
                    " AND (u.display_name LIKE ? OR u.id LIKE ?"
                    " OR EXISTS (SELECT 1 FROM user_settings us WHERE us.user_id = u.id AND us.value_json LIKE ?))"
                )
                params.extend([like, like, like])

            total = int(
                conn.execute(f"SELECT COUNT(*) FROM users u {where}", params).fetchone()[0]
            )
            user_rows = conn.execute(
                f"""
                SELECT u.id, u.display_name, u.auth_provider, u.created_at, u.last_seen_at,
                       u.first_ip, u.first_user_agent, u.first_client_info_json,
                       u.last_ip, u.last_user_agent, u.last_client_info_json
                FROM users u
                {where}
                ORDER BY u.last_seen_at DESC, u.created_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            if not user_rows:
                return {"users": [], "total": total, "limit": limit, "offset": offset}

            uids = [r["id"] for r in user_rows]
            placeholders = ",".join("?" for _ in uids)

            sess_rows_by_uid: dict[str, list[dict[str, Any]]] = {uid: [] for uid in uids}
            for sr in conn.execute(
                f"""
                SELECT user_id, last_used_at, last_ip, user_agent, client_info_json
                FROM sessions
                WHERE user_id IN ({placeholders}) AND expires_at > ?
                ORDER BY last_used_at DESC
                """,
                [*uids, now_iso],
            ).fetchall():
                cinfo: dict[str, Any] = {}
                if sr["client_info_json"]:
                    try:
                        cinfo = json.loads(sr["client_info_json"])
                    except Exception:
                        cinfo = {}
                sess_rows_by_uid[sr["user_id"]].append(
                    {
                        "last_used_at": sr["last_used_at"],
                        "last_ip": sr["last_ip"],
                        "user_agent": sr["user_agent"] or "",
                        "client_info": cinfo,
                    }
                )
            sess_map = {uid: len(rows) for uid, rows in sess_rows_by_uid.items()}
            push_map = {
                r["user_id"]: int(r["cnt"])
                for r in conn.execute(
                    f"SELECT user_id, COUNT(*) AS cnt FROM push_subscriptions WHERE user_id IN ({placeholders}) GROUP BY user_id",
                    uids,
                ).fetchall()
            }
            ev_map = {
                r["user_id"]: (int(r["total_cnt"]), int(r["notified_cnt"] or 0))
                for r in conn.execute(
                    f"SELECT user_id, COUNT(*) AS total_cnt, SUM(CASE WHEN notified = 1 THEN 1 ELSE 0 END) AS notified_cnt FROM events WHERE user_id IN ({placeholders}) GROUP BY user_id",
                    uids,
                ).fetchall()
            }
            settings_by_uid: dict[str, list[Any]] = {uid: [] for uid in uids}
            for sr in conn.execute(
                f"SELECT user_id, key, value_json FROM user_settings WHERE user_id IN ({placeholders})",
                uids,
            ).fetchall():
                settings_by_uid[sr["user_id"]].append(sr)

            def _build_telemetry(ip: str | None, ua: str | None, cinfo_json: str | None, at: str | None) -> dict[str, Any] | None:
                cinfo: dict[str, Any] | None = None
                if cinfo_json:
                    try:
                        parsed = json.loads(cinfo_json)
                        if isinstance(parsed, dict) and parsed:
                            cinfo = parsed
                    except Exception:
                        cinfo = None
                if not ip and not ua and not cinfo:
                    return None
                out: dict[str, Any] = {}
                if at:
                    out["at"] = at
                if ip:
                    out["ip"] = ip
                if ua:
                    out["user_agent"] = ua
                if cinfo:
                    out["client_info"] = cinfo
                return out

            profiles: list[dict[str, Any]] = []
            for r in user_rows:
                uid = r["id"]
                merged = self._merge_user_settings_rows(settings_by_uid.get(uid, []))
                ch = merged.get("channels") or {}
                ev_total, ev_notified = ev_map.get(uid, (0, 0))
                first_tel = _build_telemetry(
                    r["first_ip"], r["first_user_agent"], r["first_client_info_json"], r["created_at"]
                )
                last_tel = _build_telemetry(
                    r["last_ip"], r["last_user_agent"], r["last_client_info_json"], r["last_seen_at"]
                )
                profiles.append(
                    {
                        "id": uid,
                        "display_name": r["display_name"] or "Commuter",
                        "auth_provider": r["auth_provider"] or "anonymous",
                        "created_at": r["created_at"],
                        "last_seen_at": r["last_seen_at"],
                        "session_count": sess_map.get(uid, 0),
                        "first_telemetry": first_tel,
                        "last_telemetry": last_tel,
                        "push_subs_count": push_map.get(uid, 0),
                        "events_count": ev_total,
                        "notified_count": ev_notified,
                        "route": merged.get("route") or {},
                        "rules": merged.get("rules") or [],
                        "channels": {
                            "web_push_enabled": bool(ch.get("web_push_enabled")),
                            "ntfy_enabled": bool(ch.get("ntfy_enabled")),
                            "ntfy_topic": ch.get("ntfy_topic") or "",
                            "webhook_enabled": bool(ch.get("webhook_enabled")),
                            "has_webhook_url": bool(ch.get("webhook_url")),
                        },
                        "location_state": merged.get("location_state") or {},
                    }
                )

            return {"users": profiles, "total": total, "limit": limit, "offset": offset}
