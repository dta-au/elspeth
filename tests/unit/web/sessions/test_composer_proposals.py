from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import insert, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from elspeth.contracts.blobs import BlobPendingProposalError
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.canonical import stable_hash
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs.protocol import BlobNotFoundError, BlobRecord
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.pipeline_planner import PipelinePlanResult
from elspeth.web.composer.pipeline_proposal import (
    OWNED_COMPOSITION_STATE_AUTHORITY,
    AbsentBase,
    PipelineProposal,
    PresentBase,
    composition_content_hash,
    owned_composition_state_authority,
    owned_composition_state_review_arguments,
)
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import (
    CompositionRestoreError,
    CompositionState,
    EdgeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    composition_proposals_table,
    composition_states_table,
    proposal_events_table,
    session_operation_fences_table,
    sessions_table,
)
from elspeth.web.sessions.proposal_authority import _pipeline_private_arguments_hash, _pipeline_provenance_hash
from elspeth.web.sessions.proposal_blob_refs import ProposalResourceUnavailableError
from elspeth.web.sessions.proposal_projection import project_composition_proposal
from elspeth.web.sessions.protocol import CompositionStateData, ProposalAcceptanceRefusal, ProposalStateConflictError
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.proposal_admission import staged_admission
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


@pytest.fixture
def engine():
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
    with eng.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    return eng


@pytest.fixture
def service(engine):
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )


def _insert_session(conn, session_id: str) -> None:
    created_at = datetime.now(UTC)
    ensure_test_identity(conn, identity_id="alice")
    conn.execute(
        insert(sessions_table).values(
            id=session_id,
            user_id="alice",
            auth_provider_type="local",
            title="Composer UX",
            trust_mode="explicit_approve",
            density_default="high",
            created_at=created_at,
            updated_at=created_at,
        )
    )
    conn.execute(
        insert(session_operation_fences_table).values(
            session_id=session_id,
            operation_id=f"create-{session_id}",
            lease_token=f"create-token-{session_id}",
            operation_kind=SessionOperationKind.CREATE.value,
            owner_instance_id="test-owner",
            operation_epoch=1,
            lease_expires_at=created_at,
            released_at=created_at,
        )
    )


@asynccontextmanager
async def _session_operation_context(
    service: SessionServiceImpl,
    session_id: UUID,
    operation_kind: SessionOperationKind,
) -> AsyncIterator[SessionOperationContext]:
    context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=operation_kind,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        yield context
    finally:
        await service._run_sync(service.session_operation_authority.release, context)


async def _create_test_blob(
    service: SessionServiceImpl,
    blob_service: BlobServiceImpl,
    session_id: UUID,
    *,
    filename: str,
    content: bytes,
) -> BlobRecord:
    async with _session_operation_context(service, session_id, SessionOperationKind.CREATE) as context:
        return await blob_service.create_blob(
            session_id=session_id,
            filename=filename,
            content=content,
            mime_type="text/csv",
            created_by="assistant",
            session_operation_context=context,
            origin=UserRequest(),
        )


async def _create_pending_test_blob(
    service: SessionServiceImpl,
    blob_service: BlobServiceImpl,
    session_id: UUID,
) -> BlobRecord:
    """Seed the pending row ``create_blob``'s reservation phase leaves, through the blob-service test seeder."""
    from tests.unit.web.blobs.test_service import _seed_pending_blob

    del service
    return _seed_pending_blob(blob_service._engine, blob_service, session_id, "proposal.csv")


async def _delete_test_blob(
    service: SessionServiceImpl,
    blob_service: BlobServiceImpl,
    session_id: UUID,
    blob_id: UUID,
) -> None:
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        await blob_service.delete_blob(blob_id, session_operation_context=context, origin=UserRequest())


async def _get_test_blob(
    service: SessionServiceImpl,
    blob_service: BlobServiceImpl,
    session_id: UUID,
    blob_id: UUID,
) -> BlobRecord:
    async with _session_operation_context(service, session_id, SessionOperationKind.BLOB_READ) as context:
        return await blob_service.get_blob(blob_id, session_operation_context=context)


def _pipeline_plan_result(
    *,
    tool_call_id: str = "call_pipeline",
    pipeline: dict[str, object] | None = None,
    base: AbsentBase | PresentBase | None = None,
) -> PipelinePlanResult:
    proposal = PipelineProposal.create(
        pipeline=pipeline if pipeline is not None else {"sources": {}, "nodes": [], "edges": [], "outputs": []},
        base=base if base is not None else AbsentBase(),
        repair_count=0,
        skill_hash=stable_hash("planner-skill"),
    )
    return PipelinePlanResult(
        proposal=proposal,
        tool_call_id=tool_call_id,
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
    )


def _pipeline_public_arguments() -> dict[str, object]:
    return redact_tool_call_arguments(
        "set_pipeline",
        {"sources": {}, "nodes": [], "edges": [], "outputs": []},
        telemetry=NoopRedactionTelemetry(),
    )


def _row_union_pipeline(branch_order: tuple[str, ...]) -> dict[str, object]:
    connections = {
        "a": "a_in",
        "b": "b_in",
        "c": "c_in",
    }
    return {
        "sources": {},
        "nodes": [
            {
                "id": "union",
                "node_type": "row_union",
                "plugin": None,
                "input": "a_in",
                "on_success": "union_out",
                "on_error": None,
                "options": {},
                "branches": {alias: connections[alias] for alias in branch_order},
                "timeout_seconds": 30.0,
            }
        ],
        "edges": [],
        "outputs": [],
    }


def _coalesce_pipeline(branch_order: tuple[str, ...]) -> dict[str, object]:
    connections = {
        "a": "a_in",
        "b": "b_in",
        "c": "c_in",
    }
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


def test_session_preferences_columns_exist(engine) -> None:
    columns = {column["name"] for column in inspect(engine).get_columns("sessions")}
    assert {"trust_mode", "density_default", "interpretation_review_disabled"} <= columns


def test_proposal_tables_exist(engine) -> None:
    table_names = set(inspect(engine).get_table_names())
    assert "composition_proposals" in table_names
    assert "proposal_events" in table_names


