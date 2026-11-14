"""Tickets (Redmine), in ``as-user`` mode.

The connector holds an admin API key but every request carries ``X-Redmine-Switch-User``,
so Redmine applies the permissions of the person the agent acts for.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from mcp.types import ToolAnnotations

from coworkers.connectors.base import Connector, NoAccess, item

PROJECTS_TTL_SECONDS = 300

READ = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)


class Redmine:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        public_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._public = (public_url or base_url).rstrip("/")
        self._http = client or httpx.AsyncClient(base_url=base_url, timeout=20)
        self._key = api_key
        self._open_projects: tuple[float, frozenset[int]] = (0.0, frozenset())

    async def _request(self, user: str, method: str, path: str, **kw: Any) -> Any:
        headers = {"X-Redmine-API-Key": self._key, "X-Redmine-Switch-User": user}
        response = await self._http.request(method, path, headers=headers, **kw)
        if response.status_code in (401, 403, 404, 412):
            raise NoAccess(f"not found, or {user} has no access: {path.split('?')[0]}")
        response.raise_for_status()
        return response.json() if response.content else {}

    async def _public_projects(self) -> frozenset[int]:
        """Projects every employee can read. Asked as the connector itself, cached briefly."""
        at, known = self._open_projects
        if time.monotonic() - at > PROJECTS_TTL_SECONDS or not at:
            response = await self._http.get(
                "/projects.json", params={"limit": 100}, headers={"X-Redmine-API-Key": self._key}
            )
            response.raise_for_status()
            known = frozenset(p["id"] for p in response.json()["projects"] if p["is_public"])
            self._open_projects = (time.monotonic(), known)
        return known

    def _issue(
        self, issue: dict[str, Any], open_projects: frozenset[int], *, full: bool = False
    ) -> dict[str, Any]:
        return item(
            title=f"#{issue['id']} {issue['subject']}",
            url=f"{self._public}/issues/{issue['id']}",
            updated_at=issue.get("updated_on"),
            audience="everyone" if issue["project"]["id"] in open_projects else "restricted",
            text=(issue.get("description") or "")[: 4000 if full else 300],
            project=issue["project"]["name"],
            status=issue["status"]["name"],
            assignee=(issue.get("assigned_to") or {}).get("name"),
        )

    async def search(self, user: str, query: str, project: str | None = None) -> list[dict]:
        params = {"subject": f"~{query}", "status_id": "*", "limit": 10, "sort": "updated_on:desc"}
        if project:
            params["project_id"] = project
        data = await self._request(user, "GET", "/issues.json", params=params)
        open_projects = await self._public_projects()
        return [self._issue(i, open_projects) for i in data["issues"]]

    async def read(self, user: str, issue_id: int) -> dict:
        data = await self._request(
            user, "GET", f"/issues/{issue_id}.json", params={"include": "journals"}
        )
        out = self._issue(data["issue"], await self._public_projects(), full=True)
        out["comments"] = [
            {"by": j["user"]["name"], "at": j["created_on"], "text": j["notes"]}
            for j in data["issue"].get("journals", [])
            if j.get("notes")
        ][-10:]
        return out

    async def create(self, user: str, project: str, subject: str, description: str) -> dict:
        body = {"issue": {"project_id": project, "subject": subject, "description": description}}
        data = await self._request(user, "POST", "/issues.json", json=body)
        return self._issue(data["issue"], await self._public_projects())

    async def comment(self, user: str, issue_id: int, note: str) -> dict:
        await self._request(
            user, "PUT", f"/issues/{issue_id}.json", json={"issue": {"notes": note}}
        )
        return {"url": f"{self._public}/issues/{issue_id}", "commented": True}


def build(connector: Connector, redmine: Redmine) -> Connector:
    tool = connector.server.tool

    @tool(annotations=READ)
    async def search(query: str, project: str | None = None) -> list[dict]:
        """Search tickets by words in the subject. `project` is an identifier such as
        eng, it, finance, support, legal, data."""
        args = {"query": query, "project": project}
        claims = connector.authorize("search", args)
        return await redmine.search(claims.subject, query, project)

    @tool(annotations=READ)
    async def read(issue_id: int) -> dict:
        """Read one ticket with its latest comments."""
        claims = connector.authorize("read", {"issue_id": issue_id})
        return await redmine.read(claims.subject, issue_id)

    @tool(annotations=WRITE)
    async def create(project: str, subject: str, description: str) -> dict:
        """Create a ticket in a project, in the name of the person asking."""
        args = {"project": project, "subject": subject, "description": description}
        claims = connector.authorize("create", args)
        return await redmine.create(claims.subject, project, subject, description)

    @tool(annotations=WRITE)
    async def comment(issue_id: int, note: str) -> dict:
        """Add a comment to a ticket, in the name of the person asking."""
        claims = connector.authorize("comment", {"issue_id": issue_id, "note": note})
        return await redmine.comment(claims.subject, issue_id, note)

    return connector
