"""Ordinary local public-run controls for accepted readiness interruption policy."""

import json
import threading
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import select
from sqlalchemy.sql.dml import Insert, Update

from elspeth.contracts import Determinism, FrameworkBugError, ResumePoint, RunStatus, SourceRow
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig, RuntimeRetryConfig
from elspeth.contracts.errors import GracefulShutdownError, IncompleteSourceResumeError, RuntimePreflightFailedError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings, ElspethSettings, RetrySettings, SinkSettings, SourceSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.landscape.schema import calls_table, operations_table, rows_table, run_sources_table, runs_table, token_outcomes_table
from elspeth.core.operations import track_operation
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, RunResult
from elspeth.engine.orchestrator.cleanup import cleanup_plugins
from elspeth.engine.orchestrator.outcomes import accumulate_row_outcomes
from elspeth.engine.orchestrator.runtime_preflight import run_transform_runtime_preflights
from elspeth.engine.retry import RetryManager
from elspeth.plugins.infrastructure.clients.llm import RateLimitError
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.generation import completion
from tests.fixtures.landscape import RecorderSetup, register_test_node
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink, ListSource, PassTransform
from tests.fixtures.provider_runs import make_provider_run
from tests.integration.pipeline.test_replay_failed_rows import _Pipeline
from tests.integration.pipeline.test_replay_resumed_rows import _LLM, _NAMES, _ROWS, _answer, _checks, _completed, _is_check, _resume
from tests.unit.plugins.llm.test_provider_gateway import _completion_body, _error_body, _gateway_response, _readyz_body


class _Readiness(PassTransform):
    name = "local_shutdown_readiness"
    determinism = Determinism.DETERMINISTIC
    requires_runtime_preflight = True

    def __init__(self, event: threading.Event, mode: str, *, required: bool = True) -> None:
        super().__init__()
        self.event = event
        self.mode = mode
        self.requires_runtime_preflight = required
        self.attempts = 0
        self.closed = 0
        self.contexts: list[tuple[str | None, str | None]] = []
        self.plugin_error = InterruptedError("ordinary plugin interruption")
        self.cleanup_error: FrameworkBugError | None = None
        self.stop_after: int | None = None
        self.processed = 0

    def runtime_preflight(self, ctx: Any) -> None:
        self.attempts += 1
        self.contexts.append((ctx.node_id, ctx.operation_id))
        if self.mode in {"success_cancel", "retry_cancel", "plugin_interrupt", "failure"}:
            self.event.set()
        if self.mode in {"retry_cancel", "retry_wait"}:
            raise RuntimePreflightFailedError(
                plugin_name=self.name, provider="local-control", cause=RateLimitError("local transient error")
            )
        if self.mode == "plugin_interrupt":
            raise self.plugin_error
        if self.mode == "failure":
            raise ValueError("local readiness failure")

    def process(self, row: Any, ctx: Any) -> TransformResult:
        self.processed += 1
        if self.processed == self.stop_after:
            self.event.set()
        return super().process(row, ctx)

    def close(self) -> None:
        self.closed += 1
        if self.cleanup_error is not None:
            raise self.cleanup_error
        super().close()


class _Source(JSONSource):
    determinism = Determinism.IO_READ

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self.entries = 0
        self.closed = 0
        self.forbid_load = False

    def load(self, ctx: Any) -> Iterator[SourceRow]:
        assert not self.forbid_load, "resume reopened the original source"
        self.entries += 1
        yield from super().load(ctx)

    def close(self) -> None:
        self.closed += 1
        super().close()


