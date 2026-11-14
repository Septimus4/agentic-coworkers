"""Code (Gitea), in ``as-user`` mode via the admin ``Sudo`` header.

Not everyone at Foo has a Gitea account. For those people Gitea answers 404 to ``Sudo``,
which the connector reports as "no access" instead of falling back to wider rights.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx
from mcp.types import ToolAnnotations

from coworkers.connectors.base import Audience, Connector, NoAccess, item

READ = ToolAnnotations(read_only_hint=True)
ORG = "foo"


def _audience(repo: dict[str, Any]) -> Audience:
    """A private or internal repository is open to its members only, not to every employee."""
    return "restricted" if repo.get("private") or repo.get("internal") else "everyone"


class Gitea:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        public_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._public = (public_url or base_url).rstrip("/")
        self._http = client or httpx.AsyncClient(base_url=f"{base_url}/api/v1", timeout=20)
        self._token = token

    async def _get(self, user: str, path: str, params: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"token {self._token}", "Sudo": user}
        response = await self._http.get(path, headers=headers, params=params)
        if response.status_code in (401, 403, 404):
            raise NoAccess(f"not found, or {user} has no access: {path}")
        response.raise_for_status()
        return response.json()

    async def _file(self, user: str, repo: str, path: str) -> dict[str, Any]:
        about = await self._get(user, f"/repos/{ORG}/{repo}")
        data = await self._get(user, f"/repos/{ORG}/{repo}/contents/{path}")
        commits = await self._get(user, f"/repos/{ORG}/{repo}/commits", {"path": path, "limit": 1})
        return item(
            title=f"{ORG}/{repo}:{path}",
            url=data["html_url"],
            updated_at=commits[0]["commit"]["committer"]["date"] if commits else None,
            audience=_audience(about),
            text=base64.b64decode(data["content"]).decode(errors="replace")[:6000],
        )

    async def owners(self, user: str, service: str) -> dict:
        """CODEOWNERS is the authority on ownership; the wiki catalog and READMEs lag."""
        found = await self._file(user, service, "CODEOWNERS")
        found["authority"] = "CODEOWNERS is the source of truth for ownership"
        return found

    async def read(self, user: str, repo: str, path: str) -> dict:
        return await self._file(user, repo, path)

    async def search(self, user: str, query: str) -> list[dict]:
        data = await self._get(user, "/repos/search", {"q": query, "limit": 10})
        return [
            item(
                title=r["full_name"],
                url=r["html_url"],
                updated_at=r["updated_at"],
                audience=_audience(r),
                text=r.get("description") or "",
            )
            for r in data["data"]
        ]


def build(connector: Connector, gitea: Gitea) -> Connector:
    tool = connector.server.tool

    @tool(annotations=READ)
    async def owners(service: str) -> dict:
        """Who owns a service, from the CODEOWNERS file of its repository. `service` is the
        repository name, such as billing or api-gateway."""
        claims = connector.authorize("owners", {"service": service})
        return await gitea.owners(claims.subject, service)

    @tool(annotations=READ)
    async def read(repo: str, path: str) -> dict:
        """Read a file from a repository, for example docs/runbook.md or README.md."""
        claims = connector.authorize("read", {"repo": repo, "path": path})
        return await gitea.read(claims.subject, repo, path)

    @tool(annotations=READ)
    async def search(query: str) -> list[dict]:
        """Find repositories by name."""
        claims = connector.authorize("search", {"query": query})
        return await gitea.search(claims.subject, query)

    return connector
