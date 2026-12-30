from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import delete, event, func, insert, select, update
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.audit import BufferingRecorder, finish_plugin_crash, finish_success
from elspeth.web.composer.authority_hashing import composer_authority_canonical_json, composer_authority_hash
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.pipeline_commit import (
    PipelineCommitConfig,
    PipelineCommitError,
    PipelineCommitMismatchError,
    PipelineDispatchAuditBinding,
    prepare_pipeline_proposal_commit,
)
from elspeth.web.composer.pipeline_planner import PipelinePlanResult
from elspeth.web.composer.pipeline_proposal import (
    AbsentBase,
    PipelineProposal,
    PresentBase,
    owned_composition_state_authority,
    owned_composition_state_review_arguments,
)
from elspeth.web.composer.redaction import redact_tool_call_arguments, semantic_redacted_pipeline_arguments_hash
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    chat_messages_table,
    composition_proposals_table,
    composition_states_table,
    proposal_events_table,
    sessions_table,
)
from elspeth.web.sessions.proposal_authority import (
    PipelineDispatchEnvelopeIndex,
    _persisted_pipeline_dispatch_content_hashes,
    _pipeline_audit_payload_hash,
)
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    StaleComposeStateError,
    TrustModeAutoCommitRevokedError,
)
from elspeth.web.sessions.routes._helpers import _persist_tool_invocations
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.proposal_admission import admitted, stand_in_admission
from tests.helpers.session_fences import acquire_operation_context, fenced_operation_context
from tests.helpers.stage_entry import require_stage_entry
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


@pytest.fixture
def service() -> SessionServiceImpl:
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    return FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))


def _insert_session(service: SessionServiceImpl, session_id: UUID) -> None:
    now = datetime.now(UTC)
    with service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Pipeline lifecycle",
                trust_mode="explicit_approve",
                density_default="high",
                created_at=now,
                updated_at=now,
            )
        )


def _pipeline() -> dict[str, object]:
    return {"sources": {}, "nodes": [], "edges": [], "outputs": []}


def _state_data(*, composer_meta: dict[str, object] | None = None) -> CompositionStateData:
    return CompositionStateData(
        sources={},
        nodes=(),
        edges=(),
        outputs=(),
        metadata_={"name": "Untitled Pipeline", "description": ""},
        is_valid=True,
        validation_errors=(),
        composer_meta=composer_meta,
    )


def _state_content_hash(state: CompositionStateData) -> str:
    return composer_authority_hash(
        {
            "sources": state.sources,
            "nodes": state.nodes,
            "edges": state.edges,
            "outputs": state.outputs,
            "metadata": state.metadata_,
        }
    )


def _pipeline_dispatch_result(*, pipeline_content_hash: str) -> dict[str, object]:
    return {
        "success": True,
        "validation": {
            "is_valid": True,
            "errors": [],
            "warnings": [],
            "suggestions": [],
            "semantic_contracts": [],
            "graph_repair_suggestions": [],
        },
        "affected_nodes": [],
        "version": 1,
        "pipeline_content_hash_schema": "composer.pipeline-dispatch-result.v1",
        "pipeline_content_hash": pipeline_content_hash,
    }


def _plan(base: AbsentBase | PresentBase | None = None, *, pipeline: dict[str, object] | None = None) -> PipelinePlanResult:
    if base is None:
        base = AbsentBase()
    return PipelinePlanResult(
        proposal=PipelineProposal.create(
            pipeline=_pipeline() if pipeline is None else pipeline,
            base=base,
            repair_count=0,
            skill_hash=stable_hash("skill"),
        ),
        tool_call_id="planner-terminal-call",
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
    )


def _runnable_pipeline(tmp_path, session_id: UUID) -> dict[str, object]:
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "options": {
                "path": str(tmp_path / "blobs" / str(session_id) / "input.csv"),
                "schema": {"mode": "observed"},
            },
            "on_validation_failure": "discard",
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "rows",
                "plugin": "json",
                "options": {
                    "path": str(tmp_path / "outputs" / str(session_id) / "result.jsonl"),
                    "schema": {"mode": "observed"},
                    "format": "jsonl",
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
    }


def _runnable_plan(tmp_path, session_id: UUID) -> PipelinePlanResult:
    return PipelinePlanResult(
        proposal=PipelineProposal.create(
            pipeline=_runnable_pipeline(tmp_path, session_id),
            base=AbsentBase(),
            repair_count=0,
            skill_hash=stable_hash("skill"),
        ),
        tool_call_id="planner-terminal-call",
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
    )


def _runnable_owned_state_plan(tmp_path, session_id: UUID) -> PipelinePlanResult:
    public = _runnable_pipeline(tmp_path, session_id)
    source = public["source"]
    outputs = public["outputs"]
    assert type(source) is dict
    assert type(outputs) is list
    state = CompositionState.from_dict(
        {
            "version": 2,
            "sources": {"source": source},
            "nodes": public["nodes"],
            "edges": public["edges"],
            "outputs": [
                {
                    "name": output["sink_name"],
                    "plugin": output["plugin"],
                    "options": output["options"],
                    "on_write_failure": output["on_write_failure"],
                }
                for output in outputs
            ],
            "metadata": {"name": "Owned pipeline", "description": "Lossless private authority"},
        }
    )
    authority = owned_composition_state_authority(state)
    return PipelinePlanResult(
        proposal=PipelineProposal.create(
            pipeline=authority,
            base=AbsentBase(),
            repair_count=0,
            skill_hash=stable_hash("skill"),
        ),
        tool_call_id="owned-terminal-call",
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
    )


def _redacted_pipeline(pipeline: dict[str, object]) -> dict[str, object]:
    return redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry())


async def _create(service: SessionServiceImpl, session_id: UUID, plan: PipelinePlanResult, *, arguments: dict[str, object] | None = None):
    return await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph", "validation"),
        arguments_redacted_json=_redacted_pipeline(_pipeline() if arguments is None else arguments),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )


async def _persist_dispatch(
    service: SessionServiceImpl,
    session_id: UUID,
    *,
    tool_call_id: str = "planner-terminal-call",
) -> PipelineDispatchAuditBinding:
    audit = begin_dispatch(
        tool_call_id,
        "set_pipeline",
        _pipeline(),
        version_before=1,
        actor="user:alice",
    )
    invocation = finish_success(
        audit,
        result_payload=_pipeline_dispatch_result(
            pipeline_content_hash=_state_content_hash(_state_data()),
        ),
        version_after=1,
    )
    # P4-D6 family A2b: the dispatch audit rows are fenced session writes, so
    # the helper holds the turn's COMPOSE operation across them.
    async with service._call_context(session_id, SessionOperationKind.COMPOSE) as compose_context:
        bindings = await _persist_tool_invocations(
            service,
            session_id,
            (admitted(invocation, session_id),),
            None,
            plugin_crash_pending=False,
            session_operation_context=compose_context,
        )
    assert len(bindings) == 1
    return bindings[0]


async def _persist_failed_dispatch(
    service: SessionServiceImpl,
    session_id: UUID,
    *,
    tool_call_id: str = "planner-terminal-call",
) -> None:
    audit = begin_dispatch(
        tool_call_id,
        "set_pipeline",
        _pipeline(),
        version_before=1,
        actor="user:alice",
    )
    async with service._call_context(session_id, SessionOperationKind.COMPOSE) as compose_context:
        await _persist_tool_invocations(
            service,
            session_id,
            (finish_plugin_crash(audit, exc=RuntimeError("redacted")),),
            None,
            plugin_crash_pending=False,
            session_operation_context=compose_context,
        )


def _settlement_kwargs(session_id: UUID, proposal_id: UUID, plan: PipelinePlanResult, binding: PipelineDispatchAuditBinding):
    return {
        "session_id": session_id,
        "proposal_id": proposal_id,
        "draft_hash": plan.proposal.draft_hash,
        "state": _state_data(),
        "candidate_content_hash": _state_content_hash(_state_data()),
        "executor_content_hash": _state_content_hash(_state_data()),
        "final_composer_metadata": None,
        "dispatch": binding,
        "actor": "user:alice",
    }


def _dispatch_audit_row(service: SessionServiceImpl, session_id: UUID, tool_call_id: str) -> tuple[str, dict[str, object]]:
    with service._engine.begin() as conn:
        rows = conn.execute(
            select(chat_messages_table).where(chat_messages_table.c.session_id == str(session_id), chat_messages_table.c.role == "audit")
        ).all()
    matches = []
    for row in rows:
        assert row.tool_calls is not None and len(row.tool_calls) == 1
        envelope = deep_thaw(row.tool_calls[0])
        assert type(envelope) is dict
        if envelope["_kind"] != "audit":
            continue
        invocation = envelope["invocation"]
        assert type(invocation) is dict
        if invocation["tool_call_id"] != tool_call_id:
            continue
        assert row.writer_principal == "compose_loop"
        assert invocation["tool_name"] == "set_pipeline" and invocation["status"] == "success"
        assert row.content == invocation["result_canonical"]
        binding = PipelineDispatchAuditBinding.from_persisted_envelope(envelope)
        assert binding.tool_call_id == tool_call_id
        matches.append((row.id, envelope))
    assert len(matches) == 1
    return matches[0]


def _replace_audit_envelope(service: SessionServiceImpl, session_id: UUID, message_id: str, envelope: dict[str, object]) -> None:
    with service._engine.begin() as conn:
        rows_before = conn.execute(
            select(chat_messages_table.c.id, chat_messages_table.c.tool_calls).where(chat_messages_table.c.session_id == str(session_id))
        ).all()
        updated = conn.execute(
            update(chat_messages_table)
            .where(chat_messages_table.c.id == message_id, chat_messages_table.c.session_id == str(session_id))
            .values(tool_calls=[envelope])
        )
        assert updated.rowcount == 1
        rows_after = conn.execute(
            select(chat_messages_table.c.id, chat_messages_table.c.tool_calls).where(chat_messages_table.c.session_id == str(session_id))
        ).all()
    before = {row.id: deep_thaw(row.tool_calls) for row in rows_before}
    after = {row.id: deep_thaw(row.tool_calls) for row in rows_after}
    assert after[message_id] == [envelope]
    assert {key: value for key, value in before.items() if key != message_id} == {
        key: value for key, value in after.items() if key != message_id
    }


async def _persist_cloned_audit_envelope(
    service: SessionServiceImpl,
    session_id: UUID,
    envelope: dict[str, object],
) -> None:
    await service.add_message(
        session_id,
        role="audit",
        content="set_pipeline: success",
        tool_calls=[envelope],
        writer_principal="compose_loop",
    )


