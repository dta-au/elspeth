"""Pipeline proposal audit payloads and persisted authority verification."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypedDict, cast
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import Connection, func, insert, select, update

from elspeth.contracts.composer_audit import ComposerToolStatus, PipelineDispatchAuditPayload
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.literal_values import literal_values
from elspeth.web.compartments import is_compartment_id
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.pipeline_commit import PipelineDispatchAuditBinding
from elspeth.web.composer.pipeline_planner import PipelinePlanResult
from elspeth.web.composer.pipeline_proposal import (
    composition_content_hash,
)
from elspeth.web.composer.redaction import semantic_redacted_pipeline_arguments_hash
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation, indexed_invocation_call_id, invocation_call_id_predicate
from elspeth.web.composer_metadata import ComposerMetadata
from elspeth.web.coordination.repository import (
    _ForkCreationTransaction,
)
from elspeth.web.sessions._persist_payload import RedactedToolRow
from elspeth.web.sessions.converters import state_from_committed_record
from elspeth.web.sessions.models import (
    chat_messages_table,
    composition_proposals_table,
    composition_states_table,
    proposal_blob_effect_receipts_table,
    proposal_events_table,
    sessions_table,
)
from elspeth.web.sessions.pipeline_settlement_payloads import PipelineAcceptedEvidence
from elspeth.web.sessions.proposal_decoder import (
    _PIPELINE_CREATED_FIELDS as _PIPELINE_CREATED_FIELDS,
)
from elspeth.web.sessions.proposal_decoder import (
    _PIPELINE_CREATED_SCHEMA as _PIPELINE_CREATED_SCHEMA,
)
from elspeth.web.sessions.proposal_decoder import (
    _TOOL_PROPOSAL_CREATED_FIELDS as _TOOL_PROPOSAL_CREATED_FIELDS,
)
from elspeth.web.sessions.proposal_decoder import (
    _classify_authoritative_composition_proposal as _classify_authoritative_composition_proposal,
)
from elspeth.web.sessions.proposal_decoder import (
    _pipeline_audit_payload_hash as _pipeline_audit_payload_hash,
)
from elspeth.web.sessions.proposal_decoder import (
    _pipeline_creation_reference as _pipeline_creation_reference,
)
from elspeth.web.sessions.proposal_decoder import (
    _pipeline_private_arguments_hash as _pipeline_private_arguments_hash,
)
from elspeth.web.sessions.proposal_decoder import (
    _pipeline_provenance_hash as _pipeline_provenance_hash,
)
from elspeth.web.sessions.proposal_decoder import (
    _pipeline_public_metadata as _pipeline_public_metadata,
)
from elspeth.web.sessions.proposal_decoder import (
    _proposal_base_payload as _proposal_base_payload,
)
from elspeth.web.sessions.proposal_decoder import (
    _proposal_event_record_from_row as _proposal_event_record_from_row,
)
from elspeth.web.sessions.proposal_decoder import (
    _proposal_record_from_row as _proposal_record_from_row,
)
from elspeth.web.sessions.proposal_decoder import (
    _restore_authoritative_pipeline_proposal as _restore_authoritative_pipeline_proposal,
)
from elspeth.web.sessions.proposal_decoder import (
    _tool_proposal_created_payload as _tool_proposal_created_payload,
)
from elspeth.web.sessions.protocol import (
    AuthoritativePipelineProposal,
    CompositionStateData,
    PipelineDispatchRecovery,
    PipelineProposalRejectionReason,
    SessionForkCreationTransaction,
    ToolCallIDMismatchError,
    ordinary_proposal_rejected_payload,
)

if TYPE_CHECKING:
    from elspeth.web.sessions.service import SessionServiceImpl

_PROPOSAL_COMPOSER_PROVENANCE_FIELDS = (
    "composer_model_identifier",
    "composer_model_version",
    "composer_provider",
    "composer_skill_hash",
    "tool_arguments_hash",
)


_PIPELINE_REJECTION_REASONS = frozenset(literal_values(PipelineProposalRejectionReason))
_EVENT_WITH_OWNER = select(proposal_events_table, sessions_table.c.user_id).join(sessions_table)

_PIPELINE_REJECTED_FIELDS = frozenset(
    {
        "schema",
        "tool_call_id",
        "tool_name",
        "status",
        "outcome",
        "reason_code",
        "draft_hash",
        "dispatch",
    }
)


class _PipelineCreatedEventPayload(TypedDict):
    schema: str
    tool_call_id: str
    tool_name: str
    status: str
    draft_hash: str
    base: dict[str, str]
    repair_count: int
    skill_hash: str
    custody_result: str
    private_arguments_hash: str
    provenance_hash: str
    audit_payload_hash: str
    composer_operation: dict[str, str | int] | None
    admission_reference: str
    candidate_evidence_id: str | None


class _PipelineRejectedEventPayload(TypedDict):
    schema: str
    tool_call_id: str
    tool_name: str
    status: str
    outcome: str
    reason_code: PipelineProposalRejectionReason
    draft_hash: str
    dispatch: PipelineDispatchAuditPayload | None


def _pipeline_created_payload(
    *,
    session_id: UUID,
    plan: PipelinePlanResult,
    user_message_id: UUID | None,
    composer_model_identifier: str,
    composer_model_version: str,
    composer_provider: str,
    summary: str,
    rationale: str,
    affects: Sequence[str],
    arguments_redacted_json: Mapping[str, Any],
) -> _PipelineCreatedEventPayload:
    proposal = plan.proposal
    tool_arguments_hash = composer_authority_hash(proposal.pipeline)
    if plan.admission is None:
        raise AuditIntegrityError("pipeline proposal creation requires the admission of its call")
    reference = _pipeline_creation_reference(
        plan.admission, session_id=session_id, candidate_evidence_id=plan.candidate_evidence_id, base=proposal.base
    )
    payload: _PipelineCreatedEventPayload = {
        "schema": _PIPELINE_CREATED_SCHEMA,
        "composer_operation": None,
        "admission_reference": reference,
        "candidate_evidence_id": plan.candidate_evidence_id,
        "tool_call_id": plan.tool_call_id,
        "tool_name": "set_pipeline",
        "status": "pending",
        "draft_hash": proposal.draft_hash,
        "base": _proposal_base_payload(proposal.base),
        "repair_count": proposal.repair_count,
        "skill_hash": proposal.skill_hash,
        "custody_result": plan.custody_result,
        "private_arguments_hash": _pipeline_private_arguments_hash(proposal.pipeline),
        "audit_payload_hash": _pipeline_audit_payload_hash(
            summary=summary,
            rationale=rationale,
            affects=affects,
            arguments_redacted_json=arguments_redacted_json,
        ),
        "provenance_hash": _pipeline_provenance_hash(
            user_message_id=user_message_id,
            composer_model_identifier=composer_model_identifier,
            composer_model_version=composer_model_version,
            composer_provider=composer_provider,
            composer_skill_hash=proposal.skill_hash,
            tool_arguments_hash=tool_arguments_hash,
        ),
    }
    return payload


def _composition_state_data_content_hash(state: CompositionStateData) -> str:
    return composer_authority_hash(
        {
            "sources": state.sources,
            "nodes": state.nodes,
            "edges": state.edges,
            "outputs": state.outputs,
            "metadata": state.metadata_,
        }
    )


def _valid_compartment_ingress_metadata(value: object) -> bool:
    """Keep ingress metadata in the exact, content-free evidence shape."""
    if type(value) is not dict or set(value) != {"text_sha256", "foreign_compartment_ids"}:
        return False
    digest = value["text_sha256"]
    foreign_ids = value["foreign_compartment_ids"]
    return (
        is_lower_sha256_hex(digest)
        and type(foreign_ids) is list
        and all(type(identifier) is str and is_compartment_id(identifier) for identifier in foreign_ids)
        and foreign_ids == sorted(set(foreign_ids))
    )


def _valid_chat_ingress_inputs_metadata(value: object) -> bool:
    """Accept only ordered, distinct durable chat IDs with exact content-free evidence."""
    if type(value) is not list:
        return False
    seen: set[str] = set()
    for item in value:
        if type(item) is not dict or set(item) != {"message_id", "text_sha256", "foreign_compartment_ids"}:
            return False
        message_id = item["message_id"]
        if type(message_id) is not str:
            return False
        try:
            if str(UUID(message_id)) != message_id:
                return False
        except ValueError:
            return False
        if message_id in seen or not _valid_compartment_ingress_metadata(
            {"text_sha256": item["text_sha256"], "foreign_compartment_ids": item["foreign_compartment_ids"]}
        ):
            return False
        seen.add(message_id)
    return True


def _final_composer_metadata_hash(metadata: ComposerMetadata | None) -> str:
    return stable_hash(
        {
            "schema": "composer.pipeline-final-metadata.v1",
            "metadata": deep_thaw(metadata),
        }
    )


def _validated_pipeline_rejection_reason(value: object) -> PipelineProposalRejectionReason:
    if type(value) is not str or value not in _PIPELINE_REJECTION_REASONS:
        raise AuditIntegrityError("pipeline proposal rejection reason is outside the closed vocabulary")
    return cast(PipelineProposalRejectionReason, value)


def _pipeline_rejected_payload(
    *,
    authority: AuthoritativePipelineProposal,
    reason: PipelineProposalRejectionReason,
    dispatch: PipelineDispatchAuditBinding | None,
) -> _PipelineRejectedEventPayload:
    reason = _validated_pipeline_rejection_reason(reason)
    outcome = "rejected" if reason == "operator_rejected" else "superseded" if reason == "superseded" else "failed"
    return {
        "schema": "pipeline_proposal_rejected.v1",
        "tool_call_id": authority.row.tool_call_id,
        "tool_name": "set_pipeline",
        "status": "rejected",
        "outcome": outcome,
        "reason_code": reason,
        "draft_hash": authority.proposal.draft_hash,
        "dispatch": dispatch.to_dict() if dispatch is not None else None,
    }


def reject_unpublished_proposals(conn: Connection, *, session_id: str, failed_fence: str, now: datetime) -> None:
    """Close only proposals based on private versions, under the terminal transaction's session lock."""
    states = composition_states_table.c
    proposals = composition_proposals_table.c
    private = select(states.id).where(states.session_id == session_id, states.creator_operation_id == failed_fence)
    pending = select(composition_proposals_table).where(
        proposals.session_id == session_id, proposals.status == "pending", proposals.base_state_id.in_(private)
    )
    for row in conn.execute(pending).all():
        events = conn.execute(
            select(proposal_events_table).where(
                proposal_events_table.c.session_id == session_id,
                proposal_events_table.c.proposal_id == row.id,
            )
        ).all()
        if len(events) != 1 or events[0].event_type != "proposal.created" or events[0].id != row.audit_event_id:
            raise AuditIntegrityError("Unpublished pending proposal lacks its unique creation event")
        authority = _classify_authoritative_composition_proposal(
            row=_proposal_record_from_row(row), creation_event=_proposal_event_record_from_row(events[0])
        )
        if (
            conn.scalar(
                select(proposal_blob_effect_receipts_table.c.proposal_id).where(proposal_blob_effect_receipts_table.c.proposal_id == row.id)
            )
            is not None
        ):
            raise AuditIntegrityError("Unpublished proposal already has an applied blob effect")
        event_id = str(uuid4())
        conn.execute(
            insert(proposal_events_table).values(
                id=event_id,
                session_id=session_id,
                proposal_id=row.id,
                actor="composer_turn",
                event_type="proposal.rejected",
                created_at=now,
                payload=ordinary_proposal_rejected_payload()
                if authority.pipeline is None
                else _pipeline_rejected_payload(authority=authority.pipeline, reason="superseded", dispatch=None),
            )
        )
        changed = conn.execute(
            update(composition_proposals_table)
            .where(proposals.session_id == session_id, proposals.id == row.id, proposals.status == "pending")
            .values(status="rejected", audit_event_id=event_id, updated_at=now)
        )
        if changed.rowcount != 1:
            raise AuditIntegrityError("Unpublished proposal disposition lost its pending authority")