@pytest.mark.parametrize("with_retry", [True])
@pytest.mark.parametrize(
    "mode,required",
    [("preset", True), ("success_cancel", True), ("retry_cancel", True)],
)
def test_public_readiness_shutdown_policy(
    tmp_path: Path, request: pytest.FixtureRequest, mode: str, required: bool, with_retry: bool
) -> None:
    path = tmp_path / "input.jsonl"
    path.write_text('{"query":"local"}\n')
    source = _Source({"path": str(path), "snapshot_for_resume": True, "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
    event = threading.Event()
    if mode == "preset":
        event.set()
    first = _Readiness(event, mode, required=required)
    later = _Readiness(event, "normal", required=required)
    sink = CollectSink("output")
    config = PipelineConfig(
        sources={"primary": as_source(source)}, transforms=[as_transform(first), as_transform(later)], sinks={"output": as_sink(sink)}
    )
    graph = build_production_graph(config)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    request.addfinalizer(db.close)
    checkpoints = CheckpointManager(db)
    payloads = FilesystemPayloadStore(tmp_path / "payloads")
    orchestrator = Orchestrator(
        db,
        checkpoint_manager=checkpoints,
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    )
    settings = None
    if with_retry:
        settings = ElspethSettings(
            sources={"primary": SourceSettings(plugin="json", on_success="output")},
            sinks={"output": SinkSettings(plugin="collect", on_write_failure="discard")},
            retry=RetrySettings(max_attempts=2, initial_delay_seconds=0.01, max_delay_seconds=0.1),
        )
    run_id = "local-readiness-shutdown"
    interrupted = mode in {"preset", "success_cancel"} or (mode == "retry_cancel" and with_retry)
    failed = mode in {"plugin_interrupt", "failure"} or (mode == "retry_cancel" and not with_retry)

    def run() -> RunResult:
        return orchestrator.run(config, graph=graph, payload_store=payloads, shutdown_event=event, run_id=run_id, settings=settings)

    if interrupted:
        with pytest.raises((GracefulShutdownError, InterruptedError)) as error:
            run()
        assert isinstance(error.value, GracefulShutdownError), "readiness cancellation must be graceful"
        assert error.value.run_id == run_id
        assert error.value.rows_processed == 0
    elif failed:
        expected = {"plugin_interrupt": InterruptedError, "failure": ValueError, "retry_cancel": RuntimePreflightFailedError}[mode]
        with pytest.raises(expected) as failure:
            run()
        if mode == "plugin_interrupt":
            assert failure.value is first.plugin_error
    else:
        result = run()
        assert result.status is RunStatus.COMPLETED
        assert result.rows_processed == 1

    assert first.closed == later.closed == source.closed == 1
    with db.connection() as connection:
        status = connection.execute(select(runs_table.c.status)).scalar_one()
        lifecycle = connection.execute(select(run_sources_table.c.lifecycle_state)).scalar_one()
        preflights = connection.execute(
            select(operations_table.c.node_id, operations_table.c.status).where(operations_table.c.operation_type == "runtime_preflight")
        ).all()
        source_loads = connection.execute(
            select(operations_table.c.operation_id).where(operations_table.c.operation_type == "source_load")
        ).all()
        rows = connection.execute(select(rows_table.c.row_id)).all()
        outcomes = connection.execute(select(token_outcomes_table.c.token_id)).all()
    assert status == (RunStatus.INTERRUPTED if interrupted else RunStatus.FAILED if failed else RunStatus.COMPLETED).value
    if interrupted or failed:
        assert source.entries == 0
        assert lifecycle == "ready"
        assert source_loads == rows == outcomes == []
        assert sink.results == []
        assert later.attempts == 0
        check = RecoveryManager(db, checkpoints).can_resume(run_id, graph)
        assert not check.can_resume
        assert check.cause is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED
        checkpoint = checkpoints.get_latest_checkpoint(run_id)
        assert checkpoint is not None
        point = ResumePoint(checkpoint=checkpoint, sequence_number=checkpoint.sequence_number)
        with pytest.raises(IncompleteSourceResumeError, match=r"primary.*ready"):
            orchestrator.resume(resume_point=point, config=config, graph=graph, payload_store=payloads)
        assert source.entries == 0
        assert sink.results == []
    else:
        assert source.entries == 1
        assert [row["query"] for row in sink.results] == ["local"]
        assert first.attempts == later.attempts == int(required)
    if mode == "preset":
        assert first.attempts == 0
        assert preflights == []
    elif required:
        expected_status = "failed" if failed or mode == "retry_cancel" else "completed"
        expected_preflights = [(first.node_id, expected_status)]
        if not interrupted and not failed:
            expected_preflights.append((later.node_id, "completed"))
        assert sorted(preflights) == sorted(expected_preflights)
        assert first.contexts[0][0] == first.node_id
        assert first.contexts[0][1] is not None
    else:
        assert preflights == []


class _StopDuringWait(threading.Event):
    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None and timeout > 0
        self.set()
        return True


def _readiness_boundary(
    tmp_path: Path, request: pytest.FixtureRequest, event: threading.Event, mode: str = "normal"
) -> tuple[RecorderSetup, RunPayloadStore, _Readiness, PipelineConfig, PluginContext]:
    setup = make_provider_run(tmp_path / "payloads")
    request.addfinalizer(setup.db.close)
    request.addfinalizer(lambda: setup.factory.run_coordination.release_seat(token=setup.coordination_token))
    payloads = setup.factory.payload_store
    assert isinstance(payloads, RunPayloadStore)
    transform = _Readiness(event, mode)
    transform.node_id = register_test_node(setup.data_flow, setup.run_id, "readiness", plugin_name=transform.name)
    config = PipelineConfig(
        sources={"primary": as_source(ListSource([]))},
        transforms=[as_transform(transform)],
        sinks={"default": as_sink(CollectSink())},
    )
    ctx = PluginContext(
        run_id=setup.run_id,
        node_id=setup.source_node_id,
        config={},
        landscape=setup.factory.plugin_audit_writer(),
        payload_store=payloads,
        coordination_token=setup.coordination_token,
    )
    return setup, payloads, transform, config, ctx


@pytest.mark.parametrize("with_retry", [False, True])
def test_shutdown_after_operation_begin_does_not_count_an_unstarted_attempt(
    tmp_path: Path, request: pytest.FixtureRequest, with_retry: bool
) -> None:
    event = threading.Event()
    setup, payloads, transform, config, ctx = _readiness_boundary(tmp_path, request, event)

    # Deliver the stop after SQLite inserts the real operation, before readiness starts.
    def stop_after_open(clauseelement: object, **_kwargs: object) -> None:
        if isinstance(clauseelement, Insert) and clauseelement.table is operations_table:
            event.set()

    sqlalchemy_event.listen(setup.db.engine, "after_execute", stop_after_open, named=True)
    request.addfinalizer(lambda: sqlalchemy_event.remove(setup.db.engine, "after_execute", stop_after_open))
    manager = RetryManager(RuntimeRetryConfig.default()) if with_retry else None
    with pytest.raises(GracefulShutdownError):
        run_transform_runtime_preflights(
            setup.factory,
            setup.run_id,
            config.transforms,
            ctx,
            retry_manager=manager,
            shutdown_event=event,
            check_coordination_latch=None,
        )
    assert event.is_set()
    assert transform.attempts == 0
    assert ctx.node_id == setup.source_node_id
    assert ctx.operation_id is None
    operations = setup.execution.get_operations_for_run(setup.run_id)
    assert len(operations) == 1
    assert operations[0].operation_type == "runtime_preflight"
    assert operations[0].status == "failed"
    assert operations[0].output_data_ref is not None
    assert json.loads(payloads.retrieve(operations[0].output_data_ref)) == {
        "attempt_count": 0,
        "retry_count": 0,
        "retry_errors": [],
    }


@pytest.mark.parametrize("mode", ["preset", "success_cancel", "retry_cancel"])
def test_coordination_refusal_wins_over_coincident_shutdown(tmp_path: Path, request: pytest.FixtureRequest, mode: str) -> None:
    event = threading.Event()
    setup, _payloads, transform, config, ctx = _readiness_boundary(tmp_path, request, event, mode)
    refusal = FrameworkBugError("controlled coordination refusal")
    if mode == "preset":
        event.set()

    def check_latch() -> None:
        if event.is_set():
            raise refusal

    with pytest.raises(FrameworkBugError) as error:
        run_transform_runtime_preflights(
            setup.factory,
            setup.run_id,
            config.transforms,
            ctx,
            retry_manager=RetryManager(RuntimeRetryConfig.default()),
            shutdown_event=event,
            check_coordination_latch=check_latch,
        )
    assert error.value is refusal
    assert ctx.node_id == setup.source_node_id
    assert ctx.operation_id is None
    operations = setup.execution.get_operations_for_run(setup.run_id)
    if mode == "preset":
        assert transform.attempts == 0
        assert operations == []
    else:
        assert transform.attempts == 1
        assert len(operations) == 1
        assert operations[0].status == ("completed" if mode == "success_cancel" else "failed")
    with setup.db.connection() as connection:
        assert connection.execute(select(runs_table.c.status)).scalar_one() == RunStatus.RUNNING.value


def test_tier_one_cleanup_failure_preserves_its_identity_over_shutdown(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    event = threading.Event()
    setup, _payloads, transform, config, ctx = _readiness_boundary(tmp_path, request, event, "success_cancel")
    with pytest.raises(GracefulShutdownError) as stop:
        run_transform_runtime_preflights(
            setup.factory, setup.run_id, config.transforms, ctx, shutdown_event=event, check_coordination_latch=None
        )
    corruption = FrameworkBugError("controlled cleanup corruption")
    transform.cleanup_error = corruption
    with pytest.raises(FrameworkBugError) as error:
        cleanup_plugins(config, ctx, include_source=True, pending_exc=stop.value)
    assert error.value is corruption
    assert ctx.node_id == setup.source_node_id
    assert ctx.operation_id is None


@pytest.mark.parametrize(
    "mode,audit_failure",
    [("normal", False), ("plugin_interrupt", False), ("retry_cancel", False), ("retry_wait", False), ("retry_cancel", True)],
)
def test_readiness_operation_restores_context_and_counts_started_attempts(
    tmp_path: Path, request: pytest.FixtureRequest, mode: str, audit_failure: bool
) -> None:
    event = _StopDuringWait() if mode == "retry_wait" else threading.Event()
    setup, payloads, transform, config, ctx = _readiness_boundary(tmp_path, request, event, mode)
    manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=0.01, max_delay=0.1, jitter=0.0, exponential_base=2.0))
    corruption = FrameworkBugError("controlled readiness audit failure")

    def fail_completion(clauseelement: object, **_kwargs: object) -> None:
        if isinstance(clauseelement, Update) and clauseelement.table is operations_table:
            raise corruption

    with track_operation(setup.execution, setup.run_id, setup.source_node_id, "source_load", ctx) as prior:
        if audit_failure:
            sqlalchemy_event.listen(setup.db.engine, "before_execute", fail_completion, named=True)
        try:
            if mode == "normal":
                run_transform_runtime_preflights(
                    setup.factory,
                    setup.run_id,
                    config.transforms,
                    ctx,
                    retry_manager=manager,
                    shutdown_event=event,
                    check_coordination_latch=None,
                )
            else:
                expected: type[Exception] = InterruptedError if mode == "plugin_interrupt" else GracefulShutdownError
                if audit_failure:
                    expected = FrameworkBugError
                with pytest.raises(expected) as error:
                    run_transform_runtime_preflights(
                        setup.factory,
                        setup.run_id,
                        config.transforms,
                        ctx,
                        retry_manager=manager,
                        shutdown_event=event,
                        check_coordination_latch=None,
                    )
                if audit_failure:
                    assert error.value is corruption
                elif mode == "plugin_interrupt":
                    assert error.value is transform.plugin_error
        finally:
            if audit_failure:
                sqlalchemy_event.remove(setup.db.engine, "before_execute", fail_completion)
        assert ctx.node_id == setup.source_node_id
        assert ctx.operation_id == prior.operation.operation_id

    assert transform.attempts == 1
    operations = [op for op in setup.execution.get_operations_for_run(setup.run_id) if op.operation_type == "runtime_preflight"]
    assert len(operations) == 1
    operation = operations[0]
    assert transform.contexts == [(transform.node_id, operation.operation_id)]
    if audit_failure:
        assert operation.status == "open"
    else:
        assert operation.status == ("completed" if mode == "normal" else "failed")
        assert operation.output_data_ref is not None
        assert json.loads(payloads.retrieve(operation.output_data_ref)) == {
            "attempt_count": 1,
            "retry_count": int(mode == "retry_wait"),
            "retry_errors": [{"attempt": 0, "error_type": "RuntimePreflightFailedError"}] if mode == "retry_wait" else [],
        }


@pytest.mark.parametrize("mode", ["preset", "success_cancel", "retry_cancel"])
@pytest.mark.parametrize("checkpoint_fault", [None])
def test_cancelled_resume_readiness_preserves_snapshot_suffix_and_old_outcomes(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    checkpoint_fault: str | None,
) -> None:
    source_path = tmp_path / "resume.jsonl"
    source_path.write_text("".join(json.dumps({"query": name}) + "\n" for name in ("Alpha", "Beta", "Gamma", "Delta")))
    options = {
        "path": str(source_path),
        "snapshot_for_resume": True,
        "schema": {"mode": "observed"},
        "on_validation_failure": "discard",
    }
    db = LandscapeDB(f"sqlite:///{tmp_path / 'resume.db'}")
    request.addfinalizer(db.close)
    payloads = FilesystemPayloadStore(tmp_path / "payloads")
    checkpoints = CheckpointManager(db)
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    settings = ElspethSettings(
        sources={"primary": SourceSettings(plugin="json", on_success="output")},
        sinks={"output": SinkSettings(plugin="collect", on_write_failure="discard")},
        retry=RetrySettings(max_attempts=2, initial_delay_seconds=0.01, max_delay_seconds=0.1),
    )
    event = threading.Event()
    sink = CollectSink("output")

    def build(readiness_mode: str, *, resuming: bool) -> tuple[PipelineConfig, _Source, _Readiness, _Readiness]:
        source = _Source(options)
        source.forbid_load = resuming
        first = _Readiness(event, readiness_mode)
        later = _Readiness(event, "normal")
        later.stop_after = None if resuming else 2
        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(first), as_transform(later)],
            sinks={"output": as_sink(sink)},
        )
        return config, source, first, later

    initial, source, first, _later = build("normal", resuming=False)
    initial_graph = build_production_graph(initial)
    orchestrator = Orchestrator(db, checkpoint_manager=checkpoints, checkpoint_config=checkpoint_config)
    with pytest.raises(GracefulShutdownError) as first_stop:
        orchestrator.run(initial, graph=initial_graph, payload_store=payloads, settings=settings, shutdown_event=event)
    run_id = first_stop.value.run_id
    assert first.processed == 2
    assert source.entries == 1
    assert [row["query"] for row in sink.results] == ["Alpha", "Beta"]
    with db.connection() as connection:
        assert connection.execute(select(run_sources_table.c.lifecycle_state)).scalar_one() == "exhausted"
        old_outcomes = connection.execute(select(token_outcomes_table).order_by(token_outcomes_table.c.token_id)).all()
        old_rows = connection.execute(select(rows_table).order_by(rows_table.c.ingest_sequence)).all()
        source_operations = connection.execute(select(operations_table).where(operations_table.c.operation_type == "source_load")).all()
        old_preflights = set(
            connection.execute(
                select(operations_table.c.operation_id).where(operations_table.c.operation_type == "runtime_preflight")
            ).scalars()
        )
    assert len(old_outcomes) == len(old_rows) == 2
    assert len(source_operations) == 1
    assert source_operations[0].status == "completed"
    assert source_operations[0].output_data_ref is not None
    snapshot_metadata = json.loads(payloads.retrieve(source_operations[0].output_data_ref))
    snapshot_ref = snapshot_metadata["source_snapshot_ref"]
    original_snapshot = payloads.retrieve(snapshot_ref)
    source_path.unlink()
    event.clear()
    if mode == "preset":
        event.set()
    resumed, resumed_source, resumed_first, resumed_later = build(mode, resuming=True)
    resumed_graph = build_production_graph(resumed)
    recovery = RecoveryManager(db, checkpoints)
    assert recovery.can_resume(run_id, resumed_graph).can_resume
    point_before_readiness = recovery.get_resume_point(run_id, resumed_graph)
    resumed_orchestrator = Orchestrator(db, checkpoint_manager=checkpoints, checkpoint_config=checkpoint_config)
    checkpoint_error = RuntimeError("controlled checkpoint write failure")
    cleanup_error = FrameworkBugError("controlled checkpoint cleanup corruption")

    def fail_checkpoint(**kwargs: Any) -> None:
        assert kwargs["draft"].sequence_number > point_before_readiness.sequence_number
        raise checkpoint_error

    if checkpoint_fault == "cleanup":
        resumed_first.cleanup_error = cleanup_error
    expected_error = FrameworkBugError if checkpoint_fault == "cleanup" else RuntimeError if checkpoint_fault else GracefulShutdownError
    with monkeypatch.context() as patch:
        if checkpoint_fault:
            patch.setattr(checkpoints, "create_checkpoint", fail_checkpoint)
        with pytest.raises((expected_error, InterruptedError)) as stop:
            resumed_orchestrator.resume(
                resume_point=point_before_readiness,
                config=resumed,
                graph=resumed_graph,
                payload_store=payloads,
                settings=settings,
                shutdown_event=event,
            )
    if checkpoint_fault:
        assert stop.value is (cleanup_error if checkpoint_fault == "cleanup" else checkpoint_error)
        assert resumed_first.closed == 1
        assert resumed_later.closed == int(checkpoint_fault == "write")
    else:
        assert isinstance(stop.value, GracefulShutdownError)
        assert stop.value.run_id == run_id
        assert stop.value.rows_processed == stop.value.rows_succeeded == stop.value.rows_failed == 0
    assert resumed_source.entries == resumed_source.closed == 0
    assert resumed_first.attempts == int(mode != "preset")
    assert resumed_later.attempts == resumed_first.processed == resumed_later.processed == 0
    point_after_readiness = recovery.get_resume_point(run_id, resumed_graph)
    if checkpoint_fault:
        assert point_after_readiness.sequence_number == point_before_readiness.sequence_number
    else:
        assert point_after_readiness.sequence_number > point_before_readiness.sequence_number
    assert [row["query"] for row in sink.results] == ["Alpha", "Beta"]
    assert payloads.retrieve(snapshot_ref) == original_snapshot
    with db.connection() as connection:
        status = connection.execute(select(runs_table.c.status)).scalar_one()
        if checkpoint_fault:
            assert status != RunStatus.INTERRUPTED.value
        else:
            assert status == RunStatus.INTERRUPTED.value
        assert connection.execute(select(token_outcomes_table).order_by(token_outcomes_table.c.token_id)).all() == old_outcomes
        assert connection.execute(select(rows_table).order_by(rows_table.c.ingest_sequence)).all() == old_rows
        assert (
            connection.execute(select(operations_table).where(operations_table.c.operation_type == "source_load")).all()
            == source_operations
        )
        new_preflights = connection.execute(
            select(operations_table.c.operation_id, operations_table.c.node_id, operations_table.c.status).where(
                operations_table.c.operation_type == "runtime_preflight"
            )
        ).all()
    assert [(op.node_id, op.status) for op in new_preflights if op.operation_id not in old_preflights] == (
        [] if mode == "preset" else [(resumed_first.node_id, "failed" if mode == "retry_cancel" else "completed")]
    )

    if checkpoint_fault:
        return

    event.clear()
    healthy, healthy_source, _healthy_first, _healthy_later = build("normal", resuming=True)
    healthy_graph = build_production_graph(healthy)
    healthy_orchestrator = Orchestrator(db, checkpoint_manager=checkpoints, checkpoint_config=checkpoint_config)
    assert recovery.can_resume(run_id, healthy_graph).can_resume
    result = healthy_orchestrator.resume(
        resume_point=recovery.get_resume_point(run_id, healthy_graph),
        config=healthy,
        graph=healthy_graph,
        payload_store=payloads,
        settings=settings,
        shutdown_event=event,
    )
    assert result.status is RunStatus.COMPLETED
    assert healthy_source.entries == 0
    assert [row["query"] for row in sink.results] == ["Alpha", "Beta", "Gamma", "Delta"]
    with db.connection() as connection:
        assert connection.execute(select(rows_table.c.source_row_index).order_by(rows_table.c.ingest_sequence)).scalars().all() == [
            0,
            1,
            2,
            3,
        ]
        final_outcomes = connection.execute(select(token_outcomes_table).order_by(token_outcomes_table.c.token_id)).all()
    assert len(final_outcomes) == 4
    assert all(outcome.completed for outcome in final_outcomes)
    assert len({outcome.token_id for outcome in final_outcomes}) == 4
    assert set(old_outcomes).issubset(final_outcomes)


