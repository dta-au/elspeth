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

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import Any

import pytest
from sqlalchemy import Connection, delete, event, select, update
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts import BatchStatus, CallStatus, CallType, Determinism, PipelineRow, RunStatus
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import (
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    CoordinationToken,
    LeaderInfo,
    StoreUnansweredPolicy,
)
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectLease
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_result_outputs_table,
    aggregation_results_table,
    batches_table,
    sink_effects_table,
    token_work_items_table,
)
from elspeth.core.landscape.unanswered import store_unanswered_reason
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.executors.sink_effects import _SinkEffectLeaseHeartbeat
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
from elspeth.engine.orchestrator.run_finalization import RunFinalization
from elspeth.engine.orchestrator.source_lifecycle_recorder import SourceLifecycleRecorder
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_stats import BatchStats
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
from tests.fixtures.landscape import expire_leader_seat, expire_sink_effect_lease, expire_worker
from tests.fixtures.landscape_outage import HeldWriteLock, SqliteFault, StatementFault, real_sqlite_error
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline import test_barrier_hold_payload as barrier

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
def _successor(crashed: _CrashedRun, *, output: CollectSink | None = None) -> Iterator[_Successor]:
    db = LandscapeDB.from_url(crashed.db.connection_string, create_tables=False)
    try:
        checkpoints = CheckpointManager(db)
        config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS, output=output)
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


def _crashed_with_one_pending_row(tmp_path: Path, *, db: LandscapeDB | None = None) -> _CrashedRun:
    """Three rows written, every source read to its end, and a fourth row that a dead worker had claimed."""
    clock = MockClock(start=_T0)
    crashed = _run_to_interrupted_checkpoint(tmp_path, clock, db=db)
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


def _seat_holder(crashed: _CrashedRun) -> LeaderInfo | None:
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


def _answers_again_before_the_end(monkeypatch: pytest.MonkeyPatch, fault: StatementFault) -> None:
    """The database is back when the run's own end is decided, so a failed end could be recorded."""
    real = RunFinalization.stop_heartbeat

    def stop_heartbeat(self: RunFinalization, heartbeat: Any) -> None:
        fault.disarm()
        real(self, heartbeat)

    monkeypatch.setattr(RunFinalization, "stop_heartbeat", stop_heartbeat)


def _claims_of_the_departed_leader_run_out(crashed: _CrashedRun) -> None:
    """Pass the time of the item lease, by the database's clock.

    A leader that could not reach the database could not give back the row it
    was working on either. The row stays claimed until its lease runs out, and
    a successor waits for that before it takes the row.
    """
    with crashed.db.write_connection() as conn:
        run_out = read_landscape_transaction_time(conn) - timedelta(seconds=1)
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.run_id == crashed.run_id, token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
            .values(lease_expires_at=run_out)
        )


def _time_of_the_departed_leader_runs_out(crashed: _CrashedRun) -> None:
    """Pass the time of everything the leader could not give back: its seat, its registration and its claims."""
    holder = _seat_holder(crashed)
    if holder is not None:
        expire_leader_seat(crashed.db, crashed.run_id)
        expire_worker(crashed.db.engine, holder.leader_worker_id, seconds_ago=2 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS)
    _claims_of_the_departed_leader_run_out(crashed)


@pytest.mark.parametrize("statements", [2, 3, 4, 10_000])
def test_an_outage_that_outlasts_the_failure_handling_leaves_the_run_for_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statements: int
) -> None:
    """The engine's own bookkeeping of the first error meets the same outage."""
    crashed = _crashed_with_one_pending_row(tmp_path)
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")
        _answers_again_before_the_end(monkeypatch, fault)
        _during_first_transform_call(monkeypatch, lambda: fault.arm(statements))

        with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)) as ended:
            first.resume(store_unanswered=_LEAVE)

        assert fault.raised >= 2, ended.value
        assert first.sink.results == []
    assert _status(crashed) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(crashed) is None

    _claims_of_the_departed_leader_run_out(crashed)
    _complete_and_check_output(crashed)


