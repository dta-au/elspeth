"""Admission refusal keeps its recovery marker until both stores are settled."""

from contextlib import nullcontext
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.blobs import BlobFinalizationError, BlobFinalizationResult
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import WriteLockHeldError
from elspeth.web.blobs.service import BlobServiceImpl
from tests.fixtures.landscape import leader_token_for
from tests.unit.web.execution.test_service import _execute_lease
from tests.unit.web.execution.test_service import _live_execute_lease as _live_execute_lease
from tests.unit.web.execution.test_service import broadcaster as broadcaster
from tests.unit.web.execution.test_service import execution_fixture as execution_fixture
from tests.unit.web.execution.test_service import mock_loop as mock_loop
from tests.unit.web.execution.test_service import mock_session_service as mock_session_service
from tests.unit.web.execution.test_service import mock_settings as mock_settings
from tests.unit.web.execution.test_service import real_loop as real_loop
from tests.unit.web.execution.test_service import service as service


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_running_landscape_is_failed_before_cleanup_ack(request, cleanup_fails):
    from unittest.mock import create_autospec

    execution_service = request.getfixturevalue("service")
    sessions = request.getfixturevalue("mock_session_service")
    loop = request.getfixturevalue("real_loop")
    with LandscapeDB.in_memory() as db:
        repositories = RecorderFactory(db)
        run = repositories.run_lifecycle.begin_run(
            {},
            CANONICAL_VERSION,
            run_id=str(uuid4()),
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        repositories.run_coordination.release_seat(token=leader_token_for(db, run.run_id))
        execution_service._blob_service = create_autospec(BlobServiceImpl, instance=True)
        execution_service._blob_service.finalize_run_output_blobs.return_value = BlobFinalizationResult(
            finalized=(),
            errors=(BlobFinalizationError(uuid4(), "OSError", "test cleanup failure"),) if cleanup_fails else (),
        )
        with (
            patch("elspeth.web.execution.service.open_landscape_db", return_value=nullcontext(db)),
        ):
            if cleanup_fails:
                with pytest.raises(RuntimeError, match="cleanup remains pending"):
                    loop.run_until_complete(execution_service._settle_admission_refusal(UUID(run.run_id), _execute_lease()))
                sessions.session_operation_authority.mutate.assert_not_called()
                # The failure is this run's alone, so the lease closes without it.
                loop.run_until_complete(_execute_lease().close())
                assert _execute_lease().closed
            else:
                loop.run_until_complete(execution_service._settle_admission_refusal(UUID(run.run_id), _execute_lease()))
                sessions.session_operation_authority.mutate.assert_called_once()
        assert repositories.run_lifecycle.get_run(run.run_id).status is RunStatus.FAILED


@pytest.mark.parametrize("initial_status", [RunStatus.RUNNING, RunStatus.FAILED, RunStatus.INTERRUPTED])
def test_refused_recovery_fences_displaced_writer(request, tmp_path, initial_status):
    """A changed policy can refuse a previously permitted run after its source drained."""
    from unittest.mock import create_autospec

    from sqlalchemy import select

    from elspeth.contracts.run_start import RunStartPermitBinding
    from elspeth.core.landscape.schema import RunSourceLifecycleState, payload_uses_table, run_coordination_table
    from elspeth.web.execution.recovery import observe_run
    from tests.fixtures.landscape import expire_leader_seat, expire_worker
    from tests.fixtures.run_payload_admission import begin_run_with_verified_file

    settings = request.getfixturevalue("mock_settings")
    settings.data_dir = tmp_path
    settings.landscape_url = f"sqlite:///{tmp_path}/audit.db"
    settings.payload_store_path = tmp_path / "configured-payloads"
    execution_service = request.getfixturevalue("service")
    sessions = request.getfixturevalue("mock_session_service")
    loop = request.getfixturevalue("real_loop")
    execution_service._blob_service = create_autospec(BlobServiceImpl, instance=True)
    execution_service._blob_service.finalize_run_output_blobs.return_value = BlobFinalizationResult(finalized=(), errors=())
    run_id = str(uuid4())
    permit = RunStartPermitBinding(run_id, "permit-1", 1, "e" * 64)
    with LandscapeDB.from_url(settings.get_landscape_url()) as db:
        repositories = RecorderFactory(db)
        owner, pending = begin_run_with_verified_file(
            db, repositories, root=settings.get_payload_store_path(), permit=permit, source_state=RunSourceLifecycleState.EXHAUSTED
        )
        expire_leader_seat(db, run_id)
        expire_worker(db.engine, owner.worker_id)
        observed = observe_run(settings.get_landscape_url(), run_id, create_tables=False)
        assert observed.status is RunStatus.RUNNING and not observed.live_leader
        assert observed.sources_complete is True and not observed.admission_prepared

        # The old owner can still finish between recovery's observation and
        # refusal settlement's first read if nobody has displaced its epoch.
        if initial_status is not RunStatus.RUNNING:
            repositories.run_lifecycle.complete_run(initial_status, coordination_token=owner)
            repositories.run_coordination.release_seat(token=owner)
        assert pending.read_bytes() == f"interrupted:{run_id}".encode()
        uncommitted = select(payload_uses_table.c.digest).where(
            payload_uses_table.c.owner_id == run_id, payload_uses_table.c.digest == pending.name
        )
        with db.read_only_connection() as conn:
            assert conn.scalar(uncommitted) is None

        lease = _execute_lease()
        loop.run_until_complete(execution_service._settle_admission_refusal(UUID(run_id), lease))

        expected_status = RunStatus.FAILED if initial_status is RunStatus.RUNNING else initial_status
        assert repositories.run_lifecycle.get_run(run_id).status is expected_status
        with db.read_only_connection() as conn:
            assert conn.scalar(uncommitted) is None
            seats = run_coordination_table.c
            seat = conn.execute(select(seats.leader_epoch, seats.leader_worker_id).where(seats.run_id == run_id)).one()
            assert seat == (owner.leader_epoch + (2 if initial_status is RunStatus.RUNNING else 1), None)
        from elspeth.contracts.errors import RunLeadershipLostError
        from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
        from elspeth.core.payload_ledger.runtime import RunPayloadStore
        from tests.fixtures.run_payload_admission import WEB_POLICY

        with pytest.raises(RunLeadershipLostError):
            RunPayloadStore.resume(db, binding=require_ready_payload_root(db, pending.parent.parent), token=owner, policy=WEB_POLICY)
        execution_service._blob_service.finalize_run_output_blobs.assert_awaited_once_with(
            UUID(run_id), success=False, session_operation_context=lease.context
        )
        sessions.session_operation_authority.mutate.assert_called_once()


@pytest.mark.parametrize("initial_status", [RunStatus.RUNNING, RunStatus.FAILED, RunStatus.INTERRUPTED])
def test_competing_resume_is_blocked_until_refusal_settlement_finishes(request, tmp_path, initial_status):
    """A real SQLite writer proves the seat remains held across async cleanup."""
    from unittest.mock import create_autospec

    execution_service = request.getfixturevalue("service")
    sessions = request.getfixturevalue("mock_session_service")
    loop = request.getfixturevalue("real_loop")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path}/audit.db", connect_args={"timeout": 0.1}) as db:
        repositories = RecorderFactory(db)
        run = repositories.run_lifecycle.begin_run(
            {},
            CANONICAL_VERSION,
            run_id=str(uuid4()),
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        initial_token = leader_token_for(db, run.run_id)
        if initial_status is not RunStatus.RUNNING:
            repositories.run_lifecycle.complete_run(initial_status, coordination_token=initial_token)
        repositories.run_coordination.release_seat(token=initial_token)
        execution_service._blob_service = create_autospec(BlobServiceImpl, instance=True)
        expected_status = RunStatus.FAILED if initial_status is RunStatus.RUNNING else initial_status
        observed = []

        async def competing_resume(*args, **kwargs):
            observed.append(repositories.run_lifecycle.get_run(run.run_id).status)
            with pytest.raises(WriteLockHeldError):
                repositories.run_coordination.acquire_run_leadership(
                    run_id=run.run_id,
                    worker_id="competing-resumer",
                    window_seconds=60,
                    entry_point="resume",
                )
            assert repositories.run_lifecycle.get_run(run.run_id).status is expected_status
            return BlobFinalizationResult(finalized=(), errors=())

        execution_service._blob_service.finalize_run_output_blobs.side_effect = competing_resume
        with patch("elspeth.web.execution.service.open_landscape_db", return_value=nullcontext(db)):
            loop.run_until_complete(execution_service._settle_admission_refusal(UUID(run.run_id), _execute_lease()))
        assert observed == [expected_status]
        sessions.session_operation_authority.mutate.assert_called_once()
        # Positive control: the identical takeover succeeds after the fence
        # closes, so a permanently failing test resumer cannot bless this gate.
        token = repositories.run_coordination.acquire_run_leadership(
            run_id=run.run_id,
            worker_id="after-cleanup",
            window_seconds=60,
            entry_point="resume",
        )
        assert repositories.run_lifecycle.get_run(run.run_id).status is RunStatus.RUNNING
        repositories.run_coordination.release_seat(token=token)


@pytest.mark.parametrize("owner_status", [status for status in RunStatus if status is not RunStatus.RUNNING])
@pytest.mark.parametrize("owner_ends", ["before_the_refusal", "between_the_read_and_the_takeover"])
def test_refused_start_of_a_run_that_ends_on_its_own_keeps_the_runs_outcome(request, monkeypatch, owner_status, owner_ends):
    """A run that ends on its own while its refused start is settled keeps its own outcome.

    The control ends it before the refusal reads the run; the interleave ends it
    after that read and before the takeover. Both leave the runs row exactly as
    the owner wrote it. An ended failure settles the Sessions refusal once; an
    ended success refuses to settle, in both orders, without writing Sessions.
    """
    from unittest.mock import create_autospec

    from sqlalchemy import select

    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.schema import runs_table

    execution_service = request.getfixturevalue("service")
    sessions = request.getfixturevalue("mock_session_service")
    loop = request.getfixturevalue("real_loop")
    with LandscapeDB.in_memory() as db:
        repositories = RecorderFactory(db)
        run = repositories.run_lifecycle.begin_run(
            {},
            CANONICAL_VERSION,
            run_id=str(uuid4()),
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        owner = leader_token_for(db, run.run_id)
        owner_rows = []

        def owner_records_its_outcome():
            repositories.run_lifecycle.complete_run(owner_status, coordination_token=owner)
            repositories.run_coordination.release_seat(token=owner)
            with db.engine.connect() as conn:
                owner_rows.append(conn.execute(select(runs_table)).all())

        if owner_ends == "before_the_refusal":
            owner_records_its_outcome()
        else:
            real_acquire = RunCoordinationRepository.acquire_run_leadership

            def owner_ends_before_the_takeover(self, *, run_id, worker_id, window_seconds, entry_point, payload_binding):
                if not owner_rows:
                    owner_records_its_outcome()
                return real_acquire(
                    self,
                    run_id=run_id,
                    worker_id=worker_id,
                    window_seconds=window_seconds,
                    entry_point=entry_point,
                    payload_binding=payload_binding,
                )

            monkeypatch.setattr(RunCoordinationRepository, "acquire_run_leadership", owner_ends_before_the_takeover)
        execution_service._blob_service = create_autospec(BlobServiceImpl, instance=True)
        execution_service._blob_service.finalize_run_output_blobs.return_value = BlobFinalizationResult(finalized=(), errors=())
        with patch("elspeth.web.execution.service.open_landscape_db", return_value=nullcontext(db)):
            if owner_status in {RunStatus.FAILED, RunStatus.INTERRUPTED}:
                loop.run_until_complete(execution_service._settle_admission_refusal(UUID(run.run_id), _execute_lease()))
                sessions.session_operation_authority.mutate.assert_called_once()
            else:
                with pytest.raises(AuditIntegrityError, match="Admission refusal conflicts with a successful Landscape result"):
                    loop.run_until_complete(execution_service._settle_admission_refusal(UUID(run.run_id), _execute_lease()))
                sessions.session_operation_authority.mutate.assert_not_called()
                # The failure is this run's alone, so the lease closes without it.
                loop.run_until_complete(_execute_lease().close())
                assert _execute_lease().closed
        assert len(owner_rows) == 1, "the owner's completion never ran"
        with db.engine.connect() as conn:
            assert conn.execute(select(runs_table)).all() == owner_rows[0]


@pytest.mark.asyncio
async def test_refused_start_of_a_run_revived_before_its_reread_defers_without_writing(request, monkeypatch):
    """A resume that revives the run between the refusal's takeover and its re-read wins: the refusal defers.

    The owner ends the run, the refusal's takeover is refused as not running,
    and a real resume takeover revives the run before the re-read. The
    refusal defers (a race, not corruption): it writes neither store, the
    run stays running for the next recovery pass, and the registered EXECUTE
    lease closes clean with no lifecycle failure recorded, because the
    refusal never fails the lease-owned task.
    """
    import asyncio
    from unittest.mock import create_autospec

    from sqlalchemy import select
    from structlog.testing import capture_logs

    from elspeth.contracts.checkpoint import ResumeRefusalCause
    from elspeth.contracts.coordination import mint_worker_id
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.schema import run_coordination_events_table, runs_table

    execution_service = request.getfixturevalue("service")
    sessions = request.getfixturevalue("mock_session_service")
    custody = request.getfixturevalue("execution_fixture")
    session_id = uuid4()
    registry = custody.registry(asyncio.get_running_loop())
    lease = await custody.acquire(
        registry,
        custody.observe_authority(session_id).authority,
        session_id=session_id,
        owner_instance_id="admission-refusal-test",
        lease_seconds=30,
    )
    # Fixture close still closes it if the test fails before the close below.
    custody.track_route_lease(lease)
    with LandscapeDB.in_memory() as db:
        repositories = RecorderFactory(db)
        run = repositories.run_lifecycle.begin_run(
            {},
            CANONICAL_VERSION,
            run_id=str(uuid4()),
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        owner = leader_token_for(db, run.run_id)
        image = {}
        real_acquire = RunCoordinationRepository.acquire_run_leadership

        def owner_ends_then_a_resume_revives(self, *, run_id, worker_id, window_seconds, entry_point, payload_binding):
            if entry_point != "web-admission-refusal":
                return real_acquire(
                    self,
                    run_id=run_id,
                    worker_id=worker_id,
                    window_seconds=window_seconds,
                    entry_point=entry_point,
                    payload_binding=payload_binding,
                )
            repositories.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
            repositories.run_coordination.release_seat(token=owner)
            try:
                return real_acquire(
                    self,
                    run_id=run_id,
                    worker_id=worker_id,
                    window_seconds=window_seconds,
                    entry_point=entry_point,
                    payload_binding=payload_binding,
                )
            finally:
                real_acquire(self, run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=window_seconds, entry_point="resume")
                with db.engine.connect() as conn:
                    image["runs"] = conn.execute(select(runs_table)).all()
                    image["events"] = conn.execute(select(run_coordination_events_table)).all()

        monkeypatch.setattr(RunCoordinationRepository, "acquire_run_leadership", owner_ends_then_a_resume_revives)
        execution_service._blob_service = create_autospec(BlobServiceImpl, instance=True)
        execution_service._blob_service.finalize_run_output_blobs.return_value = BlobFinalizationResult(finalized=(), errors=())
        with patch("elspeth.web.execution.service.open_landscape_db", return_value=nullcontext(db)), capture_logs() as logs:
            assert await execution_service._settle_admission_refusal(UUID(run.run_id), lease) is None
            # The EXECUTE close observes every owned child and records each
            # failure in the registry (which requests a process shutdown).
            closing = asyncio.ensure_future(lease.close())
            await asyncio.wait({closing})
        assert registry.observe_ready() == ()
        assert closing.exception() is None
        assert lease.closed
        deferrals = [entry for entry in logs if entry["event"] == "run_recovery_settlement_deferred"]
        assert [(entry["run_id"], entry["settlement"], entry["refusal_cause"]) for entry in deferrals] == [
            (run.run_id, "admission_refusal", ResumeRefusalCause.RUN_NOT_RUNNING.value)
        ]
        # complete_admission_refusal is the only write that ends candidacy.
        sessions.session_operation_authority.mutate.assert_not_called()
        execution_service._blob_service.finalize_run_output_blobs.assert_not_called()
        assert image, "the revival never ran"
        with db.engine.connect() as conn:
            assert conn.execute(select(runs_table)).all() == image["runs"]
            assert conn.execute(select(run_coordination_events_table)).all() == image["events"]
            assert conn.execute(select(runs_table.c.status)).scalar_one() == RunStatus.RUNNING.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arm",
    ["leader_live_at_takeover", "status_changed_at_seat", "leader_live_at_seat", "not_finalized_at_seat"],
)
async def test_refused_takeover_or_reconciliation_seat_defers_without_a_sessions_write(request, monkeypatch, arm):
    """Each refusal the settlement reads as a race is logged as a deferral and fails nothing.

    leader_live_at_takeover: the running run's live leader still holds the seat.
    status_changed_at_seat: the takeover records the run FAILED, then a real
    resume revives it before the reconciliation seat. leader_live_at_seat: the
    run ended FAILED and its leader still holds the seat. not_finalized_at_seat
    is injected: this caller always passes an expected status, which the seat
    checks first, so a revived run is refused as a changed status instead.

    In every arm Sessions are untouched, no output is finalized, Landscape keeps
    what the race left, and the registered EXECUTE lease closes clean.
    """
    import asyncio
    from unittest.mock import create_autospec

    from sqlalchemy import select
    from structlog.testing import capture_logs

    from elspeth.contracts.checkpoint import ResumeRefusalCause
    from elspeth.contracts.coordination import mint_worker_id
    from elspeth.core.checkpoint.recovery import NonResumableRunError
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.schema import run_coordination_events_table, runs_table

    expected_cause, expected_status = {
        "leader_live_at_takeover": (ResumeRefusalCause.LEADER_LIVE, RunStatus.RUNNING),
        "status_changed_at_seat": (ResumeRefusalCause.TERMINAL_STATUS_CHANGED, RunStatus.RUNNING),
        "leader_live_at_seat": (ResumeRefusalCause.LEADER_LIVE, RunStatus.FAILED),
        "not_finalized_at_seat": (ResumeRefusalCause.RUN_NOT_FINALIZED, RunStatus.FAILED),
    }[arm]
    execution_service = request.getfixturevalue("service")
    sessions = request.getfixturevalue("mock_session_service")
    custody = request.getfixturevalue("execution_fixture")
    session_id = uuid4()
    registry = custody.registry(asyncio.get_running_loop())
    lease = await custody.acquire(
        registry,
        custody.observe_authority(session_id).authority,
        session_id=session_id,
        owner_instance_id="admission-refusal-test",
        lease_seconds=30,
    )
    # Fixture close still closes it if the test fails before the close below.
    custody.track_route_lease(lease)
    with LandscapeDB.in_memory() as db:
        repositories = RecorderFactory(db)
        run = repositories.run_lifecycle.begin_run(
            {},
            CANONICAL_VERSION,
            run_id=str(uuid4()),
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        owner = leader_token_for(db, run.run_id)
        image = {}

        def record_image():
            with db.engine.connect() as conn:
                image["runs"] = conn.execute(select(runs_table)).all()
                image["events"] = conn.execute(select(run_coordination_events_table)).all()

        if arm in {"leader_live_at_seat", "not_finalized_at_seat"}:
            repositories.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
        if arm in {"status_changed_at_seat", "not_finalized_at_seat"}:
            repositories.run_coordination.release_seat(token=owner)
        real_seat = RunCoordinationRepository.acquire_reconciliation_leadership

        def race_at_the_seat(self, *, run_id, worker_id, window_seconds, expected_status, payload_binding):
            if arm == "status_changed_at_seat":
                assert repositories.run_lifecycle.get_run(run_id).status is RunStatus.FAILED, "the takeover never recorded FAILED"
                RunCoordinationRepository.acquire_run_leadership(
                    self, run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=window_seconds, entry_point="resume"
                )
            record_image()
            if arm == "not_finalized_at_seat":
                raise NonResumableRunError(run_id, "injected refusal", cause=ResumeRefusalCause.RUN_NOT_FINALIZED)
            return real_seat(
                self,
                run_id=run_id,
                worker_id=worker_id,
                window_seconds=window_seconds,
                expected_status=expected_status,
                payload_binding=payload_binding,
            )

        monkeypatch.setattr(RunCoordinationRepository, "acquire_reconciliation_leadership", race_at_the_seat)
        if arm == "leader_live_at_takeover":
            record_image()
        execution_service._blob_service = create_autospec(BlobServiceImpl, instance=True)
        with patch("elspeth.web.execution.service.open_landscape_db", return_value=nullcontext(db)), capture_logs() as logs:
            assert await execution_service._settle_admission_refusal(UUID(run.run_id), lease) is None
            closing = asyncio.ensure_future(lease.close())
            await asyncio.wait({closing})
        assert registry.observe_ready() == ()
        assert closing.exception() is None
        assert lease.closed
        deferrals = [entry for entry in logs if entry["event"] == "run_recovery_settlement_deferred"]
        assert [(entry["run_id"], entry["settlement"], entry["refusal_cause"]) for entry in deferrals] == [
            (run.run_id, "admission_refusal", expected_cause.value)
        ]
        sessions.session_operation_authority.mutate.assert_not_called()
        execution_service._blob_service.finalize_run_output_blobs.assert_not_called()
        assert image, "the refusal never reached the race"
        with db.engine.connect() as conn:
            assert conn.execute(select(runs_table)).all() == image["runs"]
            assert conn.execute(select(run_coordination_events_table)).all() == image["events"]
            assert conn.execute(select(runs_table.c.status)).scalar_one() == expected_status.value
