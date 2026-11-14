"""Who may do what in the console. Pure rules over a signed-in person and platform records.

Roles are not stored here: they follow from IdP groups read at sign-in. A team is an IdP group
``/teams/<channel>``; an agent belongs to its home team, a source to its owner team.

Two rules recur. Separation of duties: nobody approves what they asked for. And content
follows the asker: what an agent read in someone's name is shown to that person only, so the
console never becomes a way around the permissions of the source systems.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

Row = Mapping[str, Any]


@dataclass(frozen=True)
class User:
    username: str
    name: str
    teams: frozenset[str]
    is_admin: bool = False
    is_auditor: bool = False
    csrf: str = ""

    @classmethod
    def from_groups(
        cls,
        username: str,
        name: str,
        groups: list[str],
        *,
        admin_group: str,
        auditor_groups: tuple[str, ...],
        csrf: str = "",
    ) -> User:
        teams = frozenset(
            g.removeprefix("/teams/")
            for g in groups
            if g.startswith("/teams/") and g.count("/") == 2
        )
        return cls(
            username=username,
            name=name,
            teams=teams,
            is_admin=admin_group in groups,
            is_auditor=any(g in groups for g in auditor_groups),
            csrf=csrf,
        )


def on_team(user: User, agent: Row) -> bool:
    return agent["home_channel"] in user.teams


def owns_source(user: User, source: Row) -> bool:
    return source["owner"] in user.teams


# --- Agents ---------------------------------------------------------------------------------


def can_see_agent(user: User, agent: Row) -> bool:
    """Published agents are in the directory for everyone; drafts are their team's business."""
    return agent["status"] in ("published", "suspended") or on_team(user, agent) or user.is_admin


def can_edit_agent(user: User, agent: Row) -> bool:
    return on_team(user, agent)


def can_approve_version(user: User, agent: Row, version: Row) -> bool:
    """A second member of the team, never the author."""
    return (
        on_team(user, agent)
        and version["approved_by"] is None
        and version["created_by"] != user.username
    )


def can_suspend_agent(user: User, agent: Row) -> bool:
    """The kill switch: the owning team, or a platform admin."""
    return on_team(user, agent) or user.is_admin


def can_resume_agent(user: User, agent: Row) -> bool:
    return can_suspend_agent(user, agent)


# --- Sources and grants -----------------------------------------------------------------------


def can_request_grant(user: User, agent: Row) -> bool:
    return on_team(user, agent)


def can_decide_grant(user: User, source: Row, grant: Row) -> bool:
    """The team that owns the source decides, and not the person who asked."""
    return (
        owns_source(user, source)
        and grant["approved_by"] is None
        and grant["revoked_at"] is None
        and grant["requested_by"] != user.username
    )


def can_revoke_grant(user: User, agent: Row, source: Row, grant: Row) -> bool:
    """Either side can end access, and so can a platform admin. A standing approval can also
    be taken back by the person who gave it."""
    own_standing = grant["action"] is not None and grant["approved_by"] == user.username
    return owns_source(user, source) or on_team(user, agent) or user.is_admin or own_standing


# --- Runs and audit -----------------------------------------------------------------------------


def can_see_run(user: User, run: Row, agent: Row) -> bool:
    """What happened (actions, decisions, cost): the asker, the agent's team, audit, admins."""
    return (
        run["principal"] == user.username
        or on_team(user, agent)
        or user.is_auditor
        or user.is_admin
    )


def can_see_run_content(user: User, run: Row) -> bool:
    """What was said and read: only the person in whose name it was read."""
    return run["principal"] == user.username


def can_see_audit(user: User) -> bool:
    return user.is_auditor or user.is_admin