def test_composition_proposal_status_is_closed(engine) -> None:
    session_id = str(uuid4())
    with engine.begin() as conn:
        _insert_session(conn, session_id)
        with pytest.raises(IntegrityError, match="ck_composition_proposals_status"):
            conn.execute(
                insert(composition_proposals_table).values(
                    id=str(uuid4()),
                    session_id=session_id,
                    tool_call_id="call_1",
                    tool_name="set_pipeline",
                    status="half_done",
                    summary="Add a pipeline",
                    rationale="Requested by the user",
                    affects=["graph", "validation"],
                    arguments_json={"sources": {"primary": {"plugin": "csv", "options": {}}}},
                    arguments_redacted_json={"sources": {"primary": {"plugin": "csv", "options": {}}}},
                    base_state_id=None,
                    committed_state_id=None,
                    audit_event_id=None,
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )


@pytest.mark.parametrize("event_type", ["proposal.maybe", "proposal.rebased"])
def test_proposal_event_type_is_closed(engine, event_type: str) -> None:
    session_id = str(uuid4())
    with engine.begin() as conn:
        _insert_session(conn, session_id)
        with pytest.raises(IntegrityError, match="ck_proposal_events_type"):
            conn.execute(
                insert(proposal_events_table).values(
                    id=str(uuid4()),
                    session_id=session_id,
                    proposal_id=None,
                    event_type=event_type,
                    actor="user:alice",
                    payload={"status": "unknown"},
                    created_at=datetime.now(UTC),
                )
            )


def test_default_session_preferences_are_inserted_by_database(engine) -> None:
    session_id = str(uuid4())
    with engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=session_id,
                user_id="alice",
                auth_provider_type="local",
                title="Defaults",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        row = conn.execute(
            select(
                sessions_table.c.trust_mode,
                sessions_table.c.density_default,
            ).where(sessions_table.c.id == session_id)
        ).one()

    # Default trust_mode is auto_commit (commit c4e2f69cd reverted the
    # explicit_approve default — see the comment block on
    # sessions_table.trust_mode in models.py for the rationale).
    assert row.trust_mode == "auto_commit"
    assert row.density_default == "high"


@pytest.mark.asyncio
async def test_get_composer_preferences_returns_defaults(service) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    prefs = await service.get_composer_preferences(session_id)

    assert str(prefs.session_id) == str(session_id)
    assert prefs.trust_mode == "explicit_approve"
    assert prefs.density_default == "high"
    assert prefs.interpretation_review_disabled is False


@pytest.mark.asyncio
async def test_update_trust_mode_writes_audit_event_before_return(service) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    transition = await service.update_composer_preferences(
        session_id,
        trust_mode="auto_commit",
        density_default="medium",
        actor="user:alice",
    )

    # B2 (Phase 8a-2): service returns a transition wrapper exposing
    # both prior and current state. ``current`` is the post-write
    # record; ``prior`` reflects the row state observed inside the same
    # transaction *before* the UPDATE — here the row's seed values from
    # ``_insert_session`` (trust_mode='explicit_approve',
    # density_default='high').
    assert transition.current.trust_mode == "auto_commit"
    assert transition.current.density_default == "medium"
    assert transition.current.interpretation_review_disabled is False
    assert transition.prior.trust_mode == "explicit_approve"
    assert transition.prior.density_default == "high"
    assert transition.prior.interpretation_review_disabled is False
    events = await service.list_proposal_events(session_id)
    assert [event.event_type for event in events] == ["trust_mode.changed"]
    # B1 (Phase 8a-1): payload now carries ``prior_trust_mode`` alongside
    # the existing keys. The strict-equality assertion is preserved —
    # the post-extension payload is the new Tier-1 schema.
    assert events[0].payload == {
        "trust_mode": "auto_commit",
        "prior_trust_mode": "explicit_approve",
        "density_default": "medium",
    }


@pytest.mark.asyncio
async def test_update_trust_mode_no_op_returns_prior_equal_current(service) -> None:
    """B2 contract: a write that does not change the field still returns
    a (prior, current) pair where ``prior == current`` for the unchanged
    fields. Verifies the prior-load runs unconditionally inside the
    transaction rather than being skipped on no-op writes."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    # The session seed has trust_mode='explicit_approve'; PATCH back
    # the same value.
    transition = await service.update_composer_preferences(
        session_id,
        trust_mode="explicit_approve",
        density_default="high",
        actor="user:alice",
    )

    assert transition.prior.trust_mode == transition.current.trust_mode == "explicit_approve"
    assert transition.prior.density_default == transition.current.density_default == "high"
    events = await service.list_proposal_events(session_id)
    # The audit row is still written — ``trust_mode.changed`` records
    # the PATCH event, not a transition delta; the recorded
    # ``prior_trust_mode`` makes the no-op explicit downstream.
    assert events[0].payload == {
        "trust_mode": "explicit_approve",
        "prior_trust_mode": "explicit_approve",
        "density_default": "high",
    }


@pytest.mark.asyncio
async def test_create_composition_proposal_writes_created_event(service) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_set_pipeline",
            tool_name="set_pipeline",
            summary="Replace the pipeline with one source and one sink.",
            rationale="Requested by the user.",
            affects=("graph", "validation"),
            arguments_json={"sources": {}, "nodes": [], "edges": [], "outputs": []},
            arguments_redacted_json=_pipeline_public_arguments(),
            base_state_id=None,
            actor="composer-web:user-alice",
            session_operation_context=context,
        )

    assert proposal.status == "pending"
    assert proposal.affects == ("graph", "validation")
    events = await service.list_proposal_events(session_id)
    assert [event.event_type for event in events] == ["proposal.created"]
    assert str(events[0].proposal_id) == str(proposal.id)
    payload = events[0].payload
    assert {key: value for key, value in payload.items() if key not in {"private_arguments_hash", "admission"}} == {
        "schema": "tool_proposal_created.v2",
        "tool_call_id": "call_set_pipeline",
        "tool_name": "set_pipeline",
        "status": "pending",
        "base_state_id": None,
    }
    assert is_lower_sha256_hex(payload["private_arguments_hash"])
    assert set(payload["admission"]) == {"reference", "canonical", "hash"}


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["display", "created", "rejected", "pending"])
async def test_proposal_list_keeps_the_healthy_neighbour(service, damage: str) -> None:
    session = await service.create_session("alice", "One proposal", "local")
    proposals = []
    for node in ("first", "second"):
        arguments = {"id": node}
        async with _session_operation_context(service, session.id, SessionOperationKind.COMPOSE) as context:
            proposal = await service.create_composition_proposal(
                session_id=session.id,
                tool_call_id=f"call_{node}",
                tool_name="remove_node",
                summary="Remove a node",
                rationale="Requested",
                affects=(node,),
                arguments_json=arguments,
                arguments_redacted_json=redact_tool_call_arguments("remove_node", arguments, telemetry=NoopRedactionTelemetry()),
                base_state_id=None,
                actor="composer-web:user-alice",
                session_operation_context=context,
            )
            proposals.append(proposal)
        async with _session_operation_context(service, session.id, SessionOperationKind.PROPOSAL) as context:
            await service.reject_composition_proposal(
                session_id=session.id, proposal_id=proposal.id, actor="alice", session_operation_context=context
            )
    first, second = proposals
    assert len(await service.list_composition_proposals(session.id)) == 2
    assert len(await service.list_proposal_events(session.id)) == 4
    with service._engine.begin() as conn:
        if damage == "pending":
            change = update(composition_proposals_table).where(composition_proposals_table.c.id == str(first.id)).values(status="pending")
        elif damage == "display":
            change = (
                update(composition_proposals_table)
                .where(composition_proposals_table.c.id == str(first.id))
                .values(arguments_redacted_json={"id": []})
            )
        else:
            change = (
                update(proposal_events_table)
                .where(proposal_events_table.c.proposal_id == str(first.id), proposal_events_table.c.event_type == f"proposal.{damage}")
                .values(payload={})
            )
        assert conn.execute(change).rowcount == 1
    if damage != "rejected":
        with pytest.raises(AuditIntegrityError):
            if damage == "display":
                for record in await service.list_composition_proposals(session.id):
                    project_composition_proposal(record)
            else:
                await service.list_composition_proposals(session.id)
        listing = await service.list_composition_proposals(session.id, for_display=True)
        assert listing.omitted_ids == [str(first.id)]
        (visible,) = listing
        assert visible.id == second.id
        rejected = await service.list_composition_proposals(session.id, status="rejected", for_display=True)
        assert [record.id for record in rejected] == [second.id]
        assert rejected.omitted_ids == ([] if damage == "pending" else [str(first.id)])
    if damage in {"created", "rejected"}:
        with pytest.raises(AuditIntegrityError):
            await service.list_proposal_events(session.id)
        events = await service.list_proposal_events(session.id, for_display=True)
        assert len(events.omitted_ids) == 1
        assert len(events) == 3
        assert sum(event.proposal_id == second.id for event in events) == 2


@pytest.mark.asyncio
async def test_three_field_proposal_created_event_is_rejected_not_compatibly_read(service) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_current",
            tool_name="set_pipeline",
            summary="Current tool proposal.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_json={"sources": {}, "nodes": [], "edges": [], "outputs": []},
            arguments_redacted_json=_pipeline_public_arguments(),
            base_state_id=None,
            actor="test",
            session_operation_context=context,
        )
    with service._engine.begin() as conn:
        conn.execute(
            update(proposal_events_table)
            .where(proposal_events_table.c.id == str(proposal.audit_event_id))
            .values(payload={"tool_call_id": "call_current", "tool_name": "set_pipeline", "status": "pending"})
        )

    with pytest.raises(AuditIntegrityError, match="creation event fields"):
        await service.get_authoritative_composition_proposal(
            session_id=session_id,
            proposal_id=proposal.id,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("inline_presence", ["absent", "null"])
async def test_create_pipeline_proposal_writes_closed_bound_creation_event_and_restores(service, inline_presence) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    source = {"plugin": "csv", "on_success": "rows", "options": {}, "on_validation_failure": "discard"}
    if inline_presence == "null":
        source["inline_blob"] = None
    pipeline = {"source": source, "nodes": [], "edges": [], "outputs": []}
    plan = _pipeline_plan_result(pipeline=pipeline)
    public_arguments = redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry())
    assert ("inline_blob" in public_arguments["source"]) is (inline_presence == "null")

    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        row = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=plan,
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=public_arguments,
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )

    assert row.tool_call_id == plan.tool_call_id
    assert row.arguments_json == plan.proposal.pipeline
    assert deep_thaw(row.arguments_redacted_json) == public_arguments
    assert row.tool_arguments_hash == stable_hash(plan.proposal.pipeline)
    assert row.pipeline_metadata is not None
    assert row.pipeline_metadata.draft_hash == plan.proposal.draft_hash
    projected = project_composition_proposal(row)
    assert projected.pipeline_metadata is not None
    assert projected.pipeline_metadata.model_dump() == {
        "draft_hash": row.pipeline_metadata.draft_hash,
        "base": deep_thaw(row.pipeline_metadata.base),
        "repair_count": row.pipeline_metadata.repair_count,
        "skill_hash": row.pipeline_metadata.skill_hash,
        "audit_payload_hash": row.pipeline_metadata.audit_payload_hash,
        "custody_result": row.pipeline_metadata.custody_result,
    }
    assert not hasattr(row.pipeline_metadata, "surface")
    assert not hasattr(row.pipeline_metadata, "reviewed_anchor_hash")
    events = await service.list_proposal_events(session_id)
    assert len(events) == 1
    assert set(events[0].payload) == {
        "schema",
        "tool_call_id",
        "tool_name",
        "status",
        "draft_hash",
        "base",
        "repair_count",
        "skill_hash",
        "custody_result",
        "private_arguments_hash",
        "provenance_hash",
        "audit_payload_hash",
        "composer_operation",
        "admission_reference",
        "candidate_evidence_id",
    }
    assert events[0].payload["schema"] == "pipeline_proposal_created.v4"
    assert events[0].payload["composer_operation"] is None
    assert events[0].payload["base"] == {"kind": "absent"}

    restored = await service.get_authoritative_pipeline_proposal(
        session_id=session_id,
        proposal_id=row.id,
    )
    assert restored.row == row
    assert ("inline_blob" in restored.row.arguments_redacted_json["source"]) is (inline_presence == "null")
    assert restored.proposal == plan.proposal
    assert restored.custody_result == "not_required"
    assert not hasattr(restored, "supersedes_proposal_id")


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [pytest.param({}, id="reviewable"), pytest.param(2, id="malformed-source-options")])
async def test_owned_source_proposal_construction_admits_only_current_options_shape(service, options: object) -> None:
    session_id = (await service.create_session("alice", "Owned source proposal", "local")).id
    standing = await service.save_composition_state(
        session_id, CompositionStateData(metadata_={"name": "Before", "description": ""}), provenance="session_seed"
    )
    source = {"plugin": "csv", "on_success": "rows", "options": {}, "on_validation_failure": "discard"}
    reviewable = {
        "authority_kind": OWNED_COMPOSITION_STATE_AUTHORITY,
        "sources": {"source": source},
        "nodes": [],
        "edges": [],
        "outputs": [],
        "metadata": {"name": "Proposed", "description": ""},
    }
    public = redact_tool_call_arguments(
        "set_pipeline", owned_composition_state_review_arguments(reviewable), telemetry=NoopRedactionTelemetry()
    )
    submitted = {**reviewable, "sources": {"source": {**source, "options": options}}}
    base = PresentBase(state_id=standing.id, composition_content_hash=composition_content_hash(state_from_record(standing)))
    if type(options) is int:
        with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as error:
            _pipeline_plan_result(pipeline=submitted, base=base)
        assert str(error.value.__cause__) == "source.options must be an object with text keys"
        return

    plan = _pipeline_plan_result(pipeline=submitted, base=base)
    assert plan.proposal.pipeline["sources"]["source"]["options"] == options

    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        staged = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=plan,
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=public,
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )
        assert [row.id for row in await service.list_composition_proposals(session_id)] == [staged.id]
        assert [event.event_type for event in await service.list_proposal_events(session_id)] == ["proposal.created"]

    assert await service.get_current_state(session_id) == standing


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["canonical", "written-out-null", "scalar-options"])
async def test_owned_node_proposal_construction_admits_only_current_node_shape(service, shape: str) -> None:
    session_id = (await service.create_session("alice", "Owned node proposal", "local")).id
    standing = await service.save_composition_state(
        session_id, CompositionStateData(metadata_={"name": "Before", "description": ""}), provenance="session_seed"
    )
    base = PresentBase(state_id=standing.id, composition_content_hash=composition_content_hash(state_from_record(standing)))
    node = {
        "id": "map_rows",
        "node_type": "transform",
        "plugin": "field_mapper",
        "input": "rows",
        "on_success": "out",
        "on_error": "discard",
        "options": {},
    }
    authority = {
        "authority_kind": OWNED_COMPOSITION_STATE_AUTHORITY,
        "sources": {"source": {"plugin": "csv", "on_success": "rows", "options": {}, "on_validation_failure": "discard"}},
        "nodes": [node],
        "edges": [],
        "outputs": [],
        "metadata": {"name": "Proposed", "description": ""},
    }
    public = redact_tool_call_arguments(
        "set_pipeline", owned_composition_state_review_arguments(authority), telemetry=NoopRedactionTelemetry()
    )
    with service._engine.connect() as conn:
        saved_states = conn.execute(select(composition_states_table).where(composition_states_table.c.session_id == str(session_id))).all()

    if shape == "written-out-null":
        # Construct from historical bytes, not an already-normalized state.
        # The strict owned-state guard refuses this before any proposal can be staged.
        with pytest.raises(
            AuditIntegrityError, match=r"^owned composition-state authority encodes an absent optional field as an explicit null$"
        ):
            _pipeline_plan_result(pipeline={**authority, "nodes": [{**node, "condition": None}]}, base=base)
    elif shape == "scalar-options":
        with pytest.raises(AuditIntegrityError, match="authority payload is malformed") as malformed:
            _pipeline_plan_result(pipeline={**authority, "nodes": [{**node, "options": 17}]}, base=base)
        assert str(malformed.value.__cause__) == "node.options must be an object with text keys"
    else:
        plan = _pipeline_plan_result(pipeline=authority, base=base)
        assert plan.proposal.pipeline["nodes"][0]["options"] == node["options"]
        async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
            staged = await service.create_pipeline_composition_proposal(
                session_id=session_id,
                plan=plan,
                summary="Replace the pipeline.",
                rationale="Requested by the user.",
                affects=("graph",),
                arguments_redacted_json=public,
                actor="composer-web:user-alice",
                composer_model_identifier="planner-model",
                composer_model_version="planner-model-v1",
                composer_provider="provider",
                session_operation_context=context,
            )
            assert [row.id for row in await service.list_composition_proposals(session_id)] == [staged.id]
            assert [event.event_type for event in await service.list_proposal_events(session_id)] == ["proposal.created"]

    if shape != "canonical":
        return
    assert await service.get_current_state(session_id) == standing
    with service._engine.connect() as conn:
        assert (
            conn.execute(select(composition_states_table).where(composition_states_table.c.session_id == str(session_id))).all()
            == saved_states
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["canonical", "missing-label", "unknown-kind"])
async def test_owned_edge_proposal_construction_admits_only_current_edge_shape(service, shape: str) -> None:
    session_id = (await service.create_session("alice", "Owned edge proposal", "local")).id
    standing = await service.save_composition_state(
        session_id, CompositionStateData(metadata_={"name": "Before", "description": ""}), provenance="session_seed"
    )
    base = PresentBase(state_id=standing.id, composition_content_hash=composition_content_hash(state_from_record(standing)))
    edge = {"id": "e1", "from_node": "source", "to_node": "out", "edge_type": "on_success", "label": None}
    authority = {
        "authority_kind": OWNED_COMPOSITION_STATE_AUTHORITY,
        "sources": {"source": {"plugin": "csv", "on_success": "out", "options": {}, "on_validation_failure": "discard"}},
        "nodes": [],
        "edges": [edge],
        "outputs": [{"name": "out", "plugin": "json", "options": {}, "on_write_failure": "discard"}],
        "metadata": {"name": "Proposed", "description": ""},
    }
    public = redact_tool_call_arguments(
        "set_pipeline", owned_composition_state_review_arguments(authority), telemetry=NoopRedactionTelemetry()
    )
    with service._engine.connect() as conn:
        saved_states = conn.execute(select(composition_states_table).where(composition_states_table.c.session_id == str(session_id))).all()

    if shape == "missing-label":
        stored_edge = dict(edge)
        del stored_edge["label"]
        with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as malformed:
            _pipeline_plan_result(pipeline={**authority, "edges": [stored_edge]}, base=base)
        assert type(malformed.value.__cause__) is CompositionRestoreError
        assert type(malformed.value.__cause__.__cause__) is KeyError
        assert malformed.value.__cause__.__cause__.args == ("label",)
    elif shape == "unknown-kind":
        with pytest.raises(AuditIntegrityError, match="authority payload is malformed") as malformed:
            _pipeline_plan_result(pipeline={**authority, "edges": [{**edge, "edge_type": "legacy"}]}, base=base)
        assert str(malformed.value.__cause__) == "edge.edge_type must be a known composer edge kind"
    else:
        plan = _pipeline_plan_result(pipeline=authority, base=base)
        assert plan.proposal.pipeline["edges"][0]["edge_type"] == "on_success"
        assert plan.proposal.pipeline["edges"][0]["label"] is None
        async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
            staged = await service.create_pipeline_composition_proposal(
                session_id=session_id,
                plan=plan,
                summary="Replace the pipeline.",
                rationale="Requested by the user.",
                affects=("graph",),
                arguments_redacted_json=public,
                actor="composer-web:user-alice",
                composer_model_identifier="planner-model",
                composer_model_version="planner-model-v1",
                composer_provider="provider",
                session_operation_context=context,
            )
            assert [row.id for row in await service.list_composition_proposals(session_id)] == [staged.id]
            assert [event.event_type for event in await service.list_proposal_events(session_id)] == ["proposal.created"]
            loaded = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=staged.id)
            assert loaded.proposal == plan.proposal

    if shape != "canonical":
        return
    assert await service.get_current_state(session_id) == standing
    with service._engine.connect() as conn:
        assert (
            conn.execute(select(composition_states_table).where(composition_states_table.c.session_id == str(session_id))).all()
            == saved_states
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["canonical", "missing-route", "null-description", "numeric-name", "numeric-route"])
async def test_owned_output_proposal_construction_admits_only_current_output_shape(service, shape: str) -> None:
    session_id = (await service.create_session("alice", "Owned output proposal", "local")).id
    standing = await service.save_composition_state(
        session_id, CompositionStateData(metadata_={"name": "Before", "description": ""}), provenance="session_seed"
    )
    base = PresentBase(state_id=standing.id, composition_content_hash=composition_content_hash(state_from_record(standing)))
    output: dict[str, object] = {"name": "out", "plugin": "json", "options": {}, "on_write_failure": "discard"}
    authority = {
        "authority_kind": OWNED_COMPOSITION_STATE_AUTHORITY,
        "sources": {"source": {"plugin": "csv", "on_success": "out", "options": {}, "on_validation_failure": "discard"}},
        "nodes": [],
        "edges": [],
        "outputs": [output],
        "metadata": {"name": "Proposed", "description": ""},
    }
    public = redact_tool_call_arguments(
        "set_pipeline", owned_composition_state_review_arguments(authority), telemetry=NoopRedactionTelemetry()
    )
    with service._engine.connect() as conn:
        saved_states = conn.execute(select(composition_states_table).where(composition_states_table.c.session_id == str(session_id))).all()

    supplied = dict(output)
    if shape == "missing-route":
        del supplied["on_write_failure"]
        with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as malformed:
            _pipeline_plan_result(pipeline={**authority, "outputs": [supplied]}, base=base)
        assert type(malformed.value.__cause__) is CompositionRestoreError
        assert type(malformed.value.__cause__.__cause__) is KeyError
        assert malformed.value.__cause__.__cause__.args == ("on_write_failure",)
    elif shape == "null-description":
        supplied["description"] = None
        with pytest.raises(
            AuditIntegrityError, match=r"^owned composition-state authority encodes an absent optional field as an explicit null$"
        ):
            _pipeline_plan_result(pipeline={**authority, "outputs": [supplied]}, base=base)
    elif shape in ("numeric-name", "numeric-route"):
        field = "name" if shape == "numeric-name" else "on_write_failure"
        supplied[field] = 17
        with pytest.raises(AuditIntegrityError, match="authority payload is malformed") as malformed:
            _pipeline_plan_result(pipeline={**authority, "outputs": [supplied]}, base=base)
        assert str(malformed.value.__cause__) == f"output.{field} must be text"
    else:
        plan = _pipeline_plan_result(pipeline=authority, base=base)
        assert deep_thaw(plan.proposal.pipeline["outputs"]) == [supplied]
        async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
            staged = await service.create_pipeline_composition_proposal(
                session_id=session_id,
                plan=plan,
                summary="Replace the pipeline.",
                rationale="Requested by the user.",
                affects=("graph",),
                arguments_redacted_json=public,
                actor="composer-web:user-alice",
                composer_model_identifier="planner-model",
                composer_model_version="planner-model-v1",
                composer_provider="provider",
                session_operation_context=context,
            )
            assert [row.id for row in await service.list_composition_proposals(session_id)] == [staged.id]
            assert [event.event_type for event in await service.list_proposal_events(session_id)] == ["proposal.created"]
            loaded = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=staged.id)
            assert loaded.proposal == plan.proposal

    if shape != "canonical":
        return
    assert await service.get_current_state(session_id) == standing
    with service._engine.connect() as conn:
        assert (
            conn.execute(select(composition_states_table).where(composition_states_table.c.session_id == str(session_id))).all()
            == saved_states
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_shape", ["current-writer", "missing-edge-label"])
async def test_authoritative_pipeline_reload_admits_only_current_owned_state_shape(service, stored_shape: str) -> None:
    donor_id, session_id, proposal_id, event_id = (uuid4() for _ in range(4))
    with service._engine.begin() as conn:
        _insert_session(conn, str(donor_id))
        _insert_session(conn, str(session_id))
    state = CompositionState(
        sources={"source": SourceSpec("csv", "out", {}, "discard")},
        nodes=(),
        edges=(EdgeSpec("e1", "source", "out", "on_success", None),),
        outputs=(OutputSpec("out", "json", {}, "discard"),),
        metadata=PipelineMetadata("Proposed", ""),
        version=1,
    )
    pipeline = owned_composition_state_authority(state)
    plan = _pipeline_plan_result(pipeline=pipeline)
    public = redact_tool_call_arguments(
        "set_pipeline", owned_composition_state_review_arguments(pipeline), telemetry=NoopRedactionTelemetry()
    )
    async with _session_operation_context(service, donor_id, SessionOperationKind.COMPOSE) as context:
        donor = await service.create_pipeline_composition_proposal(
            session_id=donor_id,
            plan=plan,
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=public,
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )

    with service._engine.begin() as conn:
        row = dict(
            conn.execute(select(composition_proposals_table).where(composition_proposals_table.c.id == str(donor.id))).mappings().one()
        )
        event = dict(
            conn.execute(select(proposal_events_table).where(proposal_events_table.c.id == str(donor.audit_event_id))).mappings().one()
        )
        row.update(id=str(proposal_id), session_id=str(session_id), audit_event_id=str(event_id))
        event.update(id=str(event_id), session_id=str(session_id), proposal_id=str(proposal_id))
        event["payload"]["admission_reference"] = staged_admission("set_pipeline", pipeline, session_id=session_id).reference
        if stored_shape == "missing-edge-label":
            # Keep the fixture's bindings consistent so reload exercises shape admission.
            stored = row["arguments_json"]
            del stored["edges"][0]["label"]
            row["tool_arguments_hash"] = composer_authority_hash(stored)
            event["payload"].update(
                private_arguments_hash=_pipeline_private_arguments_hash(stored),
                # The valid draft hash of this exact stored shape, so only its shape can be refused.
                draft_hash="99b00ef3732fdb08d9afc170c4dfb1a9afeac7724bd302a09042b08b1e7aecb3",
                provenance_hash=_pipeline_provenance_hash(
                    user_message_id=donor.user_message_id,
                    composer_model_identifier=donor.composer_model_identifier,
                    composer_model_version=donor.composer_model_version,
                    composer_provider=donor.composer_provider,
                    composer_skill_hash=donor.composer_skill_hash,
                    tool_arguments_hash=row["tool_arguments_hash"],
                ),
            )
        conn.execute(insert(composition_proposals_table).values(row))
        conn.execute(insert(proposal_events_table).values(event))

    if stored_shape == "missing-edge-label":
        with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as refusal:
            await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=proposal_id)
        assert isinstance(refusal.value.__cause__, CompositionRestoreError)
        assert isinstance(refusal.value.__cause__.__cause__, KeyError)
        assert refusal.value.__cause__.__cause__.args == ("label",)
    else:
        restored = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=proposal_id)
        assert restored.row.id == proposal_id
        assert restored.proposal == plan.proposal
        assert restored.proposal.pipeline["edges"][0]["label"] is None


@pytest.mark.asyncio
async def test_authoritative_pipeline_restore_rejects_non_first_row_union_order_tampering(service) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    original = _row_union_pipeline(("a", "b", "c"))
    tampered = _row_union_pipeline(("a", "c", "b"))
    plan = _pipeline_plan_result(pipeline=original)
    public_arguments = redact_tool_call_arguments(
        "set_pipeline",
        original,
        telemetry=NoopRedactionTelemetry(),
    )
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        row = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=plan,
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=public_arguments,
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )

    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(arguments_json=tampered)
        )

    with pytest.raises(AuditIntegrityError, match="private arguments binding mismatch"):
        await service.get_authoritative_pipeline_proposal(
            session_id=session_id,
            proposal_id=row.id,
        )


async def _create_coalesce_proposal(service, session_id: UUID, pipeline: dict[str, object]):
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        return await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=_pipeline_plan_result(pipeline=pipeline),
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry()),
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )


@pytest.mark.asyncio
async def test_authoritative_pipeline_restore_rejects_non_first_coalesce_order_tampering(service) -> None:
    """A row-only reorder of coalesce map branches is caught by the first re-derived binding.

    ``_pipeline_private_arguments_hash`` is checked before the row's
    ``tool_arguments_hash``, and both go through the authority projection.
    """
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    row = await _create_coalesce_proposal(service, session_id, _coalesce_pipeline(("a", "b", "c")))

    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table)
            .where(composition_proposals_table.c.id == str(row.id))
            .values(arguments_json=_coalesce_pipeline(("a", "c", "b")))
        )

    with pytest.raises(AuditIntegrityError, match="private arguments binding mismatch"):
        await service.get_authoritative_pipeline_proposal(
            session_id=session_id,
            proposal_id=row.id,
        )


@pytest.mark.asyncio
async def test_authoritative_pipeline_restore_rejects_coalesce_reorder_against_the_row_tool_arguments_hash(service) -> None:
    """With the event's private-arguments hash re-sealed, the row ``tool_arguments_hash`` still binds order."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    row = await _create_coalesce_proposal(service, session_id, _coalesce_pipeline(("a", "b", "c")))
    tampered = _coalesce_pipeline(("a", "c", "b"))

    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(arguments_json=tampered)
        )
        event = conn.execute(select(proposal_events_table).where(proposal_events_table.c.proposal_id == str(row.id))).one()
        payload = dict(event.payload)
        payload["private_arguments_hash"] = _pipeline_private_arguments_hash(tampered)
        conn.execute(update(proposal_events_table).where(proposal_events_table.c.id == event.id).values(payload=payload))

    with pytest.raises(AuditIntegrityError, match="pipeline proposal row arguments hash mismatch"):
        await service.get_authoritative_pipeline_proposal(
            session_id=session_id,
            proposal_id=row.id,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "replacement"),
    [
        ("row_private", {"sources": {"tampered": {}}, "nodes": [], "edges": [], "outputs": []}),
        ("row_public", {"redacted": "tampered"}),
        ("row_summary", "tampered summary"),
        ("row_rationale", "tampered rationale"),
        ("row_affects", ["tampered"]),
        ("row_provenance", "tampered-provider"),
        ("event_draft_hash", "0" * 64),
        ("event_base", {"kind": "present", "state_id": "00000000-0000-4000-8000-000000000001", "composition_content_hash": "0" * 64}),
        ("event_repair_count", 1),
        ("event_skill_hash", "0" * 64),
        ("event_unexpected_field", "unexpected"),
        ("event_custody", "created"),
        ("event_private_hash", "0" * 64),
        ("event_provenance_hash", "0" * 64),
        ("event_audit_payload_hash", "0" * 64),
    ],
)
async def test_authoritative_pipeline_restore_rejects_every_tampered_binding(service, target, replacement) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        row = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=_pipeline_plan_result(),
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=_pipeline_public_arguments(),
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )

    with service._engine.begin() as conn:
        if target == "row_private":
            conn.execute(
                update(composition_proposals_table)
                .where(composition_proposals_table.c.id == str(row.id))
                .values(arguments_json=replacement)
            )
        elif target == "row_public":
            conn.execute(
                update(composition_proposals_table)
                .where(composition_proposals_table.c.id == str(row.id))
                .values(arguments_redacted_json=replacement)
            )
        elif target == "row_summary":
            conn.execute(
                update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(summary=replacement)
            )
        elif target == "row_rationale":
            conn.execute(
                update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(rationale=replacement)
            )
        elif target == "row_affects":
            conn.execute(
                update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(affects=replacement)
            )
        elif target == "row_provenance":
            conn.execute(
                update(composition_proposals_table)
                .where(composition_proposals_table.c.id == str(row.id))
                .values(composer_provider=replacement)
            )
        else:
            event = conn.execute(select(proposal_events_table).where(proposal_events_table.c.proposal_id == str(row.id))).one()
            payload = dict(event.payload)
            field = {
                "event_draft_hash": "draft_hash",
                "event_base": "base",
                "event_repair_count": "repair_count",
                "event_skill_hash": "skill_hash",
                "event_unexpected_field": "unexpected_authority_field",
                "event_custody": "custody_result",
                "event_private_hash": "private_arguments_hash",
                "event_provenance_hash": "provenance_hash",
                "event_audit_payload_hash": "audit_payload_hash",
            }[target]
            payload[field] = replacement
            conn.execute(update(proposal_events_table).where(proposal_events_table.c.id == event.id).values(payload=payload))

    with pytest.raises(AuditIntegrityError):
        await service.get_authoritative_pipeline_proposal(
            session_id=session_id,
            proposal_id=row.id,
        )


