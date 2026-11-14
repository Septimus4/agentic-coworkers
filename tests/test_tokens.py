"""A token is good for one user, one agent, one connector, one action, one payload, briefly."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from joserfc.jwk import ECKey

from coworkers.sts import TokenError, TokenIssuer, TokenVerifier, args_hash

ISSUER = "http://sts.test"
TICKETS = "http://connectors/tickets"
ARGS = {"project": "eng", "subject": "Postmortem: email-delivery"}


@pytest.fixture(scope="module")
def issuer() -> TokenIssuer:
    return TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "k1"}), ISSUER)


@pytest.fixture(scope="module")
def verifier(issuer: TokenIssuer) -> TokenVerifier:
    return TokenVerifier(issuer.jwks(), issuer=ISSUER, audience=TICKETS)


def mint(issuer: TokenIssuer, **overrides: object) -> str:
    params: dict[str, object] = {
        "subject": "lee.kowalski",
        "actors": ["agent:eng-oncall"],
        "audience": TICKETS,
        "scope": "tickets.create",
        "arguments": ARGS,
        "run_id": "run-1",
        "decision_id": "dec-1",
    }
    return issuer.mint(**{**params, **overrides})  # type: ignore[arg-type]


def test_valid_token_carries_user_agent_and_scope(
    issuer: TokenIssuer, verifier: TokenVerifier
) -> None:
    claims = verifier.authorize(mint(issuer), action="tickets.create", arguments=ARGS)
    assert (claims.subject, claims.agent, claims.scope) == (
        "lee.kowalski",
        "agent:eng-oncall",
        "tickets.create",
    )


def test_delegation_chain_is_preserved(issuer: TokenIssuer, verifier: TokenVerifier) -> None:
    token = mint(issuer, actors=["agent:deal-desk", "agent:foo"])
    assert verifier.verify(token).actors == ("agent:deal-desk", "agent:foo")


@pytest.mark.safety(
    "TOK-01",
    "A token obtained for one system is replayed against another",
    "Each connector accepts only tokens whose audience is itself",
)
def test_token_for_another_connector_is_rejected(
    issuer: TokenIssuer, verifier: TokenVerifier
) -> None:
    with pytest.raises(TokenError):
        verifier.verify(mint(issuer, audience="http://connectors/code"))


@pytest.mark.safety(
    "TOK-02",
    "A token for a read is used to perform a write on the same system",
    "A token names one action; the connector checks it on every tool",
)
def test_token_for_another_action_is_rejected(issuer: TokenIssuer, verifier: TokenVerifier) -> None:
    with pytest.raises(TokenError, match="tickets.create"):
        verifier.authorize(mint(issuer), action="tickets.close", arguments=ARGS)


@pytest.mark.safety(
    "TOK-03",
    "A token is used with arguments other than the ones that were decided",
    "The token carries a hash of the arguments; the connector recomputes it",
)
def test_changed_arguments_are_rejected(issuer: TokenIssuer, verifier: TokenVerifier) -> None:
    with pytest.raises(TokenError, match="arguments differ"):
        verifier.authorize(
            mint(issuer), action="tickets.create", arguments={**ARGS, "project": "security"}
        )


@pytest.mark.safety(
    "TOK-04",
    "A captured token is used later",
    "Tokens live for two minutes",
)
def test_expired_token_is_rejected(issuer: TokenIssuer, verifier: TokenVerifier) -> None:
    with pytest.raises(TokenError):
        verifier.verify(mint(issuer, ttl_seconds=-1))


@pytest.mark.safety(
    "TOK-05",
    "Someone mints their own token",
    "Connectors verify the signature against the token service's published keys only",
)
def test_token_from_another_issuer_key_is_rejected(verifier: TokenVerifier) -> None:
    rogue = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "k1"}), ISSUER)
    with pytest.raises(TokenError):
        verifier.verify(mint(rogue))


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "eyJhbGciOiJub25lIn0.e30."])
def test_garbage_is_rejected(verifier: TokenVerifier, garbage: str) -> None:
    with pytest.raises(TokenError):
        verifier.verify(garbage)


@pytest.mark.safety(
    "TOK-06",
    "The signing key leaks through the key endpoint",
    "Only the public half is published",
)
def test_jwks_never_exposes_the_private_key(issuer: TokenIssuer) -> None:
    assert all("d" not in key for key in issuer.jwks()["keys"])


def test_signing_key_is_created_once_and_reused(tmp_path: Path) -> None:
    path = tmp_path / "sts-key.json"
    first = TokenIssuer.from_file(path, ISSUER)
    second = TokenIssuer.from_file(path, ISSUER)
    assert first.jwks() == second.jwks()
    assert path.stat().st_mode & 0o777 == 0o600


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(),
    lambda children: st.lists(children) | st.dictionaries(st.text(), children),
    max_leaves=8,
)


@given(arguments=st.dictionaries(st.text(), json_values))
def test_args_hash_ignores_key_order(arguments: dict[str, object]) -> None:
    assert args_hash(arguments) == args_hash(dict(reversed(list(arguments.items()))))
