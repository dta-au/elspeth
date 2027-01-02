"""File-source interruption proves the current fail-closed resume boundary.

CSV and JSONL expose different source positions: CSV skips blank records,
while JSONL uses physical line numbers. Neither an ingested row count nor the
last ingested source_row_index is a durable cursor for unread input.
"""

from __future__ import annotations

import importlib
import threading
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, PipelineRow, ResumePoint
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import (
    FrameworkBugError,
    GracefulShutdownError,
    IncompleteSourceResumeError,
    OrchestrationInvariantError,
)
from elspeth.contracts.source_end import SourceReading
from elspeth.core.canonical import stable_hash
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.checkpoint.recovery import SourceLifecycleResumeGate, check_source_lifecycle_resumable
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import operations_table, payload_uses_table, rows_table, run_sources_table, token_outcomes_table
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, source_iteration
from elspeth.engine.orchestrator.source_replay import prepare_audited_sources
from elspeth.engine.orchestrator.unanswered_ending import leaves_run_for_successor
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import _TestSchema, as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink


@pytest.mark.parametrize("observation", ["preview", "entry", "refresh", "pending"])
def test_sealed_source_boundary_failure_stops_continuation(tmp_path: Path, observation: str) -> None:
    from elspeth.core.landscape.schema import runs_table, token_work_items_table
    from elspeth.engine.processor import run_boundary_checks

    path = tmp_path / "rows.jsonl"
    path.write_text('{"id":1}\n{"id":2}\n')
    source = JSONSource(
        {"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "discard", "snapshot_for_resume": True}
    )
    sink = CollectSink("output")
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"output": as_sink(sink)})
    graph = build_production_graph(config)
    store = FilesystemPayloadStore(tmp_path / "payloads")
    run_id = "sealed-source"
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        manager = CheckpointManager(db)
        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=manager,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        )
        prior: list[SourceLifecycleResumeGate] = []

        def fail(**kwargs: Any) -> None:
            prior.append(check_source_lifecycle_resumable(db, run_id))
            if observation == "pending":
                if len(prior) == 1:
                    run_boundary_checks(**kwargs)
                    return
                with db.connection() as conn:
                    assert conn.execute(select(token_work_items_table.c.status)).scalar_one() == "pending_sink"
            raise FrameworkBugError("source fault")

        with (
            patch("elspeth.engine.processor.run_boundary_checks", side_effect=fail),
            patch("elspeth.engine.orchestrator.run_lifecycle.leaves_run_for_successor", wraps=leaves_run_for_successor) as decision,
            pytest.raises(FrameworkBugError, match="source fault"),
        ):
            orchestrator.run(config, graph=graph, payload_store=store, run_id=run_id)
        assert prior[0].check.can_resume and prior[0].lifecycle_by_source == {"primary": "exhausted"}
        with db.connection() as conn:
            assert conn.execute(select(runs_table.c.status)).scalar_one() == "failed"
            assert sorted(conn.scalars(select(rows_table.c.source_row_index))) == ([0, 1] if observation == "pending" else [0])
        recovery = RecoveryManager(db, manager)
        if observation == "pending":
            with db.connection() as conn:
                assert sorted(conn.scalars(select(token_outcomes_table.c.path))) == ["abandoned", "unrouted"]
            assert RecorderFactory(db).run_lifecycle.forecast_abandoned_token_count(run_id) == 0
        elif observation == "preview":
            verdict = recovery.can_resume(run_id, graph)
            assert not verdict.can_resume and verdict.cause is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED
        else:
            checkpoint = manager.get_latest_checkpoint(run_id)
            assert checkpoint is not None
            point = ResumePoint(checkpoint, checkpoint.sequence_number)
            observations = iter(prior if observation == "refresh" else [])

            def read(database: LandscapeDB, subject: str) -> SourceLifecycleResumeGate:
                stale = next(observations, None)
                return stale if stale is not None else check_source_lifecycle_resumable(database, subject)

            with (
                patch("elspeth.engine.orchestrator.resume.check_source_lifecycle_resumable", side_effect=read) as gate,
                pytest.raises(IncompleteSourceResumeError) as caught,
            ):
                orchestrator.resume(resume_point=point, config=config, graph=graph, payload_store=store)
            assert gate.call_count == (2 if observation == "refresh" else 1)
            assert caught.value.source_states == {"primary": "interrupted"}
        assert decision.call_args.args[2] == {"primary": "interrupted"}
        assert check_source_lifecycle_resumable(db, run_id).incomplete_sources == {"primary": "interrupted"}
        assert sink.results == []