@pytest.mark.asyncio
async def test_authoritative_pipeline_restore_requires_one_same_session_creation_event_and_pending_pointer(service) -> None:
    session_id = uuid4()
    other_session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
        _insert_session(conn, str(other_session_id))
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        row = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=_pipeline_plan_result(),
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=_pipeline_public_arguments(),
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table).where(composition_proposals_table.c.id == str(row.id)).values(audit_event_id=str(uuid4()))
        )

    with pytest.raises(AuditIntegrityError, match="pending"):
        await service.get_authoritative_pipeline_proposal(
            session_id=session_id,
            proposal_id=row.id,
        )
    assert row.audit_event_id is not None
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table)
            .where(composition_proposals_table.c.id == str(row.id))
            .values(audit_event_id=str(row.audit_event_id))
        )

    restored = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=row.id)
    assert restored.proposal == _pipeline_plan_result().proposal
    with pytest.raises(KeyError):
        await service.get_authoritative_pipeline_proposal(
            session_id=other_session_id,
            proposal_id=row.id,
        )

    with service._engine.begin() as conn:
        created = conn.execute(select(proposal_events_table).where(proposal_events_table.c.proposal_id == str(row.id))).one()
        conn.execute(
            insert(proposal_events_table).values(
                id=str(uuid4()),
                session_id=str(session_id),
                proposal_id=str(row.id),
                event_type="proposal.created",
                actor="system:tampered",
                payload=dict(created.payload),
                created_at=datetime.now(UTC),
            )
        )

    with pytest.raises(AuditIntegrityError, match="exactly one"):
        await service.get_authoritative_pipeline_proposal(
            session_id=session_id,
            proposal_id=row.id,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["missing", "cross_session", "pending"])
