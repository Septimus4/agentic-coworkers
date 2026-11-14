"""Cedar-backed policy decision point.

The request and response follow the shape of the OpenID AuthZEN Authorization API
(subject, action, resource, context -> decision), so this in-process engine can be
replaced by a remote one without touching callers.

Three sets from two questions:

1. Evaluate with ``approved = false``. Allowed -> ALLOW.
2. Otherwise evaluate with ``approved = true``. Allowed -> ASK (a human must approve).
3. Otherwise -> DENY.

Callers never put approval into the context themselves. An approval or standing grant that
already exists is passed explicitly to :meth:`PolicyEngine.decide` by the token service.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import cedarpy

_STATEMENT = re.compile(
    r'(?:@id\("(?P<id>[^"]+)"\)\s*)?(?:@\w+\("[^"]*"\)\s*)*\b(?:permit|forbid)\s*\('
)
_COMMENT = re.compile(r"//[^\n]*")


class Effect(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class Request:
    """Who (agent, on behalf of a user) wants to do what, to which resource, where."""

    agent: str
    action: str
    resource_type: str = "Resource"
    resource_id: str = "*"
    context: Mapping[str, Any] = field(default_factory=dict)
    entities: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class Decision:
    effect: Effect
    policies: tuple[str, ...]
    """Ids of the policies that determined the outcome; the audit trail quotes these."""

    @property
    def reason(self) -> str:
        return ", ".join(self.policies) or "no policy permits this action"


# Context keys every policy may rely on. Missing keys get the safe value, so a caller
# that forgets one is denied instead of crashing the evaluation or slipping through.
_SAFE_DEFAULTS: dict[str, Any] = {
    "venue_restricted": True,
    "data_class": "restricted",
    "agent_active": False,
    "grant_active": False,
    "delegated": True,
    "writes": True,
    "callee_active": False,
    "delegation_depth": 99,
    "delegation_cycle": True,
    "delegations_used": 99,
}


class PolicyEngine:
    def __init__(self, policy_text: str) -> None:
        self._text = policy_text
        self._ids = _policy_ids(policy_text)

    @classmethod
    def from_dir(cls, directory: Path) -> PolicyEngine:
        files = sorted(directory.glob("*.cedar"))
        if not files:
            raise FileNotFoundError(f"no .cedar policies in {directory}")
        return cls("\n".join(f.read_text() for f in files))

    def decide(
        self,
        request: Request,
        *,
        approved: bool = False,
        standing: bool = False,
        team: str = "",
    ) -> Decision:
        """Return the effect for ``request``.

        ``approved`` means a verified human approval exists for exactly this call.
        ``standing`` means a live standing grant covers this action. Policies see both as
        ``context.approved``; only the first also sets ``context.approved_now``, which a
        ceiling uses to demand a fresh decision every time.

        ``team`` is the acting agent's own policies (see ``policy.team``), evaluated with the
        platform's for this one decision.
        """
        engine = PolicyEngine(f"{self._text}\n{team}") if team else self
        allowed, policies = engine._evaluate(request, approved=approved, standing=standing)
        if allowed:
            return Decision(Effect.ALLOW, policies)
        if approved:
            return Decision(Effect.DENY, policies)
        would_allow, ask_policies = engine._evaluate(request, approved=True, standing=standing)
        if would_allow:
            return Decision(Effect.ASK, ask_policies)
        return Decision(Effect.DENY, policies)

    def _evaluate(
        self, request: Request, *, approved: bool, standing: bool
    ) -> tuple[bool, tuple[str, ...]]:
        context = {
            **_SAFE_DEFAULTS,
            **request.context,
            "approved": approved or standing,
            "approved_now": approved,
        }
        result = cedarpy.is_authorized(
            {
                "principal": f'Agent::"{_escape(request.agent)}"',
                "action": f'Action::"{_escape(request.action)}"',
                "resource": f'{request.resource_type}::"{_escape(request.resource_id)}"',
                "context": context,
            },
            self._text,
            [dict(e) for e in request.entities],
        )
        if result.diagnostics.errors:
            # A policy that fails to evaluate must never widen access.
            return False, tuple(f"error: {e}" for e in result.diagnostics.errors)
        return result.allowed, tuple(self._ids.get(r, r) for r in result.diagnostics.reasons)


def _policy_ids(policy_text: str) -> dict[str, str]:
    """Map Cedar's positional ids (policy0, policy1, ...) to the ``@id`` annotations."""
    text = _COMMENT.sub("", policy_text)
    return {
        f"policy{i}": m.group("id") or f"policy{i}" for i, m in enumerate(_STATEMENT.finditer(text))
    }


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')