@pytest.mark.parametrize("cut_short", [False, True])
def test_fault_delivering_a_stored_row_on_resume(tmp_path: Path, cut_short: bool) -> None:
    from elspeth.contracts import RunStatus
    from elspeth.core.landscape.schema import node_states_table, tokens_table
    from tests.integration.pipeline.test_cut_short_source_resume import _Pipeline

    pipeline = _Pipeline(tmp_path / "run", "csv", "discard")
    with pipeline.db as db:
        if cut_short:
            run_id = pipeline.interrupt()
        else:
            pipeline.path.write_text("query\nAlpha\nBeta\nGamma\nDelta\n")
            with pytest.raises(GracefulShutdownError) as stopped:
                pipeline.run(threading.Event())
            run_id = stopped.value.run_id
            assert pipeline.lifecycle() == "exhausted"

        def refusal() -> str | None:
            with db.connection() as conn:
                return conn.execute(select(run_sources_table.c.cut_short_error_id)).scalar_one()

        original = refusal()
        with (
            patch("elspeth.engine.processor.run_boundary_checks", side_effect=FrameworkBugError("delivery fault")),
            patch("elspeth.engine.orchestrator.resume.leaves_run_for_successor", wraps=leaves_run_for_successor) as decision,
            pytest.raises(FrameworkBugError, match="delivery fault"),
        ):
            pipeline.resume(run_id)
        expected = "cut_short" if cut_short else "interrupted"
        assert pipeline.lifecycle() == expected
        assert list(decision.call_args.args[2].values()) == [expected]
        gate = check_source_lifecycle_resumable(db, run_id)
        assert gate.check.can_resume is cut_short
        if cut_short:
            assert original is not None and refusal() == original
            result = pipeline.resume(run_id)
            assert result.status is RunStatus.COMPLETED_WITH_FAILURES
            assert pipeline.named in result.sources_cut_short[0].reason
            assert pipeline.lifecycle() == "cut_short" and refusal() == original
            assert [row["query"] for row in pipeline.sinks["output"].results] == ["Alpha", "Beta", "Delta"]
        with db.connection() as conn:
            fault = conn.execute(
                select(rows_table.c.row_index, node_states_table.c.status, token_outcomes_table.c.path)
                .select_from(rows_table)
                .join(tokens_table, rows_table.c.row_id == tokens_table.c.row_id)
                .join(node_states_table, tokens_table.c.token_id == node_states_table.c.token_id)
                .join(token_outcomes_table, tokens_table.c.token_id == token_outcomes_table.c.token_id)
                .where(node_states_table.c.step_index == 0, token_outcomes_table.c.path == "unrouted")
            ).one()
            assert tuple(fault) == (2, "failed", "unrouted")


class _StopAfterTwo(BaseTransform):
    name = "stop_after_two_file_rows"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self, shutdown_event: threading.Event, *, stop_at: int = 2, phase_events: list[str] | None = None) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self._shutdown_event = shutdown_event
        self._stop_at = stop_at
        self._phase_events = phase_events
        self._seen = 0

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        if self._phase_events is not None:
            self._phase_events.append("row")
        self._seen += 1
        if self._seen == self._stop_at:
            self._shutdown_event.set()
        return TransformResult.success(row, success_reason={"action": "read"})


@pytest.mark.parametrize(
    ("filename", "contents", "source_type", "expected_indices"),
    [
        ("companies.csv", "query\nAlpha\n\nBeta\nGamma\nDelta\n", CSVSource, [0, 1]),
        (
            "companies.jsonl",
            '{"query":"Alpha"}\n\n{"query":"Beta"}\n{"query":"Gamma"}\n{"query":"Delta"}\n',
            JSONSource,
            [0, 2],
        ),
    ],
)
def test_interrupted_file_source_refuses_resume_without_losing_unread_rows(
    tmp_path: Path,
    filename: str,
    contents: str,
    source_type: type[CSVSource] | type[JSONSource],
    expected_indices: list[int],
) -> None:
    """A checkpoint and two terminal rows cannot imply file-source exhaustion."""
    source_path = tmp_path / filename
    source_path.write_text(contents)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    checkpoint_manager = CheckpointManager(db)
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    shutdown_event = threading.Event()
    source = source_type({"path": str(source_path), "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
    transform = _StopAfterTwo(shutdown_event)
    sink = CollectSink("output")
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(transform)],
        sinks={"output": as_sink(sink)},
    )
    graph = build_production_graph(config)
    orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoint_manager, checkpoint_config=checkpoint_config)

    with pytest.raises(GracefulShutdownError) as interrupted:
        orchestrator.run(config, graph=graph, payload_store=payload_store, shutdown_event=shutdown_event)
    run_id = interrupted.value.run_id

    with db.engine.connect() as conn:
        source_indices = (
            conn.execute(select(rows_table.c.source_row_index).where(rows_table.c.run_id == run_id).order_by(rows_table.c.ingest_sequence))
            .scalars()
            .all()
        )
        lifecycle = conn.execute(select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)).scalar_one()
        completed_outcomes = (
            conn.execute(
                select(token_outcomes_table.c.token_id).where(
                    token_outcomes_table.c.run_id == run_id, token_outcomes_table.c.completed == 1
                )
            )
            .scalars()
            .all()
        )
    assert source_indices == expected_indices
    assert lifecycle == "interrupted"
    assert len(completed_outcomes) == 2
    assert len(set(completed_outcomes)) == 2
    assert len(sink.results) == 2

    checkpoint = checkpoint_manager.get_latest_checkpoint(run_id)
    assert checkpoint is not None
    check = RecoveryManager(db, checkpoint_manager).can_resume(run_id, graph)
    assert not check.can_resume
    assert check.cause is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED
    assert check.reason is not None and "primary=interrupted" in check.reason

    resume_point = ResumePoint(checkpoint=checkpoint, sequence_number=checkpoint.sequence_number)
    with pytest.raises(IncompleteSourceResumeError, match=r"primary.*interrupted"):
        orchestrator.resume(resume_point=resume_point, config=config, graph=graph, payload_store=payload_store)
    assert len(sink.results) == 2