@pytest.mark.asyncio
async def test_dispatch_audit_tamper_targets_public_row_and_preserves_private_siblings(service: SessionServiceImpl) -> None:
    first_session, second_session = uuid4(), uuid4()
    for session_id in (first_session, second_session):
        _insert_session(service, session_id)
        await _persist_dispatch(service, session_id)
    first_id, first = _dispatch_audit_row(service, first_session, "planner-terminal-call")
    second_id, second = _dispatch_audit_row(service, second_session, "planner-terminal-call")
    assert first_id != second_id
    with service._engine.begin() as conn:
        siblings = conn.execute(
            select(chat_messages_table.c.tool_calls, chat_messages_table.c.created_at).where(
                chat_messages_table.c.session_id == str(first_session), chat_messages_table.c.role == "audit"
            )
        ).all()
    assert len(siblings) == 2
    assert {row.tool_calls[0]["_kind"] for row in siblings} == {"audit", "composer_diagnostic_evidence"}
    assert len({row.created_at for row in siblings}) == 1
    first["_kind"] = "assistant_tool_call"
    _replace_audit_envelope(service, first_session, first_id, first)
    assert _dispatch_audit_row(service, second_session, "planner-terminal-call") == (second_id, second)


@pytest.mark.asyncio
async def test_atomic_pipeline_settlement_inserts_state_terminal_event_and_row_together(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    final_meta = {"surface": "freeform", "draft_hash": plan.proposal.draft_hash}

    settled = await service.settle_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        state=_state_data(),
        candidate_content_hash=_state_content_hash(_state_data()),
        executor_content_hash=_state_content_hash(_state_data()),
        final_composer_metadata=final_meta,
        dispatch=binding,
        actor="user:alice",
    )

    assert settled.proposal.status == "committed"
    assert settled.proposal.committed_state_id == settled.state.id
    assert settled.state.composer_meta == final_meta
    events = await service.list_proposal_events(session_id)
    assert [event.event_type for event in events] == ["proposal.created", "proposal.accepted"]
    from elspeth.web.sessions.pipeline_settlement_payloads import PipelineAcceptedEvidence

    assert isinstance(events[-1].payload, PipelineAcceptedEvidence)
    with service._engine.connect() as conn:
        terminal = conn.execute(
            select(proposal_events_table.c.payload).where(proposal_events_table.c.id == str(events[-1].id))
        ).scalar_one()
    assert terminal == events[-1].payload.model_dump(mode="json", by_alias=True)
    assert set(terminal) == {
        "schema",
        "tool_call_id",
        "tool_name",
        "status",
        "outcome",
        "draft_hash",
        "committed_state_id",
        "committed_state_content_hash",
        "final_composer_metadata_hash",
        "dispatch",
        "creation_composer_operation",
        "settlement_composer_operation",
        "review_cohort",
        "final_state_id",
        "final_state_content_hash",
        "transition_assistant",
    }
    assert terminal["schema"] == "pipeline_proposal_accepted.v2"
    assert terminal["dispatch"] == binding.to_dict()
    assert terminal["creation_composer_operation"] is None
    assert terminal["settlement_composer_operation"] is None
    assert terminal["review_cohort"] == []
    assert terminal["final_state_id"] == str(settled.state.id)
    assert terminal["final_state_content_hash"] == terminal["committed_state_content_hash"]
    assert terminal["transition_assistant"] is None


@pytest.mark.asyncio
async def test_settlement_required_trust_mode_fails_closed_when_revoked(service: SessionServiceImpl) -> None:
    """A trust-mode downgrade durable before settlement blocks auto-commit.

    Regression for the commit-boundary half of elspeth-01d4c6e683: the
    staging-time re-read narrowed the TOCTOU window but the minted
    ``PipelineCommitIntent`` still executed later with no trust check at
    the commit boundary. ``required_trust_mode`` re-verifies the session's
    trust mode INSIDE the settlement write transaction — the same
    per-session write lock ``update_composer_preferences`` serialises on —
    so a durable downgrade always lands the proposal on the review path.
    """
    session_id = uuid4()
    _insert_session(service, session_id)  # trust_mode="explicit_approve"
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = _settlement_kwargs(session_id, row.id, plan, binding)

    with pytest.raises(TrustModeAutoCommitRevokedError):
        await service.settle_pipeline_composition_proposal(**kwargs, required_trust_mode="auto_commit")

    # The settlement transaction records the non-terminal revocation before
    # surfacing the exception: no published state or terminal event, and the
    # proposal remains pending for review.
    with service._engine.connect() as conn:
        assert conn.execute(select(composition_proposals_table.c.status)).scalar_one() == "pending"
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0
        assert (
            conn.execute(
                select(func.count()).select_from(proposal_events_table).where(proposal_events_table.c.event_type == "proposal.accepted")
            ).scalar_one()
            == 0
        )
    events = await service.list_proposal_events(session_id)
    assert [item.event_type for item in events] == ["proposal.created", "auto_commit.revoked"]
    assert events[-1].actor == "user:alice"
    assert dict(events[-1].payload) == {
        "required_trust_mode": "auto_commit",
        "current_trust_mode": "explicit_approve",
    }

    # Manual review approval (no trust requirement) of the same proposal
    # still succeeds — explicit approval is valid in either trust mode.
    settled = await service.settle_pipeline_composition_proposal(**kwargs)
    assert settled.proposal.status == "committed"


@pytest.mark.asyncio
async def test_auto_commit_revocation_leaves_a_durable_proposal_event(service: SessionServiceImpl) -> None:
    """The blocked auto-commit is audit-recorded exactly once across retries.

    The dispatch tool row persists BEFORE the settlement transaction, so the
    settlement transaction writes the non-terminal ``auto_commit.revoked``
    event carrying the trust facts before surfacing
    ``TrustModeAutoCommitRevokedError``. An exact retry reuses that event;
    the proposal stays pending and reviewable.
    """
    session_id = uuid4()
    _insert_session(service, session_id)  # trust_mode="explicit_approve"
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = _settlement_kwargs(session_id, row.id, plan, binding)

    with pytest.raises(TrustModeAutoCommitRevokedError):
        await service.settle_pipeline_composition_proposal(**kwargs, required_trust_mode="auto_commit")
    with pytest.raises(TrustModeAutoCommitRevokedError):
        await service.settle_pipeline_composition_proposal(**kwargs, required_trust_mode="auto_commit")

    events = await service.list_proposal_events(session_id)
    assert [item.event_type for item in events] == ["proposal.created", "auto_commit.revoked"]
    assert events[-1].proposal_id == row.id
    assert events[-1].actor == "user:alice"
    assert dict(events[-1].payload) == {
        "required_trust_mode": "auto_commit",
        "current_trust_mode": "explicit_approve",
    }

    # Non-terminal: the recorded block does not strand the proposal —
    # manual review approval of the same proposal still succeeds.
    settled = await service.settle_pipeline_composition_proposal(**kwargs)
    assert settled.proposal.status == "committed"


@pytest.mark.asyncio
async def test_auto_commit_revocation_rejects_unknown_trust_mode_vocabulary(service: SessionServiceImpl) -> None:
    # Offensive guard: the payload mirrors the sessions.trust_mode CHECK
    # vocabulary; a value outside it is a programmer error, not a row.
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = _settlement_kwargs(session_id, row.id, plan, binding)

    with pytest.raises(ValueError, match="required_trust_mode"):
        await service.settle_pipeline_composition_proposal(
            **kwargs,
            required_trust_mode="invalid_mode",
        )
    assert [item.event_type for item in await service.list_proposal_events(session_id)] == ["proposal.created"]


