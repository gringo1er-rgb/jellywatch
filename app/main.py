from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field

from .collector import SessionCollector
from .config import APP_VERSION, DATA_DIR, DB_PATH, GEOIP_DIR, ensure_data_dirs, get_session_secret
from .database import Database, utc_now_iso
from .geoip import GeoIPService
from .jellyfin import JellyfinAuthError, JellyfinClient, JellyfinForbiddenError
from .messaging import MessageDispatcher

STATIC_DIR = Path(__file__).resolve().parent / "static"
COOKIE_NAME = "jellywatch_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days

ensure_data_dirs()
db = Database(DB_PATH)
geoip_service = GeoIPService(GEOIP_DIR)
collector = SessionCollector(db=db, geoip=geoip_service)
message_dispatcher = MessageDispatcher()
SESSION_SECRET = get_session_secret()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    collector.start()
    try:
        yield
    finally:
        await message_dispatcher.cancel_all()
        await collector.stop()


app = FastAPI(title="JellyWatch", version=APP_VERSION, lifespan=lifespan)


# --- Signed Cookie Auth ---
def _sign(data: str) -> str:
    return hmac.new(SESSION_SECRET.encode("utf-8"), data.encode("utf-8"), hashlib.sha256).hexdigest()


def create_session_cookie(user_id: str, username: str) -> str:
    payload = {
        "uid": user_id,
        "usr": username,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    sig = _sign(raw)
    return f"{raw}.{sig}"


def parse_session_cookie(cookie_value: str | None) -> dict[str, Any] | None:
    if not cookie_value or "." not in cookie_value:
        return None
    raw, sig = cookie_value.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(raw)):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def require_admin(request: Request) -> dict[str, Any]:
    session = parse_session_cookie(request.cookies.get(COOKIE_NAME))
    if not session:
        raise HTTPException(status_code=401, detail="Authentification administrateur requise.")
    return session


# --- Pydantic Schemas ---
class LoginRequest(BaseModel):
    username: str = Field(min_length=1)
    password: str = ""
    jellyfin_url: str | None = None


class SendMessageRequest(BaseModel):
    header: str = "Message Administrateur"
    text: str = Field(min_length=1, max_length=600)
    timeout_ms: int = Field(default=15000, ge=0, le=120000)


class PlaybackControlRequest(BaseModel):
    command: str = Field(pattern="^(Stop|Pause|Unpause)$")


class DisconnectSessionRequest(BaseModel):
    device_id: str = Field(min_length=1)
    username: str | None = None
    device_name: str | None = None
    is_playing: bool = False


class SettingsUpdateRequest(BaseModel):
    jellyfin_url: str | None = None
    poll_seconds: int | None = Field(default=None, ge=3, le=60)
    proxy_ips: list[str] | None = None
    apply_proxies_to_jellyfin: bool = False
    api_key: str | None = None


class MaxMindDownloadRequest(BaseModel):
    account_id: str = Field(min_length=1)
    license_key: str = Field(min_length=1)
    save_credentials: bool = True


# --- API Endpoints ---
@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": APP_VERSION,
        "geoip_ready": geoip_service.status()["ready"],
        "last_poll_at": collector.last_poll_at,
    }


@app.post("/api/auth/login")
async def login(body: LoginRequest, response: Response) -> dict[str, Any]:
    jf_url = (body.jellyfin_url or collector.get_jellyfin_url()).strip().rstrip("/")
    client = JellyfinClient(jf_url)
    try:
        auth = await client.authenticate_admin(body.username.strip(), body.password)
    except JellyfinAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except JellyfinForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Impossible de joindre Jellyfin ({jf_url}) : {exc}",
        ) from exc

    db.set_setting("jellyfin_url", jf_url)
    collector.set_collector_token(auth["token"])

    # Pull initial KnownProxies from Jellyfin if user hasn't customized proxy list yet
    try:
        if db.get_setting("proxy_ips") is None:
            net_cfg = await client.get_network_config(auth["token"])
            jf_proxies = net_cfg.get("KnownProxies") or []
            if isinstance(jf_proxies, list) and jf_proxies:
                collector.set_proxy_ips([str(p) for p in jf_proxies])
    except Exception:
        pass

    # Trigger an immediate poll & activity sync so dashboard is populated right away
    try:
        await collector.poll_once(token_override=auth["token"], sync_activity=True)
    except Exception:
        pass

    cookie_val = create_session_cookie(auth["user_id"], auth["username"])
    response.set_cookie(
        key=COOKIE_NAME,
        value=cookie_val,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
    )
    return {
        "authenticated": True,
        "username": auth["username"],
        "user_id": auth["user_id"],
        "server_name": collector.server_name,
        "jellyfin_url": jf_url,
        "version": APP_VERSION,
    }