def _load_pipeline_dispatch_envelope_groups(conn: Connection, *, session_id: str) -> Mapping[str, tuple[JsonValue, ...]]:
    """Read the session's ``tool_calls`` once and group envelopes by invocation call id.

    The owner selects candidates by exact call id. Recovery decodes matching
    envelopes in row and list order, preserving duplicates and malformed
    same-call evidence for the custody verdict.
    """
    rows = conn.execute(select(chat_messages_table.c.tool_calls).where(chat_messages_table.c.session_id == session_id)).fetchall()
    groups: dict[str, list[JsonValue]] = {}
    for row in rows:
        tool_calls: JsonValue = row.tool_calls
        if type(tool_calls) is not list:
            continue
        for envelope in tool_calls:
            tool_call_id = indexed_invocation_call_id(envelope)
            if tool_call_id is None:
                continue
            if tool_call_id not in groups:
                groups[tool_call_id] = []
            groups[tool_call_id].append(envelope)
    return MappingProxyType({tool_call_id: tuple(envelopes) for tool_call_id, envelopes in groups.items()})


def _dispatch_envelopes_for_call(conn: Connection, session_id: str, call_id: str) -> Iterable[JsonValue]:
    """Select matching rows in SQL, retaining duplicate evidence in any slot."""
    calls = chat_messages_table.c.tool_calls
    matches = invocation_call_id_predicate(conn.dialect.name, call_id)
    rows = conn.scalars(select(calls).where(chat_messages_table.c.session_id == session_id, matches).execution_options(yield_per=1))
    for row in rows:
        if type(row) is list:
            yield from (item for item in row if indexed_invocation_call_id(item) == call_id)


