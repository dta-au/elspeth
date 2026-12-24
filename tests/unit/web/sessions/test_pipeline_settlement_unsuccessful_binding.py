"""An unsuccessful dispatch cannot supply a pipeline settlement binding."""

import asyncio
from dataclasses import replace

import pytest
from fastapi import HTTPException

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.audit import DispatchAudit, finish_arg_error, finish_cancelled, finish_plugin_crash, finish_success
from elspeth.web.composer.pipeline_commit import PipelineCommitError, PipelineDispatchAuditBinding
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState, ValidationSummary
from elspeth.web.composer.tools import ToolResult
from elspeth.web.sessions.composer_app_services import composer_app_services
from elspeth.web.sessions.routes._helpers import _initial_composition_state
from elspeth.web.sessions.routes.composer import pipeline_settlement
from tests.fixtures import composer_operation_store
from tests.helpers.proposal_admission import admitted, current_staged_admission
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.sessions.test_composer_proposals import _pipeline_plan_result, _pipeline_public_arguments, _session_operation_context

operation_store = composer_operation_store.operation_store


def _completed_invocation(audit: DispatchAudit, state: CompositionState, *, success: bool) -> ComposerToolInvocation:
    updated_state = replace(state, version=state.version + 1) if success else state
    result = ToolResult(success, updated_state, ValidationSummary(is_valid=success, errors=()), affected_nodes=())
    return finish_success(audit, result_payload=result.to_dict(), version_after=updated_state.version)


def _unsuccessful_invocation(audit: DispatchAudit, state: CompositionState, status: ComposerToolStatus) -> ComposerToolInvocation:
    match status:
        case ComposerToolStatus.FAILED:
            return _completed_invocation(audit, state, success=False)
        case ComposerToolStatus.ARG_ERROR:
            error = ToolArgumentError(
                argument="set_pipeline arguments",
                expected="pipeline arguments object",
                actual_type="invalid_schema",
                code="schema_validation",
                category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
            )
            return finish_arg_error(
                audit,
                error_class=type(error).__name__,
                error_category=error.category,
                error_message=error.safe_message,
            )
        case ComposerToolStatus.CANCELLED:
            return finish_cancelled(audit, exc=asyncio.CancelledError())
        case ComposerToolStatus.PLUGIN_CRASH:
            return finish_plugin_crash(audit, exc=RuntimeError("Controlled dispatch failure"))
    raise AssertionError(f"No unsuccessful invocation fixture for {status}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "with_dispatch"),
    [
        *(
            pytest.param(status, True, id=f"{status.value}-with-dispatch")
            for status in ComposerToolStatus
            if status is not ComposerToolStatus.SUCCESS
        ),
        pytest.param(ComposerToolStatus.FAILED, False, id="failed-without-dispatch"),
    ],
)
async def test_unsuccessful_pipeline_dispatch_binding(operation_store, test_client, monkeypatch, status, with_dispatch):
    engine, _repository, _authority, service, session_id = operation_store
    services = replace(composer_app_services(test_client.app), session_service=service, session_engine=engine)
    plan = _pipeline_plan_result()
    admission = await current_staged_admission(service, "set_pipeline", plan.proposal.pipeline, session_id=session_id)
    plan = replace(plan, admission=admission)
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as compose_context:
        row = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=plan,
            summary="Build a pipeline",
            rationale="Requested by the user",
            affects=("graph",),
            arguments_redacted_json=_pipeline_public_arguments(),
            actor="composer-web:user:alice",
            composer_model_identifier=plan.model_identifier,
            composer_model_version=plan.model_version,
            composer_provider=plan.provider,
            session_operation_context=compose_context,
        )
    authority = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=row.id)
    state = _initial_composition_state()
    audit = begin_dispatch(row.tool_call_id, "set_pipeline", authority.proposal.pipeline, version_before=state.version, actor="user:alice")
    invocation = _unsuccessful_invocation(audit, state, status)
    dispatch = None
    if with_dispatch:
        successful = admitted(_completed_invocation(audit, state, success=True), session_id)
        dispatch = PipelineDispatchAuditBinding.from_invocation(successful)
    body = PipelineCommitError("Pipeline validation failed", code="VALIDATION_FAILED", invocation=invocation, dispatch=dispatch)

    async def fail_preparation(**_kwargs: object) -> None:
        raise body

    monkeypatch.setattr(pipeline_settlement, "prepare_pipeline_proposal_commit", fail_preparation)
    lock = await services.compose_locks.get_lock(str(session_id))
    async with lock, _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
        with pytest.raises(ExceptionGroup) as caught:
            await pipeline_settlement.settle_pipeline_proposal_under_compose_lock(
                services=services,
                user_id="alice",
                authority=authority,
                draft_hash=authority.proposal.draft_hash,
                session_operation_context=proposal_context,
                commit_timeout_seconds=1,
            )

    # Settlement retains the original preparation error alongside its outcome.
    original, outcome = caught.value.exceptions
    assert original is body
    updated = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=row.id)
    if with_dispatch:
        assert isinstance(outcome, AuditIntegrityError)
        with pytest.raises(AuditIntegrityError, match="Unsuccessful pipeline dispatch must not carry a settlement binding"):
            raise outcome
        assert updated.row.status == "pending"
    else:
        assert isinstance(outcome, HTTPException)
        assert outcome.status_code == 422
        assert updated.row.status == "rejected"
