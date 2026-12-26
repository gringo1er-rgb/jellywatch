from __future__ import annotations

import ipaddress
import math
import shutil
import tarfile
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import geoip2.database
import geoip2.errors
import httpx


@dataclass
class GeoLocation:
    ip: str
    is_local: bool = False
    is_proxy: bool = False
    country_code: str | None = None
    country_name: str | None = None
    region: str | None = None
    city: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    accuracy_radius_km: int | None = None
    asn: int | None = None
    isp: str | None = None
    source: str = "none"

    @property
    def display_location(self) -> str:
        if self.is_proxy:
            return "IP Proxy (vérifier KnownProxies)"
        if self.is_local:
            return "Réseau local (LAN)"
        parts = [p for p in [self.city, self.region, self.country_name] if p]
        if parts:
            return ", ".join(dict.fromkeys(parts))
        return "Localisation inconnue"

    def to_dict(self) -> dict:
        data = asdict(self)
        data["display_location"] = self.display_location
        return data


def normalize_ip(raw: str | None, proxy_ips: Iterable[str] = ()) -> str:
    if not raw:
        return ""
    proxy_set = {p.strip() for p in proxy_ips if p.strip()}

    # Handle comma-separated X-Forwarded-For chains if ever passed directly
    candidates = [part.strip() for part in raw.split(",") if part.strip()]
    cleaned_list: list[str] = []
    for item in candidates:
        ip = item.strip()
        if ip.startswith("[") and "]" in ip:
            ip = ip[1:ip.index("]")]
        elif ip.count(":") == 1 and "." in ip:
            # IPv4:port
            ip = ip.split(":", 1)[0]
        if ip.lower().startswith("::ffff:"):
            ip = ip[7:]
        cleaned_list.append(ip)

    # Prefer the first non-proxy IP in a chain, otherwise return the first IP
    for ip in cleaned_list:
        if ip not in proxy_set:
            return ip
    return cleaned_list[0] if cleaned_list else ""


def is_private_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        return (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
        )
    except ValueError:
        return False


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


class GeoIPService:
    """Local MaxMind GeoLite2 (.mmdb) resolver with hot reload and download support."""

    def __init__(self, geoip_dir: Path) -> None:
        self.geoip_dir = geoip_dir
        self.geoip_dir.mkdir(parents=True, exist_ok=True)
        self.city_path = self.geoip_dir / "GeoLite2-City.mmdb"
        self.asn_path = self.geoip_dir / "GeoLite2-ASN.mmdb"
        self._city_reader: geoip2.database.Reader | None = None
        self._asn_reader: geoip2.database.Reader | None = None
        self.reload()

    def reload(self) -> None:
        self._close_readers()
        if self.city_path.exists():
            try:
                self._city_reader = geoip2.database.Reader(str(self.city_path))
            except Exception:
                self._city_reader = None
        if self.asn_path.exists():
            try:
                self._asn_reader = geoip2.database.Reader(str(self.asn_path))
            except Exception:
                self._asn_reader = None

    def _close_readers(self) -> None:
        for reader in (self._city_reader, self._asn_reader):
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass
        self._city_reader = None
        self._asn_reader = None

    def status(self) -> dict:
        def file_info(path: Path, loaded: bool) -> dict:
            if not path.exists():
                return {"present": False, "loaded": False, "size_mb": 0.0, "updated_at": None}
            stat = path.stat()
            return {
                "present": True,
                "loaded": loaded,
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            }

        return {
            "city": file_info(self.city_path, self._city_reader is not None),
            "asn": file_info(self.asn_path, self._asn_reader is not None),
            "ready": self._city_reader is not None,
        }

    def lookup(self, raw_ip: str | None, proxy_ips: Iterable[str] = ()) -> GeoLocation:
        proxy_set = {p.strip() for p in proxy_ips if p.strip()}
        ip = normalize_ip(raw_ip, ())
        if not ip:
            return GeoLocation(ip="", source="empty")

        if ip in proxy_set:
            return GeoLocation(ip=ip, is_local=is_private_ip(ip), is_proxy=True, source="proxy")

        if is_private_ip(ip):
            return GeoLocation(ip=ip, is_local=True, is_proxy=False, source="lan")

        loc = GeoLocation(ip=ip, is_local=False, is_proxy=False, source="none")

        if self._city_reader is not None:
            try:
                resp = self._city_reader.city(ip)
                loc.country_code = resp.country.iso_code
                loc.country_name = resp.country.names.get("fr") or resp.country.name
                if resp.subdivisions:
                    loc.region = resp.subdivisions.most_specific.names.get("fr") or resp.subdivisions.most_specific.name
                loc.city = resp.city.names.get("fr") or resp.city.name
                loc.latitude = resp.location.latitude
                loc.longitude = resp.location.longitude
                loc.accuracy_radius_km = resp.location.accuracy_radius
                loc.source = "maxmind"
            except (geoip2.errors.AddressNotFoundError, ValueError):
                pass
            except Exception:
                pass

        if self._asn_reader is not None:
            try:
                asn_resp = self._asn_reader.asn(ip)
                loc.asn = asn_resp.autonomous_system_number
                loc.isp = asn_resp.autonomous_system_organization
                if loc.source == "none":
                    loc.source = "maxmind-asn"
            except (geoip2.errors.AddressNotFoundError, ValueError):
                pass
            except Exception:
                pass

        return loc

    def install_mmdb_bytes(self, kind: str, content: bytes) -> dict:
        target = self.city_path if kind == "city" else self.asn_path
        tmp_path = self.geoip_dir / f".tmp_{target.name}"
        tmp_path.write_bytes(content)
        try:
            # Validate before activating
            reader = geoip2.database.Reader(str(tmp_path))
            reader.close()
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            raise ValueError(f"Fichier .mmdb invalide : {exc}") from exc

        shutil.move(str(tmp_path), str(target))
        self.reload()
        return self.status()

    async def download_from_maxmind(self, account_id: str, license_key: str) -> dict:
        account_id = account_id.strip()
        license_key = license_key.strip()
        if not account_id or not license_key:
            raise ValueError("Account ID et License Key MaxMind requis.")

        editions = [
            ("GeoLite2-City", self.city_path),
            ("GeoLite2-ASN", self.asn_path),
        ]

        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            for edition, dest_path in editions:
                url = f"https://download.maxmind.com/geoip/databases/{edition}/download?suffix=tar.gz"
                resp = await client.get(url, auth=(account_id, license_key))
                if resp.status_code == 401:
                    raise ValueError("Identifiants MaxMind refusés (Account ID ou License Key invalide).")
                resp.raise_for_status()

                with tempfile.TemporaryDirectory() as tmpdir:
                    tar_path = Path(tmpdir) / f"{edition}.tar.gz"
                    tar_path.write_bytes(resp.content)
                    extracted_mmdb: Path | None = None
                    with tarfile.open(tar_path, "r:gz") as tf:
                        for member in tf.getmembers():
                            if member.isfile() and member.name.endswith(".mmdb"):
                                fobj = tf.extractfile(member)
                                if fobj is not None:
                                    out = Path(tmpdir) / dest_path.name
                                    out.write_bytes(fobj.read())
                                    extracted_mmdb = out
                                    break
                    if extracted_mmdb is None:
                        raise ValueError(f"Aucun fichier .mmdb trouvé dans l'archive {edition}.")
                    shutil.copy2(extracted_mmdb, dest_path)

        self.reload()
        return self.status()
