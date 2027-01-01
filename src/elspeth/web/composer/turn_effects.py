"""Request-owned saved-effect evidence; provider proposals are never receipts."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, NotRequired, TypedDict, cast, final
from uuid import UUID

from elspeth.contracts.composer_llm_audit import ComposerLLMCall, ComposerLLMCallStatus
from elspeth.contracts.composer_messages import ComposerMessage, ToolResultMessage
from elspeth.contracts.composer_provider_request import FunctionTool
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.composer._attachment_response import CompleteAttachmentDataModel
from elspeth.web.composer.advisor_abandonment import (
    AdvisorAbandonmentReview,
    AdvisorEvidenceRecord,
    build_abandonment_review,
    deployment_capability_record,
)
from elspeth.web.composer.advisor_output import AbandonmentDecision, AdvisorAbandonmentResponse
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory, AdvisorTranscriptOwner, AdvisorVisibleTranscript
from elspeth.web.composer.discovery_response import AdmittedDiscoveryResult, serialize_admitted_discovery_result
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.protocol import RetainedOperationContext
from elspeth.web.composer.redaction import GetBlobContentDataModel
from elspeth.web.composer.source_inspection import SOURCE_INSPECTION_RESPONSE_CONTRACT, SourceKind
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.state_comparison import is_reordered, reordered_branches, same_value
from elspeth.web.composer.tools._registry import response_contract_for
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions._persist_payload import CommittedCheckpointWitness
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.validation import _redact_sensitive_content

CHECKPOINT_CHANGED_SCOPE: Final = (
    "Verified checkpoint evidence covers {count} saved draft revisions. There are net authored changes from the starting draft."
)
CHECKPOINT_UNCHANGED_SCOPE: Final = (
    "Verified checkpoint evidence covers {count} saved draft revisions. There is no net authored change from the starting draft."
)
CHECKPOINT_UNAVAILABLE_SCOPE: Final = (
    "Checkpoint evidence records {count} committed draft revisions; saved-change verification is unavailable."
)
CHECKPOINT_SESSIONLESS_SCOPE: Final = "No verified persistence receipt is available for this sessionless request."
CHECKPOINT_NO_OPERATION_SCOPE: Final = "No verified persistence receipt is available for this request without an operation identity."
CHECKPOINT_SCOPE_TEMPLATES: Final = (
    CHECKPOINT_CHANGED_SCOPE,
    CHECKPOINT_UNCHANGED_SCOPE,
    CHECKPOINT_UNAVAILABLE_SCOPE,
    CHECKPOINT_SESSIONLESS_SCOPE,
    CHECKPOINT_NO_OPERATION_SCOPE,
)


def authored_state_hash(state: CompositionState) -> str:
    """The content of a draft without its version, in its declared order."""
    return composition_content_hash(state)


class _AbandonmentDecisionRecord(TypedDict):
    """A confirmed review and its decision; the semantic form leaves out the last two."""

    reviewed_graph_hash: str
    policy_snapshot_hash: str
    decision: AbandonmentDecision
    reason: str
    next_action: str | None
    question: str | None
    binding: NotRequired[str]
    evidence_revision: NotRequired[int]


class _AuthoringDecisions(TypedDict, total=False):
    historical_authoring_limitations: list[_AbandonmentDecisionRecord]
    authoring_stop_review: _AbandonmentDecisionRecord


class _InspectionCoverageRecord(TypedDict):
    blob_id: str
    content_hash: str
    total_chars: int
    ranges: list[list[int]]
    complete: bool


class _SourceMetadataRecord(TypedDict):
    """One inspect_source receipt; the semantic form leaves out the receipt itself."""

    receipt_envelope_hash: NotRequired[str]
    blob_id: str
    total_size_bytes: int
    byte_range_inspected: list[int]
    source_kind: SourceKind


class _SourceMetadata(TypedDict, total=False):
    source_metadata_currently_available: list[_SourceMetadataRecord]
    source_metadata_historically_delivered: list[_SourceMetadataRecord]


class _InspectionRecord(_SourceMetadata):
    # The physical call id and its delivered request hash.
    current_candidate_call: list[str] | None
    currently_available: list[_InspectionCoverageRecord]
    historically_delivered: list[_InspectionCoverageRecord]
    semantic_equivalence_established: Literal[False]


class _SavedEffectsRecord(TypedDict):
    verification: str
    saved_revision_count: int
    latest_committed_state_id: str | None
    latest_verified_state_id: str | None
    initial_authored_state_hash: str
    latest_verified_authored_state_hash: str | None
    net_changed: bool | None
    changed_fields: list[str] | None
    changed_fields_omitted: int | None


class _ReviewPayload(_AuthoringDecisions):
    candidate_reply: str
    current_request: str
    current_graph_hash: str
    saved_effects: _SavedEffectsRecord
    inspection: _InspectionRecord


def _abandonment_decision_projection(
    review: AdvisorAbandonmentReview,
    decision: AdvisorAbandonmentResponse,
    *,
    redact_text: bool = False,
    semantic: bool = False,
) -> _AbandonmentDecisionRecord:
    """Retain decision meaning without treating historical advice as authority."""
    projection: _AbandonmentDecisionRecord = {
        "reviewed_graph_hash": review.graph_hash,
        "policy_snapshot_hash": review.policy_hash,
        "decision": decision.decision,
        "reason": _redact_sensitive_content(decision.reason) if redact_text else decision.reason,
        "next_action": (
            _redact_sensitive_content(decision.next_action) if redact_text and decision.next_action is not None else decision.next_action
        ),
        "question": _redact_sensitive_content(decision.question) if redact_text and decision.question is not None else decision.question,
    }
    if not semantic:
        projection["binding"] = review.binding
        projection["evidence_revision"] = review.registration_revision
    return projection


def _changed_fields(before: CompositionState, after: CompositionState) -> tuple[str, ...]:
    """Compare owned states without exposing intermediate dynamic projections."""
    old = before.to_dict()
    new = after.to_dict()

    def compare(old: object, new: object, prefix: str = "") -> tuple[str, ...]:
        if same_value(old, new):
            return ()
        if type(old) is dict and type(new) is dict:
            fields = []
            for key in sorted(old.keys() | new.keys()):
                path = f"{prefix}.{key}" if prefix else key
                if key not in old or key not in new:
                    fields.append(path)
                else:
                    fields.extend(compare(old[key], new[key], path))
            return tuple(fields)
        return (prefix,)

    # Stable identities expose component edits separately from list order.
    # Walk sections in the same sorted top-level order as the prior projection.
    return (
        *compare({edge["id"]: edge for edge in old["edges"]}, {edge["id"]: edge for edge in new["edges"]}, "edges"),
        *compare([edge["id"] for edge in old["edges"]], [edge["id"] for edge in new["edges"]], "edges_order"),
        *compare(old["metadata"]["name"], new["metadata"]["name"], "metadata.name"),
        *compare(old["metadata"]["description"], new["metadata"]["description"], "metadata.description"),
        *compare({node["id"]: node for node in old["nodes"]}, {node["id"]: node for node in new["nodes"]}, "nodes"),
        *(f"nodes.{node_id}.branches_order" for node_id in reordered_branches(before, after)),
        *compare([node["id"] for node in old["nodes"]], [node["id"] for node in new["nodes"]], "nodes_order"),
        *compare({output["name"]: output for output in old["outputs"]}, {output["name"]: output for output in new["outputs"]}, "outputs"),
        *compare([output["name"] for output in old["outputs"]], [output["name"] for output in new["outputs"]], "outputs_order"),
        *compare(old["sources"], new["sources"], "sources"),
        *(("sources_order",) if is_reordered(before.sources, after.sources) else ()),
    )


type DeliveryScope = Literal["primary", "planner"]
_DELIVERY_SCOPES: Final = literal_values(DeliveryScope)


@final
@dataclass(frozen=True, slots=True)
class BlobInspectionCoverage:
    """Delivered character ranges for one immutable original-byte identity."""

    blob_id: str
    content_hash: str
    total_chars: int
    ranges: tuple[tuple[int, int], ...]

    @property
    def complete(self) -> bool:
        return self.ranges == ((0, self.total_chars),)


@final
@dataclass(frozen=True, slots=True)
class _RegisteredBlobPage:
    tool_call_id: str
    producer_call_id: str
    envelope_hash: str
    blob_id: str
    content_hash: str
    total_chars: int
    start_char: int
    end_char: int


@final
@dataclass(frozen=True, slots=True)
class _RegisteredSourceInspection:
    """A selected inspect_source receipt, not full-file content coverage."""

    tool_call_id: str
    producer_call_id: str
    envelope_hash: str
    blob_id: str
    total_size_bytes: int
    byte_range_inspected: tuple[int, int]
    source_kind: SourceKind


type _RegisteredInspection = _RegisteredBlobPage | _RegisteredSourceInspection


@final
@dataclass(frozen=True, slots=True)
class _QuotedInspectionProjection:
    """One backend-produced representation of an admitted request-local result."""

    owner: TurnEvidence = field(repr=False)
    page: _RegisteredInspection
    message_hash: str


@final
@dataclass(frozen=True, slots=True)
class BlobDeliveryAttempt:
    """A selected request, staged before dispatch and confirmed after settlement."""

    owner: TurnEvidence = field(repr=False)
    scope: DeliveryScope
    generation: int
    registration_revision: int
    messages_hash: str
    tools_hash: str | None
    previous_call_ids: frozenset[str]
    pages: tuple[_RegisteredInspection, ...]


@final
@dataclass(frozen=True, slots=True)
class AdvisorPublicationReview:
    """Derived private END input, bound to one candidate and request snapshot."""

    binding: str
    semantic_repair_key: str
    payload_json: str = field(repr=False)
    provider_payload_json: str = field(repr=False)
    transcript: AdvisorVisibleTranscript | None = field(default=None, repr=False)
    candidate_event_id: str | None = None
    capability_record: AdvisorEvidenceRecord | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        # Checked here so every construction path, ``replace`` included, refuses an unowned transcript.
        if self.transcript is not None and type(self.transcript) is not AdvisorVisibleTranscript:
            raise TypeError("Publication review transcript must be an owned visible snapshot")

    def current_request_text(self) -> str:
        """The complete centrally redacted request owned by this snapshot."""
        return cast(str, json.loads(self.provider_payload_json)["current_request"])

    def provider_review_context_json(self) -> str:
        """Refer to the preceding request section instead of sending it twice."""
        payload = json.loads(self.provider_payload_json)
        del payload["current_request"]
        payload["current_request_ref"] = "complete_original_user_request_section"
        if self.candidate_event_id is not None:
            del payload["candidate_reply"]
            payload["candidate_reply_ref"] = {"visible_transcript_event_id": self.candidate_event_id}
        return json.dumps(payload, ensure_ascii=False)

    def untrusted_content_parts(self) -> tuple[PromptGuardContentPart, ...]:
        """Inspect the exact rendered publication projection as untrusted data."""
        from elspeth.web.composer.prompt_guard_rendering import json_content_parts

        return json_content_parts(self.provider_review_context_json(), ensure_ascii=False)


def _coverage(pages: Sequence[_RegisteredInspection]) -> tuple[BlobInspectionCoverage, ...]:
    series: dict[tuple[str, str, int], list[tuple[int, int]]] = {}
    for page in pages:
        if type(page) is not _RegisteredBlobPage:
            continue
        key = (page.blob_id, page.content_hash, page.total_chars)
        series.setdefault(key, []).append((page.start_char, page.end_char))
    result = []
    for (blob_id, content_hash, total), ranges in sorted(series.items()):
        merged: list[tuple[int, int]] = []
        for start, end in sorted(ranges):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        result.append(BlobInspectionCoverage(blob_id, content_hash, total, tuple(merged)))
    return tuple(result)


@final
@dataclass(frozen=True, slots=True)
class PersistedBatchEffects:
    """One committed batch may contain several tool calls and state revisions."""

    assistant_message_id: str
    state_id: str
    version: int
    tool_call_ids: tuple[str, ...]
    inserted_state_ids: tuple[str, ...]
    authored_state_hash: str

    def __post_init__(self) -> None:
        freeze_fields(self, "tool_call_ids", "inserted_state_ids")


@final
@dataclass(frozen=True, slots=True)
class PersistedTurnEffects:
    initial_state: CompositionState = field(repr=False)
    initial_state_id: str | None
    latest_verified_state: CompositionState = field(repr=False)
    latest_verified_state_id: str | None
    latest_committed_state_id: str | None
    verification: Literal["verified", "unavailable", "not_persisted"]
    initial_authored_state_hash: str
    latest_authored_state_hash: str
    net_changed_fields: tuple[str, ...] = ()
    batches: tuple[PersistedBatchEffects, ...] = ()
    committed_revision_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        freeze_fields(self, "batches", "committed_revision_ids", "net_changed_fields")

    @property
    def saved_revision_count(self) -> int:
        return len(self.committed_revision_ids)

    @property
    def net_changed(self) -> bool | None:
        if self.verification != "verified":
            return None
        return self.initial_authored_state_hash != self.latest_authored_state_hash

    @property
    def changed_fields(self) -> tuple[str, ...] | None:
        if self.verification != "verified":
            return None
        return self.net_changed_fields


@final
class TurnEvidence:
    """One request's private evidence owner; snapshots never cross requests."""

    __slots__ = (
        "_abandonment_limitations",
        "_abandonment_review",
        "_abandonment_transcript_binding",
        "_conflicting_page_ids",
        "_current_calls",
        "_current_pages",
        "_delivery_generations",
        "_historical_pages",
        "_pages",
        "_quoted_inspections",
        "_registration_revision",
        "_retained_history",
        "diff_baseline",
        "diff_request_start_valid",
        "effects",
        "operation_id",
        "request_hash",
        "request_id",
        "session_id",
        "transcript",
    )

    def __init__(
        self,
        *,
        session_id: str | None,
        session_operation_context: SessionOperationContext | None,
        request_id: str,
        request: str,
        initial_state_id: str | None,
        initial_state: CompositionState,
        retained_operation_context: RetainedOperationContext | None = None,
        actor_user_id: str | None = None,
        advisor_history: AdvisorTranscriptHistory | None = None,
    ) -> None:
        if type(initial_state) is not CompositionState or type(request_id) is not str or not request_id:
            raise TypeError("Turn evidence requires an owned initial state and request identity")
        if session_operation_context is not None and (
            type(session_operation_context) is not SessionOperationContext or session_operation_context.fence.session_id != session_id
        ):
            raise AuditIntegrityError("Turn evidence session differs from its actual operation fence")
        self.session_id = session_id
        # Lazily resolved on the first diff dispatch; retained across provider rounds.
        self.diff_request_start_valid = False
        self.diff_baseline: tuple[CompositionState | None, Literal["request_start", "last_validated"]] | None = None
        self.operation_id = session_operation_context.fence.operation_id if session_operation_context is not None else None
        self.request_id = request_id
        self.request_hash = stable_hash(request)
        if advisor_history is not None:
            if type(advisor_history) is not AdvisorTranscriptHistory:
                raise TypeError("Advisor history requires an owned authenticated snapshot")
            advisor_history.validate_for(session_id=session_id, actor_user_id=actor_user_id, request_id=request_id, request=request)
        self.transcript = AdvisorTranscriptOwner(request=request, history=advisor_history)
        self._abandonment_review: tuple[AdvisorAbandonmentReview, AdvisorAbandonmentResponse] | None = None
        self._abandonment_transcript_binding: str | None = None
        self._abandonment_limitations: dict[str, tuple[AdvisorAbandonmentReview, AdvisorAbandonmentResponse]] = {}
        if retained_operation_context is not None:
            if type(retained_operation_context) is not RetainedOperationContext:
                raise TypeError("Turn evidence requires owned retained operation history")
            retained_operation_context.validate_for(session_id=session_id, actor_user_id=actor_user_id)
        self._retained_history = retained_operation_context.provider_message() if retained_operation_context is not None else None
        # These metadata collections are bounded by the existing request's
        # admitted tool-call/turn limits. They retain no file content.
        self._pages: dict[str, _RegisteredInspection] = {}
        self._quoted_inspections: dict[str, _QuotedInspectionProjection] = {}
        self._conflicting_page_ids: set[str] = set()
        self._registration_revision = 0
        self._delivery_generations: dict[DeliveryScope, int] = {"primary": 0, "planner": 0}
        self._current_pages: dict[DeliveryScope, tuple[_RegisteredInspection, ...]] = {"primary": (), "planner": ()}
        self._current_calls: dict[DeliveryScope, tuple[str, str] | None] = {"primary": None, "planner": None}
        self._historical_pages: dict[str, _RegisteredInspection] = {}
        initial_hash = authored_state_hash(initial_state)
        self.effects = PersistedTurnEffects(
            initial_state=initial_state,
            initial_state_id=initial_state_id,
            latest_verified_state=initial_state,
            latest_verified_state_id=initial_state_id,
            latest_committed_state_id=initial_state_id,
            verification="verified" if session_id is not None and self.operation_id is not None else "not_persisted",
            initial_authored_state_hash=initial_hash,
            latest_authored_state_hash=initial_hash,
        )

    @property
    def identity(self) -> str:
        identity = stable_hash(
            {
                "session_id": self.session_id,
                "operation_id": self.operation_id,
                "request_id": self.request_id,
                "request_hash": self.request_hash,
                "initial_state_id": self.effects.initial_state_id,
                "latest_verified_state_id": self.effects.latest_verified_state_id,
                "latest_committed_state_id": self.effects.latest_committed_state_id,
                "verification": self.effects.verification,
                "saved_revisions": self.effects.committed_revision_ids,
                "authored_state_hash": self.effects.latest_authored_state_hash,
                "candidate_call": self._current_calls["primary"],
                "candidate_inspection": [(page.tool_call_id, page.envelope_hash) for page in self._current_pages["primary"]],
            }
        )
        return (
            stable_hash({"evidence": identity, "retained_history": self._retained_history})
            if self._retained_history is not None
            else identity
        )

    def register_blob_page(
        self,
        *,
        tool_call_id: str,
        admitted: AdmittedDiscoveryResult,
        selected_content: str,
        producer_call_id: str | None,
    ) -> bool:
        """Register bounded discovery evidence, without claiming delivery.

        The legacy method name also carries inspect_source metadata. It never
        converts that bounded structural receipt into get_blob_content coverage.
        """
        if type(admitted) is not AdmittedDiscoveryResult:
            raise TypeError("Blob coverage requires a nominal admitted discovery result")
        if (
            admitted.contract is not response_contract_for("get_blob_content")
            and admitted.contract is not response_contract_for("inspect_source")
            and admitted.contract is not response_contract_for("read_attachment")
        ) or not admitted.result.success:
            return False
        if admitted.response is None or producer_call_id is None:
            return False
        if selected_content != serialize_admitted_discovery_result(admitted):
            raise AuditIntegrityError("Blob registration differs from the selected result envelope")
        page: _RegisteredInspection
        if admitted.contract in (response_contract_for("get_blob_content"), response_contract_for("read_attachment")):
            payload: GetBlobContentDataModel | CompleteAttachmentDataModel
            if admitted.contract is response_contract_for("read_attachment"):
                payload = CompleteAttachmentDataModel.model_validate(admitted.response.to_wire())
            else:
                payload = GetBlobContentDataModel.model_validate(admitted.response.to_wire())
            page = _RegisteredBlobPage(
                tool_call_id,
                producer_call_id,
                stable_hash(selected_content),
                payload.blob_id,
                payload.content_hash,
                payload.total_chars,
                payload.start_char,
                payload.end_char,
            )
        else:
            raw_facts = admitted.response.to_wire()
            if type(raw_facts) is not dict:
                raise AuditIntegrityError("Source inspection changed its owned object shape")
            facts = SOURCE_INSPECTION_RESPONSE_CONTRACT.parse(raw_facts).facts
            identity = facts.redacted_identity
            if "blob_id" not in identity:
                raise AuditIntegrityError("Source inspection lost its actual blob identity")
            if str(UUID(identity["blob_id"])) != identity["blob_id"]:
                raise AuditIntegrityError("Source inspection blob identity is not canonical")
            size = identity["byte_size"]
            if not size.isascii() or not size.isdecimal():
                raise AuditIntegrityError("Source inspection byte size is not an owned non-negative integer")
            byte_size = int(size)
            start, end = facts.byte_range_inspected
            if not 0 <= start <= end <= byte_size:
                raise AuditIntegrityError("Source inspection byte range exceeds its immutable blob")
            page = _RegisteredSourceInspection(
                tool_call_id,
                producer_call_id,
                stable_hash(selected_content),
                identity["blob_id"],
                byte_size,
                facts.byte_range_inspected,
                facts.source_kind,
            )
        if tool_call_id in self._conflicting_page_ids:
            return False
        existing = self._pages.get(tool_call_id)
        if existing is not None:
            if existing == page:
                return True
            del self._pages[tool_call_id]
            self._conflicting_page_ids.add(tool_call_id)
            self._registration_revision += 1
            for scope in self._current_pages:
                self._current_pages[scope] = ()
                self._current_calls[scope] = None
            return False
        self._pages[tool_call_id] = page
        self._registration_revision += 1
        return True

    def register_quoted_inspection(
        self,
        *,
        tool_call_id: str,
        original_content: str,
        quoted_role: str,
        quoted_content: str,
    ) -> bool:
        """The backend converter records its exact quote, never authored prose.

        The original must already be an admitted result owned by this request.
        This does not register new inspections or parse quoted protocol text.
        """
        page = self._pages.get(tool_call_id)
        if page is None or stable_hash(original_content) != page.envelope_hash or quoted_role != "user":
            return False
        message_hash = stable_hash({"role": quoted_role, "content": quoted_content})
        self._quoted_inspections[message_hash] = _QuotedInspectionProjection(self, page, message_hash)
        return True

    def prepare_delivery(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        previous_calls: Sequence[ComposerLLMCall],
        tools: Sequence[FunctionTool] | None,
        scope: DeliveryScope,
    ) -> BlobDeliveryAttempt:
        """Invalidate prior availability even if the next dispatch never succeeds."""
        self._delivery_generations[scope] += 1
        self._current_pages[scope] = ()
        self._current_calls[scope] = None
        selected: dict[str, _RegisteredInspection] = {}
        duplicate_ids: set[str] = set()
        seen_ids: set[str] = set()
        for message in messages:
            page = None
            if message["role"] == "tool" and "tool_call_id" in message and "content" in message:
                tool_id = message["tool_call_id"]
                if type(tool_id) is not str:
                    continue
                registered = self._pages.get(tool_id)
                if (
                    registered is not None
                    and type(message["content"]) is str
                    and stable_hash(message["content"]) == registered.envelope_hash
                ):
                    page = registered
            else:
                if message["role"] != "user" or not self._quoted_inspections or "content" not in message:
                    continue
                projection = self._quoted_inspections.get(stable_hash({"role": message["role"], "content": message["content"]}))
                if projection is None or projection.owner is not self or self._pages.get(projection.page.tool_call_id) != projection.page:
                    continue
                tool_id = projection.page.tool_call_id
                page = projection.page
            if tool_id in seen_ids:
                duplicate_ids.add(tool_id)
            seen_ids.add(tool_id)
            if page is not None:
                selected[tool_id] = page
        return BlobDeliveryAttempt(
            self,
            scope,
            self._delivery_generations[scope],
            self._registration_revision,
            stable_hash(messages),
            stable_hash(tools) if tools is not None else None,
            frozenset(call.call_id for call in previous_calls if call.call_id is not None),
            tuple(page for tool_id, page in selected.items() if tool_id not in duplicate_ids),
        )

    def confirm_delivery(self, attempt: BlobDeliveryAttempt, retained_calls: Sequence[ComposerLLMCall]) -> bool:
        """Record that the provider received the request's pages.

        Call after provider custody settles. A successful physical call must
        match the request's messages and tools hashes. Delivery holds
        regardless of whether the reply is admitted to the transcript.
        """
        if type(attempt) is not BlobDeliveryAttempt or attempt.owner is not self:
            raise TypeError("Delivery attempt belongs to a different request evidence owner")
        if attempt.generation != self._delivery_generations[attempt.scope] or attempt.registration_revision != self._registration_revision:
            return False
        matching = [
            call
            for call in retained_calls
            if type(call) is ComposerLLMCall
            and call.call_id is not None
            and call.call_id not in attempt.previous_call_ids
            and call.status is ComposerLLMCallStatus.SUCCESS
            and call.messages_hash == attempt.messages_hash
            and call.tools_spec_hash == attempt.tools_hash
        ]
        if not matching:
            return False
        call_id = matching[-1].call_id
        assert call_id is not None
        self._current_calls[attempt.scope] = (call_id, attempt.messages_hash)
        self._current_pages[attempt.scope] = attempt.pages
        self._delivery_generations[attempt.scope] += 1
        for page in attempt.pages:
            self._historical_pages[page.tool_call_id] = page
            self.transcript.confirm_read_delivery(tool_call_id=page.tool_call_id, provider_call_id=call_id)
        return True

    def current_call_id(self, scope: DeliveryScope) -> str | None:
        current = self._current_calls[scope]
        return current[0] if current is not None else None

    def inspection_coverage(self, scope: DeliveryScope) -> tuple[BlobInspectionCoverage, ...]:
        return _coverage(self._current_pages[scope])

    def historical_inspection_coverage(self) -> tuple[BlobInspectionCoverage, ...]:
        return _coverage(tuple(self._historical_pages.values()))

    def invalidate_abandonment(self) -> None:
        """A new tool batch resumes work and cannot reuse an earlier stop."""
        self._abandonment_review = None
        self._abandonment_transcript_binding = None

    def abandonment_context(
        self,
        *,
        request: str,
        current_state: CompositionState,
        plugin_snapshot: PluginAvailabilitySnapshot,
        messages: Sequence[ComposerMessage],
    ) -> AdvisorAbandonmentReview:
        if stable_hash(request) != self.request_hash:
            raise AuditIntegrityError("Abandonment review belongs to another user request")
        self.transcript.observe_messages(messages)
        return build_abandonment_review(
            request=request,
            state=current_state,
            plugin_snapshot=plugin_snapshot,
            messages=messages,
            request_identity=self.identity,
            request_scope=(self.session_id, self.operation_id, self.request_id),
            registration_revision=self._registration_revision,
            visible_transcript=self.transcript.snapshot(),
        )

    def accept_abandonment(
        self,
        review: AdvisorAbandonmentReview,
        decision: AdvisorAbandonmentResponse,
        *,
        current_state: CompositionState,
        plugin_snapshot: PluginAvailabilitySnapshot,
    ) -> None:
        if type(review) is not AdvisorAbandonmentReview or type(decision) is not AdvisorAbandonmentResponse:
            raise AuditIntegrityError("Abandonment confirmation lacks owned review and response")
        transcript_binding = self.transcript.snapshot().binding
        if (
            review.request_scope != (self.session_id, self.operation_id, self.request_id)
            or review.request_hash != self.request_hash
            or review.graph_hash != stable_hash(current_state.to_dict())
            or review.policy_hash != plugin_snapshot.snapshot_hash
            or review.registration_revision != self._registration_revision
            or (review.transcript_binding is not None and review.transcript_binding != transcript_binding)
        ):
            raise AuditIntegrityError("Abandonment confirmation belongs to stale evidence")
        self._abandonment_review = (review, decision)
        self._abandonment_transcript_binding = transcript_binding
        if decision.decision == "CONTINUE_WITH_LIMITATION":
            self._abandonment_limitations[review.binding] = (review, decision)

    def seal_abandonment_feedback(self, review: AdvisorAbandonmentReview, message: ToolResultMessage) -> None:
        """Bind only this reviewed Advisor call's own completed feedback.

        No later tool, visible control or history change acquires this exception.
        The producer calls this synchronously when appending the actual result.
        """
        if self._abandonment_review is None or self._abandonment_review[0] is not review:
            raise AuditIntegrityError("Abandonment feedback lacks its accepted review")
        if self._abandonment_transcript_binding != self.transcript.snapshot().binding:
            raise AuditIntegrityError("Abandonment feedback follows stale evidence")
        if type(message) is not ToolResultMessage:
            raise AuditIntegrityError("Abandonment feedback requires an owned tool result")
        payload = json.loads(message.content)
        calls = [
            call
            for event in json.loads(self.transcript.snapshot().provider_json)["events"]
            if event["source"] == "current_request" and event["role"] == "assistant"
            for call in event.get("tool_calls", [])
            if call["tool_call_id"] == message.tool_call_id and call["tool_name"] == "request_advisor_hint"
        ]
        if (
            message.origin.tool_name != "request_advisor_hint"
            or len(calls) != 1
            or payload.get("status") != "SUCCESS"
            or payload.get("review_binding") != review.binding
            or payload.get("abandonment_decision") != self._abandonment_review[1].decision
        ):
            raise AuditIntegrityError("Abandonment feedback does not complete the reviewed Advisor call")
        self.transcript.observe_messages((message,))
        self._abandonment_transcript_binding = self.transcript.snapshot().binding

    def confirmed_abandonment(self, *, current_state: CompositionState, plugin_snapshot: PluginAvailabilitySnapshot | None) -> bool:
        if self._abandonment_review is None or plugin_snapshot is None:
            return False
        review, decision = self._abandonment_review
        return (
            decision.decision == "STOP_CONFIRMED"
            and review.request_scope == (self.session_id, self.operation_id, self.request_id)
            and review.request_hash == self.request_hash
            and review.graph_hash == stable_hash(current_state.to_dict())
            and review.policy_hash == plugin_snapshot.snapshot_hash
            and review.registration_revision == self._registration_revision
            and self._abandonment_transcript_binding == self.transcript.snapshot().binding
        )

    def review_candidate(
        self,
        *,
        candidate: str,
        request: str,
        current_state: CompositionState,
        scope: DeliveryScope = "primary",
        plugin_snapshot: PluginAvailabilitySnapshot | None = None,
    ) -> AdvisorPublicationReview:
        if stable_hash(request) != self.request_hash:
            raise AuditIntegrityError("Publication candidate belongs to a different user request")
        if type(current_state) is not CompositionState or type(candidate) is not str:
            raise TypeError("Publication review requires the owned current state and candidate text")
        if scope not in _DELIVERY_SCOPES:
            raise TypeError("Publication review requires an owned delivery scope")
        transcript = self.transcript.snapshot()
        effects = self.effects
        fields = effects.changed_fields
        # A bounded projection exposes omission explicitly. The binding below
        # still covers the complete evidence and complete candidate/request.
        field_limit = 64

        def inspection(scope: DeliveryScope | None) -> list[_InspectionCoverageRecord]:
            coverage = self.historical_inspection_coverage() if scope is None else self.inspection_coverage(scope)
            return [
                {
                    "blob_id": item.blob_id,
                    "content_hash": item.content_hash,
                    "total_chars": item.total_chars,
                    "ranges": [[start, end] for start, end in item.ranges],
                    "complete": item.complete,
                }
                for item in coverage
            ]

        def source_metadata(scope: DeliveryScope | None) -> list[_SourceMetadataRecord]:
            selected = tuple(self._historical_pages.values()) if scope is None else self._current_pages[scope]
            return [
                {
                    "receipt_envelope_hash": item.envelope_hash,
                    "blob_id": item.blob_id,
                    "total_size_bytes": item.total_size_bytes,
                    "byte_range_inspected": list(item.byte_range_inspected),
                    "source_kind": item.source_kind,
                }
                for item in sorted(selected, key=lambda item: item.tool_call_id)
                if type(item) is _RegisteredSourceInspection
            ]

        def semantic_source_metadata(scope: DeliveryScope | None) -> list[_SourceMetadataRecord]:
            selected = tuple(self._historical_pages.values()) if scope is None else self._current_pages[scope]
            facts = {
                (item.blob_id, item.total_size_bytes, item.byte_range_inspected, item.source_kind)
                for item in selected
                if type(item) is _RegisteredSourceInspection
            }
            return [
                {
                    "blob_id": blob_id,
                    "total_size_bytes": byte_size,
                    "byte_range_inspected": list(byte_range),
                    "source_kind": kind,
                }
                for blob_id, byte_size, byte_range, kind in sorted(facts)
            ]

        current_source_metadata = source_metadata(scope)
        historical_source_metadata = source_metadata(None)
        source_metadata_projection: _SourceMetadata = {}
        semantic_source_metadata_projection: _SourceMetadata = {}
        if current_source_metadata or historical_source_metadata:
            source_metadata_projection = {
                "source_metadata_currently_available": current_source_metadata,
                "source_metadata_historically_delivered": historical_source_metadata,
            }
            semantic_source_metadata_projection = {
                "source_metadata_currently_available": semantic_source_metadata(scope),
                "source_metadata_historically_delivered": semantic_source_metadata(None),
            }

        current_call = self._current_calls[scope]
        payload: _ReviewPayload = {
            "candidate_reply": candidate,
            "current_request": request,
            "current_graph_hash": authored_state_hash(current_state),
            "saved_effects": {
                "verification": effects.verification,
                "saved_revision_count": effects.saved_revision_count,
                "latest_committed_state_id": effects.latest_committed_state_id,
                "latest_verified_state_id": effects.latest_verified_state_id,
                "initial_authored_state_hash": effects.initial_authored_state_hash,
                "latest_verified_authored_state_hash": effects.latest_authored_state_hash,
                "net_changed": effects.net_changed,
                "changed_fields": list(fields[:field_limit]) if fields is not None else None,
                "changed_fields_omitted": max(0, len(fields) - field_limit) if fields is not None else None,
            },
            "inspection": {
                "current_candidate_call": list(current_call) if current_call is not None else None,
                "currently_available": inspection(scope),
                "historically_delivered": inspection(None),
                "semantic_equivalence_established": False,
                **source_metadata_projection,
            },
        }
        authoring_decisions: _AuthoringDecisions = {}
        semantic_authoring_decisions: _AuthoringDecisions = {}
        if self._abandonment_limitations:
            authoring_decisions["historical_authoring_limitations"] = [
                _abandonment_decision_projection(review, decision) for review, decision in self._abandonment_limitations.values()
            ]
            semantic_limitations: list[_AbandonmentDecisionRecord] = []
            for review, decision in self._abandonment_limitations.values():
                limitation = _abandonment_decision_projection(review, decision, semantic=True)
                if limitation not in semantic_limitations:
                    semantic_limitations.append(limitation)
            semantic_authoring_decisions["historical_authoring_limitations"] = sorted(semantic_limitations, key=stable_hash)
        if self._abandonment_review is not None:
            stop_review, stop_decision = self._abandonment_review
            if (
                stop_review.graph_hash == stable_hash(current_state.to_dict())
                and stop_review.registration_revision == self._registration_revision
                and self._abandonment_transcript_binding == transcript.binding
            ):
                authoring_decisions["authoring_stop_review"] = _abandonment_decision_projection(stop_review, stop_decision)
                semantic_authoring_decisions["authoring_stop_review"] = _abandonment_decision_projection(
                    stop_review, stop_decision, semantic=True
                )
        if "historical_authoring_limitations" in authoring_decisions:
            payload["historical_authoring_limitations"] = authoring_decisions["historical_authoring_limitations"]
        if "authoring_stop_review" in authoring_decisions:
            payload["authoring_stop_review"] = authoring_decisions["authoring_stop_review"]
        # Preserve owned identities; only authored/provider text is
        # redacted. Scrubbing serialized JSON also corrupts numeric digest runs.
        provider_payload = payload.copy()
        provider_payload["candidate_reply"] = _redact_sensitive_content(candidate)
        provider_payload["current_request"] = _redact_sensitive_content(request)
        provider_effects = payload["saved_effects"].copy()
        provider_effects["changed_fields"] = (
            [_redact_sensitive_content(item) for item in fields[:field_limit]] if fields is not None else None
        )
        provider_payload["saved_effects"] = provider_effects
        provider_inspection = payload["inspection"].copy()
        provider_inspection["current_candidate_call"] = (
            [_redact_sensitive_content(current_call[0]), current_call[1]] if current_call is not None else None
        )
        provider_payload["inspection"] = provider_inspection
        if "authoring_stop_review" in authoring_decisions:
            assert self._abandonment_review is not None
            provider_payload["authoring_stop_review"] = _abandonment_decision_projection(*self._abandonment_review, redact_text=True)
        if self._abandonment_limitations:
            provider_payload["historical_authoring_limitations"] = [
                _abandonment_decision_projection(review, decision, redact_text=True)
                for review, decision in self._abandonment_limitations.values()
            ]
        if self._retained_history is None:
            payload_json = json.dumps(payload, ensure_ascii=False)
            provider_payload_json = json.dumps(provider_payload, ensure_ascii=False)
        else:
            # The retained outcomes are another owner's closed DTO, added whole after this review's own record.
            history = json.loads(self._retained_history)["retained_operation_history"]
            payload_json = json.dumps({**payload, "retained_operation_history": history}, ensure_ascii=False)
            provider_history = history | {
                "outcomes": [
                    outcome
                    | {"request_id": _redact_sensitive_content(outcome["request_id"]) if outcome["request_id"] is not None else None}
                    for outcome in history["outcomes"]
                ]
            }
            provider_payload_json = json.dumps({**provider_payload, "retained_operation_history": provider_history}, ensure_ascii=False)
        evidence_identity = self.identity
        if scope == "planner":
            evidence_identity = stable_hash(
                {
                    "request_evidence": evidence_identity,
                    "candidate_scope": scope,
                    "candidate_call": self._current_calls[scope],
                    "candidate_inspection": [(page.tool_call_id, page.envelope_hash) for page in self._current_pages[scope]],
                }
            )
        binding = stable_hash(
            {
                "candidate": candidate,
                "snapshot_hash": plugin_snapshot.snapshot_hash if plugin_snapshot is not None else None,
                "request": request,
                "evidence": evidence_identity,
                "current_graph": authored_state_hash(current_state),
                "authoring_decisions": authoring_decisions,
                "visible_transcript": transcript.binding,
            }
        )
        # Repair progress excludes transport identities. Publication permission
        # still requires the exact binding above, including its physical call.
        semantic_repair_key = stable_hash(
            {
                "request_scope": (self.session_id, self.operation_id, self.request_id, self.request_hash),
                "snapshot_hash": plugin_snapshot.snapshot_hash if plugin_snapshot is not None else None,
                "candidate": candidate,
                "request": request,
                "current_graph": authored_state_hash(current_state),
                "saved_effects": {
                    "initial_state_id": effects.initial_state_id,
                    "latest_verified_state_id": effects.latest_verified_state_id,
                    "latest_committed_state_id": effects.latest_committed_state_id,
                    "committed_revision_ids": effects.committed_revision_ids,
                    "verification": effects.verification,
                    "initial_authored_state_hash": effects.initial_authored_state_hash,
                    "latest_verified_authored_state_hash": effects.latest_authored_state_hash,
                    "net_changed": effects.net_changed,
                    "changed_fields": fields,
                },
                "currently_available": inspection(scope),
                # This separate history projection is supplied to the advisor;
                # it never fills a gap in currently available content.
                "historically_delivered": inspection(None),
                "authoring_decisions": semantic_authoring_decisions,
                "visible_transcript_evidence": transcript.semantic_binding,
                **semantic_source_metadata_projection,
            }
        )
        if self._retained_history is not None:
            semantic_repair_key = stable_hash({"repair": semantic_repair_key, "retained_history": self._retained_history})
        return AdvisorPublicationReview(
            binding=binding,
            semantic_repair_key=semantic_repair_key,
            payload_json=payload_json,
            provider_payload_json=provider_payload_json,
            transcript=transcript,
            candidate_event_id=self.transcript.candidate_event_id(provider_call_id=self.current_call_id(scope), candidate=candidate),
            capability_record=deployment_capability_record(plugin_snapshot) if plugin_snapshot is not None else None,
        )

    def accept_checkpoint(
        self,
        witness: CommittedCheckpointWitness,
        *,
        expected_state: CompositionState,
        tool_call_ids: tuple[str, ...],
        assistant_message_id: str,
    ) -> None:
        if type(witness) is not CommittedCheckpointWitness or type(expected_state) is not CompositionState:
            raise TypeError("Turn effects require a nominal checkpoint witness and expected state")
        if self.session_id is None or self.operation_id is None:
            raise AuditIntegrityError("A sessionless request cannot claim a committed checkpoint")
        if str(witness.state.session_id) != self.session_id or witness.creator_operation_id != self.operation_id:
            self.effects = replace(self.effects, verification="unavailable")
            raise AuditIntegrityError("Committed checkpoint belongs to another request fence or session")
        inserted = tuple(str(item) for item in witness.inserted_state_ids)
        known = self.effects.committed_revision_ids
        if set(inserted) & set(known):
            self.effects = replace(self.effects, verification="unavailable")
            raise AuditIntegrityError("A committed checkpoint cannot be counted twice")
        # Retain known commit identity before pure comparison can fail.
        self.effects = replace(self.effects, latest_committed_state_id=str(witness.state.id), committed_revision_ids=(*known, *inserted))
        try:
            saved = state_from_record(witness.state)
            saved_hash = authored_state_hash(saved)
            if saved_hash != authored_state_hash(expected_state):
                raise AuditIntegrityError("Committed authored state differs from the dispatched checkpoint")
            # Materialize comparison under P4's owned projection lifetime.
            changed_fields = _changed_fields(self.effects.initial_state, saved)
        except (ValueError, TypeError, AuditIntegrityError) as exc:
            self.effects = replace(self.effects, verification="unavailable")
            if isinstance(exc, AuditIntegrityError):
                raise
            raise AuditIntegrityError("Committed checkpoint could not be decoded or compared") from exc
        batch = PersistedBatchEffects(
            assistant_message_id=assistant_message_id,
            state_id=str(witness.state.id),
            version=witness.state.version,
            tool_call_ids=tool_call_ids,
            inserted_state_ids=inserted,
            authored_state_hash=saved_hash,
        )
        self.effects = replace(
            self.effects,
            latest_verified_state=saved,
            latest_verified_state_id=str(witness.state.id),
            latest_authored_state_hash=saved_hash,
            net_changed_fields=changed_fields,
            verification="verified",
            batches=(*self.effects.batches, batch),
        )

    def follow_decision(self, state_id: str) -> None:
        """Follow a review the server decided in this turn: it moved the session head."""
        self.effects = replace(self.effects, latest_committed_state_id=state_id)

    def render_saved_scope(self) -> str:
        """Describe owned checkpoint evidence, not subsequent route settlement.

        Counts and net change cover accepted checkpoint witnesses only. No
        private values/paths or task-completion/approval claim is rendered.
        """
        count = self.effects.saved_revision_count
        if self.effects.verification == "not_persisted":
            return CHECKPOINT_SESSIONLESS_SCOPE if self.session_id is None else CHECKPOINT_NO_OPERATION_SCOPE
        if self.effects.verification == "unavailable":
            return CHECKPOINT_UNAVAILABLE_SCOPE.format(count=count)
        template = CHECKPOINT_CHANGED_SCOPE if self.effects.net_changed else CHECKPOINT_UNCHANGED_SCOPE
        return template.format(count=count)

    def mark_verification_unavailable(self) -> None:
        self.effects = replace(self.effects, verification="unavailable")
