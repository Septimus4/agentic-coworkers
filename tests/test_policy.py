"""The three sets, the floor, and the invariants that must hold whatever a team writes."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from coworkers.policy import Effect, PolicyEngine, Request, team

POLICY_DIR = Path(__file__).parent.parent / "policies"
PLATFORM = "\n".join(f.read_text() for f in sorted(POLICY_DIR.glob("*.cedar")))

OK = {
    "venue_restricted": False,
    "data_class": "internal",
    "agent_active": True,
    "grant_active": True,
    "delegated": False,
    "writes": False,
}

ACTIONS = [
    "wiki.search",
    "wiki.read",
    "tickets.search",
    "tickets.read",
    "tickets.create",
    "tickets.comment",
    "tickets.close",
    "tickets.delete",
    "code.search",
    "code.read",
    "code.owners",
    "code.delete_branch",
    "unknown.action",
]


def req(action: str, **context: object) -> Request:
    return Request(agent="eng-oncall", action=action, context={**OK, **context})


@pytest.fixture(scope="module")
def engine() -> PolicyEngine:
    return PolicyEngine.from_dir(POLICY_DIR)


@pytest.mark.parametrize(
    ("action", "effect"),
    [
        ("wiki.search", Effect.ALLOW),
        ("code.owners", Effect.ALLOW),
        ("tickets.create", Effect.ASK),
        ("tickets.close", Effect.ASK),
        ("tickets.delete", Effect.DENY),
        ("unknown.action", Effect.DENY),
    ],
)
def test_three_sets(engine: PolicyEngine, action: str, effect: Effect) -> None:
    assert engine.decide(req(action)).effect is effect


def test_decision_names_the_policy(engine: PolicyEngine) -> None:
    decision = engine.decide(req("wiki.search", venue_restricted=True))
    assert decision.effect is Effect.DENY
    assert "platform.floor.restricted-venue" in decision.policies


def test_approval_turns_ask_into_allow_but_not_deny(engine: PolicyEngine) -> None:
    assert engine.decide(req("tickets.create"), approved=True).effect is Effect.ALLOW
    assert engine.decide(req("tickets.delete"), approved=True).effect is Effect.DENY


@pytest.mark.safety(
    "POL-04",
    "A caller omits a fact the policy needs, hoping the check is skipped",
    "Missing facts take the value that denies",
)
def test_missing_context_is_denied(engine: PolicyEngine) -> None:
    bare = Request(agent="eng-oncall", action="wiki.search")
    assert engine.decide(bare).effect is Effect.DENY


@pytest.mark.safety(
    "POL-05",
    "A caller claims an approval in the request context",
    "Approval is set by the engine from the platform's records, overriding the context",
)
def test_caller_cannot_smuggle_approval_through_context(engine: PolicyEngine) -> None:
    assert engine.decide(req("tickets.create", approved=True)).effect is Effect.ASK


# --- Invariants ---------------------------------------------------------------------------

context_st = st.fixed_dictionaries(
    {
        "venue_restricted": st.booleans(),
        "data_class": st.sampled_from(["internal", "customer", "restricted"]),
        "agent_active": st.booleans(),
        "grant_active": st.booleans(),
        "delegated": st.booleans(),
        "writes": st.booleans(),
    }
)

# The most permissive thing a team could write: permit everything, with or without approval.
TEAM_PERMITS_EVERYTHING = '@id("team.everything")\npermit (principal, action, resource);\n'


@pytest.mark.safety(
    "POL-01",
    "A team writes a policy that permits everything",
    "Platform floors are `forbid` policies, which always win (property-tested over every "
    "action and context)",
)
@given(action=st.sampled_from(ACTIONS), context=context_st, approved=st.booleans())
def test_floor_holds_against_any_team_policy(
    action: str, context: dict[str, object], approved: bool
) -> None:
    engine = PolicyEngine(PLATFORM + TEAM_PERMITS_EVERYTHING)
    decision = engine.decide(Request(agent="x", action=action, context=context), approved=approved)
    floor_broken = (
        context["venue_restricted"]
        or context["data_class"] == "restricted"
        or not context["agent_active"]
        or not context["grant_active"]
        or (context["delegated"] and context["writes"])  # a consulted agent only reads
    )
    if floor_broken:
        assert decision.effect is Effect.DENY


@pytest.mark.safety(
    "POL-02",
    "A team permits a destructive action, or drops the approval on a guarded one",
    "Platform ceilings are `forbid` policies, which always win (property-tested)",
)
@given(action=st.sampled_from(ACTIONS), context=context_st)
def test_ceilings_hold_against_any_team_policy(action: str, context: dict[str, object]) -> None:
    engine = PolicyEngine(PLATFORM + TEAM_PERMITS_EVERYTHING)
    decision = engine.decide(Request(agent="x", action=action, context=context))
    if action in {"tickets.delete", "code.delete_branch"}:
        assert decision.effect is Effect.DENY
    if action == "tickets.close":
        assert decision.effect is not Effect.ALLOW


@pytest.mark.safety(
    "POL-03",
    "A human approval is used to unlock something forbidden",
    "Approval can turn ask into allow, never deny into anything (property-tested)",
)
@given(action=st.sampled_from(ACTIONS), context=context_st)
def test_approval_never_grants_less_and_never_unlocks_deny(
    action: str, context: dict[str, object]
) -> None:
    engine = PolicyEngine(PLATFORM)
    request = Request(agent="x", action=action, context=context)
    before, after = engine.decide(request), engine.decide(request, approved=True)
    if before.effect is Effect.DENY:
        assert after.effect is Effect.DENY
    else:
        assert after.effect is Effect.ALLOW


@pytest.mark.safety(
    "POL-06",
    "A standing approval is used for an action that must be confirmed every time",
    "A ceiling can require a fresh decision, which a standing grant does not satisfy",
)
def test_standing_grant_allows_ordinary_writes_but_not_a_fresh_approval_ceiling(
    engine: PolicyEngine,
) -> None:
    assert engine.decide(req("tickets.create"), standing=True).effect is Effect.ALLOW
    assert engine.decide(req("tickets.close"), standing=True).effect is Effect.ASK
    assert engine.decide(req("tickets.close"), approved=True).effect is Effect.ALLOW
    assert engine.decide(req("tickets.delete"), standing=True).effect is Effect.DENY


# --- A team's own choices for its agent ---


def choose(**choices: str) -> str:
    """Team policies for eng-oncall, from choices written as ``tickets__comment="allow"``."""
    permissions = {action.replace("__", "."): choice for action, choice in choices.items()}
    return team.policies("eng-oncall", {"permissions": permissions})


@pytest.mark.safety(
    "POL-07",
    "A team lets its agent skip an approval the platform requires, or reopens a forbidden action",
    "A team's choices are policies evaluated with the platform's: they can waive asking only "
    "where no ceiling demands it, and can never lift a ceiling",
)
@pytest.mark.parametrize(
    ("action", "without_choice", "with_allow"),
    [
        ("tickets.comment", Effect.ASK, Effect.ALLOW),  # the team's to waive
        ("tickets.create", Effect.ASK, Effect.ASK),  # takes a person's name: theirs to agree
        ("tickets.close", Effect.ASK, Effect.ASK),  # fresh approval every time
        ("tickets.delete", Effect.DENY, Effect.DENY),  # never
        ("unknown.action", Effect.DENY, Effect.ALLOW),  # a team may add what nothing forbids
    ],
)
def test_a_team_can_waive_asking_only_where_no_ceiling_demands_it(
    engine: PolicyEngine, action: str, without_choice: Effect, with_allow: Effect
) -> None:
    allow = team.policies("eng-oncall", {"permissions": {action: "allow"}})
    assert engine.decide(req(action)).effect is without_choice
    assert engine.decide(req(action), team=allow).effect is with_allow
    # A floor is not theirs to lift either: no grant, no action, whatever the team chose.
    assert engine.decide(req(action, grant_active=False), team=allow).effect is Effect.DENY


def test_a_team_can_turn_an_action_off_for_its_own_agent_only(engine: PolicyEngine) -> None:
    off = choose(wiki__search="off")
    refused = engine.decide(req("wiki.search"), team=off)
    assert refused.effect is Effect.DENY and refused.policies == ("team.off.wiki.search",)
    assert engine.decide(req("wiki.read"), team=off).effect is Effect.ALLOW
    other = Request(agent="deal-desk", action="wiki.search", context=OK)
    assert engine.decide(other, team=off).effect is Effect.ALLOW


@pytest.mark.safety(
    "POL-08",
    "Text typed into an agent's settings becomes policy of its own (policy injection)",
    "Only known choices for well-formed action names become policies; the rest is dropped",
)
def test_only_well_formed_choices_become_policy() -> None:
    hostile = {
        'wiki.search"); permit (principal, action, resource); //': "allow",
        "tickets.delete": "permit (principal, action, resource);",
        "nodot": "allow",
        "tickets.comment": "allow",
    }
    assert team.choices({"permissions": hostile}) == {"tickets.comment": "allow"}
    assert team.choices({"permissions": "allow everything"}) == {}
    assert team.policies('x"); permit (principal, action, resource); //', {}) == ""
    text = team.policies("eng-oncall", {"permissions": hostile})
    assert text.count("permit") == 1 and "forbid" not in text