async def test_create_composition_proposal_rejects_unusable_blob_reference(engine, service, tmp_path, failure_kind) -> None:
    session_id = (await service.create_session("alice", "Composer UX", "local")).id
    other_session_id = (await service.create_session("alice", "Other composer UX", "local")).id

    blob_id = uuid4()
    if failure_kind != "missing":
        owner = other_session_id if failure_kind == "cross_session" else session_id
        blob_service = BlobServiceImpl(
            engine,
            tmp_path,
        )
        if failure_kind == "pending":
            record = await _create_pending_test_blob(
                service,
                blob_service,
                owner,
            )
        else:
            record = await _create_test_blob(
                service,
                blob_service,
                owner,
                filename="proposal.csv",
                content=b"value\n1\n",
            )
        blob_id = record.id

    with pytest.raises(ProposalResourceUnavailableError, match="referenced file"):
        async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
            await service.create_composition_proposal(
                session_id=session_id,
                tool_call_id=f"call_{failure_kind}",
                tool_name="set_source_from_blob",
                summary="Use the blob as source.",
                rationale="Requested by the user.",
                affects=("source",),
                arguments_json={"blob_id": str(blob_id)},
                arguments_redacted_json={"blob_id": str(blob_id)},
                base_state_id=None,
                actor="composer-web:user-alice",
                session_operation_context=context,
            )

    assert await service.list_composition_proposals(session_id) == []


