"""Delegation tokens: one short-lived JWT per action.

Shaped after OAuth 2.0 Token Exchange (RFC 8693): ``sub`` is the person, ``act`` is the
agent acting for them (nested when one agent delegated to another), ``aud`` is the single
connector the token is good for and ``scope`` the single action. ``args_sha256`` binds the
token to the exact arguments that were decided or approved.

No decision, no token; no token, no action.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import ECKey, KeySet

ALGORITHM = "ES256"
DEFAULT_TTL_SECONDS = 120


class TokenError(Exception):
    """The token is missing, malformed, expired, or not meant for this use."""


@dataclass(frozen=True)
class Claims:
    subject: str
    actors: tuple[str, ...]
    """Acting agent first, then whoever delegated to it."""
    audience: str
    scope: str
    args_sha256: str
    run_id: str
    decision_id: str
    expires_at: int
    token_id: str

    @property
    def agent(self) -> str:
        return self.actors[0]


def args_hash(arguments: Mapping[str, Any]) -> str:
    """Hash of the canonical JSON form, so key order and spacing cannot change it."""
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class TokenIssuer:
    def __init__(self, key: ECKey, issuer: str) -> None:
        self._key = key
        self.issuer = issuer

    @classmethod
    def from_file(cls, path: Path, issuer: str) -> TokenIssuer:
        """Load the signing key, creating it on first use."""
        if path.exists():
            key = ECKey.import_key(json.loads(path.read_text()))
        else:
            key = ECKey.generate_key("P-256", parameters={"kid": uuid.uuid4().hex})
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(key.as_dict(private=True)))
            path.chmod(0o600)
        return cls(key, issuer)

    def jwks(self) -> dict[str, Any]:
        """Public keys only; connectors fetch this to verify tokens."""
        return {"keys": [self._key.as_dict(private=False)]}

    def mint(
        self,
        *,
        subject: str,
        actors: Sequence[str],
        audience: str,
        scope: str,
        arguments: Mapping[str, Any],
        run_id: str,
        decision_id: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> str:
        if not actors:
            raise ValueError("a delegation token needs an acting agent")
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "sub": subject,
            "act": _nest(actors),
            "aud": audience,
            "scope": scope,
            "args_sha256": args_hash(arguments),
            "run_id": run_id,
            "decision_id": decision_id,
            "iat": now,
            "exp": now + ttl_seconds,
            "jti": uuid.uuid4().hex,
        }
        header = {"alg": ALGORITHM, "kid": self._key.kid}
        return jwt.encode(header, claims, self._key)


class TokenVerifier:
    """What a connector runs on every call."""

    def __init__(self, jwks: Mapping[str, Any], *, issuer: str, audience: str) -> None:
        self._keys = KeySet.import_key_set(dict(jwks))  # type: ignore[arg-type]
        self._issuer = issuer
        self._audience = audience

    def verify(self, token: str) -> Claims:
        try:
            decoded = jwt.decode(token, self._keys, algorithms=[ALGORITHM])
            jwt.JWTClaimsRegistry(
                iss={"essential": True, "value": self._issuer},
                aud={"essential": True, "value": self._audience},
                exp={"essential": True},
                sub={"essential": True},
            ).validate(decoded.claims)
            c = decoded.claims
            return Claims(
                subject=c["sub"],
                actors=_unnest(c["act"]),
                audience=c["aud"],
                scope=c["scope"],
                args_sha256=c["args_sha256"],
                run_id=c["run_id"],
                decision_id=c["decision_id"],
                expires_at=c["exp"],
                token_id=c["jti"],
            )
        except (JoseError, KeyError, TypeError, ValueError) as exc:
            raise TokenError(str(exc) or type(exc).__name__) from exc

    def authorize(self, token: str, *, action: str, arguments: Mapping[str, Any]) -> Claims:
        """Verify the token and that it covers exactly this action with these arguments."""
        claims = self.verify(token)
        if claims.scope != action:
            raise TokenError(f"token is for {claims.scope!r}, not {action!r}")
        if claims.args_sha256 != args_hash(arguments):
            raise TokenError("arguments differ from the ones that were decided")
        return claims


def _nest(actors: Sequence[str]) -> dict[str, Any]:
    nested: dict[str, Any] | None = None
    for actor in reversed(actors):
        nested = {"sub": actor, **({"act": nested} if nested else {})}
    assert nested is not None
    return nested


def _unnest(act: Any) -> tuple[str, ...]:
    actors: list[str] = []
    while act:
        actors.append(act["sub"])
        act = act.get("act")
    if not actors:
        raise ValueError("token has no actor")
    return tuple(actors)
