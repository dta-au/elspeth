"""Who may continue a run that a service admitted with a start permit.

While such a run is RUNNING the service continues it by itself, so any other
resume is refused inside the seat takeover. Once the run has ended FAILED or
INTERRUPTED (by its own failure, or by ``elspeth abandon``) any resume may
take it.
"""

import threading
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.checkpoint.recovery import NonResumableRunError, check_run_open_to_command_line_resume
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.landscape.schema import run_coordination_table, run_sources_table, runs_table
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from tests.e2e.recovery.harness import _SOURCE_ROWS, _T0, _build_pipeline, _coordination_events, _run_to_interrupted_checkpoint
from tests.fixtures.plugins import CollectSink
from tests.fixtures.run_payload_admission import WEB_POLICY


@dataclass(frozen=True)
class _ServiceRun:
    db: LandscapeDB
    run_id: str
    payload_root: Path
    checkpoint_config: RuntimeCheckpointConfig
    payload_policy: RunPayloadPolicy | None = None

    def resume(self, **resume_arguments: bool) -> tuple[RunStatus, CollectSink]:
        """Resume through the public entry, as a new process would."""
        fresh_db = LandscapeDB.from_url(self.db.connection_string, create_tables=False)
        try:
            checkpoints = CheckpointManager(fresh_db)
            config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
            point = RecoveryManager(fresh_db, checkpoints).get_resume_point(self.run_id, graph)
            assert point is not None
            orchestrator = Orchestrator(
                fresh_db, checkpoint_manager=checkpoints, checkpoint_config=self.checkpoint_config, clock=MockClock(start=_T0)
            )
            result = orchestrator.resume(
                point,
                config,
                graph,
                payload_store=FilesystemPayloadStore(self.payload_root),
                payload_policy=self.payload_policy,
                **resume_arguments,
            )
            return result.status, sink
        finally:
            fresh_db.close()

    def status(self) -> str:
        with self.db.engine.connect() as conn:
            return str(conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == self.run_id)).scalar_one())

    def seat(self) -> tuple[int, str | None]:
        seat = run_coordination_table.c
        with self.db.engine.connect() as conn:
            row = conn.execute(select(seat.leader_epoch, seat.leader_worker_id).where(seat.run_id == self.run_id)).one()
        return int(row.leader_epoch), row.leader_worker_id


