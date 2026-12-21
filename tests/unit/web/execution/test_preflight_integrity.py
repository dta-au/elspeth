"""Integrity failures must leave both Composer preflight boundaries intact."""

from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import DEFAULT, MagicMock, patch

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer import composer_preflight
from elspeth.web.composer.discovery_cache import ComposeRoundPreflightCache
from elspeth.web.composer.protocol import ComposerRuntimePreflightError
from elspeth.web.composer.state import CompositionState, EdgeSpec, OutputSpec, PipelineMetadata, SourceSpec, ValidationSummary
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.runtime_preflight import RuntimePreflightCoordinator, RuntimePreflightFailure, RuntimePreflightKey
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.sessions import service as session_service
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.routes import _helpers
from tests.fixtures import composer_operation_store
from tests.unit.web.composer.test_runtime_preflight_blob_reuse import _build_rig, _RecordingValidatePipeline
from tests.unit.web.coordination.test_composer_operation_authority import failed, start

pytestmark = pytest.mark.asyncio
operation_store = composer_operation_store.operation_store


@pytest.fixture(params=["direct", "nested"])
def integrity_failure(request: pytest.FixtureRequest) -> Exception:
    fault = AuditIntegrityError("inconsistent stored evidence")
    if request.param == "direct":
        return fault
    return ExceptionGroup("preflight", [ValueError("ordinary failure"), ExceptionGroup("read", [fault])])