@pytest.mark.asyncio
async def test_create_composition_proposal_accepts_owned_ready_blob(engine, service, tmp_path) -> None:
    session_id = (await service.create_session("alice", "Composer UX", "local")).id
    blob_service = BlobServiceImpl(
        engine,
        tmp_path,
    )
    record = await _create_test_blob(
        service,
        blob_service,
        session_id,
        filename="proposal.csv",
        content=b"value\n1\n",
    )

    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_ready_blob",
            tool_name="set_source_from_blob",
            summary="Use the blob as source.",
            rationale="Requested by the user.",
            affects=("source",),
            arguments_json={"blob_id": str(record.id), "on_success": "rows"},
            arguments_redacted_json={"blob_id": str(record.id), "on_success": "rows"},
            base_state_id=None,
            actor="composer-web:user-alice",
            session_operation_context=context,
        )

    assert proposal.status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("winner", ["proposal", "delete"])
async def test_proposal_blob_validation_and_delete_share_one_serial_order(tmp_path, monkeypatch, winner) -> None:
    """A deterministic barrier proves the lock closes both race outcomes."""
    engine = create_session_engine(f"sqlite:///{tmp_path / 'race.db'}")
    initialize_session_schema(engine)
    session_service = SessionServiceImpl(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )
    blob_service = BlobServiceImpl(engine, tmp_path)
    session_id = uuid4()
    with engine.begin() as conn:
        _insert_session(conn, str(session_id))
    async with _session_operation_context(session_service, session_id, SessionOperationKind.CREATE) as create_context:
        blob = await blob_service.create_blob(
            session_id=session_id,
            filename="race.csv",
            content=b"value\n1\n",
            mime_type="text/csv",
            created_by="assistant",
            session_operation_context=create_context,
            origin=UserRequest(),
        )

    entered = threading.Event()
    release = threading.Event()

    # A session holds one live operation, so both effects run under the same
    # COMPOSE context — one composer turn proposing a blob-backed source while
    # deleting the blob. The context does not order the effects; the custody
    # lock under test does.
    async with _session_operation_context(session_service, session_id, SessionOperationKind.COMPOSE) as context:

        async def create_proposal():
            return await session_service.create_composition_proposal(
                session_operation_context=context,
                session_id=session_id,
                tool_call_id=f"call_{winner}",
                tool_name="set_source_from_blob",
                summary="Use the blob as source.",
                rationale="Requested by the user.",
                affects=("source",),
                arguments_json={"blob_id": str(blob.id), "on_success": "rows"},
                arguments_redacted_json={"blob_id": str(blob.id), "on_success": "rows"},
                base_state_id=None,
                admission=staged_admission("set_source_from_blob", {"blob_id": str(blob.id), "on_success": "rows"}, session_id=session_id),
                actor="composer-web:user-alice",
            )

        if winner == "proposal":
            from elspeth.web.sessions import mutation_capabilities

            original_validate = mutation_capabilities.validate_proposal_blob_references

            def blocked_validate(*args, **kwargs):
                entered.set()
                if not release.wait(timeout=90):
                    raise AssertionError("proposal race barrier timed out")
                return original_validate(*args, **kwargs)

            monkeypatch.setattr(mutation_capabilities, "validate_proposal_blob_references", blocked_validate)
            proposal_task = asyncio.create_task(create_proposal())
            assert await run_sync_in_worker(entered.wait, 60)
            delete_task = asyncio.create_task(blob_service.delete_blob(blob.id, session_operation_context=context, origin=UserRequest()))
            await asyncio.sleep(0)
            release.set()

            proposal = await proposal_task
            with pytest.raises(BlobPendingProposalError):
                await delete_task
            assert proposal.status == "pending"
            assert await blob_service.get_blob(blob.id, session_operation_context=context) == blob
            return

        from elspeth.web.coordination import repository as coordination_repository

        original_pending = coordination_repository.pending_proposal_reference_id

        def blocked_pending(*args, **kwargs):
            entered.set()
            if not release.wait(timeout=90):
                raise AssertionError("delete race barrier timed out")
            return original_pending(*args, **kwargs)

        monkeypatch.setattr(coordination_repository, "pending_proposal_reference_id", blocked_pending)
        delete_task = asyncio.create_task(blob_service.delete_blob(blob.id, session_operation_context=context, origin=UserRequest()))
        assert await run_sync_in_worker(entered.wait, 60)
        proposal_task = asyncio.create_task(create_proposal())
        await asyncio.sleep(0)
        release.set()

        await delete_task
        with pytest.raises(ProposalResourceUnavailableError, match="referenced file"):
            await proposal_task
        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(blob.id, session_operation_context=context)
        assert await session_service.list_composition_proposals(session_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ineligible", [False, True], ids=["default", "ineligible"])
async def test_reject_composition_proposal_exact_replay_and_conflicting_actor(service, ineligible: bool) -> None:
    """Exact retries return the original event; changes of actor or refusal conflict."""
    refusal = ProposalAcceptanceRefusal.TOOL_NOT_ELIGIBLE if ineligible else None
    different_refusal = None if ineligible else ProposalAcceptanceRefusal.TOOL_NOT_ELIGIBLE
    actor = "system:proposal-ineligible:user:alice" if ineligible else "user:alice"
    expected_payload = (
        {
            "schema": "tool_proposal_rejected.v1",
            "status": "rejected",
            "operation_status": "failed",
            "error_code": "proposal_tool_not_eligible",
        }
        if ineligible
        else {"status": "rejected"}
    )
    session_id = (await service.create_session("alice", "Reject contract", "local")).id
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_replay",
            tool_name="list_sources" if ineligible else "set_pipeline",
            summary="Review the proposed tool.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_json={} if ineligible else {"sources": {}, "nodes": [], "edges": [], "outputs": []},
            arguments_redacted_json={} if ineligible else _pipeline_public_arguments(),
            base_state_id=None,
            actor="composer-web:user-alice",
            session_operation_context=context,
        )

    async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
        with pytest.raises(KeyError):
            await service.reject_composition_proposal(
                session_id=session_id,
                proposal_id=uuid4(),
                actor="user:alice",
                session_operation_context=context,
            )
        rejected = await service.reject_composition_proposal(
            session_id=session_id,
            proposal_id=proposal.id,
            actor=actor,
            session_operation_context=context,
            refusal=refusal,
        )
        assert rejected.status == "rejected"
        replayed = await service.reject_composition_proposal(
            session_id=session_id,
            proposal_id=proposal.id,
            actor=actor,
            session_operation_context=context,
            refusal=refusal,
        )
        assert replayed == rejected
        with pytest.raises(ProposalStateConflictError, match="must be pending to reject; got 'rejected'"):
            await service.reject_composition_proposal(
                session_id=session_id,
                proposal_id=proposal.id,
                actor="system:auto_reject_validation_failed:user:alice",
                session_operation_context=context,
                refusal=refusal,
            )
        with pytest.raises(ProposalStateConflictError, match="must be pending to reject; got 'rejected'"):
            await service.reject_composition_proposal(
                session_id=session_id,
                proposal_id=proposal.id,
                actor=actor,
                session_operation_context=context,
                refusal=different_refusal,
            )

    events = await service.list_proposal_events(session_id)
    assert [event.event_type for event in events] == ["proposal.created", "proposal.rejected"]
    assert events[-1].id == rejected.audit_event_id
    assert events[-1].payload == expected_payload
    assert events[-1].actor == actor
    # Neither an extra key nor the untagged form of the refusal shape is a shape
    # current code writes, so the reader refuses both rather than inferring one.
    untagged_refusal = {"status": "rejected", "operation_status": "failed", "error_code": "proposal_tool_not_eligible"}
    for stored_payload in ({**expected_payload, "extra": "tampered"}, untagged_refusal):
        with service._engine.begin() as conn:
            conn.execute(
                update(proposal_events_table)
                .where(proposal_events_table.c.id == str(rejected.audit_event_id))
                .values(payload=stored_payload)
            )
        async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
            with pytest.raises(AuditIntegrityError, match="terminal binding mismatch"):
                await service.reject_composition_proposal(
                    session_id=session_id,
                    proposal_id=proposal.id,
                    actor=actor,
                    session_operation_context=context,
                    refusal=refusal,
                )