@app.post("/api/auth/logout")
async def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(COOKIE_NAME)
    return {"authenticated": False}


@app.get("/api/auth/me")
async def auth_me(request: Request) -> dict[str, Any]:
    session = parse_session_cookie(request.cookies.get(COOKIE_NAME))
    if not session:
        return {
            "authenticated": False,
            "jellyfin_url": collector.get_jellyfin_url(),
            "version": APP_VERSION,
        }
    return {
        "authenticated": True,
        "username": session["usr"],
        "user_id": session["uid"],
        "server_name": collector.server_name,
        "jellyfin_url": collector.get_jellyfin_url(),
        "version": APP_VERSION,
        "geoip": geoip_service.status(),
    }


@app.get("/api/sessions")
async def get_sessions(refresh: bool = False, _admin: dict = Depends(require_admin)) -> dict[str, Any]:
    if refresh or collector.last_poll_at is None:
        try:
            await collector.poll_once(sync_activity=refresh)
        except Exception:
            pass
    return {
        "sessions": collector.live_sessions,
        "last_poll_at": collector.last_poll_at,
        "last_error": collector.last_error,
        "server_name": collector.server_name,
        "version": APP_VERSION,
        "geoip": geoip_service.status(),
        "stats": db.get_summary_stats(),
    }


