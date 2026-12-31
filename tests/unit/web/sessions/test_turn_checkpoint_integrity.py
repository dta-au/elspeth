"""Crash recovery drains the turn before a checkpoint integrity failure escapes."""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from elspeth.contracts.errors import AuditIntegrityError, FailedTurnMetadata
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.protocol import ComposerConvergenceError, ComposerPluginCrashError
from elspeth.web.composer.service import _checkpoint_failure_group
from elspeth.web.sessions import composer_turn
from elspeth.web.sessions.composer_app_services import composer_app_services
from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error
from tests.unit.web.sessions.test_routes import _llm_call, _llm_call_audit_rows, _make_app, _make_composer_mock, _single_tool_audit_cohort
from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job
from tests.unit.web.sessions.test_unwind_persist_forensics import _tool_invocation

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("case", ["committed", "rollback", "crash_only", "crash_only_rollback", "unrelated", "cancelled"])
async def test_turn_drains_only_the_crash_carrier_before_propagating_checkpoint_failure(tmp_path: Path, case: str) -> None:
    app, service = _make_app(tmp_path)
    composer = _make_composer_mock()
    app.state.composer_service = composer
    session = await service.create_session("alice", "Checkpoint failure", "local")
    invocation = _tool_invocation("get_pipeline_state")
    rollback = case in ("rollback", "crash_only_rollback")
    crash_only = case in ("crash_only", "crash_only_rollback")
    crash = ComposerPluginCrashError(
        RuntimeError("tool crashed"),
        llm_calls=(_llm_call(),),
        tool_invocations=(invocation,) if rollback else (),
        failed_turn=FailedTurnMetadata(
            assistant_message_id=None if rollback else "assistant", tool_calls_attempted=1, tool_responses_persisted=0 if rollback else 1
        ),
    )
    sibling = ValueError("ordinary") if case == "unrelated" else AuditIntegrityError("checkpoint mismatch")
    group = (
        BaseExceptionGroup("tool and checkpoint", [crash, asyncio.CancelledError(), sibling])
        if case == "cancelled"
        else ExceptionGroup("tool and checkpoint", [crash, sibling])
    )
    composer.compose.side_effect = crash if crash_only else group
    async with _running_job(app, service, session.id, kind="compose_message", content="Rename it.") as job:
        with patch.object(composer_turn, "_publish_progress", wraps=composer_turn._publish_progress) as progress:
            if crash_only:
                with pytest.raises(HTTPException) as caught:
                    await _run(app, job)
                assert caught.value.status_code == 500
                assert caught.value.__cause__ is crash.original_exc
            else:
                with pytest.raises(BaseExceptionGroup) as grouped:
                    await _run(app, job)
                assert grouped.value is group
            reasons = [call.kwargs["event"].reason for call in progress.await_args_list]
            assert ("plugin_crash" in reasons) == crash_only
        assert job.observation.audit_cohort_durable is (case != "unrelated")
    messages = await service.get_messages(session.id, limit=None)
    calls = _llm_call_audit_rows(messages)
    assert len(calls) == (0 if case == "unrelated" else 1)
    if rollback:
        _single_tool_audit_cohort([row for row in messages if row != calls[0][0]], session.id, invocation.tool_call_id)
    else:
        assert not job.observation.pending_exception_tool_invocations


async def test_recovery_failure_retains_original_checkpoint_group(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    composer = _make_composer_mock()
    app.state.composer_service = composer
    session = await service.create_session("alice", "Recovery failure", "local")
    crash = ComposerPluginCrashError(RuntimeError("tool crashed"), llm_calls=(_llm_call(),))
    original = ExceptionGroup("tool and checkpoint", [crash, AuditIntegrityError("checkpoint mismatch")])
    recovery = AuditIntegrityError("recovery failed")
    composer.compose.side_effect = original
    async with _running_job(app, service, session.id, kind="compose_message", content="Rename it.") as job:
        with patch.object(composer_turn, "_handle_plugin_crash", side_effect=recovery), pytest.raises(ExceptionGroup) as caught:
            await _run(app, job)
        assert caught.value.exceptions == (original, recovery)
        assert not job.observation.audit_cohort_durable
        assert job.observation.pending_exception_llm_calls == crash.llm_calls


async def test_committed_timeout_collision_drains_sidecar_once_and_projects_integrity(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    composer = _make_composer_mock()
    app.state.composer_service = composer
    session = await service.create_session("alice", "Timeout and checkpoint", "local")
    recorder = BufferingRecorder()
    recorder.record_llm_call(_llm_call())
    metadata = FailedTurnMetadata(assistant_message_id="assistant", tool_calls_attempted=1, tool_responses_persisted=1)
    timeout = ComposerConvergenceError(1, budget_exhausted="timeout", llm_calls=recorder.llm_calls, failed_turn=metadata)
    fault = AuditIntegrityError("private verification failure", failed_turn=metadata)
    group = _checkpoint_failure_group(timeout, (fault,), None, recorder)
    composer.compose.side_effect = group
    async with _running_job(app, service, session.id, kind="compose_message", content="Rename it.") as job:
        with patch.object(composer_turn, "_handle_convergence_error") as recovery, pytest.raises(ExceptionGroup) as caught:
            await _run(app, job)
        assert caught.value is group
        recovery.assert_not_called()
        assert job.observation.audit_cohort_durable
        await composer_turn.persist_cancelled_turn_audit(composer_app_services(app), job.running, job.observation)
    assert len(_llm_call_audit_rows(await service.get_messages(session.id, limit=None))) == 1
    projected = project_composer_operation_error(group, request_id=None)
    assert projected.error_type == "audit_integrity_error"
    assert "private verification failure" not in str(projected.body)
