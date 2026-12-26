import asyncio
from pathlib import Path
import pytest

from app.collector import SessionCollector
from app.database import Database
from app.geoip import GeoIPService, haversine_km, is_private_ip, normalize_ip
from app.jellyfin import JellyfinClient


def test_revoke_device_protects_self():
    client = JellyfinClient("http://jellyfin:8096")
    with pytest.raises(ValueError):
        asyncio.run(client.revoke_device("token", "jellywatch-admin-monitor"))
    with pytest.raises(ValueError):
        asyncio.run(client.revoke_device("token", ""))


def test_ip_normalization_and_classification(tmp_path: Path):
    assert normalize_ip("::ffff:192.168.1.210") == "192.168.1.210"
    assert normalize_ip("82.64.10.5:54321") == "82.64.10.5"
    assert normalize_ip("82.64.10.5, 192.168.1.210", proxy_ips=["192.168.1.210"]) == "82.64.10.5"
    assert is_private_ip("192.168.1.220") is True
    assert is_private_ip("82.64.10.5") is False

    geo = GeoIPService(tmp_path / "geoip")
    proxy_loc = geo.lookup("192.168.1.210", proxy_ips=["192.168.1.210"])
    assert proxy_loc.is_proxy is True
    assert "Proxy" in proxy_loc.display_location

    lan_loc = geo.lookup("192.168.1.50", proxy_ips=["192.168.1.210"])
    assert lan_loc.is_local is True
    assert lan_loc.is_proxy is False
    assert "LAN" in lan_loc.display_location


def test_haversine_paris_to_marseille():
    dist = haversine_km(48.8566, 2.3522, 43.2965, 5.3698)
    assert 640 < dist < 680


def test_database_playback_and_simultaneous_alert(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    geo = GeoIPService(tmp_path / "geoip")
    collector = SessionCollector(db=db, geoip=geo)

    db.upsert_playback(
        {
            "session_key": "s1:item1:2026-12-26",
            "session_id": "s1",
            "user_id": "u1",
            "username": "alice",
            "item_id": "item1",
            "item_name": "Inception (2010)",
            "ip_address": "82.64.10.5",
            "country_code": "FR",
            "country_name": "France",
            "city": "Paris",
            "latitude": 48.8566,
            "longitude": 2.3522,
        }
    )
    rows = db.list_playback_history(username="alice")
    assert len(rows) == 1
    assert rows[0]["item_name"] == "Inception (2010)"
    assert db.get_known_countries_for_user("alice") == {"FR"}

    # Simulate simultaneous playback from Paris and Madrid -> should trigger critical alert
    sessions = [
        {
            "user_id": "u1",
            "username": "alice",
            "is_playing": True,
            "ip_address": "82.64.10.5",
            "risk_flags": [],
            "geo": {
                "is_local": False,
                "is_proxy": False,
                "country_code": "FR",
                "display_location": "Paris, France",
                "latitude": 48.8566,
                "longitude": 2.3522,
            },
        },
        {
            "user_id": "u1",
            "username": "alice",
            "is_playing": True,
            "ip_address": "88.12.34.56",
            "risk_flags": [],
            "geo": {
                "is_local": False,
                "is_proxy": False,
                "country_code": "ES",
                "display_location": "Madrid, Espagne",
                "latitude": 40.4168,
                "longitude": -3.7038,
            },
        },
    ]
    collector._detect_simultaneous_anomalies(sessions, "2026-12-26T20:00:00+00:00")
    alerts = db.list_alerts(include_acknowledged=False)
    assert len(alerts) == 1
    assert alerts[0]["severity"] == "critical"
    assert len(sessions[0]["risk_flags"]) == 1
