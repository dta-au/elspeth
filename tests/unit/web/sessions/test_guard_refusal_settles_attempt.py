"""A refused advisor request must leave quota available to the next operation."""

import litellm
import pytest
from sqlalchemy import select

from elspeth.contracts.composer_messages import UserMessage, lower_for_provider
from elspeth.contracts.prompt_guard import PromptGuardDecision
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.prompt_guard import PromptGuardMount, PromptGuardRefused, prompt_guard_user_scope
from elspeth.web.composer.provider_gateway import ProviderGateway, _litellm_acompletion
from elspeth.web.composer.provider_quota import ProviderInvocationFamily, provider_call_scope
from elspeth.web.sessions.models import quota_provider_attempts_table, token_usage_ledger_table
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.composer import test_prompt_guard_admission as admission
from tests.unit.web.composer._helpers import _make_settings

authority = admission.authority


@pytest.mark.asyncio
async def test_advisor_refusal_preserves_primary_settlement_and_next_admission(authority, monkeypatch) -> None:
    """The quota check excludes pending work on its own fence, so retry on a fresh one."""
    engine, service, owner, coordinator = authority
    model = "openai/gpt-4.1-mini"
    user = "Review the source data."
    messages = [UserMessage(user, user_authored=True)]

    async def completion(**kwargs):
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"message": {"role": "assistant", "content": "Review requested.", "tool_calls": None}}],
            usage={"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        )

    monkeypatch.setattr(litellm, "acompletion", completion)
    allowed = PromptGuardMount(admission._GuardClient(PromptGuardDecision("allow", "clean")))
    monkeypatch.setattr("elspeth.web.composer.provider_gateway.build_prompt_guard_mount", lambda settings: allowed)
    gateway = ProviderGateway(
        model=model, settings=_make_settings(composer_prompt_guard_mode="required"), endpoint_base_url=None, endpoint_api_key=None
    )
    recorder = BufferingRecorder()
    with prompt_guard_user_scope(user):
        await gateway._call_llm_with_audit(
            messages, [], timeout=5, recorder=recorder, provider_custody=owner.mint(ProviderInvocationFamily.PRIMARY)
        )
    (primary,) = recorder.llm_calls
    advisor = owner.mint(ProviderInvocationFamily.ADVISOR)
    blocked = PromptGuardMount(admission._GuardClient(PromptGuardDecision("blocked", "policy_blocked")))
    with pytest.raises(PromptGuardRefused) as refused:
        async with provider_call_scope(advisor):
            projection = lower_for_provider(messages)
            await _litellm_acompletion(
                model=model,
                messages=projection.messages,
                prompt_guard_evidence=projection.evidence,
                provider_custody=advisor,
                prompt_guard_mount=blocked,
                prompt_guard_mode="required",
                prompt_guard_role="advisor",
                prompt_guard_user_prompt=user,
            )
    coordinator.assert_completed()
    checks = admission._checks(engine)
    assert [(check["role"], check["disposition"]) for check in checks] == [("composer", "allow"), ("advisor", "blocked")]
    assert checks[-1]["audit_id"] == refused.value.audit_id
    with engine.connect() as conn:
        attempt = conn.execute(select(quota_provider_attempts_table)).one()
        usage = conn.execute(select(token_usage_ledger_table)).one()
    assert attempt.attempt_id == primary.call_id and attempt.settled_at is not None
    assert attempt.ledger_entry_id == usage.entry_id
    assert (usage.prompt_tokens, usage.completion_tokens) == (4, 3)

    session = await service.create_session("alice", "Next operation", "local")
    async with acquire_compose_context(service, session.id) as context:
        next_attempt = await service.begin_provider_attempt(session_operation_context=context, source="composer")
        assert next_attempt.attempt_id != attempt.attempt_id
        await service.cancel_undispatched_provider_attempt(
            session_operation_context=context, attempt_id=next_attempt.attempt_id, requested_model=model
        )
    with engine.connect() as conn:
        attempts = quota_provider_attempts_table.c
        assert conn.execute(select(attempts.attempt_id).where(attempts.settled_at.is_(None))).all() == []
