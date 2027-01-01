"""Proposal preparation retains the service-owned operation through blob reads."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import Engine

from elspeth.contracts.blobs import InlineCustodyRequest
from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import EffectArgumentsDigest
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import pipeline_commit
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.pipeline_commit import (
    PipelineCommitConfig,
    PipelineCommitError,
    PreparedPipelineCommit,
    prepare_pipeline_proposal_commit,
)
from elspeth.web.composer.pipeline_planner import PipelinePlanResult
from elspeth.web.composer.pipeline_proposal import AbsentBase, PipelineProposal, PresentBase, composition_content_hash
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.validation import ProfileAwareValidationResult
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.protocol import AuthoritativePipelineProposal, PipelineDispatchRecovery
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers.composer_effect_origins import composer_origin
from tests.helpers.proposal_admission import staged_admission
from tests.helpers.stage_entry import require_stage_entry


@dataclass(frozen=True)
class _Proposal:
    service: SessionServiceImpl
    engine: Engine
    authority: AuthoritativePipelineProposal
    policy: PolicyCatalogView
    snapshot: PluginAvailabilitySnapshot
    root: Path


@pytest_asyncio.fixture
async def proposal(tmp_path: Path) -> AsyncIterator[_Proposal]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}", connect_args={"check_same_thread": False})
    initialize_session_schema(engine)
    from tests.fixtures.identities import ensure_test_identity

    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    service = SessionServiceImpl(
        engine, data_dir=tmp_path, telemetry=build_sessions_telemetry(), log=structlog.get_logger("proposal-authority")
    )
    operations = service.session_operation_authority
    try:
        session = await service.create_session(user_id="alice", title="Blob proposal", auth_provider_type="local")
        create_context = operations.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=300,
        )
        try:
            message = await service.add_message(
                session.id,
                "user",
                "Prepare a one-row CSV example.",
                writer_principal="route_user_message",
                session_operation_context=create_context,
            )
            blob = await BlobServiceImpl(engine, tmp_path, session_operation_authority=operations).reserve_inline_custody(
                InlineCustodyRequest(
                    session_id=session.id,
                    filename="input.csv",
                    content=b"value\n1\n",
                    mime_type="text/csv",
                    source_description="Test planner example",
                    creation_modality=CreationModality.LLM_GENERATED,
                    created_from_message_id=str(message.id),
                    creating_model_identifier="test-model",
                    creating_model_version="v1",
                    creating_provider="test",
                    creating_composer_skill_hash=stable_hash("test-skill"),
                    creating_arguments_hash=stable_hash("example-arguments"),
                ),
                origin=composer_origin(engine, create_context, "set_pipeline", str(message.id)),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"filename": "input.csv"}})),
                session_operation_context=create_context,
            )
        finally:
            operations.release(create_context)
        arguments = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "on_validation_failure": "discard",
                "blob_id": str(blob.id),
                "options": {"schema": {"mode": "observed"}},
            },
            "nodes": [],
            "edges": [],
            "outputs": [
                {
                    "sink_name": "rows",
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "outputs" / str(session.id) / "result.jsonl"),
                        "schema": {"mode": "observed"},
                        "format": "jsonl",
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                }
            ],
        }
        plan = PipelinePlanResult(
            proposal=PipelineProposal.create(
                pipeline=arguments,
                base=AbsentBase(),
                repair_count=0,
                skill_hash=stable_hash("test-skill"),
            ),
            tool_call_id="proposal-call",
            custody_result="not_required",
            model_identifier="test-model",
            model_version="v1",
            provider="test",
            admission=staged_admission("set_pipeline", arguments, session_id=session.id),
        )
        compose_context = operations.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=300,
        )
        try:
            row = await service.create_pipeline_composition_proposal(
                session_id=session.id,
                plan=plan,
                summary="Review the uploaded source.",
                rationale="User requested pipeline.",
                affects=("graph", "validation"),
                actor="composer-web:user:alice",
                arguments_redacted_json=redact_tool_call_arguments("set_pipeline", arguments, telemetry=NoopRedactionTelemetry()),
                composer_model_identifier="test-model",
                composer_model_version="v1",
                composer_provider="test",
                session_operation_context=compose_context,
            )
        finally:
            operations.release(compose_context)
        authority = await service.get_authoritative_pipeline_proposal(session_id=session.id, proposal_id=row.id)
        catalog = create_catalog_service()
        snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
        yield _Proposal(service, engine, authority, PolicyCatalogView.for_trained_operator(catalog, snapshot), snapshot, tmp_path)
    finally:
        engine.dispose()


async def _prepare(
    proposal: _Proposal,
    context: SessionOperationContext,
    *,
    recorder: BufferingRecorder | None = None,
    current_state: CompositionState | None = None,
    current_state_id: UUID | None = None,
    recovery: PipelineDispatchRecovery | None = None,
) -> PreparedPipelineCommit:
    result = await prepare_pipeline_proposal_commit(
        authority=proposal.authority,
        current_state=current_state
        if current_state is not None
        else CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1),
        current_state_id=current_state_id,
        policy_catalog=proposal.policy,
        plugin_snapshot=proposal.snapshot,
        config=PipelineCommitConfig(
            data_dir=str(proposal.root),
            session_engine=proposal.engine,
            session_operation_context=context,
            session_operation_authority=proposal.service.session_operation_authority,
            secret_service=None,
            user_id="alice",
            user_message_content=None,
            max_blob_storage_per_session_bytes=1_000_000,
            runtime_preflight=None,
            timeout_seconds=5.0,
        ),
        recorder=recorder if recorder is not None else BufferingRecorder(),
        actor="user:alice",
        recovery=recovery,
    )
    assert isinstance(result, PreparedPipelineCommit)
    return result


@pytest.mark.asyncio
async def test_commit_contexts_report_request_start_diff(proposal: _Proposal, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.composer.tools._common import ToolContext
    from tests.helpers.tool_calls import execute_discovery_tool_with_context, execute_tool

    build_candidate = pipeline_commit.build_set_pipeline_candidate
    dispatch = pipeline_commit.execute_tool
    labels: list[str] = []

    def inspect_candidate(arguments: Any, state: CompositionState, context: ToolContext, *, admission: Any) -> Any:
        diff = execute_discovery_tool_with_context("diff_pipeline", {}, state, context)
        labels.append(diff.data["baseline_kind"])
        return build_candidate(arguments, state, context, admission=admission)

    def inspect_dispatch(name: str, arguments: Any, state: CompositionState, catalog: Any, **kwargs: Any) -> Any:
        diff = execute_tool("diff_pipeline", {}, state, catalog, **{key: value for key, value in kwargs.items() if key != "admission"})
        labels.append(diff.data["baseline_kind"])
        return dispatch(name, arguments, state, catalog, **kwargs)

    monkeypatch.setattr(pipeline_commit, "build_set_pipeline_candidate", inspect_candidate)
    monkeypatch.setattr(pipeline_commit, "execute_tool", inspect_dispatch)
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        await _prepare(proposal, context)
    finally:
        operations.release(context)
    assert labels == ["request_start", "request_start"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["fresh", "matching", "mismatch"])
async def test_equal_candidate_only_rejects_after_recovery_integrity(proposal: _Proposal, recovery: str) -> None:
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        prepared = await _prepare(proposal, context)
        current = replace(prepared.result.updated_state, version=19)
        recorder = BufferingRecorder()
        recorded = None
        if recovery != "fresh":
            assert prepared.dispatch is not None
            executor_hash = prepared.executor_content_hash if recovery == "matching" else "0" * 64
            recorded = PipelineDispatchRecovery(prepared.dispatch, executor_hash, current.version)
        with pytest.raises(PipelineCommitError) as caught:
            await _prepare(
                proposal,
                context,
                recorder=recorder,
                current_state=current,
                recovery=recorded,
            )
        assert caught.value.code == ("CANDIDATE_EXECUTOR_MISMATCH" if recovery == "mismatch" else "NO_CHANGE")
        assert caught.value.dispatch is (prepared.dispatch if recorded is not None else None)
        assert caught.value.invocation is None
        assert recorder.invocations == ()
        assert current.version == 19
    finally:
        operations.release(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["same", "different"])
async def test_a_present_base_must_keep_its_content(proposal: _Proposal, content: str) -> None:
    base = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(name="Reviewed"), version=1)
    current = base if content == "same" else replace(base, metadata=PipelineMetadata(name="Changed"))
    state_id = uuid4()
    reviewed = PipelineProposal.create(
        pipeline=deep_thaw(proposal.authority.proposal.pipeline),
        base=PresentBase(state_id=state_id, composition_content_hash=composition_content_hash(base)),
        repair_count=0,
        skill_hash=proposal.authority.proposal.skill_hash,
    )
    staged = replace(proposal, authority=replace(proposal.authority, proposal=reviewed))
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    recorder = BufferingRecorder()
    try:
        if content == "same":
            await _prepare(staged, context, recorder=recorder, current_state=current, current_state_id=state_id)
            assert len(recorder.invocations) == 1
        else:
            with pytest.raises(PipelineCommitError) as caught:
                await _prepare(staged, context, recorder=recorder, current_state=current, current_state_id=state_id)
            assert caught.value.code == "BASE_CONFLICT"
            assert recorder.invocations == ()
    finally:
        operations.release(context)


@pytest.mark.asyncio
async def test_required_control_gap_is_refused_before_dispatch(proposal: _Proposal, monkeypatch: pytest.MonkeyPatch) -> None:
    # The candidate is checked against the current composition for an LLM step
    # it would leave without a required control, and that refusal is decided
    # before any dispatch, carrying the bounded message that names the
    # controls. The check is replaced only to say "this edit opens a gap"; the
    # whole-graph accept test drives the same arm with a real required-control
    # policy. Imported here so the module still collects on a release without the typed refusal.
    from elspeth.web.composer.required_controls import RequiredControlRefusal
    from elspeth.web.composer.state import MissingRequiredControl

    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        checked: list[tuple[CompositionState | None, CompositionState]] = []
        missing = (MissingRequiredControl(PluginCapability.CONTENT_SAFETY, ControlRole.OUTPUT, "aws_bedrock_content_safety", 1),)

        def candidate_opens_a_gap(before: CompositionState | None, after: CompositionState, snapshot: Any, catalog: Any) -> Any:
            checked.append((before, after))
            return RequiredControlRefusal("Nothing was changed. Named control gap.", missing)

        monkeypatch.setattr(pipeline_commit, "required_control_refusal", candidate_opens_a_gap)
        recorder = BufferingRecorder()
        with pytest.raises(PipelineCommitError) as caught:
            await _prepare(proposal, context, recorder=recorder)
        assert caught.value.code == "REQUIRED_CONTROLS_CHANGED"
        assert str(caught.value) == "Nothing was changed. Named control gap."
        # The typed entries travel to the route's 422 unchanged.
        assert caught.value.missing_controls is missing
        assert caught.value.invocation is None
        ((before, after),) = checked
        # Before is the empty current composition; after is the proposal's candidate (source to sink "rows").
        assert before is not None and (dict(before.sources), before.outputs) == ({}, ())
        assert len(after.sources) == 1 and [output.name for output in after.outputs] == ["rows"]
        assert recorder.invocations == ()
    finally:
        operations.release(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation_kind", [SessionOperationKind.PROPOSAL, SessionOperationKind.COMPOSE])
async def test_candidate_and_executor_keep_the_exact_live_operation(
    proposal: _Proposal,
    monkeypatch: pytest.MonkeyPatch,
    operation_kind: SessionOperationKind,
) -> None:
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=operation_kind,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    candidate = pipeline_commit.build_set_pipeline_candidate
    execute = pipeline_commit.execute_tool
    observed: list[str] = []

    def observe_candidate(*args: Any, **kwargs: Any) -> Any:
        assert args[2].session_operation_context is context
        assert args[2].session_operation_authority is operations
        observed.append("candidate")
        return candidate(*args, **kwargs)

    def observe_execute(*args: Any, **kwargs: Any) -> Any:
        assert kwargs["session_operation_context"] is context
        assert kwargs["session_operation_authority"] is operations
        observed.append("executor")
        return execute(*args, **kwargs)

    monkeypatch.setattr(pipeline_commit, "build_set_pipeline_candidate", observe_candidate)
    monkeypatch.setattr(pipeline_commit, "execute_tool", observe_execute)
    try:
        prepared = await _prepare(proposal, context)
        assert observed == ["candidate", "executor"]
        assert prepared.result.success
        assert prepared.candidate_content_hash == prepared.executor_content_hash
        operations.compare_and_swap(context)
    finally:
        operations.release(context)


@pytest.mark.asyncio
async def test_released_proposal_operation_cannot_be_reacquired_by_preparation(proposal: _Proposal) -> None:
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    operations.release(context)
    with pytest.raises(SessionOperationFenceLost):
        await _prepare(proposal, context)
    assert await proposal.service.get_current_state(proposal.authority.row.session_id) is None


@pytest.mark.asyncio
async def test_other_sessions_live_operation_cannot_prepare_this_proposal(proposal: _Proposal) -> None:
    other = await proposal.service.create_session(user_id="alice", title="Other session", auth_provider_type="local")
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=other.id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        with pytest.raises(AuditIntegrityError, match="does not match the proposal session"):
            await _prepare(proposal, context)
    finally:
        operations.release(context)


def _coalesce_arguments(branch_order: tuple[str, ...]) -> dict[str, Any]:
    connections = {"a": "a_in", "b": "b_in", "c": "c_in"}
    return {
        "source": {"plugin": "csv", "on_success": "rows", "options": {"path": "cases.csv"}, "on_validation_failure": "discard"},
        "nodes": [
            {
                "id": "merge",
                "node_type": "coalesce",
                "plugin": None,
                "input": "a_in",
                "on_success": "merge_out",
                "on_error": None,
                "options": {},
                "branches": {alias: connections[alias] for alias in branch_order},
                "policy": "require_all",
                "merge": "union",
            }
        ],
        "edges": [],
        "outputs": [],
    }


@pytest.mark.asyncio
async def test_preparation_rejects_proposal_whose_coalesce_order_differs_from_the_row(proposal: _Proposal) -> None:
    """The row's ``tool_arguments_hash`` binds coalesce map order at commit preparation."""
    row_arguments = _coalesce_arguments(("a", "b", "c"))
    reordered = _coalesce_arguments(("a", "c", "b"))
    authority = replace(
        proposal.authority,
        row=replace(proposal.authority.row, tool_arguments_hash=composer_authority_hash(row_arguments)),
        proposal=PipelineProposal.create(
            pipeline=reordered,
            base=AbsentBase(),
            repair_count=0,
            skill_hash=stable_hash("test-skill"),
        ),
    )
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        with pytest.raises(AuditIntegrityError, match="authoritative pipeline arguments do not match the proposal row"):
            await _prepare(replace(proposal, authority=authority), context)
    finally:
        operations.release(context)


