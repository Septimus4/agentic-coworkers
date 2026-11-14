"""A team's own choices for its agent, as Cedar policies.

A team can turn an action off for its agent, or let the agent do something without asking
each time. Both become ordinary policies about that one agent and are evaluated together
with the platform's. ``forbid`` wins in Cedar, so a team can narrow what the platform allows
and can never widen past a platform ceiling.

The choices live in the agent version's manifest, so they are versioned and take effect only
once a second team member has approved that version.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal, get_args

Choice = Literal["allow", "off"]
CHOICES: tuple[Choice, ...] = get_args(Choice)
_ACTION = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
_AGENT = re.compile(r"[a-z][a-z0-9-]*")


def choices(manifest: Mapping[str, Any]) -> dict[str, Choice]:
    """The valid entries of ``manifest["permissions"]``; anything else is ignored."""
    raw = manifest.get("permissions")
    if not isinstance(raw, Mapping):
        return {}
    return {
        action: choice
        for action, choice in sorted(raw.items())
        if isinstance(action, str) and _ACTION.fullmatch(action) and choice in CHOICES
    }


def policies(agent_id: str, manifest: Mapping[str, Any]) -> str:
    """Cedar text for this agent's choices. Empty for a name that could not be an agent's."""
    if not _AGENT.fullmatch(agent_id):
        return ""
    return "".join(
        f'@id("team.{choice}.{action}")\n'
        f"{'permit' if choice == 'allow' else 'forbid'} "
        f'(principal == Agent::"{agent_id}", action == Action::"{action}", resource);\n'
        for action, choice in choices(manifest).items()
    )