@pytest.mark.parametrize(
    ("filename", "contents", "source_type", "expected_indices", "quarantine"),
    [
        ("queries.csv", "query\nAlpha\n\nBeta\nGamma\nDelta\n", CSVSource, [0, 1, 2, 3], False),
        ("queries.jsonl", '{"query":"Alpha"}\n\n{"query":"Beta"}\n{"query":"Gamma"}\n{"query":"Delta"}\n', JSONSource, [0, 2, 3, 4], False),
        (
            "queries.jsonl",
            '{"query":"Alpha"}\n\n{"query":"Beta"}\ninvalid\n{"query":"Gamma"}\n{"query":"Delta"}\n',
            JSONSource,
            [0, 2, 3, 4, 5],
            True,
        ),
        (
            "queries.jsonl",
            '{"query":"Alpha"}\n123\n{"query":"Beta"}\n123\n{"query":"Gamma"}\n{"query":"Delta"}\n',
            JSONSource,
            [0, 1, 2, 3, 4, 5],
            True,
        ),
        (
            "queries.jsonl",
            '{"query":"Alpha"}\n{"query":"Beta"}\n123\n123\n{"query":"Gamma"}\n{"query":"Delta"}\n',
            JSONSource,
            [0, 1, 2, 3, 4, 5],
            True,
        ),
    ],
)
@pytest.mark.parametrize("resume_stop_at", [100, 1])
def test_snapshot_file_source_resumes_remaining_rows_without_reopening_input(
    tmp_path: Path,
    filename: str,
    contents: str,
    source_type: type[CSVSource] | type[JSONSource],
    expected_indices: list[int],
    quarantine: bool,
    resume_stop_at: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_path = tmp_path / filename
    source_path.write_text(contents)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    original_decode = source_iteration.decode_source_snapshot
    snapshot_published = False

    def decode_after_operation_commit(content: bytes, *, source_name: str) -> SourceReading:
        nonlocal snapshot_published
        assert not snapshot_published
        operation = operations_table.c
        with db.connection() as conn:
            assert conn.execute(select(rows_table.c.row_id)).first() is None
            op = conn.execute(select(operations_table).where(operation.operation_type == "source_load")).one()
            uses = payload_uses_table.c
            prefix = stable_hash((op.run_id, "operations", op.operation_id))
            sites = dict(
                conn.execute(
                    select(uses.site, uses.digest).where(
                        uses.owner_id == op.run_id, uses.owner_kind == "RUN", uses.purpose == "CONTENT", uses.site.startswith(prefix)
                    )
                )
                .tuples()
                .all()
            )
        assert op.status == "completed" and op.output_data_ref is not None
        assert sites[prefix + stable_hash("output_data_ref")] == op.output_data_ref == op.output_data_hash
        assert sites[prefix + stable_hash("source_snapshot_ref")] == sha256(content).hexdigest()
        assert DiagnosticPayloadStore(db, payload_store.base_path, run_id=op.run_id).retrieve(sha256(content).hexdigest()) == content
        snapshot_published = True
        return original_decode(content, source_name=source_name)

    monkeypatch.setattr(source_iteration, "decode_source_snapshot", decode_after_operation_commit)
    checkpoint_manager = CheckpointManager(db)
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    shutdown_event = threading.Event()
    source_options = {
        "path": str(source_path),
        "schema": {"mode": "observed"},
        "on_validation_failure": "quarantine" if quarantine else "discard",
        "snapshot_for_resume": True,
    }
    source = source_type(source_options)
    transform = _StopAfterTwo(shutdown_event)
    sink = CollectSink("output")
    quarantine_sink = CollectSink("quarantine")
    sinks = {"output": as_sink(sink)}
    if quarantine:
        sinks["quarantine"] = as_sink(quarantine_sink)
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(transform)],
        sinks=sinks,
    )
    graph = build_production_graph(config)
    orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoint_manager, checkpoint_config=checkpoint_config)

    with pytest.raises(GracefulShutdownError) as interrupted:
        orchestrator.run(config, graph=graph, payload_store=payload_store, shutdown_event=shutdown_event)
    run_id = interrupted.value.run_id
    assert snapshot_published
    factory = RecorderFactory.read_only(db, payload_store=DiagnosticPayloadStore(db, payload_store.base_path, run_id=run_id))
    original_error_ids = {error.error_id for error in factory.data_flow.get_validation_errors_for_run(run_id)}
    assert len(sink.results) == 2
    with db.engine.connect() as conn:
        lifecycle = conn.execute(select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)).scalar_one()
    assert lifecycle == "exhausted"

    source_path.unlink()
    shutdown_event.clear()
    phase_events: list[str] = []
    resume_module = importlib.import_module("elspeth.engine.orchestrator.resume")
    original_resume_loop = resume_module.run_resume_processing_loop

    def traced_resume_loop(*args: Any, **kwargs: Any) -> bool:
        phase_events.append("prelude" if kwargs.get("flush_end_of_input") is False else "eof")
        return original_resume_loop(*args, **kwargs)

    monkeypatch.setattr(resume_module, "run_resume_processing_loop", traced_resume_loop)
    resumed_transform = _StopAfterTwo(shutdown_event, stop_at=resume_stop_at, phase_events=phase_events)
    resumed_config = PipelineConfig(
        sources={"primary": as_source(source_type(source_options))},
        transforms=[as_transform(resumed_transform)],
        sinks=sinks,
    )
    resumed_graph = build_production_graph(resumed_config)
    recovery = RecoveryManager(db, checkpoint_manager)
    assert recovery.can_resume(run_id, graph).can_resume
    resume_point = recovery.get_resume_point(run_id, graph)
    if resume_stop_at == 1:
        with pytest.raises(GracefulShutdownError):
            orchestrator.resume(
                resume_point=resume_point,
                config=resumed_config,
                graph=resumed_graph,
                payload_store=payload_store,
                shutdown_event=shutdown_event,
            )
        assert resumed_transform._seen == 1
        shutdown_event.clear()
        resumed_config = PipelineConfig(
            sources={"primary": as_source(source_type(source_options))},
            transforms=[as_transform(_StopAfterTwo(shutdown_event, stop_at=100))],
            sinks=sinks,
        )
        resumed_graph = build_production_graph(resumed_config)
        resume_point = recovery.get_resume_point(run_id, resumed_graph)
    orchestrator.resume(resume_point=resume_point, config=resumed_config, graph=resumed_graph, payload_store=payload_store)
    assert phase_events[:2] == ["prelude", "row"]

    with db.engine.connect() as conn:
        source_indices = (
            conn.execute(select(rows_table.c.source_row_index).where(rows_table.c.run_id == run_id).order_by(rows_table.c.ingest_sequence))
            .scalars()
            .all()
        )
        completed_outcomes = (
            conn.execute(
                select(token_outcomes_table.c.token_id).where(
                    token_outcomes_table.c.run_id == run_id, token_outcomes_table.c.completed == 1
                )
            )
            .scalars()
            .all()
        )
    assert source_indices == expected_indices
    assert len(completed_outcomes) == len(set(completed_outcomes)) == len(expected_indices)
    assert [row["query"] for row in sink.results] == ["Alpha", "Beta", "Gamma", "Delta"]
    assert len(quarantine_sink.results) == len(expected_indices) - 4
    validation_errors = factory.data_flow.get_validation_errors_for_run(run_id)
    assert {error.error_id for error in validation_errors} == original_error_ids
    assert len(validation_errors) == len(quarantine_sink.results)
    assert all(error.row_id is not None for error in validation_errors)
    assert len({error.row_id for error in validation_errors}) == len(validation_errors)
    audited = prepare_audited_sources(factory, run_id, {"primary": source_type(source_options)})
    assert "primary" in audited


def test_snapshot_mode_refuses_multi_source_pipeline_before_dispatch(tmp_path: Path) -> None:
    options = {"path": str(tmp_path / "unused.csv"), "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    with pytest.raises(OrchestrationInvariantError, match="exactly one source"):
        PipelineConfig(
            sources={
                "first": as_source(CSVSource({**options, "snapshot_for_resume": True})),
                "second": as_source(CSVSource(options)),
            },
            transforms=[],
            sinks={"output": as_sink(CollectSink("output"))},
        )
