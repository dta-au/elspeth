"""A Web worker's pre-engine terminal failure must remain the primary failure."""

import contextlib
import threading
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
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.secrets import AdmittedSecretSites
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.schema import run_attributions_table as attributions
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.permit import cancellation_for_permit, stage_for_permit
from elspeth.web.config import WebSettings
from elspeth.web.execution.envelope import PinnedSecretResolver, RestoredExecutionEnvelope
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.landscape_access import read_audit_run_status
from elspeth.web.sessions.protocol import SessionOperationMutationTransaction, SessionOperationRunMutations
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
        "promoted_before_the_audit_read",
        "raced",
        "late_promotion",
        "handoff",
        "signal",
        "unknown",
        "status_unconfirmed",
        "cleanup_unknown",
        "direct",
        "direct_unknown",
    ],
)
def test_worker_disposes_only_a_confirmed_unpromoted_start(request: pytest.FixtureRequest, tmp_path: Path, case: str) -> None:
    """A promoted start is never disposed of, whether the worker's audit read finds it (then the run is left) or comes too early.

    A lost commit reply decides nothing: a durable run waits, one without recovery fails and keeps its outputs open.
    """
    left_to_recovery = case in ("prepared", "promoted_before_the_audit_read", "unknown")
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
    if case in ("unknown", "direct_unknown"):
        primary = PayloadCommitUnknown("storage decision unknown")
    elif case == "signal":
        primary = KeyboardInterrupt()
    cleanup = PayloadCommitUnknown("cancel decision unknown")

    def promote() -> None:
        with LandscapeDB.from_url(settings.landscape_url) as db:
            policy = RunPayloadPolicy(read_user_id="alice", read_auth_provider_type="local")
            stage = stage_for_permit(db, root=settings.payload_store_path, permit=permit, policy=policy)
            RecorderFactory(db).run_lifecycle.begin_run(
                config,
                CANONICAL_VERSION,
                run_id=run_id,
                run_start_permit=permit,
                payload_admission=stage.admission,
                payload_policy=policy,
                openrouter_catalog_sha256="b" * 64,
                openrouter_catalog_source="bundled",
                initiated_by_user_id="alice",
                auth_provider_type="local",
            )

    def fail(*args: object, **kwargs: object) -> None:
        if case == "late_promotion":
            # Replay the exact decision that was current just before another
            # worker promoted. The final writer must reject this stale decision.
            with LandscapeDB.from_url(settings.landscape_url, create_tables=False) as db:
                cancel.return_value = cancellation_for_permit(db, root=settings.payload_store_path, permit=permit)
        if case == "promoted_before_the_audit_read":
            promote()
        raise primary

    def read_audit_status(web_settings: WebSettings, audited_run_id: str) -> RunStatus | None:
        status = read_audit_run_status(web_settings, audited_run_id)
        if case in ("raced", "late_promotion"):
            assert status is None
            promote()
        return status

    if case == "prepared":
        promote()
    if case == "status_unconfirmed":
        sessions.update_run_status.side_effect = [None, OSError("unconfirmed status")]
    injection = "Orchestrator.run" if case == "handoff" else "EventBus"
    with (
        patch(f"elspeth.web.execution.service.{injection}", side_effect=fail) as failure,
        patch("elspeth.web.execution.service.cancellation_for_permit", wraps=cancellation_for_permit) as cancel,
        patch("elspeth.web.execution.service.read_audit_run_status", side_effect=read_audit_status),
        contextlib.nullcontext() if left_to_recovery else pytest.raises(type(primary)) as raised,
    ):
        if case == "cleanup_unknown":
            cancel.side_effect = cleanup
        worker._run_pipeline(
            run_id,
            "{}",
            threading.Event(),
            user_id="alice",
            auth_provider_type="local",
            frozen_run_settings=frozen,
            session_operation_lease=_execute_lease(),
            durable_admission=not case.startswith("direct"),
            restored_envelope=None if case.startswith("direct") else envelope,
        )

    failure.assert_called_once()
    if left_to_recovery:
        assert sessions.update_run_status.await_args.kwargs["status"] == "running"
        sessions.append_run_event.assert_not_awaited()
        transaction.runs.mark_recovery_outputs_finalized.assert_not_called()
    else:
        assert raised.value is primary
        assert sessions.update_run_status.await_args.kwargs["status"] == ("running" if case == "signal" else "failed")
        assert sessions.append_run_event.await_args.kwargs["event_type"] == "failed"
    if case in ("issued", "direct"):
        transaction.runs.mark_recovery_outputs_finalized.assert_called_once_with(run_id=UUID(run_id), finalize_failure=None)
    if case in ("raced", "late_promotion", "signal", "unknown", "direct_unknown", "status_unconfirmed", "cleanup_unknown"):
        transaction.runs.mark_recovery_outputs_finalized.assert_not_called()
    if case == "cleanup_unknown":
        assert raised.value.__cause__ is cleanup
    if case == "late_promotion":
        assert isinstance(raised.value.__cause__, AuditIntegrityError)
    if case in ("prepared", "promoted_before_the_audit_read", "handoff", "signal", "unknown", "status_unconfirmed", "direct"):
        cancel.assert_not_called()
    with LandscapeDB.from_url(settings.landscape_url, create_tables=False) as db:
        record = RunStartAdmissionRepository(db).observe(permit)
        with db.read_only_connection() as conn:
            assert conn.scalar(select(uses.c.digest).where(uses.c.owner_id == run_id)) is None
            run = conn.execute(select(runs).where(runs.c.run_id == run_id)).one_or_none()
            if case in ("prepared", "promoted_before_the_audit_read", "raced", "late_promotion"):
                assert run is not None and run.payload_mode == PayloadRunMode.RUNNABLE and run.status == RunStatus.RUNNING
                assert record is not None and record.state is RunStartAdmissionState.PREPARED
                return
            if case != "issued":
                assert record is None and run is None
                return
            assert record is not None and record.state is RunStartAdmissionState.PREPARED
            assert run is not None and run.payload_mode == PayloadRunMode.CANCELLED
            assert run.status == RunStatus.INTERRUPTED and run.completed_at is not None
            assert run.config_hash == stable_hash(config) and run.openrouter_catalog_sha256 == envelope.openrouter_catalog_sha256
            assert conn.execute(select(attributions.c.initiated_by_user_id, attributions.c.auth_provider_type)).one() == ("alice", "local")
            assert conn.execute(select(seats.c.leader_worker_id, seats.c.leader_heartbeat_expires_at)).one() == (None, None)
        admission = cancellation_for_permit(db, root=settings.payload_store_path, permit=permit)
        assert (
            admission.inputs == () and admission.staging.staging_permit == permit and admission.fingerprint() == run.payload_admission_hash
        )
