"""Tests for ``ComposerServiceImpl.explain_run_diagnostics`` error handling.

The exception-catching surface is widened from ``LiteLLMAPIError`` alone to
include LiteLLM's policy-gate exceptions (``BudgetExceededError``,
``BlockedPiiEntityError``, ``GuardrailRaisedException``). These do not subclass
``LiteLLMAPIError`` at the pinned LiteLLM version — without the wider catch,
they would escape this method as raw ``litellm.exceptions`` types and break
the route-layer contract that diagnostics failures surface as
``ComposerServiceError``.

Ticket: elspeth-ab3ad30e87.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from litellm.exceptions import (
    BlockedPiiEntityError,
    BudgetExceededError,
    GuardrailRaisedException,
)

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.audit import BufferingRecorder, llm_call_audit_envelope, llm_call_audit_summary
from elspeth.web.composer.chargeable_admission import ComposerChargeableAdmission
from elspeth.web.composer.protocol import ComposerServiceError
from elspeth.web.composer.provider_quota import ProviderCallCustody, ProviderInvocationFamily, ProviderInvocationOwner
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.credential_guard import CredentialMaterialRefused
from elspeth.web.required_work import (
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkBinding,
    RequiredWorkCoordinator,
    RequiredWorkRole,
)
from elspeth.web.sessions.protocol import RunDiagnosticsAuditAuthority, RunDiagnosticsAuditDraft, SessionServiceProtocol
from elspeth.web.sessions.routes._helpers import _persist_run_diagnostics_llm_calls
from tests.unit.web.sessions.test_token_usage_adapters import _quota_service


@pytest.fixture
def admission_context(composer_service_without_sessions_service: ComposerServiceImpl, tmp_path) -> Iterator[ProviderCallCustody]:
    """Provider error tests retain the real diagnostics lease and guard audit."""
    engine, authority, sessions = _quota_service(tmp_path)
    session = authority.create_session_with_initial_fence(
        user_id="alice", title="Diagnostics", auth_provider_type="local", owner_instance_id="owner", lease_seconds=60
    )
    context = authority.acquire(
        session_id=session.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="owner", lease_seconds=60
    )
    composer_service_without_sessions_service._sessions_service = sessions
    composer_service_without_sessions_service._chargeable_admission = ComposerChargeableAdmission(sessions)
    coordinator = RequiredWorkCoordinator(
        RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
    )
    owner = ProviderInvocationOwner(service=sessions, required_work=RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN))
    yield owner.mint(ProviderInvocationFamily.PRIMARY)
    coordinator.assert_completed()
    authority.release(context)
    engine.dispose()


@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [
        pytest.param("success", ComposerLLMCallStatus.SUCCESS, id="success"),
        pytest.param("timeout", ComposerLLMCallStatus.TIMEOUT, id="timeout"),
        pytest.param("malformed", ComposerLLMCallStatus.MALFORMED_RESPONSE, id="malformed"),
        pytest.param("provider_error", ComposerLLMCallStatus.API_ERROR, id="provider-error"),
    ],
)
@pytest.mark.asyncio
async def test_explain_run_diagnostics_records_each_outbound_call_once(
    composer_service_without_sessions_service: ComposerServiceImpl,
    outcome: str,
    expected_status: ComposerLLMCallStatus,
    admission_context: ProviderCallCustody,
) -> None:
    service = composer_service_without_sessions_service
    recorder = BufferingRecorder()
    snapshot: dict[str, object] = {
        "run_id": "SECRET_DIAGNOSTICS_RUN_ID",
        "status": "failed",
        "rows": [],
    }

    async def fake_call_text_llm(**_kwargs: object) -> object:
        if outcome == "timeout":
            raise TimeoutError
        if outcome == "provider_error":
            raise BudgetExceededError(current_cost=10.0, max_budget=1.0, message="provider secret must not persist")
        if outcome == "malformed":
            return SimpleNamespace(model="test/diagnostics-model", choices=[])
        return SimpleNamespace(
            model="test/diagnostics-model",
            choices=[SimpleNamespace(message=SimpleNamespace(content="The run is processing one row."))],
        )

    with patch("litellm.acompletion", new=fake_call_text_llm):
        if outcome == "success":
            assert (
                await service.explain_run_diagnostics(
                    snapshot, recorder=recorder, session_operation_context=admission_context.context, provider_custody=admission_context
                )
                == "The run is processing one row."
            )
        else:
            with pytest.raises(ComposerServiceError):
                await service.explain_run_diagnostics(
                    snapshot, recorder=recorder, session_operation_context=admission_context.context, provider_custody=admission_context
                )

    assert len(recorder.llm_calls) == 1
    call = recorder.llm_calls[0]
    assert call.status is expected_status
    assert call.tools_spec_hash is None
    assert call.declared_tool_names == ()
    assert "SECRET_DIAGNOSTICS_RUN_ID" not in repr(call)
    assert "provider secret must not persist" not in repr(call)


@pytest.mark.asyncio
async def test_explain_run_diagnostics_records_credential_refusal_as_malformed_response(
    composer_service_without_sessions_service: ComposerServiceImpl,
    admission_context: ProviderCallCustody,
) -> None:
    dummy_credential = "ghp_" + "a" * 36
    response = SimpleNamespace(
        model="test/diagnostics-model",
        choices=[SimpleNamespace(message=SimpleNamespace(content=f"The run output was {dummy_credential}."))],
    )
    recorder = BufferingRecorder()

    with (
        patch("litellm.acompletion", autospec=True, return_value=response) as complete,
        pytest.raises(CredentialMaterialRefused) as exc_info,
    ):
        await composer_service_without_sessions_service.explain_run_diagnostics(
            {"run_id": "run-credential-refusal", "status": "failed", "rows": []},
            recorder=recorder,
            session_operation_context=admission_context.context,
            provider_custody=admission_context,
        )

    complete.assert_awaited_once()
    assert exc_info.value.surface == "composer_provider_response"
    (call,) = recorder.llm_calls
    assert call.status is ComposerLLMCallStatus.MALFORMED_RESPONSE
    assert call.error_message == "credential_material_rejected"
    assert dummy_credential not in repr(call.to_dict())


@pytest.mark.asyncio
async def test_explain_run_diagnostics_credential_refusal_omits_material_from_audit_and_payload(
    composer_service_without_sessions_service: ComposerServiceImpl,
    admission_context: ProviderCallCustody,
) -> None:
    dummy_credential = "ghp_" + "a" * 36
    canary = f"CANARY-{uuid4().hex}"
    response = SimpleNamespace(
        model=f"test/diagnostics-model-{canary}",
        choices=[SimpleNamespace(message=SimpleNamespace(content=f"The run output was {dummy_credential}. {canary}"))],
    )
    raw_content = response.choices[0].message.content
    assert canary in raw_content
    assert dummy_credential in raw_content
    recorder = BufferingRecorder()
    authority = RunDiagnosticsAuditAuthority(
        run_id=uuid4(),
        session_id=UUID(admission_context.context.fence.session_id),
        state_id=uuid4(),
    )

    with (
        patch("litellm.acompletion", autospec=True, return_value=response) as complete,
        pytest.raises(CredentialMaterialRefused) as exc_info,
    ):
        await composer_service_without_sessions_service.explain_run_diagnostics(
            {"run_id": str(authority.run_id), "status": "failed", "rows": []},
            recorder=recorder,
            session_operation_context=admission_context.context,
            provider_custody=admission_context,
        )

    complete.assert_awaited_once()
    exc = exc_info.value
    assert exc.surface == "composer_provider_response"
    (call,) = recorder.llm_calls
    assert call.status is ComposerLLMCallStatus.MALFORMED_RESPONSE

    captured_drafts: list[RunDiagnosticsAuditDraft] = []

    class CapturingService:
        async def add_run_diagnostics_audit_messages_atomic(
            self, write_authority: RunDiagnosticsAuditAuthority, drafts: tuple[RunDiagnosticsAuditDraft, ...]
        ) -> None:
            assert write_authority is authority
            captured_drafts.extend(drafts)

    await _persist_run_diagnostics_llm_calls(CapturingService(), authority, recorder.llm_calls, plugin_crash_pending=True)
    (draft,) = captured_drafts
    surfaces = {
        "draft.content": json.dumps(draft.content, default=str),
        "draft.tool_calls": json.dumps(draft.tool_calls, default=str),
        "settlement envelope": json.dumps(llm_call_audit_envelope(call), default=str),
        "audit summary": llm_call_audit_summary(call),
        "call repr": repr(call),
        "exception str": str(exc),
        "exception repr": repr(exc),
        "422 payload": json.dumps(exc.to_payload(), default=str),
    }
    for field, value in surfaces.items():
        assert canary not in value, field
        assert dummy_credential not in value, field


@pytest.mark.asyncio
async def test_explain_run_diagnostics_without_recorder_settles_success_and_usage(
    composer_service_without_sessions_service: ComposerServiceImpl,
    admission_context: ProviderCallCustody,
) -> None:
    service = composer_service_without_sessions_service
    sessions = service._sessions_service
    assert sessions is not None
    response = SimpleNamespace(
        model="test/diagnostics-model",
        choices=[SimpleNamespace(message=SimpleNamespace(content="The run completed."))],
        usage={"prompt_tokens": 17, "completion_tokens": 5, "total_tokens": 22},
    )
    with (
        patch("litellm.acompletion", autospec=True, return_value=response),
        patch.object(
            sessions, "finish_provider_attempt", spec=SessionServiceProtocol.finish_provider_attempt, wraps=sessions.finish_provider_attempt
        ) as finish,
    ):
        result = await service.explain_run_diagnostics(
            {"run_id": "run-default-recorder", "status": "completed", "rows": []},
            session_operation_context=admission_context.context,
            provider_custody=admission_context,
        )

    assert result == "The run completed."
    finish.assert_awaited_once()
    call = finish.await_args.kwargs["call"]
    assert call.status is ComposerLLMCallStatus.SUCCESS
    assert call.prompt_tokens == 17
    assert call.completion_tokens == 5


@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(
            lambda: BudgetExceededError(current_cost=10.0, max_budget=1.0, message="budget exceeded"),
            id="BudgetExceededError",
        ),
        pytest.param(
            lambda: BlockedPiiEntityError(entity_type="EMAIL_ADDRESS", guardrail_name="presidio"),
            id="BlockedPiiEntityError",
        ),
        pytest.param(
            lambda: GuardrailRaisedException(
                guardrail_name="bedrock-guardrails",
                message="content blocked",
            ),
            id="GuardrailRaisedException",
        ),
    ],
)
@pytest.mark.asyncio
async def test_explain_run_diagnostics_wraps_litellm_policy_exceptions(
    composer_service_without_sessions_service: ComposerServiceImpl,
    exc_factory: Any,
    admission_context: ProviderCallCustody,
) -> None:
    """Policy-gate LiteLLM exceptions surface as ``ComposerServiceError``.

    Without the widened catch, the raw ``litellm.exceptions`` class would
    escape ``explain_run_diagnostics`` and the route handler would translate
    it into a 500 with provider-specific messaging instead of a 502 with the
    composer's normalised error envelope.
    """
    service = composer_service_without_sessions_service
    litellm_exception = exc_factory()
    snapshot: dict[str, object] = {
        "run_id": "run-test-1",
        "status": "failed",
        "row_count": 0,
        "rows": [],
    }

    async def fake_call_text_llm(**_kwargs: object) -> object:
        raise litellm_exception

    with (
        patch(
            "litellm.acompletion",
            new=fake_call_text_llm,
        ),
        pytest.raises(ComposerServiceError) as exc_info,
    ):
        await service.explain_run_diagnostics(
            snapshot, session_operation_context=admission_context.context, provider_custody=admission_context
        )

    # Wrap message mirrors the existing ``LLM unavailable ({type})`` pattern.
    assert "LLM unavailable" in str(exc_info.value)
    assert type(litellm_exception).__name__ in str(exc_info.value)


@pytest.mark.parametrize("outcome", ["header", "transport", "identity", "route"])
@pytest.mark.asyncio
async def test_run_diagnostics_provider_request_failure_has_one_disposition(
    composer_service_without_sessions_service: ComposerServiceImpl, admission_context: ProviderCallCustody, outcome: str
) -> None:
    import httpx

    from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
    from elspeth.web.composer.provider_config import ProviderCredentialConflict, ProviderRouteMismatch

    service = composer_service_without_sessions_service
    sessions = service._sessions_service
    assert sessions is not None
    recorder = BufferingRecorder()
    refusal = {
        "identity": ProviderCredentialConflict("composer"),
        "route": ProviderRouteMismatch("openai", "anthropic"),
        "header": InvalidHTTPHeaderValue(),
        "transport": None,
    }[outcome]
    expected = "ProviderTransportEncodingFailure" if refusal is None else type(refusal).__name__
    with (
        patch("elspeth.web.composer.provider_gateway.require_provider_environment", side_effect=refusal),
        patch("litellm.acompletion", side_effect=httpx.LocalProtocolError("private marker")) as sdk,
        patch.object(sessions, "finish_provider_attempt", wraps=sessions.finish_provider_attempt) as finish,
        patch.object(sessions, "cancel_undispatched_provider_attempt", wraps=sessions.cancel_undispatched_provider_attempt) as cancel,
        pytest.raises(ComposerServiceError) as caught,
    ):
        await service.explain_run_diagnostics(
            {"run_id": "unit", "status": "failed", "rows": []},
            recorder=recorder,
            session_operation_context=admission_context.context,
            provider_custody=admission_context,
        )
    assert str(caught.value) == f"LLM unavailable ({expected})"
    assert sdk.call_count == int(outcome == "transport")
    assert "private marker" not in repr(recorder.llm_calls)
    if outcome in ("identity", "route"):
        cancel.assert_awaited_once()
        finish.assert_not_awaited()
        assert not recorder.llm_calls
    else:
        cancel.assert_not_awaited()
        finish.assert_awaited_once()
        [call] = recorder.llm_calls
        assert call.call_id == finish.await_args.kwargs["call"].call_id
        assert call.error_class == expected and call.status is ComposerLLMCallStatus.API_ERROR


@pytest.mark.parametrize("exc_cls", [RuntimeError, ValueError, asyncio.CancelledError])
@pytest.mark.asyncio
async def test_unrelated_exceptions_propagate(
    composer_service_without_sessions_service: ComposerServiceImpl,
    exc_cls: type[BaseException],
    admission_context: ProviderCallCustody,
) -> None:
    """Widened catch must NOT swallow unrelated exception types.

    Pins the negative side of commit 4dacddfda's widening — RuntimeError,
    ValueError, asyncio.CancelledError, etc. MUST escape unwrapped so the
    route layer's normalised error envelope only covers the documented
    LiteLLM policy-gate set.
    """
    service = composer_service_without_sessions_service
    unrelated_exception = exc_cls("boom")
    sessions = service._sessions_service
    assert sessions is not None
    snapshot: dict[str, object] = {"run_id": "run-x", "status": "failed", "row_count": 0, "rows": []}

    async def fake_call_text_llm(**_kwargs: object) -> object:
        raise unrelated_exception

    with (
        patch("litellm.acompletion", new=fake_call_text_llm),
        patch.object(
            sessions, "finish_provider_attempt", spec=SessionServiceProtocol.finish_provider_attempt, wraps=sessions.finish_provider_attempt
        ) as finish,
        pytest.raises(exc_cls) as exc_info,
    ):
        await service.explain_run_diagnostics(
            snapshot, session_operation_context=admission_context.context, provider_custody=admission_context
        )

    assert exc_info.value is unrelated_exception
    finish.assert_awaited_once()
    expected_status = ComposerLLMCallStatus.CANCELLED if exc_cls is asyncio.CancelledError else ComposerLLMCallStatus.API_ERROR
    assert finish.await_args.kwargs["call"].status is expected_status