async def _pending_proposal(service, tool_name: str) -> tuple[UUID, UUID]:
    session_id = (await service.create_session("alice", "Refusal binding", "local")).id
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_binding",
            tool_name=tool_name,
            summary="Review the proposed tool.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_json={"sources": {}, "nodes": [], "edges": [], "outputs": []} if tool_name == "set_pipeline" else {},
            arguments_redacted_json=_pipeline_public_arguments() if tool_name == "set_pipeline" else {},
            base_state_id=None,
            actor="composer-web:user-alice",
            session_operation_context=context,
        )
    return session_id, proposal.id


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "binds"), [("set_pipeline", False), ("list_sources", True)], ids=["eligible", "ineligible"])
async def test_reject_writer_binds_tool_not_eligible_to_an_ineligible_tool(service, tool_name: str, binds: bool) -> None:
    """The writer records "tool not eligible" only for a tool that is never staged for approval."""
    session_id, proposal_id = await _pending_proposal(service, tool_name)
    async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
        if binds:
            rejected = await service.reject_composition_proposal(
                session_id=session_id,
                proposal_id=proposal_id,
                actor="system:proposal-ineligible:user:alice",
                session_operation_context=context,
                refusal=ProposalAcceptanceRefusal.TOOL_NOT_ELIGIBLE,
            )
            assert rejected.status == "rejected"
        else:
            with pytest.raises(AuditIntegrityError, match=r"tool_not_eligible.*set_pipeline"):
                await service.reject_composition_proposal(
                    session_id=session_id,
                    proposal_id=proposal_id,
                    actor="system:proposal-ineligible:user:alice",
                    session_operation_context=context,
                    refusal=ProposalAcceptanceRefusal.TOOL_NOT_ELIGIBLE,
                )
    events = await service.list_proposal_events(session_id)
    if binds:
        assert [event.event_type for event in events] == ["proposal.created", "proposal.rejected"]
        assert events[-1].payload["error_code"] == "proposal_tool_not_eligible"
    else:
        # Nothing was written: the proposal is still pending, with no terminal event.
        assert [event.event_type for event in events] == ["proposal.created"]
        (row,) = await service.list_composition_proposals(session_id)
        assert row.status == "pending"