def test_an_outage_that_outlasts_the_leader_leaves_a_seat_that_lapses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seat cannot be given up either. It keeps a successor out until its time has run out, and no longer."""
    crashed = _crashed_with_one_pending_row(tmp_path)
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")
        _during_first_transform_call(monkeypatch, lambda: fault.arm(1_000_000))

        with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)) as ended:
            first.resume(store_unanswered=_LEAVE)

        assert first.sink.results == []
    assert _status(crashed) is RunStatus.RUNNING, repr(ended.value)
    holder = _seat_holder(crashed)
    assert holder is not None and holder.seat_live

    with pytest.raises(NonResumableRunError, match="live leader"), _successor(crashed):
        pass

    _time_of_the_departed_leader_runs_out(crashed)
    _complete_and_check_output(crashed)


def _the_heartbeat_finds_damage(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Every beat finds damage once the returned list holds something."""
    beat = RunCoordinationRepository.worker_heartbeat
    damaged: list[bool] = []

    def beat_or_find_damage(self: RunCoordinationRepository, **arguments: Any) -> Any:
        if damaged:
            raise AuditIntegrityError("the worker's registration is gone")
        return beat(self, **arguments)

    monkeypatch.setattr(RunCoordinationRepository, "worker_heartbeat", beat_or_find_damage)
    return damaged


def test_a_finding_of_the_heartbeat_thread_still_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The heartbeat found damage and the run's own thread met an outage before it could hear of it."""
    crashed = _crashed_with_one_pending_row(tmp_path)
    damaged = _the_heartbeat_finds_damage(monkeypatch)
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")

        def damage_then_outage() -> None:
            damaged.append(True)
            fault.arm()

        _during_first_transform_call(monkeypatch, damage_then_outage)

        # The heartbeat beats once more when it is stopped: that beat finds it.
        with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)):
            first.resume(store_unanswered=_LEAVE)

        assert fault.raised == 1
    assert _status(crashed) is RunStatus.FAILED
    assert _seat_holder(crashed) is None


@pytest.mark.parametrize("statements", [1, 10_000])
def test_an_outage_right_after_a_row_was_written_leaves_the_run_and_the_row_is_not_written_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statements: int
) -> None:
    crashed = _crashed_with_one_pending_row(tmp_path)
    real = CheckpointCoordinator.maybe_checkpoint
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")
        _answers_again_before_the_end(monkeypatch, fault)

        def checkpoint(self: CheckpointCoordinator, *args: Any, **arguments: Any) -> None:
            if first.sink.results and not fault.raised:
                fault.arm(statements)
            real(self, *args, **arguments)

        monkeypatch.setattr(CheckpointCoordinator, "maybe_checkpoint", checkpoint)

        with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)) as ended:
            first.resume(store_unanswered=_LEAVE)

        assert fault.raised >= 1, ended.value
        assert first.sink.results == [_PENDING_ROW]
    assert _status(crashed) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(crashed) is None

    _claims_of_the_departed_leader_run_out(crashed)
    with _successor(crashed) as successor:
        assert successor.resume() is RunStatus.COMPLETED
        assert successor.sink.results == []
    assert _status(crashed) is RunStatus.COMPLETED
    assert _duplicate_terminal_outcome_tokens(crashed.db, crashed.run_id) == []


@pytest.fixture
def held_lock(tmp_path: Path) -> Iterator[Callable[[], HeldWriteLock]]:
    """Open the other connection once the audit database exists."""
    opened: list[HeldWriteLock] = []

    def hold() -> HeldWriteLock:
        opened.append(HeldWriteLock(tmp_path / "audit.db"))
        return opened[-1]

    yield hold
    for lock in opened:
        lock.close()


def _record_a_call(ctx: Any) -> None:
    ctx.landscape.record_call(
        member_token=ctx.require_member_token(),
        work_item=ctx.require_work_item(),
        state_id=ctx.state_id,
        call_index=0,
        call_type=CallType.HTTP,
        status=CallStatus.SUCCESS,
        request_data=RawCallPayload({"ask": "one"}),
        response_data=RawCallPayload({"answer": "two"}),
    )