@pytest.mark.parametrize(("status", "message"), [(401, "Unauthorized"), (402, "Declined"), (403, "Input flagged by moderation")])
def test_openrouter_row_keeps_http_reason_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, message: str) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    pipeline = _Pipeline(tmp_path, "llm", {**_LLM}, _ROWS[:2])
    body = json.dumps({"error": {"message": message}})
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=[
                completion("ready"),
                httpx.Response(status, text=body, headers={"content-type": "application/json"}),
                *([completion("6")] if status != 403 else []),
                completion("7"),
            ]
        )
        run_id = pipeline.live({**_NAMES})
        assert route.call_count == (3 if status == 403 else 4)
    assert pipeline.live_exit_code == (1 if status == 403 else 0)
    assert [row["n"] for row in json.loads(pipeline.artifacts[0].read_text())] == ([1] if status == 403 else [0, 1])
    expected = f"HTTP {status} | provider error body redacted (body_present=true; chars={len(body)})"
    if status == 403:
        [(index, destination, details)] = pipeline.failures(run_id)
        assert (index, destination) == (0, "failed")
        assert details["reason"] == "llm_call_failed" and details["error"] == expected
    else:
        assert pipeline.failures(run_id) == []
    with pipeline.database() as db, db.connection() as connection:
        error = connection.execute(
            select(calls_table.c.error_json).where(
                calls_table.c.state_id.is_not(None), calls_table.c.call_type == "llm", calls_table.c.error_json.is_not(None)
            )
        ).scalar_one()
    recorded = json.loads(error)
    assert (recorded["type"], recorded["message"], recorded["retryable"]) == ("LLMClientError", expected, False)
    assert recorded["category"] == {401: "key_refused", 402: "no_credit", 403: "client"}[status]
    if status != 403:
        _completed(pipeline.replay())


