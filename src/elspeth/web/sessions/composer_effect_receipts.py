"""Connection-bound Composer effect receipts and their durable audit reads."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import ColumnElement, Connection, Row, Select, String, insert, or_, select, tuple_, union, update
from sqlalchemy import cast as sql_cast

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_effect_receipts import (
    ComposerEffectReceipt,
    ComposerEffectReceiptFinding,
    ComposerToolCall,
    EffectArgumentsDigest,
    EffectKind,
    EffectOrigin,
    EffectResultSnapshot,
    EffectSnapshotWire,
    ForkCopy,
    ProposalAcceptance,
    SnapshotImport,
    UserRequest,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.contracts.tool_calls import StoredChatCalls
from elspeth.web.composer.audit import PrivateCandidateStatus
from elspeth.web.composer.diagnostic_evidence import (
    DIAGNOSTIC_EVIDENCE_KIND,
    DIAGNOSTIC_EVIDENCE_SCHEMA,
    ComposerDiagnosticEvidence,
    DiagnosticEvidenceIdentity,
    is_diagnostic_evidence_envelope,
)
from elspeth.web.coordination.composer_operation_authority import verify_historical_proposal_composer_binding_on_connection
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.sessions.models import (
    chat_messages_table,
    composer_async_operations_table,
    composer_tool_effect_receipts_table,
    composition_proposals_table,
    interpretation_events_table,
    proposal_events_table,
    quota_provider_attempts_table,
    session_operation_fences_table,
)
from elspeth.web.sessions.proposal_blob_refs import approval_custody_blob_ids
from elspeth.web.sessions.proposal_decoder import (
    _classify_authoritative_composition_proposal,
    _proposal_event_record_from_row,
    _proposal_record_from_row,
)
from elspeth.web.sessions.time_normalization import restore_utc
from elspeth.web.sessions.transcript_reads import read_assistant_calls, validate_transcript_private_custody

_EFFECT_ORIGIN_TYPES_BY_KIND: Mapping[SessionOperationKind, frozenset[type[EffectOrigin]]] = {
    SessionOperationKind.CREATE: frozenset({UserRequest, SnapshotImport}),
    SessionOperationKind.COMPOSE: frozenset({ComposerToolCall, UserRequest}),
    SessionOperationKind.PROPOSAL: frozenset({ProposalAcceptance}),
    SessionOperationKind.EXECUTE: frozenset(),
    SessionOperationKind.ARCHIVE: frozenset({UserRequest}),
    SessionOperationKind.PROGRESS: frozenset(),
    SessionOperationKind.BLOB_READ: frozenset(),
    SessionOperationKind.SESSION_FORK: frozenset({ForkCopy}),
}


def normalize_untyped_chat_tool_calls(tool_calls: StoredChatCalls | None, *, role: str) -> StoredChatCalls | None:
    """Normalize chat JSON and refuse private envelopes at an untyped writer."""
    normalized: StoredChatCalls | None = deep_thaw(tool_calls)
    if is_diagnostic_evidence_envelope(normalized) or (
        type(normalized) is list and any(is_diagnostic_evidence_envelope(value) for value in normalized)
    ):
        raise AuditIntegrityError("Private diagnostic evidence requires the typed chat writer")
    if role == "assistant":
        return read_assistant_calls(normalized)
    if role == "tool":
        from elspeth.web.composer.stored_tool_invocation import is_stored_tool_invocation_envelope
        from elspeth.web.composer.visible_tool_event import VISIBLE_TOOL_EVENT_KIND

        if (
            type(normalized) is not list
            or len(normalized) != 1
            or type(normalized[0]) is not dict
            or not (
                is_stored_tool_invocation_envelope(normalized[0])
                or ("_kind" in normalized[0] and normalized[0]["_kind"] == VISIBLE_TOOL_EVENT_KIND)
            )
        ):
            raise AuditIntegrityError("Tool row requires one stored companion")
    return normalized


def validate_effect_origin(conn: Connection, context: SessionOperationContext, origin: EffectOrigin) -> None:
    """Validate origin-carrying new-effect APIs on the mutation connection.

    Every tool-dispatching COMPOSE turn is job-owned. Non-job COMPOSE
    fences belong to human actions or recovery. A job's COMPOSE fence
    rules out a user request even before its first provider attempt.

    Run-output and recovery writers are origin-free.
    """
    if type(context) is not SessionOperationContext:
        raise AuditIntegrityError("Blob effect requires an owned session operation context")
    kind = context.operation_kind
    if kind not in _EFFECT_ORIGIN_TYPES_BY_KIND or type(origin) not in _EFFECT_ORIGIN_TYPES_BY_KIND[kind]:
        raise AuditIntegrityError("Blob effect origin does not have the required operation custody")

    fence = context.fence
    attempts = quota_provider_attempts_table.c
    composer_attempt = select(attempts.attempt_id).where(
        attempts.session_id == fence.session_id,
        attempts.operation_id == fence.operation_id,
        attempts.operation_epoch == fence.operation_epoch,
        attempts.source == "composer",
    )
    if type(origin) is ComposerToolCall:
        if origin.binding.fence != fence:
            raise AuditIntegrityError("Composer effect origin has different operation custody")
        bound_attempt = composer_attempt.where(
            attempts.attempt_id == origin.binding.provider_attempt_id,
            attempts.lease_token == fence.lease_token,
        )
        if not conn.execute(select(bound_attempt.exists())).scalar_one():
            raise AuditIntegrityError("Composer effect origin has no bound provider attempt")
    elif type(origin) is UserRequest:
        if conn.execute(select(composer_attempt.exists())).scalar_one():
            raise AuditIntegrityError("User effect origin has Composer provider custody")
        if kind is SessionOperationKind.COMPOSE:
            jobs = composer_async_operations_table.c
            composer_job = select(jobs.session_id).where(
                jobs.session_id == fence.session_id,
                jobs.session_operation_id == fence.operation_id,
                jobs.session_operation_epoch == fence.operation_epoch,
            )
            if conn.execute(select(composer_job.exists())).scalar_one():
                raise AuditIntegrityError("User effect origin has Composer job custody")


def validate_blob_creation_origin(conn: Connection, context: SessionOperationContext, origin: EffectOrigin) -> None:
    """Acceptance can apply an update or deletion, never create a file."""
    validate_effect_origin(conn, context, origin)
    if type(origin) is ProposalAcceptance:
        raise AuditIntegrityError("Proposal acceptance cannot create a blob")


def insert_composer_effect_receipt(
    conn: Connection,
    *,
    context: SessionOperationContext,
    origin: ComposerToolCall,
    effect_kind: EffectKind,
    arguments: EffectArgumentsDigest,
    snapshot: EffectResultSnapshot,
) -> None:
    """Insert on the effect transaction's connection, under its exact fence."""
    if type(origin) is not ComposerToolCall or type(snapshot) is not EffectResultSnapshot or not conn.in_transaction():
        raise AuditIntegrityError("Composer effect receipt requires an owned effect transaction and snapshot")
    if type(arguments) is not EffectArgumentsDigest:
        raise AuditIntegrityError("Composer effect receipt requires an owned arguments digest")
    validate_effect_origin(conn, context, origin)
    binding = origin.binding
    fence = binding.fence
    now = database_now(conn)
    fences = session_operation_fences_table.c
    live = select(fences.session_id).where(
        fences.session_id == fence.session_id,
        fences.operation_id == fence.operation_id,
        fences.operation_epoch == fence.operation_epoch,
        fences.operation_kind == SessionOperationKind.COMPOSE.value,
        fences.lease_token == fence.lease_token,
        fences.released_at.is_(None),
        fences.lease_expires_at > now,
    )
    messages = chat_messages_table.c
    anchor = select(messages.id).where(
        messages.id == binding.user_message_id, messages.session_id == fence.session_id, messages.role == "user"
    )
    if not all(conn.execute(select(live.exists(), anchor.exists())).one()):
        raise AuditIntegrityError("Composer effect receipt has no live fence or originating user message")
    jobs = composer_async_operations_table.c
    mismatched_job = select(jobs.operation_id).where(
        jobs.session_id == fence.session_id,
        jobs.session_operation_id == fence.operation_id,
        jobs.session_operation_epoch == fence.operation_epoch,
        jobs.user_message_id.is_distinct_from(binding.user_message_id),
    )
    if conn.execute(select(mismatched_job.exists())).scalar_one():
        raise AuditIntegrityError("Composer effect receipt conflicts with the Composer job user message")
    snapshot_json = snapshot.to_dict()
    receipt = ComposerEffectReceipt(
        session_id=fence.session_id,
        operation_id=fence.operation_id,
        operation_epoch=fence.operation_epoch,
        provider_attempt_id=binding.provider_attempt_id,
        user_message_id=binding.user_message_id,
        tool_call_id=binding.tool_call_id,
        tool_name=binding.tool_name,
        blob_id=snapshot.blob_id,
        effect_kind=effect_kind,
        arguments_hash=arguments.value,
        admission_reference=binding.admission_reference,
        result_snapshot=snapshot,
        result_hash=stable_hash(snapshot_json),
        candidate_evidence_id=binding.candidate_evidence_id,
        proposal_locator=binding.proposal_locator,
        created_at=now,
    )
    conn.execute(
        insert(composer_tool_effect_receipts_table).values(
            session_id=receipt.session_id,
            tool_call_id=receipt.tool_call_id,
            blob_id=receipt.blob_id,
            operation_id=receipt.operation_id,
            operation_epoch=receipt.operation_epoch,
            user_message_id=receipt.user_message_id,
            provider_attempt_id=receipt.provider_attempt_id,
            tool_name=receipt.tool_name,
            effect_kind=receipt.effect_kind.value,
            arguments_hash=receipt.arguments_hash,
            admission_reference=receipt.admission_reference,
            result_snapshot=snapshot_json,
            result_hash=receipt.result_hash,
            candidate_evidence_id=receipt.candidate_evidence_id,
            proposal_locator=str(receipt.proposal_locator) if receipt.proposal_locator is not None else None,
            created_at=receipt.created_at,
        )
    )