@pytest.mark.parametrize("row", ["that_recorded_a_call", "without_a_call"])
def test_a_lock_that_the_payload_ledger_gave_up_on_leaves_the_run_for_a_successor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    held_lock: Callable[[], HeldWriteLock],
    row: str,
) -> None:
    """The ledger lives in the audit database and reports the wait as an error of its own.

    Another connection really holds the write lock during every step of the
    ledger from the row's transform on, and lets go once the ledger has given
    up: from then on a failed end could be recorded.

    In a run that is under way, the payloads of a call and of a row's result
    are staged beside the database and registered afterwards by their owner's
    transaction, so those steps pass while the lock is held. The step that
    waits for the lock is the hold on the row that the output is about to
    write. The ledger's error reaches the run's end as it is; the forms inside
    a record error are judged in
    ``tests/unit/core/landscape/test_store_unanswered.py``.
    """
    crashed = _crashed_with_one_pending_row(tmp_path)
    lock = held_lock()
    given_up: list[Exception] = []
    supplied_under_the_lock: list[int] = []
    in_step = threading.Event()
    process = _PassthroughTransform.process
    acquire_many = LedgerStore.acquire_many

    def process_then_store(self: _PassthroughTransform, pending: PipelineRow, ctx: Any) -> TransformResult:
        if not given_up:
            in_step.set()
            if row == "that_recorded_a_call":
                _record_a_call(ctx)
        return process(self, pending, ctx)

    def acquire_against_the_lock(self: LedgerStore, **arguments: Any) -> Any:
        if not in_step.is_set() or given_up:
            return acquire_many(self, **arguments)
        lock.take()
        try:
            # Only this step gets a short time, so that the test need not wait for the real 30 seconds.
            passed = acquire_many(self, **{**arguments, "deadline": monotonic() + 1})
            supplied_under_the_lock.append(len(arguments["supplied"]))
            return passed
        except Exception as exc:
            given_up.append(exc)
            raise
        finally:
            lock.let_go()

    monkeypatch.setattr(_PassthroughTransform, "process", process_then_store)
    monkeypatch.setattr(LedgerStore, "acquire_many", acquire_against_the_lock)

    with _successor(crashed) as first:
        with pytest.raises(PayloadLedgerError) as ended:
            first.resume(store_unanswered=_LEAVE)
        assert first.sink.results == []
    assert [type(error) for error in given_up] in ([PayloadContentionError], [PayloadDeadlineError])
    assert ended.value is given_up[0]
    # A call brings its request and its response together; without a call no step brings two.
    assert (2 in supplied_under_the_lock) is (row == "that_recorded_a_call")
    assert _status(crashed) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(crashed) is None

    _claims_of_the_departed_leader_run_out(crashed)
    _complete_and_check_output(crashed)


@pytest.mark.parametrize("statements", [1, 10_000])
def test_an_outage_right_after_a_batch_result_was_committed_does_not_run_the_batch_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statements: int
) -> None:
    """The result is on record, only its check met the outage. The successor goes on from the recorded result."""
    monkeypatch.setattr(BatchStats, "determinism", Determinism.NON_DETERMINISTIC)
    batches: list[int] = []
    process = BatchStats.process

    def count(self: BatchStats, rows: list[PipelineRow], ctx: Any) -> TransformResult:
        batches.append(len(rows))
        return process(self, rows, ctx)

    monkeypatch.setattr(BatchStats, "process", count)
    body, documents, _prefix = barrier._ARMS["aggregation"]
    first = barrier.build_pipeline(tmp_path, body, documents)
    fault = StatementFault(first["db"].engine, real_sqlite_error("busy", tmp_path / "faults"))
    _answers_again_before_the_end(monkeypatch, fault)

    def go_away_with_the_result(conn: Connection) -> None:
        completed = select(batches_table.c.batch_id).where(batches_table.c.status == BatchStatus.COMPLETED.value)
        if not fault.raised and conn.execute(completed).first() is not None:
            fault.arm(statements)

    event.listen(first["db"].engine, "commit", go_away_with_the_result)

    with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)) as ended:
        first["orchestrator"].run(
            first["config"], graph=first["graph"], settings=first["settings"], payload_store=first["payload_store"], store_unanswered=_LEAVE
        )

    assert fault.raised >= 1, ended.value
    (run,) = RecorderFactory(first["db"]).run_lifecycle.list_runs()
    assert run.status is RunStatus.RUNNING, repr(ended.value)
    assert not first["output_path"].exists()
    assert batches == [len(documents)]
    url = first["db"].connection_string
    first["db"].close()

    with LandscapeDB.from_url(url, create_tables=False) as db:
        successor = barrier.build_pipeline(tmp_path, body, documents, db=db)
        assert barrier.resume_pipeline(successor).status is RunStatus.COMPLETED
        assert _duplicate_terminal_outcome_tokens(db, run.run_id) == []
    assert batches == [len(documents)]
    assert len(successor["output_path"].read_text().splitlines()) == 1


