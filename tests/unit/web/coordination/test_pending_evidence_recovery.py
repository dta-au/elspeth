"""Pending review evidence must survive contradictory reads and failed recovery intact."""

from dataclasses import replace

import pytest
from sqlalchemy import select, update
from tests.fixtures import composer_operation_store
from tests.helpers.proposal_admission import staged_admission
from tests.unit.web.coordination.test_graph_recovery_persistence import begin, finish
from tests.unit.web.sessions.test_interpretation_events_service import _llm_node

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.graph_recovery import GraphRecoveryIntent
from elspeth.web.composer.state import NodeSpec
from elspeth.web.sessions.graph_recovery import checkpoint_data, empty_recovery_state
from elspeth.web.sessions.models import (
    chat_messages_table,
    composition_proposals_table,
    composition_states_table,
    interpretation_events_table,
    proposal_events_table,
)
from elspeth.web.sessions.protocol import CompositionStateData

operation_store = composer_operation_store.operation_store


async def _pending_review(store, running):
    _engine, _repository, _authority, service, sid = store
    context = running.session_operation_context
    head = await service.save_composition_state(
        sid,
        CompositionStateData(nodes=[_llm_node()], metadata_={"name": "Review", "description": ""}),
        provenance="tool_call",
        session_operation_context=context,
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=sid,
            composition_state_id=head.id,
            affected_node_id="llm_transform_1",
            tool_call_id="review-1",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="concise",
            model_identifier="synthetic/model",
            model_version="synthetic-v1",
            provider="synthetic",
            composer_skill_hash="a" * 64,
            session_operation_context=context,
        )
    ).event
    assert event.choice is InterpretationChoice.PENDING
    assert event.arguments_hash is None and event.hash_domain_version is None
    assert [row.id for row in await service.list_interpretation_events(sid, status="pending")] == [event.id]
    return event


@pytest.mark.asyncio
async def test_pending_record_refuses_complete_resolution_hash(operation_store):
    running, _admission = await begin(operation_store)
    event = await _pending_review(operation_store, running)
    with pytest.raises(ValueError, match="hash"):
        replace(event, arguments_hash="b" * 64, hash_domain_version="v2")


@pytest.mark.asyncio
async def test_pending_reader_refuses_complete_resolution_hash(operation_store):
    engine, _repository, _authority, service, sid = operation_store
    running, _admission = await begin(operation_store)
    event = await _pending_review(operation_store, running)
    with engine.begin() as conn:
        assert (
            conn.execute(
                update(interpretation_events_table)
                .where(interpretation_events_table.c.id == str(event.id))
                .values(arguments_hash="b" * 64, hash_domain_version="v2")
            ).rowcount
            == 1
        )
    with pytest.raises(AuditIntegrityError):
        await service.list_interpretation_events(sid, status="pending")


@pytest.mark.asyncio
async def test_pending_ordinary_proposal_refuses_existing_rejection(operation_store):
    engine, repository, _authority, service, sid = operation_store
    context = repository.acquire(
        session_id=sid, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="test-owner", lease_seconds=30
    )
    try:
        proposal = await service.create_composition_proposal(
            session_id=sid,
            tool_call_id="metadata-1",
            tool_name="set_metadata",
            summary="Name the draft",
            rationale="Distinguish this draft",
            affects=("metadata",),
            arguments_json={"patch": {"name": "Draft"}},
            arguments_redacted_json={"patch": "<metadata-patch:name>"},
            base_state_id=None,
            actor="alice",
            admission=staged_admission("set_metadata", {"patch": {"name": "Draft"}}, session_id=sid),
            session_operation_context=context,
        )
    finally:
        repository.release(context)
    assert [row.id for row in await service.list_composition_proposals(sid, status="pending")] == [proposal.id]
    context = repository.acquire(
        session_id=sid, operation_kind=SessionOperationKind.PROPOSAL, owner_instance_id="test-owner", lease_seconds=30
    )
    try:
        rejected = await service.reject_composition_proposal(
            session_id=sid, proposal_id=proposal.id, actor="alice", session_operation_context=context
        )
    finally:
        repository.release(context)
    assert rejected.status == "rejected" and rejected.audit_event_id != proposal.audit_event_id
    assert await service.list_composition_proposals(sid, status="pending") == []
    # Restore the original pending projection but retain both genuine lifecycle events.
    with engine.begin() as conn:
        assert (
            conn.execute(
                update(composition_proposals_table)
                .where(composition_proposals_table.c.id == str(proposal.id))
                .values(status="pending", audit_event_id=str(proposal.audit_event_id), updated_at=proposal.updated_at)
            ).rowcount
            == 1
        )
        events = conn.execute(select(proposal_events_table.c.event_type)).scalars().all()
        assert sorted(events) == ["proposal.created", "proposal.rejected"]
    with pytest.raises(AuditIntegrityError):
        await service.list_composition_proposals(sid, status="pending")