@app.post("/api/sessions/{session_id}/message")
async def send_session_message(
    session_id: str,
    body: SendMessageRequest,
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    token = collector.get_collector_token()
    if not token:
        raise HTTPException(status_code=400, detail="Jeton Jellyfin indisponible. Reconnectez-vous.")
    client = JellyfinClient(collector.get_jellyfin_url())
    try:
        pulses = await message_dispatcher.send(
            client=client,
            token=token,
            session_id=session_id,
            header=body.header.strip(),
            text=body.text.strip(),
            timeout_ms=body.timeout_ms,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Échec d'envoi du message Jellyfin : {exc}") from exc
    return {"ok": True, "pulses": pulses}


@app.post("/api/sessions/{session_id}/control")
async def control_session_playback(
    session_id: str,
    body: PlaybackControlRequest,
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    token = collector.get_collector_token()
    if not token:
        raise HTTPException(status_code=400, detail="Jeton Jellyfin indisponible.")
    client = JellyfinClient(collector.get_jellyfin_url())
    try:
        await client.send_playstate_command(token=token, session_id=session_id, command=body.command)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Échec de commande {body.command} : {exc}") from exc
    return {"ok": True}


@app.post("/api/sessions/{session_id}/disconnect")
async def disconnect_session(
    session_id: str,
    body: DisconnectSessionRequest,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    token = collector.get_collector_token()
    if not token:
        raise HTTPException(status_code=400, detail="Jeton Jellyfin indisponible.")
    client = JellyfinClient(collector.get_jellyfin_url())
    message_dispatcher.cancel(session_id)

    # 1. Stop active playback immediately if currently streaming
    if body.is_playing:
        try:
            await client.send_playstate_command(token=token, session_id=session_id, command="Stop")
        except Exception:
            pass

    # 2. Revoke the device token on Jellyfin (forces immediate logout)
    try:
        await client.revoke_device(token=token, device_id=body.device_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Impossible de déconnecter cet appareil : {exc}") from exc

    # 3. Record audit trail locally
    target_user = body.username or "Utilisateur"
    target_dev = body.device_name or body.device_id
    db.insert_activity_event(
        {
            "jellyfin_id": None,
            "event_type": "SessionRevoked",
            "name": f"Déconnexion forcée de {target_user} ({target_dev})",
            "overview": f"Session révoquée par l'administrateur {admin.get('usr', 'admin')}",
            "username": body.username,
            "severity": "Warning",
            "occurred_at": utc_now_iso(),
        }
    )

    try:
        await collector.poll_once(sync_activity=False)
    except Exception:
        pass
    return {"ok": True}


@app.get("/api/history/playbacks")
async def get_playback_history(
    username: str | None = None,
    search: str | None = None,
    limit: int = 150,
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    return {
        "items": db.list_playback_history(
            username=username or None,
            search=search or None,
            limit=max(1, min(500, limit)),
        )
    }


@app.get("/api/history/activity")
async def get_activity_history(
    username: str | None = None,
    only_failures: bool = False,
    search: str | None = None,
    limit: int = 200,
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    return {
        "items": db.list_activity_events(
            username=username or None,
            only_failures=only_failures,
            search=search or None,
            limit=max(1, min(500, limit)),
        )
    }


@app.get("/api/history/map")
async def get_map_data(
    username: str | None = None,
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    live_points = []
    for s in collector.live_sessions:
        if username and s["username"] != username:
            continue
        g = s["geo"]
        if g.get("latitude") is not None and g.get("longitude") is not None:
            live_points.append(
                {
                    "username": s["username"],
                    "ip_address": s["ip_address"],
                    "item_name": s["item_name"] or "Connecté (inactif)",
                    "device_name": s["device_name"],
                    "client": s["client"],
                    "is_playing": s["is_playing"],
                    "display_location": g["display_location"],
                    "isp": g.get("isp"),
                    "latitude": g["latitude"],
                    "longitude": g["longitude"],
                    "risk_flags": s["risk_flags"],
                }
            )
    history_points = db.get_map_points(username=username or None)
    return {"live": live_points, "history": history_points}


@app.get("/api/users")
async def get_users(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    users = set(db.list_distinct_users())
    for s in collector.live_sessions:
        if s.get("username"):
            users.add(s["username"])
    return {"users": sorted(users, key=str.lower)}


@app.get("/api/alerts")
async def get_alerts(include_acknowledged: bool = True, _admin: dict = Depends(require_admin)) -> dict[str, Any]:
    return {"alerts": db.list_alerts(include_acknowledged=include_acknowledged)}


@app.post("/api/alerts/{alert_id}/ack")
async def acknowledge_alert(alert_id: int, _admin: dict = Depends(require_admin)) -> dict[str, Any]:
    db.acknowledge_alert(alert_id)
    return {"ok": True}


@app.get("/api/settings")
async def get_settings(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    token = collector.get_collector_token()
    jellyfin_known_proxies: list[str] | None = None
    jellyfin_network_error: str | None = None

    if token:
        try:
            cfg = await JellyfinClient(collector.get_jellyfin_url()).get_network_config(token)
            raw_proxies = cfg.get("KnownProxies") or []
            jellyfin_known_proxies = [str(x) for x in raw_proxies if str(x).strip()]
        except Exception as exc:
            jellyfin_network_error = str(exc)

    return {
        "jellyfin_url": collector.get_jellyfin_url(),
        "poll_seconds": collector.get_poll_seconds(),
        "proxy_ips": collector.get_proxy_ips(),
        "jellyfin_known_proxies": jellyfin_known_proxies,
        "jellyfin_network_error": jellyfin_network_error,
        "has_collector_token": bool(token),
        "maxmind_account_id": db.get_setting("maxmind_account_id") or "",
        "has_maxmind_key": bool(db.get_setting("maxmind_license_key")),
        "geoip": geoip_service.status(),
    }


@app.post("/api/settings")
async def update_settings(
    body: SettingsUpdateRequest,
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    if body.jellyfin_url is not None and body.jellyfin_url.strip():
        db.set_setting("jellyfin_url", body.jellyfin_url.strip().rstrip("/"))

    if body.poll_seconds is not None:
        db.set_setting("poll_seconds", str(body.poll_seconds))

    if body.api_key is not None and body.api_key.strip():
        collector.set_collector_token(body.api_key.strip())

    jellyfin_sync_message: str | None = None
    if body.proxy_ips is not None:
        cleaned = collector.set_proxy_ips(body.proxy_ips)
        if body.apply_proxies_to_jellyfin:
            token = collector.get_collector_token()
            if not token:
                raise HTTPException(status_code=400, detail="Jeton Jellyfin requis pour mettre à jour KnownProxies.")
            try:
                await JellyfinClient(collector.get_jellyfin_url()).update_known_proxies(token, cleaned)
                jellyfin_sync_message = "KnownProxies mis à jour dans Jellyfin (un redémarrage de Jellyfin peut être nécessaire selon la version)."
            except Exception as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Proxy enregistré dans JellyWatch, mais échec d'application dans Jellyfin : {exc}",
                ) from exc

    return {
        "ok": True,
        "message": jellyfin_sync_message or "Paramètres enregistrés.",
        "proxy_ips": collector.get_proxy_ips(),
    }


@app.post("/api/geoip/download")
async def download_maxmind(
    body: MaxMindDownloadRequest,
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    if body.save_credentials:
        db.set_setting("maxmind_account_id", body.account_id.strip())
        db.set_setting("maxmind_license_key", body.license_key.strip())
    try:
        status = await geoip_service.download_from_maxmind(body.account_id, body.license_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Erreur de téléchargement MaxMind : {exc}") from exc

    # Re-poll sessions immediately so map populates with fresh MaxMind data
    try:
        await collector.poll_once(sync_activity=False)
    except Exception:
        pass
    return {"ok": True, "geoip": status}


@app.post("/api/geoip/upload/{kind}")
async def upload_maxmind(
    kind: str,
    file: UploadFile = File(...),
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    if kind not in ("city", "asn"):
        raise HTTPException(status_code=400, detail="Type invalide (attendu : city ou asn).")
    content = await file.read()
    if len(content) < 1024:
        raise HTTPException(status_code=400, detail="Fichier .mmdb trop petit ou vide.")
    try:
        status = geoip_service.install_mmdb_bytes(kind, content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        await collector.poll_once(sync_activity=False)
    except Exception:
        pass
    return {"ok": True, "geoip": status}


# --- Same-Origin Cached Map Tile Proxy (avoids browser blockers / OSM Referer issues) ---
TILE_CACHE_DIR = DATA_DIR / "tile_cache"
TILE_SOURCES = {
    "osm": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    "dark": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
}


@app.get("/api/tiles/{style}/{z}/{x}/{y}.png")
async def get_map_tile(
    style: str,
    z: int,
    x: int,
    y: int,
    _admin: dict = Depends(require_admin),
) -> Response:
    if style not in TILE_SOURCES or not (0 <= z <= 18) or x < 0 or y < 0:
        raise HTTPException(status_code=400, detail="Tuile carte invalide.")

    cache_path = TILE_CACHE_DIR / style / str(z) / str(x) / f"{y}.png"
    if cache_path.exists():
        age_sec = time.time() - cache_path.stat().st_mtime
        if age_sec < 60 * 60 * 24 * 14:  # 14 days local tile cache
            return Response(
                content=cache_path.read_bytes(),
                media_type="image/png",
                headers={"Cache-Control": "public, max-age=604800"},
            )

    order = [style] + [k for k in TILE_SOURCES if k != style]
    headers = {"User-Agent": "JellyWatch/1.0 (self-hosted Jellyfin admin dashboard)"}
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        for candidate in order:
            url = TILE_SOURCES[candidate].format(z=z, x=x, y=y)
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200 and resp.content:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_bytes(resp.content)
                    return Response(
                        content=resp.content,
                        media_type="image/png",
                        headers={"Cache-Control": "public, max-age=604800"},
                    )
            except Exception:
                continue

    raise HTTPException(status_code=502, detail="Impossible de charger la tuile cartographique.")


# --- Static PWA Frontend ---
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/manifest.json")
async def serve_manifest() -> FileResponse:
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")