@pytest.mark.parametrize("receipt", ["differs", "is_missing"])
def test_a_batch_result_that_reads_back_wrong_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: str) -> None:
    """The database answered, and its answer is not the result that was written. That is a finding, not an outage."""
    monkeypatch.setattr(BatchStats, "determinism", Determinism.NON_DETERMINISTIC)
    body, documents, _prefix = barrier._ARMS["aggregation"]
    env = barrier.build_pipeline(tmp_path, body, documents)
    damaged: list[str] = []

    def damage_the_receipt(conn: Connection) -> None:
        if damaged or (batch_id := conn.execute(select(aggregation_results_table.c.batch_id)).scalar()) is None:
            return
        damaged.append(batch_id)
        if receipt == "differs":
            conn.execute(update(aggregation_results_table).values(output_hash="0" * 64))
            return
        for table in (aggregation_result_members_table, aggregation_result_outputs_table, aggregation_results_table):
            conn.execute(delete(table))

    event.listen(env["db"].engine, "commit", damage_the_receipt)

    with pytest.raises(LandscapePostCommitError) as ended:
        env["orchestrator"].run(
            env["config"], graph=env["graph"], settings=env["settings"], payload_store=env["payload_store"], store_unanswered=_LEAVE
        )

    assert len(damaged) == 1
    assert type(ended.value.__cause__) is AuditIntegrityError
    (run,) = RecorderFactory(env["db"]).run_lifecycle.list_runs()
    assert run.status is RunStatus.FAILED
    assert not env["output_path"].exists()


