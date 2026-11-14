"""Roles come from IdP groups, and nothing else."""

from coworkers.console.access import User

GROUPS = [
    "/teams/team-eng-sre-core",
    "/teams/team-eng-sre-core/leads",
    "/platform-admins",
    "/other",
]


def test_teams_admin_and_auditor_come_from_groups() -> None:
    user = User.from_groups(
        "ada", "Ada", GROUPS, admin_group="/platform-admins", auditor_groups=("/teams/team-legal",)
    )
    assert user.teams == {"team-eng-sre-core"}  # a sub-group is not a team
    assert user.is_admin and not user.is_auditor


def test_no_groups_means_no_rights() -> None:
    user = User.from_groups("x", "X", [], admin_group="/platform-admins", auditor_groups=("/a",))
    assert not user.teams and not user.is_admin and not user.is_auditor
