from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update

from elspeth.contracts import PipelineRow, RunStatus
from elspeth.contracts.coordination import (
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    LeaderInfo,
)
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    token_work_items_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.results import TransformResult
from tests.e2e.recovery.harness import (
    _DEFAULT_LEASE_SECONDS,
    _SOURCE_ROWS,
    _T0,
    _build_pipeline,
    _craft_crashed_lease,
    _CrashedRun,
    _duplicate_terminal_outcome_tokens,
    _PassthroughTransform,
    _run_to_interrupted_checkpoint,
)
from tests.fixtures.landscape import expire_leader_seat, expire_worker
from tests.fixtures.landscape_outage import SqliteFault, StatementFault, real_sqlite_error
from tests.fixtures.plugins import CollectSink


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


_PENDING_ROW = {"id": 3, "value": 30}