def _decode_receipt(row: Row[tuple[object, ...]]) -> ComposerEffectReceipt:
    raw_snapshot = row.result_snapshot
    if type(raw_snapshot) is not dict or raw_snapshot.keys() != {"blob_id", "content_hash", "size_bytes", "status"}:
        raise AuditIntegrityError("Stored Composer effect snapshot shape is invalid")
    if row.attempt_id is None or row.anchor_id is None:
        raise AuditIntegrityError("Stored Composer effect receipt has invalid provider or user custody")
    if row.job_id is not None and row.job_user_message_id != row.user_message_id:
        raise AuditIntegrityError("Stored Composer effect receipt conflicts with the Composer job user message")
    if type(row.created_at) is not datetime:
        raise AuditIntegrityError("Stored Composer effect receipt has an invalid timestamp")
    try:
        effect_kind = EffectKind(row.effect_kind)
        locator = UUID(row.proposal_locator) if row.proposal_locator is not None else None
        if locator is not None and str(locator) != row.proposal_locator:
            raise ValueError("noncanonical proposal locator")
    except (AttributeError, TypeError, ValueError) as error:
        raise AuditIntegrityError("Stored Composer effect kind or proposal locator is invalid") from error
    try:
        snapshot = EffectResultSnapshot(**cast(EffectSnapshotWire, raw_snapshot))
    except AuditIntegrityError as error:
        raise AuditIntegrityError(f"Stored Composer effect snapshot failed validation: {error}") from error
    return ComposerEffectReceipt(
        session_id=row.session_id,
        operation_id=row.operation_id,
        operation_epoch=row.operation_epoch,
        provider_attempt_id=row.provider_attempt_id,
        user_message_id=row.user_message_id,
        tool_call_id=row.tool_call_id,
        tool_name=row.tool_name,
        blob_id=row.blob_id,
        effect_kind=effect_kind,
        arguments_hash=row.arguments_hash,
        admission_reference=row.admission_reference,
        result_snapshot=snapshot,
        result_hash=row.result_hash,
        candidate_evidence_id=row.candidate_evidence_id,
        proposal_locator=locator,
        created_at=restore_utc(row.created_at),
    )