@pytest.mark.asyncio
async def test_executor_argument_error_records_public_code_and_private_category(
    proposal: _Proposal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The invocation retains the private category alongside the public refusal."""

    def reject_schema(*_args: Any, **_kwargs: Any) -> Any:
        entered()
        raise ToolArgumentError(
            argument="set_pipeline arguments",
            expected="object conforming to SetPipelineArgumentsModel (arguments contains unsupported properties)",
            actual_type="invalid_schema",
            code="schema_validation",
            category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
        )

    monkeypatch.setattr(pipeline_commit, "execute_tool", reject_schema)
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    recorder = BufferingRecorder()
    try:
        with require_stage_entry() as entered, pytest.raises(PipelineCommitError) as caught:
            await _prepare(proposal, context, recorder=recorder)
        assert caught.value.code == "ARGUMENT_ERROR"
        assert caught.value.invocation is None
        assert caught.value.dispatch is None
        assert str(caught.value) == reject_schema_error_message()
    finally:
        operations.release(context)

    assert len(recorder.invocations) == 1
    invocation = recorder.invocations[0]
    assert invocation.status is ComposerToolStatus.ARG_ERROR
    assert (invocation.error_class, invocation.error_category) == ("ToolArgumentError", ToolArgumentErrorCategory.SCHEMA_SHAPE)
    assert invocation.version_after is None
    expected = {
        "success": False,
        "error_code": "schema_validation",
        "error": "Tool 'set_pipeline' arguments do not match the declared schema.",
    }
    assert invocation.result_canonical == canonical_json(expected)
    assert invocation.result_hash == stable_hash(expected)


def reject_schema_error_message() -> str:
    return ToolArgumentError(
        argument="set_pipeline arguments",
        expected="object conforming to SetPipelineArgumentsModel (arguments contains unsupported properties)",
        actual_type="invalid_schema",
        code="schema_validation",
        category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
    ).safe_message


@pytest.mark.asyncio
async def test_candidate_argument_error_has_no_executor_or_success_binding(proposal: _Proposal, monkeypatch: pytest.MonkeyPatch) -> None:
    original = ToolArgumentError(argument="source", expected="an object", actual_type="str", code="semantic_rule")

    def invalid_candidate(*_args: Any, **_kwargs: Any) -> Any:
        entered()
        raise original

    monkeypatch.setattr(pipeline_commit, "build_set_pipeline_candidate", invalid_candidate)
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    recorder = BufferingRecorder()
    try:
        with require_stage_entry() as entered, pytest.raises(PipelineCommitError) as caught:
            await _prepare(proposal, context, recorder=recorder)
        assert caught.value.code == "ARGUMENT_ERROR"
        assert str(caught.value) == original.safe_message
        assert caught.value.__cause__ is original
        assert caught.value.invocation is None and caught.value.dispatch is None
        assert recorder.invocations == ()
    finally:
        operations.release(context)


class _RejectCompletePolicy(PolicyCatalogView):
    def validate_composition_state(self, state: CompositionState) -> ProfileAwareValidationResult:
        from elspeth.web.composer.state import ValidationEntry, ValidationSummary

        validation = state.validate()
        if state.sources:
            validation = ValidationSummary(
                is_valid=False,
                errors=(
                    ValidationEntry(
                        component="policy:final",
                        message="Current policy refuses this complete composition.",
                        severity="high",
                        error_code="profile_complete_state_rejected",
                    ),
                ),
            )
        return ProfileAwareValidationResult(authored_state=state, executable_state=state, policy_findings=(), validation=validation)


@pytest.mark.asyncio
async def test_equal_content_with_failed_authored_validation_remains_validation_failure(proposal: _Proposal) -> None:
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        accepted = await _prepare(proposal, context)
        refusing_policy = _RejectCompletePolicy.for_trained_operator(create_catalog_service(), proposal.snapshot)
        recorder = BufferingRecorder()
        with pytest.raises(PipelineCommitError) as caught:
            await _prepare(
                replace(proposal, policy=refusing_policy), context, current_state=accepted.result.updated_state, recorder=recorder
            )
        assert caught.value.code == "VALIDATION_FAILED"
        assert recorder.invocations == ()
    finally:
        operations.release(context)


@pytest.mark.asyncio
async def test_commit_refuses_candidate_with_unsettled_prompt_file(proposal: _Proposal, monkeypatch: pytest.MonkeyPatch) -> None:
    original = pipeline_commit.build_set_pipeline_candidate

    def unsettled(*args: Any, **kwargs: Any) -> Any:
        entered()
        candidate = original(*args, **kwargs)
        return replace(candidate, prepared_prompt_blobs=(("node:classify.options.prompt_template", object()),))

    monkeypatch.setattr(pipeline_commit, "build_set_pipeline_candidate", unsettled)
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        with require_stage_entry() as entered, pytest.raises(PipelineCommitError) as caught:
            await _prepare(proposal, context)
        assert caught.value.code == "VALIDATION_FAILED"
    finally:
        operations.release(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["source", "outputs"])
async def test_real_candidate_malformed_arguments_are_safe_argument_failure(proposal: _Proposal, field: str) -> None:
    arguments = deep_thaw(proposal.authority.proposal.pipeline)
    arguments[field] = f"PRIVATE-INVALID-{field.upper()}"
    authority = replace(
        proposal.authority,
        row=replace(proposal.authority.row, tool_arguments_hash=composer_authority_hash(arguments)),
        proposal=PipelineProposal.create(pipeline=arguments, base=AbsentBase(), repair_count=0, skill_hash=stable_hash("test-skill")),
    )
    operations = proposal.service.session_operation_authority
    context = operations.acquire(
        session_id=proposal.authority.row.session_id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id=proposal.service.session_operation_owner_instance_id,
        lease_seconds=300,
    )
    try:
        recorder = BufferingRecorder()
        if field == "source":
            # Source review metadata is admitted before building the candidate.
            with pytest.raises(AuditIntegrityError, match="Malformed stored proposal reviews") as damaged:
                await _prepare(replace(proposal, authority=authority), context, recorder=recorder)
            assert damaged.value.damaged_session_state
            assert type(damaged.value.__cause__) is ValueError
            assert str(damaged.value.__cause__) == "Invalid stored source"
            assert "PRIVATE" not in str(damaged.value)
            assert recorder.invocations == ()
            return
        with pytest.raises(PipelineCommitError) as caught:
            await _prepare(replace(proposal, authority=authority), context, recorder=recorder)
        assert caught.value.code == "ARGUMENT_ERROR"
        assert type(caught.value.__cause__) is ToolArgumentError
        assert "PRIVATE" not in str(caught.value)
        assert recorder.invocations == ()
    finally:
        operations.release(context)