def test_a_finding_that_could_not_be_recorded_during_an_outage_still_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The outage hides nothing: the error that was being handled when it began was about the audit record itself."""
    crashed = _crashed_with_one_pending_row(tmp_path)
    with _successor(crashed) as first:
        fault = first.fault("busy", tmp_path / "faults")
        _answers_again_before_the_end(monkeypatch, fault)

        def find_damage_as_the_database_goes_away() -> None:
            fault.arm(10_000)
            raise AuditIntegrityError("a stored row does not match its hash")

        _during_first_transform_call(monkeypatch, find_damage_as_the_database_goes_away)

        with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)):
            first.resume(store_unanswered=_LEAVE)

        assert fault.raised >= 1
    assert _status(crashed) is RunStatus.FAILED
    assert _seat_holder(crashed) is None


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


@dataclass
class FreshRun:
    """A run that starts here, not one that is resumed."""

    db: LandscapeDB
    checkpoints: CheckpointManager
    checkpoint_config: RuntimeCheckpointConfig
    clock: MockClock
    payload_store: FilesystemPayloadStore
    config: PipelineConfig
    graph: ExecutionGraph
    sink: CollectSink

    @classmethod
    def on(cls, db: LandscapeDB, tmp_path: Path, **source_arguments: Any) -> FreshRun:
        config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS, **source_arguments)
        return cls(
            db=db,
            checkpoints=CheckpointManager(db),
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
            clock=MockClock(start=_T0),
            payload_store=FilesystemPayloadStore(tmp_path / "payloads"),
            config=config,
            graph=graph,
            sink=sink,
        )

    def start(self, **arguments: Any) -> RunStatus:
        orchestrator = Orchestrator(
            self.db, checkpoint_manager=self.checkpoints, checkpoint_config=self.checkpoint_config, clock=self.clock
        )
        return orchestrator.run(self.config, graph=self.graph, payload_store=self.payload_store, **arguments).status

    def recorded(self) -> _CrashedRun:
        """The run as the audit database holds it, for the same checks as a resumed one."""
        (run,) = RecorderFactory(self.db).run_lifecycle.list_runs()
        return _CrashedRun(
            db=self.db,
            payload_store=self.payload_store,
            checkpoint_mgr=self.checkpoints,
            checkpoint_config=self.checkpoint_config,
            clock=self.clock,
            run_id=run.run_id,
            graph=self.graph,
            repo=TokenSchedulerRepository(self.db.engine),
            factory=RecorderFactory(self.db, payload_store=self.payload_store),
            source_node_id="",
            journal_node_id="",
            journal_step_index=0,
            crashed_token_ids={},
        )


@pytest.fixture
def audit_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        yield db


def around_the_end_of_input(
    monkeypatch: pytest.MonkeyPatch, *, before: Callable[[], None] = lambda: None, after: Callable[[], None] = lambda: None
) -> None:
    """Act right before or right after the write that says the source was read to its end."""
    record = SourceLifecycleRecorder.record_source_end

    def record_source_end(self: SourceLifecycleRecorder, *args: Any, **arguments: Any) -> None:
        before()
        record(self, *args, **arguments)
        after()

    monkeypatch.setattr(SourceLifecycleRecorder, "record_source_end", record_source_end)


def test_a_blip_after_a_fresh_run_has_read_its_input_leaves_the_run_for_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB
) -> None:
    """The run that started here knows from its own memory that its source was read to its end."""
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    around_the_end_of_input(monkeypatch, after=fault.arm)

    with pytest.raises(_DATABASE_FAILURE) as ended:
        fresh.start(store_unanswered=_LEAVE)

    assert fault.raised == 1, ended.value
    assert fresh.sink.results == []
    left = fresh.recorded()
    assert _status(left) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(left) is None

    with _successor(left) as successor:
        assert successor.resume() is RunStatus.COMPLETED
        assert successor.sink.results == _SOURCE_ROWS
    assert _status(left) is RunStatus.COMPLETED
    assert _duplicate_terminal_outcome_tokens(left.db, left.run_id) == []


def _the_database_goes_away_while_the_output_is_in_its_call(monkeypatch: pytest.MonkeyPatch, fault: StatementFault, *, blip: bool) -> None:
    """Hold the output call open until the real renewal retries successfully or exhausts its confirmed lease."""
    in_the_call = threading.Event()
    renewal_met_the_outage = threading.Event()
    retry_succeeded = False
    lease_elapsed = False
    renew = _SinkEffectLeaseHeartbeat._run
    commit = CollectSink.commit_effect

    def renew_once_the_output_is_in_its_call(renewal: _SinkEffectLeaseHeartbeat, coordination_token: CoordinationToken) -> None:
        nonlocal lease_elapsed
        while not in_the_call.is_set():
            if renewal._stop_event.wait(0.005):
                return
        heartbeat = renewal._effects.heartbeat_lease

        def observe_retry(effect_id: str, *, retry: bool, **kwargs: Any) -> SinkEffectLease:
            nonlocal retry_succeeded
            if not fault.raised:
                if not blip:
                    # Shorten only the process's remaining retry budget. The
                    # successor must still find the original database lease.
                    renewal._retry_until = monotonic() + 0.25
                fault.arm(1 if blip else None)
            lease = heartbeat(effect_id, retry=retry, **kwargs)
            if retry:
                retry_succeeded = True
                renewal_met_the_outage.set()
            return lease

        monkeypatch.setattr(renewal._effects, "heartbeat_lease", observe_retry)
        # Bring the first beat forward from 100 seconds, keeping the ordinary retry delay.
        renewal._interval_seconds = 0.05
        renew(renewal, coordination_token)
        if renewal.failure_event.is_set():
            lease_elapsed = monotonic() >= renewal._retry_until
            renewal_met_the_outage.set()

    def commit_while_the_database_goes_away(self: CollectSink, plan: Any, ctx: Any) -> Any:
        result = commit(self, plan, ctx)
        if not in_the_call.is_set():
            in_the_call.set()
            assert renewal_met_the_outage.wait(60), "no lease renewal met the outage during the output's call"
            if blip:
                assert retry_succeeded
            else:
                assert lease_elapsed
        return result

    monkeypatch.setattr(_SinkEffectLeaseHeartbeat, "_run", renew_once_the_output_is_in_its_call)
    monkeypatch.setattr(CollectSink, "commit_effect", commit_while_the_database_goes_away)


def _output_leases_of_the_departed_leader_run_out(left: _CrashedRun) -> None:
    """Pass the time of the lease on the open output write, by the database's clock."""
    with left.db.read_only_connection() as conn:
        open_writes = conn.execute(
            select(sink_effects_table.c.effect_id).where(
                sink_effects_table.c.run_id == left.run_id, sink_effects_table.c.lease_expires_at.is_not(None)
            )
        ).scalars()
        effect_ids = list(open_writes)
    assert effect_ids, "the run left no output write under a lease"
    for effect_id in effect_ids:
        expire_sink_effect_lease(left.db.engine, effect_id)


