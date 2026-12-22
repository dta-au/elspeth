"""Transform failures must leave one recorded reason across live and resumed disposition."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import Connection, select

from elspeth.contracts import Determinism, PipelineRow, RoutingMode, RowResult, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import AuditIntegrityError, TransformErrorCategory, TransformErrorReason
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_store import PayloadStore
from elspeth.contracts.run_result import RunResult
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    batch_members_table,
    batches_table,
    node_states_table,
    routing_events_table,
    rows_table,
    runs_table,
    token_outcomes_table,
    token_work_items_table,
    transform_errors_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.executors.aggregation import AggregationExecutor
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.engine.scheduler_drain import SchedulerDrainCoordinator
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.test_aggregation_recovery import _CountingPassTransform, _FailBatchTransform, _LoadCountingSource
from tests.integration.pipeline.test_batch_flush_recovery_and_redaction import _audit, _crash_sequence, _pipeline, _resume, _run_id

_CASES = ["nan", "integer", "unprintable", "surrogate", "size", "depth", "early", "late", "secret"]


@dataclass(frozen=True)
class _EchoField:
    """A plugin echoes a row value where a field name would normally go."""

    value: Any


def _reason(kind: str | _EchoField, category: TransformErrorCategory) -> TransformErrorReason:
    if isinstance(kind, _EchoField):
        return {"reason": category, "field": kind.value}
    if kind in ("early", "late"):
        response = {str(i): [float("nan")] * 512 for i in range(8)}
        if kind == "early":
            return {"reason": category, "response": response}
        return {"response": response, "reason": category}
    if kind == "secret":
        return {"reason": category, "response": {"item": {"password": "synthetic"}}}
    detail: Any
    if kind == "depth":
        detail = 1
        for _ in range(33):
            detail = [detail]
    else:
        detail = {"nan": float("nan"), "integer": 2**53, "unprintable": 10**5000, "surrogate": "\ud800", "size": [1] * 513}[kind]
    return {"reason": category, "detail": detail}


class _NaNBatchTransform(_FailBatchTransform):
    name = "nan_batch_failure"
    determinism = Determinism.DETERMINISTIC
    kind: str | _EchoField = "nan"

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
            return TransformResult.error(_reason(self.kind, "batch_failed"))
        return super().process(row, ctx)


class _NaNRowTransform(_CountingPassTransform):
    name = "nan_row_failure"
    determinism = Determinism.DETERMINISTIC
    kind: str | _EchoField = "nan"

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        self.process_calls += 1
        categories: tuple[TransformErrorCategory, ...] = ("validation_failed", "invalid_input", "api_error")
        return TransformResult.error(_reason(self.kind, categories[self.process_calls - 1]))


def _assert_disposition(result: RunResult, on_error: str) -> None:
    if on_error == "discard":
        assert result.status == RunStatus.COMPLETED_WITH_FAILURES
        assert result.rows_quarantined == 3
    else:
        assert result.status == RunStatus.FAILED
        assert result.rows_routed_failure == 3


def _assert_recorded_reason(conn: Connection, state_id: str, text: str, divert_store: PayloadStore | None, kind: str | _EchoField) -> None:
    envelope = json.loads(text)
    if isinstance(kind, _EchoField):
        assert "field" in envelope or envelope["__non_canonical__"] is True
    elif kind == "secret":
        assert envelope["response"] == {"item": {"password": "<redacted-secret>"}}
        assert "synthetic" not in text
    elif kind in ("size", "depth"):
        detail: Any = {"__evidence_redacted__": "width", "path": "/detail"}
        if kind == "depth":
            detail = {"__evidence_redacted__": "depth", "path": "/detail" + "/0" * 32}
            for _ in range(32):
                detail = [detail]
        assert envelope == {"reason": envelope["reason"], "detail": detail}
    elif kind in ("early", "late"):
        assert envelope == {"reason": envelope["reason"], "response": {"__evidence_redacted__": "budget", "path": "/response"}}
    else:
        assert set(envelope) == {"__non_canonical__", "representation", "serialization_error", "reason"}
        assert envelope["__non_canonical__"] is True
        assert envelope["representation"] == "unavailable"
        assert envelope["serialization_error"]
    route = conn.execute(
        select(routing_events_table.c.reason_ref, routing_events_table.c.reason_hash)
        .where(routing_events_table.c.state_id == state_id)
        .where(routing_events_table.c.mode == RoutingMode.DIVERT)
    ).one_or_none()
    if divert_store is None:
        assert route is None
    else:
        assert route is not None
        assert route.reason_ref == route.reason_hash == sha256(text.encode("utf-8")).hexdigest()
        assert divert_store.retrieve(route.reason_ref) == text.encode("utf-8")


def _assert_resolved_batch(db: LandscapeDB, run_id: str, kind: str | _EchoField, *, divert_store: PayloadStore | None = None) -> None:
    audit = _audit(db, run_id)
    assert audit["batch_statuses"] == ["failed"]
    assert audit["work_statuses"] == {"terminal"}
    assert audit["transform_error_count"] == 3
    with db.connection() as conn:
        members = set(conn.execute(select(batch_members_table.c.token_id).where(batch_members_table.c.run_id == run_id)).scalars())
        flush = conn.execute(
            select(node_states_table.c.state_id, node_states_table.c.status, node_states_table.c.error_json)
            .join(batches_table, batches_table.c.aggregation_state_id == node_states_table.c.state_id)
            .where(batches_table.c.run_id == run_id)
        ).one()
        errors = conn.execute(
            select(transform_errors_table.c.token_id, transform_errors_table.c.error_details_json).where(
                transform_errors_table.c.run_id == run_id
            )
        ).all()
        _assert_recorded_reason(conn, flush.state_id, flush.error_json, divert_store, kind)
        assert json.loads(flush.error_json)["reason"] == "batch_failed"
        hashes = conn.execute(
            select(token_outcomes_table.c.error_hash, token_outcomes_table.c.outcome)
            .where(token_outcomes_table.c.run_id == run_id)
            .where(token_outcomes_table.c.completed == 1)
        ).all()
        assert [(digest, outcome) for digest, outcome in hashes] == [(sha256(flush.error_json.encode()).hexdigest()[:16], "failure")] * 3

    assert len(members) == len(audit["terminals"]) == 3
    assert {token_id for token_id, _path, _sink in audit["terminals"]} == members
    expected = ("quarantined_at_source", None) if divert_store is None else ("on_error_routed", "quarantine")
    assert {(path, sink) for _tid, path, sink in audit["terminals"]} == {expected}
    if divert_store is not None:
        _assert_row_handoffs(db, run_id)
    assert flush.status == "failed"
    assert {error.token_id for error in errors} == members
    assert {error.error_details_json for error in errors} == {flush.error_json}


@pytest.mark.timeout(180)
@pytest.mark.parametrize("on_error", ["discard", "quarantine"])
@pytest.mark.parametrize("kind", _CASES)
def test_batch_reason_does_not_abort_the_run(tmp_path: Path, on_error: str, kind: str) -> None:
    _check_batch_reason(tmp_path, on_error, kind)


def _check_batch_reason(tmp_path: Path, on_error: str, kind: str | _EchoField) -> None:
    error_sink = CollectSink("quarantine") if on_error == "quarantine" else None
    transform = _NaNBatchTransform()
    transform.kind = kind
    env = _pipeline(tmp_path, transform, error_sink=error_sink)
    result = env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])

    _assert_disposition(result, on_error)
    assert transform.batch_calls == 1
    _assert_resolved_batch(env["db"], _run_id(env["db"]), kind, divert_store=env["payload_store"] if error_sink is not None else None)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("on_error", ["discard", "quarantine"])
@pytest.mark.parametrize("kind", _CASES)
def test_batch_reason_survives_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_error: str, kind: str) -> None:
    transform = _NaNBatchTransform()
    transform.kind = kind
    error_sink = CollectSink("quarantine") if on_error == "quarantine" else None
    env = _pipeline(tmp_path, transform, error_sink=error_sink)
    _crash_sequence([(AggregationExecutor, "execute_flush", AggregationExecutor.execute_flush, True)], 1, monkeypatch)
    with pytest.raises(RuntimeError, match="injected crash"):
        env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])

    run_id = _run_id(env["db"])
    audit = _audit(env["db"], run_id)
    assert audit["batch_statuses"] == ["failed"]
    assert audit["transform_error_count"] == 3
    assert audit["work_statuses"] == {"blocked"}
    assert audit["terminals"] == []

    result = _resume(env, run_id)
    _assert_disposition(result, on_error)
    assert transform.batch_calls == 1
    assert env["source"].load_invocations == 1
    if error_sink is not None:
        assert error_sink.results == [{"value": 10}, {"value": 20}, {"value": 30}]
    _assert_resolved_batch(env["db"], run_id, kind, divert_store=env["payload_store"] if error_sink is not None else None)


@pytest.mark.parametrize("kind", ["malformed-envelope", "earlier-release", "missing-category"])
def test_resume_refuses_corrupt_failed_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    transform = _NaNBatchTransform()
    env = _pipeline(tmp_path, transform, error_sink=None)
    _crash_sequence([(AggregationExecutor, "execute_flush", AggregationExecutor.execute_flush, True)], 1, monkeypatch)
    with pytest.raises(RuntimeError, match="injected crash"):
        env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
    db = env["db"]
    run_id = _run_id(db)
    if kind == "earlier-release":
        forged = '{"__non_canonical__":true,"repr":"old row detail","serialization_error":"old serializer detail"}'
    elif kind == "missing-category":
        forged = '{"__non_canonical__":true,"representation":"unavailable","serialization_error":"SerializationError: detail withheld"}'
    else:
        forged = '{"__non_canonical__":true,"reason":"batch_failed"}'
    with db.engine.begin() as conn:
        assert (
            conn.execute(node_states_table.update().where(node_states_table.c.status == "failed").values(error_json=forged)).rowcount == 1
        )
        assert conn.execute(transform_errors_table.update().values(error_details_json=forged)).rowcount == 3
    with pytest.raises(AuditIntegrityError) as caught:
        _resume(env, run_id)
    if kind == "earlier-release":
        # New contract with no base red. Keep the other cases collectable on 8eaae0213c.
        from elspeth.contracts.errors import EarlierReleaseTransformVerdictError

        assert type(caught.value) is EarlierReleaseTransformVerdictError
        assert caught.value.code == "earlier_release_transform_verdict"
    else:
        assert type(caught.value) is AuditIntegrityError
    assert transform.batch_calls == 1
    audit = _audit(db, run_id)
    assert audit["terminals"] == []
    assert "pending_sink" not in audit["work_statuses"]


@pytest.mark.timeout(180)
@pytest.mark.parametrize("damage", ["reason_hash", "reason_ref", "missing_ref", "matching_wrong_pair"])
def test_resume_refuses_mismatched_divert_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    transform = _NaNBatchTransform()
    error_sink = CollectSink("quarantine")
    env = _pipeline(tmp_path, transform, error_sink=error_sink)
    _crash_sequence([(AggregationExecutor, "execute_flush", AggregationExecutor.execute_flush, True)], 1, monkeypatch)
    with pytest.raises(RuntimeError, match="injected crash"):
        env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])

    db = env["db"]
    run_id = _run_id(db)
    before = _audit(db, run_id)
    assert before["batch_statuses"] == ["failed"]
    assert before["transform_error_count"] == 3
    assert before["work_statuses"] == {"blocked"}
    assert before["terminals"] == []
    with db.connection() as conn:
        mode = conn.execute(select(runs_table.c.payload_mode).where(runs_table.c.run_id == run_id)).scalar_one()
        assert mode == PayloadRunMode.RUNNABLE
        route = conn.execute(
            select(
                routing_events_table.c.event_id,
                routing_events_table.c.reason_hash,
                routing_events_table.c.reason_ref,
                node_states_table.c.error_json,
            )
            .select_from(routing_events_table)
            .join(node_states_table, node_states_table.c.state_id == routing_events_table.c.state_id)
            .join(batches_table, batches_table.c.aggregation_state_id == node_states_table.c.state_id)
            .where(batches_table.c.run_id == run_id, routing_events_table.c.mode == RoutingMode.DIVERT)
        ).one()
        # A different real payload keeps both the digest syntax and the referenced file valid.
        other = conn.execute(
            select(rows_table.c.source_data_ref).where(rows_table.c.run_id == run_id).order_by(rows_table.c.ingest_sequence).limit(1)
        ).scalar_one()
    store = env["payload_store"]
    recorded = route.error_json.encode("utf-8")
    assert route.reason_hash == route.reason_ref == sha256(recorded).hexdigest()
    assert store.retrieve(route.reason_ref) == recorded
    assert other is not None and other != route.reason_ref
    assert sha256(store.retrieve(other)).hexdigest() == other
    changes = {
        "reason_hash": {"reason_hash": other},
        "reason_ref": {"reason_ref": other},
        "missing_ref": {"reason_ref": None},
        "matching_wrong_pair": {"reason_hash": other, "reason_ref": other},
    }
    with db.engine.begin() as conn:
        statement = routing_events_table.update().where(routing_events_table.c.event_id == route.event_id).values(changes[damage])
        assert conn.execute(statement).rowcount == 1

    with pytest.raises(AuditIntegrityError):
        _resume(env, run_id)
    assert transform.batch_calls == env["source"].load_invocations == 1
    assert error_sink.results == env["output_sink"].results == []
    assert _audit(db, run_id) == before


def _assert_row_handoffs(db: LandscapeDB, run_id: str) -> dict[str, str]:
    with db.connection() as conn:
        handoffs = conn.execute(
            select(
                token_work_items_table.c.token_id,
                token_work_items_table.c.pending_error_message,
                token_work_items_table.c.pending_error_hash,
                transform_errors_table.c.error_details_json,
            )
            .join(transform_errors_table, token_work_items_table.c.token_id == transform_errors_table.c.token_id)
            .where(token_work_items_table.c.run_id == run_id)
        ).all()
        assert len(handoffs) == 3
        hashes = {}
        for token_id, message, digest, recorded in handoffs:
            assert message == recorded
            assert digest == sha256(recorded.encode()).hexdigest()[:16]
            hashes[token_id] = digest
        return hashes


def _observe_replay(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    replayed: list[str] = []
    original = SchedulerDrainCoordinator.row_result_from_pending_sink

    def observe(drain: SchedulerDrainCoordinator, scheduled: TokenWorkItem) -> RowResult:
        result = original(drain, scheduled)
        assert result.error is not None
        assert result.error.exception_type == "ResumedPendingSink"
        assert result.error.message == scheduled.pending_error_message
        assert result.authoritative_error_hash == scheduled.pending_error_hash
        replayed.append(scheduled.token_id)
        return result

    monkeypatch.setattr(SchedulerDrainCoordinator, "row_result_from_pending_sink", observe)
    return replayed


@pytest.mark.timeout(180)
@pytest.mark.parametrize("on_error", ["discard", "quarantine"])
@pytest.mark.parametrize("resume", [False, True], ids=["live", "resume"])
@pytest.mark.parametrize("kind", _CASES)
def test_row_reason_survives_disposition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_error: str, resume: bool, kind: str) -> None:
    _check_row_reason(tmp_path, monkeypatch, on_error, resume, kind)


def _check_row_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_error: str, resume: bool, kind: str | _EchoField) -> None:
    rows = [{"value": 10}, {"value": 20}, {"value": 30}]
    source = _LoadCountingSource(rows, on_success="source_out")
    transform = _NaNRowTransform()
    transform.kind = kind
    transform.on_error = on_error
    sinks = {"output": as_sink(CollectSink("output"))}
    error_sink = CollectSink("quarantine") if on_error == "quarantine" else None
    if error_sink is not None:
        sinks[error_sink.name] = as_sink(error_sink)
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[as_transform(transform)], sinks=sinks)
    graph = build_production_graph(config)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    store = FilesystemPayloadStore(tmp_path / "payloads")
    orchestrator = Orchestrator(
        db=db,
        checkpoint_manager=checkpoints,
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    )
    live_hashes = None
    if resume:
        # At EOF each row has a durable disposition. Discards are terminal and named routes await sink delivery.
        _crash_sequence(
            [(SinkFlushCoordinator, "flush_and_write_sinks", SinkFlushCoordinator.flush_and_write_sinks, False)], 1, monkeypatch
        )
        with pytest.raises(RuntimeError, match="injected crash"):
            orchestrator.run(config, graph=graph, payload_store=store)
        with db.connection() as conn:
            run_id = conn.execute(select(transform_errors_table.c.run_id).distinct()).scalar_one()
        before = _audit(db, run_id)
        assert before["transform_error_count"] == transform.process_calls == 3
        assert before["work_statuses"] == ({"failed"} if error_sink is None else {"pending_sink"})
        if error_sink is None:
            assert len(before["terminals"]) == 3
        else:
            live_hashes = _assert_row_handoffs(db, run_id)
        replayed = _observe_replay(monkeypatch)
        result = _resume(
            {
                "db": db,
                "checkpoint_mgr": checkpoints,
                "graph": graph,
                "config": config,
                "payload_store": store,
                "orchestrator": orchestrator,
            },
            run_id,
        )
        assert result.run_id == run_id
        if error_sink is not None:
            assert len(set(replayed)) == 3
    else:
        result = orchestrator.run(config, graph=graph, payload_store=store)

    _assert_disposition(result, on_error)
    assert source.load_invocations == 1
    assert transform.process_calls == 3
    if error_sink is not None:
        _assert_row_handoffs(db, result.run_id)
        # Sink writes are grouped by error hash, so distinct reasons can reorder the rows.
        assert sorted(error_sink.results, key=lambda row: row["value"]) == rows
    audit = _audit(db, result.run_id)
    assert audit["work_statuses"] == ({"failed"} if error_sink is None else {"terminal"})
    assert audit["transform_error_count"] == len(audit["terminals"]) == 3
    with db.connection() as conn:
        states = conn.execute(
            select(node_states_table.c.token_id, node_states_table.c.state_id, node_states_table.c.error_json)
            .where(node_states_table.c.run_id == result.run_id)
            .where(node_states_table.c.node_id == transform.node_id)
            .where(node_states_table.c.status == "failed")
        ).all()
        errors = {
            item.token_id: item.error_details_json
            for item in conn.execute(
                select(transform_errors_table.c.token_id, transform_errors_table.c.error_details_json)
                .where(transform_errors_table.c.run_id == result.run_id)
                .where(transform_errors_table.c.destination == on_error)
            )
        }
        assert len(states) == len(errors) == 3
        assert {json.loads(text)["reason"] for text in errors.values()} == {"validation_failed", "invalid_input", "api_error"}
        outcomes = {
            row.token_id: row
            for row in conn.execute(
                select(token_outcomes_table)
                .where(token_outcomes_table.c.run_id == result.run_id)
                .where(token_outcomes_table.c.completed == 1)
            )
        }
        assert {state.token_id for state in states} == set(errors) == {tid for tid, _path, _sink in audit["terminals"]}
        if live_hashes is not None:
            assert {token_id: outcome.error_hash for token_id, outcome in outcomes.items()} == live_hashes
        for state in states:
            assert state.error_json == errors[state.token_id]
            outcome = outcomes[state.token_id]
            assert outcome.outcome == "failure"
            assert outcome.path == ("quarantined_at_source" if error_sink is None else "on_error_routed")
            assert outcome.sink_name == (None if error_sink is None else on_error)
            assert outcome.error_hash == sha256(state.error_json.encode()).hexdigest()[:16]
            _assert_recorded_reason(conn, state.state_id, state.error_json, store if error_sink is not None else None, kind)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("path", ["batch", "row"])
@pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param("sample", id="str"),
        pytest.param(np.str_("sample"), id="np-str"),
        pytest.param({"outer": {"inner": 7}}, id="nested-dict"),
        pytest.param([1, "sample"], id="list"),
        pytest.param(None, id="none"),
        pytest.param(True, id="true"),
        pytest.param(7, id="int"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
        pytest.param(Decimal("1.10"), id="decimal"),
        pytest.param(uuid.UUID(int=1), id="uuid"),
        pytest.param(datetime(2026, 1, 1, tzinfo=UTC), id="datetime-utc"),
        pytest.param(datetime(2026, 1, 1, tzinfo=ZoneInfo("Australia/Sydney")), id="datetime-sydney"),
        pytest.param(pd.Timestamp("2026-01-01", tz="UTC"), id="pd-timestamp"),
        pytest.param(pd.NaT, id="pd-nat"),
        pytest.param(pd.NA, id="pd-na"),
        pytest.param(np.int64(7), id="np-int64"),
        pytest.param(np.float64(1.5), id="np-float64"),
        pytest.param(np.bool_(True), id="np-bool"),
    ],
)
def test_row_values_in_a_reason_never_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, nested: bool, value: object
) -> None:
    kind = _EchoField([value, {"nested": value}] if nested else value)
    if path == "batch":
        _check_batch_reason(tmp_path, "discard", kind)
    else:
        _check_row_reason(tmp_path, monkeypatch, "discard", resume=False, kind=kind)