type _CallKey = tuple[str, int, str]


@dataclass(frozen=True, slots=True)
class _RetainedEvidence:
    message_id: str
    evidence: ComposerDiagnosticEvidence


def _evidence_correlation(document: ColumnElement[object]) -> tuple[ColumnElement[str], ColumnElement[str], ColumnElement[str]]:
    return (
        document["operation_id"].as_string(),
        sql_cast(document["operation_epoch"].as_string(), String),
        document["tool_call_id"].as_string(),
    )


def _is_private_evidence(first_envelope: ColumnElement[object]) -> ColumnElement[bool]:
    payload = first_envelope["evidence"]
    return or_(
        first_envelope["_kind"].as_string() == DIAGNOSTIC_EVIDENCE_KIND,
        payload["schema_version"].as_string() == DIAGNOSTIC_EVIDENCE_SCHEMA,
    )


def _read_evidence(
    conn: Connection, session_id: str, calls: frozenset[_CallKey], *, call_keys: Select[tuple[str, str, str]] | None
) -> dict[tuple[_CallKey, str], _RetainedEvidence]:
    messages = chat_messages_table.c
    first_envelope = messages.tool_calls[0]
    payload = first_envelope["evidence"]
    query = select(messages.id, messages.role, messages.writer_principal, messages.tool_calls).where(
        messages.session_id == session_id, _is_private_evidence(first_envelope)
    )
    if call_keys is not None:
        # A disagreement between either copy of a selected call's identity is
        # corruption. Retain the evidence if either copy refers to that call.
        query = query.where(
            or_(tuple_(*_evidence_correlation(first_envelope)).in_(call_keys), tuple_(*_evidence_correlation(payload)).in_(call_keys))
        )
    return _decode_evidence(conn.execute(query), session_id, calls)


