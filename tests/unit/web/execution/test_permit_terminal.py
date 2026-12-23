"""A Web worker's pre-engine terminal failure must remain the primary failure."""

import threading
from contextlib import nullcontext
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, create_autospec, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import CANONICAL_VERSION, stable_hash
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.secrets import AdmittedSecretSites
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.landscape.schema import PayloadHolderState
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import run_attributions_table as attributions
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.permit import cancellation_for_permit, stage_for_permit
from elspeth.web.execution.envelope import PinnedSecretResolver, RestoredExecutionEnvelope
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.protocol import SessionOperationMutationTransaction, SessionOperationRunMutations
from tests.fixtures.landscape import expire_leader_seat
from tests.unit.web.execution.test_service import _execute_lease, _WebSettingsStub
from tests.unit.web.execution.test_service import _live_execute_lease as _live_execute_lease
from tests.unit.web.execution.test_service import broadcaster as broadcaster
from tests.unit.web.execution.test_service import execution_fixture as execution_fixture
from tests.unit.web.execution.test_service import mock_loop as mock_loop
from tests.unit.web.execution.test_service import mock_session_service as mock_session_service
from tests.unit.web.execution.test_service import mock_settings as mock_settings
from tests.unit.web.execution.test_service import real_loop as real_loop
from tests.unit.web.execution.test_service import service as service


