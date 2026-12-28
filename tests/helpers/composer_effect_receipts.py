"""SQLite fault injection and durable readback for Composer effect tests."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, Engine, MetaData, Table, inspect, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.composer_effect_receipts import (
    ComposerEffectReceiptFinding,
    ComposerToolCall,
    EffectArgumentsDigest,
    EffectKind,
    EffectResultSnapshot,
    UserRequest,
)
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence
from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.audit import PrivateCandidateStatus, finish_success
from elspeth.web.composer.audit_storage import private_tool_invocation_draft
from elspeth.web.composer.diagnostic_evidence import (
    ComposerDiagnosticEvidence,
    build_private_tool_evidence,
    diagnostic_evidence_identity,
    is_diagnostic_evidence_envelope,
)
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.composer_effect_receipts import insert_composer_effect_receipt
from elspeth.web.sessions.models import blobs_table, chat_messages_table, quota_provider_attempts_table
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.composer_effect_origins import composer_origin
from tests.helpers.proposal_admission import stand_in_admission
from tests.helpers.tool_calls import begin_dispatch

type EffectOutcome = Literal["missing_evidence", "audited_partial", "settled", "proposal_backed"]


class EffectReceiptContract:
    """Single adapter for the future storage, typed reader, export and origin APIs."""

    table_name = "composer_tool_effect_receipts"

    def reflect_table(self, connection: Connection) -> Table | None:
        if not inspect(connection).has_table(self.table_name):
            return None
        return Table(self.table_name, MetaData(), autoload_with=connection)

    async def read(self, sessions: SessionServiceImpl, session_id: UUID) -> tuple[ComposerEffectReceiptFinding, ...]:
        return await sessions.read_composer_effect_receipts(session_id)

    async def export(self, sessions: SessionServiceImpl, session_id: UUID) -> tuple[ComposerEffectReceiptFinding, ...]:
        return (await sessions.export_session_audit(session_id)).composer_effect_receipts

    async def readiness(self, sessions: SessionServiceImpl, session_id: UUID) -> tuple[ComposerEffectReceiptFinding, ...]:
        return await sessions.unsettled_effect_receipts(session_id)

    async def create_test_blob(
        self, service: BlobServiceImpl, context: SessionOperationContext, *, created_by: Literal["user", "assistant"]
    ) -> BlobRecord:
        return await service.create_blob(
            UUID(context.fence.session_id),
            "notes.txt",
            b"Original notes.\n",
            "text/plain",
            created_by=created_by,
            session_operation_context=context,
            origin=UserRequest(),
        )


EFFECT_RECEIPTS = EffectReceiptContract()


async def seed_create_effect_receipts(
    sessions: SessionServiceImpl,
    context: SessionOperationContext,
    evidence_success: Mapping[str, bool | None],
    *,
    bound_origin: ComposerToolCall | None = None,
) -> None:
    """Write through the receipt and private audit writers. None leaves a call without evidence."""
    session_id = context.fence.session_id
    tool_name = "create_blob"
    drafts = []
    with sessions._engine.begin() as connection:
        origin = bound_origin if bound_origin is not None else composer_origin(connection, context, tool_name, None)
        for call_id, success in evidence_success.items():
            insert_composer_effect_receipt(
                connection,
                context=context,
                origin=ComposerToolCall(replace(origin.binding, tool_call_id=call_id)),
                effect_kind=EffectKind.CREATE,
                arguments=EffectArgumentsDigest.empty(),
                snapshot=EffectResultSnapshot(str(uuid4()), sha256(b"x").hexdigest(), 1, "ready"),
            )
            if success is not None:
                audit = begin_dispatch(call_id, tool_name, {}, version_before=1, actor="composer-web:user:alice")
                invocation = replace(
                    finish_success(audit, result_payload={"success": success}, version_after=1),
                    admission=stand_in_admission(tool_name, session_id),
                )
                drafts.append(private_tool_invocation_draft(invocation, session_id=session_id, session_operation_context=context))
    if drafts:
        await sessions.add_messages_atomic(
            UUID(session_id), drafts, composition_state_id=None, writer_principal="compose_loop", session_operation_context=context
        )


async def seed_planner_effect_receipts(
    sessions: SessionServiceImpl, context: SessionOperationContext, decisions: Mapping[str, PrivateCandidateStatus]
) -> None:
    fence = context.fence
    tool_name = "emit_pipeline_proposal"
    admission = stand_in_admission(tool_name, fence.session_id)
    drafts = []
    with sessions._engine.begin() as conn:
        origin = composer_origin(conn, context, "set_pipeline", None)
        for call_id, status in decisions.items():
            evidence_id = diagnostic_evidence_identity("planner-candidate", call_id)
            insert_composer_effect_receipt(
                conn,
                context=context,
                origin=ComposerToolCall(
                    replace(
                        origin.binding,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        admission_reference=admission.reference,
                        candidate_evidence_id=evidence_id,
                    )
                ),
                effect_kind=EffectKind.CUSTODY,
                arguments=EffectArgumentsDigest.empty(),
                snapshot=EffectResultSnapshot(str(uuid4()), sha256(b"x").hexdigest(), 1, "ready"),
            )
            evidence = build_private_tool_evidence(
                session_id=fence.session_id,
                operation_id=fence.operation_id,
                operation_epoch=fence.operation_epoch,
                tool_call_id=call_id,
                tool_name=tool_name,
                status=status.value,
                arguments_canonical="{}",
                authority_arguments_canonical="{}",
                result_canonical=None,
                evidence_id=evidence_id,
                admission=admission,
            )
            drafts.append(AuditMessageDraft(role="audit", content="Private planner candidate", tool_calls=(evidence.to_envelope(),)))
    await sessions.add_messages_atomic(
        UUID(fence.session_id), drafts, composition_state_id=None, writer_principal="compose_loop", session_operation_context=context
    )


def fault_chat_insert(
    monkeypatch: pytest.MonkeyPatch,
    sessions: SessionServiceImpl,
    matches: Callable[[dict[str, Any]], bool],
) -> list[OperationalError]:
    """Make the selected real audit transaction hit a SQLite statement error."""
    faults: list[OperationalError] = []
    insert = sessions._insert_chat_message

    def insert_with_fault(connection: Connection, **fields: Any) -> str:
        if matches(fields):
            try:
                connection.exec_driver_sql("SELECT effect_receipt_test_fault FROM chat_messages")
            except OperationalError as fault:
                faults.append(fault)
                raise
            raise AssertionError("The selected audit statement did not fault")
        return insert(connection, **fields)

    monkeypatch.setattr(sessions, "_insert_chat_message", insert_with_fault)
    return faults


def read_tool_audit(
    engine: Engine,
    session_id: str,
    tool_call_id: str,
    *,
    expected_fence: SessionOperationFence | None = None,
) -> tuple[list[str], list[ComposerDiagnosticEvidence], list[str]]:
    """Read call evidence and assert its fence when the test expects one owner."""
    messages = chat_messages_table.c
    with engine.connect() as connection:
        rows = connection.execute(
            select(messages.role, messages.tool_call_id, messages.tool_calls).where(messages.session_id == session_id)
        )
        responses: list[str] = []
        invocations: list[ComposerDiagnosticEvidence] = []
        audit_kinds: list[str] = []
        for row in rows:
            if row.role == "tool" and row.tool_call_id == tool_call_id:
                responses.append(row.tool_call_id)
            for envelope in row.tool_calls or ():
                if row.role == "audit":
                    audit_kinds.append(envelope["_kind"])
                if is_diagnostic_evidence_envelope(envelope):
                    evidence = ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id=session_id)
                    if evidence.tool_call_id == tool_call_id:
                        if expected_fence is not None:
                            assert (evidence.session_id, evidence.operation_id, evidence.operation_epoch) == (
                                expected_fence.session_id,
                                expected_fence.operation_id,
                                expected_fence.operation_epoch,
                            )
                        invocations.append(evidence)
    return responses, invocations, audit_kinds


@dataclass(frozen=True)
class EffectResource:
    blob_id: str
    content: bytes


def admitted_provider_attempt(engine: Engine, context: SessionOperationContext) -> str:
    """Record the physical admission independently of the eventual effect receipt."""
    attempts = quota_provider_attempts_table.c
    fence = context.fence
    with engine.connect() as connection:
        return connection.execute(
            select(attempts.attempt_id).where(
                attempts.session_id == fence.session_id,
                attempts.operation_id == fence.operation_id,
                attempts.operation_epoch == fence.operation_epoch,
                attempts.settled_at.is_(None),
            )
        ).scalar_one()


async def assert_effect_receipts(
    sessions: SessionServiceImpl,
    *,
    context: SessionOperationContext,
    user_message_id: str,
    provider_attempt_id: str,
    tool_call_id: str,
    tool_name: str,
    effect_kind: str,
    resources: tuple[EffectResource, ...],
    expected_outcome: EffectOutcome,
    candidate_evidence_id: str | None = None,
    live_fence: bool = False,
) -> None:
    """Check durable receipts and their projections against the effect's COMPOSE fence."""
    fence = context.fence
    engine = sessions._engine
    blobs_query = select(blobs_table).where(blobs_table.c.session_id == fence.session_id)
    with engine.connect() as connection:
        rows = []
        receipts = EFFECT_RECEIPTS.reflect_table(connection)
        if receipts is not None:
            assert tuple(column.name for column in receipts.primary_key.columns) == ("session_id", "tool_call_id", "blob_id")
            assert "settled" not in receipts.c
            rows = (
                connection.execute(
                    select(receipts).where(
                        receipts.c.session_id == fence.session_id,
                        receipts.c.operation_id == fence.operation_id,
                        receipts.c.operation_epoch == fence.operation_epoch,
                        receipts.c.tool_call_id == tool_call_id,
                    )
                )
                .mappings()
                .all()
            )
        blobs_before = connection.execute(blobs_query).all()

    by_blob = {row["blob_id"]: row for row in rows}
    expected_blobs = {resource.blob_id for resource in resources}
    assert set(by_blob) == expected_blobs, f"Expected one durable {effect_kind} receipt per blob for {tool_call_id}"
    assert len(rows) == len(expected_blobs)
    for resource in resources:
        receipt = by_blob[resource.blob_id]
        assert receipt["tool_name"] == tool_name
        assert receipt["effect_kind"] == effect_kind
        assert receipt["user_message_id"] == user_message_id
        assert receipt["operation_id"] == fence.operation_id
        assert receipt["operation_epoch"] == fence.operation_epoch
        assert receipt["provider_attempt_id"] == provider_attempt_id
        if candidate_evidence_id is not None:
            assert receipt["candidate_evidence_id"] == candidate_evidence_id
        assert len(receipt["arguments_hash"]) == 64
        assert str(UUID(receipt["admission_reference"])) == receipt["admission_reference"]
        snapshot = {
            "blob_id": resource.blob_id,
            "content_hash": sha256(resource.content).hexdigest(),
            "size_bytes": len(resource.content),
            "status": "deleted" if effect_kind == "delete" else "ready",
        }
        assert receipt["result_snapshot"] == snapshot
        assert receipt["result_hash"] == stable_hash(snapshot)

    session_id = UUID(fence.session_id)
    read = await EFFECT_RECEIPTS.read(sessions, session_id)
    owned = [
        row
        for row in read
        if (row.session_id, row.operation_id, row.operation_epoch, row.tool_call_id)
        == (fence.session_id, fence.operation_id, fence.operation_epoch, tool_call_id)
    ]
    assert len(owned) == len(expected_blobs)
    assert {row.blob_id: row.outcome for row in owned} == dict.fromkeys(expected_blobs, expected_outcome)
    if expected_outcome in {"settled", "proposal_backed"}:
        kind = "proposal" if expected_outcome == "proposal_backed" else "planner_candidate" if candidate_evidence_id else "invocation"
        for finding in owned:
            stored = by_blob[finding.blob_id]
            assert stored["settled_at"] is not None
            assert (stored["settlement_kind"], stored["settlement_evidence_id"]) == (kind, finding.evidence_id)
            assert (stored["settlement_message_id"] is None) == (kind == "proposal")
    else:
        assert all(row["settled_at"] is None for row in rows)
    if candidate_evidence_id is not None and expected_outcome == "settled":
        assert {row.evidence_id for row in owned} == {candidate_evidence_id}
    readiness = await EFFECT_RECEIPTS.readiness(sessions, session_id)
    visible = {
        row.blob_id
        for row in readiness
        if (row.session_id, row.operation_id, row.operation_epoch, row.tool_call_id)
        == (fence.session_id, fence.operation_id, fence.operation_epoch, tool_call_id)
    }
    expected_visible = expected_blobs if not live_fence and expected_outcome in {"missing_evidence", "audited_partial"} else set()
    assert visible == expected_visible
    exported = await EFFECT_RECEIPTS.export(sessions, session_id)
    assert {(row.session_id, row.operation_id, row.operation_epoch, row.tool_call_id, row.blob_id) for row in exported} == {
        (row.session_id, row.operation_id, row.operation_epoch, row.tool_call_id, row.blob_id) for row in read
    }
    assert len(exported) == len(read)
    with engine.connect() as connection:
        assert connection.execute(blobs_query).all() == blobs_before
