"""Read-only backfill tool importing historical Jellyfin activity & playback logs into JellyWatch.

Usage (inside Docker container):
    docker run --rm \
      -v /path/to/jellyfin/data/data:/jfdata:ro \
      -v /path/to/jellywatch/data:/data \
      ghcr.io/gringo1er-rgb/jellywatch:latest \
      python -m app.import_jellyfin --jellyfin-data /jfdata
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .collector import IP_REGEX
from .config import DB_PATH, DEFAULT_PROXY_IPS, GEOIP_DIR
from .database import Database
from .geoip import GeoIPService, normalize_ip

SEVERITY_MAP = {
    0: "Trace",
    1: "Debug",
    2: "Information",
    3: "Warning",
    4: "Error",
    5: "Critical",
}


def norm_uid(uid: str | None) -> str:
    return (uid or "").replace("-", "").lower().strip()


def parse_dt_utc(raw: str | None, local_tz: ZoneInfo | None = None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    s = str(raw).strip().replace("T", " ").rstrip("Z")
    if "." in s:
        base, frac = s.split(".", 1)
        frac = re.sub(r"[^0-9].*$", "", frac)[:6].ljust(6, "0")
        s = f"{base}.{frac}"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    if dt.tzinfo is None:
        if local_tz is not None:
            return dt.replace(tzinfo=local_tz).astimezone(timezone.utc)
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def import_from_jellyfin_databases(
    jellyfin_data_dir: Path,
    db: Database,
    geoip: GeoIPService,
    tz_name: str = "Europe/Paris",
) -> dict[str, Any]:
    """Reads jellyfin.db and optional playback_reporting.db in read-only mode and backfills JellyWatch."""
    jf_db_path = jellyfin_data_dir / "jellyfin.db"
    if not jf_db_path.exists():
        raise FileNotFoundError(f"Base Jellyfin introuvable : {jf_db_path}")

    local_tz = ZoneInfo(tz_name)
    proxy_ips = db.get_json_setting("proxy_ips", DEFAULT_PROXY_IPS)

    geo_cache: dict[str, Any] = {}

    def lookup_cached(ip: str):
        if not ip:
            return None
        if ip not in geo_cache:
            geo_cache[ip] = geoip.lookup(ip, proxy_ips)
        return geo_cache[ip]

    jf = sqlite3.connect(f"file:{jf_db_path}?mode=ro", uri=True, timeout=15)
    jf.row_factory = sqlite3.Row

    users_by_id: dict[str, str] = {}
    for row in jf.execute("SELECT Id, Username FROM Users"):
        users_by_id[norm_uid(row["Id"])] = row["Username"]

    login_ips_by_user: dict[str, list[tuple[datetime, str, str]]] = {}
    act_rows = jf.execute(
        "SELECT Id, Name, Overview, ShortOverview, Type, UserId, DateCreated, LogSeverity "
        "FROM ActivityLogs ORDER BY DateCreated ASC"
    ).fetchall()

    act_batch = []
    for r in act_rows:
        uid = norm_uid(r["UserId"])
        username = users_by_id.get(uid)
        name = r["Name"] or r["Type"] or "Activity"
        overview = r["ShortOverview"] or r["Overview"] or ""
        if not username:
            for cand in users_by_id.values():
                if cand and cand.lower() in name.lower():
                    username = cand
                    break

        m = IP_REGEX.search(f"{name} {overview}")
        ip_str = normalize_ip(m.group(0)) if m else ""
        geo = lookup_cached(ip_str) if ip_str else None
        dt_utc = parse_dt_utc(r["DateCreated"], local_tz=None)
        sev = SEVERITY_MAP.get(r["LogSeverity"], str(r["LogSeverity"] or "Info"))

        if ip_str and uid:
            login_ips_by_user.setdefault(uid, []).append((dt_utc, name.lower(), ip_str))

        act_batch.append(
            (
                r["Id"],
                r["Type"] or "Activity",
                name,
                overview,
                uid or None,
                username,
                geo.ip if geo else None,
                int(bool(geo.is_local)) if geo else 0,
                int(bool(geo.is_proxy)) if geo else 0,
                geo.country_code if geo else None,
                geo.country_name if geo else None,
                geo.city if geo else None,
                geo.latitude if geo else None,
                geo.longitude if geo else None,
                geo.isp if geo else None,
                sev,
                dt_utc.isoformat(),
            )
        )

    with db._lock, db._connect() as conn:
        before_act = conn.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0]
        conn.executemany(
            """
            INSERT OR IGNORE INTO activity_events (
                jellyfin_id, event_type, name, overview, user_id, username,
                ip_address, is_local, is_proxy, country_code, country_name,
                city, latitude, longitude, isp, severity, occurred_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            act_batch,
        )
        after_act = conn.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0]
    jf.close()

    # Optional Playback Reporting plugin DB
    pr_path = jellyfin_data_dir / "playback_reporting.db"
    pb_inserted = 0
    pb_total = 0
    pb_geolocated = 0
    if pr_path.exists():
        pr = sqlite3.connect(f"file:{pr_path}?mode=ro", uri=True, timeout=15)
        pr.row_factory = sqlite3.Row
        pr_rows = pr.execute(
            "SELECT DateCreated, UserId, ItemId, ItemType, ItemName, PlaybackMethod, "
            "ClientName, DeviceName, PlayDuration FROM PlaybackActivity ORDER BY DateCreated ASC"
        ).fetchall()

        with db._lock, db._connect() as conn:
            existing_live = {
                (r[0], r[1], r[2][:13])
                for r in conn.execute(
                    "SELECT user_id, item_id, started_at FROM playback_history WHERE session_key NOT LIKE 'pr:%'"
                ).fetchall()
            }

        def find_correlated_ip(uid: str, dt_utc: datetime, client_name: str, device_name: str) -> str:
            events = login_ips_by_user.get(uid)
            if not events:
                return ""
            c_low = (client_name or "").lower()
            d_low = (device_name or "").lower()
            best_exact = ""
            best_exact_gap = timedelta(days=7)
            best_any = ""
            best_any_gap = timedelta(days=3)
            for ev_dt, ev_name, ev_ip in events:
                gap = dt_utc - ev_dt
                if gap < timedelta(minutes=-5):
                    break
                abs_gap = abs(gap)
                if ((c_low and c_low in ev_name) or (d_low and d_low in ev_name)) and abs_gap < best_exact_gap:
                    best_exact_gap = abs_gap
                    best_exact = ev_ip
                if abs_gap < best_any_gap:
                    best_any_gap = abs_gap
                    best_any = ev_ip
            return best_exact or best_any

        pb_batch = []
        for idx, r in enumerate(pr_rows):
            uid = norm_uid(r["UserId"])
            username = users_by_id.get(uid) or uid[:8] or "Inconnu"
            item_id = norm_uid(r["ItemId"]) or f"item-{idx}"
            dt_start = parse_dt_utc(r["DateCreated"], local_tz=local_tz)
            duration = max(0, int(r["PlayDuration"] or 0))
            dt_end = dt_start + timedelta(seconds=duration)

            if (uid, item_id, dt_start.isoformat()[:13]) in existing_live:
                continue

            client_name = r["ClientName"] or "Client"
            device_name = r["DeviceName"] or "Appareil"
            ip_str = find_correlated_ip(uid, dt_start, client_name, device_name)
            geo = lookup_cached(ip_str) if ip_str else None
            if geo and geo.latitude is not None:
                pb_geolocated += 1

            method_raw = r["PlaybackMethod"] or ""
            play_method = (
                "Transcode"
                if "transcode" in method_raw.lower()
                else ("DirectPlay" if "direct" in method_raw.lower() else method_raw)
            )
            item_name = r["ItemName"] or "Média"
            item_type = r["ItemType"] or ""
            series_name = item_name.split(" - ", 1)[0] if item_type == "Episode" and " - " in item_name else None

            session_key = f"pr:{uid}:{item_id}:{r['DateCreated']}"
            pb_batch.append(
                (
                    session_key,
                    f"pr-{idx}",
                    uid,
                    username,
                    item_id,
                    item_name,
                    item_type,
                    series_name,
                    client_name,
                    device_name,
                    "",
                    play_method,
                    geo.ip if geo else (ip_str or ""),
                    int(bool(geo.is_local)) if geo else 0,
                    int(bool(geo.is_proxy)) if geo else 0,
                    geo.country_code if geo else None,
                    geo.country_name if geo else None,
                    geo.region if geo else None,
                    geo.city if geo else None,
                    geo.latitude if geo else None,
                    geo.longitude if geo else None,
                    geo.isp if geo else None,
                    geo.asn if geo else None,
                    dt_start.isoformat(),
                    dt_end.isoformat(),
                    duration,
                )
            )

        with db._lock, db._connect() as conn:
            before_pb = conn.execute("SELECT COUNT(*) FROM playback_history").fetchone()[0]
            conn.executemany(
                """
                INSERT OR IGNORE INTO playback_history (
                    session_key, session_id, user_id, username, item_id, item_name,
                    item_type, series_name, client, device_name, device_id, play_method,
                    ip_address, is_local, is_proxy, country_code, country_name, region,
                    city, latitude, longitude, isp, asn, started_at, last_seen_at, duration_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                pb_batch,
            )
            pb_total = conn.execute("SELECT COUNT(*) FROM playback_history").fetchone()[0]
            pb_inserted = pb_total - before_pb
        pr.close()

    return {
        "users_loaded": len(users_by_id),
        "activity_inserted": after_act - before_act,
        "activity_total": after_act,
        "playback_inserted": pb_inserted,
        "playback_total": pb_total,
        "playback_geolocated": pb_geolocated,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Import Jellyfin history into JellyWatch SQLite database.")
    parser.add_argument(
        "--jellyfin-data",
        type=Path,
        required=True,
        help="Chemin du répertoire contenant jellyfin.db (et optionnellement playback_reporting.db).",
    )
    parser.add_argument("--tz", default="Europe/Paris", help="Fuseau horaire local de playback_reporting.db")
    args = parser.parse_args()

    db = Database(DB_PATH)
    geoip = GeoIPService(GEOIP_DIR)
    summary = import_from_jellyfin_databases(args.jellyfin_data, db=db, geoip=geoip, tz_name=args.tz)
    print(f"Import terminé : {summary}")


if __name__ == "__main__":
    main()