@pytest.mark.asyncio
async def test_reject_replay_refuses_a_planted_tool_not_eligible_tag_on_an_eligible_tool(service) -> None:
    """A stored "tool not eligible" rejection on an eligible tool is not a shape current code writes."""
    session_id, proposal_id = await _pending_proposal(service, "set_pipeline")
    actor = "system:proposal-ineligible:user:alice"
    async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
        rejected = await service.reject_composition_proposal(
            session_id=session_id, proposal_id=proposal_id, actor=actor, session_operation_context=context
        )
    tagged = {
        "schema": "tool_proposal_rejected.v1",
        "status": "rejected",
        "operation_status": "failed",
        "error_code": "proposal_tool_not_eligible",
    }
    with service._engine.begin() as conn:
        conn.execute(update(proposal_events_table).where(proposal_events_table.c.id == str(rejected.audit_event_id)).values(payload=tagged))
    # Both the tagged and the untagged retry must refuse; the tagged one would otherwise replay as valid.
    for refusal in (ProposalAcceptanceRefusal.TOOL_NOT_ELIGIBLE, None):
        async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
            with pytest.raises(AuditIntegrityError, match="terminal binding mismatch"):
                await service.reject_composition_proposal(
                    session_id=session_id,
                    proposal_id=proposal_id,
                    actor=actor,
                    session_operation_context=context,
                    refusal=refusal,
                )


