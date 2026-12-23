"""How a run ends when its audit database gives no answer.

By default the run is recorded as failed, as for any other error, and a later
resume continues it. A caller that continues its own runs may instead ask for
the run to be left: nothing is recorded, the seat is given up, and the run
stays RUNNING for a successor. That applies only to an error that is the
database not answering, and only to a run that has read all of its input.

The database error in these tests is one that SQLite itself raised, delivered
at a chosen statement of the real engine (``tests/fixtures/landscape_outage``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts import PipelineRow, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import StoreUnansweredPolicy
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.source_lifecycle_recorder import SourceLifecycleRecorder
from elspeth.plugins.infrastructure.results import TransformResult
from tests.e2e.recovery.harness import (
    _DEFAULT_LEASE_SECONDS,
    _SOURCE_ROWS,
    _T0,
    _build_pipeline,
    _coordination_events,
    _craft_crashed_lease,
    _CrashedRun,
    _duplicate_terminal_outcome_tokens,
    _PassthroughTransform,
    _run_to_interrupted_checkpoint,
)
from tests.fixtures.landscape_outage import SqliteFault, StatementFault, real_sqlite_error
from tests.fixtures.plugins import CollectSink

_PENDING_ROW = {"id": 3, "value": 30}
# A failed statement reaches the caller as the driver's error or, from a
# repository, as the audit record error that wraps it.
_DATABASE_FAILURE = (SQLAlchemyError, LandscapeRecordError)


_LEAVE = StoreUnansweredPolicy.LEAVE


@dataclass
class _Successor:
    """One resume of the crashed run on a database handle of its own, as a new process would hold."""

    db: LandscapeDB
    orchestrator: Orchestrator
    config: PipelineConfig
    graph: ExecutionGraph
    sink: CollectSink
    point: Any
    payload_store: FilesystemPayloadStore

    def resume(self, **arguments: Any) -> RunStatus:
        return self.orchestrator.resume(self.point, self.config, self.graph, payload_store=self.payload_store, **arguments).status

    def fault(self, kind: SqliteFault, workdir: Path) -> StatementFault:
        return StatementFault(self.db.engine, real_sqlite_error(kind, workdir))


@contextmanager
def _successor(crashed: _CrashedRun) -> Iterator[_Successor]:
    db = LandscapeDB.from_url(crashed.db.connection_string, create_tables=False)
    try:
        checkpoints = CheckpointManager(db)
        config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
        point = RecoveryManager(db, checkpoints).get_resume_point(crashed.run_id, graph)
        assert point is not None
        yield _Successor(
            db=db,
            orchestrator=Orchestrator(db, checkpoint_manager=checkpoints, checkpoint_config=crashed.checkpoint_config, clock=crashed.clock),
            config=config,
            graph=graph,
            sink=sink,
            point=point,
            payload_store=FilesystemPayloadStore(crashed.payload_store.base_path),
        )
    finally:
        db.close()


def _crashed_with_one_pending_row(tmp_path: Path) -> _CrashedRun:
    """Three rows written, every source read to its end, and a fourth row that a dead worker had claimed."""
    clock = MockClock(start=_T0)
    crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
    _craft_crashed_lease(crashed, ingest_sequence=3, lease_owner="crashed-worker-1", lease_seconds=_DEFAULT_LEASE_SECONDS)
    clock.advance(_DEFAULT_LEASE_SECONDS + 60)
    return crashed


def _during_first_transform_call(monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> None:
    """Run ``action`` inside the transform's next call, then let the transform answer as usual."""
    real = _PassthroughTransform.process
    pending = [action]

    def process(self: _PassthroughTransform, row: PipelineRow, ctx: Any) -> TransformResult:
        if pending:
            pending.pop()()
        return real(self, row, ctx)

    monkeypatch.setattr(_PassthroughTransform, "process", process)