def _read_settling_evidence(
    conn: Connection, session_id: str, call: _CallKey, *, message_id: str | None = None
) -> dict[tuple[_CallKey, str], _RetainedEvidence]:
    messages = chat_messages_table.c
    operation_id, epoch, tool_call_id = call
    locator = (
        messages.session_id == session_id,
        messages.private_call_operation_id == operation_id,
        messages.private_call_operation_epoch == epoch,
        messages.private_call_tool_call_id == tool_call_id,
    )
    query = select(
        messages.id,
        messages.role,
        messages.writer_principal,
        messages.tool_calls,
        messages.private_call_operation_id,
        messages.private_call_operation_epoch,
        messages.private_call_tool_call_id,
    )
    if message_id is None:
        query = query.where(*locator)
    else:
        # UNION deduplicates the new row and also finds it by PK if its key is corrupt.
        ids = union(select(messages.id).where(*locator), select(messages.id).where(messages.id == message_id))
        query = query.where(messages.id.in_(ids), messages.session_id == session_id)
    return _decode_evidence(conn.execute(query), session_id, frozenset({call}), require_locator=True)


def _decode_evidence(
    rows: Iterable[Row[tuple[object, ...]]], session_id: str, calls: frozenset[_CallKey], *, require_locator: bool = False
) -> dict[tuple[_CallKey, str], _RetainedEvidence]:
    evidence_by_call: dict[tuple[_CallKey, str], _RetainedEvidence] = {}
    for row in rows:
        if row.role != "audit" or row.writer_principal != "compose_loop" or type(row.tool_calls) is not list or len(row.tool_calls) != 1:
            raise AuditIntegrityError("Composer effect settlement requires dedicated private evidence")
        evidence = ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=session_id)
        call = (evidence.operation_id, evidence.operation_epoch, evidence.tool_call_id)
        if require_locator and (
            call not in calls or call != (row.private_call_operation_id, row.private_call_operation_epoch, row.private_call_tool_call_id)
        ):
            raise AuditIntegrityError("Composer effect settlement evidence differs from its stored call key")
        if call not in calls:
            continue
        domain = DiagnosticEvidenceIdentity.parse(evidence.evidence_id).domain
        key: tuple[_CallKey, str]
        if domain in {"tool-authoring", "tool-failure"}:
            key = (call, domain)
        elif domain == "planner-candidate":
            key = (call, evidence.evidence_id)
        else:
            continue
        if key in evidence_by_call:
            raise AuditIntegrityError("Composer effect settlement evidence identity repeats")
        evidence_by_call[key] = _RetainedEvidence(row.id, evidence)
    return evidence_by_call


