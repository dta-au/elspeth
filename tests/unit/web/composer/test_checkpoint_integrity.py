"""A crashing tool cannot hide an audit failure on the same persisted turn."""

import asyncio
from contextlib import nullcontext
from unittest.mock import DEFAULT, patch

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer import tool_batch
from elspeth.web.composer.audit import ComposerToolFailure
from elspeth.web.composer.protocol import ComposerPluginCrashError
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.turn_effects import TurnEvidence
from elspeth.web.required_work import required_failure_leaves
from tests.unit.web.composer._helpers import _persisted_tool_responses
from tests.unit.web.composer.test_compose_loop_interpretation_review_dispatch import _staged_handoff_preflight
from tests.unit.web.composer.test_compose_loop_persistence import _run_one_turn
from tests.unit.web.composer.test_dispatch_credential_refusal import _dispatch_refusal
from tests.unit.web.composer.test_tool_batch_exit_contract import _raw_batch, _ScriptedProvider
from tests.unit.web.composer.test_tools import _stage1_valid_preview_state


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["early", "early_group", "verification"])
async def test_tool_crash_cannot_hide_checkpoint_integrity_failure(
    composer_service_with_real_sessions: ComposerServiceImpl, result_session_id: str, site: str
) -> None:
    service = composer_service_with_real_sessions
    fault = AuditIntegrityError("checkpoint evidence mismatch")
    crash = RuntimeError("tool failed")
    provider = _ScriptedProvider(
        _raw_batch(
            ("call_applied", "set_metadata", '{"patch":{"name":"Applied before crash"}}'),
            ("call_crash", "set_metadata", '{"patch":{"name":"Never applied"}}'),
        )
    )
    checkpoint = service._advisor_checkpoint
    early_failure = ExceptionGroup("checkpoint", [ValueError("ordinary"), fault]) if site == "early_group" else fault
    verification = patch.object(TurnEvidence, "accept_checkpoint", side_effect=fault) if site == "verification" else nullcontext()
    with (
        patch.object(service._provider_gateway, "_call_llm", new=provider),
        patch.object(tool_batch, "execute_tool", wraps=tool_batch.execute_tool, side_effect=[DEFAULT, crash]),
        patch.object(checkpoint, "_maybe_run_early_checkpoint", side_effect=None if site == "verification" else early_failure) as early,
        verification as verify,
        pytest.raises(ExceptionGroup) as raised,
    ):
        await service.compose("Rename, then crash", [], _stage1_valid_preview_state(), session_id=result_session_id)

    early.assert_awaited_once()
    if site == "verification":
        assert verify is not None
        verify.assert_called_once()
    rows = _persisted_tool_responses(service, result_session_id)
    assert [row["tool_call_id"] for row in rows] == ["call_applied", "call_crash"]
    carrier, checkpoint_failure = raised.value.exceptions
    assert isinstance(carrier, ComposerPluginCrashError)
    assert carrier.original_exc is crash
    assert carrier.__cause__ is crash
    assert carrier.tool_invocations == ()
    assert checkpoint_failure is (fault if site == "verification" else early_failure)
    assert any(leaf is fault for leaf in required_failure_leaves(raised.value))


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["dispatch_refusal", "advisor"])
async def test_failed_dispatch_preserves_committed_checkpoint_fault(
    composer_service_with_real_sessions: ComposerServiceImpl, result_session_id: str, site: str
) -> None:
    service = composer_service_with_real_sessions
    fault = AuditIntegrityError("checkpoint evidence mismatch")
    if site == "advisor":
        original = ValueError("advisor failed")
        second = (
            "call_failed",
            "request_advisor_hint",
            '{"trigger":"proactive_security_safety","problem_summary":"Inspect the configuration","recent_errors":[],"attempted_actions":[]}',
        )
        dispatch = patch.object(service._advisor_checkpoint, "_call_advisor_with_audit", side_effect=original)
    else:
        original = _dispatch_refusal()
        second = ("call_failed", "set_metadata", '{"patch":{"name":"Never applied"}}')
        dispatch = patch.object(tool_batch, "execute_tool", wraps=tool_batch.execute_tool, side_effect=[DEFAULT, original])
    provider = _ScriptedProvider(_raw_batch(("call_saved", "set_metadata", '{"patch":{"name":"Saved"}}'), second))
    with (
        patch.object(service._provider_gateway, "_call_llm", new=provider),
        dispatch,
        patch.object(service._advisor_checkpoint, "_maybe_run_early_checkpoint", return_value=None),
        patch.object(TurnEvidence, "accept_checkpoint", side_effect=fault) as verify,
        pytest.raises((type(original), ExceptionGroup)) as raised,
    ):
        await service.compose("Rename, then check", [], _stage1_valid_preview_state(), session_id=result_session_id)
    verify.assert_called_once()
    assert [row["tool_call_id"] for row in _persisted_tool_responses(service, result_session_id)] == ["call_saved", "call_failed"]
    assert required_failure_leaves(raised.value) == (original, fault)


@pytest.mark.asyncio
@pytest.mark.parametrize("tolerant", [False, True], ids=["strict", "structural"])
@pytest.mark.parametrize("shape", ["direct", "nested", "mixed", "cancel_without_fault", "system_exit"])
async def test_preview_preflight_integrity_retains_started_tool_evidence(
    composer_service_with_real_sessions: ComposerServiceImpl, result_session_id: str, tolerant: bool, shape: str
) -> None:
    service = composer_service_with_real_sessions
    fault = AuditIntegrityError("private evidence mismatch")
    original: BaseException = fault
    if shape == "nested":
        original = ExceptionGroup("preview", [ValueError("ordinary"), ExceptionGroup("read", [fault])])
    elif shape == "mixed":
        original = BaseExceptionGroup("preview", [asyncio.CancelledError(), fault])
    elif shape == "cancel_without_fault":
        original = BaseExceptionGroup("preview", [asyncio.CancelledError(), ValueError("ordinary")])
    elif shape == "system_exit":
        original = BaseExceptionGroup("preview", [SystemExit(), fault])
    provider = _ScriptedProvider(
        _raw_batch(
            ("call_prefix", "set_metadata", '{"patch":{"name":"Before preview"}}'),
            ("call_preview", "preview_pipeline", "{}"),
        )
    )
    outcomes = [_staged_handoff_preflight(), original] if tolerant else [original]
    with patch.object(service._preflight, "cached_runtime_preflight", side_effect=outcomes) as preflight:
        if shape in {"cancel_without_fault", "system_exit"}:
            with pytest.raises(BaseExceptionGroup) as propagated:
                await _run_one_turn(service, llm=provider, session_id=result_session_id)
            assert propagated.value is original
            assert preflight.await_count == (2 if tolerant else 1)
            return
        with pytest.raises(ComposerToolFailure) as caught:
            await _run_one_turn(service, llm=provider, session_id=result_session_id)
    assert preflight.await_count == (2 if tolerant else 1)
    assert caught.value.original_exception is original
    prefix, preview = caught.value.tool_invocations
    assert (prefix.tool_call_id, prefix.status) == ("call_prefix", ComposerToolStatus.SUCCESS)
    assert (preview.tool_call_id, preview.status) == ("call_preview", ComposerToolStatus.PLUGIN_CRASH)
    assert preview.error_message == type(original).__name__
    assert preview.private_failure is not None
    assert _persisted_tool_responses(service, result_session_id) == []
