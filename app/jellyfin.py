from __future__ import annotations

from typing import Any

import httpx

from .config import APP_VERSION


class JellyfinAuthError(Exception):
    pass


class JellyfinForbiddenError(Exception):
    pass


class JellyfinClient:
    """Async Jellyfin REST API client for admin monitoring, messaging, and proxy config."""

    CLIENT_HEADER_BASE = (
        'MediaBrowser Client="JellyWatch", Device="JellyWatch Server", '
        f'DeviceId="jellywatch-admin-monitor", Version="{APP_VERSION}"'
    )

    def __init__(self, base_url: str, timeout: float = 12.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _headers(self, token: str | None = None) -> dict[str, str]:
        auth = self.CLIENT_HEADER_BASE
        if token:
            auth = f'{auth}, Token="{token}"'
        return {
            "Authorization": auth,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def authenticate_admin(self, username: str, password: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/Users/AuthenticateByName",
                headers=self._headers(),
                json={"Username": username, "Pw": password},
            )
            if resp.status_code in (401, 403):
                raise JellyfinAuthError("Identifiants Jellyfin invalides.")
            resp.raise_for_status()
            payload = resp.json()

        user = payload.get("User") or {}
        policy = user.get("Policy") or {}
        if not policy.get("IsAdministrator", False):
            raise JellyfinForbiddenError(
                "Accès refusé : seul un compte administrateur Jellyfin peut accéder à JellyWatch."
            )

        token = payload.get("AccessToken")
        if not token:
            raise JellyfinAuthError("Jeton d'accès Jellyfin manquant.")

        return {
            "user_id": user.get("Id", ""),
            "username": user.get("Name", username),
            "token": token,
            "server_id": payload.get("ServerId", ""),
        }

    async def get_system_info(self, token: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(f"{self.base_url}/System/Info", headers=self._headers(token))
            resp.raise_for_status()
            return resp.json()

    async def get_users(self, token: str) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(f"{self.base_url}/Users", headers=self._headers(token))
            resp.raise_for_status()
            return resp.json()

    async def get_sessions(self, token: str) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(f"{self.base_url}/Sessions", headers=self._headers(token))
            resp.raise_for_status()
            return resp.json()

    async def send_message(
        self,
        token: str,
        session_id: str,
        header: str,
        text: str,
        timeout_ms: int = 12000,
    ) -> None:
        payload: dict[str, Any] = {
            "Header": header or "Message Administrateur",
            "Text": text,
        }
        if timeout_ms > 0:
            payload["TimeoutMs"] = timeout_ms
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/Sessions/{session_id}/Message",
                headers=self._headers(token),
                json=payload,
            )
            resp.raise_for_status()

    async def send_playstate_command(self, token: str, session_id: str, command: str) -> None:
        if command not in ("Stop", "Pause", "Unpause"):
            raise ValueError(f"Commande lecture non supportée : {command}")
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/Sessions/{session_id}/Playing/{command}",
                headers=self._headers(token),
            )
            resp.raise_for_status()

    async def revoke_device(self, token: str, device_id: str) -> None:
        if not device_id or device_id == "jellywatch-admin-monitor":
            raise ValueError("Identifiant d'appareil invalide ou protégé.")
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.delete(
                f"{self.base_url}/Devices",
                headers=self._headers(token),
                params={"id": device_id},
            )
            resp.raise_for_status()

    async def get_activity_log(self, token: str, limit: int = 120) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(
                f"{self.base_url}/System/ActivityLog/Entries",
                headers=self._headers(token),
                params={"startIndex": 0, "limit": limit},
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("Items", []) if isinstance(data, dict) else []

    async def get_network_config(self, token: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(
                f"{self.base_url}/System/Configuration/network",
                headers=self._headers(token),
            )
            resp.raise_for_status()
            return resp.json()

    async def update_known_proxies(self, token: str, proxies: list[str]) -> dict[str, Any]:
        cfg = await self.get_network_config(token)
        cleaned = [p.strip() for p in proxies if p.strip()]
        cfg["KnownProxies"] = cleaned
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/System/Configuration/network",
                headers=self._headers(token),
                json=cfg,
            )
            resp.raise_for_status()
        return cfg
