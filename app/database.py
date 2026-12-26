from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thread-safe SQLite store for playback history, activity audit logs, alerts, and settings."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS playback_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_key TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    item_name TEXT NOT NULL,
                    item_type TEXT,
                    series_name TEXT,
                    client TEXT,
                    device_name TEXT,
                    device_id TEXT,
                    play_method TEXT,
                    ip_address TEXT NOT NULL,
                    is_local INTEGER NOT NULL DEFAULT 0,
                    is_proxy INTEGER NOT NULL DEFAULT 0,
                    country_code TEXT,
                    country_name TEXT,
                    region TEXT,
                    city TEXT,
                    latitude REAL,
                    longitude REAL,
                    isp TEXT,
                    asn INTEGER,
                    started_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    duration_seconds INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_playback_user_time
                    ON playback_history(username, last_seen_at DESC);
                CREATE INDEX IF NOT EXISTS idx_playback_time
                    ON playback_history(last_seen_at DESC);

                CREATE TABLE IF NOT EXISTS activity_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    jellyfin_id INTEGER UNIQUE,
                    event_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    overview TEXT,
                    user_id TEXT,
                    username TEXT,
                    ip_address TEXT,
                    is_local INTEGER NOT NULL DEFAULT 0,
                    is_proxy INTEGER NOT NULL DEFAULT 0,
                    country_code TEXT,
                    country_name TEXT,
                    city TEXT,
                    latitude REAL,
                    longitude REAL,
                    isp TEXT,
                    severity TEXT NOT NULL DEFAULT 'Info',
                    occurred_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_activity_time
                    ON activity_events(occurred_at DESC);
                CREATE INDEX IF NOT EXISTS idx_activity_user
                    ON activity_events(username, occurred_at DESC);

                CREATE TABLE IF NOT EXISTS security_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT NOT NULL UNIQUE,
                    alert_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    user_id TEXT,
                    username TEXT,
                    title TEXT NOT NULL,
                    details TEXT NOT NULL,
                    ip_address TEXT,
                    location TEXT,
                    created_at TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_alerts_time
                    ON security_alerts(created_at DESC);
                """
            )

    # --- Settings ---
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_json_setting(self, key: str, default: Any) -> Any:
        raw = self.get_setting(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def set_json_setting(self, key: str, value: Any) -> None:
        self.set_setting(key, json.dumps(value))

    # --- Playback History ---
    def upsert_playback(self, entry: dict[str, Any]) -> None:
        now = entry.get("last_seen_at") or utc_now_iso()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT started_at FROM playback_history WHERE session_key = ?",
                (entry["session_key"],),
            ).fetchone()
            if existing:
                started_at = existing["started_at"]
                try:
                    dt_start = datetime.fromisoformat(started_at)
                    dt_now = datetime.fromisoformat(now)
                    duration = max(0, int((dt_now - dt_start).total_seconds()))
                except ValueError:
                    duration = entry.get("duration_seconds", 0)
                conn.execute(
                    """
                    UPDATE playback_history
                    SET last_seen_at = ?, duration_seconds = ?, play_method = ?,
                        ip_address = ?, is_local = ?, is_proxy = ?,
                        country_code = COALESCE(?, country_code),
                        country_name = COALESCE(?, country_name),
                        region = COALESCE(?, region),
                        city = COALESCE(?, city),
                        latitude = COALESCE(?, latitude),
                        longitude = COALESCE(?, longitude),
                        isp = COALESCE(?, isp),
                        asn = COALESCE(?, asn)
                    WHERE session_key = ?
                    """,
                    (
                        now,
                        duration,
                        entry.get("play_method"),
                        entry["ip_address"],
                        int(bool(entry.get("is_local"))),
                        int(bool(entry.get("is_proxy"))),
                        entry.get("country_code"),
                        entry.get("country_name"),
                        entry.get("region"),
                        entry.get("city"),
                        entry.get("latitude"),
                        entry.get("longitude"),
                        entry.get("isp"),
                        entry.get("asn"),
                        entry["session_key"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO playback_history (
                        session_key, session_id, user_id, username, item_id, item_name,
                        item_type, series_name, client, device_name, device_id, play_method,
                        ip_address, is_local, is_proxy, country_code, country_name, region,
                        city, latitude, longitude, isp, asn, started_at, last_seen_at, duration_seconds
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        entry["session_key"],
                        entry["session_id"],
                        entry["user_id"],
                        entry["username"],
                        entry["item_id"],
                        entry["item_name"],
                        entry.get("item_type"),
                        entry.get("series_name"),
                        entry.get("client"),
                        entry.get("device_name"),
                        entry.get("device_id"),
                        entry.get("play_method"),
                        entry["ip_address"],
                        int(bool(entry.get("is_local"))),
                        int(bool(entry.get("is_proxy"))),
                        entry.get("country_code"),
                        entry.get("country_name"),
                        entry.get("region"),
                        entry.get("city"),
                        entry.get("latitude"),
                        entry.get("longitude"),
                        entry.get("isp"),
                        entry.get("asn"),
                        now,
                        now,
                    ),
                )

    def get_known_countries_for_user(self, username: str) -> set[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT country_code FROM playback_history
                WHERE username = ? AND country_code IS NOT NULL AND country_code != ''
                UNION
                SELECT DISTINCT country_code FROM activity_events
                WHERE username = ? AND country_code IS NOT NULL AND country_code != ''
                """,
                (username, username),
            ).fetchall()
            return {r["country_code"] for r in rows if r["country_code"]}

    def list_playback_history(
        self,
        username: str | None = None,
        search: str | None = None,
        limit: int = 150,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM playback_history WHERE 1=1"
        params: list[Any] = []
        if username:
            query += " AND username = ?"
            params.append(username)
        if search:
            like = f"%{search}%"
            query += " AND (username LIKE ? OR item_name LIKE ? OR ip_address LIKE ? OR city LIKE ? OR country_name LIKE ? OR device_name LIKE ?)"
            params.extend([like, like, like, like, like, like])
        query += " ORDER BY last_seen_at DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._connect() as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]

    # --- Activity Events ---
    def insert_activity_event(self, event: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO activity_events (
                    jellyfin_id, event_type, name, overview, user_id, username,
                    ip_address, is_local, is_proxy, country_code, country_name,
                    city, latitude, longitude, isp, severity, occurred_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.get("jellyfin_id"),
                    event["event_type"],
                    event["name"],
                    event.get("overview"),
                    event.get("user_id"),
                    event.get("username"),
                    event.get("ip_address"),
                    int(bool(event.get("is_local"))),
                    int(bool(event.get("is_proxy"))),
                    event.get("country_code"),
                    event.get("country_name"),
                    event.get("city"),
                    event.get("latitude"),
                    event.get("longitude"),
                    event.get("isp"),
                    event.get("severity", "Info"),
                    event["occurred_at"],
                ),
            )
            return cur.rowcount > 0

    def list_activity_events(
        self,
        username: str | None = None,
        only_failures: bool = False,
        search: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM activity_events WHERE 1=1"
        params: list[Any] = []
        if username:
            query += " AND username = ?"
            params.append(username)
        if only_failures:
            query += " AND (LOWER(event_type) LIKE '%fail%' OR LOWER(name) LIKE '%fail%' OR LOWER(name) LIKE '%échec%')"
        if search:
            like = f"%{search}%"
            query += " AND (username LIKE ? OR name LIKE ? OR overview LIKE ? OR ip_address LIKE ? OR city LIKE ?)"
            params.extend([like, like, like, like, like])
        query += " ORDER BY occurred_at DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._connect() as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]

    # --- Security Alerts ---
    def create_alert(
        self,
        dedup_key: str,
        alert_type: str,
        severity: str,
        title: str,
        details: str,
        user_id: str | None = None,
        username: str | None = None,
        ip_address: str | None = None,
        location: str | None = None,
    ) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO security_alerts (
                    dedup_key, alert_type, severity, user_id, username,
                    title, details, ip_address, location, created_at, acknowledged
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    dedup_key,
                    alert_type,
                    severity,
                    user_id,
                    username,
                    title,
                    details,
                    ip_address,
                    location,
                    utc_now_iso(),
                ),
            )
            return cur.rowcount > 0

    def list_alerts(self, include_acknowledged: bool = True, limit: int = 100) -> list[dict[str, Any]]:
        query = "SELECT * FROM security_alerts"
        if not include_acknowledged:
            query += " WHERE acknowledged = 0"
        query += " ORDER BY created_at DESC LIMIT ?"
        with self._lock, self._connect() as conn:
            return [dict(row) for row in conn.execute(query, (limit,)).fetchall()]

    def acknowledge_alert(self, alert_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE security_alerts SET acknowledged = 1 WHERE id = ?", (alert_id,))

    def list_distinct_users(self) -> list[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT username FROM playback_history WHERE username IS NOT NULL AND username != ''
                UNION
                SELECT DISTINCT username FROM activity_events WHERE username IS NOT NULL AND username != ''
                ORDER BY username COLLATE NOCASE
                """
            ).fetchall()
            return [r["username"] for r in rows]

    def get_map_points(self, username: str | None = None, limit: int = 150) -> list[dict[str, Any]]:
        query = """
            SELECT username, ip_address, city, region, country_name, country_code,
                   latitude, longitude, isp, MAX(last_seen_at) AS last_seen, COUNT(*) AS sessions_count
            FROM playback_history
            WHERE latitude IS NOT NULL AND longitude IS NOT NULL
        """
        params: list[Any] = []
        if username:
            query += " AND username = ?"
            params.append(username)
        query += " GROUP BY username, ip_address ORDER BY last_seen DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._connect() as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]

    def get_summary_stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            total_playbacks = conn.execute("SELECT COUNT(*) FROM playback_history").fetchone()[0]
            unique_users = conn.execute("SELECT COUNT(DISTINCT username) FROM playback_history").fetchone()[0]
            unique_ips = conn.execute("SELECT COUNT(DISTINCT ip_address) FROM playback_history WHERE is_local = 0").fetchone()[0]
            unacked_alerts = conn.execute("SELECT COUNT(*) FROM security_alerts WHERE acknowledged = 0").fetchone()[0]
            return {
                "total_playbacks": total_playbacks,
                "unique_users": unique_users,
                "unique_public_ips": unique_ips,
                "open_alerts": unacked_alerts,
            }
