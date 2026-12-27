"""Public resume proof for bounded sink-effect lease waiting."""

from __future__ import annotations

import fcntl
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, cast
from unittest.mock import Mock, create_autospec

import pytest
from sqlalchemy import select, update

from elspeth.contracts import RunStatus, SinkProtocol, SourceProtocol
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.sink_effects import SinkEffectState
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings, SourceSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB, SQLiteBeginBusy
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.execution import sink_effect_finalization, sink_effect_lifecycle
from elspeth.core.landscape.execution.sink_effects import SinkEffectRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table, sink_effect_attempts_table, sink_effects_table, token_work_items_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
)
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.sinks import _local_file_effects
from elspeth.plugins.sinks.json_sink import JSONSink
from tests.fixtures.base_classes import as_sink, as_source, inject_write_failure
from tests.fixtures.landscape import expire_sink_effect_lease
from tests.fixtures.plugins import ListSource


class _LeaseWaitClock:
    """Pace mock polls while advancing a held lease on its database clock."""

    def __init__(
        self,
        clock: MockClock,
        effects: SinkEffectRepository,
        effect_id: str,
        expire_lease: Callable[[], None],
    ) -> None:
        self.clock = clock
        self.effects = effects
        self.effect_id = effect_id
        self.expire_lease = expire_lease
        self.poll_sleeps: list[float] = []
        self.initial_remaining_validity: float | None = None
        self.expiration_delay: float | None = None
        self.expired = False

    def sleep(self, seconds: float) -> None:
        assert seconds > 0.0
        if not self.poll_sleeps:
            self.initial_remaining_validity = self.effects.lease_validity_seconds(self.effect_id)
            # SQLite validity is measured at whole-second database time.
            # Strict takeover crosses the next second after the deadline;
            # a lease already expired between observation and sleep needs no wait.
            self.expiration_delay = 0.0 if self.initial_remaining_validity is None else self.initial_remaining_validity + 1.0
        self.poll_sleeps.append(seconds)
        self.clock.advance(seconds)
        assert self.expiration_delay is not None
        if not self.expired and sum(self.poll_sleeps) >= self.expiration_delay:
            self.expire_lease()
            self.expired = True


@pytest.mark.parametrize("remaining_validity", [0.0, 2.0])
def test_lease_wait_clock_expires_at_observed_database_boundary(remaining_validity: float) -> None:
    """Equality and a fresh lease both cross the next strict SQLite clock boundary."""
    effects = create_autospec(SinkEffectRepository, instance=True)
    effects.lease_validity_seconds.return_value = remaining_validity

    def expire_lease_callback() -> None:
        """Expire the test's observed lease."""

    expire_lease = create_autospec(expire_lease_callback)
    lease_clock = _LeaseWaitClock(MockClock(), effects, "effect", expire_lease)
    boundary = remaining_validity + 1.0

    while sum(lease_clock.poll_sleeps) < boundary:
        expire_lease.assert_not_called()
        lease_clock.sleep(0.25)

    expire_lease.assert_called_once_with()
    effects.lease_validity_seconds.assert_called_once_with("effect")
    # Another poll cannot age the same lease twice.
    lease_clock.sleep(0.25)
    expire_lease.assert_called_once_with()


def _pipeline(output: Path) -> tuple[PipelineConfig, ExecutionGraph]:
    source = ListSource([{"id": 1, "value": "once"}], on_success="output")
    sink_options = {
        "path": str(output),
        "format": "jsonl",
        "mode": "write",
        "schema": {"mode": "observed"},
    }
    sink = inject_write_failure(JSONSink(sink_options), "discard")
    graph = ExecutionGraph.from_plugin_instances(
        sources={"primary": cast(SourceProtocol, source)},
        source_settings_map={
            "primary": SourceSettings(
                plugin=source.name,
                on_success="output",
                options={},
            )
        },
        transforms=[],
        sinks={"output": cast(SinkProtocol, sink)},
        aggregations={},
        gates=[],
    )
    return (
        PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"output": as_sink(sink)},
            sink_effect_modes={"output": "write"},
        ),
        graph,
    )


