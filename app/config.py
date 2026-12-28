from __future__ import annotations

import os
import secrets
from pathlib import Path

APP_VERSION = "1.2.0"

DATA_DIR = Path(os.getenv("JELLYWATCH_DATA_DIR", "/data"))
GEOIP_DIR = DATA_DIR / "geoip"
DB_PATH = DATA_DIR / "jellywatch.db"
SECRET_FILE = DATA_DIR / ".session_secret"

DEFAULT_JELLYFIN_URL = os.getenv("JELLYFIN_URL", "http://jellyfin:8096").rstrip("/")
DEFAULT_POLL_SECONDS = max(3, int(os.getenv("JELLYWATCH_POLL_SECONDS", "5")))
DEFAULT_API_KEY = os.getenv("JELLYFIN_API_KEY", "").strip()
DEFAULT_PROXY_IPS = [
    ip.strip()
    for ip in os.getenv("JELLYWATCH_PROXY_IPS", "192.168.1.210,192.168.1.231").split(",")
    if ip.strip()
]


def ensure_data_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    GEOIP_DIR.mkdir(parents=True, exist_ok=True)


def get_session_secret() -> str:
    env_secret = os.getenv("JELLYWATCH_SECRET", "").strip()
    if env_secret:
        return env_secret
    ensure_data_dirs()
    if SECRET_FILE.exists():
        stored = SECRET_FILE.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    generated = secrets.token_hex(32)
    SECRET_FILE.write_text(generated, encoding="utf-8")
    try:
        os.chmod(SECRET_FILE, 0o600)
    except OSError:
        pass
    return generated