def _service_admitted_run(tmp_path: Path, status: RunStatus) -> _ServiceRun:
    """A run started under a start permit, every row read, written and checkpointed, left at ``status`` with no leader.

    The real pipeline runs to a requested stop after its last row. The source
    had finished at that instant, so its lifecycle is set to the value a
    finished source records. ``status`` RUNNING is what a leader that stopped
    without recording an end leaves behind.
    """
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    permit = RunStartPermitBinding("service-admitted-run", "permit-1", 1, "a" * 64)
    payload = stage_for_permit(db, root=tmp_path / "payloads", permit=permit, policy=WEB_POLICY)
    payload_root = payload.store.binding.root
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    stop = threading.Event()
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS, shutdown_event=stop, interrupt_after=len(_SOURCE_ROWS))
    orchestrator = Orchestrator(
        db, checkpoint_manager=CheckpointManager(db), checkpoint_config=checkpoint_config, clock=MockClock(start=_T0)
    )
    with pytest.raises(GracefulShutdownError):
        orchestrator.run(
            config,
            graph,
            payload_store=payload.store,
            payload_context=payload,
            payload_policy=WEB_POLICY,
            shutdown_event=stop,
            run_id=permit.run_id,
            run_start_permit=permit,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
    # Every row is written once already, so a resume that writes any row writes it twice.
    assert sink.results == _SOURCE_ROWS
    admission = RunStartAdmissionRepository(db).observe(permit)
    assert admission is not None and admission.state is RunStartAdmissionState.EXECUTING
    assert RecorderFactory(db).run_coordination.seat_holder(run_id=permit.run_id) is None
    with db.engine.begin() as conn:
        conn.execute(
            run_sources_table.update()
            .where(run_sources_table.c.run_id == permit.run_id, run_sources_table.c.source_name == "primary")
            .values(lifecycle_state="exhausted")
        )
        header = runs_table.update().where(runs_table.c.run_id == permit.run_id)
        if status is RunStatus.RUNNING:
            conn.execute(header.values(status=RunStatus.RUNNING, completed_at=None, reproducibility_grade=None))
        else:
            conn.execute(header.values(status=status))
    return _ServiceRun(
        db=db, run_id=permit.run_id, payload_root=payload_root, checkpoint_config=checkpoint_config, payload_policy=WEB_POLICY
    )


def test_resume_of_a_running_service_run_is_refused_with_nothing_written(tmp_path: Path) -> None:
    run = _service_admitted_run(tmp_path, RunStatus.RUNNING)
    seat_before = run.seat()
    events_before = _coordination_events(run.db, run.run_id)

    with pytest.raises(NonResumableRunError) as refused:
        run.resume()

    assert refused.value.cause is ResumeRefusalCause.RUN_OWNED_BY_ADMITTING_SERVICE
    assert "elspeth abandon" in refused.value.reason
    # The dry runs ask this check instead of claiming the seat: the same answer in the same words.
    announced = check_run_open_to_command_line_resume(run.db, run.run_id)
    assert (announced.cause, announced.reason) == (refused.value.cause, refused.value.reason)
    assert run.status() == RunStatus.RUNNING
    assert run.seat() == seat_before
    assert _coordination_events(run.db, run.run_id) == events_before


def test_the_admitting_service_resumes_its_own_running_run(tmp_path: Path) -> None:
    run = _service_admitted_run(tmp_path, RunStatus.RUNNING)

    status, sink = run.resume(resumed_by_admitting_service=True)

    assert status is RunStatus.COMPLETED
    assert sink.results == []
    assert run.status() == RunStatus.COMPLETED


@pytest.mark.parametrize("ended", [RunStatus.FAILED, RunStatus.INTERRUPTED])
def test_an_ended_service_run_is_open_to_any_resume(tmp_path: Path, ended: RunStatus) -> None:
    run = _service_admitted_run(tmp_path, ended)

    status, sink = run.resume()

    assert status is RunStatus.COMPLETED
    assert sink.results == []
    assert run.status() == RunStatus.COMPLETED


def test_abandon_ends_a_running_service_run_and_resume_then_takes_it(tmp_path: Path) -> None:
    run = _service_admitted_run(tmp_path, RunStatus.RUNNING)
    with pytest.raises(NonResumableRunError):
        run.resume()

    outcome = abandon_leaderless_run(run.db, run.run_id, payload_binding=require_ready_payload_root(run.db, run.payload_root))

    assert outcome.run_status is RunStatus.INTERRUPTED
    assert run.status() == RunStatus.INTERRUPTED
    assert run.seat()[1] is None
    status, sink = run.resume()
    assert status is RunStatus.COMPLETED
    assert sink.results == []
    assert run.status() == RunStatus.COMPLETED


def test_a_running_run_without_a_start_permit_is_resumable_as_before(tmp_path: Path) -> None:
    """Negative control: the refusal reads the start permit, not the RUNNING status."""
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    with crashed.db.engine.begin() as conn:
        conn.execute(
            runs_table.update()
            .where(runs_table.c.run_id == crashed.run_id)
            .values(status=RunStatus.RUNNING, completed_at=None, reproducibility_grade=None)
        )
    run = _ServiceRun(
        db=crashed.db, run_id=crashed.run_id, payload_root=crashed.payload_store.base_path, checkpoint_config=crashed.checkpoint_config
    )

    status, sink = run.resume()

    assert status is RunStatus.COMPLETED
    assert sink.results == []