def _proposal_evidence(conn: Connection, receipt: ComposerEffectReceipt) -> str | None:
    if receipt.proposal_locator is None:
        return None
    proposal_id = str(receipt.proposal_locator)
    row = conn.execute(select(composition_proposals_table).where(composition_proposals_table.c.id == proposal_id)).one_or_none()
    if row is None:
        return None
    events = proposal_events_table.c
    creation_rows = conn.execute(
        select(proposal_events_table).where(events.proposal_id == proposal_id, events.event_type == "proposal.created")
    ).all()
    if len(creation_rows) != 1:
        raise AuditIntegrityError("Composer effect proposal locator has no unique creation evidence")
    creation_event = _proposal_event_record_from_row(creation_rows[0])
    authority = _classify_authoritative_composition_proposal(row=_proposal_record_from_row(row), creation_event=creation_event)
    pipeline = authority.pipeline
    proposal = authority.row
    if (
        pipeline is None
        or str(proposal.session_id) != receipt.session_id
        or str(proposal.user_message_id) != receipt.user_message_id
        or proposal.tool_call_id != receipt.tool_call_id
        or proposal.tool_name != receipt.tool_name
        or proposal.tool_arguments_hash != receipt.arguments_hash
        or pipeline.admission_reference != receipt.admission_reference
        or pipeline.custody_result != "ready"
    ):
        raise AuditIntegrityError("Composer effect proposal locator refers to different custody")
    binding = pipeline.composer_operation
    if binding is None:
        raise AuditIntegrityError("Composer effect proposal locator has no Composer operation binding")
    if (binding.session_operation_id, binding.session_operation_epoch) != (
        receipt.operation_id,
        receipt.operation_epoch,
    ):
        raise AuditIntegrityError("Composer effect proposal locator refers to a different operation")
    verify_historical_proposal_composer_binding_on_connection(
        conn, binding=binding, session_id=proposal.session_id, user_message_id=proposal.user_message_id, actor=creation_event.actor
    )
    if receipt.blob_id not in approval_custody_blob_ids(pipeline.proposal):
        raise AuditIntegrityError("Approval custody receipt names a blob outside the proposed pipeline")
    return str(pipeline.creation_event_id)


def _classify_receipt(
    receipt: ComposerEffectReceipt, evidence: Mapping[tuple[_CallKey, str], _RetainedEvidence], proposal_evidence: str | None
) -> ComposerEffectReceiptFinding:
    if proposal_evidence is not None:
        return ComposerEffectReceiptFinding(receipt, "proposal_backed", proposal_evidence)
    call = (receipt.operation_id, receipt.operation_epoch, receipt.tool_call_id)
    if receipt.candidate_evidence_id is None:
        key = (call, "tool-authoring") if (call, "tool-authoring") in evidence else (call, "tool-failure")
        success_status = ComposerToolStatus.SUCCESS.value
    else:
        key = (call, receipt.candidate_evidence_id)
        success_status = PrivateCandidateStatus.ACCEPTED.value
    if key not in evidence:
        return ComposerEffectReceiptFinding(receipt, "missing_evidence", None)
    matching = evidence[key].evidence
    expected_tool = "composer_failure" if matching.status == "tool_failure" else receipt.tool_name
    if matching.tool_name != expected_tool:
        raise AuditIntegrityError("Composer effect evidence names a different tool")
    if matching.status in (PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED, PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED):
        return ComposerEffectReceiptFinding(receipt, "missing_evidence", None)
    # A generic failure fact describes the turn, not an admitted call.
    if matching.status != "tool_failure" and (matching.admission is None or matching.admission.reference != receipt.admission_reference):
        raise AuditIntegrityError("Composer effect evidence names a different admitted operation")
    if matching.status == success_status and receipt.proposal_locator is None:
        return ComposerEffectReceiptFinding(receipt, "settled", matching.evidence_id)
    return ComposerEffectReceiptFinding(receipt, "audited_partial", matching.evidence_id)


