"""Shared HTTP plumbing for the Radarr and Sonarr clients.

Both apps expose the same *Arr family API shape — an `X-Api-Key` header, a
`/api/v3/...` path, JSON in and out — so the bits that are identical (the
request wrapper, quality-profile/root-folder auto-detection) live here once.
What differs (lookup path, add path, movie vs. series records) stays in each
app's own thin subclass.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from shadow_bot.domain.media import record_is_in_hidden_folder

LOGGER = logging.getLogger(__name__)


DEFAULT_READ_TIMEOUT = 10.0
LOOKUP_TIMEOUT = 30.0
ADD_TIMEOUT = 60.0


class ArrError(RuntimeError):
    """Raised when Radarr/Sonarr returns something the caller can't use."""


class ArrNotFoundError(ArrError):
    """Raised when Radarr/Sonarr responds with HTTP 404."""


class ArrBadRequestError(ArrError):
    """Raised when Radarr/Sonarr responds with HTTP 400.

    Keeps `body` for internal logging/inspection only — never leak raw
    response bodies to Discord users.
    """

    def __init__(self, message: str, *, body: str = "") -> None:
        super().__init__(message)
        self.body = body


class ArrGatewayTimeoutError(ArrError):
    """Raised when a gateway/proxy responds with HTTP 504 (outcome unknown)."""


class ArrClient:
    def __init__(self, session: aiohttp.ClientSession, *, base_url: str, api_key: str) -> None:
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._headers = {"X-Api-Key": api_key}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict | None = None,
        timeout: float | None = DEFAULT_READ_TIMEOUT,
    ) -> Any:
        url = f"{self._base_url}{path}"
        request_kwargs: dict[str, Any] = {
            "headers": self._headers,
            "json": json,
            "params": params,
        }
        if timeout is not None:
            request_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout)
        async with self._session.request(method, url, **request_kwargs) as resp:
            if resp.status == 404:
                body = (await resp.text())[:500]
                raise ArrNotFoundError(f"{method} {path} failed: 404 {body}")
            if resp.status == 400:
                body = (await resp.text())[:500]
                raise ArrBadRequestError(f"{method} {path} failed: 400 {body}", body=body)
            if resp.status == 504:
                try:
                    body = (await resp.text())[:500]
                except Exception:
                    body = ""
                raise ArrGatewayTimeoutError(f"{method} {path} failed: 504 {body}")
            if resp.status >= 400:
                body = (await resp.text())[:500]
                raise ArrError(f"{method} {path} failed: {resp.status} {body}")
            if resp.status == 204:
                return None
            return await resp.json()

    async def get(
        self,
        path: str,
        *,
        params: dict | None = None,
        timeout: float | None = DEFAULT_READ_TIMEOUT,
    ) -> Any:
        return await self._request("GET", path, params=params, timeout=timeout)

    async def post(
        self,
        path: str,
        json: dict,
        *,
        timeout: float | None = DEFAULT_READ_TIMEOUT,
    ) -> Any:
        return await self._request("POST", path, json=json, timeout=timeout)

    async def get_system_status(self) -> dict:
        return await self.get("/api/v3/system/status")

    async def get_commands(self) -> list[dict]:
        raw = await self.get("/api/v3/command")
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    async def default_quality_profile_id(self, configured: int | None) -> int:
        if configured is not None:
            return configured
        profiles = await self.get("/api/v3/qualityprofile")
        if not isinstance(profiles, list) or not profiles:
            raise ArrError("No quality profiles are configured")
        first = profiles[0]
        raw_id = first.get("id") if isinstance(first, dict) else None
        if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id <= 0:
            raise ArrError("Invalid quality profile response")
        profile_id = raw_id
        if len(profiles) > 1:
            LOGGER.warning(
                "%s: multiple quality profiles exist and none is configured — "
                "using the first one returned (%s)",
                self._base_url,
                first.get("name"),
            )
        return profile_id

    async def default_root_folder(
        self,
        configured: str | None,
        *,
        hidden_root_folders: frozenset[str] = frozenset(),
    ) -> str:
        if configured is not None:
            return configured
        folders = await self.get("/api/v3/rootfolder")
        if not isinstance(folders, list) or not folders:
            raise ArrError("No root folders are configured")
        valid_folders = [
            f
            for f in folders
            if isinstance(f, dict) and isinstance(f.get("path"), str) and f["path"].strip()
        ]
        if not valid_folders:
            raise ArrError("Invalid root folder response")
        if hidden_root_folders:
            valid_folders = [
                f
                for f in valid_folders
                if not record_is_in_hidden_folder(
                    {"rootFolderPath": f["path"]},
                    hidden_root_folders,
                )
            ]
            if not valid_folders:
                raise ArrError("No non-hidden root folders are configured")
        if len(valid_folders) > 1:
            LOGGER.warning(
                "%s: multiple root folders exist and none is configured — "
                "using the first one returned (%s)",
                self._base_url,
                valid_folders[0].get("path"),
            )
        return str(valid_folders[0]["path"])