@pytest.mark.asyncio
async def test_settlement_required_trust_mode_commits_when_authority_holds(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    await service.update_composer_preferences(
        session_id,
        trust_mode="auto_commit",
        density_default="high",
        actor="user:alice",
    )
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = _settlement_kwargs(session_id, row.id, plan, binding)

    settled = await service.settle_pipeline_composition_proposal(**kwargs, required_trust_mode="auto_commit")
    assert settled.proposal.status == "committed"


@pytest.mark.asyncio
async def test_settlement_exact_retry_ignores_trust_mode_downgrade(service: SessionServiceImpl) -> None:
    """A downgrade AFTER the commit is durable must not block the exact retry.

    The trust check guards only the pending->committed transition; the
    committed-replay branch returns the already-durable result so a client
    retrying a crashed response is not stranded by a later downgrade.
    """
    session_id = uuid4()
    _insert_session(service, session_id)
    await service.update_composer_preferences(
        session_id,
        trust_mode="auto_commit",
        density_default="high",
        actor="user:alice",
    )
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = _settlement_kwargs(session_id, row.id, plan, binding)
    settled = await service.settle_pipeline_composition_proposal(**kwargs, required_trust_mode="auto_commit")
    assert settled.proposal.status == "committed"

    await service.update_composer_preferences(
        session_id,
        trust_mode="explicit_approve",
        density_default="high",
        actor="user:alice",
    )

    retried = await service.settle_pipeline_composition_proposal(**kwargs, required_trust_mode="auto_commit")
    assert retried.proposal.status == "committed"
    assert retried.state.id == settled.state.id


@pytest.mark.asyncio
async def test_atomic_pipeline_settlement_exact_retry_returns_same_state_and_event(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = {
        "session_id": session_id,
        "proposal_id": row.id,
        "draft_hash": plan.proposal.draft_hash,
        "state": _state_data(),
        "candidate_content_hash": _state_content_hash(_state_data()),
        "executor_content_hash": _state_content_hash(_state_data()),
        "final_composer_metadata": None,
        "dispatch": binding,
        "actor": "user:alice",
    }

    first = await service.settle_pipeline_composition_proposal(**kwargs)
    second = await service.settle_pipeline_composition_proposal(**kwargs)

    assert second == first
    with service._engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 1
        assert (
            conn.execute(
                select(func.count()).select_from(proposal_events_table).where(proposal_events_table.c.event_type == "proposal.accepted")
            ).scalar_one()
            == 1
        )


@pytest.mark.asyncio
async def test_atomic_pipeline_settlement_exact_retry_rejects_tampered_terminal_event_pointer(
    service: SessionServiceImpl,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = {
        "session_id": session_id,
        "proposal_id": row.id,
        "draft_hash": plan.proposal.draft_hash,
        "state": _state_data(),
        "candidate_content_hash": _state_content_hash(_state_data()),
        "executor_content_hash": _state_content_hash(_state_data()),
        "final_composer_metadata": None,
        "dispatch": binding,
        "actor": "user:alice",
    }
    await service.settle_pipeline_composition_proposal(**kwargs)
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(audit_event_id=str(uuid4()))
        )

    with pytest.raises(AuditIntegrityError, match="terminal event"):
        await service.settle_pipeline_composition_proposal(**kwargs)


@pytest.mark.asyncio
async def test_absent_base_conflicts_when_first_state_appears_before_settlement(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    await service.save_composition_state(session_id, _state_data(), provenance="session_seed")

    with pytest.raises(StaleComposeStateError):
        await service.settle_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            state=_state_data(),
            candidate_content_hash=_state_content_hash(_state_data()),
            executor_content_hash=_state_content_hash(_state_data()),
            final_composer_metadata=None,
            dispatch=binding,
            actor="user:alice",
        )
    assert (await service.list_composition_proposals(session_id))[0].status == "pending"


@pytest.mark.asyncio
async def test_present_base_conflicts_on_same_content_new_state_id(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    base_record = await service.save_composition_state(session_id, _state_data(), provenance="session_seed")
    base = PresentBase(state_id=base_record.id, composition_content_hash=_state_content_hash(_state_data()))
    plan = _plan(base)
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    await service.save_composition_state(session_id, _state_data(), provenance="session_seed")

    with pytest.raises(StaleComposeStateError):
        await service.settle_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            state=_state_data(),
            candidate_content_hash=_state_content_hash(_state_data()),
            executor_content_hash=_state_content_hash(_state_data()),
            final_composer_metadata=None,
            dispatch=binding,
            actor="user:alice",
        )


@pytest.mark.asyncio
async def test_settlement_rolls_back_state_event_and_status_when_interrupted_after_insert(
    service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    original = service._insert_composition_state

    def interrupt_after_insert(*args, **kwargs):
        entered()
        original(*args, **kwargs)
        raise RuntimeError("settlement interruption")

    monkeypatch.setattr(service, "_insert_composition_state", interrupt_after_insert)
    with require_stage_entry() as entered, pytest.raises(RuntimeError, match="settlement interruption"):
        await service.settle_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            state=_state_data(),
            candidate_content_hash=_state_content_hash(_state_data()),
            executor_content_hash=_state_content_hash(_state_data()),
            final_composer_metadata=None,
            dispatch=binding,
            actor="user:alice",
        )

    with service._engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0
        assert (
            conn.execute(
                select(func.count()).select_from(proposal_events_table).where(proposal_events_table.c.event_type == "proposal.accepted")
            ).scalar_one()
            == 0
        )
        assert conn.execute(select(composition_proposals_table.c.status)).scalar_one() == "pending"


@pytest.mark.asyncio
async def test_settlement_stamps_application_time_under_the_lock_not_at_request_entry(
    service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The applied timestamp must describe the committing transaction.

    A settlement that waits on the session lock must not record a time from
    before the transaction it commits in. The clock is advanced exactly when
    the lock is taken, so a pre-lock capture is distinguishable from a
    post-lock one without depending on wall-clock timing.
    """
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)

    before_lock = datetime(2026, 8, 2, 12, 0, 0, tzinfo=UTC)
    after_lock = datetime(2026, 8, 2, 12, 0, 30, tzinfo=UTC)
    clock = {"now": before_lock}
    monkeypatch.setattr(service, "_now", lambda: clock["now"])
    original_lock = service._session_write_lock

    def advance_clock_on_lock(conn, session_id_arg):
        clock["now"] = after_lock
        return original_lock(conn, session_id_arg)

    monkeypatch.setattr(service, "_session_write_lock", advance_clock_on_lock)

    settled = await service.settle_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        state=_state_data(),
        candidate_content_hash=_state_content_hash(_state_data()),
        executor_content_hash=_state_content_hash(_state_data()),
        final_composer_metadata=None,
        dispatch=binding,
        actor="user:alice",
    )

    assert settled.proposal.status == "committed"
    with service._engine.begin() as conn:
        accepted_at = conn.execute(
            select(proposal_events_table.c.created_at).where(proposal_events_table.c.event_type == "proposal.accepted")
        ).scalar_one()
        state_at = conn.execute(select(composition_states_table.c.created_at)).scalar_one()
    # SQLite hands back naive datetimes; compare on the same footing.
    expected = after_lock.replace(tzinfo=None)
    assert accepted_at.replace(tzinfo=None) == expected, "the accepted event was stamped before the settling transaction acquired the lock"
    assert state_at.replace(tzinfo=None) == expected, "the committed state was stamped before the settling transaction acquired the lock"


@pytest.mark.asyncio
async def test_settlement_fails_closed_when_the_pending_cas_matches_no_row(
    service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero-row pending CAS must abort, not report a terminalization that never happened.

    The status guard on the authority row reads a snapshot taken earlier in
    the transaction; the ``WHERE status == 'pending'`` predicate on the
    settling UPDATE is what actually closes that window. If its rowcount is
    ignored, a proposal that left ``pending`` under the caller is reported
    settled while the row still carries the other writer's terminal status.
    """
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    original = service._insert_composition_state

    def terminalize_before_cas(conn, /, **kwargs):
        entered()
        state_id = original(conn, **kwargs)
        # Same connection, so this lands inside the settling transaction and
        # is exactly what the CAS predicate exists to detect.
        conn.execute(update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(status="rejected"))
        return state_id

    monkeypatch.setattr(service, "_insert_composition_state", terminalize_before_cas)

    with require_stage_entry() as entered, pytest.raises(AuditIntegrityError, match="pending"):
        await service.settle_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            state=_state_data(),
            candidate_content_hash=_state_content_hash(_state_data()),
            executor_content_hash=_state_content_hash(_state_data()),
            final_composer_metadata=None,
            dispatch=binding,
            actor="user:alice",
        )

    with service._engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0
        assert (
            conn.execute(
                select(func.count()).select_from(proposal_events_table).where(proposal_events_table.c.event_type == "proposal.accepted")
            ).scalar_one()
            == 0
        )
        assert conn.execute(select(composition_proposals_table.c.status)).scalar_one() == "pending"


@pytest.mark.asyncio
async def test_settlement_rejects_missing_or_tampered_durable_dispatch_audit(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    envelope["invocation"]["arguments_hash"] = "0" * 64
    _replace_audit_envelope(service, session_id, message_id, envelope)

    with pytest.raises(AuditIntegrityError, match="dispatch audit"):
        await service.settle_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            state=_state_data(),
            candidate_content_hash=_state_content_hash(_state_data()),
            executor_content_hash=_state_content_hash(_state_data()),
            final_composer_metadata=None,
            dispatch=binding,
            actor="user:alice",
        )


@pytest.mark.asyncio
async def test_settlement_rejects_unrelated_successful_dispatch_call_id(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id, tool_call_id="unrelated-call")

    with pytest.raises(AuditIntegrityError, match="tool call"):
        await service.settle_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            state=_state_data(),
            candidate_content_hash=_state_content_hash(_state_data()),
            executor_content_hash=_state_content_hash(_state_data()),
            final_composer_metadata=None,
            dispatch=binding,
            actor="user:alice",
        )


@pytest.mark.asyncio
async def test_settlement_rejects_concurrent_successes_for_same_proposal_call_id(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    state_hash = _state_content_hash(_state_data())
    first_audit = begin_dispatch(plan.tool_call_id, "set_pipeline", _pipeline(), version_before=1, actor="user:alice")
    second_audit = begin_dispatch(plan.tool_call_id, "set_pipeline", _pipeline(), version_before=1, actor="user:alice")
    first = finish_success(
        first_audit,
        result_payload=_pipeline_dispatch_result(pipeline_content_hash=state_hash),
        version_after=1,
    )
    second = finish_success(
        second_audit,
        result_payload=_pipeline_dispatch_result(pipeline_content_hash=state_hash),
        version_after=1,
    )
    # P4-D6 family A2b: both racing writers belong to ONE turn, so they share
    # the one COMPOSE operation that turn holds — the race under test is
    # between the two dispatch records, not between two operations.
    async with service._call_context(session_id, SessionOperationKind.COMPOSE) as compose_context:
        persisted = await asyncio.gather(
            _persist_tool_invocations(
                service,
                session_id,
                (admitted(first, session_id),),
                None,
                plugin_crash_pending=False,
                session_operation_context=compose_context,
            ),
            _persist_tool_invocations(
                service,
                session_id,
                (admitted(second, session_id),),
                None,
                plugin_crash_pending=False,
                session_operation_context=compose_context,
            ),
        )
    binding = persisted[0][0]

    with pytest.raises(AuditIntegrityError, match=r"duplicate|exactly one|one durable|does not match"):
        await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["wrong_tool", "unknown_status", "arguments_hash", "result_canonical"])
async def test_settlement_rejects_malformed_or_mismatched_success_for_same_call_id(
    service: SessionServiceImpl,
    corruption: str,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    _message_id, malformed = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    invocation = malformed["invocation"]
    assert type(invocation) is dict
    if corruption == "wrong_tool":
        invocation["tool_name"] = "inspect_pipeline"
    elif corruption == "unknown_status":
        invocation["status"] = "not-a-status"
    elif corruption == "arguments_hash":
        invocation["arguments_hash"] = "0" * 64
    else:
        invocation["result_canonical"] = "{"
    await _persist_cloned_audit_envelope(service, session_id, malformed)

    with pytest.raises(AuditIntegrityError):
        await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))


@pytest.mark.asyncio
async def test_pipeline_dispatch_recovery_rejects_noncanonical_json_representation(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    await _persist_dispatch(service, session_id)
    message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    invocation = envelope["invocation"]
    assert type(invocation) is dict
    result_canonical = invocation["result_canonical"]
    assert type(result_canonical) is str
    noncanonical = f" {result_canonical}"
    invocation["result_canonical"] = noncanonical
    invocation["result_hash"] = hashlib.sha256(noncanonical.encode("utf-8")).hexdigest()
    _replace_audit_envelope(service, session_id, message_id, envelope)
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )

    with pytest.raises(AuditIntegrityError, match="canonical representation"):
        await service.get_pipeline_dispatch_recovery(authority=authority)


@pytest.mark.asyncio
async def test_pipeline_dispatch_recovery_rejects_duplicate_json_object_key(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    await _persist_dispatch(service, session_id)
    message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    invocation = envelope["invocation"]
    assert type(invocation) is dict
    arguments_canonical = invocation["arguments_canonical"]
    assert type(arguments_canonical) is str
    assert arguments_canonical.count('"sources":{}') == 1
    duplicate_key = arguments_canonical.replace(
        '"sources":{}',
        '"sources":{},"sources":{}',
        1,
    )
    invocation["arguments_canonical"] = duplicate_key
    invocation["arguments_hash"] = hashlib.sha256(duplicate_key.encode("utf-8")).hexdigest()
    _replace_audit_envelope(service, session_id, message_id, envelope)
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )

    with pytest.raises(AuditIntegrityError, match="duplicate JSON object key"):
        await service.get_pipeline_dispatch_recovery(authority=authority)