class PipelineDispatchEnvelopeIndex:
    """One transaction's dispatch envelopes, grouped by invocation ``tool_call_id``.

    Listing proposals verifies dispatch custody for every committed and
    dispatch-bearing rejected proposal; sharing one index across that loop
    reads the session's ``chat_messages.tool_calls`` history once instead of
    once per proposal. The history is read lazily, on first use, so a list
    with no dispatch-bearing proposal still reads nothing. The index is bound
    to the connection and session it was built for and refuses any other, so
    it cannot carry rows across a transaction. Each lookup returns fresh deep
    copies, so a consumer sees exactly what a per-call decode gave it.
    """

    __slots__ = ("_conn", "_groups", "_keyed", "_session_id")

    def __init__(self, conn: Connection, *, session_id: str, keyed: bool = False) -> None:
        self._conn = conn
        self._keyed = keyed
        self._session_id = session_id
        self._groups: Mapping[str, tuple[JsonValue, ...]] | None = None

    def envelopes_for(self, conn: Connection, *, session_id: str, tool_call_id: str) -> Iterable[JsonValue]:
        """Return every envelope whose ``invocation.tool_call_id`` equals ``tool_call_id``."""
        if conn is not self._conn or session_id != self._session_id:
            raise AuditIntegrityError("pipeline dispatch envelope index was used outside its transaction")
        if self._keyed:
            return _dispatch_envelopes_for_call(conn, session_id, tool_call_id)
        if self._groups is None:
            self._groups = _load_pipeline_dispatch_envelope_groups(conn, session_id=session_id)
        envelopes = self._groups[tool_call_id] if tool_call_id in self._groups else ()
        return tuple(copy.deepcopy(envelope) for envelope in envelopes)


