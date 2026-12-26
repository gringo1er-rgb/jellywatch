from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

from .config import DEFAULT_API_KEY, DEFAULT_JELLYFIN_URL, DEFAULT_POLL_SECONDS, DEFAULT_PROXY_IPS
from .database import Database, utc_now_iso
from .geoip import GeoIPService, GeoLocation, haversine_km, normalize_ip
from .jellyfin import JellyfinClient

logger = logging.getLogger("jellywatch.collector")

IP_REGEX = re.compile(
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b|(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4}"
)


class SessionCollector:
    """Background 24/7 collector that polls Jellyfin sessions, archives history, and detects account sharing/hijacking."""

    def __init__(self, db: Database, geoip: GeoIPService) -> None:
        self.db = db
        self.geoip = geoip
        self.live_sessions: list[dict[str, Any]] = []
        self.last_poll_at: str | None = None
        self.last_error: str | None = None
        self.server_name: str | None = None
        self._users_by_id: dict[str, str] = {}
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    def get_jellyfin_url(self) -> str:
        return (self.db.get_setting("jellyfin_url") or DEFAULT_JELLYFIN_URL).rstrip("/")

    def get_collector_token(self) -> str | None:
        token = self.db.get_setting("collector_token") or DEFAULT_API_KEY
        return token.strip() if token and token.strip() else None

    def set_collector_token(self, token: str) -> None:
        if token.strip():
            self.db.set_setting("collector_token", token.strip())

    def get_proxy_ips(self) -> list[str]:
        stored = self.db.get_json_setting("proxy_ips", None)
        if isinstance(stored, list):
            return [str(x).strip() for x in stored if str(x).strip()]
        return list(DEFAULT_PROXY_IPS)

    def set_proxy_ips(self, ips: list[str]) -> list[str]:
        cleaned = list(dict.fromkeys(ip.strip() for ip in ips if ip.strip()))
        self.db.set_json_setting("proxy_ips", cleaned)
        return cleaned

    def get_poll_seconds(self) -> int:
        raw = self.db.get_setting("poll_seconds")
        if raw and raw.isdigit():
            return max(3, min(60, int(raw)))
        return DEFAULT_POLL_SECONDS

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="jellywatch-collector")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        cycle = 0
        while not self._stop_event.is_set():
            try:
                await self.poll_once(sync_activity=(cycle % 6 == 0))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Collector poll failed: %s", exc)
            cycle += 1
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.get_poll_seconds())
            except asyncio.TimeoutError:
                pass

    async def poll_once(self, token_override: str | None = None, sync_activity: bool = False) -> list[dict[str, Any]]:
        token = token_override or self.get_collector_token()
        if not token:
            self.live_sessions = []
            self.last_error = "En attente d'une connexion administrateur Jellyfin (ou clé API)."
            return []

        client = JellyfinClient(self.get_jellyfin_url())
        proxy_ips = self.get_proxy_ips()

        try:
            if not self.server_name or not self._users_by_id:
                try:
                    info = await client.get_system_info(token)
                    self.server_name = info.get("ServerName")
                except Exception:
                    pass
                try:
                    users = await client.get_users(token)
                    self._users_by_id = {u["Id"]: u["Name"] for u in users if "Id" in u and "Name" in u}
                except Exception:
                    pass

            raw_sessions = await client.get_sessions(token)
            enriched: list[dict[str, Any]] = []
            now_iso = utc_now_iso()

            for s in raw_sessions:
                # Filter out JellyWatch's own API polling session
                if (s.get("Client") or "").lower() == "jellywatch":
                    continue
                username = s.get("UserName") or ""
                if not username:
                    continue

                item = s.get("NowPlayingItem")
                play_state = s.get("PlayState") or {}
                transcode = s.get("TranscodingInfo") or {}
                ip_raw = s.get("RemoteEndPoint") or ""
                geo = self.geoip.lookup(ip_raw, proxy_ips)

                is_playing = item is not None
                progress_pct = None
                position_sec = None
                runtime_sec = None
                title = None
                series_name = None
                item_type = None
                item_id = None

                if is_playing:
                    item_id = item.get("Id") or ""
                    item_type = item.get("Type") or ""
                    series_name = item.get("SeriesName")
                    ep_name = item.get("Name") or "Média inconnu"
                    if series_name and item.get("ParentIndexNumber") is not None and item.get("IndexNumber") is not None:
                        title = f"{series_name} · S{item['ParentIndexNumber']:02d}E{item['IndexNumber']:02d} — {ep_name}"
                    elif series_name:
                        title = f"{series_name} — {ep_name}"
                    else:
                        year = item.get("ProductionYear")
                        title = f"{ep_name} ({year})" if year else ep_name

                    runtime_ticks = item.get("RunTimeTicks") or 0
                    pos_ticks = play_state.get("PositionTicks") or 0
                    if runtime_ticks > 0:
                        runtime_sec = int(runtime_ticks / 10_000_000)
                        position_sec = int(pos_ticks / 10_000_000)
                        progress_pct = round(min(100.0, max(0.0, (pos_ticks / runtime_ticks) * 100.0)), 1)

                play_method = play_state.get("PlayMethod") or ("Transcode" if transcode else ("DirectPlay" if is_playing else None))

                session_obj = {
                    "session_id": s.get("Id", ""),
                    "user_id": s.get("UserId", ""),
                    "username": username,
                    "client": s.get("Client") or "Client inconnu",
                    "app_version": s.get("ApplicationVersion") or "",
                    "device_name": s.get("DeviceName") or "Appareil",
                    "device_id": s.get("DeviceId") or "",
                    "last_activity": s.get("LastActivityDate") or now_iso,
                    "supports_remote_control": bool(s.get("SupportsRemoteControl", False)),
                    "is_playing": is_playing,
                    "is_paused": bool(play_state.get("IsPaused", False)),
                    "play_method": play_method,
                    "transcode_reasons": transcode.get("TranscodeReasons") or [],
                    "item_id": item_id,
                    "item_name": title,
                    "item_type": item_type,
                    "series_name": series_name,
                    "position_seconds": position_sec,
                    "runtime_seconds": runtime_sec,
                    "progress_percent": progress_pct,
                    "ip_address": geo.ip or ip_raw,
                    "geo": geo.to_dict(),
                    "risk_flags": [],
                }

                # Check proxy exposure
                if geo.is_proxy:
                    session_obj["risk_flags"].append("IP du reverse proxy détectée")
                    self.db.create_alert(
                        dedup_key=f"proxy:{geo.ip}:{now_iso[:13]}",
                        alert_type="proxy_ip_exposed",
                        severity="warning",
                        user_id=session_obj["user_id"],
                        username=username,
                        title=f"IP proxy détectée ({geo.ip})",
                        details=(
                            f"La session de {username} arrive avec l'IP proxy {geo.ip}. "
                            "Vérifiez KnownProxies dans Réglages et l'en-tête X-Forwarded-For du reverse proxy."
                        ),
                        ip_address=geo.ip,
                        location=geo.display_location,
                    )

                # Check new country anomaly before upserting current playback
                if geo.country_code and not geo.is_local and not geo.is_proxy:
                    known_countries = self.db.get_known_countries_for_user(username)
                    if known_countries and geo.country_code not in known_countries:
                        session_obj["risk_flags"].append(f"Nouveau pays : {geo.country_name or geo.country_code}")
                        self.db.create_alert(
                            dedup_key=f"new_country:{username}:{geo.country_code}:{now_iso[:10]}",
                            alert_type="new_country",
                            severity="warning",
                            user_id=session_obj["user_id"],
                            username=username,
                            title=f"Nouveau pays pour {username} ({geo.country_name or geo.country_code})",
                            details=(
                                f"Connexion inhabituelle depuis {geo.display_location} ({geo.ip}, {geo.isp or 'FAI inconnu'}). "
                                f"Pays habituels : {', '.join(sorted(known_countries))}."
                            ),
                            ip_address=geo.ip,
                            location=geo.display_location,
                        )

                # Archive playback sessions into SQLite
                if is_playing and item_id:
                    session_key = f"{s.get('Id', '')}:{item_id}:{now_iso[:10]}"
                    self.db.upsert_playback(
                        {
                            "session_key": session_key,
                            "session_id": s.get("Id", ""),
                            "user_id": session_obj["user_id"],
                            "username": username,
                            "item_id": item_id,
                            "item_name": title or "Média",
                            "item_type": item_type,
                            "series_name": series_name,
                            "client": session_obj["client"],
                            "device_name": session_obj["device_name"],
                            "device_id": session_obj["device_id"],
                            "play_method": play_method,
                            "ip_address": session_obj["ip_address"],
                            "is_local": geo.is_local,
                            "is_proxy": geo.is_proxy,
                            "country_code": geo.country_code,
                            "country_name": geo.country_name,
                            "region": geo.region,
                            "city": geo.city,
                            "latitude": geo.latitude,
                            "longitude": geo.longitude,
                            "isp": geo.isp,
                            "asn": geo.asn,
                            "last_seen_at": now_iso,
                        }
                    )

                enriched.append(session_obj)

            # Detect simultaneous streaming from distant locations (account sharing / hijacking)
            self._detect_simultaneous_anomalies(enriched, now_iso)

            # Sort: playing first, then most recent activity
            enriched.sort(key=lambda x: (not x["is_playing"], x["username"].lower()))
            self.live_sessions = enriched
            self.last_poll_at = now_iso
            self.last_error = None

            if sync_activity:
                await self._sync_activity_log(client, token, proxy_ips)

            return enriched
        except Exception as exc:
            self.last_error = str(exc)
            raise

    def _detect_simultaneous_anomalies(self, sessions: list[dict[str, Any]], now_iso: str) -> None:
        by_user: dict[str, list[dict[str, Any]]] = {}
        for s in sessions:
            if not s["is_playing"]:
                continue
            geo = s["geo"]
            if geo.get("is_local") or geo.get("is_proxy") or not s["ip_address"]:
                continue
            by_user.setdefault(s["username"], []).append(s)

        for username, user_sessions in by_user.items():
            if len(user_sessions) < 2:
                continue
            for i in range(len(user_sessions)):
                for j in range(i + 1, len(user_sessions)):
                    a, b = user_sessions[i], user_sessions[j]
                    if a["ip_address"] == b["ip_address"]:
                        continue
                    ga, gb = a["geo"], b["geo"]
                    dist_km: float | None = None
                    if (
                        ga.get("latitude") is not None
                        and ga.get("longitude") is not None
                        and gb.get("latitude") is not None
                        and gb.get("longitude") is not None
                    ):
                        dist_km = haversine_km(ga["latitude"], ga["longitude"], gb["latitude"], gb["longitude"])

                    different_country = (
                        ga.get("country_code")
                        and gb.get("country_code")
                        and ga["country_code"] != gb["country_code"]
                    )
                    if different_country or (dist_km is not None and dist_km >= 80.0):
                        msg = (
                            f"Lecture simultanée distante ({int(dist_km)} km)"
                            if dist_km is not None
                            else "Lecture simultanée depuis 2 pays"
                        )
                        if msg not in a["risk_flags"]:
                            a["risk_flags"].append(msg)
                        if msg not in b["risk_flags"]:
                            b["risk_flags"].append(msg)

                        pair_key = "|".join(sorted([a["ip_address"], b["ip_address"]]))
                        self.db.create_alert(
                            dedup_key=f"simul:{username}:{pair_key}:{now_iso[:13]}",
                            alert_type="simultaneous_distant",
                            severity="critical",
                            user_id=a["user_id"],
                            username=username,
                            title=f"Suspicion d'usurpation : {username} actif à 2 endroits",
                            details=(
                                f"Lectures simultanées sur {ga['display_location']} ({a['ip_address']}) "
                                f"et {gb['display_location']} ({b['ip_address']})"
                                + (f" — distance ~{int(dist_km)} km." if dist_km is not None else ".")
                            ),
                            ip_address=f"{a['ip_address']} / {b['ip_address']}",
                            location=f"{ga['display_location']} ↔ {gb['display_location']}",
                        )

    async def _sync_activity_log(self, client: JellyfinClient, token: str, proxy_ips: list[str]) -> None:
        try:
            items = await client.get_activity_log(token, limit=150)
        except Exception as exc:
            logger.debug("Activity log sync skipped: %s", exc)
            return

        for entry in items:
            jf_id = entry.get("Id")
            event_type = entry.get("Type") or "Activity"
            name = entry.get("Name") or event_type
            overview = entry.get("ShortOverview") or entry.get("Overview") or ""
            user_id = entry.get("UserId")
            username = self._users_by_id.get(user_id or "", "")

            if not username:
                # Extract username from standard Jellyfin English/French log lines if missing
                for candidate in self._users_by_id.values():
                    if candidate and candidate.lower() in name.lower():
                        username = candidate
                        break

            # Extract IP from ShortOverview / Name if present
            raw_text = f"{name} {overview}"
            match = IP_REGEX.search(raw_text)
            ip_str = normalize_ip(match.group(0)) if match else ""
            geo: GeoLocation | None = self.geoip.lookup(ip_str, proxy_ips) if ip_str else None

            occurred_at = entry.get("Date") or utc_now_iso()
            severity = entry.get("Severity") or "Info"

            self.db.insert_activity_event(
                {
                    "jellyfin_id": jf_id,
                    "event_type": event_type,
                    "name": name,
                    "overview": overview,
                    "user_id": user_id,
                    "username": username or None,
                    "ip_address": geo.ip if geo else None,
                    "is_local": geo.is_local if geo else False,
                    "is_proxy": geo.is_proxy if geo else False,
                    "country_code": geo.country_code if geo else None,
                    "country_name": geo.country_name if geo else None,
                    "city": geo.city if geo else None,
                    "latitude": geo.latitude if geo else None,
                    "longitude": geo.longitude if geo else None,
                    "isp": geo.isp if geo else None,
                    "severity": severity,
                    "occurred_at": occurred_at,
                }
            )
