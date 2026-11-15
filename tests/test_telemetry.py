"""One request is one trace across processes, and the trace carries no content."""

from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from joserfc.jwk import ECKey
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg.types.json import Jsonb

from coworkers import telemetry, worker
from coworkers.agent.gateway import ActionGateway
from coworkers.config import get_settings
from coworkers.model import ScriptedModel, ToolCall, Turn
from coworkers.policy import PolicyEngine
from coworkers.store import queue
from coworkers.store.db import Pool
from coworkers.sts import TokenIssuer, TokenService

_EXPORTER = InMemorySpanExporter()
QUESTION = "is the email outage tracked? my cat is called Biscuit"
ARGUMENT = "email-delivery-outage-zx81"
RESULT = "ticket 4711 says the relay was misconfigured"


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    # The global provider can be set once per process; later calls are ignored.
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(_EXPORTER))
        trace.set_tracer_provider(provider)
    _EXPORTER.clear()
    yield _EXPORTER
    _EXPORTER.clear()


def by_name(exporter: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    return {span.name: span for span in exporter.get_finished_spans()}


async def _system(
    url: str, token: str, tool: str, arguments: Mapping[str, Any]
) -> tuple[str, bool]:
    return RESULT, False


@pytest.mark.safety(
    "TEL-01",
    "Questions, arguments, results or names leak into telemetry, which is widely readable",
    "Spans carry identifiers, action names, decisions and counts only",
)
async def test_one_request_is_one_trace_without_content(
    pool: Pool, spans: InMemorySpanExporter
) -> None:
    manifest = {
        "audience": "http://t",
        "url": "http://t/mcp",
        "data_class": "internal",
        "read_actions": ["search"],
        "tools": [{"name": "search", "description": "Search tickets", "parameters": {}}],
    }
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO sources (id, owner, manifest) VALUES ('tickets', 'team-it', %s)",
            (Jsonb(manifest),),
        )
        await conn.execute(
            "INSERT INTO grants (agent_id, source_id, requested_by, approved_by) "
            "VALUES ('eng-oncall', 'tickets', 'lee.kowalski', 'sam.owner')"
        )
        await conn.execute(
            "INSERT INTO agent_versions (agent_id, version, manifest, created_by) "
            "VALUES ('eng-oncall', 1, %s, 'lee.kowalski')",
            (Jsonb({"id": "eng-oncall", "home_channel": "team-eng-sre-core"}),),
        )

    # The surface: a span, and its context stored with the run.
    with telemetry.tracer.start_as_current_span("mattermost.message"):
        await queue.enqueue(
            pool,
            agent_id="eng-oncall",
            agent_version=1,
            event_key="event-1",
            principal="lee.kowalski",
            venue={"restricted": False, "channel_name": "incidents"},
            input={"text": QUESTION},
            trace_context=telemetry.carrier(),
        )

    # A worker, later and with no ambient context: it continues the trace from the run.
    issuer = TokenIssuer(ECKey.generate_key("P-256", parameters={"kid": "t"}), "http://sts")
    service = TokenService(pool, PolicyEngine.from_dir(Path("policies")), issuer)
    model = ScriptedModel(
        [
            Turn(tool_calls=(ToolCall("c0", "tickets.search", {"query": ARGUMENT}),)),
            Turn(text="Yes, it is tracked."),
        ]
    )
    run = await queue.claim(pool, worker=worker.WORKER, lease_seconds=30)
    assert run is not None
    await worker._traced(
        pool, get_settings(), lambda _: model, ActionGateway(pool, service, _system), run
    )

    found = by_name(spans)
    root, agent = found["mattermost.message"], found["invoke_agent eng-oncall"]
    tool = found["execute_tool tickets.search"]
    assert root.context and agent.context and agent.parent and tool.parent
    assert {s.context.trace_id for s in found.values() if s.context} == {root.context.trace_id}
    assert agent.parent.span_id == root.context.span_id
    assert tool.parent.span_id == agent.context.span_id
    assert found["chat scripted"].parent == tool.parent

    assert agent.attributes and tool.attributes
    assert agent.attributes["coworkers.run.id"] == str(run["id"])
    assert agent.attributes["coworkers.outcome"] == "done"
    assert tool.attributes["coworkers.decision.effect"] == "allow"
    assert tool.attributes["coworkers.decision.policies"] == ("platform.default.read",)
    assert telemetry.trace_id(run["trace_context"]) == format(root.context.trace_id, "032x")

    # Content and names stay out of telemetry: only identifiers, actions and counts.
    recorded = repr([(s.name, dict(s.attributes or {})) for s in found.values()])
    for secret in (QUESTION, "Biscuit", ARGUMENT, RESULT, "lee.kowalski", "Yes, it is tracked"):
        assert secret not in recorded


def test_only_requests_that_belong_to_a_run_are_traced() -> None:
    assert telemetry.untraced({"type": "http", "headers": [(b"accept", b"text/html")]})
    assert not telemetry.untraced({"type": "http", "headers": [(b"traceparent", b"00-a-b-01")]})


def test_a_run_without_a_trace_has_no_trace_id() -> None:
    assert telemetry.trace_id({}) is None
    assert telemetry.trace_id(None) is None


def test_the_dashboard_reads_only_metrics_the_platform_emits() -> None:
    """A renamed instrument would leave a panel silently empty, so the shipped dashboard is
    checked against the instruments defined in ``telemetry``."""
    import json
    import re

    dashboard = json.loads(Path("deploy/grafana/coworkers.json").read_text())
    exprs = [t["expr"] for p in dashboard["panels"] for t in p.get("targets", []) if "expr" in t]
    used = {
        re.sub(r"(_seconds)?(_total|_bucket|_sum|_count)$", "", name)
        for e in exprs
        for name in re.findall(r"\b((?:coworkers|gen_ai)_[a-z_]+)[{\[]", e)  # metrics, not labels
    }
    source = Path(telemetry.__file__).read_text()
    emitted = {n.replace(".", "_") for n in re.findall(r'create_\w+\(\s*"([^"]+)"', source)}
    assert used, "the dashboard queries none of the platform's metrics"
    assert used <= emitted, f"not emitted by the platform: {sorted(used - emitted)}"
    assert len({p["id"] for p in dashboard["panels"]}) == len(dashboard["panels"])