def _persisted_pipeline_dispatch_content_hashes(
    conn: Connection,
    *,
    session_id: str,
    dispatch: PipelineDispatchAuditBinding,
    dispatch_index: PipelineDispatchEnvelopeIndex | None = None,
) -> tuple[str, ...]:
    """Return content hashes from exact durable redacted dispatch envelopes.

    ``dispatch_index`` lets a caller verifying several proposals in one
    transaction share one history read; without it this call reads the
    session's history itself, once, as a single-proposal check always has.
    """
    if dispatch_index is None:
        dispatch_index = PipelineDispatchEnvelopeIndex(conn, session_id=session_id)
    matches: list[str] = []
    for envelope in dispatch_index.envelopes_for(conn, session_id=session_id, tool_call_id=dispatch.tool_call_id):
        try:
            recovery = _pipeline_dispatch_recovery_from_envelope(
                envelope,
                expected_tool_call_id=dispatch.tool_call_id,
            )
        except AuditIntegrityError as exc:
            raise AuditIntegrityError("pipeline dispatch audit evidence is malformed") from exc
        if recovery is None:
            continue
        if recovery.binding != dispatch:
            raise AuditIntegrityError("pipeline successful dispatch evidence does not match the terminal binding")
        matches.append(recovery.executor_content_hash)
    return tuple(matches)