def _receipt_select(session_id: str, *, tool_call_id: str | None = None) -> Select[tuple[object, ...]]:
    table = composer_tool_effect_receipts_table
    attempts = quota_provider_attempts_table.c
    messages = chat_messages_table.c
    jobs = composer_async_operations_table.c
    receipt = table.c
    query = (
        select(
            table,
            attempts.attempt_id,
            messages.id.label("anchor_id"),
            jobs.operation_id.label("job_id"),
            jobs.user_message_id.label("job_user_message_id"),
        )
        .outerjoin(
            quota_provider_attempts_table,
            (attempts.attempt_id == receipt.provider_attempt_id)
            & (attempts.session_id == receipt.session_id)
            & (attempts.operation_id == receipt.operation_id)
            & (attempts.operation_epoch == receipt.operation_epoch)
            & (attempts.source == "composer"),
        )
        .outerjoin(
            chat_messages_table,
            (messages.id == receipt.user_message_id) & (messages.session_id == receipt.session_id) & (messages.role == "user"),
        )
        .outerjoin(
            composer_async_operations_table,
            (jobs.session_id == receipt.session_id)
            & (jobs.session_operation_id == receipt.operation_id)
            & (jobs.session_operation_epoch == receipt.operation_epoch),
        )
        .where(receipt.session_id == session_id)
    )
    if tool_call_id is not None:
        query = query.where(receipt.tool_call_id == tool_call_id)
    return query


@dataclass(frozen=True, slots=True)
class _Settlement:
    kind: str
    evidence_id: str
    message_id: str | None


def _settlement(finding: ComposerEffectReceiptFinding, evidence: Mapping[tuple[_CallKey, str], _RetainedEvidence]) -> _Settlement | None:
    evidence_id = finding.evidence_id
    if evidence_id is None:
        return None
    if finding.outcome == "proposal_backed":
        return _Settlement("proposal", evidence_id, None)
    if finding.outcome != "settled":
        return None
    receipt = finding.receipt
    call = (receipt.operation_id, receipt.operation_epoch, receipt.tool_call_id)
    if receipt.candidate_evidence_id is not None:
        return _Settlement("planner_candidate", evidence_id, evidence[call, receipt.candidate_evidence_id].message_id)
    return _Settlement("invocation", evidence_id, evidence[call, "tool-authoring"].message_id)


def _settle_receipt(conn: Connection, receipt: ComposerEffectReceipt, settlement: _Settlement) -> None:
    """Record one validated settlement in the transaction that wrote its evidence."""
    columns = composer_tool_effect_receipts_table.c
    settled_at = database_now(conn)
    result = conn.execute(
        update(composer_tool_effect_receipts_table)
        .where(
            columns.session_id == receipt.session_id,
            columns.tool_call_id == receipt.tool_call_id,
            columns.blob_id == receipt.blob_id,
            columns.settled_at.is_(None),
        )
        .values(
            settled_at=settled_at,
            settlement_kind=settlement.kind,
            settlement_evidence_id=settlement.evidence_id,
            settlement_message_id=settlement.message_id,
        )
    )
    if result.rowcount != 1:
        raise AuditIntegrityError("Composer effect receipt settlement lost its compare-and-set")


def settle_composer_effect_receipts_for_evidence(conn: Connection, evidence: ComposerDiagnosticEvidence, *, message_id: str) -> None:
    """Use the stored evidence verdict for receipts on this exact call and epoch."""
    domain = DiagnosticEvidenceIdentity.parse(evidence.evidence_id).domain
    if domain not in {"tool-authoring", "tool-failure", "planner-candidate"}:
        return
    columns = composer_tool_effect_receipts_table.c
    candidate_id = evidence.evidence_id if domain == "planner-candidate" else None
    query = _receipt_select(evidence.session_id, tool_call_id=evidence.tool_call_id).where(
        columns.operation_id == evidence.operation_id,
        columns.operation_epoch == evidence.operation_epoch,
        columns.candidate_evidence_id == candidate_id,
        columns.proposal_locator.is_(None),
        columns.settled_at.is_(None),
    )
    receipts = tuple(_decode_receipt(row) for row in conn.execute(query))
    if not receipts:
        return
    call = (evidence.operation_id, evidence.operation_epoch, evidence.tool_call_id)
    retained = _read_settling_evidence(conn, evidence.session_id, call, message_id=message_id)
    for receipt in receipts:
        settlement = _settlement(_classify_receipt(receipt, retained, None), retained)
        if settlement is not None and settlement.message_id == message_id:
            _settle_receipt(conn, receipt, settlement)