def _recovery_rows(engine):
    with engine.connect() as conn:
        return tuple(
            conn.execute(select(table).order_by(table.c.id)).all()
            for table in (composition_states_table, chat_messages_table, interpretation_events_table)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [False, True], ids=["valid", "partial-hash"])
async def test_restore_checks_pending_evidence_before_supersession(operation_store, corrupt):
    engine, repository, authority, service, sid = operation_store
    running, admission = await begin(operation_store)
    park = await service.prepare_graph_recovery(
        sid,
        context=admission.context,
        intent=GraphRecoveryIntent("park", "Let's discuss.", None, "park-1"),
        session_operation_context=running.session_operation_context,
        candidate_state=empty_recovery_state().with_node(NodeSpec.from_dict(_llm_node())).with_metadata({"name": "Parked draft"}),
    )
    assert park.park_id is not None and park.state_id is not None
    assert (await finish(operation_store, running, park)).status == "completed"
    repository.release(running.session_operation_context)
    running, admission = await begin(operation_store, park.state_id)
    event = await _pending_review(operation_store, running)
    restore = await service.prepare_graph_recovery(
        sid,
        context=admission.context,
        intent=GraphRecoveryIntent("restore_parked_graph", "Let's discuss.", str(park.park_id), "restore-1"),
        session_operation_context=running.session_operation_context,
    )
    assert restore.target_state_id == park.state_id and not restore.empty_fallback
    if corrupt:
        # A successful preparation cannot vouch for evidence read at commit.
        with engine.begin() as conn:
            assert (
                conn.execute(
                    update(interpretation_events_table)
                    .where(interpretation_events_table.c.id == str(event.id))
                    .values(arguments_hash="b" * 64)
                ).rowcount
                == 1
            )
        before = _recovery_rows(engine)
        operation = authority.get(session_id=sid, operation_id=running.claim.operation_id)
        assert operation.status == "running"
        with pytest.raises(AuditIntegrityError):
            await finish(operation_store, running, restore)
        assert _recovery_rows(engine) == before
        assert authority.get(session_id=sid, operation_id=running.claim.operation_id) == operation
        return
    assert (await finish(operation_store, running, restore)).status == "completed"
    head = await service.get_current_state(sid)
    assert head.version == 3 and head.derived_from_state_id == park.state_id
    assert await service.list_interpretation_events(sid) == [event]
    # The question lives through restore and retires only when its step goes.
    repository.release(running.session_operation_context)
    removal, _ = await begin(operation_store, head.id)
    await service.save_composition_state(
        sid, checkpoint_data(empty_recovery_state()), provenance="tool_call", session_operation_context=removal.session_operation_context
    )
    assert (await finish(operation_store, removal, None)).status == "completed"
    (retired,) = await service.list_interpretation_events(sid)
    assert retired.id == event.id and retired.choice is InterpretationChoice.SUPERSEDED
    assert retired.resolved_at is not None