def _pipeline_dispatch_recovery_from_envelope(
    envelope: JsonValue,
    *,
    expected_tool_call_id: str,
) -> PipelineDispatchRecovery | None:
    """Restore one successful same-call dispatch; ignore unrelated, failed and staged attempts."""
    if indexed_invocation_call_id(envelope) != expected_tool_call_id:
        return None
    invocation = StoredToolInvocation.from_envelope(envelope)
    if invocation.tool_name != "set_pipeline":
        raise AuditIntegrityError("pipeline dispatch call id is bound to a different tool")
    if invocation.status is not ComposerToolStatus.SUCCESS or invocation.staged_proposal_id is not None:
        return None
    binding = PipelineDispatchAuditBinding.from_stored_invocation(invocation)
    result_canonical = invocation.result_canonical
    if result_canonical is None:
        raise AuditIntegrityError("pipeline dispatch result canonical is malformed")
    try:
        result_payload = json.loads(result_canonical)
    except json.JSONDecodeError as exc:
        raise AuditIntegrityError("pipeline dispatch result canonical is malformed") from exc
    if type(result_payload) is not dict:
        raise AuditIntegrityError("pipeline dispatch result payload is malformed")
    content_hash_schema = result_payload["pipeline_content_hash_schema"] if "pipeline_content_hash_schema" in result_payload else None
    if content_hash_schema != "composer.pipeline-dispatch-result.v1":
        raise AuditIntegrityError("pipeline dispatch result content schema is malformed")
    content_hash = result_payload["pipeline_content_hash"] if "pipeline_content_hash" in result_payload else None
    if not is_lower_sha256_hex(content_hash):
        raise AuditIntegrityError("pipeline dispatch result content hash is malformed")
    return PipelineDispatchRecovery(binding=binding, executor_content_hash=content_hash, version_before=invocation.version_before)


def _normalize_optional_provenance_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized if normalized else None


def _normalize_proposal_composer_provenance(
    *,
    composer_model_identifier: str | None,
    composer_model_version: str | None,
    composer_provider: str | None,
    composer_skill_hash: str | None,
    tool_arguments_hash: str | None,
) -> dict[str, str | None]:
    raw = {
        "composer_model_identifier": composer_model_identifier,
        "composer_model_version": composer_model_version,
        "composer_provider": composer_provider,
        "composer_skill_hash": composer_skill_hash,
        "tool_arguments_hash": tool_arguments_hash,
    }
    normalized = {name: _normalize_optional_provenance_text(value) for name, value in raw.items()}
    if any(value is not None for value in raw.values()):
        missing = tuple(name for name in _PROPOSAL_COMPOSER_PROVENANCE_FIELDS if normalized[name] is None)
        if missing:
            raise AuditIntegrityError(
                "composer provenance for composition proposals requires all fields to be non-blank "
                f"when any are supplied; missing: {', '.join(missing)}"
            )
    return normalized


def _assert_state_in_session(
    conn: Connection,
    *,
    state_id: str,
    expected_session_id: str,
    caller: str,
) -> None:
    """Offensive guard: composition state must belong to the expected session.

    Catches cross-session reference bugs at the service boundary, before
    they hit the DB-level composite FK. Produces a diagnostic naming the
    caller, the state, and the session mismatch — something a generic
    ``IntegrityError`` cannot.

    Raises ``RuntimeError`` because a cross-session reference is a bug
    in caller code, not invalid user input. The audit trail records the
    attempted violation through the standard exception path.

    Contrast with ``revert_state_for_operation_receipt``, which raises
    ``ValueError`` for an equivalent-looking cross-session check on
    purpose: that method receives the state_id from the HTTP body and
    must map an unknown / non-owned state to 404 rather than 500. The
    exception type is load-bearing and encodes whether the caller
    (RuntimeError) or the user (ValueError) is wrong.
    """
    state_session_id = conn.execute(select(composition_states_table.c.session_id).where(composition_states_table.c.id == state_id)).scalar()
    if state_session_id is None:
        raise RuntimeError(f"{caller}: composition_state_id={state_id!r} does not exist (expected in session={expected_session_id!r})")
    if state_session_id != expected_session_id:
        raise RuntimeError(
            f"{caller}: composition_state_id={state_id!r} belongs to session "
            f"{state_session_id!r}, not {expected_session_id!r} — cross-session "
            f"reference is a contract violation"
        )