def settle_composer_effect_receipts_for_proposal(conn: Connection, *, session_id: str, tool_call_id: str, proposal_id: str) -> None:
    """Settle approval receipts against the proposal just written on this connection."""
    columns = composer_tool_effect_receipts_table.c
    query = _receipt_select(session_id, tool_call_id=tool_call_id).where(
        columns.proposal_locator == proposal_id, columns.settled_at.is_(None)
    )
    retained_by_call: dict[_CallKey, dict[tuple[_CallKey, str], _RetainedEvidence]] = {}
    for row in conn.execute(query):
        receipt = _decode_receipt(row)
        call = (receipt.operation_id, receipt.operation_epoch, receipt.tool_call_id)
        if call not in retained_by_call:
            retained_by_call[call] = _read_settling_evidence(conn, session_id, call)
        retained = retained_by_call[call]
        settlement = _settlement(_classify_receipt(receipt, retained, _proposal_evidence(conn, receipt)), retained)
        if settlement is not None:
            _settle_receipt(conn, receipt, settlement)


def read_composer_effect_receipts(
    conn: Connection, session_id: UUID, *, unsettled_only: bool = False
) -> tuple[ComposerEffectReceiptFinding, ...]:
    """Classify receipts from one read snapshot of the session and its fence.

    Readiness is a bounded projection of marker-NULL receipts outside live
    fences. Corruption after settlement in the marker, evidence, proposal
    rows or receipt is outside that projection. Full export is authoritative:
    it reconstructs settlement and verifies any retained marker.
    """
    sid = str(session_id)
    validate_transcript_private_custody(conn, sid)
    columns = composer_tool_effect_receipts_table.c
    query = _receipt_select(sid)
    call_keys = None
    if unsettled_only:
        fences = session_operation_fences_table.c
        live = select(fences.session_id).where(
            fences.session_id == columns.session_id,
            fences.operation_id == columns.operation_id,
            fences.operation_epoch == columns.operation_epoch,
            fences.operation_kind == SessionOperationKind.COMPOSE.value,
            fences.released_at.is_(None),
            fences.lease_expires_at > database_now(conn),
        )
        candidates = (columns.session_id == sid, columns.settled_at.is_(None), ~live.exists())
        query = query.where(*candidates)
        call_keys = select(columns.operation_id, sql_cast(columns.operation_epoch, String), columns.tool_call_id).where(*candidates)
    rows = conn.execute(query.order_by(columns.created_at, columns.tool_call_id, columns.blob_id)).all()
    receipts = tuple(_decode_receipt(row) for row in rows)
    if not receipts:
        return ()
    evidence = _read_evidence(
        conn,
        sid,
        frozenset((receipt.operation_id, receipt.operation_epoch, receipt.tool_call_id) for receipt in receipts),
        call_keys=call_keys,
    )
    findings: list[ComposerEffectReceiptFinding] = []
    for row, receipt in zip(rows, receipts, strict=True):
        finding = _classify_receipt(receipt, evidence, _proposal_evidence(conn, receipt))
        if unsettled_only:
            if finding.outcome in {"missing_evidence", "audited_partial"}:
                findings.append(finding)
            continue
        stored_marker = (row.settlement_kind, row.settlement_evidence_id, row.settlement_message_id)
        if row.settled_at is not None or any(value is not None for value in stored_marker):
            settlement = _settlement(finding, evidence)
            if (
                type(row.settled_at) is not datetime
                or settlement is None
                or stored_marker != (settlement.kind, settlement.evidence_id, settlement.message_id)
            ):
                raise AuditIntegrityError("Stored Composer effect receipt marker conflicts with its settlement evidence")
        findings.append(finding)
    return tuple(findings)


def durable_composer_tool_call_ids(conn: Connection, session_id: UUID) -> frozenset[str]:
    """Return the session-wide admission set, independent of receipt settlement."""
    sid = str(session_id)
    chat = chat_messages_table.c
    proposals = composition_proposals_table.c
    interpretations = interpretation_events_table.c
    receipts = composer_tool_effect_receipts_table.c
    query = (
        select(chat.tool_call_id)
        .where(chat.session_id == sid, chat.role == "tool", chat.tool_call_id.is_not(None))
        .union(
            select(proposals.tool_call_id).where(proposals.session_id == sid),
            select(interpretations.tool_call_id).where(interpretations.session_id == sid, interpretations.tool_call_id.is_not(None)),
            select(receipts.tool_call_id).where(receipts.session_id == sid),
        )
    )
    return frozenset(conn.execute(query).scalars())
