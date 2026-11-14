"""The token service as seen by a worker: an HTTP call, nothing else."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import httpx

from coworkers.mesh import Delegated, Found
from coworkers.sts.service import Denied, Grant, Granted, NeedsApproval
from coworkers.telemetry import carrier


class HttpTokenClient:
    def __init__(self, api_url: str, service_secret: str) -> None:
        self._http = httpx.AsyncClient(
            base_url=api_url, headers={"Authorization": f"Bearer {service_secret}"}, timeout=15
        )

    async def request(
        self, run_id: UUID, call_id: str, action: str, arguments: Mapping[str, Any]
    ) -> Grant:
        response = await self._http.post(
            "/sts/token",
            headers=carrier(),
            json={
                "run_id": str(run_id),
                "call_id": call_id,
                "action": action,
                "arguments": dict(arguments),
            },
        )
        response.raise_for_status()
        body = response.json()
        kind = body.pop("kind")
        if kind == "granted":
            return Granted(**body)
        if kind == "needs_approval":
            return NeedsApproval(**body)
        if kind == "delegated":
            return Delegated(**body)
        if kind == "found":
            return Found(**body)
        return Denied(**body)