def test_busy_file_lock_warns_by_output_name_after_five_seconds_then_each_minute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    output = tmp_path / "private.jsonl"
    config, graph = _pipeline(output)
    clock = MockClock()
    ticks = iter([4, 5, 6, 64, 65, 124, 125])
    warnings: list[tuple[float, str]] = []

    def use_clock(coordinator: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            monkeypatch.setattr(coordinator, "_clock", clock)
            caplog.clear()

    with _local_file_effects._lock_path(output).open("a+b") as handle, LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        fcntl.flock(handle, fcntl.LOCK_EX)

        def wait(_delay: float) -> None:
            now = clock.monotonic()
            warnings.extend((now, record.getMessage()) for record in caplog.records if record.levelname == "WARNING")
            caplog.clear()
            if now == 125:
                fcntl.flock(handle, fcntl.LOCK_UN)
            else:
                clock.advance(next(ticks) - now)

        monkeypatch.setattr(SinkEffectCoordinator, "_fault", use_clock)
        monkeypatch.setattr(_local_file_effects, "time", Mock(wraps=time, sleep=wait))
        Orchestrator(db).run(config, graph=graph, payload_store=FilesystemPayloadStore(tmp_path / "payloads"), shutdown_event=Event())
    assert warnings == [(at, "Output 'output' is waiting for its local file lock.") for at in (5, 65, 125)]
    assert json.loads(output.read_text()) == {"id": 1, "value": "once"}


@pytest.mark.parametrize(("stop_at", "release_at"), [(0, 1), (0, 5), (0, 6), (60, 61), (60, 66), (0, None)])
def test_finished_row_gets_five_seconds_for_the_file_lock_after_a_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: int, release_at: int | None
) -> None:
    output = tmp_path / "finished.jsonl"
    config, graph = _pipeline(output)
    clock, stop = MockClock(), Event()

    def before_write(coordinator: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            monkeypatch.setattr(coordinator, "_clock", clock)
            if stop_at == 0:
                stop.set()

    with _local_file_effects._lock_path(output).open("a+b") as handle, LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        fcntl.flock(handle, fcntl.LOCK_EX)

        def wait(_delay: float) -> None:
            clock.advance(1)
            if release_at is None:
                # The signal handler delivers the second Ctrl-C as an interrupt.
                raise KeyboardInterrupt
            if clock.monotonic() == stop_at:
                stop.set()
            if clock.monotonic() == release_at:
                fcntl.flock(handle, fcntl.LOCK_UN)

        monkeypatch.setattr(SinkEffectCoordinator, "_fault", before_write)
        monkeypatch.setattr(_local_file_effects, "time", Mock(wraps=time, sleep=wait))
        store = FilesystemPayloadStore(tmp_path / "payloads")
        if release_at is None:
            with pytest.raises(KeyboardInterrupt):
                Orchestrator(db).run(config, graph=graph, payload_store=store, shutdown_event=stop)
            assert clock.monotonic() == 1
            assert not output.exists()
        elif release_at <= stop_at + 5:
            Orchestrator(db).run(config, graph=graph, payload_store=store, shutdown_event=stop)
            assert clock.monotonic() == release_at
            assert json.loads(output.read_text()) == {"id": 1, "value": "once"}
        else:
            with pytest.raises(GracefulShutdownError):
                Orchestrator(db).run(config, graph=graph, payload_store=store, shutdown_event=stop)
            assert clock.monotonic() == stop_at + 5
            assert not output.exists()
            with db.read_only_connection() as conn:
                assert conn.scalars(select(runs_table.c.status)).one() == RunStatus.INTERRUPTED.value


@pytest.mark.parametrize("stop_at", ["before_wait", "during_wait"])
def test_stop_during_unanswered_renewal_after_publication_keeps_the_commit_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: str
) -> None:
    stop = Event()
    config, graph = _pipeline(tmp_path / "output.jsonl")
    renew = Mock(
        spec=SinkEffectRepository.heartbeat_lease,
        side_effect=[SQLiteBeginBusy("busy renewing the lease"), AssertionError("retried after stop")],
    )

    def cancel(_delay: float) -> bool:
        stop.set()
        return True

    wait = Mock(spec=stop.wait, side_effect=cancel)

    def stop_after_write(coordinator: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        if seam is not SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
            return
        monkeypatch.setattr(coordinator._effects, "heartbeat_lease", renew)
        monkeypatch.setattr(stop, "wait", wait)
        if stop_at == "before_wait":
            stop.set()

    monkeypatch.setattr(SinkEffectCoordinator, "_fault", stop_after_write)
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        with pytest.raises(GracefulShutdownError):
            Orchestrator(db).run(config, graph=graph, payload_store=FilesystemPayloadStore(tmp_path / "payloads"), shutdown_event=stop)
        renew.assert_called_once()
        assert wait.call_count == (1 if stop_at == "during_wait" else 0)
        with db.read_only_connection() as conn:
            assert conn.scalars(select(runs_table.c.status)).one() == RunStatus.INTERRUPTED.value
            attempts = sink_effect_attempts_table.c
            assert conn.scalars(select(attempts.state).where(attempts.action == "commit")).all() == ["response_lost"]


@pytest.mark.parametrize("lease_expired_during_reopen", [False, True])
def test_fresh_database_reopen_public_resume_waits_for_effect_lease_and_preserves_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lease_expired_during_reopen: bool,
) -> None:
    """A same-process injected response loss resumes once after DB reopen."""
    database_path = tmp_path / "audit.db"
    payload_path = tmp_path / "payloads"
    output = tmp_path / "output.jsonl"
    database_url = f"sqlite:///{database_path}"
    lease_ttl = timedelta(seconds=2)
    clock = MockClock(start=datetime.now(UTC).timestamp())
    held_lease: list[_LeaseWaitClock] = []
    refresh_for_resume: Callable[[], None] | None = None

    def advance_clock(seconds: float) -> None:
        assert held_lease
        held_lease[0].sleep(seconds)

    original_init = SinkEffectCoordinator.__init__

    def initialize_with_deterministic_lease(self: SinkEffectCoordinator, *args: Any, **kwargs: Any) -> None:
        nonlocal refresh_for_resume
        kwargs.update(
            lease_ttl=lease_ttl,
            clock=clock,
            sleep=advance_clock,
            poll_interval=0.25,
        )
        original_init(self, *args, **kwargs)
        if refresh_for_resume is not None:
            refresh_for_resume()
            refresh_for_resume = None

    lost_response = False
    original_fault = SinkEffectCoordinator._fault

    def lose_first_publication_response(
        self: SinkEffectCoordinator,
        seam: SinkEffectExecutionSeam,
    ) -> None:
        nonlocal lost_response
        if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN and not lost_response:
            lost_response = True
            raise SinkEffectInjectedFault(seam)
        original_fault(self, seam)

    monkeypatch.setattr(sink_effect_lifecycle, "now", clock.now_utc)
    monkeypatch.setattr(sink_effect_finalization, "now", clock.now_utc)
    monkeypatch.setattr(SinkEffectCoordinator, "__init__", initialize_with_deterministic_lease)
    monkeypatch.setattr(SinkEffectCoordinator, "_fault", lose_first_publication_response)

    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    db = LandscapeDB(database_url)
    checkpoint_manager = CheckpointManager(db)
    config, graph = _pipeline(output)
    try:
        with pytest.raises(SinkEffectInjectedFault) as captured:
            Orchestrator(
                db,
                checkpoint_manager=checkpoint_manager,
                checkpoint_config=checkpoint_config,
            ).run(
                config,
                graph=graph,
                payload_store=FilesystemPayloadStore(payload_path),
            )
        assert captured.value.seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN

        with db.engine.connect() as connection:
            run_id = str(connection.scalar(select(runs_table.c.run_id)))
            scheduler_before = tuple(
                connection.scalars(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id))
            )
        factory = RecorderFactory(db, payload_store=FilesystemPayloadStore(payload_path))
        (effect_before,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        (operation_before,) = tuple(
            operation for operation in factory.execution.get_operations_for_run(run_id) if operation.sink_effect_id is not None
        )
        assert effect_before.state is SinkEffectState.IN_FLIGHT
        assert effect_before.lease_expires_at is not None
        assert effect_before.lease_expires_at.replace(tzinfo=UTC) > clock.now_utc()
        assert operation_before.sink_effect_id == effect_before.effect_id
        assert operation_before.status == "open"
        assert operation_before.completed_at is None
        assert scheduler_before == ("pending_sink",)
        assert checkpoint_manager.get_latest_checkpoint(run_id) is not None
        assert [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()] == [{"id": 1, "value": "once"}]
    finally:
        db.close()

    reopened = LandscapeDB(database_url)
    reopened_checkpoints = CheckpointManager(reopened)
    resumed_config, resumed_graph = _pipeline(output)
    try:
        if lease_expired_during_reopen:
            expire_sink_effect_lease(reopened.engine, effect_before.effect_id)

        def expire_held_lease() -> None:
            expire_sink_effect_lease(reopened.engine, effect_before.effect_id)

        def refresh_foreign_lease_before_wait() -> None:
            # Reopen and recovery may outlive the original lease under CI load.
            # Set the test's live-foreign-lease precondition at the resumed sink
            # coordinator, retaining all persisted execution authority.
            with reopened.engine.begin() as connection:
                database_now = read_landscape_transaction_time(connection)
                refreshed = connection.execute(
                    update(sink_effects_table)
                    .where(sink_effects_table.c.effect_id == effect_before.effect_id)
                    .where(sink_effects_table.c.lease_owner == effect_before.lease_owner)
                    .where(sink_effects_table.c.generation == effect_before.generation)
                    .where(sink_effects_table.c.state == SinkEffectState.IN_FLIGHT.value)
                    .values(lease_heartbeat_at=database_now, lease_expires_at=database_now + lease_ttl)
                )
                assert refreshed.rowcount == 1

        refresh_for_resume = None if lease_expired_during_reopen else refresh_foreign_lease_before_wait
        lease_clock = _LeaseWaitClock(
            clock,
            RecorderFactory(reopened).execution.sink_effects,
            effect_before.effect_id,
            expire_held_lease,
        )
        held_lease.append(lease_clock)
        recovery = RecoveryManager(reopened, reopened_checkpoints)
        check = recovery.can_resume(run_id, resumed_graph)
        assert check.can_resume, check.reason
        resume_point = recovery.get_resume_point(run_id, resumed_graph)
        assert resume_point is not None

        result = Orchestrator(
            reopened,
            checkpoint_manager=reopened_checkpoints,
            checkpoint_config=checkpoint_config,
        ).resume(
            resume_point,
            resumed_config,
            resumed_graph,
            payload_store=FilesystemPayloadStore(payload_path),
        )

        assert result.status is RunStatus.COMPLETED
        factory = RecorderFactory(reopened, payload_store=FilesystemPayloadStore(payload_path))
        (effect_after,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        (operation_after,) = tuple(
            operation for operation in factory.execution.get_operations_for_run(run_id) if operation.sink_effect_id is not None
        )
        assert effect_after.state is SinkEffectState.FINALIZED
        assert effect_after.effect_id == effect_before.effect_id
        assert effect_after.artifact_id == effect_before.artifact_id
        assert effect_after.generation > effect_before.generation
        assert operation_after.operation_id == operation_before.operation_id
        assert operation_after.sink_effect_id == effect_after.effect_id
        assert operation_after.status == "completed"
        assert operation_after.completed_at is not None
        (artifact,) = factory.execution.get_artifacts(run_id)
        assert artifact.artifact_id == effect_before.artifact_id
        assert artifact.sink_effect_id == effect_before.effect_id

        with reopened.engine.connect() as connection:
            scheduler_after = tuple(
                connection.scalars(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id))
            )
        assert scheduler_after == ("terminal",)
        assert reopened_checkpoints.get_latest_checkpoint(run_id) is None
        poll_sleeps = lease_clock.poll_sleeps
        if lease_expired_during_reopen:
            assert not poll_sleeps
        else:
            assert poll_sleeps
            assert all(0.0 < seconds <= 0.25 for seconds in poll_sleeps)
            assert lease_clock.expiration_delay is not None
            assert sum(poll_sleeps) <= lease_clock.expiration_delay + 0.25
        assert [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()] == [{"id": 1, "value": "once"}]
    finally:
        reopened.close()