def test_foreign_gateway_refusal_waits_past_ordinary_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    options = {**_LLM, "provider": "gateway", "endpoint": "https://gateway.example/v1", "model": "standard"}
    pipeline = _Pipeline(tmp_path, "llm", options, _ROWS[:2])
    pipeline.settings["rate_limit"] = {"enabled": False}
    row_calls = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal row_calls
        if request.url.path == "/readyz":
            return _gateway_response(_readyz_body())
        if not _is_check(request):
            row_calls += 1
            if row_calls <= 3:
                return _gateway_response(_error_body("upstream_unauthorized"), status_code=403, contract_header=None)
        return _gateway_response(_completion_body(content="7"))

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=answer)
        run_id = pipeline.live({**_NAMES})
    assert pipeline.live_exit_code == 0 and pipeline.failures(run_id) == []
    assert row_calls == 5
    assert [row["n"] for row in json.loads(pipeline.artifacts[0].read_text())] == [0, 1]


class _RoundClock(threading.Event):
    def __init__(self, *, cancel: bool) -> None:
        super().__init__()
        self.cancel = cancel
        self.pauses: list[float] = []

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None
        if timeout >= 5:
            self.pauses.append(timeout)
            if self.cancel:
                self.set()
        return self.is_set()


@pytest.mark.parametrize(
    "case",
    [
        "returns",
        "fresh",
        "fresh-refused",
        "fresh-credit",
        "refused",
        "credit",
        "moderated",
        "cancel",
        "cancel-refused",
        "cancel-credit",
        "long",
        "audit",
        "audit-refused",
        "gateway",
        "gateway-refused",
        "gateway-credit",
    ],
)
def test_model_readiness_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Only the last complete check is needed to replay or verify the resumed rows."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    options: dict[str, object] = {**_LLM}
    if case == "refused":
        options["api_key"] = "test-key-of-the-provider"
    gateway = case.startswith("gateway")
    if gateway:
        options.update(provider="gateway", endpoint="https://gateway.example/v1", model="standard")
    pipeline = _Pipeline(tmp_path, "llm", options, _ROWS)
    # The simulated outage must not hit a real minute-long request window.
    pipeline.settings["rate_limit"] = {"enabled": False}
    pipeline.settings["sources"]["primary"]["options"]["snapshot_for_resume"] = True
    for sink in pipeline.settings["sinks"].values():
        sink["options"]["format"] = "jsonl"
    refusal = 401 if case.endswith("refused") else 402 if case.endswith("credit") else None
    clock = _RoundClock(cancel=case.startswith("cancel"))
    audit = case.startswith("audit")
    starting = not case.startswith("fresh")
    failures = 0
    repeated_key: str | None = None

    def stop_after_row(*args: Any, **kwargs: Any) -> None:
        accumulate_row_outcomes(*args, **kwargs)
        clock.set()

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal failures, repeated_key
        check = request.url.path == "/readyz" if gateway else _is_check(request)
        if not starting and check and failures < {"long": 122, "gateway": 3}.get(case, 2 if refusal else 4):
            failures += 1
            if case == "moderated":
                return httpx.Response(403, json={"error": {"message": "Input flagged by moderation"}})
            if refusal == 401 and case == "refused":
                repeated_key = request.headers["authorization"].removeprefix("Bearer ")
                return httpx.Response(refusal, json={"error": {"message": repeated_key}})
            return httpx.Response(refusal or 503)
        if gateway:
            return _gateway_response(_readyz_body() if check else _completion_body(content="7"))
        return _answer(request)

    with (
        respx.mock(assert_all_mocked=True, assert_all_called=False) as router,
        patch("elspeth.engine.orchestrator.shutdown.shutdown_handler_context", autospec=True, return_value=nullcontext((clock, None))),
    ):
        router.route().mock(side_effect=answer)
        with patch("elspeth.engine.orchestrator.source_iteration.accumulate_row_outcomes", autospec=True, side_effect=stop_after_row):
            initial = pipeline.invoke()
        run_id = pipeline.last_run()
        if case.startswith("fresh"):
            assert initial.exit_code != 0, initial.output
            assert failures == (1 if refusal else 2) and clock.pauses == []
            if refusal:
                assert ("model service refused the key" if refusal == 401 else "model service reports no credit") in initial.output
                with pipeline.database() as db, db.connection() as conn:
                    refused = conn.execute(select(calls_table.c.error_json).where(calls_table.c.call_type == "llm")).scalar_one()
                assert json.loads(refused)["category"] == ("key_refused" if refusal == 401 else "no_credit")
            assert _checks(pipeline, run_id) == ["failed"]
            return
        assert initial.exit_code == 3, initial.output
        assert _checks(pipeline, run_id) == ["completed"]
        assert pipeline.attempts(run_id) == [(0, 0, "completed", 2)]
        starting = False
        clock.clear()
        with monkeypatch.context() as fault:
            if audit:

                def fail_close(*args: Any, **kwargs: Any) -> None:
                    raise RuntimeError("controlled audit write failure")

                fault.setattr(ExecutionRepository, "complete_operation", fail_close)
            resumed = _resume(tmp_path, run_id)
        checks = _checks(pipeline, run_id)[1:]
        if refusal and not clock.cancel and not audit:
            _completed(resumed)
            assert failures == 2 and checks == ["failed", "failed", "completed"] and clock.pauses == [5, 10]
            assert ("The model service refuses the key" if refusal == 401 else "The model service reports no credit") in resumed.output
        elif case in ("returns", "gateway", "long"):
            _completed(resumed)
            rounds = {"returns": 2, "gateway": 1, "long": 61}[case]
            assert checks == ["failed"] * rounds + ["completed"]
            assert failures == (3 if gateway else 2 * rounds)
            assert clock.pauses == [min(5 * 2**i, 300) for i in range(rounds)]
            with pipeline.database() as db, db.connection() as conn:
                refs = (
                    conn.execute(
                        select(operations_table.c.output_data_ref)
                        .where(operations_table.c.operation_type == "runtime_preflight")
                        .order_by(operations_table.c.occurrence_index)
                    )
                    .scalars()
                    .all()
                )
            payloads = FilesystemPayloadStore(tmp_path / "payloads")
            assert [json.loads(payloads.retrieve(ref))["attempt_count"] for ref in refs] == [1] + [2] * rounds + [2 if gateway else 1]
        else:
            assert resumed.exit_code != 0, resumed.output
            assert failures == (1 if case == "moderated" or refusal else 2)
            assert checks == ["open" if audit else "failed"]
            assert clock.pauses == ([5] if clock.cancel else [])
            if audit:
                assert resumed.exit_code == 4 and "was not recorded" in resumed.output
            if case == "moderated":
                assert "HTTP 403 | provider error body redacted" in resumed.output
                assert "refused the key" not in resumed.output
            if clock.cancel:
                assert resumed.exit_code == 3
                if refusal:
                    reason = "refused the key" if refusal == 401 else "reported no credit"
                    assert f"The model service {reason} during the start-up check. The run was stopped." in resumed.output
                    assert "model service did not answer" not in resumed.output
                else:
                    assert "model service did not answer" in resumed.output
            with pipeline.database() as db, db.connection() as conn:
                status = conn.execute(select(runs_table.c.status)).scalar_one()
            assert status == (RunStatus.INTERRUPTED if clock.cancel else RunStatus.FAILED).value
            return
        assert pipeline.attempts(run_id) == [(row, 0, "completed", 2) for row in range(3)]
        assert [json.loads(line)["n"] for line in pipeline.artifacts[0].read_text().splitlines()] == [0, 1, 2]
        pipeline.settings["replay_from"] = run_id
        _completed(pipeline.replay())
        assert _checks(pipeline, pipeline.last_run()) == ["completed"]
        if case == "refused":
            assert repeated_key is not None
            with pipeline.database() as db, db.connection() as conn:
                response_refs = conn.execute(select(calls_table.c.response_ref).where(calls_table.c.response_ref.is_not(None))).scalars()
                retained = [FilesystemPayloadStore(tmp_path / "payloads").retrieve(ref) for ref in response_refs]
            assert retained and all(repeated_key.encode() not in payload for payload in retained)
        if case == "gateway":
            # Verify must see the same final round: one 503, then readiness and a smoke completion.
            failures = 2
        _completed(pipeline.verify({**_NAMES}))
        assert _checks(pipeline, pipeline.last_run()) == ["completed"]
        if case == "gateway":
            assert failures == 3