@pytest.mark.parametrize(
    "arguments",
    [
        {"__elspeth_canonical_type__": {"literal": True}},
        {"outer": {"__elspeth_canonical_type__": {"literal": True}}},
    ],
    ids=["top_level", "nested"],
)
def test_pipeline_dispatch_binding_round_trips_reserved_mapping(
    arguments: dict[str, object],
) -> None:
    arguments_canonical = canonical_json(arguments)
    result_canonical = canonical_json({"success": True})
    admission = stand_in_admission("set_pipeline", uuid4())
    assert '"__elspeth_canonical_type__":{"literal":true}' in arguments_canonical
    assert '"entries":[' not in arguments_canonical
    arguments_hash = hashlib.sha256(arguments_canonical.encode("utf-8")).hexdigest()
    authority_arguments_canonical = composer_authority_canonical_json(arguments)
    authority_arguments_hash = hashlib.sha256(authority_arguments_canonical.encode("utf-8")).hexdigest()
    result_hash = hashlib.sha256(result_canonical.encode("utf-8")).hexdigest()
    invocation: dict[str, object] = {
        "admission_reference": admission.reference,
        "tool_call_id": "reserved-mapping-call",
        "tool_name": "set_pipeline",
        "status": ComposerToolStatus.SUCCESS.value,
        "version_before": 1,
        "version_after": 2,
        "arguments_canonical": arguments_canonical,
        "arguments_hash": arguments_hash,
        "authority_arguments_canonical": authority_arguments_canonical,
        "authority_arguments_hash": authority_arguments_hash,
        "result_canonical": result_canonical,
        "result_hash": result_hash,
        "result_variant": "completed",
        "display_result_variant": "completed",
        "error_class": None,
        "error_message": None,
        "started_at": "2026-05-04T00:00:00+00:00",
        "finished_at": "2026-05-04T00:00:00+00:00",
        "latency_ms": 0,
        "actor": "test",
        "cache_hit": False,
        "error_category": None,
        "strict_sent": None,
        "wire_conformant": None,
    }
    envelope = {"_kind": "audit", "invocation": invocation}

    binding = PipelineDispatchAuditBinding.from_persisted_envelope(envelope)

    assert binding.admission_reference == admission.reference
    assert binding.tool_call_id == "reserved-mapping-call"
    assert binding.tool_name == "set_pipeline"
    assert binding.status is ComposerToolStatus.SUCCESS
    assert binding.arguments_hash == authority_arguments_hash
    assert binding.arguments_hash == semantic_redacted_pipeline_arguments_hash(arguments)
    assert binding.result_hash == result_hash


def test_pipeline_dispatch_binding_refuses_pre_upgrade_stored_text() -> None:
    arguments_canonical = (
        '{"__elspeth_canonical_type__":"mapping","entries":[{"key":"__elspeth_canonical_type__","value":{"literal":true}}]}'
    )
    pre_upgrade_hash = "a87b90e83d104a5fdabd58720c274ce0cf9fd1660ab73256931fb24c4bf18ff2"
    result_canonical = '{"success":true}'
    envelope: dict[str, object] = {
        "_kind": "audit",
        "invocation": {
            "tool_call_id": "stored-mapping-call",
            "tool_name": "set_pipeline",
            "status": ComposerToolStatus.SUCCESS.value,
            "version_before": 1,
            "version_after": 2,
            "arguments_canonical": arguments_canonical,
            "arguments_hash": pre_upgrade_hash,
            "authority_arguments_canonical": arguments_canonical,
            "authority_arguments_hash": pre_upgrade_hash,
            "result_canonical": result_canonical,
            "result_hash": hashlib.sha256(result_canonical.encode("utf-8")).hexdigest(),
        },
    }

    with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
        PipelineDispatchAuditBinding.from_persisted_envelope(envelope)


def test_pre_upgrade_raw_reserved_mapping_hash_differs_from_stored_hash() -> None:
    pre_upgrade_hash = "a87b90e83d104a5fdabd58720c274ce0cf9fd1660ab73256931fb24c4bf18ff2"
    current_hash = "5530f965a45087df67e62bf18589bca5b4fd045e219e534dc4db0d27b4eec4b4"
    assert semantic_redacted_pipeline_arguments_hash({"__elspeth_canonical_type__": {"literal": True}}) == current_hash
    assert current_hash != pre_upgrade_hash


@pytest.mark.asyncio
async def test_settlement_refuses_pre_upgrade_hash_for_reserved_mapping(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    arguments = {
        **_pipeline(),
        "nodes": [
            {
                "id": "n1",
                "options": {},
                "node_type": "gate",
                "on_error": "discard",
                "input": "rows",
                "routes": {"__elspeth_canonical_type__": "out"},
            }
        ],
    }
    pre_upgrade_hash = "b2f1ffb6dd946b9b0dd02292441f555a7efbac294813f7c2362140e18a35a6b1"
    plan = _plan(pipeline=arguments)
    row = await _create(service, session_id, plan, arguments=arguments)
    binding = PipelineDispatchAuditBinding(
        tool_call_id=plan.tool_call_id,
        tool_name="set_pipeline",
        status=ComposerToolStatus.SUCCESS,
        arguments_hash=pre_upgrade_hash,
        result_hash="a" * 64,
        admission_reference="00000000-0000-4000-8000-000000000000",
    )

    with pytest.raises(AuditIntegrityError, match="arguments do not match"):
        await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))

    current_hash = "398c2095fdb85a4586d69ccda160b70733b28080051935a74a69f253ff66d472"
    assert semantic_redacted_pipeline_arguments_hash(_redacted_pipeline(arguments)) == current_hash
    assert current_hash != pre_upgrade_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("kind_corruption", ["missing", "wrong"])
@pytest.mark.parametrize("operation", ["settlement", "recovery", "committed_reload", "rejected_reload"])
async def test_same_call_success_with_corrupt_audit_kind_fails_closed(
    service: SessionServiceImpl,
    kind_corruption: str,
    operation: str,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    _message_id, malformed = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    if kind_corruption == "missing":
        malformed.pop("_kind")
    else:
        malformed["_kind"] = "assistant_tool_call"

    if operation == "settlement":
        await _persist_cloned_audit_envelope(service, session_id, malformed)
        with pytest.raises(AuditIntegrityError):
            await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))
    elif operation == "recovery":
        await _persist_cloned_audit_envelope(service, session_id, malformed)
        authority = await service.get_authoritative_pipeline_proposal(
            session_id=session_id,
            proposal_id=row.id,
        )
        with pytest.raises(AuditIntegrityError):
            await service.get_pipeline_dispatch_recovery(authority=authority)
    elif operation == "committed_reload":
        await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))
        await _persist_cloned_audit_envelope(service, session_id, malformed)
        with pytest.raises(AuditIntegrityError):
            await service.get_authoritative_pipeline_proposal(
                session_id=session_id,
                proposal_id=row.id,
            )
    else:
        await service.reject_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            reason="candidate_executor_mismatch",
            dispatch=binding,
            actor="system:pipeline-commit",
        )
        await _persist_cloned_audit_envelope(service, session_id, malformed)
        with pytest.raises(AuditIntegrityError):
            await service.get_authoritative_pipeline_proposal(
                session_id=session_id,
                proposal_id=row.id,
            )


@pytest.mark.asyncio
async def test_unrelated_non_audit_envelope_remains_ignored_for_settlement(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    _message_id, unrelated = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    unrelated["_kind"] = "assistant_tool_call"
    invocation = unrelated["invocation"]
    assert type(invocation) is dict
    invocation["tool_call_id"] = "unrelated-call"
    await _persist_cloned_audit_envelope(service, session_id, unrelated)

    settled = await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))

    assert settled.proposal.status == "committed"


@pytest.mark.asyncio
async def test_failed_dispatch_then_one_success_remains_recoverable(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    await _persist_failed_dispatch(service, session_id)
    binding = await _persist_dispatch(service, session_id)

    settled = await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))

    assert settled.proposal.status == "committed"


@pytest.mark.asyncio
async def test_committed_retry_rejects_duplicate_successful_dispatch_evidence(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    kwargs = _settlement_kwargs(session_id, row.id, plan, binding)
    await service.settle_pipeline_composition_proposal(**kwargs)
    _message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    await _persist_cloned_audit_envelope(service, session_id, envelope)

    with pytest.raises(AuditIntegrityError, match=r"duplicated|duplicate|one durable"):
        await service.settle_pipeline_composition_proposal(**kwargs)


@pytest.mark.asyncio
async def test_rejection_rejects_duplicate_successful_dispatch_evidence(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)
    _message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    await _persist_cloned_audit_envelope(service, session_id, envelope)

    with pytest.raises(AuditIntegrityError, match=r"exactly one|duplicate"):
        await service.reject_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            reason="candidate_executor_mismatch",
            dispatch=binding,
            actor="system:pipeline-commit",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["operator_rejected", "no_change"])
async def test_pipeline_rejection_uses_closed_versioned_reason_and_is_exactly_idempotent(service: SessionServiceImpl, reason: str) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)

    first = await service.reject_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        reason=reason,
        dispatch=None,
        actor="user:alice",
    )
    second = await service.reject_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        reason=reason,
        dispatch=None,
        actor="user:alice",
    )

    assert first == second
    assert first.status == "rejected"
    events = await service.list_proposal_events(session_id)
    assert events[-1].payload == {
        "schema": "pipeline_proposal_rejected.v1",
        "tool_call_id": plan.tool_call_id,
        "tool_name": "set_pipeline",
        "status": "rejected",
        "outcome": "rejected" if reason == "operator_rejected" else "failed",
        "reason_code": reason,
        "draft_hash": plan.proposal.draft_hash,
        "dispatch": None,
    }
    reloaded = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=row.id)
    assert reloaded.row.status == "rejected"
    with pytest.raises((TypeError, ValueError, AuditIntegrityError)):
        await service.reject_pipeline_composition_proposal(
            session_id=session_id,
            proposal_id=row.id,
            draft_hash=plan.proposal.draft_hash,
            reason="operator said no because RAW FREE TEXT",
            dispatch=None,
            actor="user:alice",
        )


@pytest.mark.asyncio
async def test_pipeline_request_cancelled_rejection_is_closed_failed_and_dispatch_free(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)

    rejected = await service.reject_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        reason="request_cancelled",
        dispatch=None,
        actor="system:auto_reject_request_cancelled",
    )

    assert rejected.status == "rejected"
    assert rejected.committed_state_id is None
    terminal = (await service.list_proposal_events(session_id))[-1]
    assert terminal.event_type == "proposal.rejected"
    assert terminal.actor == "system:auto_reject_request_cancelled"
    assert terminal.payload == {
        "schema": "pipeline_proposal_rejected.v1",
        "tool_call_id": plan.tool_call_id,
        "tool_name": "set_pipeline",
        "status": "rejected",
        "outcome": "failed",
        "reason_code": "request_cancelled",
        "draft_hash": plan.proposal.draft_hash,
        "dispatch": None,
    }
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    assert authority.row.status == "rejected"
    with service._engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0


@pytest.mark.asyncio
async def test_pipeline_rejection_exact_retry_rejects_tampered_terminal_event_pointer(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    kwargs = {
        "session_id": session_id,
        "proposal_id": row.id,
        "draft_hash": plan.proposal.draft_hash,
        "reason": "operator_rejected",
        "dispatch": None,
        "actor": "user:alice",
    }
    await service.reject_pipeline_composition_proposal(**kwargs)
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(audit_event_id=str(uuid4()))
        )

    with pytest.raises(AuditIntegrityError, match="terminal binding"):
        await service.reject_pipeline_composition_proposal(**kwargs)


