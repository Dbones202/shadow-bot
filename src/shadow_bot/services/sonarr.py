from __future__ import annotations

from shadow_bot.domain.media import MediaCandidate, build_sonarr_add_payload, parse_sonarr_lookup
from shadow_bot.services._arr_client import ADD_TIMEOUT, LOOKUP_TIMEOUT, ArrClient


class SonarrClient(ArrClient):
    async def search(self, term: str) -> list[MediaCandidate]:
        raw = await self.get("/api/v3/series/lookup", params={"term": term}, timeout=LOOKUP_TIMEOUT)
        return parse_sonarr_lookup(raw or [])

    async def add(
        self,
        candidate: MediaCandidate,
        *,
        quality_profile_id: int | None,
        root_folder: str | None,
        hidden_root_folders: frozenset[str] = frozenset(),
    ) -> dict:
        payload = build_sonarr_add_payload(
            candidate,
            quality_profile_id=await self.default_quality_profile_id(quality_profile_id),
            root_folder=await self.default_root_folder(
                root_folder, hidden_root_folders=hidden_root_folders
            ),
        )
        return await self.post("/api/v3/series", payload, timeout=ADD_TIMEOUT)

    async def get_series(self, series_id: int) -> dict:
        return await self.get(f"/api/v3/series/{series_id}")

    async def get_queue(self, *, series_id: int | None = None) -> list[dict]:
        params = {"seriesId": series_id} if series_id is not None else None
        raw = await self.get("/api/v3/queue/details", params=params)
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    async def get_grabbed_history(self, series_id: int) -> list[dict]:
        raw = await self.get(
            "/api/v3/history/series", params={"seriesId": series_id, "eventType": "grabbed"}
        )
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
