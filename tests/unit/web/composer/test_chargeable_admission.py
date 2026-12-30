"""Public provider entries refuse before either planner or text model work."""

import asyncio
from datetime import UTC, datetime
from typing import cast
from unittest.mock import patch
from uuid import UUID

import litellm
import pytest
from sqlalchemy import select, update

from elspeth.contracts.chargeable_admission import (
    AdmissionPolicyEvidence,
    AdmissionRefusalReason,
    ChargeableAdmissionDecision,
    ChargeableAdmissionRefused,
    ChargeableOperation,
    QuotaDisposition,
)
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.composer import provider_quota
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.chargeable_admission import ComposerChargeableAdmission
from elspeth.web.composer.protocol import ComposerAdmissionRefused
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.quota_authority import ProviderAttempt, TokenUsageSource
from elspeth.web.required_work import RequiredWorkTicket
from elspeth.web.sessions.models import chat_messages_table, identities_table
from elspeth.web.sessions.protocol import ComposerSessionPreferencesRecord, SessionServiceProtocol
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.auto_title import RecordingTitleService, call_auto_title

_SESSION_ID = "00000000-0000-0000-0000-000000000001"
# Logical admission/scope tests stop before physical custody or durable work.
_CONTEXT = SessionOperationContext(
    fence=SessionOperationFence(
        session_id=_SESSION_ID, operation_id="00000000-0000-0000-0000-000000000003", lease_token="token", operation_epoch=1
    ),
    operation_kind=SessionOperationKind.COMPOSE,
)


async def _add_originating_user_message(service: SessionServiceImpl, session_id: UUID, message: str) -> str:
    lease = await SessionOperationLease.acquire(
        service.session_operation_authority,
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )
    async with lease:
        row = await service.add_message(
            session_id,
            "user",
            message,
            writer_principal="route_user_message",
            session_operation_context=lease.context,
        )
    return str(row.id)


class _AdmissionService:
    def __init__(self, reason: AdmissionRefusalReason | None) -> None:
        self.operations: list[ChargeableOperation] = []
        disposition = QuotaDisposition.NOT_ASSESSED
        if reason is None:
            disposition = QuotaDisposition.NOT_CONFIGURED
        elif reason is AdmissionRefusalReason.TOKEN_ACCOUNTING_UNAVAILABLE:
            disposition = QuotaDisposition.ACCOUNTING_UNAVAILABLE
        self.decision = ChargeableAdmissionDecision(
            refusal_reason=reason,
            evidence=AdmissionPolicyEvidence(
                quota_disposition=disposition,
                identity_policy_id="identity-token-policy" if disposition is QuotaDisposition.ACCOUNTING_UNAVAILABLE else None,
                secret_wiring_hash="a" * 64,
            ),
        )

    async def assess_chargeable_operation(
        self, *, session_operation_context: SessionOperationContext, operation: ChargeableOperation
    ) -> ChargeableAdmissionDecision:
        assert session_operation_context == _CONTEXT
        self.operations.append(operation)
        return self.decision


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["compose", "diagnostics", "signoff"])
@pytest.mark.parametrize("reason", [AdmissionRefusalReason.IDENTITY_DISABLED, AdmissionRefusalReason.TOKEN_ACCOUNTING_UNAVAILABLE])
async def test_public_entry_refuses_before_provider_work(
    composer_service_without_sessions_service: ComposerServiceImpl, entry: str, reason: AdmissionRefusalReason
) -> None:
    service = composer_service_without_sessions_service
    authority = _AdmissionService(reason)
    service._sessions_service = cast(SessionServiceProtocol, authority)
    service._chargeable_admission = ComposerChargeableAdmission(cast(SessionServiceProtocol, authority))
    service._planning_application._sessions_service_optional = service._sessions_service
    service._planning_application._chargeable_admission = service._chargeable_admission
    service._advisor_checkpoint._sessions_service = service._sessions_service
    service._advisor_checkpoint._chargeable_admission = service._chargeable_admission
    # These later-stage dependencies deliberately fail if reached. The admission
    # boundary must precede planner preparation as well as outbound model calls.
    state = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    with (
        patch.object(service._provider_gateway, "_call_llm", autospec=True) as tool_provider,
        patch.object(service._provider_gateway, "_call_text_llm", autospec=True) as text_provider,
        patch("elspeth.web.composer.planning_application.plan_pipeline", autospec=True) as planner,
        patch.object(service._advisor_checkpoint, "_run_advisor_checkpoint", autospec=True) as advisor,
        pytest.raises(ComposerAdmissionRefused, match=reason.value),
    ):
        if entry == "compose":
            await service.compose(
                "Build a pipeline",
                [],
                state,
                session_id=_SESSION_ID,
                user_id="owner",
                user_message_id="00000000-0000-0000-0000-000000000002",
                session_operation_context=_CONTEXT,
            )
        elif entry == "diagnostics":
            await service.explain_run_diagnostics({}, session_operation_context=_CONTEXT)
        else:
            await service._advisor_checkpoint.run_signoff_checkpoint(
                state=state,
                session_id=_SESSION_ID,
                recorder=BufferingRecorder(),
                session_operation_context=_CONTEXT,
            )
    assert authority.operations == [ChargeableOperation.COMPOSER]
    tool_provider.assert_not_called()
    text_provider.assert_not_called()
    planner.assert_not_called()
    advisor.assert_not_called()