def _assert_parent_assistant_message(
    conn: Connection,
    *,
    parent_assistant_id: str,
    session_id: str,
    caller: str,
) -> None:
    """Offensive guard for tool rows.

    The composite FK on ``(parent_assistant_id, session_id)`` proves
    same-session existence at the DB layer, but SQL CHECK constraints
    cannot portably inspect the referenced row's ``role`` column.
    Service writers must therefore reject tool rows whose parent id
    exists in the same session but does not belong to an assistant
    message — otherwise a tool row could legally point at a user or
    system message and the audit trail would record a false parent
    relationship.

    Raises ``RuntimeError`` because a wrong-role parent reference is a
    bug in caller code, not invalid user input. The exception type
    mirrors ``_assert_state_in_session`` above and is load-bearing:
    it routes to a 500 in the route layer, not a 4xx for the user.
    """
    role = conn.execute(
        select(chat_messages_table.c.role).where(
            chat_messages_table.c.id == parent_assistant_id,
            chat_messages_table.c.session_id == session_id,
        )
    ).scalar_one_or_none()
    if role != "assistant":
        raise RuntimeError(
            f"{caller}: parent_assistant_id={parent_assistant_id!r} must reference "
            f"an assistant message in session={session_id!r}; got role={role!r}"
        )


def _assert_assistant_row_has_audit_content(
    *,
    content: str,
    raw_content: str | None,
    tool_calls: Any,
    caller: str,
) -> None:
    """Reject assistant rows that carry no auditable model output."""
    if content.strip():
        return
    if raw_content is not None and raw_content.strip():
        return
    if tool_calls:
        return
    raise AuditIntegrityError(f"{caller}: refusing to persist empty assistant audit row with no raw_content and no tool_calls")


def _validate_tool_call_id_set_equality(
    *,
    redacted_assistant_tool_calls: tuple[Mapping[str, Any], ...],
    redacted_tool_rows: tuple[RedactedToolRow, ...],
) -> None:
    """Raise ``ToolCallIDMismatchError`` if the assistant's
    ``tool_calls`` IDs and the tool rows' ``tool_call_id`` values are
    not the same unique set.

    Four failure axes — any of them raises:

    - ``missing``: assistant ID with no tool row
    - ``extra``: tool row with no assistant ID
    - ``duplicates_in_assistant``: ID twice in tool_calls
    - ``duplicates_in_rows``: ID twice in tool rows

    All four are reported simultaneously so the diagnostic shows the
    full picture in one shot. The empty-empty case is valid.

    Pure function of caller arguments; called BEFORE
    ``_engine.begin()`` (pre-lock, pre-transaction) so a contract
    violation cannot leave a half-written audit trail behind.
    """
    assistant_ids: list[str] = [
        # ``id`` key is contractually present (OpenAI/LiteLLM tool-call
        # shape requires it). If it's missing, that's an upstream
        # framework bug, not data we should defend against.
        tc["id"]
        for tc in redacted_assistant_tool_calls
    ]
    row_ids: list[str] = [row.tool_call_id for row in redacted_tool_rows]

    assistant_set = set(assistant_ids)
    row_set = set(row_ids)
    missing = frozenset(assistant_set - row_set)
    extra = frozenset(row_set - assistant_set)
    duplicates_in_assistant = frozenset(i for i in assistant_set if assistant_ids.count(i) > 1)
    duplicates_in_rows = frozenset(i for i in row_set if row_ids.count(i) > 1)

    if missing or extra or duplicates_in_assistant or duplicates_in_rows:
        raise ToolCallIDMismatchError(
            missing=missing,
            extra=extra,
            duplicates_in_assistant=duplicates_in_assistant,
            duplicates_in_rows=duplicates_in_rows,
        )


def _dispatch_matches_proposal(dispatch: PipelineDispatchAuditBinding, authority: AuthoritativePipelineProposal) -> bool:
    arguments_hash = semantic_redacted_pipeline_arguments_hash(authority.row.arguments_redacted_json)
    return dispatch.tool_call_id == authority.row.tool_call_id and dispatch.arguments_hash == arguments_hash