def test_a_blip_during_the_final_output_lease_renewal_finishes_without_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB
) -> None:
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    _the_database_goes_away_while_the_output_is_in_its_call(monkeypatch, fault, blip=True)

    assert fresh.start(store_unanswered=_LEAVE) is RunStatus.COMPLETED
    assert fault.raised == 1
    assert fresh.sink.results == _SOURCE_ROWS
    recorded = fresh.recorded()
    assert _status(recorded) is RunStatus.COMPLETED
    assert _duplicate_terminal_outcome_tokens(recorded.db, recorded.run_id) == []


def test_an_outage_that_a_lease_renewal_met_during_the_final_output_leaves_the_run_for_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB
) -> None:
    """The error that the renewal stored ends the output's write. It is the database not answering, so the run is left.

    The output holds its rows. The successor finds them there and writes none again.
    """
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    with monkeypatch.context() as in_the_first_process:
        _answers_again_before_the_end(in_the_first_process, fault)
        _the_database_goes_away_while_the_output_is_in_its_call(in_the_first_process, fault, blip=False)

        with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)) as ended:
            fresh.start(store_unanswered=_LEAVE)

    fault.disarm()
    assert fault.raised >= 1, ended.value
    assert store_unanswered_reason(ended.value) is not None, repr(ended.value)
    assert fresh.sink.results == _SOURCE_ROWS
    left = fresh.recorded()
    assert _status(left) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(left) is None

    _time_of_the_departed_leader_runs_out(left)
    _output_leases_of_the_departed_leader_run_out(left)
    with _successor(left, output=fresh.sink) as successor:
        assert successor.resume() is RunStatus.COMPLETED
    assert fresh.sink.results == _SOURCE_ROWS
    assert _status(left) is RunStatus.COMPLETED
    assert _duplicate_terminal_outcome_tokens(left.db, left.run_id) == []


def test_a_finding_of_the_heartbeat_thread_still_fails_a_fresh_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB
) -> None:
    """The same outage as above, but the heartbeat found damage before the run could hear of it."""
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    damaged = _the_heartbeat_finds_damage(monkeypatch)

    def damage_then_outage() -> None:
        damaged.append(True)
        fault.arm()

    around_the_end_of_input(monkeypatch, after=damage_then_outage)

    # The heartbeat beats once more when it is stopped: that beat finds it.
    with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)):
        fresh.start(store_unanswered=_LEAVE)

    assert fault.raised == 1
    failed = fresh.recorded()
    assert _status(failed) is RunStatus.FAILED
    assert _seat_holder(failed) is None


def test_a_blip_while_a_successful_operation_is_closed_leaves_the_run_for_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB
) -> None:
    """The source was read to its end. Only the closing of that operation met the outage."""
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    complete = ExecutionRepository.complete_operation

    def complete_operation(self: ExecutionRepository, **arguments: Any) -> None:
        if arguments["status"] == "completed" and not fault.raised:
            fault.arm()
        complete(self, **arguments)

    monkeypatch.setattr(ExecutionRepository, "complete_operation", complete_operation)

    with pytest.raises((*_DATABASE_FAILURE, AuditIntegrityError)) as ended:
        fresh.start(store_unanswered=_LEAVE)

    assert fault.raised == 1, ended.value
    left = fresh.recorded()
    assert _status(left) is RunStatus.RUNNING, repr(ended.value)
    assert _seat_holder(left) is None

    with _successor(left) as successor:
        assert successor.resume() is RunStatus.COMPLETED
        assert fresh.sink.results + successor.sink.results == _SOURCE_ROWS
    assert _duplicate_terminal_outcome_tokens(left.db, left.run_id) == []


