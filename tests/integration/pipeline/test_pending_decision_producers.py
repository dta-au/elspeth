"""Compare sink-bound engine results with the decisions actually written by each producer."""

from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import NodeType, RoutingMode, RowResult, TerminalOutcome
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    batch_members_table,
    node_states_table,
    nodes_table,
    routing_events_table,
    transform_errors_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.executors.aggregation import AggregationExecutor
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, outcomes
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.orchestrator.test_quarantine_routing import QuarantineSource
from tests.integration.pipeline.test_aggregation_recovery import _FailBatchTransform
from tests.integration.pipeline.test_batch_flush_recovery_and_redaction import _crash_sequence, _pipeline, _resume, _run_id
from tests.integration.pipeline.test_batch_reason_non_canonical import _NaNRowTransform
from tests.integration.pipeline.test_expand_width_fence import _UNBOUND_YAML, _build_and_run
from tests.integration.pipeline.test_retry import CollidingOutputTransform, _build_retry_exhaustion_pipeline
from tests.integration.test_gate_on_error_policy import _run_real_csv_gate_pipeline


@pytest.fixture
def handoffs(monkeypatch: pytest.MonkeyPatch) -> dict[str, RowResult]:
    """Capture the actual scheduler-backed results at outcome accumulation, before sink delivery."""
    results: dict[str, RowResult] = {}
    require = outcomes._require_sink_name

    def observe(result: RowResult) -> str:
        name = require(result)
        results[result.token.token_id] = result
        return name

    monkeypatch.setattr(outcomes, "_require_sink_name", observe)
    return results


@pytest.mark.parametrize("case", ["returned", "exhausted", "contract"])
def test_transform_decision_names_exact_error_and_attempt(tmp_path: Path, handoffs: dict[str, RowResult], case: str) -> None:
    transform = {"returned": _NaNRowTransform(), "contract": CollidingOutputTransform({}), "exhausted": None}[case]
    _, plugin, _, graph, settings, config = _build_retry_exhaustion_pipeline(on_error="quarantine", transform=transform)
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
        with db.connection() as conn:
            error = conn.execute(select(transform_errors_table)).one()
            states = conn.execute(
                select(node_states_table).where(node_states_table.c.node_id == plugin.node_id).order_by(node_states_table.c.attempt)
            ).all()
            diverted = conn.execute(
                select(routing_events_table.c.state_id).where(routing_events_table.c.mode == RoutingMode.DIVERT)
            ).scalar_one()
    assert [state.attempt for state in states] == ([0, 1] if case == "exhausted" else [0])
    assert diverted == states[-1].state_id
    kind = PendingDecisionKind.TRANSFORM_ERROR if case == "returned" else PendingDecisionKind.TRANSFORM_EXCEPTION
    assert handoffs[error.token_id].pending_decision == PendingDecisionRef(kind, error.error_id, diverted)


@pytest.mark.parametrize("resume", [False, True])
def test_batch_decision_covers_every_member(
    tmp_path: Path, handoffs: dict[str, RowResult], monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    transform = _FailBatchTransform()
    env = _pipeline(tmp_path, transform, error_sink=CollectSink("quarantine"))
    db = env["db"]
    try:
        if resume:
            _crash_sequence([(AggregationExecutor, "execute_flush", AggregationExecutor.execute_flush, True)], 1, monkeypatch)
            with pytest.raises(RuntimeError, match="injected crash"):
                env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
            _resume(env, _run_id(db))
        else:
            env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
        with db.connection() as conn:
            members = conn.execute(select(batch_members_table.c.token_id, batch_members_table.c.batch_id)).all()
        assert transform.batch_calls == 1
        assert len(members) == len(handoffs) == 3
        for token_id, batch_id in members:
            assert handoffs[token_id].pending_decision == PendingDecisionRef(PendingDecisionKind.BATCH, batch_id)
    finally:
        db.close()


@pytest.mark.parametrize("kind", [PendingDecisionKind.GATE_DIVERT, PendingDecisionKind.SOURCE_QUARANTINE])
def test_diversion_names_its_routing_event(tmp_path: Path, handoffs: dict[str, RowResult], kind: PendingDecisionKind) -> None:
    if kind == PendingDecisionKind.GATE_DIVERT:
        _, _, db, *_ = _run_real_csv_gate_pipeline(tmp_path, on_error="gate_errors")
    else:
        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        if kind == PendingDecisionKind.SOURCE_QUARANTINE:
            config = PipelineConfig(
                sources={"primary": as_source(QuarantineSource([], [({"id": 1}, "bad value")]))},
                transforms=[],
                sinks={name: as_sink(CollectSink(name)) for name in ("default", "quarantine")},
            )
            Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
        with db.connection() as conn:
            token_id, event_id = conn.execute(
                select(node_states_table.c.token_id, routing_events_table.c.event_id)
                .join(routing_events_table, routing_events_table.c.state_id == node_states_table.c.state_id)
                .where(routing_events_table.c.mode == RoutingMode.DIVERT)
            ).one()
        assert handoffs[token_id].pending_decision == PendingDecisionRef(kind, event_id)
        if kind == PendingDecisionKind.SOURCE_QUARANTINE:
            assert handoffs[token_id].error is None
        else:
            (success,) = (item for item in handoffs.values() if item.outcome == TerminalOutcome.SUCCESS)
            assert success.pending_decision is None
    finally:
        db.close()


def test_width_refusal_names_the_successful_opener(tmp_path: Path, handoffs: dict[str, RowResult]) -> None:
    yaml = (
        _UNBOUND_YAML.replace("on_error: discard", "on_error: errors")
        + """
  errors:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}.errors
      format: jsonl
      schema: {{mode: observed}}
"""
    )
    db_path, _, rows = _build_and_run(tmp_path, yaml)
    assert len(rows) == 2
    (refusal,) = (item for item in handoffs.values() if item.outcome == TerminalOutcome.FAILURE)
    with LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False) as db, db.connection() as conn:
        opener = conn.execute(
            select(node_states_table)
            .join(nodes_table, node_states_table.c.node_id == nodes_table.c.node_id)
            .where(node_states_table.c.token_id == refusal.token.token_id, nodes_table.c.node_type == NodeType.TRANSFORM)
        ).one()
    assert opener.status == "completed"
    assert refusal.pending_decision == PendingDecisionRef(PendingDecisionKind.EXPANSION_REFUSAL, opener.state_id)
