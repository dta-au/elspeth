"""A parked error must still match the producer that authorised its sink delivery."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from elspeth.contracts import Determinism, PipelineRow, RoutingMode
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.scheduler import SchedulerEventType
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import CheckpointSettings, RetrySettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    edges_table,
    node_states_table,
    routing_events_table,
    scheduler_events_table,
    transform_errors_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.test_aggregation_recovery import _CountingPassTransform, _LoadCountingSource
from tests.integration.pipeline.test_batch_flush_recovery_and_redaction import _audit, _crash_sequence, _pipeline, _resume
from tests.integration.pipeline.test_batch_reason_non_canonical import _NaNBatchTransform, _NaNRowTransform


class _ConvertedError(_CountingPassTransform):
    name = "converted_failure"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        self.process_calls += 1
        raise ConnectionError("temporary failure")


def _row_pipeline(tmp_path: Path, transform: _CountingPassTransform, sink: CollectSink) -> dict[str, Any]:
    transform.on_error = sink.name
    config = PipelineConfig(
        sources={"primary": as_source(_LoadCountingSource([{"value": 10}], on_success="source_out"))},
        transforms=[as_transform(transform)],
        sinks={"output": as_sink(CollectSink("output")), sink.name: as_sink(sink)},
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    return {
        "config": config,
        "graph": build_production_graph(config),
        "db": db,
        "checkpoint_mgr": checkpoints,
        "payload_store": FilesystemPayloadStore(tmp_path / "payloads"),
        "orchestrator": Orchestrator(
            db=db,
            checkpoint_manager=checkpoints,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        ),
    }


@pytest.mark.parametrize(
    ("damage", "producer"),
    [
        (damage, producer)
        for damage in ("intact", "destination", "text", "mode", "edge", "hash", "missing_ref", "state")
        for producer in ("row", "batch", "converted")
    ]
    + [("substitute_exception", "row"), ("substitute_verdict", "converted")],
)
def test_pending_transform_requires_its_original_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, producer: str, damage: str
) -> None:
    sink = CollectSink("quarantine")
    transform: _NaNBatchTransform | _CountingPassTransform
    if producer == "batch":
        transform = _NaNBatchTransform()
        env = _pipeline(tmp_path, transform, error_sink=sink)
        _crash_sequence([(RowProcessor, "_dispose_failed_flush", RowProcessor._dispose_failed_flush, True)], 1, monkeypatch)
    else:
        transform = _ConvertedError() if producer == "converted" else _NaNRowTransform()
        env = _row_pipeline(tmp_path, transform, sink)
        _crash_sequence(
            [(SinkFlushCoordinator, "flush_and_write_sinks", SinkFlushCoordinator.flush_and_write_sinks, False)], 1, monkeypatch
        )
    with pytest.raises(RuntimeError, match="injected crash"):
        env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
    # ConnectionError is converted only after exhausting the retry policy.
    expected_calls = RetrySettings().max_attempts if producer == "converted" else 1
    assert (transform.batch_calls if isinstance(transform, _NaNBatchTransform) else transform.process_calls) == expected_calls
    db = env["db"]
    with db.engine.begin() as conn:
        state = conn.execute(
            select(node_states_table)
            .join(routing_events_table, routing_events_table.c.state_id == node_states_table.c.state_id)
            .where(routing_events_table.c.mode == RoutingMode.DIVERT)
        ).one()
        run_id = state.run_id
        errors = conn.execute(select(transform_errors_table)).all()
        assert len(errors) == (3 if producer == "batch" else 1)
        # Damage a non-representative member in the batch case.
        error = next(row for row in errors if row.token_id != state.token_id) if producer == "batch" else errors[0]
        assert (error.error_details_json != state.error_json) == (producer == "converted")
        assert error.destination == sink.name
        if damage in ("destination", "text"):
            changes = {"destination": "output"} if damage == "destination" else {"error_details_json": '{"reason":"invalid_input"}'}
            mutation = transform_errors_table.update().where(transform_errors_table.c.error_id == error.error_id).values(**changes)
        elif damage in ("state", "substitute_exception", "substitute_verdict"):
            # A valid guard record and a returned verdict cannot replace each other.
            if damage == "substitute_exception":
                replacement = ExecutionError(exception="temporary failure", exception_type="ConnectionError", phase="transform_execution")
                text = canonical_json(replacement.to_dict())
            elif damage == "substitute_verdict":
                text = error.error_details_json
            else:
                text = "{}"
            mutation = node_states_table.update().where(node_states_table.c.state_id == state.state_id).values(error_json=text)
        elif damage != "intact":
            other_edge = conn.execute(
                select(edges_table.c.edge_id).where(edges_table.c.default_mode != RoutingMode.DIVERT).limit(1)
            ).scalar_one()
            route_changes = {
                "mode": {"mode": RoutingMode.MOVE.value},
                "edge": {"edge_id": other_edge},
                "hash": {"reason_hash": "0" * 64},
                "missing_ref": {"reason_ref": None},
            }
            mutation = (
                routing_events_table.update().where(routing_events_table.c.state_id == state.state_id).values(**route_changes[damage])
            )
        if damage != "intact":
            assert conn.execute(mutation).rowcount == 1
    assert _audit(db, run_id)["work_statuses"] == {"pending_sink"}
    assert not sink.results
    if damage == "intact":
        _resume(env, run_id)
        assert len(sink.results) == len(errors)
    else:
        with pytest.raises(AuditIntegrityError):
            _resume(env, run_id)
        assert not sink.results
        assert not _audit(db, run_id)["terminals"]
        with db.connection() as conn:
            claims = (
                select(func.count())
                .select_from(scheduler_events_table)
                .where(scheduler_events_table.c.event_type == SchedulerEventType.CLAIM_PENDING_SINK)
            )
            assert conn.execute(claims).scalar_one() == 0
    assert (transform.batch_calls if isinstance(transform, _NaNBatchTransform) else transform.process_calls) == expected_calls