def _status(crashed: _CrashedRun) -> RunStatus:
    run = RecorderFactory(crashed.db).run_lifecycle.get_run(crashed.run_id)
    assert run is not None
    return run.status


def _seat_holder(crashed: _CrashedRun) -> object:
    return RecorderFactory(crashed.db).run_coordination.seat_holder(run_id=crashed.run_id)


def _complete_and_check_output(crashed: _CrashedRun) -> None:
    """A successor finishes the run; the pending row is written once and no token is decided twice."""
    with _successor(crashed) as successor:
        assert successor.resume() is RunStatus.COMPLETED
        assert successor.sink.results == [_PENDING_ROW]
    assert _status(crashed) is RunStatus.COMPLETED
    assert _duplicate_terminal_outcome_tokens(crashed.db, crashed.run_id) == []


def test_a_blip_while_a_resumed_row_is_processed_leaves_the_run_for_a_successor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crashed = _crashed_with_one_pending_row(tmp_path)
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")
        _during_first_transform_call(monkeypatch, fault.arm)

        with pytest.raises(_DATABASE_FAILURE) as ended:
            first.resume(store_unanswered=_LEAVE)

        assert fault.raised == 1, ended.value
        assert first.sink.results == []
    assert _status(crashed) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(crashed) is None
    # The one end on record is that of the first process; the leader that was left out recorded none.
    assert len(_coordination_events(crashed.db, crashed.run_id, "finalize")) == 1

    _complete_and_check_output(crashed)


def test_a_blip_while_resume_rebuilds_its_state_leaves_the_run_for_a_successor(tmp_path: Path) -> None:
    crashed = _crashed_with_one_pending_row(tmp_path)
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")

        # The guard runs once the seat is taken and before the first statement
        # of the reconstruction that follows the takeover.
        with pytest.raises(_DATABASE_FAILURE) as ended:
            first.resume(pre_effect_guard=fault.arm, store_unanswered=_LEAVE)

        assert fault.raised == 1, ended.value
        assert first.sink.results == []
    assert _status(crashed) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(crashed) is None

    _complete_and_check_output(crashed)