@pytest.mark.asyncio
async def test_missing_session_authority_is_not_an_allowance(composer_service_without_sessions_service: ComposerServiceImpl) -> None:
    with pytest.raises(ComposerAdmissionRefused, match="requires session authority"):
        await composer_service_without_sessions_service.explain_run_diagnostics({}, session_operation_context=_CONTEXT)


@pytest.mark.asyncio
async def test_allowed_diagnostics_reaches_provider(composer_service_without_sessions_service: ComposerServiceImpl) -> None:
    service = composer_service_without_sessions_service
    authority = _AdmissionService(None)
    service._sessions_service = cast(SessionServiceProtocol, authority)
    service._chargeable_admission = ComposerChargeableAdmission(cast(SessionServiceProtocol, authority))
    service._planning_application._sessions_service_optional = service._sessions_service
    service._planning_application._chargeable_admission = service._chargeable_admission
    service._advisor_checkpoint._sessions_service = service._sessions_service
    service._advisor_checkpoint._chargeable_admission = service._chargeable_admission

    async def explain(*args: object, **kwargs: object) -> str:
        scope = provider_quota._SCOPE.get()
        assert scope is not None
        assert scope.service is authority
        assert scope.context is _CONTEXT
        return "Explanation"

    with patch.object(service._provider_gateway, "_call_text_llm_with_audit", autospec=True, side_effect=explain) as provider:
        assert await service.explain_run_diagnostics({}, session_operation_context=_CONTEXT) == "Explanation"
    provider.assert_awaited_once()
    assert authority.operations == [ChargeableOperation.COMPOSER]
    assert provider_quota._SCOPE.get() is None