def _verify_committed_pipeline_authority(
    conn: Connection,
    *,
    service: SessionServiceImpl,
    authority: AuthoritativePipelineProposal,
    dispatch_index: PipelineDispatchEnvelopeIndex | None = None,
) -> None:
    """Verify the complete already-committed outcome used by HTTP retries."""
    sid = str(authority.row.session_id)
    pid = str(authority.row.id)
    terminal_rows = conn.execute(
        _EVENT_WITH_OWNER.where(proposal_events_table.c.session_id == sid)
        .where(proposal_events_table.c.proposal_id == pid)
        .where(proposal_events_table.c.event_type.in_(("proposal.accepted", "proposal.rejected")))
    ).fetchall()
    if len(terminal_rows) != 1 or terminal_rows[0].event_type != "proposal.accepted":
        raise AuditIntegrityError("committed pipeline proposal must have one accepted terminal event")
    terminal = _proposal_event_record_from_row(terminal_rows[0])
    payload = terminal.payload
    if type(payload) is not PipelineAcceptedEvidence:
        raise AuditIntegrityError("committed pipeline proposal terminal payload is malformed")
    row = authority.row
    if row.audit_event_id != terminal.id:
        raise AuditIntegrityError("committed pipeline proposal terminal event pointer is malformed")
    if row.committed_state_id is None:
        raise AuditIntegrityError("committed pipeline proposal is missing committed state")
    dispatch = PipelineDispatchAuditBinding.from_payload(payload.dispatch.model_dump(mode="json"))
    state_row = conn.execute(
        select(composition_states_table)
        .where(composition_states_table.c.session_id == sid)
        .where(composition_states_table.c.id == str(row.committed_state_id))
    ).one_or_none()
    if state_row is None:
        raise AuditIntegrityError("committed pipeline proposal state is missing")
    state_record = service._row_to_state_record(state_row)
    state_hash = composition_content_hash(state_from_committed_record(state_record))
    if payload.creation_composer_operation != authority.composer_operation:
        raise AuditIntegrityError("committed pipeline proposal creation operation mismatch")
    if (
        payload.tool_call_id != authority.row.tool_call_id
        or terminal.actor != f"user:{terminal_rows[0].user_id}"
        or not _dispatch_matches_proposal(dispatch, authority)
        or payload.draft_hash != authority.proposal.draft_hash
        or payload.committed_state_id != str(state_record.id)
        or payload.committed_state_content_hash != state_hash
        or payload.final_composer_metadata_hash != _final_composer_metadata_hash(state_record.composer_meta)
    ):
        raise AuditIntegrityError("committed pipeline proposal exact retry binding mismatch")
    if _persisted_pipeline_dispatch_content_hashes(conn, session_id=sid, dispatch=dispatch, dispatch_index=dispatch_index) != (state_hash,):
        raise AuditIntegrityError("committed pipeline proposal dispatch audit is missing or duplicated")


def _pipeline_rejection_rules(owner_id: str) -> dict[PipelineProposalRejectionReason, tuple[tuple[str, ...], str]]:
    commit = (f"system:pipeline_commit:user:{owner_id}",)
    return {
        "operator_rejected": ((f"user:{owner_id}",), "It was rejected."),
        "request_cancelled": (("system:auto_reject_request_cancelled",), "The request was cancelled."),
        "superseded": (("composer_route", "composer_graph_recovery", "composer_turn"), "The working draft was replaced."),
        "candidate_executor_mismatch": (commit, "The result did not match the proposed pipeline."),
        "validation_failed": (commit, "The proposal did not pass the checks."),
        "no_change": (commit, "The proposal made no change to the pipeline."),
        "policy_changed": (commit, "The pipeline requirements changed."),
        "base_conflict": (commit, "The saved pipeline changed."),
    }


