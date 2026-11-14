"""Wiki (BookStack), in ``service-account`` mode.

BookStack cannot act on behalf of a user through its API, so the connector uses one
read-only account that sees what every employee sees. Restricted books are invisible to
it, which means they are invisible to every agent.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from mcp.types import ToolAnnotations

from coworkers.connectors.base import Audience, Connector, NoAccess, item

READ = ToolAnnotations(read_only_hint=True)
_TAGS = re.compile(r"<[^>]+>")
# The service account sees only the books open to all staff, so every hit is open to all.
EVERYONE: Audience = "everyone"


class BookStack:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        public_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._public = (public_url or base_url).rstrip("/")
        self._http = client or httpx.AsyncClient(base_url=f"{base_url}/api", timeout=20)
        self._token = token

    async def _get(self, path: str, **params: Any) -> Any:
        headers = {"Authorization": f"Token {self._token}"}
        response = await self._http.get(path, headers=headers, params=params)
        if response.status_code in (401, 403, 404):
            raise NoAccess(f"the wiki does not expose {path}")
        response.raise_for_status()
        return response.json()

    async def search(self, query: str) -> list[dict]:
        data = await self._get("/search", query=f"{query} {{type:page}}", count=8)
        return [
            item(
                title=hit["name"],
                url=hit["url"],
                updated_at=hit.get("updated_at"),
                audience=EVERYONE,
                text=_TAGS.sub("", (hit.get("preview_html") or {}).get("content", ""))[:300],
                page_id=hit["id"],
                book=(hit.get("book") or {}).get("name"),
            )
            for hit in data["data"]
        ]

    async def read(self, page_id: int) -> dict:
        page = await self._get(f"/pages/{page_id}")
        text = page.get("markdown") or _TAGS.sub(" ", page.get("html") or "")
        return item(
            title=page["name"],
            url=f"{self._public}/books/{page['book_slug']}/page/{page['slug']}"
            if "book_slug" in page
            else f"{self._public}/link/{page['id']}",
            updated_at=page.get("updated_at"),
            audience=EVERYONE,
            text=text[:8000],
        )


def build(connector: Connector, wiki: BookStack) -> Connector:
    tool = connector.server.tool

    @tool(annotations=READ)
    async def search(query: str) -> list[dict]:
        """Search wiki pages: policies, runbooks, the service catalog, how-tos."""
        connector.authorize("search", {"query": query})
        return await wiki.search(query)

    @tool(annotations=READ)
    async def read(page_id: int) -> dict:
        """Read one wiki page in full. Use a `page_id` returned by search."""
        connector.authorize("read", {"page_id": page_id})
        return await wiki.read(page_id)

    return connector