@pytest.mark.asyncio
async def test_auto_title_checks_admission_before_provider() -> None:
    authority = _AdmissionService(AdmissionRefusalReason.IDENTITY_DISABLED)
    service = RecordingTitleService()
    await _add_originating_user_message(service, service.session_id, "Build a pipeline")
    with service._engine.begin() as connection:
        connection.execute(update(identities_table).where(identities_table.c.identity_id == "title-user").values(access_state="disabled"))
    original_begin = service.begin_provider_attempt

    async def observe_admission(
        *,
        session_operation_context: SessionOperationContext,
        source: TokenUsageSource,
        run_id: UUID | None = None,
        required_work: RequiredWorkTicket | None = None,
    ) -> ProviderAttempt:
        assert session_operation_context is service.last_context
        assert source == "auto_title"
        authority.operations.append(ChargeableOperation.AUTO_TITLE)
        try:
            return await original_begin(
                session_operation_context=session_operation_context, source=source, run_id=run_id, required_work=required_work
            )
        except ChargeableAdmissionRefused as refusal:
            assert refusal.decision.refusal_reason is AdmissionRefusalReason.IDENTITY_DISABLED
            raise

    with (
        patch.object(service, "begin_provider_attempt", new=observe_admission),
        patch.object(litellm, "acompletion", autospec=True) as provider,
    ):
        await call_auto_title(
            service=service,
            user_message="Build a pipeline",
            model="test",
            temperature=None,
            seed=None,
            prompt_guard_mount=None,
            prompt_guard_mode="debug-when-unconfigured",
        )
    provider.assert_not_called()
    assert authority.operations == [ChargeableOperation.AUTO_TITLE]
    assert service.attempts == service.updates == service.usage == []
    with service._engine.connect() as connection:
        rows = connection.execute(select(chat_messages_table).where(chat_messages_table.c.role == "audit")).all()
    assert len(rows) == 1
    assert rows[0].tool_calls[0]["_kind"] == "prompt_guard_audit"
    check = rows[0].tool_calls[0]["check"]
    assert (check["role"], check["mode"], check["disposition"]) == ("composer", "debug-when-unconfigured", "debug_bypass")


class _PlannerReached(RuntimeError):
    """Stop at the real planner entry without invoking a network provider."""


class _ProviderReached(RuntimeError):
    """Stop at the SDK with an auditable first-party error that is not retried."""


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_rootless_admission_controls_actual_provider_transition(
    composer_service_with_real_sessions: ComposerServiceImpl, result_session_id: str, allowed: bool
) -> None:
    service = composer_service_with_real_sessions
    sessions = service._sessions_service
    assert sessions is not None
    authority = _AdmissionService(None if allowed else AdmissionRefusalReason.IDENTITY_DISABLED)
    message = "Build a CSV pipeline"
    message_id = await _add_originating_user_message(sessions, UUID(result_session_id), message)
    actual_contexts: list[SessionOperationContext] = []

    async def assess_actual_operation(
        *, session_operation_context: SessionOperationContext, operation: ChargeableOperation
    ) -> ChargeableAdmissionDecision:
        assert session_operation_context.fence.session_id == result_session_id
        assert session_operation_context.operation_kind is SessionOperationKind.COMPOSE
        await sessions._run_sync(sessions.session_operation_authority.compare_and_swap, session_operation_context)
        actual_contexts.append(session_operation_context)
        authority.operations.append(operation)
        return authority.decision

    state = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    preferences = ComposerSessionPreferencesRecord(
        session_id=UUID(result_session_id),
        trust_mode="explicit_approve",
        density_default="medium",
        interpretation_review_disabled=False,
        updated_at=datetime.now(UTC),
    )
    with (
        patch.object(sessions, "assess_chargeable_operation", new=assess_actual_operation),
        patch.object(sessions, "get_composer_preferences", autospec=True, return_value=preferences),
        patch.object(litellm, "acompletion", autospec=True, side_effect=_ProviderReached) as provider,
        pytest.raises(_ProviderReached if allowed else ComposerAdmissionRefused),
    ):
        await service.compose(
            message,
            [],
            state,
            session_id=result_session_id,
            user_id="phase3-test-user",
            user_message_id=message_id,
        )
    assert authority.operations == [ChargeableOperation.COMPOSER]
    assert provider.await_count == int(allowed)
    assert len(actual_contexts) == 1
    assert provider_quota._SCOPE.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["rootless", "signoff"])