def _verify_rejected_pipeline_authority(
    conn: Connection,
    *,
    authority: AuthoritativePipelineProposal,
    dispatch_index: PipelineDispatchEnvelopeIndex | None = None,
) -> str:
    """Verify the closed terminal authority for a canonical rejection."""
    sid = str(authority.row.session_id)
    pid = str(authority.row.id)
    terminal_rows = conn.execute(
        _EVENT_WITH_OWNER.where(proposal_events_table.c.session_id == sid)
        .where(proposal_events_table.c.proposal_id == pid)
        .where(proposal_events_table.c.event_type.in_(("proposal.accepted", "proposal.rejected")))
    ).fetchall()
    if len(terminal_rows) != 1 or terminal_rows[0].event_type != "proposal.rejected":
        raise AuditIntegrityError("rejected pipeline proposal must have one rejected terminal event")
    terminal = _proposal_event_record_from_row(terminal_rows[0])
    row = authority.row
    if row.audit_event_id != terminal.id or row.committed_state_id is not None:
        raise AuditIntegrityError("rejected pipeline proposal row terminal binding is malformed")
    payload = deep_thaw(terminal.payload)
    if type(payload) is not dict or set(payload) != _PIPELINE_REJECTED_FIELDS:
        raise AuditIntegrityError("rejected pipeline proposal terminal payload is malformed")
    reason = _validated_pipeline_rejection_reason(payload["reason_code"])
    dispatch_payload = payload["dispatch"]
    dispatch = PipelineDispatchAuditBinding.from_payload(dispatch_payload) if dispatch_payload is not None else None
    actors, explanation = _pipeline_rejection_rules(terminal_rows[0].user_id)[reason]
    if reason == "candidate_executor_mismatch" and dispatch is None:
        raise AuditIntegrityError("rejected pipeline proposal mismatch outcome is missing dispatch evidence")
    expected = _pipeline_rejected_payload(authority=authority, reason=reason, dispatch=dispatch)
    if payload != expected or terminal.actor not in actors:
        raise AuditIntegrityError("rejected pipeline proposal exact terminal binding mismatch")
    if dispatch is not None:
        failed_commit = expected["outcome"] == "failed" and reason != "request_cancelled"
        if not failed_commit or not _dispatch_matches_proposal(dispatch, authority):
            raise AuditIntegrityError("rejected pipeline proposal dispatch does not fit the decision")
    if (
        dispatch is not None
        and len(_persisted_pipeline_dispatch_content_hashes(conn, session_id=sid, dispatch=dispatch, dispatch_index=dispatch_index)) != 1
    ):
        raise AuditIntegrityError("rejected pipeline proposal dispatch audit is missing or duplicated")
    return f"This proposal is already closed. {explanation}"


def _verify_pipeline_lifecycle_authority(
    conn: Connection | SessionForkCreationTransaction,
    *,
    service: SessionServiceImpl,
    authority: AuthoritativePipelineProposal,
    dispatch_index: PipelineDispatchEnvelopeIndex | None = None,
) -> str | None:
    """Verify the complete canonical lifecycle before exposing or mutating it."""
    is_fork_transaction = type(conn) is _ForkCreationTransaction
    if authority.row.status == "committed":
        if is_fork_transaction:
            raise AuditIntegrityError("fork source proposal must remain pending")
        _verify_committed_pipeline_authority(cast(Connection, conn), service=service, authority=authority, dispatch_index=dispatch_index)
        return "This proposal is already closed. The pipeline was applied."
    if authority.row.status == "rejected":
        if is_fork_transaction:
            raise AuditIntegrityError("fork source proposal must remain pending")
        return _verify_rejected_pipeline_authority(cast(Connection, conn), authority=authority, dispatch_index=dispatch_index)
    if authority.row.status != "pending":
        raise AuditIntegrityError("pipeline proposal lifecycle status is malformed")
    sid = str(authority.row.session_id)
    pid = str(authority.row.id)
    if is_fork_transaction:
        terminal_count = cast(SessionForkCreationTransaction, conn).count_parent_proposal_terminal_events(authority.row.id)
    else:
        terminal_count = (
            cast(Connection, conn)
            .execute(
                select(func.count(proposal_events_table.c.id))
                .select_from(proposal_events_table)
                .where(proposal_events_table.c.session_id == sid)
                .where(proposal_events_table.c.proposal_id == pid)
                .where(proposal_events_table.c.event_type.in_(("proposal.accepted", "proposal.rejected")))
            )
            .scalar_one()
        )
    if terminal_count != 0:
        raise AuditIntegrityError("pending pipeline proposal must not have a terminal event")
    if authority.row.audit_event_id != authority.creation_event_id or authority.row.committed_state_id is not None:
        raise AuditIntegrityError("pending pipeline proposal row authority binding is malformed")
    return None