@pytest.mark.parametrize(
    ("first_error", "status"),
    [
        (AuditIntegrityError("a stored row does not match its hash"), RunStatus.FAILED),
        (RuntimeError("the source broke off"), RunStatus.RUNNING),
    ],
    ids=["a_finding", "an_ordinary_error"],
)
def test_an_outage_while_a_failed_operation_is_closed_hides_no_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB, first_error: Exception, status: RunStatus
) -> None:
    """The record error leaves the operation, and what the operation failed with is still seen behind it.

    An ordinary error is not on record. The run is as a process that died at that point would leave it.
    """
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    _answers_again_before_the_end(monkeypatch, fault)

    def fail_as_the_database_goes_away() -> None:
        fault.arm(10_000)
        raise first_error

    around_the_end_of_input(monkeypatch, after=fail_as_the_database_goes_away)

    with pytest.raises(LandscapeRecordError) as ended:
        fresh.start(store_unanswered=_LEAVE)

    assert fault.raised >= 1
    assert ended.value.__cause__ is not first_error
    assert (store_unanswered_reason(ended.value) is None) is (status is RunStatus.FAILED)
    assert _status(fresh.recorded()) is status, repr(ended.value)
    assert _seat_holder(fresh.recorded()) is None


def test_a_fresh_run_records_the_same_blip_as_failed_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB
) -> None:
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    around_the_end_of_input(monkeypatch, after=fault.arm)

    with pytest.raises(_DATABASE_FAILURE):
        fresh.start()

    assert fault.raised == 1
    assert _status(fresh.recorded()) is RunStatus.FAILED


def test_a_run_whose_end_of_input_could_not_be_written_is_recorded_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_db: LandscapeDB
) -> None:
    """The process saw the end of its input, the record did not. No resume would take such a run, so it is not left."""
    fresh = FreshRun.on(audit_db, tmp_path)
    fault = StatementFault(audit_db.engine, real_sqlite_error("busy", tmp_path / "faults"))
    around_the_end_of_input(monkeypatch, before=fault.arm)

    with pytest.raises(_DATABASE_FAILURE):
        fresh.start(store_unanswered=_LEAVE)

    assert fault.raised == 1
    ended = fresh.recorded()
    assert _status(ended) is RunStatus.FAILED
    assert _seat_holder(ended) is None


def test_a_users_stop_is_recorded_as_interrupted_even_when_asked_to_leave(tmp_path: Path, audit_db: LandscapeDB) -> None:
    stop = threading.Event()
    fresh = FreshRun.on(audit_db, tmp_path, shutdown_event=stop, interrupt_after=len(_SOURCE_ROWS))

    with pytest.raises(GracefulShutdownError):
        fresh.start(store_unanswered=_LEAVE, shutdown_event=stop)

    stopped = fresh.recorded()
    assert _status(stopped) is RunStatus.INTERRUPTED
    assert _seat_holder(stopped) is None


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


def _the_replaced_error_is_named(caplog: pytest.LogCaptureFixture, error: str) -> bool:
    guard = "elspeth.engine.orchestrator.authority_guard"
    return [record.args for record in caplog.records if record.name == guard] == [("_LeaseLost", error)]


def test_the_caller_is_asked_when_the_state_could_not_be_rebuilt(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """No row was reached yet, so nothing on the way has asked the caller."""
    crashed = _crashed_with_one_pending_row(tmp_path)
    lost: list[bool] = []

    def caller_authority() -> None:
        if lost:
            raise _LeaseLost

    with _successor(crashed) as first:
        fault = first.fault("full", tmp_path / "faults")

        def lose_the_lease_and_the_disk() -> None:
            lost.append(True)
            fault.arm()

        with pytest.raises(_LeaseLost):
            first.resume(pre_effect_guard=lose_the_lease_and_the_disk, check_coordination_latch=caller_authority)

        assert fault.raised == 1
    assert _status(crashed) is RunStatus.RUNNING
    assert _seat_holder(crashed) is None
    assert _the_replaced_error_is_named(caplog, "OperationalError")

    _complete_and_check_output(crashed)


def test_the_caller_is_asked_before_a_fresh_run_is_recorded_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, audit_db: LandscapeDB
) -> None:
    fresh = FreshRun.on(audit_db, tmp_path)
    lost: list[bool] = []

    def lose_the_lease_and_fail() -> None:
        lost.append(True)
        raise RuntimeError("the call failed because the caller's lease was gone")

    def caller_authority() -> None:
        if lost:
            raise _LeaseLost

    _during_first_transform_call(monkeypatch, lose_the_lease_and_fail)
    with pytest.raises(_LeaseLost):
        fresh.start(check_coordination_latch=caller_authority)

    left = fresh.recorded()
    assert _status(left) is RunStatus.RUNNING
    assert _seat_holder(left) is None
    assert _the_replaced_error_is_named(caplog, "RuntimeError")