def test_a_blip_after_a_fresh_run_has_read_its_input_leaves_the_run_for_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run that started here knows from its own memory that its source was read to its end."""
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    clock = MockClock(start=_T0)
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    orchestrator = Orchestrator(db, checkpoint_manager=checkpoints, checkpoint_config=checkpoint_config, clock=clock)
    fault = StatementFault(db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    record = SourceLifecycleRecorder.record_run_source_lifecycle

    def record_then_arm(self: SourceLifecycleRecorder, *args: Any, **arguments: Any) -> None:
        record(self, *args, **arguments)
        if RunSourceLifecycleState.EXHAUSTED in args:
            fault.arm()

    monkeypatch.setattr(SourceLifecycleRecorder, "record_run_source_lifecycle", record_then_arm)

    with pytest.raises(_DATABASE_FAILURE) as ended:
        orchestrator.run(config, graph=graph, payload_store=payload_store, store_unanswered=_LEAVE)

    assert fault.raised == 1, ended.value
    assert sink.results == []
    (run,) = RecorderFactory(db).run_lifecycle.list_runs()
    left = _CrashedRun(
        db=db,
        payload_store=payload_store,
        checkpoint_mgr=checkpoints,
        checkpoint_config=checkpoint_config,
        clock=clock,
        run_id=run.run_id,
        graph=graph,
        repo=TokenSchedulerRepository(db.engine),
        factory=RecorderFactory(db, payload_store=payload_store),
        source_node_id="",
        journal_node_id="",
        journal_step_index=0,
        crashed_token_ids={},
    )
    assert _status(left) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(left) is None

    with _successor(left) as successor:
        assert successor.resume() is RunStatus.COMPLETED
        assert successor.sink.results == _SOURCE_ROWS
    assert _status(left) is RunStatus.COMPLETED
    assert _duplicate_terminal_outcome_tokens(left.db, left.run_id) == []


def test_by_default_a_blip_records_the_run_as_failed_and_resume_accepts_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crashed = _crashed_with_one_pending_row(tmp_path)
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")
        _during_first_transform_call(monkeypatch, fault.arm)

        with pytest.raises(_DATABASE_FAILURE):
            first.resume()

        assert fault.raised == 1
    assert _status(crashed) is RunStatus.FAILED
    assert _seat_holder(crashed) is None
    assert RecoveryManager(crashed.db, crashed.checkpoint_mgr).can_resume(crashed.run_id, crashed.graph).can_resume

    _complete_and_check_output(crashed)


@pytest.mark.parametrize("kind", ["full", "corrupt"])
def test_a_database_that_answered_with_an_error_is_recorded_as_failed_even_when_asked_to_leave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: SqliteFault
) -> None:
    """A full disk and a file that is not a database are answers. They end the run as they always did."""
    crashed = _crashed_with_one_pending_row(tmp_path)
    with _successor(crashed) as first:
        fault = first.fault(kind, tmp_path / "faults")
        _during_first_transform_call(monkeypatch, fault.arm)

        with pytest.raises(_DATABASE_FAILURE):
            first.resume(store_unanswered=_LEAVE)

        assert fault.raised == 1
    assert _status(crashed) is RunStatus.FAILED
    assert _seat_holder(crashed) is None


def test_a_plugin_error_is_recorded_as_failed_even_when_asked_to_leave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crashed = _crashed_with_one_pending_row(tmp_path)

    def plugin_fails() -> None:
        raise RuntimeError("the transform itself failed")

    with _successor(crashed) as first:
        _during_first_transform_call(monkeypatch, plugin_fails)

        with pytest.raises(RuntimeError, match="the transform itself failed"):
            first.resume(store_unanswered=_LEAVE)

    assert _status(crashed) is RunStatus.FAILED
    assert _seat_holder(crashed) is None


def test_a_run_still_reading_its_input_is_recorded_as_failed_once_even_when_asked_to_leave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing can continue a run whose source was not read to its end, so it is not left."""
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    orchestrator = Orchestrator(db, checkpoint_manager=checkpoints, checkpoint_config=checkpoint_config, clock=MockClock(start=_T0))
    fault = StatementFault(db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    _during_first_transform_call(monkeypatch, fault.arm)

    with pytest.raises(_DATABASE_FAILURE):
        orchestrator.run(config, graph=graph, payload_store=FilesystemPayloadStore(tmp_path / "payloads"), store_unanswered=_LEAVE)

    assert fault.raised == 1
    runs = RecorderFactory(db).run_lifecycle.list_runs()
    assert [run.status for run in runs] == [RunStatus.FAILED]
    (run,) = runs
    assert RecorderFactory(db).run_coordination.seat_holder(run_id=run.run_id) is None
    assert len(_coordination_events(db, run.run_id, "finalize")) == 1
    assert sink.results == []


class _LeaseLost(Exception):
    """What a caller raises from its authority check once it no longer owns the run."""


def test_a_caller_that_lost_its_authority_is_asked_before_a_plugin_error_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The error reached the run as a plugin error, on a path that never asked the caller. The caller is asked before the stamp."""
    crashed = _crashed_with_one_pending_row(tmp_path)
    lost: list[bool] = []

    def lose_the_lease_and_fail() -> None:
        lost.append(True)
        raise RuntimeError("the call failed because the caller's lease was gone")

    def caller_authority() -> None:
        if lost:
            raise _LeaseLost

    with _successor(crashed) as first:
        _during_first_transform_call(monkeypatch, lose_the_lease_and_fail)

        with pytest.raises(_LeaseLost):
            first.resume(check_coordination_latch=caller_authority)

    assert _status(crashed) is RunStatus.RUNNING
    assert _seat_holder(crashed) is None

    _complete_and_check_output(crashed)