async def _reload_canonical_proposal(
    service: SessionServiceImpl,
    session_id: UUID,
    proposal_id: UUID,
    accessor: str,
) -> None:
    if accessor == "get":
        await service.get_authoritative_composition_proposal(
            session_id=session_id,
            proposal_id=proposal_id,
        )
    else:
        await service.list_composition_proposals(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("accessor", ["get", "list"])
async def test_pending_canonical_reload_rejects_terminal_event(
    service: SessionServiceImpl,
    accessor: str,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    with service._engine.begin() as conn:
        conn.execute(
            insert(proposal_events_table).values(
                id=str(uuid4()),
                session_id=str(session_id),
                proposal_id=str(row.id),
                event_type="proposal.rejected",
                actor="tamper",
                payload={"status": "rejected"},
                created_at=datetime.now(UTC),
            )
        )

    with pytest.raises(AuditIntegrityError, match="pending"):
        await _reload_canonical_proposal(service, session_id, row.id, accessor)


@pytest.mark.asyncio
@pytest.mark.parametrize("accessor", ["get", "list"])
async def test_pending_canonical_reload_rejects_non_creation_event_pointer(
    service: SessionServiceImpl,
    accessor: str,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(audit_event_id=str(uuid4()))
        )

    with pytest.raises(AuditIntegrityError, match="pending"):
        await _reload_canonical_proposal(service, session_id, row.id, accessor)


@pytest.mark.asyncio
@pytest.mark.parametrize("accessor", ["get", "list"])
@pytest.mark.parametrize("corruption", ["missing", "duplicate", "tampered", "pointer"])
async def test_rejected_canonical_reload_fails_closed_on_terminal_corruption(
    service: SessionServiceImpl,
    accessor: str,
    corruption: str,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    await service.reject_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        reason="operator_rejected",
        dispatch=None,
        actor="user:alice",
    )
    with service._engine.begin() as conn:
        terminal = conn.execute(
            select(proposal_events_table)
            .where(proposal_events_table.c.proposal_id == str(row.id))
            .where(proposal_events_table.c.event_type == "proposal.rejected")
        ).one()
        if corruption == "missing":
            conn.execute(delete(proposal_events_table).where(proposal_events_table.c.id == terminal.id))
        elif corruption == "duplicate":
            conn.execute(
                insert(proposal_events_table).values(
                    id=str(uuid4()),
                    session_id=terminal.session_id,
                    proposal_id=terminal.proposal_id,
                    event_type=terminal.event_type,
                    actor=terminal.actor,
                    payload=deep_thaw(terminal.payload),
                    created_at=datetime.now(UTC),
                )
            )
        elif corruption == "tampered":
            payload = deep_thaw(terminal.payload)
            assert type(payload) is dict
            payload["draft_hash"] = "0" * 64
            conn.execute(update(proposal_events_table).where(proposal_events_table.c.id == terminal.id).values(payload=payload))
        else:
            conn.execute(
                update(composition_proposals_table)
                .where(composition_proposals_table.c.id == str(row.id))
                .values(audit_event_id=str(uuid4()))
            )

    with pytest.raises(AuditIntegrityError, match="rejected"):
        await _reload_canonical_proposal(service, session_id, row.id, accessor)


@pytest.mark.asyncio
async def test_pipeline_candidate_executor_mismatch_rejection_binds_dispatch_and_publishes_no_state(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _plan()
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id)

    rejected = await service.reject_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        reason="candidate_executor_mismatch",
        dispatch=binding,
        actor="system:pipeline-commit",
    )

    assert rejected.status == "rejected"
    with service._engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0
    terminal = (await service.list_proposal_events(session_id))[-1].payload
    assert terminal["outcome"] == "failed"
    assert terminal["reason_code"] == "candidate_executor_mismatch"
    assert terminal["dispatch"] == binding.to_dict()


def test_dispatch_binding_is_closed_and_success_only() -> None:
    binding = PipelineDispatchAuditBinding(
        tool_call_id="call",
        tool_name="set_pipeline",
        status=ComposerToolStatus.SUCCESS,
        arguments_hash="a" * 64,
        result_hash="b" * 64,
        admission_reference="00000000-0000-4000-8000-000000000000",
    )
    assert set(binding.to_dict()) == {"tool_call_id", "tool_name", "status", "arguments_hash", "result_hash", "admission_reference"}
    with pytest.raises((TypeError, ValueError, AuditIntegrityError)):
        PipelineDispatchAuditBinding(
            tool_call_id="call",
            tool_name="set_pipeline",
            status=ComposerToolStatus.PLUGIN_CRASH,
            arguments_hash="a" * 64,
            result_hash="b" * 64,
            admission_reference="00000000-0000-4000-8000-000000000000",
        )


@pytest.mark.asyncio
async def test_prepare_pipeline_commit_revalidates_and_audits_exact_arguments_without_settlement(
    service: SessionServiceImpl,
    tmp_path,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _runnable_plan(tmp_path, session_id)
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph", "validation"),
        arguments_redacted_json=_redacted_pipeline(_runnable_pipeline(tmp_path, session_id)),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    recorder = BufferingRecorder()
    current = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)

    async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
        prepared = await prepare_pipeline_proposal_commit(
            authority=authority,
            current_state=current,
            current_state_id=None,
            policy_catalog=policy,
            plugin_snapshot=snapshot,
            config=PipelineCommitConfig(
                data_dir=str(tmp_path),
                session_engine=service._engine,
                session_operation_context=proposal_context,
                session_operation_authority=service.session_operation_authority,
                secret_service=None,
                user_id="alice",
                user_message_content=None,
                max_blob_storage_per_session_bytes=1_000_000,
                runtime_preflight=None,
                timeout_seconds=5.0,
            ),
            recorder=recorder,
            actor="user:alice",
        )

    assert prepared.dispatch.tool_call_id == plan.tool_call_id
    assert prepared.dispatch.arguments_hash == stable_hash(plan.proposal.pipeline)
    assert prepared.candidate_content_hash == prepared.executor_content_hash
    assert len(recorder.invocations) == 1
    assert await service.get_current_state(session_id) is None
    assert (await service.list_composition_proposals(session_id))[0].status == "pending"


@pytest.mark.asyncio
async def test_prepare_pipeline_commit_accepts_server_canonical_review_rows_in_preflight_and_audited_execution(
    service: SessionServiceImpl,
    tmp_path,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    pipeline = _runnable_pipeline(tmp_path, session_id)
    pipeline["source"]["options"]["interpretation_requirements"] = [
        {
            "id": "trusted-source-review",
            "kind": "invented_source",
            "user_term": "inline_source_data",
            "status": "pending",
            "draft": "Review the generated source rows.",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
    ]
    plan = PipelinePlanResult(
        proposal=PipelineProposal.create(
            pipeline=pipeline,
            base=AbsentBase(),
            repair_count=0,
            skill_hash=stable_hash("skill"),
        ),
        tool_call_id="planner-terminal-call",
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
    )
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph", "validation"),
        arguments_redacted_json=_redacted_pipeline(pipeline),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    recorder = BufferingRecorder()
    current = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)

    async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
        prepared = await prepare_pipeline_proposal_commit(
            authority=authority,
            current_state=current,
            current_state_id=None,
            policy_catalog=policy,
            plugin_snapshot=snapshot,
            config=PipelineCommitConfig(
                data_dir=str(tmp_path),
                session_engine=service._engine,
                session_operation_context=proposal_context,
                session_operation_authority=service.session_operation_authority,
                secret_service=None,
                user_id="alice",
                user_message_content=None,
                max_blob_storage_per_session_bytes=1_000_000,
                runtime_preflight=None,
                timeout_seconds=5.0,
            ),
            recorder=recorder,
            actor="user:alice",
        )

    requirement = prepared.result.updated_state.sources["source"].options["interpretation_requirements"][0]
    assert requirement["id"] == "trusted-source-review"
    assert requirement["status"] == "pending"
    assert prepared.candidate_content_hash == prepared.executor_content_hash
    assert len(recorder.invocations) == 1


@pytest.mark.asyncio
async def test_prepare_pipeline_commit_runs_blocking_policy_validation_off_event_loop(
    service: SessionServiceImpl,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _runnable_plan(tmp_path, session_id)
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph",),
        arguments_redacted_json=_redacted_pipeline(_runnable_pipeline(tmp_path, session_id)),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    original_validate = policy.validate_composition_state
    started = threading.Event()
    release = threading.Event()
    validation_thread_ids: list[int] = []
    event_loop_thread_id = threading.get_ident()

    def blocking_validate(state: CompositionState):
        validation_thread_ids.append(threading.get_ident())
        started.set()
        release.wait(timeout=0.4)
        return original_validate(state)

    monkeypatch.setattr(policy, "validate_composition_state", blocking_validate)
    async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
        task = asyncio.create_task(
            prepare_pipeline_proposal_commit(
                authority=authority,
                current_state=CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1),
                current_state_id=None,
                policy_catalog=policy,
                plugin_snapshot=snapshot,
                config=PipelineCommitConfig(
                    data_dir=str(tmp_path),
                    session_engine=service._engine,
                    session_operation_context=proposal_context,
                    session_operation_authority=service.session_operation_authority,
                    secret_service=None,
                    user_id="alice",
                    user_message_content=None,
                    max_blob_storage_per_session_bytes=1_000_000,
                    runtime_preflight=None,
                    timeout_seconds=2.0,
                ),
                recorder=BufferingRecorder(),
                actor="user:alice",
            )
        )
        for _ in range(50):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        assert not task.done()
        assert validation_thread_ids == [validation_thread_ids[0]]
        assert validation_thread_ids[0] != event_loop_thread_id
        release.set()

        await task


@pytest.mark.asyncio
async def test_prepare_pipeline_commit_bounds_owned_blob_source_db_without_blocking_event_loop(
    service: SessionServiceImpl,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.composer.reviewed_source_authority import resolve_owned_composition_source_authority as original_resolver

    session_id = uuid4()
    _insert_session(service, session_id)
    with fenced_operation_context(service._engine, session_id, operation_kind=SessionOperationKind.CREATE) as create_context:
        blob = await BlobServiceImpl(service._engine, tmp_path).create_blob(
            session_id,
            "reviewed.csv",
            b"value\nreviewed\n",
            "text/csv",
            session_operation_context=create_context,
            origin=UserRequest(),
        )
    source_options = {
        "schema": {"fields": ["value: str"], "mode": "flexible"},
        "path": f"blob:{blob.id}",
        "delimiter": ",",
        "encoding": "utf-8",
    }
    output_options = {
        "schema": {"mode": "observed"},
        "path": "outputs/reviewed.json",
        "collision_policy": "auto_increment",
        "mode": "write",
    }
    state = CompositionState.from_dict(
        {
            "version": 2,
            "sources": {
                "source": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": source_options,
                }
            },
            "nodes": [],
            "edges": [],
            "outputs": [
                {
                    "name": "rows",
                    "plugin": "json",
                    "options": output_options,
                    "on_write_failure": "discard",
                }
            ],
            "metadata": {"name": "Owned blob source", "description": ""},
        }
    )
    plan = PipelinePlanResult(
        proposal=PipelineProposal.create(
            pipeline=owned_composition_state_authority(state),
            base=AbsentBase(),
            repair_count=0,
            skill_hash=stable_hash("planner skill"),
        ),
        tool_call_id="owned-source-terminal-call",
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
    )
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Use the owned blob source.",
        rationale="Requested by the operator.",
        affects=("source",),
        arguments_redacted_json=redact_tool_call_arguments(
            "set_pipeline",
            owned_composition_state_review_arguments(plan.proposal.pipeline),
            telemetry=NoopRedactionTelemetry(),
        ),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)

    import elspeth.web.composer.pipeline_commit as commit_module

    loop = asyncio.get_running_loop()
    event_loop_thread_id = threading.get_ident()
    database_entered = asyncio.Event()
    heartbeat_seen = asyncio.Event()
    resolver_finished = asyncio.Event()
    resolver_started = threading.Event()
    release_database = threading.Event()
    outer_watchdog_expired = threading.Event()
    database_thread_ids: list[int] = []
    original_connect = service._engine.connect
    outer_failure_watchdog_seconds = 5.0

    def delayed_connect():
        database_thread_ids.append(threading.get_ident())
        loop.call_soon_threadsafe(database_entered.set)
        if not release_database.wait(timeout=outer_failure_watchdog_seconds):
            outer_watchdog_expired.set()
            raise AssertionError("outer test watchdog expired before the delayed database connection was released")
        return original_connect()

    def tracked_resolver(*args, **kwargs):
        resolver_started.set()
        try:
            return original_resolver(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(resolver_finished.set)

    async def heartbeat() -> None:
        await database_entered.wait()
        heartbeat_seen.set()

    async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
        monkeypatch.setattr(service._engine, "connect", delayed_connect)
        monkeypatch.setattr(commit_module, "resolve_owned_composition_source_authority", tracked_resolver)
        heartbeat_task = asyncio.create_task(heartbeat())
        prepare_task = asyncio.create_task(
            prepare_pipeline_proposal_commit(
                authority=authority,
                current_state=CompositionState(
                    source=None,
                    nodes=(),
                    edges=(),
                    outputs=(),
                    metadata=PipelineMetadata(),
                    version=1,
                ),
                current_state_id=None,
                policy_catalog=policy,
                plugin_snapshot=snapshot,
                config=PipelineCommitConfig(
                    data_dir=str(tmp_path),
                    session_engine=service._engine,
                    session_operation_context=proposal_context,
                    session_operation_authority=service.session_operation_authority,
                    secret_service=None,
                    user_id="alice",
                    user_message_content=None,
                    max_blob_storage_per_session_bytes=1_000_000,
                    runtime_preflight=None,
                    timeout_seconds=0.2,
                ),
                recorder=BufferingRecorder(),
                actor="user:alice",
            )
        )
        try:
            await asyncio.wait_for(database_entered.wait(), timeout=outer_failure_watchdog_seconds)
            await asyncio.wait_for(heartbeat_seen.wait(), timeout=outer_failure_watchdog_seconds)
            await asyncio.wait_for(heartbeat_task, timeout=outer_failure_watchdog_seconds)
            assert not release_database.is_set()
            with pytest.raises(PipelineCommitError, match="timed out") as exc_info:
                await asyncio.wait_for(
                    asyncio.shield(prepare_task),
                    timeout=outer_failure_watchdog_seconds,
                )
            assert exc_info.value.code == "TIMEOUT"
            assert not release_database.is_set()
        finally:
            release_database.set()
            try:
                if resolver_started.is_set():
                    # Keep the selector ticking while the cancelled caller's
                    # worker drains, as run_sync_in_worker does during admission.
                    async with asyncio.timeout(outer_failure_watchdog_seconds):
                        while not resolver_finished.is_set():
                            await asyncio.sleep(0.01)
            finally:
                for task in (heartbeat_task, prepare_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(heartbeat_task, prepare_task, return_exceptions=True)

        assert resolver_finished.is_set()
        assert not outer_watchdog_expired.is_set()
        assert len(database_thread_ids) == 1
        assert database_thread_ids[0] != event_loop_thread_id


@pytest.mark.asyncio
async def test_prepare_pipeline_commit_uses_one_total_timeout_budget(
    service: SessionServiceImpl,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import Future
    from functools import partial

    from elspeth.web import async_workers
    from elspeth.web.required_executor import InvocationReservation, RequiredExecutorGenerationCustodian

    actual_futures: list[Future[object]] = []
    reservations: list[InvocationReservation | None] = []
    submission_states: list[tuple[bool, bool]] = []
    submitted = asyncio.Event()
    physically_done = asyncio.Event()
    loop = asyncio.get_running_loop()
    baseline = async_workers.outstanding_admissions()
    original_submit = async_workers._submit_shared

    async def observe_submit(callable_, *args, **kwargs):
        actual = await original_submit(callable_, *args, **kwargs)
        if isinstance(callable_, partial) and callable_.func in (slow_validate, slow_candidate):
            assert isinstance(actual, Future)
            generation = async_workers._GENERATION_CUSTODIAN
            assert isinstance(generation, RequiredExecutorGenerationCustodian)
            with generation.submission_lock:
                matching = [reservation for reservation in generation.reservations.values() if reservation.future is actual]
                assert len(matching) <= 1
                reservation = matching[0] if matching else None
                if reservation is None:
                    assert actual.done(), "live invocation lost its actual reservation"
                else:
                    assert reservation.ticket is None
                    assert reservation.future is actual
            submission_states.append((actual.running(), actual.done()))
            actual_futures.append(actual)
            reservations.append(reservation)
            actual.add_done_callback(lambda _completed: loop.call_soon_threadsafe(physically_done.set))
            submitted.set()
        return actual

    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _runnable_plan(tmp_path, session_id)
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph",),
        arguments_redacted_json=_redacted_pipeline(_runnable_pipeline(tmp_path, session_id)),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    original_validate = policy.validate_composition_state
    baseline_state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    delayed_validator_states = []
    delayed_candidate_states = []
    candidate_entered = asyncio.Event()
    release_candidate = threading.Event()
    stage_budgets = []

    class BudgetClock:
        elapsed = 0.0

        def time(self):
            return self.elapsed

    clock = BudgetClock()

    class BudgetAsyncio:
        """Control only preparation's clock; workers and cancellation stay real."""

        def get_running_loop(self):
            return clock

        async def wait_for(self, awaitable, *, timeout):
            stage_budgets.append(timeout)
            if len(stage_budgets) == 1:
                result = await asyncio.wait_for(awaitable, timeout=60)
                # Catalogue speed cannot decide which stage times out.
                clock.elapsed = 6.0
                return result
            task = asyncio.create_task(awaitable)
            try:
                await asyncio.wait_for(candidate_entered.wait(), timeout=60)
                # Expire the candidate's wait only after its real worker starts.
                return await asyncio.wait_for(task, timeout=0)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def slow_validate(state: CompositionState):
        if state is baseline_state:
            delayed_validator_states.append(state)
        return original_validate(state)

    from elspeth.web.composer.tools.sessions import build_set_pipeline_candidate as original_candidate

    def slow_candidate(arguments, state, context, *, admission):
        delayed_candidate_states.append(state)
        loop.call_soon_threadsafe(candidate_entered.set)
        assert release_candidate.wait(timeout=90), "candidate release watchdog expired"
        return original_candidate(arguments, state, context, admission=admission)

    monkeypatch.setattr(policy, "validate_composition_state", slow_validate)
    monkeypatch.setattr("elspeth.web.composer.pipeline_commit.build_set_pipeline_candidate", slow_candidate)
    monkeypatch.setattr("elspeth.web.composer.pipeline_commit.asyncio", BudgetAsyncio())
    with monkeypatch.context() as physical_observer:
        physical_observer.setattr(async_workers, "_submit_shared", observe_submit)
        try:
            with pytest.raises(PipelineCommitError, match="timed out") as exc_info:
                async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
                    await prepare_pipeline_proposal_commit(
                        authority=authority,
                        current_state=baseline_state,
                        current_state_id=None,
                        policy_catalog=policy,
                        plugin_snapshot=snapshot,
                        config=PipelineCommitConfig(
                            data_dir=str(tmp_path),
                            session_engine=service._engine,
                            session_operation_context=proposal_context,
                            session_operation_authority=service.session_operation_authority,
                            secret_service=None,
                            user_id="alice",
                            user_message_content=None,
                            max_blob_storage_per_session_bytes=1_000_000,
                            runtime_preflight=None,
                            timeout_seconds=10.0,
                        ),
                        recorder=BufferingRecorder(),
                        actor="user:alice",
                    )

            assert exc_info.value.code == "TIMEOUT"
            assert submitted.is_set()
            assert stage_budgets == [10.0, 4.0]
            assert len(actual_futures) == 2
            assert not actual_futures[1].done()
            assert len(actual_futures) == len(reservations) == len(submission_states)
            for actual, reservation in zip(actual_futures, reservations, strict=True):
                if not actual.done():
                    assert reservation is not None and reservation.future is actual
                    assert reservation.held and not reservation.released
                    assert async_workers.outstanding_admissions() >= baseline + 1
                else:
                    assert not actual.cancelled()
        finally:
            release_candidate.set()
            for actual in actual_futures:
                # Keep the selector ticking while the cancelled caller's real
                # worker drains, as the physical resolver test above does.
                async with asyncio.timeout(60):
                    while not actual.done():
                        await asyncio.sleep(0.01)
                actual.result()
            if actual_futures:
                await asyncio.wait_for(physically_done.wait(), timeout=60)
        assert len(actual_futures) == 2
        assert len(actual_futures) == len(reservations)
        for actual, reservation in zip(actual_futures, reservations, strict=True):
            assert actual.done() and not actual.cancelled()
            if reservation is not None:
                assert reservation.released
        assert async_workers.outstanding_admissions() == baseline
        assert delayed_validator_states == [baseline_state]
        assert delayed_candidate_states == [baseline_state]
        assert len(actual_futures) == 2


@pytest.mark.asyncio
async def test_pipeline_commit_preserves_accepted_proposal_transform_nodes(
    service: SessionServiceImpl,
    tmp_path,
) -> None:
    """The accepted proposal graph reaches the executor with every transform intact."""
    from elspeth.web.blobs.service import BlobServiceImpl

    session_id = uuid4()
    _insert_session(service, session_id)
    with fenced_operation_context(service._engine, session_id, operation_kind=SessionOperationKind.CREATE) as create_context:
        blob = await BlobServiceImpl(service._engine, tmp_path).create_blob(
            session_id,
            "project_urls.csv",
            b"url\nhttps://example.gov.au/project-1.html\n",
            "text/csv",
            session_operation_context=create_context,
            origin=UserRequest(),
        )
    source_options = {
        "schema": {"fields": ["url: str"], "mode": "flexible"},
        "path": blob.storage_path,
        "delimiter": ",",
        "encoding": "utf-8",
    }
    output_options = {
        "schema": {"mode": "observed"},
        "path": "outputs/output.json",
        "collision_policy": "auto_increment",
        "mode": "write",
    }
    planner_pipeline = {
        "sources": {
            "source": {
                "plugin": "csv",
                "options": dict(source_options),
                "on_success": "raw_rows",
                "on_validation_failure": "discard",
            }
        },
        "nodes": [
            {
                "id": "scrape",
                "node_type": "transform",
                "plugin": "web_scrape",
                "input": "raw_rows",
                "on_success": "scraped",
                "on_error": "discard",
                "options": {
                    "schema": {"mode": "observed"},
                    "url_field": "url",
                    "content_field": "page_content",
                    "fingerprint_field": "page_fingerprint",
                    "http": {"abuse_contact": "noreply@dta.gov.au", "scraping_reason": "Integration test"},
                },
            },
            {
                "id": "summarise",
                "node_type": "transform",
                "plugin": "llm",
                "input": "scraped",
                "on_success": "summarised",
                "on_error": "discard",
                "options": {
                    "schema": {"mode": "observed"},
                    "provider": "openrouter",
                    "model": "anthropic/claude-sonnet-4.6",
                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    "system_prompt": "You summarise web pages. Reply with a short summary only.",
                    "prompt_template": "Summarise {{ row.page_content }}",
                    "required_input_fields": ["page_content"],
                },
            },
            {
                "id": "shape",
                "node_type": "transform",
                "plugin": "field_mapper",
                "input": "summarised",
                "on_success": "output",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, "mapping": {"page_content": "summary"}},
            },
        ],
        "edges": [],
        "outputs": [
            {"sink_name": "output", "plugin": "json", "options": dict(output_options), "on_write_failure": "discard"},
        ],
        "metadata": {"name": "Web content summary"},
    }
    finalized = planner_pipeline
    plan = PipelinePlanResult(
        proposal=PipelineProposal.create(
            pipeline=finalized,
            base=AbsentBase(),
            repair_count=0,
            skill_hash=stable_hash("planner skill"),
        ),
        tool_call_id="planner-terminal-call",
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
    )
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph", "validation"),
        arguments_redacted_json=_redacted_pipeline(finalized),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)

    async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
        prepared = await prepare_pipeline_proposal_commit(
            authority=authority,
            current_state=CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1),
            current_state_id=None,
            policy_catalog=policy,
            plugin_snapshot=snapshot,
            config=PipelineCommitConfig(
                data_dir=str(tmp_path),
                session_engine=service._engine,
                session_operation_context=proposal_context,
                session_operation_authority=service.session_operation_authority,
                secret_service=None,
                user_id="alice",
                user_message_content=None,
                max_blob_storage_per_session_bytes=1_000_000,
                runtime_preflight=None,
                timeout_seconds=10.0,
            ),
            recorder=BufferingRecorder(),
            actor="user:alice",
        )

    committed = prepared.result.updated_state
    assert [(node.id, node.node_type, node.plugin) for node in committed.nodes] == [
        ("scrape", "transform", "web_scrape"),
        ("summarise", "transform", "llm"),
        ("shape", "transform", "field_mapper"),
    ]
    routing = {node.id: (node.input, node.on_success) for node in committed.nodes}
    assert routing == {
        "scrape": ("raw_rows", "scraped"),
        "summarise": ("scraped", "summarised"),
        "shape": ("summarised", "output"),
    }
    assert set(committed.sources) == {"source"}
    assert [output.name for output in committed.outputs] == ["output"]
    assert prepared.candidate_content_hash == prepared.executor_content_hash


@pytest.mark.asyncio
async def test_prepare_pipeline_commit_detects_candidate_executor_mismatch_after_audited_dispatch(
    service: SessionServiceImpl,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _runnable_plan(tmp_path, session_id)
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph",),
        arguments_redacted_json=_redacted_pipeline(_runnable_pipeline(tmp_path, session_id)),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    recorder = BufferingRecorder()
    current = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)

    import elspeth.web.composer.pipeline_commit as commit_module

    original_execute = commit_module.execute_tool

    def mismatching_execute(*args, **kwargs):
        entered()
        result = original_execute(*args, **kwargs)
        return replace(
            result,
            updated_state=CompositionState(
                source=None,
                nodes=(),
                edges=(),
                outputs=(),
                metadata=PipelineMetadata(name="mismatch"),
                version=result.updated_state.version,
            ),
        )

    monkeypatch.setattr(commit_module, "execute_tool", mismatching_execute)
    with require_stage_entry() as entered, pytest.raises(PipelineCommitMismatchError):
        async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
            await prepare_pipeline_proposal_commit(
                authority=authority,
                current_state=current,
                current_state_id=None,
                policy_catalog=policy,
                plugin_snapshot=snapshot,
                config=PipelineCommitConfig(
                    data_dir=str(tmp_path),
                    session_engine=service._engine,
                    session_operation_context=proposal_context,
                    session_operation_authority=service.session_operation_authority,
                    secret_service=None,
                    user_id="alice",
                    user_message_content=None,
                    max_blob_storage_per_session_bytes=1_000_000,
                    runtime_preflight=None,
                    timeout_seconds=5.0,
                ),
                recorder=recorder,
                actor="user:alice",
            )

    assert len(recorder.invocations) == 1
    assert await service.get_current_state(session_id) is None


@pytest.mark.asyncio
async def test_owned_pipeline_executor_mismatch_binds_hash_and_supports_recovery_rejection(
    service: SessionServiceImpl,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    plan = _runnable_owned_state_plan(tmp_path, session_id)
    review_arguments = owned_composition_state_review_arguments(plan.proposal.pipeline)
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace the pipeline.",
        rationale="Requested by the operator.",
        affects=("graph",),
        arguments_redacted_json=redact_tool_call_arguments(
            "set_pipeline",
            review_arguments,
            telemetry=NoopRedactionTelemetry(),
        ),
        actor="composer-web:user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    authority = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    recorder = BufferingRecorder()
    current = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)

    import elspeth.web.composer.pipeline_commit as commit_module

    original_execute = commit_module.execute_tool

    def mismatching_execute(*args, **kwargs):
        entered()
        result = original_execute(*args, **kwargs)
        return replace(result, updated_state=replace(result.updated_state, metadata=PipelineMetadata(name="mismatch")))

    monkeypatch.setattr(commit_module, "execute_tool", mismatching_execute)
    with require_stage_entry() as entered, pytest.raises(PipelineCommitMismatchError) as exc_info:
        async with acquire_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as proposal_context:
            await prepare_pipeline_proposal_commit(
                authority=authority,
                current_state=current,
                current_state_id=None,
                policy_catalog=policy,
                plugin_snapshot=snapshot,
                config=PipelineCommitConfig(
                    data_dir=str(tmp_path),
                    session_engine=service._engine,
                    session_operation_context=proposal_context,
                    session_operation_authority=service.session_operation_authority,
                    secret_service=None,
                    user_id="alice",
                    user_message_content=None,
                    max_blob_storage_per_session_bytes=1_000_000,
                    runtime_preflight=None,
                    timeout_seconds=5.0,
                ),
                recorder=recorder,
                actor="user:alice",
            )

    mismatch = exc_info.value
    assert mismatch.invocation is not None
    assert mismatch.dispatch is not None
    result_payload = json.loads(mismatch.invocation.result_canonical or "null")
    assert result_payload["pipeline_content_hash_schema"] == "composer.pipeline-dispatch-result.v1"
    executor_content_hash = result_payload["pipeline_content_hash"]
    assert type(executor_content_hash) is str and len(executor_content_hash) == 64
    assert mismatch.dispatch.result_hash == stable_hash(result_payload)

    async with service._call_context(session_id, SessionOperationKind.COMPOSE) as compose_context:
        bindings = await _persist_tool_invocations(
            service,
            session_id,
            (mismatch.invocation,),
            None,
            plugin_crash_pending=False,
            session_operation_context=compose_context,
        )
    assert len(bindings) == 1
    persisted_binding = bindings[0]
    assert persisted_binding.tool_call_id == mismatch.dispatch.tool_call_id
    assert persisted_binding.status is ComposerToolStatus.SUCCESS
    recovery = await service.get_pipeline_dispatch_recovery(authority=authority)
    assert recovery is not None
    assert recovery.binding == persisted_binding
    assert recovery.executor_content_hash == executor_content_hash

    rejected = await service.reject_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        reason="candidate_executor_mismatch",
        dispatch=recovery.binding,
        actor="system:pipeline-commit",
    )
    assert rejected.status == "rejected"
    assert await service.get_current_state(session_id) is None
    terminal = (await service.list_proposal_events(session_id))[-1].payload
    assert terminal["reason_code"] == "candidate_executor_mismatch"
    assert terminal["dispatch"] == recovery.binding.to_dict()