@pytest.mark.parametrize("allowed", [True, False])
async def test_same_valid_request_reaches_planner_only_when_admitted(
    composer_service_with_real_sessions: ComposerServiceImpl, entry: str, allowed: bool
) -> None:
    service = composer_service_with_real_sessions
    sessions = service._sessions_service
    assert sessions is not None

    async def assert_scoped_planner(*args: object, **kwargs: object) -> None:
        scope = provider_quota._SCOPE.get()
        assert scope is not None
        assert scope.service is sessions
        assert scope.context is _CONTEXT
        raise _PlannerReached

    authority = _AdmissionService(None if allowed else AdmissionRefusalReason.IDENTITY_DISABLED)
    state = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    message_id = "00000000-0000-0000-0000-000000000002"
    preferences = ComposerSessionPreferencesRecord(
        session_id=UUID(_SESSION_ID),
        trust_mode="explicit_approve",
        density_default="medium",
        interpretation_review_disabled=False,
        updated_at=datetime.now(UTC),
    )
    with (
        patch.object(sessions, "assess_chargeable_operation", new=authority.assess_chargeable_operation),
        patch.object(sessions, "get_composer_preferences", autospec=True, return_value=preferences),
        patch("elspeth.web.composer.planning_application.plan_pipeline", autospec=True, side_effect=assert_scoped_planner) as planner,
        patch.object(service._advisor_checkpoint, "_run_advisor_checkpoint", autospec=True, side_effect=assert_scoped_planner) as advisor,
        pytest.raises(_PlannerReached if allowed else ComposerAdmissionRefused),
    ):
        if entry == "rootless":
            await service.compose(
                "Build a CSV pipeline",
                [],
                state,
                session_id=_SESSION_ID,
                user_id="owner",
                user_message_id=message_id,
                session_operation_context=_CONTEXT,
            )
        else:
            await service._advisor_checkpoint.run_signoff_checkpoint(
                state=state,
                session_id=_SESSION_ID,
                recorder=BufferingRecorder(),
                session_operation_context=_CONTEXT,
            )
    assert authority.operations == [ChargeableOperation.COMPOSER]
    assert planner.await_count == int(allowed and entry != "signoff")
    assert advisor.await_count == int(allowed and entry == "signoff")
    assert provider_quota._SCOPE.get() is None


@pytest.mark.asyncio
async def test_concurrent_diagnostics_restore_separate_session_scopes(
    composer_service_without_sessions_service: ComposerServiceImpl,
) -> None:
    service = composer_service_without_sessions_service
    authority = _AdmissionService(None)
    service._sessions_service = cast(SessionServiceProtocol, authority)
    service._chargeable_admission = ComposerChargeableAdmission(cast(SessionServiceProtocol, authority))
    service._planning_application._sessions_service_optional = service._sessions_service
    service._planning_application._chargeable_admission = service._chargeable_admission
    service._advisor_checkpoint._sessions_service = service._sessions_service
    service._advisor_checkpoint._chargeable_admission = service._chargeable_admission
    second_context = SessionOperationContext(
        fence=SessionOperationFence(
            session_id="00000000-0000-0000-0000-000000000004",
            operation_id="00000000-0000-0000-0000-000000000005",
            lease_token="token",
            operation_epoch=1,
        ),
        operation_kind=SessionOperationKind.COMPOSE,
    )
    reached = asyncio.Event()
    contexts: list[SessionOperationContext] = []

    async def admit(*, session_operation_context: SessionOperationContext, operation: ChargeableOperation) -> ChargeableAdmissionDecision:
        return authority.decision

    async def explain(*args: object, **kwargs: object) -> str:
        initial = provider_quota._SCOPE.get()
        assert initial is not None
        assert initial.service is authority
        contexts.append(initial.context)
        if len(contexts) == 2:
            reached.set()
        await asyncio.wait_for(reached.wait(), timeout=60)
        await asyncio.sleep(0)
        assert provider_quota._SCOPE.get() is initial
        return initial.context.fence.session_id

    with (
        patch.object(authority, "assess_chargeable_operation", new=admit),
        patch.object(service._provider_gateway, "_call_text_llm_with_audit", autospec=True, side_effect=explain),
    ):
        results = await asyncio.gather(
            service.explain_run_diagnostics({}, session_operation_context=_CONTEXT),
            service.explain_run_diagnostics({}, session_operation_context=second_context),
        )
    assert results == [_SESSION_ID, second_context.fence.session_id]
    assert contexts == [_CONTEXT, second_context]
    assert provider_quota._SCOPE.get() is None