@pytest.mark.parametrize(
    "case",
    [
        "issued",
        "prepared",
        "abandoned",
        "raced",
        "late_promotion",
        "handoff",
        "signal",
        "unknown",
        "status_unconfirmed",
        "cleanup_unknown",
        "direct",
    ],
)
def test_worker_disposes_only_a_confirmed_unpromoted_start(request: pytest.FixtureRequest, tmp_path: Path, case: str) -> None:
    worker = cast(ExecutionServiceImpl, request.getfixturevalue("service"))
    settings = cast(_WebSettingsStub, request.getfixturevalue("mock_settings"))
    sessions = cast(MagicMock, request.getfixturevalue("mock_session_service"))
    transaction = MagicMock(spec_set=SessionOperationMutationTransaction)
    transaction.runs = create_autospec(SessionOperationRunMutations, instance=True, spec_set=True)
    sessions.session_operation_authority.mutate.side_effect = lambda context, mutation: mutation(transaction)
    settings.data_dir = tmp_path
    settings.landscape_url = f"sqlite:///{tmp_path / 'audit.db'}"
    settings.payload_store_path = tmp_path / "payloads"
    source = tmp_path / "in.txt"
    source.write_text("sample\n", encoding="utf-8")
    config = {
        "sources": {
            "primary": {
                "plugin": "text",
                "on_success": "output",
                "options": {
                    "path": str(source),
                    "column": "value",
                    "on_validation_failure": "discard",
                    "schema": {"mode": "fixed", "fields": ["value: str"]},
                },
            }
        },
        "sinks": {
            "output": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": str(tmp_path / "out.jsonl"), "format": "jsonl", "mode": "write", "schema": {"mode": "observed"}},
            }
        },
    }
    snapshot = worker._plugin_snapshot_for_user("alice", operation="execution")
    # Only the authored form may reach the cancellation header.
    frozen = FrozenRunSettings(snapshot, {**config, "queues": {}}, config, AdmittedSecretSites(()))
    envelope = RestoredExecutionEnvelope(frozen, PinnedSecretResolver("alice", ()), (), "b" * 64, "bundled", ())
    run_id = str(uuid4())
    permit = RunStartPermitBinding(run_id, "test-permit", 1, "a" * 64)
    primary: BaseException = RuntimeError("after staging")
    if case == "unknown":
        primary = PayloadCommitUnknown("storage decision unknown")
    elif case == "signal":
        primary = KeyboardInterrupt()
    cleanup = PayloadCommitUnknown("cancel decision unknown")

    def promote() -> None:
        with LandscapeDB.from_url(settings.landscape_url) as db:
            stage = stage_for_permit(db, root=settings.payload_store_path, permit=permit)
            RecorderFactory(db).run_lifecycle.begin_run(
                config,
                CANONICAL_VERSION,
                run_id=run_id,
                run_start_permit=permit,
                payload_admission=stage.admission,
                openrouter_catalog_sha256="b" * 64,
                openrouter_catalog_source="bundled",
                initiated_by_user_id="alice",
                auth_provider_type="local",
            )

    def fail(*args: object, **kwargs: object) -> None:
        raise primary

    def record_status(*args: object, **kwargs: object) -> None:
        if case == "raced" and kwargs["status"] == "failed":
            # Another worker promotes after the audit record was looked at.
            promote()

    def decide(db: LandscapeDB, **kwargs: object) -> object:
        if case == "cleanup_unknown":
            raise cleanup
        decision = cancellation_for_permit(db, **kwargs)
        if case == "late_promotion":
            # Another worker promotes just after this decision. The final
            # writer must reject it as stale.
            promote()
        return decision

    if case in ("prepared", "abandoned"):
        promote()
    if case == "abandoned":
        with LandscapeDB.from_url(settings.landscape_url, create_tables=False) as db:
            expire_leader_seat(db, run_id)
    sessions.update_run_status.side_effect = record_status
    if case == "status_unconfirmed":
        sessions.update_run_status.side_effect = [None, OSError("unconfirmed status")]
    injection = "Orchestrator.run" if case == "handoff" else "EventBus"
    with (
        patch(f"elspeth.web.execution.service.{injection}", side_effect=fail) as failure,
        patch("elspeth.web.execution.service.cancellation_for_permit", side_effect=decide) as cancel,
        nullcontext() if case == "prepared" else pytest.raises(type(primary)) as raised,
    ):
        worker._run_pipeline(
            run_id,
            "{}",
            threading.Event(),
            user_id="alice",
            auth_provider_type="local",
            frozen_run_settings=frozen,
            session_operation_lease=_execute_lease(),
            durable_admission=case != "direct",
            restored_envelope=envelope if case != "direct" else None,
        )

    failure.assert_called_once()
    if case == "prepared":
        # Another process leads the run: no ending is written, and recovery looks at it again.
        assert "failed" not in [call.kwargs["status"] for call in sessions.update_run_status.await_args_list]
        sessions.append_run_event.assert_not_called()
        with LandscapeDB.from_url(settings.landscape_url, create_tables=False) as db:
            run_row = RecorderFactory(db).run_lifecycle.get_run(run_id)
            assert run_row is not None and run_row.status is RunStatus.RUNNING
            assert RecorderFactory(db).run_coordination.live_leader(run_id=run_id) is not None
        return
    assert raised is not None and raised.value is primary
    assert sessions.update_run_status.await_args.kwargs["status"] == ("running" if case == "signal" else "failed")
    assert sessions.append_run_event.await_args.kwargs["event_type"] == "failed"
    if case in ("issued", "direct"):
        transaction.runs.mark_recovery_outputs_finalized.assert_called_once_with(run_id=UUID(run_id), finalize_failure=None)
    if case in ("raced", "late_promotion", "signal", "unknown", "status_unconfirmed", "cleanup_unknown"):
        transaction.runs.mark_recovery_outputs_finalized.assert_not_called()
    if case == "cleanup_unknown":
        assert raised.value.__cause__ is cleanup
    if case == "late_promotion":
        assert isinstance(raised.value.__cause__, AuditIntegrityError)
    if case in ("abandoned", "handoff", "signal", "unknown", "status_unconfirmed", "direct"):
        cancel.assert_not_called()
    with LandscapeDB.from_url(settings.landscape_url, create_tables=False) as db:
        record = RunStartAdmissionRepository(db).observe(permit)
        with db.read_only_connection() as conn:
            holder = conn.execute(select(holders).where(holders.c.holder_id == run_id)).one()
            run = conn.execute(select(runs).where(runs.c.run_id == run_id)).one_or_none()
            if case in ("abandoned", "raced", "late_promotion"):
                status = RunStatus.FAILED if case == "abandoned" else RunStatus.RUNNING
                assert run is not None and run.payload_mode == PayloadRunMode.RUNNABLE and run.status == status
                assert holder.state == PayloadHolderState.ACTIVE
                assert record is not None and record.state is RunStartAdmissionState.PREPARED
                return
            if case != "issued":
                assert record is None and run is None
                assert holder.state == (PayloadHolderState.RETIRED if case == "direct" else PayloadHolderState.STAGING)
                return
            assert record is not None and record.state is RunStartAdmissionState.PREPARED
            assert run is not None and run.payload_mode == PayloadRunMode.CANCELLED
            assert run.status == RunStatus.INTERRUPTED and run.completed_at is not None
            assert run.payload_generation == holder.generation and holder.state == PayloadHolderState.RETIRED
            assert run.config_hash == stable_hash(config) and run.openrouter_catalog_sha256 == envelope.openrouter_catalog_sha256
            assert conn.execute(select(attributions.c.initiated_by_user_id, attributions.c.auth_provider_type)).one() == ("alice", "local")
            assert conn.execute(select(seats.c.leader_worker_id, seats.c.leader_heartbeat_expires_at)).one() == (None, None)
            assert conn.scalar(select(publications.c.publication_id)) is None
        assert cancellation_for_permit(db, root=settings.payload_store_path, permit=permit).cancellation_id == holder.retirement_id