async def _save(failure: Exception, policy: Literal["raise", "persist_invalid"]) -> tuple[CompositionStateData, ValidationSummary]:
    catalog = create_catalog_service()
    state = CompositionState(
        sources={"source": SourceSpec(plugin="csv", options={"path": "/x.csv"}, on_success="out", on_validation_failure="discard")},
        nodes=(),
        edges=(EdgeSpec(id="e1", from_node="source", to_node="out", edge_type="on_success", label=None),),
        outputs=(OutputSpec(name="out", plugin="json", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(name="Preflight"),
        version=2,
    )
    with patch.object(_helpers, "validate_pipeline", side_effect=failure):
        return await _helpers._state_data_from_composer_state(
            state,
            settings=SimpleNamespace(composer_runtime_preflight_timeout_seconds=5, secret_wiring_allowlist=()),
            secret_service=None,
            user_id="alice",
            session_id="session-123",
            plugin_snapshot=PluginAvailabilitySnapshot.for_trained_operator(catalog),
            profile_registry=MagicMock(spec=OperatorProfileRegistry),
            catalog=catalog,
            runtime_preflight=None,
            preflight_exception_policy=policy,
            initial_version=1,
            telemetry_source="compose",
        )


@pytest.mark.parametrize("policy", ["raise", "persist_invalid"])
async def test_save_preserves_integrity_failure(integrity_failure: Exception, policy: Literal["raise", "persist_invalid"]) -> None:
    with pytest.raises(type(integrity_failure)) as caught:
        await _save(integrity_failure, policy)
    assert caught.value is integrity_failure


async def test_save_still_wraps_or_records_ordinary_preflight_failure() -> None:
    failure = ValueError("ordinary failure")
    with pytest.raises(ComposerRuntimePreflightError) as caught:
        await _save(failure, "raise")
    assert caught.value.original_exc is failure
    data, authoring = await _save(ValueError("ordinary failure"), "persist_invalid")
    assert authoring.is_valid
    assert not data.is_valid
    assert data.validation_errors
    assert data.validation_errors[0].error_code == "runtime_preflight_failed"


async def _run(failure: Exception) -> ValidationResult | RuntimePreflightFailure:
    async def worker() -> ValidationResult:
        raise failure

    coordinator = RuntimePreflightCoordinator()
    try:
        return await coordinator.run(RuntimePreflightKey("session", 2, "state", "settings"), worker, timeout=5)
    finally:
        await coordinator.seal_and_join()


async def test_coordinator_preserves_integrity_failure(integrity_failure: Exception) -> None:
    cause = RuntimeError("failed evidence read")
    integrity_failure.__cause__ = cause
    with pytest.raises(type(integrity_failure)) as caught:
        await _run(integrity_failure)
    assert caught.value is integrity_failure
    assert caught.value.__cause__ is cause


async def test_coordinator_still_returns_ordinary_failure() -> None:
    failure = ValueError("ordinary failure")
    entry = await _run(failure)
    assert isinstance(entry, RuntimePreflightFailure)
    assert entry.original_exc is failure


@pytest.mark.parametrize("read", [1, 2, 3], ids=["before", "after", "reuse"])
async def test_blob_preflight_evidence_preserves_integrity_failure(tmp_path: Path, integrity_failure: Exception, read: int) -> None:
    rig = _build_rig(tmp_path)
    validate = _RecordingValidatePipeline()
    validate.read_ids = (rig.blob_id,)
    # The third batch is the evidence check for an otherwise reusable verdict.
    with (
        patch.object(composer_preflight, "validate_pipeline", validate),
        patch.object(
            rig.blobs,
            "get_blobs_sync",
            wraps=rig.blobs.get_blobs_sync,
            side_effect=[DEFAULT] * (read - 1) + [integrity_failure, DEFAULT, DEFAULT],
        ),
    ):
        if read == 3:
            assert (await rig.preflight()).is_valid
        with pytest.raises(type(integrity_failure)) as caught:
            await rig.preflight()
    assert caught.value is integrity_failure
    assert validate.calls == (0 if read == 1 else 1)
    assert isinstance(rig.cache, ComposeRoundPreflightCache)
    if read != 3:
        assert not rig.cache.blob_verdicts


async def test_unavailable_blob_evidence_still_declines_reuse(tmp_path: Path) -> None:
    rig = _build_rig(tmp_path)
    validate = _RecordingValidatePipeline()
    validate.read_ids = (rig.blob_id,)
    with (
        patch.object(composer_preflight, "validate_pipeline", validate),
        patch.object(rig.blobs, "get_blobs_sync", wraps=rig.blobs.get_blobs_sync, side_effect=[DEFAULT, FileNotFoundError()]),
    ):
        assert (await rig.preflight()).is_valid
    assert validate.calls == 1
    assert isinstance(rig.cache, ComposeRoundPreflightCache)
    assert not rig.cache.blob_verdicts


async def test_terminal_sql_does_not_retry_away_integrity_failure(operation_store, integrity_failure: Exception) -> None:
    _, _, authority, service, sid = operation_store
    record, running = start(operation_store)
    with (
        patch.object(
            session_service,
            "settle_composer_operation_on_connection",
            wraps=session_service.settle_composer_operation_on_connection,
            side_effect=[integrity_failure, DEFAULT],
        ) as settle,
        pytest.raises(session_service.ComposerTerminalSQLCompletionUnknown) as caught,
    ):
        await service.fail_composer_async_operation(running, failure=failed())
    assert caught.value.__cause__ is integrity_failure
    settle.assert_called_once()
    assert authority.get(session_id=sid, operation_id=record.operation_id).status == "running"


async def test_terminal_sql_still_retries_ordinary_rollback(operation_store) -> None:
    _, _, _, service, _ = operation_store
    _, running = start(operation_store)
    with patch.object(
        session_service,
        "settle_composer_operation_on_connection",
        wraps=session_service.settle_composer_operation_on_connection,
        side_effect=[RuntimeError("rollback"), DEFAULT],
    ) as settle:
        terminal = await service.fail_composer_async_operation(running, failure=failed())
    assert terminal.status == "failed"
    assert settle.call_count == 2


async def test_failed_terminal_read_retains_sql_and_reader_faults(operation_store) -> None:
    _, _, authority, service, sid = operation_store
    record, running = start(operation_store)
    original = AuditIntegrityError("terminal evidence mismatch")
    readback = RuntimeError("writer unavailable")
    with (
        patch.object(session_service, "settle_composer_operation_on_connection", side_effect=original) as settle,
        patch.object(type(authority), "get_with_database_now", side_effect=readback) as read,
        pytest.raises(session_service.ComposerTerminalSQLCompletionUnknown) as caught,
    ):
        await service.fail_composer_async_operation(running, failure=failed())
    settle.assert_called_once()
    read.assert_called_once()
    assert isinstance(caught.value.__cause__, ExceptionGroup)
    assert caught.value.__cause__.exceptions == (original, readback)
    assert authority.get(session_id=sid, operation_id=record.operation_id).status == "running"


async def test_committed_terminal_does_not_erase_integrity_failure(operation_store) -> None:
    _, _, authority, service, sid = operation_store
    record, running = start(operation_store)
    original = AuditIntegrityError("postcommit verification failed")
    run_sql = service._run_composer_sql

    async def commit_then_fail(func):
        await run_sql(func)
        raise original

    with (
        patch.object(service, "_run_composer_sql", side_effect=commit_then_fail) as worker,
        pytest.raises(
            session_service.ComposerTerminalSQLCompletionUnknown, match=r"^failed terminal publication did not return a verified outcome$"
        ) as caught,
    ):
        await service.fail_composer_async_operation(running, failure=failed())
    worker.assert_awaited_once()
    assert caught.value.__cause__ is original
    terminal = authority.get(session_id=sid, operation_id=record.operation_id)
    assert terminal.status == "failed"
    assert terminal.failure_code == "worker_lost"