async def _create_sparse_presence_dispatch(service: SessionServiceImpl, *, explicit_null: bool):
    session_id = uuid4()
    _insert_session(service, session_id)
    source = {"plugin": "csv", "on_success": "rows", "options": {}, "on_validation_failure": "discard"}
    if explicit_null:
        source["inline_blob"] = None
    pipeline = {"source": source, "nodes": [], "edges": [], "outputs": []}
    plan = replace(
        _plan(),
        proposal=PipelineProposal.create(
            pipeline=pipeline,
            base=AbsentBase(),
            repair_count=0,
            skill_hash=stable_hash("skill"),
        ),
    )
    display = _redacted_pipeline(pipeline)
    row = await service.create_pipeline_composition_proposal(
        session_id=session_id,
        plan=plan,
        summary="Replace pipeline",
        rationale="Requested",
        affects=("graph",),
        arguments_redacted_json=display,
        actor="user:alice",
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
    )
    invocation = finish_success(
        begin_dispatch(
            plan.tool_call_id, "set_pipeline", CustodySafeArguments.of_rewritten(pipeline), version_before=1, actor="user:alice"
        ),
        result_payload=_pipeline_dispatch_result(pipeline_content_hash=_state_content_hash(_state_data())),
        version_after=1,
    )
    async with service._call_context(session_id, SessionOperationKind.COMPOSE) as context:
        bindings = await _persist_tool_invocations(
            service,
            session_id,
            (admitted(invocation, session_id),),
            None,
            plugin_crash_pending=False,
            session_operation_context=context,
        )
    events = await service.list_proposal_events(session_id)
    assert deep_thaw(row.arguments_redacted_json) == display
    assert events[0].payload["audit_payload_hash"] == _pipeline_audit_payload_hash(
        summary=row.summary, rationale=row.rationale, affects=row.affects, arguments_redacted_json=display
    )
    with service._engine.begin() as conn:
        stored = conn.execute(
            select(composition_proposals_table.c.arguments_redacted_json).where(composition_proposals_table.c.id == str(row.id))
        ).scalar_one()
    assert stored == display
    _message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    audit_display = json.loads(envelope["invocation"]["arguments_canonical"])
    assert audit_display == display
    assert ("inline_blob" in display["source"]) is explicit_null
    return session_id, plan, row, bindings[0], display


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_null", [False, True])
@pytest.mark.parametrize("terminal", ["settle", "reject"])
async def test_sparse_presence_durable_recovery_and_terminal_retry(service: SessionServiceImpl, explicit_null: bool, terminal: str) -> None:
    session_id, plan, row, binding, display = await _create_sparse_presence_dispatch(service, explicit_null=explicit_null)
    authority = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=row.id)
    recovery = await service.get_pipeline_dispatch_recovery(authority=authority)
    assert recovery is not None
    assert recovery.binding == binding
    if terminal == "settle":
        first = await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))
        second = await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))
        assert first.state.id == second.state.id
    else:
        kwargs = {
            "session_id": session_id,
            "proposal_id": row.id,
            "draft_hash": plan.proposal.draft_hash,
            "reason": "candidate_executor_mismatch",
            "dispatch": binding,
            "actor": "system:pipeline-commit",
        }
        assert await service.reject_pipeline_composition_proposal(**kwargs) == await service.reject_pipeline_composition_proposal(**kwargs)
    events = await service.list_proposal_events(session_id)
    assert len(events) == 2
    assert events[0].payload["audit_payload_hash"] == _pipeline_audit_payload_hash(
        summary=row.summary, rationale=row.rationale, affects=row.affects, arguments_redacted_json=display
    )
    with service._engine.begin() as conn:
        assert (
            conn.execute(
                select(composition_proposals_table.c.arguments_redacted_json).where(composition_proposals_table.c.id == str(row.id))
            ).scalar_one()
            == display
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_null", [False, True])
@pytest.mark.parametrize("tamper", ["result_hash", "arguments_hash", "tool_call_id", "source_field"])
async def test_sparse_presence_recovery_rejects_tampered_audit(service: SessionServiceImpl, explicit_null: bool, tamper: str) -> None:
    session_id, plan, row, binding, _display = await _create_sparse_presence_dispatch(service, explicit_null=explicit_null)
    message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    invocation = envelope["invocation"]
    if tamper == "source_field":
        arguments = json.loads(invocation["arguments_canonical"])
        arguments["source"]["on_success"] = "different"
        invocation["arguments_canonical"] = canonical_json(arguments)
        invocation["arguments_hash"] = hashlib.sha256(invocation["arguments_canonical"].encode()).hexdigest()
        invocation["authority_arguments_canonical"] = composer_authority_canonical_json(arguments)
        invocation["authority_arguments_hash"] = hashlib.sha256(invocation["authority_arguments_canonical"].encode()).hexdigest()
    elif tamper == "tool_call_id":
        invocation[tamper] = "unrelated-call"
    else:
        invocation[tamper] = "0" * 64
    _replace_audit_envelope(service, session_id, message_id, envelope)
    with pytest.raises(AuditIntegrityError):
        await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))


