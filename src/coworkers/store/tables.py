"""The platform's tables, described for the query builder.

``schema.sql`` creates and migrates the tables; this module only describes them so that every
query is built from these objects instead of SQL text. ``tests/test_tables.py`` compares the
two against a live database, so a column added to one and not the other fails a test.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    ColumnElement,
    Identity,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    and_,
    func,
    or_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REAL, TIMESTAMP, UUID

metadata = MetaData()


def _at(name: str, *, nullable: bool = True, default: bool = False) -> Column[object]:
    return Column(
        name,
        TIMESTAMP(timezone=True),
        nullable=nullable,
        server_default=func.now() if default else None,
    )


def _uuid_pk() -> Column[object]:
    return Column("id", UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())


agents = Table(
    "agents",
    metadata,
    Column("id", Text, primary_key=True),
    Column("home_channel", Text, nullable=False),
    Column("sponsor", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="draft"),
    Column("bot_user_id", Text, unique=True),
    Column("published_version", Integer),
    _at("created_at", nullable=False, default=True),
    _at("last_used_at"),
    Column("provisioned_version", Integer),
    Column("provision_error", Text),
)

agent_versions = Table(
    "agent_versions",
    metadata,
    Column("agent_id", Text, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("manifest", JSONB, nullable=False),
    Column("created_by", Text, nullable=False),
    _at("created_at", nullable=False, default=True),
    Column("approved_by", Text),
    _at("approved_at"),
)

bot_credentials = Table(
    "bot_credentials",
    metadata,
    Column("agent_id", Text, primary_key=True),
    Column("token_enc", LargeBinary, nullable=False),
    _at("rotated_at", nullable=False, default=True),
)

sources = Table(
    "sources",
    metadata,
    Column("id", Text, primary_key=True),
    Column("owner", Text, nullable=False),
    Column("manifest", JSONB, nullable=False),
    Column("healthy", Boolean),
    _at("checked_at"),
)

grants = Table(
    "grants",
    metadata,
    _uuid_pk(),
    Column("agent_id", Text, nullable=False),
    Column("source_id", Text, nullable=False),
    Column("action", Text),
    Column("scope", JSONB, nullable=False, server_default="{}"),
    Column("requested_by", Text, nullable=False),
    Column("approved_by", Text),
    _at("expires_at"),
    _at("revoked_at"),
    _at("created_at", nullable=False, default=True),
    Column("note", Text),
    _at("decided_at"),
)

runs = Table(
    "runs",
    metadata,
    _uuid_pk(),
    Column("agent_id", Text, nullable=False),
    Column("agent_version", Integer, nullable=False),
    Column("event_key", Text, nullable=False, unique=True),
    Column("principal", Text, nullable=False),
    Column("actor_chain", ARRAY(Text), nullable=False, server_default="{}"),
    Column("venue", JSONB, nullable=False),
    Column("input", JSONB, nullable=False),
    Column("state", Text, nullable=False, server_default="queued"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("locked_by", Text),
    _at("locked_until"),
    Column("trace_context", JSONB, nullable=False, server_default="{}"),
    Column("usage", JSONB, nullable=False, server_default="{}"),
    Column("error", Text),
    _at("created_at", nullable=False, default=True),
    _at("finished_at"),
    _at("started_at"),
)

run_steps = Table(
    "run_steps",
    metadata,
    Column("run_id", UUID(as_uuid=True), primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("message", JSONB, nullable=False),
    _at("created_at", nullable=False, default=True),
)

approvals = Table(
    "approvals",
    metadata,
    _uuid_pk(),
    Column("run_id", UUID(as_uuid=True), nullable=False),
    Column("call_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("arguments", JSONB, nullable=False),
    Column("args_sha256", Text, nullable=False),
    Column("approver", Text, nullable=False),
    Column("decided_by", Text),
    Column("decision", Text),
    _at("decided_at"),
    _at("created_at", nullable=False, default=True),
    _at("posted_at"),
)

actions = Table(
    "actions",
    metadata,
    Column("run_id", UUID(as_uuid=True), primary_key=True),
    Column("call_id", Text, primary_key=True),
    Column("action", Text, nullable=False),
    Column("decision_id", UUID(as_uuid=True), nullable=False),
    Column("result", JSONB),
    _at("created_at", nullable=False, default=True),
)

audit_events = Table(
    "audit_events",
    metadata,
    Column("seq", BigInteger, Identity(always=True), primary_key=True),
    _at("at", nullable=False, default=True),
    Column("kind", Text, nullable=False),
    Column("principal", Text),
    Column("agent_id", Text),
    Column("run_id", UUID(as_uuid=True)),
    Column("detail", JSONB, nullable=False),
    Column("prev_hash", Text, nullable=False),
    Column("hash", Text, nullable=False),
)

outbox = Table(
    "outbox",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("run_id", UUID(as_uuid=True), nullable=False),
    Column("kind", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    _at("created_at", nullable=False, default=True),
    _at("delivered_at"),
    _at("retry_at"),
)

console_sessions = Table(
    "console_sessions",
    metadata,
    Column("id_hash", Text, primary_key=True),
    Column("username", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("groups", JSONB, nullable=False),
    Column("id_token", Text, nullable=False),
    Column("csrf", Text, nullable=False),
    _at("created_at", nullable=False, default=True),
    _at("expires_at", nullable=False),
)

agent_index = Table(
    "agent_index",
    metadata,
    Column("agent_id", Text, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("model", Text, nullable=False),
    Column("embedding", ARRAY(REAL), nullable=False),
)


def live_grant() -> ColumnElement[bool]:
    """A grant that was approved and is neither revoked nor expired."""
    return and_(
        grants.c.approved_by.is_not(None),
        grants.c.revoked_at.is_(None),
        or_(grants.c.expires_at.is_(None), grants.c.expires_at > func.now()),
    )