@pytest.mark.asyncio
async def test_reject_composition_proposal_is_forward_only(service) -> None:
    session_id = (await service.create_session("alice", "Reject composition proposal", "local")).id
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_set_pipeline",
            tool_name="set_pipeline",
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_json={"sources": {}, "nodes": [], "edges": [], "outputs": []},
            arguments_redacted_json=_pipeline_public_arguments(),
            base_state_id=None,
            actor="composer-web:user-alice",
            session_operation_context=context,
        )

    async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
        rejected = await service.reject_composition_proposal(
            session_id=session_id,
            proposal_id=proposal.id,
            actor="user:alice",
            session_operation_context=context,
        )

    assert rejected.status == "rejected"
    tied_at = datetime(2025, 1, 1, tzinfo=UTC)
    created_event_id = "ffffffff-ffff-4fff-bfff-ffffffffffff"
    rejected_event_id = "00000000-0000-4000-8000-000000000001"
    with service._engine.begin() as conn:
        conn.execute(
            update(proposal_events_table)
            .where(proposal_events_table.c.proposal_id == str(proposal.id))
            .where(proposal_events_table.c.event_type == "proposal.created")
            .values(id=created_event_id, created_at=tied_at)
        )
        conn.execute(
            update(proposal_events_table)
            .where(proposal_events_table.c.proposal_id == str(proposal.id))
            .where(proposal_events_table.c.event_type == "proposal.rejected")
            .values(id=rejected_event_id, created_at=tied_at)
        )
        conn.execute(
            update(composition_proposals_table)
            .where(composition_proposals_table.c.id == str(proposal.id))
            .values(audit_event_id=rejected_event_id, updated_at=tied_at)
        )

    events = await service.list_proposal_events(session_id)
    assert [event.event_type for event in events] == [
        "proposal.created",
        "proposal.rejected",
    ]
    assert events[-1].payload == {"status": "rejected"}


@pytest.mark.asyncio
async def test_accept_composition_proposal_requires_pending_status(service) -> None:
    session_id = (await service.create_session("alice", "Reject before commit", "local")).id
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_set_pipeline",
            tool_name="set_pipeline",
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_json={"sources": {}, "nodes": [], "edges": [], "outputs": []},
            arguments_redacted_json=_pipeline_public_arguments(),
            base_state_id=None,
            actor="composer-web:user-alice",
            session_operation_context=context,
        )
    async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
        await service.reject_composition_proposal(
            session_id=session_id,
            proposal_id=proposal.id,
            actor="user:alice",
            session_operation_context=context,
        )

    async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
        with pytest.raises(ValueError, match="pending"):
            await service.accept_composition_proposal(
                session_id=session_id,
                proposal_id=proposal.id,
                expected_current_state_id=None,
                state=CompositionStateData(is_valid=True),
                actor="user:alice",
                session_operation_context=context,
            )


@pytest.mark.asyncio
async def test_accept_composition_proposal_writes_forward_event(service) -> None:
    session_id = (await service.create_session("alice", "Commit composition proposal", "local")).id
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        proposal = await service.create_composition_proposal(
            session_id=session_id,
            tool_call_id="call_set_pipeline",
            tool_name="set_pipeline",
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_json={"sources": {}, "nodes": [], "edges": [], "outputs": []},
            arguments_redacted_json=_pipeline_public_arguments(),
            base_state_id=None,
            actor="composer-web:user-alice",
            session_operation_context=context,
        )

    async with _session_operation_context(service, session_id, SessionOperationKind.PROPOSAL) as context:
        committed = await service.accept_composition_proposal(
            session_id=session_id,
            proposal_id=proposal.id,
            expected_current_state_id=None,
            state=CompositionStateData(is_valid=True),
            actor="user:alice",
            session_operation_context=context,
        )

    assert committed.status == "committed"
    assert committed.committed_state_id is not None
    tied_at = datetime(2025, 1, 1, tzinfo=UTC)
    created_event_id = "ffffffff-ffff-4fff-bfff-ffffffffffff"
    accepted_event_id = "00000000-0000-4000-8000-000000000001"
    with service._engine.begin() as conn:
        conn.execute(
            update(proposal_events_table)
            .where(proposal_events_table.c.proposal_id == str(proposal.id))
            .where(proposal_events_table.c.event_type == "proposal.created")
            .values(id=created_event_id, created_at=tied_at)
        )
        conn.execute(
            update(proposal_events_table)
            .where(proposal_events_table.c.proposal_id == str(proposal.id))
            .where(proposal_events_table.c.event_type == "proposal.accepted")
            .values(id=accepted_event_id, created_at=tied_at)
        )
        conn.execute(
            update(composition_proposals_table)
            .where(composition_proposals_table.c.id == str(proposal.id))
            .values(audit_event_id=accepted_event_id, updated_at=tied_at)
        )

    events = await service.list_proposal_events(session_id)
    assert [event.event_type for event in events] == [
        "proposal.created",
        "proposal.accepted",
    ]
    assert set(events[-1].payload) == {"committed_state_id", "admission"}
    assert events[-1].payload["committed_state_id"] == str(committed.committed_state_id)
    assert events[-1].payload["admission"] == events[0].payload["admission"]


@pytest.mark.asyncio
async def test_restore_and_list_compute_the_audit_payload_hash_once_per_proposal(service, monkeypatch) -> None:
    """The decoder's verification hash is the one carried to the public metadata.

    Negative control: the pre-fix-14 implementation computed it twice inside the
    restore (verification, then ``_pipeline_public_metadata``) and a third time on
    the list path, so this counter read 3 for one listed proposal.
    """
    import elspeth.web.sessions.proposal_decoder as proposal_decoder

    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    pipeline = {
        "source": {"plugin": "csv", "on_success": "rows", "options": {}, "on_validation_failure": "discard"},
        "nodes": [],
        "edges": [],
        "outputs": [],
    }
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        created = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=_pipeline_plan_result(pipeline=pipeline),
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry()),
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )
    calls: list[str] = []
    real_hash = proposal_decoder._pipeline_audit_payload_hash

    def counting_hash(**kwargs):
        calls.append(kwargs["summary"])
        return real_hash(**kwargs)

    monkeypatch.setattr(proposal_decoder, "_pipeline_audit_payload_hash", counting_hash)

    listed = await service.list_composition_proposals(session_id)
    assert calls == ["Replace the pipeline."]
    assert listed == [created]
    assert listed[0].pipeline_metadata == created.pipeline_metadata

    calls.clear()
    restored = await service.get_authoritative_pipeline_proposal(session_id=session_id, proposal_id=created.id)
    assert calls == ["Replace the pipeline."]
    assert restored.row == created


@pytest.mark.asyncio
async def test_restore_still_refuses_a_tampered_audit_payload_binding(service) -> None:
    """Carrying the computed hash forward does not weaken the decoder's own check."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    async with _session_operation_context(service, session_id, SessionOperationKind.COMPOSE) as context:
        created = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=_pipeline_plan_result(),
            summary="Replace the pipeline.",
            rationale="Requested by the user.",
            affects=("graph",),
            arguments_redacted_json=_pipeline_public_arguments(),
            actor="composer-web:user-alice",
            composer_model_identifier="planner-model",
            composer_model_version="planner-model-v1",
            composer_provider="provider",
            session_operation_context=context,
        )
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_proposals_table).where(composition_proposals_table.c.id == str(created.id)).values(summary="Tampered.")
        )

    with pytest.raises(AuditIntegrityError, match="audit payload binding mismatch"):
        await service.list_composition_proposals(session_id)