# --- Fix 10: one chat_messages.tool_calls read per proposal list -----------------------------


def _is_tool_calls_history_read(statement: str) -> bool:
    normalized = " ".join(statement.split()).lower()
    return normalized.startswith("select chat_messages.tool_calls from chat_messages")


class _ToolCallsHistoryReads:
    """Count executed ``SELECT chat_messages.tool_calls`` statements on one engine."""

    def __init__(self, engine) -> None:
        self._engine = engine
        self.statements: list[str] = []

    def _record(self, _conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        self.statements.append(statement)

    def __enter__(self) -> _ToolCallsHistoryReads:
        event.listen(self._engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_exc: object) -> None:
        event.remove(self._engine, "before_cursor_execute", self._record)

    @property
    def history_reads(self) -> int:
        return sum(1 for statement in self.statements if _is_tool_calls_history_read(statement))


def test_tool_calls_history_read_matcher_is_controlled() -> None:
    # Positive: the exact statement shape SQLAlchemy compiles for the custody read.
    assert _is_tool_calls_history_read("SELECT chat_messages.tool_calls \nFROM chat_messages \nWHERE chat_messages.session_id = ?")
    # Negative: other chat_messages reads, and tool_calls mentioned elsewhere, must not count.
    assert not _is_tool_calls_history_read("SELECT chat_messages.id, chat_messages.tool_calls FROM chat_messages WHERE 1")
    assert not _is_tool_calls_history_read("SELECT composition_proposals.id FROM composition_proposals")
    assert not _is_tool_calls_history_read("SELECT count(*) FROM chat_messages WHERE chat_messages.tool_calls IS NOT NULL")


async def _commit_proposals(service: SessionServiceImpl, session_id: UUID, count: int) -> list[PipelineDispatchAuditBinding]:
    """Create, dispatch and commit ``count`` pipeline proposals in sequence on one session."""
    bindings: list[PipelineDispatchAuditBinding] = []
    base: AbsentBase | PresentBase = AbsentBase()
    for index in range(count):
        plan = replace(_plan(base), tool_call_id=f"planner-terminal-call-{index}")
        row = await _create(service, session_id, plan)
        binding = await _persist_dispatch(service, session_id, tool_call_id=plan.tool_call_id)
        settled = await service.settle_pipeline_composition_proposal(**_settlement_kwargs(session_id, row.id, plan, binding))
        assert settled.proposal.status == "committed"
        base = PresentBase(state_id=settled.state.id, composition_content_hash=_state_content_hash(_state_data()))
        bindings.append(binding)
    return bindings


@pytest.mark.asyncio
async def test_listing_committed_proposals_reads_tool_calls_history_once(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    bindings = await _commit_proposals(service, session_id, 3)

    with _ToolCallsHistoryReads(service._engine) as counter:
        listed = await service.list_composition_proposals(session_id)

    # Verdict parity: exact single matches are still accepted.
    assert [record.status for record in listed] == ["committed", "committed", "committed"]
    assert counter.history_reads == 1

    # Negative control: the pre-fix list shape, one unshared custody check per proposal on
    # one connection, is what the counter sees as N reads. A shared index is one read.
    sid = str(session_id)
    with _ToolCallsHistoryReads(service._engine) as unshared, service._engine.connect() as conn:
        for binding in bindings:
            assert len(_persisted_pipeline_dispatch_content_hashes(conn, session_id=sid, dispatch=binding)) == 1
    assert unshared.history_reads == len(bindings) == 3
    with _ToolCallsHistoryReads(service._engine) as shared, service._engine.connect() as conn:
        index = PipelineDispatchEnvelopeIndex(conn, session_id=sid)
        hashes = [
            _persisted_pipeline_dispatch_content_hashes(conn, session_id=sid, dispatch=binding, dispatch_index=index)
            for binding in bindings
        ]
    assert shared.history_reads == 1
    assert hashes == [(_state_content_hash(_state_data()),)] * 3


@pytest.mark.asyncio
async def test_listing_pending_proposals_reads_no_tool_calls_history(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    await _create(service, session_id, _plan())

    with _ToolCallsHistoryReads(service._engine) as counter:
        listed = await service.list_composition_proposals(session_id)

    assert [record.status for record in listed] == ["pending"]
    assert counter.history_reads == 0


@pytest.mark.asyncio
async def test_listing_refuses_duplicate_dispatch_evidence_with_shared_index(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    bindings = await _commit_proposals(service, session_id, 3)
    _message_id, envelope = _dispatch_audit_row(service, session_id, bindings[1].tool_call_id)
    await _persist_cloned_audit_envelope(service, session_id, envelope)

    with pytest.raises(AuditIntegrityError, match="committed pipeline proposal dispatch audit is missing or duplicated"):
        await service.list_composition_proposals(session_id)


@pytest.mark.asyncio
async def test_listing_refuses_mismatched_dispatch_result_with_shared_index(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    bindings = await _commit_proposals(service, session_id, 3)
    audit = begin_dispatch(bindings[2].tool_call_id, "set_pipeline", _pipeline(), version_before=1, actor="user:alice")
    mismatched = finish_success(audit, result_payload=_pipeline_dispatch_result(pipeline_content_hash="f" * 64), version_after=1)
    async with service._call_context(session_id, SessionOperationKind.COMPOSE) as compose_context:
        await _persist_tool_invocations(
            service,
            session_id,
            (admitted(mismatched, session_id),),
            None,
            plugin_crash_pending=False,
            session_operation_context=compose_context,
        )

    with pytest.raises(AuditIntegrityError, match="does not match the terminal binding"):
        await service.list_composition_proposals(session_id)


@pytest.mark.asyncio
async def test_rejected_dispatch_custody_reads_history_once_and_still_refuses_duplicates(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    _insert_session(service, session_id)
    await _commit_proposals(service, session_id, 2)
    current = await service.get_current_state(session_id)
    assert current is not None
    base = PresentBase(state_id=current.id, composition_content_hash=_state_content_hash(_state_data()))
    plan = replace(_plan(base), tool_call_id="planner-terminal-call-rejected")
    row = await _create(service, session_id, plan)
    binding = await _persist_dispatch(service, session_id, tool_call_id=plan.tool_call_id)
    await service.reject_pipeline_composition_proposal(
        session_id=session_id,
        proposal_id=row.id,
        draft_hash=plan.proposal.draft_hash,
        reason="candidate_executor_mismatch",
        dispatch=binding,
        actor="system:pipeline-commit",
    )

    with _ToolCallsHistoryReads(service._engine) as counter:
        listed = await service.list_composition_proposals(session_id)
    assert [record.status for record in listed] == ["committed", "committed", "rejected"]
    assert counter.history_reads == 1

    _message_id, envelope = _dispatch_audit_row(service, session_id, plan.tool_call_id)
    await _persist_cloned_audit_envelope(service, session_id, envelope)
    with pytest.raises(AuditIntegrityError, match="rejected pipeline proposal dispatch audit is missing or duplicated"):
        await service.list_composition_proposals(session_id)


def test_dispatch_envelope_index_refuses_a_foreign_transaction_or_session(service: SessionServiceImpl) -> None:
    session_id = str(uuid4())
    with service._engine.connect() as conn, service._engine.connect() as other:
        index = PipelineDispatchEnvelopeIndex(conn, session_id=session_id)
        assert index.envelopes_for(conn, session_id=session_id, tool_call_id="absent") == ()
        with pytest.raises(AuditIntegrityError, match="outside its transaction"):
            index.envelopes_for(other, session_id=session_id, tool_call_id="absent")
        with pytest.raises(AuditIntegrityError, match="outside its transaction"):
            index.envelopes_for(conn, session_id=str(uuid4()), tool_call_id="absent")
