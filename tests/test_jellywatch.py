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


def test_import_from_jellyfin_databases(tmp_path: Path):
    import sqlite3
    from app.import_jellyfin import import_from_jellyfin_databases

    jf_dir = tmp_path / "jfdata"
    jf_dir.mkdir()

    # Build minimal synthetic jellyfin.db
    jf_conn = sqlite3.connect(str(jf_dir / "jellyfin.db"))
    jf_conn.executescript(
        """
        CREATE TABLE Users (Id TEXT, Username TEXT);
        CREATE TABLE ActivityLogs (
            Id INTEGER, Name TEXT, Overview TEXT, ShortOverview TEXT,
            Type TEXT, UserId TEXT, DateCreated TEXT, LogSeverity INTEGER
        );
        INSERT INTO Users VALUES ('6B6921D4-E9FE-423C-B2B8-3CE7BA739F4A', 'alice');
        INSERT INTO ActivityLogs VALUES (
            101, 'alice s''est connecté depuis Chrome', NULL, 'Adresse IP : 198.51.100.14',
            'SessionStarted', '6B6921D4-E9FE-423C-B2B8-3CE7BA739F4A', '2026-12-27 20:00:00.000000', 2
        );
        """
    )
    jf_conn.close()

    # Build minimal synthetic playback_reporting.db
    pr_conn = sqlite3.connect(str(jf_dir / "playback_reporting.db"))
    pr_conn.executescript(
        """
        CREATE TABLE PlaybackActivity (
            DateCreated TEXT, UserId TEXT, ItemId TEXT, ItemType TEXT,
            ItemName TEXT, PlaybackMethod TEXT, ClientName TEXT, DeviceName TEXT, PlayDuration INTEGER
        );
        INSERT INTO PlaybackActivity VALUES (
            '2026-12-27 21:05:00.000000', '6b6921d4e9fe423cb2b83ce7ba739f4a', 'item-42',
            'Movie', 'Dune (2024)', 'DirectPlay', 'Chrome', 'MacBook', 1800
        );
        """
    )
    pr_conn.close()

    db = Database(tmp_path / "jellywatch.db")
    geo = GeoIPService(tmp_path / "geoip")
    res = import_from_jellyfin_databases(jf_dir, db=db, geoip=geo)
    assert res["users_loaded"] == 1
    assert res["activity_inserted"] == 1
    assert res["playback_inserted"] == 1

    playbacks = db.list_playback_history(username="alice")
    assert len(playbacks) == 1
    assert playbacks[0]["ip_address"] == "198.51.100.14"

    # Re-running is idempotent
    res2 = import_from_jellyfin_databases(jf_dir, db=db, geoip=geo)
    assert res2["activity_inserted"] == 0
    assert res2["playback_inserted"] == 0


def test_message_pulse_schedule_and_dispatcher():
    from app.messaging import MessageDispatcher, build_pulse_schedule

    assert build_pulse_schedule(0) == [0]
    assert build_pulse_schedule(3000) == [3000]
    assert build_pulse_schedule(5000) == [3500, 1500]
    assert build_pulse_schedule(10000) == [3500, 3500, 3000]
    assert build_pulse_schedule(20000) == [3500, 3500, 3500, 3500, 3500, 2500]
    assert build_pulse_schedule(45000) == [3500] * 12 + [3000]
    assert sum(build_pulse_schedule(20000)) == 20000
    assert sum(build_pulse_schedule(45000)) == 45000

    class FakeClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, int]] = []

        async def send_message(
            self,
            token: str,
            session_id: str,
            header: str,
            text: str,
            timeout_ms: int = 12000,
        ) -> None:
            self.calls.append((session_id, text, timeout_ms))

    async def _run() -> None:
        client = FakeClient()
        # Use fast 20ms pulse interval for unit testing
        dispatcher = MessageDispatcher(pulse_ms=20)
        pulses = await dispatcher.send(
            client=client,
            token="tok",
            session_id="sess-1",
            header="Admin",
            text="Hello 20s",
            timeout_ms=60,  # 3 pulses of 20ms
        )
        assert pulses == 3
        assert len(client.calls) == 1
        await asyncio.sleep(0.08)
        assert len(client.calls) == 3
        assert [c[2] for c in client.calls] == [20, 20, 20]

        # Sending a second message cancels the previous relay on the same session
        client.calls.clear()
        await dispatcher.send(
            client=client,
            token="tok",
            session_id="sess-1",
            header="Admin",
            text="First",
            timeout_ms=100,
        )
        await dispatcher.send(
            client=client,
            token="tok",
            session_id="sess-1",
            header="Admin",
            text="Second",
            timeout_ms=0,
        )
        await asyncio.sleep(0.06)
        assert [c[1] for c in client.calls] == ["First", "Second"]
        assert client.calls[-1][2] == 0
        await dispatcher.cancel_all()

    asyncio.run(_run())
