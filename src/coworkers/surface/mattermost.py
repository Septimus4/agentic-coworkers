"""Thin Mattermost REST client: only what the platform needs."""

from __future__ import annotations

from typing import Any

import httpx


class Mattermost:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._http = httpx.AsyncClient(
            base_url=f"{self.base_url}/api/v4",
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )

    @property
    def websocket_url(self) -> str:
        return self.base_url.replace("http", "ws", 1) + "/api/v4/websocket"

    async def get(self, path: str, **params: Any) -> Any:
        return (await self._http.get(path, params=params)).raise_for_status().json()

    async def post(self, path: str, body: Any, *, ok: tuple[int, ...] = ()) -> Any:
        response = await self._http.post(path, json=body)
        if response.status_code not in ok:
            response.raise_for_status()
        return response.json()

    async def reply(self, channel_id: str, root_id: str | None, message: str) -> dict[str, Any]:
        body = {"channel_id": channel_id, "root_id": root_id or "", "message": message}
        return await self.post("/posts", body)

    async def react(self, user_id: str, post_id: str, emoji: str) -> None:
        await self.post("/reactions", {"user_id": user_id, "post_id": post_id, "emoji_name": emoji})

    async def aclose(self) -> None:
        await self._http.aclose()
