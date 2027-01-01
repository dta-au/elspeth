"""Per-tool-call dispatch pipeline for the composer compose loop.

Extracted from ComposerServiceImpl._dispatch_tool_batch (service.py).
The loop keeps its dispatch order while named collaborators and batch facts
replace whole-service reads. Context and accumulator carriers replace the
prior nested-closure capture of loop-invariant and loop-carried inputs.

Behaviour-preservation contract: every terminal arm's
recorder.record(finish_*) / anti_anchor.record_* / llm_messages.append /
budget-class side-effect is identical to the pre-extraction method. Pinned by
tests/unit/web/composer/test_dispatch_arms_characterization.py.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict, cast
from uuid import UUID, uuid4

from pydantic import JsonValue
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.exc import OperationalError

from elspeth.contracts.composer_audit import PrivateToolAuthoring, ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import ComposerToolCall, ToolEffectBinding
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import AssistantMessage, ComposerMessage, ToolCallRecord, ToolResultMessage
from elspeth.contracts.composer_progress import ComposerProgressEvent, ComposerProgressSink
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError, FailedTurnMetadata, FrameworkBugError, carries_audit_integrity_failure
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.prompt_guard import PromptGuardToolArgumentParts
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.contracts.tool_calls import PROVIDER_TOOL_CALL_ID_MAX_LENGTH, is_utf8_encodable
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.canonical import canonical_json
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs.protocol import BlobQuotaExceededError
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer._compose_loop_carriers import (
    UnusableModelResponse,
    _AdmittedToolBatch,
    _AdmittedToolCall,
    _AdmittedToolFunction,
    _AdvisorCallSuccess,
    _AdvisorFirstPartyFailure,
    _AdvisorProviderFailure,
    _CallModelOutcome,
    _DispatchOutcome,
    _PluginCrash,
    _ToolBatchCancellationRequested,
    _ToolOutcome,
    _ToolOutcomeResponse,
)
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner
from elspeth.web.composer.advisor_request import advisor_feedback_payload
from elspeth.web.composer.anti_anchor import AntiAnchorTracker
from elspeth.web.composer.audit import (
    CREDENTIAL_REFUSAL_ERROR_MESSAGE,
    BufferingRecorder,
    DispatchAudit,
    begin_dispatch,
    begin_dispatch_or_arg_error,
    build_canonicalization_sentinel,
    dispatch_with_audit,
    finish_advisor_disposition,
    finish_arg_error,
    finish_cancelled,
    finish_dispatch_failure,
    finish_plugin_crash,
    finish_success,
    rebind_dispatch_arguments,
)
from elspeth.web.composer.authority_hashing import canonical_json_and_hash, composer_authority_canonical_json, composer_authority_hash
from elspeth.web.composer.batch_dependencies import Resource, has_unavailable_prerequisite, promised_resources, unavailable_resources
from elspeth.web.composer.bounded_json import (
    JsonBoundaryError,
    _validate_decoded_json,
    bounded_tool_arguments,
)
from elspeth.web.composer.call_arguments import (
    CustodySafeArguments,
    DispatchArguments,
    InvalidCallArguments,
    NonObjectCallArguments,
    RedactedToolArguments,
    RefusedCallArguments,
    TranscriptArguments,
    TurnCallArguments,
    UndecodedCallText,
)
from elspeth.web.composer.composer_preflight import ComposerPreflight
from elspeth.web.composer.discovery_cache import (
    CachedDiscoveryPayload as _CachedDiscoveryPayload,
)
from elspeth.web.composer.discovery_cache import (
    RuntimePreflightCache as _RuntimePreflightCache,
)
from elspeth.web.composer.discovery_cache import (
    admitted_result_from_cached_discovery_payload,
    tool_result_content_parts,
)
from elspeth.web.composer.discovery_cache import (
    cached_discovery_payload as _cached_discovery_payload,
)
from elspeth.web.composer.discovery_cache import (
    make_cache_key as _make_cache_key,
)
from elspeth.web.composer.discovery_cache import (
    result_from_cached_discovery_payload as _result_from_cached_discovery_payload,
)
from elspeth.web.composer.discovery_cache import (
    serialize_tool_result as _serialize_tool_result,
)
from elspeth.web.composer.discovery_cache import (
    tool_result_mutated_composition_state as _tool_result_mutated_composition_state,
)
from elspeth.web.composer.discovery_response import (
    AdmittedDiscoveryResult,
    admit_discovery_result,
    preview_source_proof_stop,
    serialize_admitted_discovery_result,
)
from elspeth.web.composer.edit_limits import EditLimits
from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.no_tool_policy import is_pending_interpretation_handoff
from elspeth.web.composer.pipeline_custody import (
    finalize_pipeline_custody,
    pipeline_quota_message,
    prepare_pipeline_custody,
)
from elspeth.web.composer.pipeline_planner import PipelinePlanResult
from elspeth.web.composer.pipeline_proposal import (
    AbsentBase,
    PipelineProposal,
    PresentBase,
    composition_content_hash,
)
from elspeth.web.composer.progress import (
    emit_progress,
    tool_batch_progress_event,
    tool_completed_progress_event,
    tool_started_progress_event,
)
from elspeth.web.composer.prompt_guard import PromptGuardRefused
from elspeth.web.composer.prompt_guard_rendering import json_argument_content_parts, json_content_parts
from elspeth.web.composer.proposals import build_tool_proposal_summary
from elspeth.web.composer.protocol import (
    ComposerConvergenceError,
    ComposerPluginCrashError,
    ComposerRuntimePreflightError,
    ToolArgumentError,
    ToolCallCapEvidence,
)
from elspeth.web.composer.received_arguments import DispatchableArguments, ReceivedToolArguments, ReviewedPipelineArguments
from elspeth.web.composer.required_controls import required_control_refusal
from elspeth.web.composer.schema_disclosure import SchemaDisclosureTracker
from elspeth.web.composer.source_demand import (
    SOURCE_DATA_CONTRACT_USER_TERM,
    build_source_data_contract_draft,
    sample_header_for_source,
    stamp_source_options_with_guarantees,
)
from elspeth.web.composer.state import CompositionState, ValidationSummary
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tool_error_payloads import (
    arg_error_payload as _arg_error_payload,
)
from elspeth.web.composer.tool_error_payloads import (
    argument_refusal_body,
)
from elspeth.web.composer.tool_offer import TOOL_NOT_OFFERED_ERROR
from elspeth.web.composer.tools import (
    RuntimePreflight,
    ToolContext,
    ToolResult,
    build_set_pipeline_candidate,
    execute_tool,
    finalize_tool_result,
    is_blob_store_only_mutation_tool,
    is_cacheable_discovery_tool,
    is_discovery_tool,
    is_mutation_tool,
    is_session_aware_tool,
    normalize_tool_result_validation,
)
from elspeth.web.composer.tools._common import _candidate_rejection_result, _saved_graph_rejection_result
from elspeth.web.composer.tools._dispatch import PreparedDiscovery, prepare_cacheable_discovery, require_schema_valid_arguments
from elspeth.web.composer.tools._registry import resolve_tool_effects, response_contract_for
from elspeth.web.composer.tools.blobs import admit_blob_mutation
from elspeth.web.composer.tools.declarations import EffectDomain
from elspeth.web.composer.tools.discovery import is_proposal_eligible_tool
from elspeth.web.composer.tools.generation import GetPluginSchemaArgumentsModel, MalformedSourceProofClaim, _admit_source_proof_claims
from elspeth.web.composer.tools.sessions import (
    ADVISOR_TRIGGER_CANNOT_COMPLETE,
    RequestAdvisorHintArgumentsModel,
    SetPipelineCandidate,
    _RequestInterpretationReviewArgumentsModel,
)
from elspeth.web.composer.tools.wire_projection import _WIRE_TOOL_DEFS, decode_wire_arguments, encode_semantic_arguments
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.credential_guard import (
    CredentialMaterialRefused,
    require_no_credential_material,
    require_no_credential_material_in_llm_metadata,
    require_no_credential_material_in_tool_wire,
)
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    InconsistentSessionDataError,
    current_source_data_contract_demand,
    interpretation_sites,
    server_staged_review_preservation_error,
    source_name_from_component_id,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.converters import state_from_committed_record
from elspeth.web.sessions.proposal_blob_refs import (
    PROPOSAL_RESOURCE_UNAVAILABLE_MESSAGE,
    MalformedProposalBlobReferenceError,
    ProposalResourceUnavailableError,
)
from elspeth.web.sessions.protocol import StaleComposeStateError

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy import Engine

    from elspeth.contracts.secrets import WebSecretResolver
    from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner
    from elspeth.web.composer.pipeline_custody import PipelineCustodyPreparation
    from elspeth.web.composer.provider_quota import ProviderInvocationOwner
    from elspeth.web.composer.redaction_telemetry import RedactionTelemetry
    from elspeth.web.composer.session_tool import SessionToolOwner
    from elspeth.web.composer.turn_effects import TurnEvidence
    from elspeth.web.secrets.wiring_policy import SecretWiringPolicy
    from elspeth.web.sessions.protocol import (
        ComposerSessionPreferencesRecord,
        SessionOperationAuthority,
        SessionServiceProtocol,
    )


_MAX_PENDING_PROPOSALS_PER_TURN: Final[int] = 10

# The words the planner recognises a no-op mutation by. The skill's post-call-hint rule names this
# phrase, and a test binds the two, so the hint and the guidance cannot drift apart.
NO_CHANGE_HINT_KEY_PHRASE: Final[str] = "pipeline is unchanged"
NO_CHANGE_HINT_TEXT: Final[str] = f"The {NO_CHANGE_HINT_KEY_PHRASE}; no proposal was submitted for approval."


@dataclass(frozen=True, slots=True)
class _UnappliedAdmission:
    """An actual admission outcome reused by audited dispatch, never replayed."""

    disposition: Literal["refused", "no_change"]
    result: ToolResult


def _unapplied_admission(
    result: ToolResult,
    disposition: Literal["refused", "no_change"],
    *,
    state: CompositionState,
    validation: ValidationSummary,
    runtime_preflight: ValidationResult | None,
) -> _UnappliedAdmission:
    return _UnappliedAdmission(
        disposition,
        replace(
            result,
            updated_state=state,
            validation=validation if disposition == "no_change" else result.validation,
            runtime_preflight=runtime_preflight,
            affected_nodes=(),
            prior_validation=None,
            applied_component=None,
            draft_changes=() if disposition == "no_change" else None,
            post_call_hints=(
                (
                    *result.post_call_hints,
                    ComposerHint(NO_CHANGE_HINT_TEXT, requires_tools=frozenset()),
                )
                if disposition == "no_change"
                else result.post_call_hints
            ),
        ),
    )


class _ProposalPayload(TypedDict):
    """The ``data`` payload of an APPROVAL_REQUIRED tool result, in wire order.

    No ``success`` inside the payload: the envelope's own ``success`` already
    says it, and ``status`` is the discriminator a reader keys on
    (elspeth-e405ad7cd2, F1).

    Constructed inline as the ``data=`` argument in ``run_tool_batch`` and never
    bound to a name: that — not the type — is what stops a later re-shaping,
    because there is no local, alias, ``cast`` widening or callee for a store to
    travel through (verify-gate VG-F1 measured all three escaping both mypy and
    the previous name-based gate). The type's own job is the constructor call:
    mypy refuses an extra, missing or mistyped key there. The envelope gate pins
    the call's keyword order to the wire order and to this class's keys.
    """

    status: Literal["APPROVAL_REQUIRED"]
    proposal_id: str
    tool_name: str
    summary: str
    message: str


class _PrevalidationRejectedStatus(TypedDict):
    """The status fields merged onto a PREVALIDATION_REJECTED payload, in wire order.

    The payload retains any independent candidate ``data`` plus these fields;
    rejection details remain in ``validation.errors``. Fields merge through a TypedDict constructor
    rather than a bare dict literal so mypy refuses an extra key at the merge —
    a ``"success": True`` added here is the F1 twin returning eleven lines from
    the payload that pins it out, and nothing in the tree killed that mutant
    (red-team RED-R3-2, mutant G6).

    No ``applied_version``. The result now carries the unapplied state on its
    envelope, so the envelope's ``version`` IS the applied version and a second
    copy under ``data`` would be a twin (systems seat SYS-R3-3).
    ``candidate_version`` stays: it is the only carrier of a fact the envelope
    does not have.
    """

    status: Literal["PREVALIDATION_REJECTED"]
    applied: Literal[False]
    candidate_version: int
    message: str


_MISSING_TOOL_CALL_FIELD = object()


def _admit_tool_batch(tool_calls: Sequence[Any]) -> _AdmittedToolBatch:
    """Copy and validate provider calls before the first await or side effect.

    Field presence is probed with ``getattr(..., _MISSING_TOOL_CALL_FIELD)``
    and NEVER with a ``runtime_checkable`` ``Protocol`` ``isinstance()``
    check. Since Python 3.12 a runtime-checkable Protocol's
    ``__instancecheck__`` resolves members through
    ``inspect.getattr_static``, which deliberately bypasses ``__getattr__``.
    Real provider tool calls do not survive that: LiteLLM's
    ``litellm.types.utils.ChatCompletionMessageToolCall`` declares NO
    pydantic model fields at all — ``id``/``type``/``function`` live in
    ``__pydantic_extra__`` and resolve only through ``BaseModel.__getattr__``
    — so a Protocol ``isinstance()`` rejects every genuine tool call from
    every provider (elspeth-9ea866438b). Do not "harden" this back into a
    Protocol check.

    The Tier-3 posture is unchanged and lives entirely in the value
    assertions below plus the read-once copy into the frozen
    ``_AdmittedToolCall``/``_AdmittedToolFunction``: a missing field, a
    non-``str`` field, a blank/oversized/duplicate ID are each still a hard
    ``UnusableModelResponse``, and every field is read exactly once and
    snapshotted, so nothing downstream can be re-resolved to a different
    value. What is deliberately NOT asserted is the *mechanism* by which a
    provider object resolves those fields — that is unobservable at this
    boundary once the values are snapshotted, and demanding static
    resolution is precisely what broke against reality.

    ``getattr`` absorbs only ``AttributeError``. A provider object whose
    ``__getattr__`` raises something else propagates that exception rather
    than converting it to ``UnusableModelResponse``; that matches the
    behaviour this guard had before the Protocol experiment, and widening
    to ``except Exception`` would turn this into the permissive duck-type
    the boundary exists to prevent.
    """
    admitted_calls: list[_AdmittedToolCall] = []
    call_ids: set[str] = set()
    for tool_call in tool_calls:
        call_id = getattr(tool_call, "id", _MISSING_TOOL_CALL_FIELD)
        if call_id is _MISSING_TOOL_CALL_FIELD:
            raise UnusableModelResponse("Composer tool batch is missing a provider tool-call ID")
        if type(call_id) is not str:
            raise UnusableModelResponse("Composer tool batch contains a non-string provider tool-call ID")
        require_no_credential_material(
            {"tool_call_id": call_id},
            surface="composer_provider_response",
        )
        if not is_utf8_encodable(call_id):
            raise UnusableModelResponse("Composer tool-call ID contains an incomplete Unicode character")
        if not call_id.strip():
            raise UnusableModelResponse("Composer tool batch contains a blank provider tool-call ID")
        if len(call_id) > PROVIDER_TOOL_CALL_ID_MAX_LENGTH:
            raise UnusableModelResponse("Composer tool batch contains an oversized provider tool-call ID")
        if call_id in call_ids:
            raise UnusableModelResponse("Composer tool batch contains duplicate provider tool-call IDs")

        function = getattr(tool_call, "function", _MISSING_TOOL_CALL_FIELD)
        function_name = getattr(function, "name", _MISSING_TOOL_CALL_FIELD)
        function_arguments = getattr(function, "arguments", _MISSING_TOOL_CALL_FIELD)
        if type(function_name) is not str or type(function_arguments) is not str:
            raise UnusableModelResponse("Composer tool batch contains malformed provider function metadata")
        require_no_credential_material(
            {"tool_name": function_name},
            surface="composer_provider_response",
        )
        if not is_utf8_encodable(function_name):
            raise UnusableModelResponse("Composer tool name contains an incomplete Unicode character")
        if not function_name.strip():
            raise UnusableModelResponse("Composer tool batch contains blank provider function name")

        call_ids.add(call_id)
        admitted_calls.append(
            _AdmittedToolCall(
                id=call_id,
                function=_AdmittedToolFunction(
                    name=function_name,
                    arguments=function_arguments,
                ),
            )
        )
    return _AdmittedToolBatch(
        calls=tuple(admitted_calls),
        call_ids=frozenset(call_ids),
    )


def _stages_composition_proposal(tool_name: str) -> bool:
    """Whether explicit approval stages this tool as a composition-changing proposal.

    Blob-store-only tools are excluded: ``create_blob`` stays immediate and the
    destructive ``update_blob``/``delete_blob`` proposals never advance the
    composition state, so they keep their existing staging behaviour.
    """
    return is_mutation_tool(tool_name) and not is_blob_store_only_mutation_tool(tool_name)


async def _approval_containment_refusal(
    calls: tuple[_AdmittedToolCall, ...],
    *,
    sessions_service: SessionServiceProtocol,
    session_id: UUID,
    current_state_id: str | None,
) -> tuple[Literal["batch", "pending"], str] | None:
    """Return ``(reason, message)`` when this batch may not stage a composition proposal.

    Every staged composition edit is previewed against the committed pipeline
    and recorded with that pipeline as its base; accepting one moves the base
    and its siblings then fail the accept-time base check for ever. Until
    proposals are cumulative, at most one composition proposal is outstanding:
    a batch carrying several is refused whole, and a single one is refused
    while an earlier proposal still awaits the user. The decision is made from
    tool names and durable rows alone, before any call is previewed, so no
    refused call has an effect.
    """
    staged = sum(1 for call in calls if _stages_composition_proposal(call.function.name))
    if staged > 1:
        return (
            "batch",
            # Counted by tool name, so a sibling that fails its own argument
            # checks is included: the wording is true of every call whatever
            # each one's own result says.
            f"This session requires approval for pipeline changes and this response carried {staged} pipeline-change "
            "calls. None of them was applied and no proposal was recorded: only one proposal can await the user at a "
            "time. Send the first change alone, then tell the user what follows; send each next change after the one "
            "before it is accepted. A pipeline between narrow changes does not have to validate: a narrow change "
            "that leaves errors is still recorded as a proposal, and the errors clear with the last change. "
            "Every set_pipeline or splice_transform call, including a repeated insertion, must leave the whole pipeline valid "
            "or it is refused with no proposal, so an insertion must fix any earlier errors. "
            "Some other changes also refuse an invalid node configuration anywhere in the pipeline, "
            "even one already there. "
            "create_blob is not a pipeline change: in an earlier response, create the file "
            "for the prompt; then send the one call carrying its marker.",
        )
    if staged == 1:
        pending = [
            proposal
            for proposal in await sessions_service.list_composition_proposals(session_id, status="pending")
            if not is_blob_store_only_mutation_tool(proposal.tool_name)
        ]
        if pending:
            others = f" ({len(pending) - 1} more are also pending)" if len(pending) > 1 else ""
            # Accept refuses a proposal whose recorded base is no longer the
            # current state, including one staged before the session had any
            # state once a state exists (blob-store-only proposals are already
            # excluded above), so offering "accept" for one would be false.
            base = pending[0].base_state_id
            base_moved = (base is None and current_state_id is not None) or (base is not None and str(base) != current_state_id)
            decision = (
                "It can no longer be accepted because the saved pipeline changed after it was created: tell the user they "
                "must reject it first, then ask again."
                if base_moved
                else "Tell the user they must accept or reject the pending proposal first, then ask again."
            )
            return (
                "pending",
                f"Proposal {pending[0].id} ({pending[0].tool_name}) is still awaiting the user's decision{others}. Nothing "
                f"from this call was applied and no new proposal was recorded. Do not retry or rephrase this change. {decision}",
            )
    return None


def _pending_proposal_cap_error(
    observed: int,
    *,
    ctx: ToolBatchContext,
    state: CompositionState,
    invocation_start: int,
) -> ComposerConvergenceError:
    """Build the failure for an explicit-approval turn over the pending-proposal cap.

    The model's own turn exceeded a composer per-turn budget, so this is a
    convergence failure (422 with partial-state persistence), not the generic
    service-setup failure a bare ``ComposerServiceError`` maps to. The
    provider completion that carried the batch is already in ``ctx.recorder``
    and rides out on the exception for the route's LLM-call persistence.

    Retain the attempted prefix of this batch. Earlier turns were already
    persisted by P4; the denied call and remaining suffix were never attempted.

    Mirrors ``ComposerServiceImpl._enforce_tool_call_cap``: the same reason
    code (the wire reason is derived from ``budget_exhausted``), with a
    value-free ``cap_kind`` evidence key that tells the two per-turn caps
    apart in the exception evidence.
    """
    return ComposerConvergenceError.capture(
        max_turns=ctx.composition_turns_used + ctx.discovery_turns_used,
        budget_exhausted="composition",
        state=state,
        initial_version=ctx.initial_version,
        tool_invocations=ctx.recorder.invocations[invocation_start:],
        llm_calls=ctx.recorder.llm_calls,
        reason="tool_call_cap_exceeded",
        evidence=ToolCallCapEvidence(observed=observed, cap=_MAX_PENDING_PROPOSALS_PER_TURN, cap_kind="pending_proposals"),
        failed_turn=ctx.failed_turn,
    )


def _bind_composer_effect(
    *,
    session_id: str | None,
    session_operation_context: SessionOperationContext | None,
    provider_attempt_id: str | None,
    user_message_id: str | None,
    tool_call_id: str,
    tool_name: str,
    admission: AdmissionCapture,
    proposal_locator: UUID | None = None,
) -> ComposerToolCall:
    if admission.operation is None:
        raise AuditIntegrityError("Composer effect requires the admission of its call")
    if provider_attempt_id is None:
        raise AuditIntegrityError("Composer effect requires the current primary provider attempt")
    if session_operation_context is None or session_operation_context.fence.session_id != session_id or user_message_id is None:
        raise AuditIntegrityError("Composer effect requires its session fence and originating message")
    return ComposerToolCall(
        ToolEffectBinding(
            fence=session_operation_context.fence,
            provider_attempt_id=provider_attempt_id,
            user_message_id=user_message_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            admission_reference=admission.operation.reference,
            proposal_locator=proposal_locator,
        )
    )


async def _try_finalize_proposal_custody(
    custody: PipelineCustodyPreparation,
    *,
    engine: Engine,
    data_dir: str | Path,
    max_storage_per_session: int,
    origin: ComposerToolCall,
    session_operation_context: SessionOperationContext | None,
    session_operation_authority: SessionOperationAuthority | None,
) -> str | None:
    """Return an explicit quota outcome while preserving other failures."""
    try:
        await finalize_pipeline_custody(
            custody,
            engine=engine,
            data_dir=data_dir,
            max_storage_per_session=max_storage_per_session,
            origin=origin,
            effect_arguments=custody.arguments_digest,
            session_operation_context=session_operation_context,
            session_operation_authority=session_operation_authority,
        )
    except BlobQuotaExceededError as exc:
        return await run_sync_in_worker(pipeline_quota_message, exc, custody, engine)
    return None


@trust_boundary(
    tier=3,
    source="frozen ToolResult.data of a prevalidation-rejected candidate (external authorship retained through freezing)",
    source_param="candidate_data",
    suppresses=("R5",),
    invariant=(
        "never raises on malformed input: a Mapping is returned as-is, None yields an empty seed, and any "
        "other shape is carried structurally under the 'candidate_data' key rather than dropped or coerced"
    ),
    non_raising=True,
)
def _prevalidation_feedback_seed(candidate_data: Any) -> Mapping[str, Any]:
    """Seed the PREVALIDATION_REJECTED feedback payload from a candidate's data.

    ``candidate_data`` is ``ToolResult.data``, and ``ToolResult`` is a frozen
    dataclass whose ``__post_init__`` runs ``freeze_fields(self, "data")``
    whenever it is not None. A mapping therefore arrives here as a
    ``mappingproxy``, for which BOTH ``type(x) is dict`` **and**
    ``isinstance(x, dict)`` are False — only ``isinstance(x, Mapping)`` is
    True. The membership test MUST stay ABC-shaped: an exact-dict form makes
    the first arm unreachable, sends every rejection to the fallback, and stops
    the composer model seeing independent candidate data, such as credential
    repair metadata, at the top level of the feedback. Tracing the
    producers does not establish otherwise — the container freezes the field
    after they built it.

    The fallback carries an unexpected shape structurally rather than letting
    ``dict()`` raise: the caller invokes this from inside a ``try``'s ``else:``
    clause, which none of its handlers catch, so a raise would escape
    ``run_tool_batch`` instead of degrading into feedback.

    Returns a read-only seed; the caller copies it into the mutable payload it
    then updates with the status fields.
    """
    if isinstance(candidate_data, Mapping):
        return candidate_data
    if candidate_data is None:
        return {}
    return {"candidate_data": candidate_data}


@dataclass(frozen=True, slots=True)
class _BatchAssistant:
    position: int
    message: AssistantMessage
    transcript: AdvisorTranscriptOwner | None

    def edit_call(
        self,
        messages: list[ComposerMessage],
        *,
        call_index: int,
        tool_call_id: str,
        tool_name: str,
        encoded: str | None = None,
    ) -> _BatchAssistant:
        """Replace one admitted argument and its inspection partition together."""
        if type(messages) is not list or not 0 <= self.position < len(messages) or messages[self.position] is not self.message:
            raise AuditIntegrityError("Active assistant changed before argument replacement")
        if any(message is self.message for i, message in enumerate(messages) if i != self.position):
            raise AuditIntegrityError("Active assistant occurs at multiple positions")
        calls = self.message.tool_calls
        if not calls or not 0 <= call_index < len(calls):
            raise AuditIntegrityError("Missing active assistant tool call")
        call = calls[call_index]
        if (call.id, call.name) != (tool_call_id, tool_name):
            raise AuditIntegrityError("Active assistant tool call changed before argument replacement")
        if encoded is not None:
            call = replace(call, arguments=encoded)
        entry = PromptGuardToolArgumentParts(call_index, json_argument_content_parts(call.arguments))
        siblings = (part for part in self.message.tool_argument_parts or () if part.tool_call_index != call_index)
        updated = replace(
            self.message,
            tool_calls=(*calls[:call_index], call, *calls[call_index + 1 :]),
            tool_argument_parts=tuple(sorted((*siblings, entry), key=lambda part: part.tool_call_index)),
        )
        active = replace(self, message=updated)
        if self.transcript is not None:
            self.transcript.replace_observed_assistant(self.message, updated, call_index=call_index)
        messages[self.position] = updated
        return active


def _undispatched_field_count(tool_name: str, text: str, sent_dialect: ToolContractDialect | None) -> int | None:
    """Count the fields of a call that is refused before its arguments are decoded.

    ``sent_dialect`` is ``None`` for a tool that was not in the sent list and
    so has no wire wrapper.
    """
    try:
        decoded = bounded_tool_arguments(text, label=f"{tool_name} arguments")
    except (TypeError, ValueError):
        return None
    if type(decoded) is not dict:
        return None
    if sent_dialect is not None:
        try:
            return len(decode_wire_arguments(tool_name, sent_dialect, decoded).semantic)
        except ToolArgumentError:
            return len(decoded)
    return len(decoded)


def _replace_llm_tool_call_arguments(
    llm_messages: list[ComposerMessage],
    *,
    active: _BatchAssistant,
    call_index: int,
    tool_name: str,
    tool_call_id: str,
    arguments: TranscriptArguments,
    dialect: ToolContractDialect,
) -> _BatchAssistant:
    """Replace the active assistant call with custody-safe arguments.

    The compose loop appends the provider-authored assistant message before
    dispatch.  A subsequent provider turn must not receive raw inline bytes
    from that history after ELSPETH has intercepted them for proposal custody.
    ``arguments`` are always the flat internal shape; set_pipeline is
    re-enveloped only while serializing the provider transcript.

    Custody-safe and redacted arguments are the tool's semantic arguments and
    go back to the wire form of ``dialect`` through
    ``encode_semantic_arguments``. A record of refused arguments keeps the
    plain ``{"pipeline": ...}`` wrap.

    The transcript keeps the model's key order: map order in ``sources``,
    ``row_union.branches`` and ``coalesce.branches`` is semantic, so a sorted
    re-serialisation would show the model an order it never authored.
    """
    if tool_name != "set_pipeline":
        encoded = json.dumps(arguments.to_wire(), separators=(",", ":"))
    elif isinstance(arguments, (CustodySafeArguments, RedactedToolArguments)):
        encoded = json.dumps(encode_semantic_arguments(tool_name, dialect, arguments.value), separators=(",", ":"))
    else:
        encoded = json.dumps({"pipeline": arguments.to_wire()}, separators=(",", ":"))
    return active.edit_call(
        llm_messages,
        call_index=call_index,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        encoded=encoded,
    )


@dataclass(slots=True)
class _SetPipelineFinalization:
    """Pure candidate-finalization outcome before custody or publication.

    ``reviewed`` is the draft with its canonical review rows. It is None where
    the authored arguments stand as they were sent.
    """

    context: ToolContext
    candidate: SetPipelineCandidate
    reviewed: ReviewedPipelineArguments | None = None
    coverage_refused: bool = False


def _parse_review_json_object(value: object) -> dict[str, JsonValue]:
    """Admit bounded, finite JSON without detaching authored container identity."""
    if type(value) is not dict:
        raise AuditIntegrityError("Accepted review arguments must contain exact JSON objects")
    _validate_decoded_json(value, label="accepted review arguments")
    return cast(dict[str, JsonValue], value)


@dataclass(slots=True)
class _ValidatedReviewComponent:
    authored: dict[str, JsonValue]
    options: dict[str, JsonValue]

    @classmethod
    def parse(cls, value: object) -> _ValidatedReviewComponent:
        authored = _parse_review_json_object(value)
        options = _parse_review_json_object(authored["options"]) if "options" in authored else {}
        return cls(authored, options)


def _preserve_candidate_review_requirements(
    arguments: object,
    candidate_state: CompositionState,
) -> dict[str, JsonValue]:
    """Keep validated backend review rows without rewriting authored graph data.

    Called only after an acceptable public candidate. Its component identities
    must match the supplied graph; only canonical review roots are copied from
    that owned candidate. Provider input never grants internal authority.
    """
    authored = _parse_review_json_object(arguments)

    def with_reviews(component: _ValidatedReviewComponent, canonical_options: object) -> dict[str, JsonValue]:
        options = _parse_review_json_object(deep_thaw(canonical_options))
        if INTERPRETATION_REQUIREMENTS_KEY not in options:
            if INTERPRETATION_REQUIREMENTS_KEY not in component.options:
                return component.authored
            return {
                **component.authored,
                "options": {key: value for key, value in component.options.items() if key != INTERPRETATION_REQUIREMENTS_KEY},
            }
        requirements = options[INTERPRETATION_REQUIREMENTS_KEY]
        if INTERPRETATION_REQUIREMENTS_KEY in component.options and component.options[INTERPRETATION_REQUIREMENTS_KEY] == requirements:
            return component.authored
        return {**component.authored, "options": {**component.options, INTERPRETATION_REQUIREMENTS_KEY: requirements}}

    normalized = dict(authored)
    changed = False
    argument_nodes = authored["nodes"] if "nodes" in authored else []
    if type(argument_nodes) is not list:
        raise AuditIntegrityError("Accepted candidate nodes must be an exact JSON array")
    components = tuple(_ValidatedReviewComponent.parse(node) for node in argument_nodes)
    candidate_nodes = {node.id: node for node in candidate_state.nodes}
    node_ids = tuple(component.authored["id"] for component in components)
    if any(type(node_id) is not str for node_id in node_ids):
        raise AuditIntegrityError("Accepted candidate node identities must be exact strings")
    if len(components) != len(candidate_nodes) or set(cast(tuple[str, ...], node_ids)) != set(candidate_nodes):
        raise AuditIntegrityError("Accepted candidate node identities differ from the authored graph")
    normalized_nodes = [with_reviews(component, candidate_nodes[cast(str, component.authored["id"])].options) for component in components]
    if any(normalized_node is not component.authored for normalized_node, component in zip(normalized_nodes, components, strict=True)):
        normalized["nodes"] = list(normalized_nodes)
        changed = True

    if "source" in authored and authored["source"] is not None:
        if set(candidate_state.sources) != {"source"}:
            raise AuditIntegrityError("Accepted candidate source identities differ from the authored graph")
        source = _ValidatedReviewComponent.parse(authored["source"])
        normalized_source = with_reviews(source, candidate_state.sources["source"].options)
        if normalized_source is not source.authored:
            normalized["source"] = normalized_source
            changed = True
    if "sources" in authored and authored["sources"] is not None:
        sources = _parse_review_json_object(authored["sources"])
        if set(sources) != set(candidate_state.sources):
            raise AuditIntegrityError("Accepted candidate source identities differ from the authored graph")
        normalized_sources: dict[str, JsonValue] = {
            name: with_reviews(_ValidatedReviewComponent.parse(source), candidate_state.sources[name].options)
            for name, source in sources.items()
        }
        if any(normalized_sources[name] is not sources[name] for name in sources):
            normalized["sources"] = normalized_sources
            changed = True
    return normalized if changed else authored


async def _finalize_complete_set_pipeline_candidate(
    arguments: ReceivedToolArguments,
    state: CompositionState,
    context: ToolContext,
    *,
    plugin_snapshot: PluginAvailabilitySnapshot,
    policy_catalog: PolicyCatalogView,
    admission: AdmissionCapture,
    edit_limits: EditLimits | None = None,
) -> _SetPipelineFinalization:
    """Admit coverage before retaining canonical review authority.

    ``admission`` records the arguments the model sent. The rebuild below
    uses server-canonical review rows, so it is a preparation of the same
    call and not another admission.
    """
    authored = arguments.to_wire()
    candidate = await run_sync_in_worker(build_set_pipeline_candidate, authored, state, context, admission=admission)
    if not candidate.result.success:
        return _SetPipelineFinalization(context, candidate)

    # Coverage is checked before acceptability here, unlike the planner: an
    # incomplete freeform candidate can still be committed, so a new gap must
    # be refused before it lands. The planner discards any unacceptable
    # candidate, so it reports validation errors first.
    if edit_limits and (message := await run_sync_in_worker(edit_limits.check, state, candidate.result.updated_state, policy_catalog)):
        rejected = _candidate_rejection_result(state, message, error_code="validation_error", rejected_component="pipeline")
        return _SetPipelineFinalization(context, SetPipelineCandidate(result=rejected, prepared_inline_blob=None))
    refusal = await run_sync_in_worker(required_control_refusal, state, candidate.result.updated_state, plugin_snapshot, policy_catalog)
    if refusal is not None:
        return _SetPipelineFinalization(
            context,
            SetPipelineCandidate(result=refusal.tool_result(state), prepared_inline_blob=None),
            coverage_refused=True,
        )
    if not candidate.acceptable:
        return _SetPipelineFinalization(context, candidate)

    canonical_arguments = _preserve_candidate_review_requirements(authored, candidate.result.updated_state)
    if canonical_arguments is authored:
        return _SetPipelineFinalization(context, candidate)

    audit_arguments = CustodySafeArguments.of_call("set_pipeline", canonical_arguments)
    internal_context = replace(
        context,
        tool_arguments_hash=composer_authority_hash(audit_arguments.to_wire()),
        _interpretation_requirements_are_internal=True,
    )
    canonical_candidate = await run_sync_in_worker(
        build_set_pipeline_candidate,
        canonical_arguments,
        state,
        internal_context,
    )
    if not canonical_candidate.acceptable:
        raise AuditIntegrityError("Review finalization produced an unacceptable set_pipeline candidate")
    return _SetPipelineFinalization(
        internal_context,
        canonical_candidate,
        ReviewedPipelineArguments.of_accepted_candidate(canonical_arguments, candidate),
    )


async def _finalize_completed_incremental_mutation(
    result: ToolResult,
    prior_state: CompositionState,
    *,
    plugin_snapshot: PluginAvailabilitySnapshot,
    policy_catalog: PolicyCatalogView,
    edit_limits: EditLimits | None = None,
) -> ToolResult:
    """Refuse newly uncovered sites before successful audit or state publication."""
    if not result.success or result.updated_state.version <= prior_state.version:
        return result
    if edit_limits and (message := await run_sync_in_worker(edit_limits.check, prior_state, result.updated_state, policy_catalog)):
        return _saved_graph_rejection_result(prior_state, message, error_code="validation_error", rejected_component=None)
    refusal = await run_sync_in_worker(required_control_refusal, prior_state, result.updated_state, plugin_snapshot, policy_catalog)
    return result if refusal is None else refusal.tool_result(prior_state)


@dataclass(frozen=True, slots=True, repr=False)
class ToolBatchProvenance:
    """Requested-model and skill identity reused by tool audit and proposals."""

    model_identifier: str
    provider: str | None
    skill_hash: str


@dataclass(frozen=True, slots=True, repr=False)
class ToolBatchCustody:
    """Stable deployment custody inputs, with references frozen for this batch."""

    data_dir: str
    session_engine: Engine | None
    secret_service: WebSecretResolver | None
    secret_wiring_policy: SecretWiringPolicy
    max_blob_storage_per_session_bytes: int


@dataclass(frozen=True, slots=True)
class ToolBatchContext:
    """Loop-invariant inputs to the dispatch loop, built once per batch.

    ``frozen=True`` prevents rebinding the field *references* only. The
    ``discovery_cache`` and ``runtime_preflight_cache`` fields are
    intentionally-mutable shared caches the dispatch loop writes into; they
    are deliberately exempt from the project's ``deep_freeze`` contract
    because deep-freezing them would break the loop's cache-write behaviour.
    No ``__post_init__`` freeze guard is added for that reason.
    """

    session_tools: SessionToolOwner
    provenance: ToolBatchProvenance
    custody: ToolBatchCustody
    redaction_telemetry: RedactionTelemetry
    preflight: ComposerPreflight
    schema_disclosure: SchemaDisclosureTracker
    advisor_checkpoint: AdvisorCheckpointOwner
    advisor_max_calls_per_compose: int
    advisor_timeout_seconds: float
    recorder: BufferingRecorder
    anti_anchor: AntiAnchorTracker
    discovery_cache: dict[str, _CachedDiscoveryPayload]
    runtime_preflight_cache: _RuntimePreflightCache
    session_id: str | None
    session_operation_context: SessionOperationContext | None
    user_id: str | None
    user_message_id: str | None
    user_message_content: str | None
    current_state_id: str | None
    actor: str
    initial_version: int
    deadline: float
    progress: ComposerProgressSink | None
    session_scope: str
    turn_sessions_service: SessionServiceProtocol | None
    turn_session_uuid: UUID | None
    turn_preferences: ComposerSessionPreferencesRecord | None
    cancellation_requested: asyncio.Event
    plugin_snapshot: PluginAvailabilitySnapshot
    policy_catalog: PolicyCatalogView
    # The dialect the loop's tool list was sent under on this call. The
    # service resolves it once and builds both the sent list and this context
    # from the same value, so decode always reads the W that was sent.
    tool_contract_dialect: ToolContractDialect
    edit_limits: EditLimits | None = None
    turn_evidence: TurnEvidence | None = None
    session_operation_authority: SessionOperationAuthority | None = None
    provider_owner: ProviderInvocationOwner | None = None
    # Driver turn counters and last persisted tool-call turn, read only when
    # the batch raises a ComposerConvergenceError (``turns_used`` and
    # ``failed_turn`` on the 422 body), exactly as ``_enforce_tool_call_cap``
    # reports them.
    composition_turns_used: int = 0
    discovery_turns_used: int = 0
    failed_turn: FailedTurnMetadata | None = None


@dataclass(slots=True)
class _CallWireFacts:
    """One tool call's wire facts, filled in as ``run_tool_batch`` learns them.

    Deliberately mutable: it is created at the top of each call's iteration
    and captured by that iteration's ``_append_tool_outcome`` as a default
    argument, and decode runs after the closure is defined, so a holder
    avoids late binding through a loop variable. ``strict_sent`` follows
    D16 (the ``strict`` key sent for the tool, ``None`` when none was sent)
    and ``wire_conformant`` is ``None`` exactly where no arguments were
    decoded.
    """

    strict_sent: bool | None = None
    wire_conformant: bool | None = None


@dataclass(slots=True)
class BatchAccumulator:
    """Driver-owned state threaded across compose-loop turns.

    These four are the only live loop-carried inputs: ``run_tool_batch``
    reads each exactly once (alias preamble) and the driver carries the
    updated values forward via ``_DispatchOutcome``. The batch body keeps
    every other accumulator (``tool_outcomes``, ``turn_has_mutation``, ...)
    as inline locals, so they are NOT fields here — adding them back would
    create a second, unread source of truth shadowing those locals. The
    deferred Phase 3 (locals->carriers) migration is what would move that
    state onto this carrier; until then this is exactly the live surface.
    """

    state: CompositionState
    last_validation: ValidationSummary | None
    last_runtime_preflight: ValidationResult | None
    advisor_calls_used: int


async def _await_started_tool_stage[T](awaitable: Awaitable[T], *, audit: DispatchAudit, recorder: BufferingRecorder) -> T:
    """Close a started dispatch when one unaudited async stage cancels."""
    try:
        return await awaitable
    except asyncio.CancelledError as cancellation:
        recorder.record(finish_cancelled(audit, exc=cancellation))
        raise


def _interrupts_tool_drain(member: BaseException) -> bool:
    """Only process control interrupts the drain. Let subgroup visit each nested group."""
    return not isinstance(member, (BaseExceptionGroup, Exception, asyncio.CancelledError))


def requires_tool_integrity_drain(failure: BaseException) -> bool:
    """Keep cancellations beside audit faults, but never intercept process control."""
    if not carries_audit_integrity_failure(failure):
        return False
    if not isinstance(failure, BaseExceptionGroup):
        return True
    return failure.subgroup(_interrupts_tool_drain) is None


async def run_tool_batch(
    *,
    call_model: _CallModelOutcome,
    ctx: ToolBatchContext,
    acc: BatchAccumulator,
    llm_messages: list[ComposerMessage],
) -> tuple[_DispatchOutcome, int]:
    """Execute one tool batch — extracted verbatim from
    ``ComposerServiceImpl._dispatch_tool_batch``.

    See the module docstring and ``ToolBatchContext`` for the
    behaviour-preservation contract. The body below is the former method
    body with deployment facts and collaborators supplied through
    ``ToolBatchContext`` and driver-owned locals supplied by the preamble.
    """
    # ------------------------------------------------------------------
    # Alias preamble: reconstruct the original ``_dispatch_tool_batch``
    # local namespace so the branch ordering below remains intact. Loop-invariant
    # inputs come from ``ctx``; the four driver-owned loop-carried inputs come
    # from ``acc``. Every other body init (``tool_outcomes = []``,
    # ``turn_has_mutation = False``, ...) stays inline exactly as before, so
    # the closures, the ``_append_tool_outcome`` default-arg capture, and
    # every loop reassignment keep working against the same local names.
    # Former service reads now use named collaborators and immutable batch facts.
    # ------------------------------------------------------------------
    recorder = ctx.recorder
    batch_invocation_start = len(recorder.invocations)
    anti_anchor = ctx.anti_anchor
    discovery_cache = ctx.discovery_cache
    runtime_preflight_cache = ctx.runtime_preflight_cache
    session_id = ctx.session_id
    user_id = ctx.user_id
    user_message_id = ctx.user_message_id
    user_message_content = ctx.user_message_content
    current_state_id = ctx.current_state_id
    actor = ctx.actor
    initial_version = ctx.initial_version
    deadline = ctx.deadline
    progress = ctx.progress
    session_scope = ctx.session_scope
    turn_sessions_service = ctx.turn_sessions_service
    turn_session_uuid = ctx.turn_session_uuid
    turn_preferences = ctx.turn_preferences
    state = acc.state
    last_validation = acc.last_validation
    last_runtime_preflight = acc.last_runtime_preflight
    advisor_calls_used = acc.advisor_calls_used
    completion = call_model.completion
    # The offer of the request this completion answers. It alone decides
    # which of the calls below may run.
    offer = completion.offer
    if offer is None:
        raise AuditIntegrityError("A tool batch cannot be dispatched without the offer of its provider request")
    assistant_message = completion.message
    raw_assistant_content = assistant_message.content
    assistant_tool_calls = completion.tool_batch.calls
    request_start_state = ctx.turn_evidence.effects.initial_state if ctx.turn_evidence is not None else None
    diff_baseline = request_start_state
    diff_baseline_kind: Literal["request_start", "last_validated"] = "request_start"
    diff_baseline_resolved = False
    if ctx.turn_evidence is not None and ctx.turn_evidence.diff_baseline is not None:
        diff_baseline, diff_baseline_kind = ctx.turn_evidence.diff_baseline
        diff_baseline_resolved = True
    mixed_abandonment_batch = False
    if len(assistant_tool_calls) > 1:
        for candidate_call in assistant_tool_calls:
            if candidate_call.function.name != "request_advisor_hint":
                continue
            try:
                candidate_arguments = bounded_tool_arguments(candidate_call.function.arguments, label="advisor batch admission")
            except (json.JSONDecodeError, JsonBoundaryError, TypeError, ValueError):
                continue
            if (
                type(candidate_arguments) is dict
                and "trigger" in candidate_arguments
                and candidate_arguments["trigger"] == ADVISOR_TRIGGER_CANNOT_COMPLETE
            ):
                mixed_abandonment_batch = True
                break
    if ctx.turn_evidence is not None:
        ctx.turn_evidence.invalidate_abandonment()
    # Scan the complete response metadata before progress, history, audit,
    # proposal, blob, or state effects. Internal adapters can supply an
    # already-admitted completion without passing through ProviderGateway, so
    # this common owner must cover prose, identifiers, reasoning, and mixed
    # batches all-or-nothing as well.
    scrub = require_no_credential_material_in_llm_metadata(
        content=raw_assistant_content,
        tool_calls=tuple((call.id, call.function.name) for call in assistant_tool_calls),
        reasoning_content=completion.provider_metadata.reasoning_content,
        reasoning_details=completion.provider_metadata.reasoning_details,
        thinking_blocks=completion.provider_metadata.thinking_blocks,
        model_returned=completion.provider_metadata.model_returned,
        provider_request_id=completion.provider_metadata.provider_request_id,
        finish_reason=completion.provider_metadata.finish_reason,
        provider_served=completion.provider_metadata.provider_served,
        surface="composer_tool_batch",
    )
    completion = replace(completion, provider_metadata=scrub.apply(completion.provider_metadata))
    from elspeth.web.credential_guard import credential_state_for_tool_batch

    batch_credential_state = credential_state_for_tool_batch(state, tuple(call.function.name for call in assistant_tool_calls))
    for tool_call in assistant_tool_calls:
        require_no_credential_material_in_tool_wire(
            tool_call.function.name,
            tool_call.function.arguments,
            surface="composer_tool_wire",
            credential_state=batch_credential_state,
        )
    provider_model_version = completion.provider_metadata.model_returned or ctx.provenance.model_identifier

    # A call outside the offer runs nothing, so progress reports no work for it.
    offered_calls = tuple(tool_call for tool_call in assistant_tool_calls if offer.admits(tool_call.function.name))
    if offered_calls:
        await emit_progress(progress, tool_batch_progress_event(tuple(tool_call.function.name for tool_call in offered_calls)))

    # Append the assistant message (with tool_calls metadata)
    from elspeth.web.composer.provider_thinking import attach_provider_thinking

    active = _BatchAssistant(
        position=len(llm_messages),
        message=attach_provider_thinking(
            AssistantMessage(
                content=assistant_message.content,
                tool_calls=tuple(ToolCallRecord(tc.id, tc.function.name, tc.function.arguments) for tc in assistant_tool_calls),
            ),
            completion.provider_metadata.thinking_blocks,
        ),
        transcript=ctx.turn_evidence.transcript if ctx.turn_evidence is not None else None,
    )
    llm_messages.append(active.message)

    # Execute each tool call, tracking whether this turn has
    # budgeted discovery or mutation work. Advisor-only turns are
    # intentionally neither: they spend the advisor-specific budget,
    # not the generic discovery/composition turn budgets.
    if ctx.turn_evidence is not None:
        ctx.turn_evidence.transcript.observe_messages(llm_messages)
    turn_has_mutation = False
    turn_has_discovery = False
    all_cache_hits = True
    # Step 1 — execute tool calls in async land while accumulating
    # immutable _ToolOutcome records. Step 2 (in _persist_turn_audit)
    # performs audit writes from this list; cancellation before Step 2
    # leaves the DB unchanged for the current assistant response.
    tool_outcomes: list[_ToolOutcome] = []
    plugin_crash: _PluginCrash | None = None
    database_failure: OperationalError | None = None
    advisor_failure: Exception | None = None
    credential_refusal: CredentialMaterialRefused | None = None
    advisor_compose_timeout: Literal["pre_call", "in_flight"] | None = None
    pre_state_id: str | None = current_state_id
    decoded_args_by_call_id: dict[str, TurnCallArguments] = {}
    private_authorings_by_call: dict[str, PrivateToolAuthoring] = {}
    proposals_this_turn = 0
    mutation_success_observed = False
    refused_resources: set[Resource] = set()
    promises_by_call: dict[str, frozenset[Resource]] = {}
    from elspeth.web.composer.redaction import MANIFEST, safe_arg_error_class

    approval_containment_refusal = (
        await _approval_containment_refusal(
            offered_calls,
            sessions_service=turn_sessions_service,
            session_id=turn_session_uuid,
            current_state_id=current_state_id,
        )
        if turn_sessions_service is not None
        and turn_session_uuid is not None
        and turn_preferences is not None
        and turn_preferences.trust_mode == "explicit_approve"
        else None
    )

    for call_index, tool_call in enumerate(assistant_tool_calls):
        if ctx.cancellation_requested.is_set():
            # The enclosing compose-loop critical section has observed a
            # cancellation. If no tool started, abort without publishing a
            # fabricated empty assistant turn. Otherwise return the completed
            # prefix so P4 can atomically publish its results before the
            # original cancellation resumes. Never start another tool after
            # the client has gone away.
            if not tool_outcomes:
                raise _ToolBatchCancellationRequested
            break
        tool_name = tool_call.function.name
        promises_by_call[tool_call.id] = frozenset()
        pre_version = state.version
        private_arguments_canonical = private_authority_canonical = None
        private_raw_arguments = tool_call.function.arguments
        private_authorings_by_call[tool_call.id] = PrivateToolAuthoring(tool_call.id, tool_name, None, None, private_raw_arguments)
        recorder.record_private_tool_authoring(private_authorings_by_call[tool_call.id])
        tool_offered = offer.admits(tool_name)
        if tool_offered and tool_name not in MANIFEST:
            raise AuditIntegrityError(f"Offered composer tool {tool_name!r} is missing from the redaction manifest")
        # The request's offer decides. A name outside it is refused below,
        # before its arguments are decoded (D17), and carries no wire facts.
        wire_tools = _WIRE_TOOL_DEFS[ctx.tool_contract_dialect]
        tool_was_sent = tool_offered and tool_name in wire_tools
        call_wire_facts = _CallWireFacts()
        if tool_was_sent and ctx.tool_contract_dialect is ToolContractDialect.OPENAI_STRICT:
            call_wire_facts.strict_sent = wire_tools[tool_name].strict_capable

        def _append_tool_outcome(
            *,
            response: _ToolOutcomeResponse,
            error_class: str | None,
            error_category: ToolArgumentErrorCategory | None,
            error_message: str | None,
            post_version: int,
            _tool_outcomes: list[_ToolOutcome] = tool_outcomes,
            _tool_call: _AdmittedToolCall = tool_call,
            _pre_version: int = pre_version,
            _wire: _CallWireFacts = call_wire_facts,
            _state: CompositionState = state,
        ) -> None:
            if error_class is not None or (isinstance(response, ToolResult) and not response.success):
                refused_resources.update(unavailable_resources(promises_by_call[_tool_call.id], _state))
            _tool_outcomes.append(
                _ToolOutcome(
                    call=_tool_call,
                    response=response,
                    error_class=error_class,
                    error_category=error_category,
                    error_message=error_message,
                    pre_version=_pre_version,
                    post_version=post_version,
                    strict_sent=_wire.strict_sent,
                    wire_conformant=_wire.wire_conformant,
                )
            )

        if not tool_offered:
            # Refused before decoding, schema, cache, preview or dispatch. The
            # other calls of this response keep their own rules.
            offer_refusal = offer.refusal()
            offer_payload = offer.refusal_payload()
            refused_arguments = RefusedCallArguments()
            ctx.redaction_telemetry.unknown_tool_redacted()
            decoded_args_by_call_id[tool_call.id] = refused_arguments
            active = _replace_llm_tool_call_arguments(
                llm_messages,
                active=active,
                call_index=call_index,
                tool_name=tool_name,
                tool_call_id=tool_call.id,
                arguments=refused_arguments,
                dialect=ctx.tool_contract_dialect,
            )
            audit = begin_dispatch(
                tool_call.id,
                tool_name,
                refused_arguments,
                version_before=state.version,
                actor=actor,
                strict_sent=None,
                wire_conformant=None,
            )
            recorder.record(
                finish_arg_error(
                    audit,
                    error_class=type(offer_refusal).__name__,
                    error_category=offer_refusal.category,
                    error_message=TOOL_NOT_OFFERED_ERROR,
                    error_payload=offer_payload,
                )
            )
            _append_tool_outcome(
                response=None,
                error_class=type(offer_refusal).__name__,
                error_category=offer_refusal.category,
                error_message=TOOL_NOT_OFFERED_ERROR,
                post_version=state.version,
            )
            tool_feedback_json = json.dumps(offer_payload)
            llm_messages.append(
                ToolResultMessage(
                    tool_call.id,
                    tool_feedback_json,
                    json_content_parts(tool_feedback_json),
                    ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                )
            )
            turn_has_discovery = True
            all_cache_hits = False
            continue

        if mixed_abandonment_batch:
            detail = "cannot_complete must be the only tool call in its batch; every call in this batch was refused before effects."
            category = ToolArgumentErrorCategory.MODEL_VALIDATION
            rejection = ToolArgumentError(
                argument="tool_calls",
                expected="cannot_complete as the only call in its batch",
                actual_type="mixed tool-call batch",
                code="model_validation",
                category=category,
            )
            payload = argument_refusal_body(code=rejection.code, error=detail)
            sent_fields = _undispatched_field_count(
                tool_name, tool_call.function.arguments, ctx.tool_contract_dialect if tool_was_sent else None
            )
            decoded_args_by_call_id[tool_call.id] = InvalidCallArguments(error_class=type(rejection).__name__, sent_field_count=sent_fields)
            audit = begin_dispatch(
                tool_call.id,
                tool_name,
                UndecodedCallText(tool_call.function.arguments, sent_field_count=sent_fields),
                version_before=state.version,
                actor=actor,
                strict_sent=call_wire_facts.strict_sent,
                wire_conformant=None,
            )
            recorder.record_private_tool_authoring(private_authorings_by_call[tool_call.id])
            recorder.record(
                finish_arg_error(
                    audit, error_class=type(rejection).__name__, error_category=category, error_message=detail, error_payload=payload
                )
            )
            _append_tool_outcome(
                response=None,
                error_class=type(rejection).__name__,
                error_category=category,
                error_message=detail,
                post_version=state.version,
            )
            tool_feedback_json = json.dumps(payload)
            llm_messages.append(
                ToolResultMessage(
                    tool_call.id,
                    tool_feedback_json,
                    json_content_parts(tool_feedback_json),
                    ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                )
            )
            turn_has_discovery = True
            all_cache_hits = False
            continue

        try:
            decoded_arguments = bounded_tool_arguments(tool_call.function.arguments, label=f"{tool_name} arguments")
        except (json.JSONDecodeError, JsonBoundaryError, TypeError, ValueError) as exc:
            # Track budget class even when args are unparseable.
            if is_discovery_tool(tool_name):
                turn_has_discovery = True
            else:
                turn_has_mutation = True
            # ARG_ERROR before dispatch on JSON-decode failure.
            # Open the audit envelope with the raw (pre-parse) string
            # so the trail records what the LLM tried, even when it
            # wasn't valid JSON. ``error_message`` is class-name only
            # because ``str(exc)`` for JSONDecodeError can echo column
            # offsets that reference the un-truncated raw bytes.
            received: DispatchArguments = UndecodedCallText(tool_call.function.arguments)
            replay_arguments = InvalidCallArguments(error_class=type(exc).__name__)
            # Keep the original malformed wire bytes in the audit record
            # for ordinary JSON decode failures, but send a valid JSON
            # placeholder in the next provider request. The gateway's
            # tool-call contract cannot replay malformed JSON arguments.
            active = _replace_llm_tool_call_arguments(
                llm_messages,
                active=active,
                call_index=call_index,
                tool_name=tool_call.function.name,
                tool_call_id=tool_call.id,
                arguments=replay_arguments,
                dialect=ctx.tool_contract_dialect,
            )
            if isinstance(exc, JsonBoundaryError):
                received = replay_arguments
                decoded_args_by_call_id[tool_call.id] = replay_arguments
            # No arguments were decoded, so wire_conformant stays None.
            audit = begin_dispatch(
                tool_call.id,
                tool_name,
                received,
                version_before=state.version,
                actor=actor,
                strict_sent=call_wire_facts.strict_sent,
                wire_conformant=call_wire_facts.wire_conformant,
            )
            # JsonBoundaryError is ELSPETH's own final-in-practice class (no
            # subclasses); the other three caught classes are decode failures.
            wire_category = (
                ToolArgumentErrorCategory.WIRE_JSON_BOUNDS
                if type(exc) is JsonBoundaryError
                else ToolArgumentErrorCategory.WIRE_JSON_INVALID
            )
            error_payload = argument_refusal_body(code=wire_category.value, error=f"Invalid JSON in arguments: {exc}")
            recorder.record(
                finish_arg_error(
                    audit,
                    error_class=type(exc).__name__,
                    error_category=wire_category,
                    error_message=type(exc).__name__,
                    error_payload=error_payload,
                )
            )
            _append_tool_outcome(
                response=None,
                error_class=type(exc).__name__,
                error_category=wire_category,
                error_message=type(exc).__name__,
                post_version=state.version,
            )
            anti_anchor.record_failure(tool_name, audit.retry_hash)
            tool_feedback_json = json.dumps(error_payload)
            llm_messages.append(
                ToolResultMessage(
                    tool_call.id,
                    tool_feedback_json,
                    json_content_parts(tool_feedback_json),
                    ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                )
            )
            all_cache_hits = False
            continue

        # Copy receipt semantics before envelope rejection, redaction or
        # finalizer rebinding can replace them with a display projection.
        try:
            private_arguments_canonical = canonical_json(decoded_arguments)
        except (TypeError, ValueError) as exc:
            private_arguments_canonical = canonical_json(build_canonicalization_sentinel(exc, decoded_arguments))
        private_authorings_by_call[tool_call.id] = replace(
            private_authorings_by_call[tool_call.id], arguments_canonical=private_arguments_canonical
        )
        recorder.record_private_tool_authoring(private_authorings_by_call[tool_call.id])

        # Exact-type: bounded_tool_arguments builds every object as a plain
        # dict, and its _validate_decoded_json has already held every node to exactly
        # dict/list/str/bool/int/float/None. A Mapping that is not a dict
        # cannot reach this line.
        if type(decoded_arguments) is not dict:
            if is_discovery_tool(tool_name):
                turn_has_discovery = True
            else:
                turn_has_mutation = True
            # ARG_ERROR before dispatch on non-dict arguments.
            # The LLM produced valid JSON but not a JSON object. The
            # canonicalized record wraps the (possibly scalar/list)
            # value under ``_decoded_non_object`` so the audit trail
            # captures it deterministically.
            if tool_was_sent:
                call_wire_facts.wire_conformant = False
            audit, canonicalization_failed = begin_dispatch_or_arg_error(
                tool_call.id,
                tool_name,
                NonObjectCallArguments(decoded_arguments),
                version_before=state.version,
                actor=actor,
                strict_sent=call_wire_facts.strict_sent,
                wire_conformant=call_wire_facts.wire_conformant,
            )
            error_category: ToolArgumentErrorCategory
            if canonicalization_failed is None:
                not_object = ToolArgumentError(
                    argument=f"{tool_name} arguments",
                    expected="an object conforming to the declared argument schema",
                    actual_type="invalid_schema",
                    category=ToolArgumentErrorCategory.WIRE_NOT_OBJECT,
                    code="wire_not_object",
                )
                error_payload = argument_refusal_body(
                    code=not_object.code,
                    error=f"Tool '{tool_name}' arguments must be a JSON object, got {type(decoded_arguments).__name__}.",
                )
                error_class = type(not_object).__name__
                error_category = not_object.category
                error_message = f"non-object arguments ({type(decoded_arguments).__name__})"
            else:
                error_class = type(canonicalization_failed).__name__
                error_payload = argument_refusal_body(
                    code="argument_canonicalization_failed",
                    error=f"Tool '{tool_name}' arguments are not canonical JSON ({safe_arg_error_class(error_class)}).",
                )
                error_category = ToolArgumentErrorCategory.CANONICALIZATION
                error_message = error_class
            recorder.record(
                finish_arg_error(
                    audit,
                    error_class=error_class,
                    error_category=error_category,
                    error_message=error_message,
                    error_payload=error_payload,
                )
            )
            _append_tool_outcome(
                response=None,
                error_class=error_class,
                error_category=error_category,
                error_message=error_message,
                post_version=state.version,
            )
            anti_anchor.record_failure(tool_name, audit.retry_hash)
            tool_feedback_json = json.dumps(error_payload)
            llm_messages.append(
                ToolResultMessage(
                    tool_call.id,
                    tool_feedback_json,
                    json_content_parts(tool_feedback_json),
                    ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                )
            )
            all_cache_hits = False
            continue

        if tool_was_sent:
            # Decode the provider arguments against the W that was sent:
            # classify wire conformance, unwrap the set_pipeline envelope, and
            # on openai_strict strip ``null`` at promoted positions. A
            # malformed envelope or no-argument marker rejects before S.
            try:
                decoded = decode_wire_arguments(tool_name, ctx.tool_contract_dialect, decoded_arguments)
            except ToolArgumentError as envelope_rejection:
                call_wire_facts.wire_conformant = False
                if is_discovery_tool(tool_name):
                    turn_has_discovery = True
                else:
                    turn_has_mutation = True
                refused_envelope = InvalidCallArguments(
                    error_class=type(envelope_rejection).__name__, sent_field_count=len(decoded_arguments)
                )
                decoded_args_by_call_id[tool_call.id] = refused_envelope
                active = _replace_llm_tool_call_arguments(
                    llm_messages,
                    active=active,
                    call_index=call_index,
                    tool_name=tool_call.function.name,
                    tool_call_id=tool_call.id,
                    arguments=refused_envelope,
                    dialect=ctx.tool_contract_dialect,
                )
                audit = begin_dispatch(
                    tool_call.id,
                    tool_name,
                    refused_envelope,
                    version_before=state.version,
                    actor=actor,
                    strict_sent=call_wire_facts.strict_sent,
                    wire_conformant=call_wire_facts.wire_conformant,
                )
                error_payload = _arg_error_payload(envelope_rejection, tool_name, wire_tool=wire_tools[tool_name])
                envelope_error = error_payload["error"]
                recorder.record(
                    finish_arg_error(
                        audit,
                        error_class=type(envelope_rejection).__name__,
                        error_category=envelope_rejection.category,
                        error_message=envelope_error,
                        error_payload=error_payload,
                    )
                )
                _append_tool_outcome(
                    response=None,
                    error_class=type(envelope_rejection).__name__,
                    error_category=envelope_rejection.category,
                    error_message=envelope_error,
                    post_version=state.version,
                )
                anti_anchor.record_failure(tool_name, audit.retry_hash)
                tool_feedback_json = json.dumps(error_payload)
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                    )
                )
                all_cache_hits = False
                continue
            # From here on ``arguments`` is the decoded (semantic) form: S is
            # the contract every later gate, handler and validator reads.
            arguments = cast(dict[str, Any], deep_thaw(decoded.semantic))
            call_wire_facts.wire_conformant = decoded.wire_conformant
        else:
            arguments = cast(dict[str, Any], decoded_arguments)
        active = active.edit_call(llm_messages, call_index=call_index, tool_name=tool_call.function.name, tool_call_id=tool_call.id)
        try:
            private_arguments_canonical = canonical_json(arguments)
            if tool_name == "set_pipeline":
                private_authority_canonical = composer_authority_canonical_json(arguments)
        except (TypeError, ValueError) as exc:
            private_arguments_canonical = canonical_json(build_canonicalization_sentinel(exc, arguments))
            private_authority_canonical = None
        private_authorings_by_call[tool_call.id] = replace(
            private_authorings_by_call[tool_call.id],
            arguments_canonical=private_arguments_canonical,
            authority_arguments_canonical=private_authority_canonical,
        )
        recorder.record_private_tool_authoring(private_authorings_by_call[tool_call.id])
        audit_arguments = CustodySafeArguments.of_call(tool_name, arguments)
        decoded_args_by_call_id[tool_call.id] = audit_arguments
        promises_by_call[tool_call.id] = promised_resources(tool_name, arguments)

        # Open the audit envelope ONCE per dispatch — the cache,
        # schema, ToolArgumentError, plugin-crash, and
        # success branches below all read from this envelope so
        # ``started_at``/``arguments_canonical``/``version_before``
        # are consistent regardless of which branch fires.
        audit, canonicalization_failed = begin_dispatch_or_arg_error(
            tool_call.id,
            tool_name,
            audit_arguments,
            version_before=state.version,
            actor=actor,
            strict_sent=call_wire_facts.strict_sent,
            wire_conformant=call_wire_facts.wire_conformant,
        )
        if tool_name == "set_pipeline":
            active = _replace_llm_tool_call_arguments(
                llm_messages,
                active=active,
                call_index=call_index,
                tool_name=tool_call.function.name,
                tool_call_id=tool_call.id,
                arguments=audit_arguments,
                dialect=ctx.tool_contract_dialect,
            )
        if canonicalization_failed is not None:
            if is_discovery_tool(tool_name):
                turn_has_discovery = True
            else:
                turn_has_mutation = True
            error_class = type(canonicalization_failed).__name__
            error_payload = argument_refusal_body(
                code="argument_canonicalization_failed",
                error=f"Tool '{tool_name}' arguments are not canonical JSON ({safe_arg_error_class(error_class)}).",
            )
            recorder.record(
                finish_arg_error(
                    audit,
                    error_class=error_class,
                    error_category=ToolArgumentErrorCategory.CANONICALIZATION,
                    error_message=error_class,
                    error_payload=error_payload,
                )
            )
            _append_tool_outcome(
                response=None,
                error_class=error_class,
                error_category=ToolArgumentErrorCategory.CANONICALIZATION,
                error_message=error_class,
                post_version=state.version,
            )
            anti_anchor.record_failure(tool_name, audit.retry_hash)
            tool_feedback_json = json.dumps(error_payload)
            llm_messages.append(
                ToolResultMessage(
                    tool_call.id,
                    tool_feedback_json,
                    json_content_parts(tool_feedback_json),
                    ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                )
            )
            all_cache_hits = False
            continue

        # Explicit approval keeps at most one composition proposal outstanding
        # (see ``_approval_containment_refusal``); the refusal is non-``None``
        # only in that mode. Otherwise: a refused producer cannot supply a new
        # prerequisite to another call authored in this same response.
        # Existing saved resources remain usable.
        containment = approval_containment_refusal if _stages_composition_proposal(tool_name) else None
        reject = _candidate_rejection_result if tool_name == "set_pipeline" else _saved_graph_rejection_result
        blocked: ToolResult | None = None
        if tool_name == "inspect_prompt_targets" and (
            mutation_success_observed
            or any(
                isinstance(outcome.response, ToolResult) and outcome.response.success and is_mutation_tool(outcome.call.function.name)
                for outcome in tool_outcomes
            )
        ):
            blocked = reject(
                state,
                "A mutation has applied in this tool batch. Inspect prompt targets in the next tool batch after the checkpoint.",
                error_code="inspect_after_uncheckpointed_mutation",
                rejected_component=None,
            )
        elif containment is not None and containment[0] == "batch":
            blocked = reject(state, containment[1], error_code="approval_batch_not_atomic", rejected_component=None)
        elif containment is not None:
            blocked = reject(state, containment[1], error_code="approval_proposal_pending", rejected_component=None)
        elif tool_name in ("remove_node", "remove_output", "clear_source") and any(
            kind in ("node", "source", "output") for kind, _ in refused_resources
        ):
            blocked = reject(
                state,
                "An earlier call in this batch failed to add a part. Nothing was removed. "
                "If this removal is independent, send it alone in the next batch. "
                "Otherwise add the replacement successfully before removing the original.",
                error_code="batch_dependency_refused",
                rejected_component=None,
            )
        elif is_mutation_tool(tool_name) and has_unavailable_prerequisite(tool_name, arguments, refused_resources, state):
            blocked = reject(
                state,
                "This mutation depends on a new resource or connection from an earlier refused call in this batch. "
                "Nothing from this call was applied. Inspect the saved pipeline and repair the refused prerequisite "
                "in a new turn before retrying this dependent change.",
                error_code="batch_dependency_refused",
                rejected_component=None,
            )
        if blocked is not None:
            blocked = finalize_tool_result(
                blocked,
                prior_state=state,
                tool_name=tool_name,
                catalog=ctx.policy_catalog,
                context=ToolContext(catalog=ctx.policy_catalog, plugin_snapshot=ctx.plugin_snapshot),
                prior_validation=last_validation or ctx.policy_catalog.validate_composition_state(state).validation,
            )
            recorder.record(
                finish_success(audit, result_payload=blocked.to_dict(), version_after=state.version, refused_before_admission=True)
            )
            _append_tool_outcome(response=blocked, error_class=None, error_category=None, error_message=None, post_version=state.version)
            anti_anchor.record_failure(tool_name, audit.retry_hash)
            tool_feedback_json = _serialize_tool_result(blocked)
            llm_messages.append(
                ToolResultMessage(
                    tool_call.id,
                    tool_feedback_json,
                    json_content_parts(tool_feedback_json),
                    ToolResultOrigin(tool_name, ToolResultVariant.COMPLETED),
                )
            )
            await emit_progress(progress, tool_completed_progress_event(tool_name, False))
            turn_has_mutation = True
            all_cache_hits = False
            continue

        # Admit the decoded object before cache lookup, preview or staging.
        # Unknown names still take the ordinary unavailable-tool path.
        if tool_was_sent:
            try:
                require_schema_valid_arguments(tool_name, arguments)
            except ToolArgumentError as schema_rejection:
                schema_payload = _arg_error_payload(schema_rejection, tool_name)
                recorder.record(
                    finish_arg_error(
                        audit,
                        error_class=type(schema_rejection).__name__,
                        error_category=schema_rejection.category,
                        error_message=schema_rejection.safe_message,
                        error_payload=schema_payload,
                    )
                )
                _append_tool_outcome(
                    response=None,
                    error_class=type(schema_rejection).__name__,
                    error_category=schema_rejection.category,
                    error_message=schema_rejection.safe_message,
                    post_version=state.version,
                )
                anti_anchor.record_failure(tool_name, audit.retry_hash, category=schema_rejection.category)
                tool_feedback_json = json.dumps(schema_payload)
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                    )
                )
                all_cache_hits = False
                if is_discovery_tool(tool_name) or tool_name == "request_advisor_hint":
                    turn_has_discovery = True
                else:
                    turn_has_mutation = True
                continue

        capture = AdmissionCapture.for_call(
            tool_name,
            state,
            session_scope=ctx.session_scope,
            plugin_snapshot=ctx.plugin_snapshot,
            settings_hash=(
                ctx.preflight.key(state, session_scope=ctx.session_scope, plugin_snapshot=ctx.plugin_snapshot).settings_hash
                if tool_name == "preview_pipeline"
                else None
            ),
        )
        audit = replace(audit, admission=capture)
        prepared_discovery: PreparedDiscovery | None = None
        preproposal_exception: BaseException | None = None
        cache_key: str | None = None
        if is_cacheable_discovery_tool(tool_name):
            try:
                prepared_discovery = await _await_started_tool_stage(
                    run_sync_in_worker(
                        prepare_cacheable_discovery, tool_name, ReceivedToolArguments(arguments), state, ctx.policy_catalog, capture
                    ),
                    audit=audit,
                    recorder=recorder,
                )
            except Exception as exc:
                # Reach the same audited error path as an uncached dispatch.
                preproposal_exception = exc
            if capture.operation is not None and prepared_discovery is not None:
                cache_key = _make_cache_key(capture.operation, offer.name_set)
            if cache_key is not None and cache_key in discovery_cache:
                # Cache hit — return cached result, no budget charge.
                # Audit-recorded with cache_hit=True so the trail
                # captures every LLM decision-point, even those
                # served from cache without re-running the handler.
                await _await_started_tool_stage(
                    emit_progress(
                        progress,
                        ComposerProgressEvent(
                            phase="using_tools",
                            headline="I'm reusing recently checked tool information.",
                            evidence=("The same discovery request was already answered for this compose step.",),
                            likely_next="ELSPETH will continue from the cached tool result.",
                        ),
                    ),
                    audit=audit,
                    recorder=recorder,
                )
                try:
                    cached_admitted = (
                        admitted_result_from_cached_discovery_payload(tool_name, state, discovery_cache[cache_key])
                        if response_contract_for(tool_name) is not None
                        else None
                    )
                    cached_result = (
                        cached_admitted.result
                        if cached_admitted is not None
                        else _result_from_cached_discovery_payload(state, discovery_cache[cache_key])
                    )
                    cached_result = normalize_tool_result_validation(cached_result, ctx.policy_catalog)
                    if cached_admitted is not None:
                        cached_admitted = AdmittedDiscoveryResult(cached_result, cached_admitted.response, cached_admitted.contract)
                    cached_outcome = cached_admitted.to_tool_result() if cached_admitted is not None else cached_result
                    cached_json = (
                        serialize_admitted_discovery_result(cached_admitted)
                        if cached_admitted is not None
                        else _serialize_tool_result(cached_result)
                    )
                    cached_payload = (cached_admitted if cached_admitted is not None else cached_result).to_dict()
                except Exception as cache_exc:
                    recorder.record(finish_plugin_crash(audit, exc=cache_exc))
                    raise
                recorder.record(
                    finish_success(
                        audit,
                        result_payload=cached_payload,
                        version_after=state.version,
                        cache_hit=True,
                    )
                )
                _append_tool_outcome(
                    response=cached_outcome,
                    error_class=None,
                    error_category=None,
                    error_message=None,
                    post_version=state.version,
                )
                # Cache hits are exclusively for discovery tools
                # (`is_cacheable_discovery_tool` gates above). A
                # discovery success is an *observation* — the model
                # gained schema knowledge but did not change state.
                # The §7.7 anchor is broken only by mutation
                # progress, so tracker stays untouched here.
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        cached_json,
                        tool_result_content_parts(cached_admitted if cached_admitted is not None else cached_result, cached_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.COMPLETED),
                    )
                )
                continue

        all_cache_hits = False

        unapplied_admission: _UnappliedAdmission | None = None
        candidate_prior_validation: ValidationSummary | None = None
        candidate_context: ToolContext | None = None
        candidate: SetPipelineCandidate | None = None
        pipeline_custody_result: Literal["not_required", "ready"] = "not_required"
        preallocated_proposal_id: UUID | None = None
        reviewed_arguments: ReviewedPipelineArguments | None = None
        explicit_approval_required = (
            turn_sessions_service is not None
            and turn_session_uuid is not None
            and turn_preferences is not None
            and turn_preferences.trust_mode == "explicit_approve"
            and is_proposal_eligible_tool(tool_name)
        )

        # The freeform compose loop is a second authoring surface beside the
        # shared planner. Its atomic set_pipeline call is the equivalent
        # terminal candidate seam: validate the provider draft first, then
        # refuse new required-control gaps before custody or auto-commit.
        # Review canonicalization keeps the admitted graph structure intact.
        if tool_name == "set_pipeline" and not explicit_approval_required:
            try:
                candidate_prior_validation = (
                    last_validation if last_validation is not None else ctx.policy_catalog.validate_composition_state(state).validation
                )
                candidate_context = ToolContext(
                    catalog=ctx.policy_catalog,
                    plugin_snapshot=ctx.plugin_snapshot,
                    data_dir=ctx.custody.data_dir,
                    require_data_dir_for_paths=True,
                    require_explicit_file_sink_policy=True,
                    session_engine=ctx.custody.session_engine,
                    session_id=session_id,
                    session_operation_context=ctx.session_operation_context,
                    session_operation_authority=ctx.session_operation_authority,
                    secret_service=ctx.custody.secret_service,
                    secret_wiring_policy=ctx.custody.secret_wiring_policy,
                    user_id=user_id,
                    baseline=request_start_state,
                    baseline_kind="request_start",
                    current_validation=candidate_prior_validation,
                    max_blob_storage_per_session_bytes=ctx.custody.max_blob_storage_per_session_bytes,
                    user_message_id=user_message_id,
                    user_message_content=user_message_content,
                    composer_model_identifier=ctx.provenance.model_identifier,
                    composer_model_version=provider_model_version,
                    composer_provider=ctx.provenance.provider or "unknown",
                    composer_skill_hash=ctx.provenance.skill_hash,
                    tool_arguments_hash=audit.binding_arguments_hash,
                )
                finalization = await _finalize_complete_set_pipeline_candidate(
                    ReceivedToolArguments(arguments),
                    state,
                    candidate_context,
                    plugin_snapshot=ctx.plugin_snapshot,
                    policy_catalog=ctx.policy_catalog,
                    admission=capture,
                    edit_limits=ctx.edit_limits,
                )
                candidate_context = finalization.context
                candidate = finalization.candidate
                if finalization.coverage_refused or (ctx.edit_limits and ctx.edit_limits.refusal):
                    unapplied_admission = _unapplied_admission(
                        finalize_tool_result(
                            candidate.result,
                            prior_state=state,
                            tool_name=tool_name,
                            catalog=ctx.policy_catalog,
                            context=candidate_context,
                            prior_validation=candidate_prior_validation,
                        ),
                        "refused",
                        state=state,
                        validation=candidate_prior_validation,
                        runtime_preflight=last_runtime_preflight,
                    )
                if finalization.reviewed is not None:
                    reviewed_arguments = finalization.reviewed
                    arguments = reviewed_arguments.to_wire()
                    audit_arguments = CustodySafeArguments.of_call(tool_name, arguments)
                    audit = rebind_dispatch_arguments(audit, audit_arguments)
                    decoded_args_by_call_id[tool_call.id] = audit_arguments
                    transcript_arguments: TranscriptArguments = (
                        RedactedToolArguments.of_call(tool_name, arguments, telemetry=ctx.redaction_telemetry)
                        if candidate.prepared_inline_blob is not None or candidate.prepared_prompt_blobs
                        else audit_arguments
                    )
                    active = _replace_llm_tool_call_arguments(
                        llm_messages,
                        active=active,
                        call_index=call_index,
                        tool_name=tool_call.function.name,
                        tool_call_id=tool_call.id,
                        arguments=transcript_arguments,
                        dialect=ctx.tool_contract_dialect,
                    )
                if (
                    candidate.acceptable
                    and candidate.prepared_inline_blob is None
                    and not candidate.prepared_prompt_blobs
                    and composition_content_hash(candidate.result.updated_state) == composition_content_hash(state)
                ):
                    finalized_candidate_result = finalize_tool_result(
                        candidate.result,
                        prior_state=state,
                        tool_name=tool_name,
                        catalog=ctx.policy_catalog,
                        context=candidate_context,
                        prior_validation=candidate_prior_validation,
                    )
                    if composition_content_hash(finalized_candidate_result.updated_state) == composition_content_hash(state):
                        unapplied_admission = _unapplied_admission(
                            finalized_candidate_result,
                            "no_change",
                            state=state,
                            validation=candidate_prior_validation,
                            runtime_preflight=last_runtime_preflight,
                        )
            except BaseException as exc:
                # Re-raise exactly once from inside dispatch_with_audit so the
                # established ARG_ERROR / PLUGIN_CRASH authority records the
                # failure without any proposal, blob, or state publication.
                preproposal_exception = exc

        if explicit_approval_required:
            assert turn_sessions_service is not None
            assert turn_session_uuid is not None

            # The LLM may produce arguments that fail the redaction
            # MANIFEST's argument_model — most commonly a misplaced
            # field like ``nodes[*].schema`` belonging at
            # ``nodes[*].options.schema``. The runtime validator
            # would reject these the same way. On redaction
            # ValidationError we fall through to normal dispatch:
            # execute_tool emits a clean ToolArgumentError, the
            # existing post-dispatch arg-error handling records
            # the failure for audit (with the
            # ``_redaction_status: invalid_tool_arguments`` marker),
            # and the compose loop continues so the model can
            # self-correct. The previous behaviour — letting the
            # ValidationError propagate — crashed the compose
            # request with HTTP 500 (session 100dc5cb… 2026-05-14:
            # frontend rendered a generic ApiError as a bare
            # "retry" button with no diagnostic).
            redacted_arguments: RedactedToolArguments | None
            try:
                redacted_arguments = RedactedToolArguments.of_call(
                    tool_name,
                    arguments,
                    telemetry=ctx.redaction_telemetry,
                )
            except PydanticValidationError:
                redacted_arguments = None

            if redacted_arguments is not None and tool_name == "set_pipeline":
                if preproposal_exception is not None:
                    redacted_arguments = None
                else:
                    try:
                        candidate_prior_validation = (
                            last_validation
                            if last_validation is not None
                            else ctx.policy_catalog.validate_composition_state(state).validation
                        )
                        candidate_context = ToolContext(
                            catalog=ctx.policy_catalog,
                            plugin_snapshot=ctx.plugin_snapshot,
                            data_dir=ctx.custody.data_dir,
                            require_data_dir_for_paths=True,
                            require_explicit_file_sink_policy=True,
                            session_engine=ctx.custody.session_engine,
                            session_id=session_id,
                            session_operation_context=ctx.session_operation_context,
                            session_operation_authority=ctx.session_operation_authority,
                            secret_service=ctx.custody.secret_service,
                            secret_wiring_policy=ctx.custody.secret_wiring_policy,
                            user_id=user_id,
                            baseline=request_start_state,
                            baseline_kind="request_start",
                            current_validation=candidate_prior_validation,
                            max_blob_storage_per_session_bytes=ctx.custody.max_blob_storage_per_session_bytes,
                            user_message_id=user_message_id,
                            user_message_content=user_message_content,
                            composer_model_identifier=ctx.provenance.model_identifier,
                            composer_model_version=provider_model_version,
                            composer_provider=ctx.provenance.provider or "unknown",
                            composer_skill_hash=ctx.provenance.skill_hash,
                            tool_arguments_hash=audit.binding_arguments_hash,
                        )
                        finalization = await _finalize_complete_set_pipeline_candidate(
                            ReceivedToolArguments(arguments),
                            state,
                            candidate_context,
                            plugin_snapshot=ctx.plugin_snapshot,
                            policy_catalog=ctx.policy_catalog,
                            admission=capture,
                            edit_limits=ctx.edit_limits,
                        )
                        candidate_context = finalization.context
                        candidate = finalization.candidate
                        if finalization.reviewed is not None:
                            reviewed_arguments = finalization.reviewed
                            arguments = reviewed_arguments.to_wire()
                            audit_arguments = CustodySafeArguments.of_call(tool_name, arguments)
                            audit = rebind_dispatch_arguments(audit, audit_arguments)
                            decoded_args_by_call_id[tool_call.id] = audit_arguments
                            redacted_arguments = RedactedToolArguments.of_call(
                                tool_name,
                                arguments,
                                telemetry=ctx.redaction_telemetry,
                            )
                            active = _replace_llm_tool_call_arguments(
                                llm_messages,
                                active=active,
                                call_index=call_index,
                                tool_name=tool_call.function.name,
                                tool_call_id=tool_call.id,
                                arguments=redacted_arguments
                                if candidate.prepared_inline_blob is not None or candidate.prepared_prompt_blobs
                                else audit_arguments,
                                dialect=ctx.tool_contract_dialect,
                            )
                        candidate_result = candidate.result
                        if candidate.acceptable:
                            review_error = server_staged_review_preservation_error(state, candidate_result.updated_state)
                            if review_error is not None:
                                candidate_result = _candidate_rejection_result(
                                    state,
                                    review_error,
                                    error_code="server_owned_review_protected",
                                    rejected_component="pipeline",
                                )
                        finalized_candidate_result = finalize_tool_result(
                            candidate_result,
                            prior_state=state,
                            tool_name=tool_name,
                            catalog=ctx.policy_catalog,
                            context=candidate_context,
                            prior_validation=candidate_prior_validation,
                        )
                        proposal_acceptable = candidate.acceptable and candidate_result.success
                        if (
                            proposal_acceptable
                            and candidate.prepared_inline_blob is None
                            and not candidate.prepared_prompt_blobs
                            and composition_content_hash(finalized_candidate_result.updated_state) == composition_content_hash(state)
                        ):
                            unapplied_admission = _unapplied_admission(
                                finalized_candidate_result,
                                "no_change",
                                state=state,
                                validation=candidate_prior_validation,
                                runtime_preflight=last_runtime_preflight,
                            )
                            redacted_arguments = None
                        if proposal_acceptable and (candidate.prepared_inline_blob is not None or candidate.prepared_prompt_blobs):
                            if proposals_this_turn >= _MAX_PENDING_PROPOSALS_PER_TURN:
                                raise _pending_proposal_cap_error(
                                    proposals_this_turn + 1,
                                    ctx=ctx,
                                    state=state,
                                    invocation_start=batch_invocation_start,
                                )
                            if session_id is None or ctx.custody.session_engine is None:
                                raise AuditIntegrityError("Inline proposal custody requires session context")
                            custody = prepare_pipeline_custody(
                                ReceivedToolArguments(arguments) if reviewed_arguments is None else reviewed_arguments,
                                candidate.prepared_inline_blob,
                                session_id=session_id,
                                max_storage_per_session=ctx.custody.max_blob_storage_per_session_bytes,
                                prompt_blobs=candidate.prepared_prompt_blobs,
                            )

                            # From this point forward every authority-bearing
                            # and externally visible copy uses source.blob_id.
                            # This draft is stored for approval, never dispatched here.
                            arguments = custody.arguments.to_wire()
                            reviewed_arguments = None
                            # Only the generic JSON binding remains to be computed.
                            # Custody already bound the ordered authority projection.
                            arguments_canonical, arguments_hash = canonical_json_and_hash(arguments)
                            audit = replace(
                                audit,
                                arguments_canonical=arguments_canonical,
                                arguments_hash=arguments_hash,
                                authority_arguments_canonical=custody.authority_arguments_canonical,
                                authority_arguments_hash=custody.arguments_digest.value,
                            )
                            decoded_args_by_call_id[tool_call.id] = custody.arguments
                            # Authority retains the exact review draft. Only its
                            # redacted projection belongs in provider history.
                            redacted_arguments = RedactedToolArguments.of_call(
                                tool_name,
                                arguments,
                                telemetry=ctx.redaction_telemetry,
                            )
                            active = _replace_llm_tool_call_arguments(
                                llm_messages,
                                active=active,
                                call_index=call_index,
                                tool_name=tool_call.function.name,
                                tool_call_id=tool_call.id,
                                arguments=redacted_arguments,
                                dialect=ctx.tool_contract_dialect,
                            )
                            safe_candidate_context = replace(
                                candidate_context,
                                tool_arguments_hash=audit.binding_arguments_hash,
                            )
                            preallocated_proposal_id = uuid4()
                            approval_custody_origin = _bind_composer_effect(
                                session_id=session_id,
                                session_operation_context=ctx.session_operation_context,
                                provider_attempt_id=ctx.turn_evidence.current_call_id("primary") if ctx.turn_evidence is not None else None,
                                user_message_id=user_message_id,
                                tool_call_id=tool_call.id,
                                tool_name=tool_name,
                                admission=capture,
                                proposal_locator=preallocated_proposal_id,
                            )
                            quota_refusal = await _try_finalize_proposal_custody(
                                custody,
                                engine=ctx.custody.session_engine,
                                data_dir=ctx.custody.data_dir,
                                max_storage_per_session=ctx.custody.max_blob_storage_per_session_bytes,
                                origin=approval_custody_origin,
                                session_operation_context=ctx.session_operation_context,
                                session_operation_authority=ctx.session_operation_authority,
                            )
                            if quota_refusal is not None:
                                proposal_acceptable = False
                                finalized_candidate_result = finalize_tool_result(
                                    _candidate_rejection_result(
                                        state,
                                        quota_refusal,
                                        error_code="blob_quota_exceeded",
                                        rejected_component="source",
                                    ),
                                    tool_name=tool_name,
                                    catalog=ctx.policy_catalog,
                                    context=safe_candidate_context,
                                    prior_validation=candidate_prior_validation,
                                    prior_state=state,
                                )
                            else:
                                pipeline_custody_result = "ready"
                                candidate = await run_sync_in_worker(
                                    build_set_pipeline_candidate,
                                    arguments,
                                    state,
                                    safe_candidate_context,
                                )
                                if candidate.prepared_inline_blob is not None or candidate.prepared_prompt_blobs:
                                    raise AuditIntegrityError("Custody-safe proposal retains prepared inline files")
                                finalized_candidate_result = finalize_tool_result(
                                    candidate.result,
                                    prior_state=state,
                                    tool_name=tool_name,
                                    catalog=ctx.policy_catalog,
                                    context=safe_candidate_context,
                                    prior_validation=candidate_prior_validation,
                                )
                                proposal_acceptable = candidate.acceptable

                    except ComposerConvergenceError:
                        raise
                    except BaseException as exc:
                        # Candidate finalization is one-time pre-proposal work.
                        # Re-raise it inside dispatch_with_audit below without
                        # rerunning the operation.
                        preproposal_exception = exc
                        redacted_arguments = None
                    else:
                        if not proposal_acceptable:
                            # ToolResult.data is deep-frozen by __post_init__, so
                            # the membership test must accept a mappingproxy. See
                            # _prevalidation_feedback_seed for the full contract.
                            feedback_data = dict(_prevalidation_feedback_seed(finalized_candidate_result.data))
                            feedback_data.update(
                                _PrevalidationRejectedStatus(
                                    status="PREVALIDATION_REJECTED",
                                    applied=False,
                                    candidate_version=finalized_candidate_result.updated_state.version,
                                    message=(
                                        "The candidate pipeline failed prevalidation, was not applied, and was not "
                                        "submitted for approval. Repair the reported validation errors and retry."
                                    ),
                                )
                            )
                            # ``updated_state=state``: nothing was applied, so the
                            # envelope's ``version`` — which the skill teaches as
                            # "the state version after the call" — must be the
                            # unapplied one. Keeping the candidate's state made the
                            # wire say the mutation landed while the audit
                            # (``_version_after``), the loop (which refuses the
                            # candidate state) and ``_append_tool_outcome`` all
                            # recorded that it had not (systems seat SYS-R3-3).
                            # Contained to this result: it reaches only
                            # ``_do_dispatch`` -> ``dispatch_with_audit`` ->
                            # ``_serialize_tool_result`` / ``_append_tool_outcome``,
                            # and ``pipeline_commit`` builds its own candidate from
                            # the proposal rather than reading this one.
                            #
                            # ``prior_validation=None`` and ``affected_nodes=()``
                            # for the same reason: both describe CHANGES, and
                            # nothing changed. ``to_dict`` emits
                            # ``validation_delta`` only when ``prior_validation``
                            # is set, and the delta it emitted was measurably
                            # false — on a real compose loop it reported
                            # ``resolved_errors`` naming the two errors the
                            # unapplied state still had, next to a ``version``
                            # saying nothing was applied, while the skill tells
                            # the model to act on the delta and never re-read
                            # state to check it (LLM seat LLM-R3B-1). The
                            # candidate's own ``affected_nodes`` said the same
                            # thing in the other direction: components touched by
                            # a state that was discarded. ``validation`` stays the
                            # candidate's — it is the rejection the model repairs
                            # from, and the skill says whose it is. This is now
                            # the APPROVAL_REQUIRED envelope's shape on the same
                            # path: unapplied state, empty affected_nodes, no
                            # delta.
                            unapplied_admission = _unapplied_admission(
                                replace(finalized_candidate_result, data=feedback_data),
                                "refused",
                                state=state,
                                validation=candidate_prior_validation,
                                runtime_preflight=last_runtime_preflight,
                            )
                            # Route the rejected result through canonical
                            # dispatch/outcome without proposal publication.
                            redacted_arguments = None

            proposal_redacted_arguments = redacted_arguments
            if redacted_arguments is not None and tool_name in {"update_blob", "delete_blob"}:
                try:
                    blob_admission = await run_sync_in_worker(
                        admit_blob_mutation,
                        tool_name,
                        ReceivedToolArguments(arguments),
                        state,
                        ToolContext(
                            catalog=ctx.policy_catalog,
                            plugin_snapshot=ctx.plugin_snapshot,
                            data_dir=ctx.custody.data_dir,
                            require_data_dir_for_paths=True,
                            require_explicit_file_sink_policy=True,
                            session_engine=ctx.custody.session_engine,
                            session_id=session_id,
                            session_operation_context=ctx.session_operation_context,
                            session_operation_authority=ctx.session_operation_authority,
                            max_blob_storage_per_session_bytes=ctx.custody.max_blob_storage_per_session_bytes,
                            user_message_id=user_message_id,
                            user_message_content=user_message_content,
                            composer_model_identifier=ctx.provenance.model_identifier,
                            composer_model_version=provider_model_version,
                            composer_provider=ctx.provenance.provider or "unknown",
                            composer_skill_hash=ctx.provenance.skill_hash,
                            tool_arguments_hash=audit.binding_arguments_hash,
                        ),
                        admission=capture,
                    )
                    if blob_admission is not None:
                        unapplied_admission = _unapplied_admission(
                            blob_admission,
                            "refused",
                            state=state,
                            validation=last_validation
                            if last_validation is not None
                            else ctx.policy_catalog.validate_composition_state(state).validation,
                            runtime_preflight=last_runtime_preflight,
                        )
                        proposal_redacted_arguments = None
                except BaseException as exc:
                    preproposal_exception = exc
                    proposal_redacted_arguments = None
            approval_notes: tuple[str, ...] = ()
            proposed_state: CompositionState | None = (
                finalized_candidate_result.updated_state if tool_name == "set_pipeline" and redacted_arguments is not None else None
            )
            preview_incremental = False
            if redacted_arguments is not None and tool_name != "set_pipeline":
                try:
                    preview_incremental = (
                        EffectDomain.BLOB_STORE not in resolve_tool_effects(tool_name, ReceivedToolArguments(arguments)).domains
                    )
                except ToolArgumentError as exc:
                    preproposal_exception = exc
                    proposal_redacted_arguments = None
            if preview_incremental:
                try:
                    preview_result = await run_sync_in_worker(
                        execute_tool,
                        tool_name,
                        ReceivedToolArguments(arguments),
                        state,
                        ctx.policy_catalog,
                        plugin_snapshot=ctx.plugin_snapshot,
                        admission=capture,
                        baseline=request_start_state,
                        baseline_kind="request_start",
                        data_dir=ctx.custody.data_dir,
                        session_engine=ctx.custody.session_engine,
                        session_id=session_id,
                        current_state_id=current_state_id,
                        session_operation_context=ctx.session_operation_context,
                        session_operation_authority=ctx.session_operation_authority,
                        secret_service=ctx.custody.secret_service,
                        secret_wiring_policy=ctx.custody.secret_wiring_policy,
                        user_id=user_id,
                        prior_validation=last_validation,
                        runtime_preflight=None,
                        max_blob_storage_per_session_bytes=ctx.custody.max_blob_storage_per_session_bytes,
                        user_message_id=user_message_id,
                        user_message_content=user_message_content,
                        composer_model_identifier=ctx.provenance.model_identifier,
                        composer_model_version=provider_model_version,
                        composer_provider=ctx.provenance.provider or "unknown",
                        composer_skill_hash=ctx.provenance.skill_hash,
                        tool_arguments_hash=audit.binding_arguments_hash,
                        effect_origin=None,
                        validate_arguments=True,
                        require_data_dir_for_paths=True,
                        require_explicit_file_sink_policy=True,
                        raise_schema_argument_errors=True,
                    )
                    preview_result = await _finalize_completed_incremental_mutation(
                        preview_result,
                        state,
                        edit_limits=ctx.edit_limits,
                        plugin_snapshot=ctx.plugin_snapshot,
                        policy_catalog=ctx.policy_catalog,
                    )
                    # A proposal must stand alone against the committed base.
                    # Unlike an in-loop edit, it cannot rely on a later batch.
                    if preview_result.success and preview_result.updated_state.version > state.version:
                        qualification = await run_sync_in_worker(qualify_editable_checkpoint, preview_result.updated_state)
                        if not qualification.eligible:
                            preview_result = _saved_graph_rejection_result(
                                state,
                                "This change would leave the graph uneditable ("
                                + ", ".join(qualification.reason_codes)
                                + "). Correct the change before proposing it. For an unresolved edge, "
                                "use existing endpoints or propose the complete graph with set_pipeline.",
                                error_code="checkpoint_ineligible",
                                rejected_component=None,
                            )
                    if not preview_result.success or composition_content_hash(preview_result.updated_state) == composition_content_hash(
                        state
                    ):
                        unapplied_admission = _unapplied_admission(
                            preview_result,
                            "no_change" if preview_result.success else "refused",
                            state=state,
                            validation=(
                                last_validation
                                if last_validation is not None
                                else ctx.policy_catalog.validate_composition_state(state).validation
                            ),
                            runtime_preflight=last_runtime_preflight,
                        )
                        proposal_redacted_arguments = None
                    approval_notes = preview_result.approval_notes
                    proposed_state = preview_result.updated_state
                except BaseException as exc:
                    preproposal_exception = exc
                    proposal_redacted_arguments = None

            if proposal_redacted_arguments is not None:
                if proposals_this_turn >= _MAX_PENDING_PROPOSALS_PER_TURN:
                    raise _pending_proposal_cap_error(
                        proposals_this_turn + 1,
                        ctx=ctx,
                        state=state,
                        invocation_start=batch_invocation_start,
                    )
                proposal_summary = build_tool_proposal_summary(
                    tool_name=tool_name,
                    arguments=ReceivedToolArguments(arguments),
                    redacted_arguments=proposal_redacted_arguments,
                ).with_notes(approval_notes)
                if proposed_state is not None:
                    proposal_summary = proposal_summary.with_changes(tool_name, state, proposed_state)
                try:
                    if tool_name == "set_pipeline":
                        proposal_base = (
                            PresentBase(
                                state_id=UUID(current_state_id),
                                composition_content_hash=composition_content_hash(state),
                            )
                            if current_state_id is not None
                            else AbsentBase()
                        )
                        pipeline_proposal = PipelineProposal.create(
                            pipeline=arguments,
                            base=proposal_base,
                            repair_count=0,
                            skill_hash=ctx.provenance.skill_hash,
                        )
                        if type(ctx.session_operation_context) is not SessionOperationContext:
                            raise AuditIntegrityError("Composition proposal creation requires exact session operation authority")
                        proposal = await _await_started_tool_stage(
                            turn_sessions_service.create_pipeline_composition_proposal(
                                session_id=turn_session_uuid,
                                session_operation_context=ctx.session_operation_context,
                                preallocated_proposal_id=preallocated_proposal_id,
                                plan=PipelinePlanResult(
                                    proposal=pipeline_proposal,
                                    tool_call_id=tool_call.id,
                                    custody_result=pipeline_custody_result,
                                    model_identifier=ctx.provenance.model_identifier,
                                    model_version=provider_model_version,
                                    provider=ctx.provenance.provider or "unknown",
                                    admission=capture.operation,
                                ),
                                summary=proposal_summary.shown_text,
                                rationale=proposal_summary.rationale,
                                affects=proposal_summary.affects,
                                arguments_redacted_json=proposal_summary.redacted_arguments.value,
                                actor=f"composer-web:user:{user_id}" if user_id is not None else "composer-web:anonymous",
                                user_message_id=UUID(user_message_id) if user_message_id is not None else None,
                                composer_model_identifier=ctx.provenance.model_identifier,
                                composer_model_version=provider_model_version,
                                composer_provider=ctx.provenance.provider or "unknown",
                            ),
                            audit=audit,
                            recorder=recorder,
                        )
                    else:
                        if type(ctx.session_operation_context) is not SessionOperationContext:
                            raise AuditIntegrityError("Composition proposal creation requires exact session operation authority")
                        if capture.operation is None:
                            raise AuditIntegrityError("Composition proposal creation requires the admission of its call")
                        proposal = await _await_started_tool_stage(
                            turn_sessions_service.create_composition_proposal(
                                session_id=turn_session_uuid,
                                session_operation_context=ctx.session_operation_context,
                                tool_call_id=tool_call.id,
                                tool_name=tool_name,
                                summary=proposal_summary.shown_text,
                                rationale=proposal_summary.rationale,
                                affects=proposal_summary.affects,
                                arguments_json=arguments,
                                arguments_redacted_json=proposal_summary.redacted_arguments.value,
                                base_state_id=UUID(current_state_id) if current_state_id is not None else None,
                                admission=capture.operation,
                                actor=f"composer-web:user:{user_id}" if user_id is not None else "composer-web:anonymous",
                                user_message_id=UUID(user_message_id) if user_message_id is not None else None,
                                composer_model_identifier=ctx.provenance.model_identifier,
                                composer_model_version=provider_model_version,
                                composer_provider=ctx.provenance.provider or "unknown",
                                composer_skill_hash=ctx.provenance.skill_hash,
                                tool_arguments_hash=audit.binding_arguments_hash,
                            ),
                            audit=audit,
                            recorder=recorder,
                        )
                except (ProposalResourceUnavailableError, MalformedProposalBlobReferenceError) as refusal:
                    unapplied_admission = _unapplied_admission(
                        _saved_graph_rejection_result(
                            state,
                            PROPOSAL_RESOURCE_UNAVAILABLE_MESSAGE
                            if type(refusal) is ProposalResourceUnavailableError
                            else f"Proposal refused: {refusal}. Fix the blob reference and retry.",
                            error_code=(
                                "proposal_resource_unavailable"
                                if type(refusal) is ProposalResourceUnavailableError
                                else "proposal_blob_reference_malformed"
                            ),
                            rejected_component=None,
                        ),
                        "refused",
                        state=state,
                        validation=last_validation if last_validation is not None else state.validate(),
                        runtime_preflight=last_runtime_preflight,
                    )
                    proposal_redacted_arguments = None
            if proposal_redacted_arguments is not None:
                proposals_this_turn += 1
                proposal_result = ToolResult(
                    success=True,
                    updated_state=state,
                    validation=(
                        candidate_prior_validation
                        if candidate_prior_validation is not None
                        else (
                            last_validation
                            if last_validation is not None
                            else ctx.policy_catalog.validate_composition_state(state).validation
                        )
                    ),
                    affected_nodes=(),
                    # Built inline and never bound to a name, so nothing stands between
                    # construction and the freeze in ``ToolResult.__post_init__``: there is no
                    # local, alias, ``cast`` widening or callee that could re-shape it.
                    # No ``success`` inside the payload: the envelope's own ``success`` already
                    # says it, and ``status`` is the discriminator a reader keys on
                    # (elspeth-e405ad7cd2, F1).
                    data=_ProposalPayload(
                        status="APPROVAL_REQUIRED",
                        proposal_id=str(proposal.id),
                        tool_name=tool_name,
                        summary=proposal_summary.summary,
                        message=(
                            "The proposal is recorded and awaits human approval; it has not been applied. This result's "
                            "validation describes the unchanged current pipeline and does not validate the proposed change. "
                            "Send no further pipeline changes until the user accepts or rejects this proposal."
                        ),
                    ),
                )
                recorder.record(
                    finish_success(
                        audit,
                        result_payload=proposal_result.to_dict(),
                        version_after=state.version,
                        staged_proposal_id=proposal.id,
                    )
                )
                _append_tool_outcome(
                    response=proposal_result,
                    error_class=None,
                    error_category=None,
                    error_message=None,
                    post_version=state.version,
                )
                anti_anchor.record_success()
                tool_feedback_json = _serialize_tool_result(proposal_result)
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.SUBSTITUTION),
                    )
                )
                turn_has_mutation = True
                continue
            # ``None`` means invalid LLM arguments, an unacceptable
            # prevalidated set_pipeline candidate, or captured one-time
            # pre-proposal work. All fall through to the canonical
            # dispatch/outcome path below.

        await _await_started_tool_stage(emit_progress(progress, tool_started_progress_event(tool_name)), audit=audit, recorder=recorder)

        # Advisor escape-hatch interception. The request_advisor_hint
        # tool is intercepted here BEFORE execute_tool() because the
        # action is an async LiteLLM call to a frontier model rather
        # than a sync state mutation. The tool is not registered in
        # _DISCOVERY_TOOLS or _MUTATION_TOOLS, so execute_tool() would
        # return "Unknown tool" if this branch did not handle it.
        #
        # Audit envelope was already opened above by
        # begin_dispatch_or_arg_error; this branch closes it with the
        # truthful dispatch status: ARG_ERROR for local advisor-argument
        # rejection, SUCCESS for completed policy/provider outcomes
        # whose semantic status is encoded in result_payload. The inner
        # LLM call is recorded separately via _call_advisor_with_audit
        # firing a ComposerLLMCall record.
        if tool_name == "request_advisor_hint":
            if resolve_tool_effects(tool_name, ReceivedToolArguments(arguments)).domains:
                raise AssertionError("Advisor dispatch must not author composition domains.")
            # Successful advisor guidance is governed solely by the
            # advisor budget so the composer can read it. Advisor
            # policy/error feedback with no usable guidance is still
            # a non-mutating correction turn, so it consumes discovery
            # budget before the loop asks the primary model again.
            # Validate the advisor model and cap total prompt size
            # before dispatch. ARG_ERRORs do NOT consume advisor budget — no
            # outbound call is made — but anti-anchor counts them
            # so repeated identical bad-arg calls trigger the §7.7
            # structural hint.
            advisor_arg_error = ctx.advisor_checkpoint._validate_advisor_arguments(arguments, admission=capture)
            if not isinstance(advisor_arg_error, RequestAdvisorHintArgumentsModel):
                advisor_rejection_payload = advisor_arg_error.to_payload()
                recorder.record(
                    finish_arg_error(
                        audit,
                        error_class=advisor_arg_error.error_class,
                        error_category=advisor_arg_error.category,
                        error_message=advisor_arg_error.error,
                        error_payload=advisor_rejection_payload,
                    )
                )
                _append_tool_outcome(
                    response=None,
                    error_class=advisor_arg_error.error_class,
                    error_category=advisor_arg_error.category,
                    error_message=advisor_arg_error.error,
                    post_version=state.version,
                )
                anti_anchor.record_failure(tool_name, audit.retry_hash, category=advisor_arg_error.category)
                tool_feedback_json = json.dumps(advisor_rejection_payload)
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                    )
                )
                turn_has_discovery = True
                continue

            budget = ctx.advisor_max_calls_per_compose
            if advisor_calls_used >= budget:
                budget_payload = {
                    "status": "BUDGET_EXHAUSTED",
                    "budget_used": advisor_calls_used,
                    "budget_remaining": 0,
                    "guidance": (
                        f"Advisor budget exhausted ({advisor_calls_used}/{budget} calls "
                        "used this compose request). Return to the validator output and "
                        "the recovery cheat sheet — no more frontier hints are available "
                        "until the operator raises the budget or the next compose request."
                    ),
                }
                recorder.record(
                    finish_advisor_disposition(
                        audit,
                        result_payload=budget_payload,
                        version_after=state.version,
                    )
                )
                _append_tool_outcome(
                    response=budget_payload,
                    error_class=None,
                    error_category=None,
                    error_message=None,
                    post_version=state.version,
                )
                # Budget exhaustion is a structural signal back to
                # the LLM, not a tool-failure pattern — do NOT count
                # it for §7.7 anchor tracking, since the issue isn't
                # the LLM repeating an identical request, it's the
                # operator's policy refusing further hints.
                tool_feedback_json = json.dumps(advisor_feedback_payload(budget_payload))
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.SUBSTITUTION),
                    )
                )
                turn_has_discovery = True
                continue

            remaining = _remaining_compose_seconds(deadline)
            if remaining <= 0:
                # Nothing was raised here: the pre-call deadline check refused
                # the call, so the payload names no exception class. The
                # ``COMPOSE_TIMEOUT`` status is the discriminant.
                pre_call_timeout_payload: dict[str, Any] = {
                    "status": "COMPOSE_TIMEOUT",
                    "error": "Advisor call exceeded the remaining compose deadline.",
                    "budget_used": advisor_calls_used,
                    "budget_remaining": budget - advisor_calls_used,
                }
                recorder.record(
                    finish_advisor_disposition(
                        audit,
                        result_payload=pre_call_timeout_payload,
                        version_after=state.version,
                    )
                )
                _append_tool_outcome(
                    response=pre_call_timeout_payload,
                    error_class=None,
                    error_category=None,
                    error_message=None,
                    post_version=state.version,
                )
                advisor_compose_timeout = "pre_call"
                break

            elif remaining < _MIN_USEFUL_ADVISOR_SECONDS:
                deadline_payload = {
                    "status": "DEADLINE_TOO_CLOSE",
                    "outbound_call_made": False,
                    "budget_used": advisor_calls_used,
                    "budget_remaining": budget - advisor_calls_used,
                }
                recorder.record(
                    finish_advisor_disposition(
                        audit,
                        result_payload=deadline_payload,
                        version_after=state.version,
                    )
                )
                _append_tool_outcome(
                    response=deadline_payload,
                    error_class=None,
                    error_category=None,
                    error_message=None,
                    post_version=state.version,
                )
                tool_feedback_json = json.dumps(advisor_feedback_payload(deadline_payload))
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.SUBSTITUTION),
                    )
                )
                turn_has_discovery = True
                continue

            advisor_timeout = ctx.advisor_timeout_seconds
            effective_advisor_timeout = min(advisor_timeout, remaining)
            advisor_deadline_limited = remaining <= advisor_timeout

            # F2: consume budget BEFORE the outbound call, not after.
            # The cost guard's purpose is to bound outbound LiteLLM
            # calls regardless of outcome. Counting only successes
            # would let a flaky provider rack up unlimited failed
            # outbound calls until anti-anchor or the discovery-
            # turn limit fired. ARG_ERROR (above) and pre-call compose
            # timeout (above) do NOT consume advisor budget because no
            # outbound advisor call is made.
            advisor_calls_used += 1

            abandonment_context = None
            try:
                if ctx.turn_evidence is not None:
                    ctx.turn_evidence.transcript.observe_messages(llm_messages)
                if advisor_arg_error.trigger == ADVISOR_TRIGGER_CANNOT_COMPLETE:
                    if ctx.turn_evidence is None or user_message_content is None:
                        raise AuditIntegrityError("Abandonment review requires current request-owned evidence")
                    abandonment_context = ctx.turn_evidence.abandonment_context(
                        request=user_message_content,
                        current_state=state,
                        plugin_snapshot=ctx.plugin_snapshot,
                        messages=llm_messages,
                    )
                advisor_outcome = await _await_started_tool_stage(
                    ctx.advisor_checkpoint._call_advisor_for_tool(
                        advisor_arg_error,
                        recorder=recorder,
                        timeout=effective_advisor_timeout,
                        provider_owner=ctx.provider_owner,
                        abandonment_context=abandonment_context,
                        advisor_transcript=ctx.turn_evidence.transcript.snapshot() if ctx.turn_evidence is not None else None,
                        current_state=state,
                        session_operation_context=ctx.session_operation_context,
                    ),
                    audit=audit,
                    recorder=recorder,
                )
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
                # Lifecycle exceptions: do not absorb. Propagate so
                # cancellation and shutdown work normally; the inner
                # ComposerLLMCall record was already fired by the
                # advisor method's finally block, so the audit trail
                # captures the cancelled call regardless.
                raise
            except TimeoutError as advisor_exc:
                if advisor_deadline_limited:
                    timeout_payload = {
                        "status": "COMPOSE_TIMEOUT",
                        "error": "Advisor call exceeded the remaining compose deadline.",
                        "error_class": type(advisor_exc).__name__,
                        "budget_used": advisor_calls_used,
                        "budget_remaining": budget - advisor_calls_used,
                    }
                    recorder.record(
                        finish_advisor_disposition(
                            audit,
                            result_payload=timeout_payload,
                            version_after=state.version,
                        )
                    )
                    _append_tool_outcome(
                        response=timeout_payload,
                        error_class=None,
                        error_category=None,
                        error_message=None,
                        post_version=state.version,
                    )
                    advisor_compose_timeout = "in_flight"
                    break
                # Advisor-specific timeout with compose budget still
                # remaining: return structured tool feedback so the
                # composer can continue within its global deadline.
                advisor_error_payload = {
                    "status": "ADVISOR_ERROR",
                    "error": "Advisor call failed; no guidance returned.",
                    "error_class": type(advisor_exc).__name__,
                    "budget_used": advisor_calls_used,
                    "budget_remaining": budget - advisor_calls_used,
                }
                recorder.record(
                    finish_advisor_disposition(
                        audit,
                        result_payload=advisor_error_payload,
                        version_after=state.version,
                    )
                )
                _append_tool_outcome(
                    response=advisor_error_payload,
                    error_class=None,
                    error_category=None,
                    error_message=None,
                    post_version=state.version,
                )
                anti_anchor.record_failure(tool_name, audit.retry_hash)
                tool_feedback_json = json.dumps(advisor_feedback_payload(advisor_error_payload))
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.SUBSTITUTION),
                    )
                )
                turn_has_discovery = True
                continue

            except Exception as advisor_context_error:
                advisor_outcome = _AdvisorFirstPartyFailure(original_exc=advisor_context_error)

            if type(advisor_outcome) is _AdvisorProviderFailure:
                # The service owns the Tier-3 provider taxonomy and returns
                # this explicit recoverable outcome. Budget was already
                # consumed above: the outbound attempt counts whether or not
                # it produced guidance.
                # Advisor failure IS counted for §7.7 anchor
                # tracking — repeated identical failed advisor
                # calls indicate the LLM is spamming a broken
                # prompt, exactly the pattern the tracker exists
                # to break.
                if advisor_outcome.provider_failure is None:
                    advisor_error_payload = {
                        "status": "ADVISOR_ERROR",
                        "error": "Advisor call failed; no guidance returned.",
                        "error_class": advisor_outcome.error_class,
                        "budget_used": advisor_calls_used,
                        "budget_remaining": budget - advisor_calls_used,
                    }
                    recorder.record(
                        finish_advisor_disposition(
                            audit,
                            result_payload=advisor_error_payload,
                            version_after=state.version,
                        )
                    )
                    _append_tool_outcome(
                        response=advisor_error_payload,
                        error_class=None,
                        error_category=None,
                        error_message=None,
                        post_version=state.version,
                    )
                    anti_anchor.record_failure(tool_name, audit.retry_hash)
                    tool_feedback_json = json.dumps(advisor_feedback_payload(advisor_error_payload))
                else:
                    request_rejection_payload = {
                        "status": "ADVISOR_ERROR",
                        "error": advisor_outcome.provider_failure.details.explanation,
                        "error_class": advisor_outcome.error_class,
                        "budget_used": advisor_calls_used,
                        "budget_remaining": budget - advisor_calls_used,
                        "request_rejection": advisor_outcome.provider_failure.details.to_wire(),
                    }
                    recorder.record(
                        finish_advisor_disposition(
                            audit,
                            result_payload=request_rejection_payload,
                            version_after=state.version,
                        )
                    )
                    _append_tool_outcome(
                        response=request_rejection_payload,
                        error_class=None,
                        error_category=None,
                        error_message=None,
                        post_version=state.version,
                    )
                    anti_anchor.record_failure(tool_name, audit.retry_hash)
                    tool_feedback_json = json.dumps(advisor_feedback_payload(request_rejection_payload))
                llm_messages.append(
                    ToolResultMessage(
                        tool_call.id,
                        tool_feedback_json,
                        json_content_parts(tool_feedback_json),
                        ToolResultOrigin(tool_name, ToolResultVariant.SUBSTITUTION),
                    )
                )
                turn_has_discovery = True
                continue

            if type(advisor_outcome) is _AdvisorFirstPartyFailure:
                # A controlled-code fault is not provider feedback. Close the
                # outer dispatch truthfully, carry it through P4, and let the
                # driver re-raise this exact exception object after the tool
                # row has been published.
                first_party_exc = advisor_outcome.original_exc
                if isinstance(first_party_exc, PromptGuardRefused):
                    # The tool completed with a semantic refusal. It is neither
                    # provider-outage feedback nor a plugin implementation fault.
                    refusal_payload = {"success": False, "outbound_call_made": False, **first_party_exc.to_payload()}
                    recorder.record(finish_success(audit, result_payload=refusal_payload, version_after=state.version))
                    _append_tool_outcome(
                        response=refusal_payload,
                        error_class=None,
                        error_category=None,
                        error_message=None,
                        post_version=state.version,
                    )
                    advisor_failure = first_party_exc
                    break
                recorder.record(finish_plugin_crash(audit, exc=first_party_exc))
                _append_tool_outcome(
                    response=None,
                    error_class=type(first_party_exc).__name__,
                    error_category=None,
                    error_message=type(first_party_exc).__name__,
                    post_version=state.version,
                )
                advisor_failure = first_party_exc
                break

            if type(advisor_outcome) is not _AdvisorCallSuccess:
                raise AuditIntegrityError("Advisor call returned an unknown owned outcome")
            guidance = advisor_outcome.guidance
            advisor_meta = advisor_outcome.metadata

            abandonment_decision = None
            review_binding = None
            advisor_note = (
                "ADVICE only — call the appropriate mutation tool to "
                "apply any change. Do not echo this guidance back as "
                "configuration without verifying it against the schema."
            )
            if advisor_outcome.abandonment_response is not None:
                if abandonment_context is None or ctx.turn_evidence is None:
                    raise AuditIntegrityError("Abandonment decision lost its request-owned context")
                decision = advisor_outcome.abandonment_response
                ctx.turn_evidence.accept_abandonment(
                    abandonment_context, decision, current_state=state, plugin_snapshot=ctx.plugin_snapshot
                )
                abandonment_decision = decision.decision
                review_binding = abandonment_context.binding
                guidance = decision.reason
                if decision.next_action is not None:
                    guidance += "\nSupported next action: " + decision.next_action
                if decision.question is not None:
                    guidance += "\nQuestion for the user: " + decision.question
                if decision.decision == "STOP_CONFIRMED":
                    advisor_note = (
                        "Stop authoring this request: no remaining authorized useful action can proceed. Explain the confirmed limit "
                        "or ask the precise question; preserve the draft and do not claim completion. The final reply still receives ordinary END review."
                    )
                elif decision.decision == "CONTINUE_WITH_LIMITATION":
                    advisor_note = (
                        "Continue the supported work with the advisor's next action. Retain the precise limitation for final review; "
                        "it does not stop the whole request or establish pipeline completion or graph clearance."
                    )
                else:
                    advisor_note = "Continue with the advisor's supported action. This is not pipeline completion or graph clearance."
            success_payload = {
                "status": "SUCCESS",
                "guidance": guidance,
                "model": advisor_meta["model"],
                "prompt_tokens": advisor_meta["prompt_tokens"],
                "completion_tokens": advisor_meta["completion_tokens"],
                "cached_prompt_tokens": advisor_meta["cached_prompt_tokens"],
                "advisor_latency_ms": advisor_meta["latency_ms"],
                "budget_used": advisor_calls_used,
                "budget_remaining": budget - advisor_calls_used,
                "note": advisor_note,
                "abandonment_decision": abandonment_decision,
                "review_binding": review_binding,
            }
            recorder.record(
                finish_advisor_disposition(
                    audit,
                    result_payload=success_payload,
                    version_after=state.version,
                )
            )
            _append_tool_outcome(
                response=success_payload,
                error_class=None,
                error_category=None,
                error_message=None,
                post_version=state.version,
            )
            # Successful advisor call is progress, not a failure —
            # the §7.7 tracker is reset for this tool name so a
            # subsequent set_pipeline failure does not inherit a
            # stale advisor anchor count.
            anti_anchor.record_success()
            tool_feedback_json = json.dumps(advisor_feedback_payload(success_payload))
            feedback_message = ToolResultMessage(
                tool_call.id,
                tool_feedback_json,
                json_content_parts(tool_feedback_json),
                ToolResultOrigin(tool_name, ToolResultVariant.SUBSTITUTION),
            )
            if abandonment_context is not None and ctx.turn_evidence is not None:
                ctx.turn_evidence.seal_abandonment_feedback(abandonment_context, feedback_message)
            llm_messages.append(feedback_message)
            continue

        # Session-aware async tool dispatch.
        #
        # ``_SESSION_AWARE_TOOL_HANDLERS`` holds handlers that AWAIT
        # session-service writers/readers; they cannot be dispatched
        # through the sync ``run_sync_in_worker(execute_tool, ...)``
        # path because execute_tool() is sync. The compose loop
        # intercepts these tool names BEFORE the generic dispatch
        # and awaits the handler directly, then routes the result
        # through the same audit envelope discipline as the sync
        # path (finish_success / finish_arg_error / finish_plugin_crash).
        #
        # Currently registered: ``request_interpretation_review``.
        # Adding another session-aware tool extends
        # ``_SESSION_AWARE_TOOL_HANDLERS`` and the per-tool
        # kwarg-build dict below; no new dispatch branch is needed.
        if is_session_aware_tool(tool_name):
            # Preflight is infrastructure work, before the session-aware
            # handler. Its failure/deadline carriers must reach the phase
            # owner without being recategorized as a handler crash.
            try:
                review_preflight = await _await_started_tool_stage(
                    _pending_review_runtime_findings(state, ctx, tool_name, ReceivedToolArguments(arguments)),
                    audit=audit,
                    recorder=recorder,
                )
            except ComposerRuntimePreflightError as preflight_exc:
                raise ComposerRuntimePreflightError(
                    original_exc=preflight_exc.original_exc,
                    partial_state=preflight_exc.partial_state,
                    tool_invocations=recorder.invocations,
                    llm_calls=recorder.llm_calls,
                    failed_turn=preflight_exc.failed_turn,
                ) from preflight_exc.original_exc
            try:
                session_aware_outcome = await _await_started_tool_stage(
                    ctx.session_tools._dispatch_session_aware_tool(
                        tool_name=tool_name,
                        tool_call_id=tool_call.id,
                        arguments=ReceivedToolArguments(arguments),
                        state=state,
                        audit=audit,
                        recorder=recorder,
                        session_id=session_id,
                        session_operation_context=ctx.session_operation_context,
                        current_state_id=current_state_id,
                        composer_model_version=provider_model_version,
                        llm_messages=llm_messages,
                        anti_anchor=anti_anchor,
                        policy_catalog=ctx.policy_catalog,
                        review_preflight=review_preflight,
                    ),
                    audit=audit,
                    recorder=recorder,
                )
            except (AssertionError, MemoryError, RecursionError, SystemError):
                # Same narrow-class discipline as the sync execute_tool
                # handler below: interpreter/Tier-1 invariant states must
                # unwind, never be laundered into a recoverable envelope.
                raise
            except (AuditIntegrityError, InconsistentSessionDataError, StaleComposeStateError):
                # Stored-data failures and a head another writer changed keep
                # their own session-level response.
                raise
            except Exception as tool_exc:
                recorder.record(finish_dispatch_failure(audit, exc=tool_exc))
                _append_tool_outcome(
                    response=None,
                    error_class=type(tool_exc).__name__,
                    error_category=None,
                    error_message=type(tool_exc).__name__,
                    post_version=state.version,
                )
                if isinstance(tool_exc, OperationalError):
                    database_failure = tool_exc
                    break
                plugin_crash = _PluginCrash(
                    error=ComposerPluginCrashError.capture(
                        tool_exc,
                        state=state,
                        initial_version=initial_version,
                        tool_invocations=recorder.invocations,
                        llm_calls=recorder.llm_calls,
                    ),
                    cause=tool_exc,
                )
                break
            all_cache_hits = False
            _append_tool_outcome(
                response=session_aware_outcome.result,
                error_class=session_aware_outcome.error_class,
                error_category=session_aware_outcome.error_category,
                error_message=session_aware_outcome.error_message,
                post_version=session_aware_outcome.post_version,
            )
            if session_aware_outcome.state_id is not None:
                current_state_id = session_aware_outcome.state_id
            if session_aware_outcome.is_discovery:
                turn_has_discovery = True
            else:
                turn_has_mutation = True
            if session_aware_outcome.result is not None:
                # Same delta-base rule as the ordinary dispatch below.
                if session_aware_outcome.result.success:
                    last_validation = session_aware_outcome.result.validation
                elif session_aware_outcome.result.updated_state is not state:
                    last_validation = None
                state = session_aware_outcome.result.updated_state
            continue

        # Precompute runtime preflight for preview_pipeline outside
        # the general side-effectful tool worker. This keeps
        # execute_tool() synchronous and bounds the async I/O cost
        # before it enters the worker thread pool.
        runtime_preflight_callback: RuntimePreflight | None = None
        structural_preflight_callback: RuntimePreflight | None = None
        preview_claims_admitted = True
        if tool_name == "preview_pipeline":
            try:
                _admit_source_proof_claims(state)
            except MalformedSourceProofClaim:
                # The ordinary producer owns the saved-graph refusal. Do not
                # inspect any resource before its complete scalar admission.
                preview_claims_admitted = False
        if tool_name == "preview_pipeline" and preview_claims_admitted:
            try:
                preview_preflight = await ctx.preflight.cached_runtime_preflight(
                    state,
                    user_id=user_id,
                    session_id=session_id,
                    cache=runtime_preflight_cache,
                    initial_version=initial_version,
                    session_scope=session_scope,
                    llm_calls=recorder.llm_calls,
                    plugin_snapshot=ctx.plugin_snapshot,
                    session_operation_context=ctx.session_operation_context,
                )
            except asyncio.CancelledError as cancellation:
                recorder.record(finish_cancelled(audit, exc=cancellation))
                raise
            except ComposerRuntimePreflightError as preflight_exc:
                recorder.record(finish_plugin_crash(audit, exc=preflight_exc.original_exc))
                raise ComposerRuntimePreflightError.capture(
                    preflight_exc.original_exc,
                    state=state,
                    initial_version=initial_version,
                    tool_invocations=recorder.invocations,
                    llm_calls=recorder.llm_calls,
                ) from preflight_exc.original_exc
            except (AuditIntegrityError, BaseExceptionGroup) as integrity_failure:
                if requires_tool_integrity_drain(integrity_failure):
                    recorder.record(finish_plugin_crash(audit, exc=integrity_failure))
                raise

            def _make_preflight_callback(
                _result: ValidationResult = preview_preflight,
            ) -> RuntimePreflight:
                def _callback(_state: CompositionState) -> ValidationResult:
                    return _result

                return _callback

            runtime_preflight_callback = _make_preflight_callback()

            # elspeth-229e9e8195: while an interpretation review is pending
            # the strict verdict above is handoff-shaped and every stage past
            # ``review_interpretations`` is SKIPPED_AFTER_FAILURE — so also
            # precompute the interpretation-tolerant preflight and let the
            # preview surface its structural findings during authoring
            # instead of first at completion. Same cache and snapshot as the
            # completion path's ``_pending_handoff_outstanding_findings``, so
            # the two tolerant lookups share one engine run per state. A
            # tolerant-pass infrastructure failure propagates exactly like
            # the strict one (the completion path takes the same position):
            # an explicit failure beats silently withholding findings this
            # turn claimed to check for.
            if is_pending_interpretation_handoff(preview_preflight):
                try:
                    structural_preflight_result = await _await_started_tool_stage(
                        ctx.preflight.cached_runtime_preflight(
                            state,
                            user_id=user_id,
                            session_id=session_id,
                            cache=runtime_preflight_cache,
                            initial_version=initial_version,
                            session_scope=session_scope,
                            llm_calls=recorder.llm_calls,
                            plugin_snapshot=ctx.plugin_snapshot,
                            session_operation_context=ctx.session_operation_context,
                            interpretation_tolerant=True,
                        ),
                        audit=audit,
                        recorder=recorder,
                    )
                except ComposerRuntimePreflightError as preflight_exc:
                    recorder.record(finish_plugin_crash(audit, exc=preflight_exc.original_exc))
                    raise ComposerRuntimePreflightError.capture(
                        preflight_exc.original_exc,
                        state=state,
                        initial_version=initial_version,
                        tool_invocations=recorder.invocations,
                        llm_calls=recorder.llm_calls,
                    ) from preflight_exc.original_exc
                except (AuditIntegrityError, BaseExceptionGroup) as integrity_failure:
                    if requires_tool_integrity_drain(integrity_failure):
                        recorder.record(finish_plugin_crash(audit, exc=integrity_failure))
                    raise

                def _make_structural_callback(
                    _result: ValidationResult = structural_preflight_result,
                ) -> RuntimePreflight:
                    def _callback(_state: CompositionState) -> ValidationResult:
                        return _result

                    return _callback

                structural_preflight_callback = _make_structural_callback()

        # All tool calls are offloaded to a worker to avoid blocking
        # the event loop.
        # Blob and secret tools perform synchronous filesystem
        # writes and SQLAlchemy transactions that would otherwise
        # stall the single-process web server for all concurrent
        # requests (rate-limit checks, websocket heartbeats,
        # progress broadcasts).
        #
        # Cancel-safety: tool calls are NOT wrapped in
        # asyncio.wait_for — they always run to completion.
        # The cooperative deadline is checked BETWEEN operations
        # (before LLM calls, after tool batches), so side effects
        # and state publication are never split.  LLM calls use
        # per-call wait_for because they are pure network I/O
        # with no side effects.
        #
        # Tool handlers raise ToolArgumentError at Tier-3 boundaries
        # (LLM supplied wrong types, semantically invalid values,
        # or malformed encodings that cannot be coerced).  The
        # compose loop catches ONLY that class and feeds the error
        # back to the LLM for retry.
        #
        # Any other exception — TypeError, ValueError, UnicodeError,
        # KeyError, AttributeError — escaping execute_tool() is a
        # plugin bug (Tier 1/2) and MUST crash.  Per
        # docs/guides/data-trust-and-error-handling.md §Plugin
        # Ownership: System Code, Not User Code, silently
        # laundering a plugin bug as an LLM-argument error
        # is worse than crashing: it pollutes the audit trail with
        # a confident but wrong Tier-3 story, and the LLM's "retry"
        # cannot correct a fault in our own code.
        # Dispatch under the structural audit envelope. The helper
        # records exactly one ComposerToolInvocation before this
        # await returns or raises, on every path:
        #   SUCCESS / FAILED → finish_success, according to result.success
        #                     (canonicalization faults record PLUGIN_CRASH)
        #   ARG_ERROR       → finish_arg_error (caller's except block
        #                     below builds the LLM message)
        #   CANCELLED       → finish_cancelled, then re-raised
        #   PLUGIN_CRASH (narrow re-raise) → finish_plugin_crash, then
        #                     re-raised so the outer compose loop exits
        #   PLUGIN_CRASH (general) → finish_plugin_crash, then the
        #                     caller's except block below wraps with
        #                     ComposerPluginCrashError.capture()
        #
        # Closes panel-review blockers B1 (canonical_json failure on
        # success path silently bypassed audit) and B2 (narrow
        # re-raise exited the loop unrecorded).
        dispatch_arguments: DispatchableArguments = (
            reviewed_arguments if reviewed_arguments is not None else ReceivedToolArguments(arguments)
        )

        # Bind loop-locals as default arguments so the closures
        # capture this iteration's values. The compose loop
        # awaits the helper synchronously inside the same
        # iteration, so late binding would not actually misfire
        # — but `B023 do not let function definitions reference
        # late-bound loop variables` is the project's structural
        # safeguard against future refactors that batch
        # iterations or introduce concurrency. Same pattern the
        # adjacent `_make_preflight_callback` already uses for
        # ``preview_preflight``.
        async def _do_dispatch(
            _tool_name: str = tool_name,
            _effect_tool_call_id: str = tool_call.id,
            _arguments: DispatchableArguments = dispatch_arguments,
            _state: CompositionState = state,
            _current_state_id: str | None = current_state_id,
            _last_validation: ValidationSummary | None = last_validation,
            _runtime_preflight_callback: RuntimePreflight | None = runtime_preflight_callback,
            _structural_preflight_callback: RuntimePreflight | None = structural_preflight_callback,
            _user_message_id: str | None = user_message_id,
            _user_message_content: str | None = user_message_content,
            _composer_model_identifier: str = ctx.provenance.model_identifier,
            _composer_model_version: str = provider_model_version,
            _composer_provider: str = ctx.provenance.provider or "unknown",
            _composer_skill_hash: str = ctx.provenance.skill_hash,
            _tool_arguments_hash: str = audit.binding_arguments_hash,
            _capture: AdmissionCapture = capture,
            _prepared_discovery: PreparedDiscovery | None = prepared_discovery,
            _unapplied_admission: _UnappliedAdmission | None = unapplied_admission,
            _preproposal_exception: BaseException | None = preproposal_exception,
        ) -> ToolResult | AdmittedDiscoveryResult:
            nonlocal diff_baseline, diff_baseline_kind, diff_baseline_resolved
            if _preproposal_exception is not None:
                raise _preproposal_exception
            if _unapplied_admission is not None:
                return _unapplied_admission.result
            # Resolve only inside audited dispatch, after response credential
            # admission. Cache history reads independently of in-request edits.
            if _tool_name == "diff_pipeline" and not diff_baseline_resolved:
                initial = diff_baseline
                candidate = None
                if initial is not None and turn_sessions_service is not None and turn_session_uuid is not None:
                    initial_id = ctx.turn_evidence.effects.initial_state_id if ctx.turn_evidence is not None else None
                    if initial_id is not None:
                        initial_record = await turn_sessions_service.get_state_in_session(UUID(initial_id), turn_session_uuid)
                        initial_meta = initial_record.composer_meta
                        initial_valid = initial_record.is_valid and (
                            initial_meta is None or "validation_lane" not in initial_meta or initial_meta["validation_lane"] == "strict"
                        )
                    else:
                        initial_valid = ctx.policy_catalog.validate_composition_state(initial).validation.is_valid
                        if initial_valid:
                            initial_preflight = await ctx.preflight.cached_runtime_preflight(
                                initial,
                                user_id=user_id,
                                session_id=session_id,
                                cache=runtime_preflight_cache,
                                initial_version=ctx.initial_version,
                                session_scope=ctx.session_scope,
                                llm_calls=ctx.recorder.llm_calls,
                                plugin_snapshot=ctx.plugin_snapshot,
                                session_operation_context=ctx.session_operation_context,
                                deadline=ctx.deadline,
                            )
                            initial_valid = initial_preflight.is_valid
                    if ctx.turn_evidence is not None:
                        ctx.turn_evidence.diff_request_start_valid = initial_valid
                    if not (initial_valid and initial.version != _state.version):
                        candidate = await turn_sessions_service.get_last_validated_state(
                            turn_session_uuid, through_version=initial.version, exclude_version=initial.version
                        )
                if candidate is not None:
                    diff_baseline = state_from_committed_record(candidate)
                    diff_baseline_kind = "last_validated"
                diff_baseline_resolved = True
                if ctx.turn_evidence is not None:
                    ctx.turn_evidence.diff_baseline = (diff_baseline, diff_baseline_kind)
            call_baseline, call_baseline_kind = diff_baseline, diff_baseline_kind
            if _tool_name != "diff_pipeline":
                call_baseline, call_baseline_kind = request_start_state, "request_start"
            if (
                _tool_name == "diff_pipeline"
                and ctx.turn_evidence is not None
                and ctx.turn_evidence.diff_request_start_valid
                and ctx.turn_evidence.effects.initial_state.version != _state.version
            ):
                call_baseline = ctx.turn_evidence.effects.initial_state
                call_baseline_kind = "last_validated"
            dispatched_result = await run_sync_in_worker(
                execute_tool,
                _tool_name,
                _arguments,
                _state,
                ctx.policy_catalog,
                plugin_snapshot=ctx.plugin_snapshot,
                # A validated set_pipeline draft was admitted before its
                # custody and review preparation. This applies that same call.
                # A prepared discovery carries its admission with it.
                admission=_capture if _capture.operation is None or _prepared_discovery is not None else _capture.for_prepared_arguments(),
                prepared_discovery=_prepared_discovery,
                baseline=call_baseline,
                baseline_kind=call_baseline_kind,
                data_dir=ctx.custody.data_dir,
                session_engine=ctx.custody.session_engine,
                session_id=session_id,
                current_state_id=_current_state_id,
                session_operation_context=ctx.session_operation_context,
                session_operation_authority=ctx.session_operation_authority,
                secret_service=ctx.custody.secret_service,
                secret_wiring_policy=ctx.custody.secret_wiring_policy,
                user_id=user_id,
                prior_validation=_last_validation,
                runtime_preflight=_runtime_preflight_callback,
                structural_preflight=_structural_preflight_callback,
                max_blob_storage_per_session_bytes=ctx.custody.max_blob_storage_per_session_bytes,
                user_message_id=_user_message_id,
                user_message_content=_user_message_content,
                composer_model_identifier=_composer_model_identifier,
                composer_model_version=_composer_model_version,
                composer_provider=_composer_provider,
                composer_skill_hash=_composer_skill_hash,
                tool_arguments_hash=_tool_arguments_hash,
                effect_origin=partial(
                    _bind_composer_effect,
                    session_id=session_id,
                    session_operation_context=ctx.session_operation_context,
                    provider_attempt_id=ctx.turn_evidence.current_call_id("primary") if ctx.turn_evidence is not None else None,
                    user_message_id=_user_message_id,
                    tool_call_id=_effect_tool_call_id,
                    tool_name=_tool_name,
                    admission=_capture,
                ),
                validate_arguments=True,
                require_data_dir_for_paths=True,
                require_explicit_file_sink_policy=True,
                raise_schema_argument_errors=True,
            )
            if (
                _tool_name != "set_pipeline"
                and is_mutation_tool(_tool_name)
                and dispatched_result.success
                and dispatched_result.updated_state.version > _state.version
            ):
                dispatched_result = await _finalize_completed_incremental_mutation(
                    dispatched_result,
                    _state,
                    edit_limits=ctx.edit_limits,
                    plugin_snapshot=ctx.plugin_snapshot,
                    policy_catalog=ctx.policy_catalog,
                )
            if (
                _tool_name == "diff_pipeline"
                and dispatched_result.success
                and turn_sessions_service is not None
                and turn_session_uuid is not None
            ):
                # Neither baseline includes held edits that are not applied, so a
                # pending proposal is invisible to it. Say so rather than let "0 changes" mislead.
                pending = await turn_sessions_service.list_composition_proposals(turn_session_uuid, status="pending")
                if pending:
                    dispatched_result = replace(
                        dispatched_result,
                        post_call_hints=(
                            *dispatched_result.post_call_hints,
                            ComposerHint(
                                f"{len(pending)} proposed change(s) are pending approval and are not applied, "
                                "so they do not appear in this diff. The user must accept them before they take effect.",
                                requires_tools=frozenset(),
                            ),
                        ),
                    )
            if is_discovery_tool(_tool_name) and response_contract_for(_tool_name) is not None:
                return admit_discovery_result(_tool_name, dispatched_result)
            return dispatched_result

        # ``_arg_error_payload`` is a module-level helper (F2 — testable
        # without spinning up the full compose loop). The nested
        # factory below binds ``tool_name`` to match the dispatch
        # ``arg_error_payload_factory`` signature. Default-arg binding
        # captures the loop-local ``tool_name`` at definition time.
        def _arg_error_payload_factory(
            _exc: ToolArgumentError,
            _tool_name: str = tool_name,
        ) -> Mapping[str, Any]:
            return _arg_error_payload(_exc, _tool_name)

        def _version_after(
            _result: ToolResult | AdmittedDiscoveryResult,
            _unapplied_admission: _UnappliedAdmission | None = unapplied_admission,
            _state: CompositionState = state,
        ) -> int:
            # The handler's ToolResult carries the new state on
            # ``updated_state``. Read here so the helper records
            # the post-mutation version inside the recorder call.
            if _unapplied_admission is not None:
                return _state.version
            if isinstance(_result, AdmittedDiscoveryResult):
                return _result.result.updated_state.version
            return _result.updated_state.version

        try:
            outcome = await dispatch_with_audit(
                recorder=recorder,
                audit=audit,
                do_dispatch=_do_dispatch,
                version_after_provider=_version_after,
                arg_error_payload_factory=_arg_error_payload_factory,
            )
        except ToolArgumentError as exc:
            # The audit record was already written by the helper.
            # Build the LLM-facing tool message and continue.
            if is_discovery_tool(tool_name):
                turn_has_discovery = True
            else:
                turn_has_mutation = True
            # Trust-boundary redaction: the echoed message reaches the
            # LLM API and (via audit) the Landscape. ToolArgumentError
            # is structurally safe by construction — the keyword-only
            # constructor accepts (argument, expected, actual_type)
            # and composes args[0] from those fields alone, so the
            # message cannot carry a raw LLM-supplied value. Belt-
            # and-suspenders: read ``exc.args[0]`` rather than
            # ``str(exc)`` so a future subclass that overrides
            # ``__str__`` to embed ``__cause__`` context (which may
            # carry DB URLs, filesystem paths, or secret fragments
            # from deeper layers) cannot leak through this path.
            # Handlers that use
            # ``raise ToolArgumentError(...) from exc`` get the
            # cause preserved on ``__cause__`` for debug/audit but
            # NOT echoed to the LLM.
            await emit_progress(
                progress,
                ComposerProgressEvent(
                    phase="using_tools",
                    headline="A tool request needed correction.",
                    evidence=("The tool rejected the request shape without exposing raw values.",),
                    likely_next="ELSPETH will ask the model to adjust the visible tool request.",
                ),
            )
            arg_error_payload = _arg_error_payload(exc, tool_name)
            _append_tool_outcome(
                response=None,
                error_class=type(exc).__name__,
                error_category=exc.category,
                error_message=str(exc.args[0] if exc.args else "ToolArgumentError"),
                post_version=state.version,
            )
            anti_anchor.record_failure(tool_name, audit.retry_hash, category=exc.category)
            tool_feedback_json = json.dumps(arg_error_payload)
            llm_messages.append(
                ToolResultMessage(
                    tool_call.id,
                    tool_feedback_json,
                    json_content_parts(tool_feedback_json),
                    ToolResultOrigin(tool_name, ToolResultVariant.ARGUMENT_ERROR),
                )
            )
            continue
        except (AssertionError, MemoryError, RecursionError, SystemError):
            # Plugin-ownership policy exception — DOCUMENTED DIVERGENCE.
            #
            # docs/guides/data-trust-and-error-handling.md §Plugin
            # Ownership: System Code, Not User Code says a defective
            # plugin MUST crash rather than be wrapped and laundered
            # as a recoverable error.  The web server relaxes this for
            # ordinary exception classes (see the wider except
            # Exception below) because crashing the whole ASGI
            # process on one bad request would take down every
            # other concurrent session.
            #
            # The exceptions listed on this handler are NOT
            # relaxed: they represent states where the interpreter
            # or our own Tier-1 invariants are compromised and any
            # subsequent work — including the partial-state
            # persistence inside ``ComposerPluginCrashError.capture``
            # — would be operating on potentially-poisoned memory
            # or data.
            #
            # - AssertionError: a plain ``assert`` fired inside
            #   plugin code.  Asserts encode Tier-1 invariants
            #   (crash on any anomaly — see
            #   docs/guides/data-trust-and-error-handling.md §The
            #   Three-Tier Trust Model).  Writing the
            #   composition_states row after an invariant failure
            #   would persist data the invariant said was
            #   impossible.
            # - MemoryError / RecursionError: interpreter-level
            #   resource exhaustion.  The subsequent DB write may
            #   itself fail or corrupt state; better to unwind.
            # - SystemError: CPython internal invariant breach.
            #
            # ``BaseException``-only classes (SystemExit,
            # KeyboardInterrupt, GeneratorExit) already propagate
            # through ``except Exception`` below without any
            # handling here.
            #
            # Audit-record-then-raise discipline: ``dispatch_with_audit``
            # writes a ``PLUGIN_CRASH`` invocation BEFORE the
            # narrow-class exception leaves the helper. Building the
            # invocation reads only pre-captured scalars from the
            # frozen :class:`DispatchAudit` envelope plus
            # ``type(exc).__name__`` — no poisoned memory work.
            # Closes blocker B2 from the panel review (2026-05-04).
            raise
        except ComposerRuntimePreflightError as preflight_exc:
            # A successful mutation may precede its structural preflight.
            # Preserve that new state instead of recapturing the old loop state.
            # A preflight of a state that is not the loop state (the
            # request-start baseline ``diff_pipeline`` checks) carries no
            # state of its own; the loop state then holds every mutation an
            # earlier call applied, as it does for a plugin crash below.
            preserved_state = preflight_exc.partial_state
            if preserved_state is None and state.version > initial_version:
                preserved_state = state
            raise ComposerRuntimePreflightError(
                original_exc=preflight_exc.original_exc,
                partial_state=preserved_state,
                tool_invocations=recorder.invocations,
                llm_calls=recorder.llm_calls,
                failed_turn=preflight_exc.failed_turn,
            ) from preflight_exc.original_exc
        except (AuditIntegrityError, InconsistentSessionDataError):
            # Stored-data failures keep their own session-level response.
            raise
        except SessionOperationFenceLost:
            # The turn no longer holds its session (for example, file custody
            # proved the fence lost). That is the turn's lapsed-lease outcome,
            # not a tool bug, so it must not become a plugin crash either.
            raise
        except CredentialMaterialRefused as refused:
            # The dispatch-time argument scan refused the model's tool
            # arguments: a credential refusal, not a plugin bug.
            # ``dispatch_with_audit`` has recorded the call as a value-free
            # ARG_ERROR. Stop the batch like a plugin crash, so P4 persists the
            # turn (earlier calls' rows and state) before the driver raises the
            # refusal. The turn ends here, so the anti-anchor window, which
            # serves the model's next attempt, does not record it.
            _append_tool_outcome(
                response=None,
                error_class=type(refused).__name__,
                error_category=ToolArgumentErrorCategory.CREDENTIAL_MATERIAL,
                error_message=CREDENTIAL_REFUSAL_ERROR_MESSAGE,
                post_version=state.version,
            )
            credential_refusal = refused
            break
        except Exception as tool_exc:
            # Capture the loop-local ``state`` — which has been
            # rebound to result.updated_state on every successful
            # prior iteration — so the route layer can persist the
            # accumulated mutations into composition_states before
            # returning the 500. Without this, any tool call that
            # successfully mutated state prior to the crash would
            # be silently dropped from the state history.
            #
            # Web-server policy exception: the plugin-ownership rule
            # (docs/guides/data-trust-and-error-handling.md §Plugin
            # Ownership: System Code, Not User Code) says a
            # defective plugin must crash.  In the pipeline engine
            # (single-shot CLI process) that is straightforward —
            # abort the run.  In the web server a single malformed
            # request reaching a buggy tool handler would take the
            # ASGI worker down and abort every other concurrent
            # session, including audit writes, websocket progress
            # streams, and unrelated users.  We wrap the exception
            # into a typed ComposerPluginCrashError that surfaces
            # to the operator as an HTTP 500 with
            # ``type(exc).__name__`` in the structured log, and
            # preserves the original on ``__cause__`` for the ASGI
            # error machinery.  The handler directly above
            # re-raises the narrow set of exception classes that
            # MUST NOT be laundered, so the concession below is
            # bounded.
            #
            # Wrap narrow-scope: only exceptions from the
            # execute_tool call are wrapped here. Bugs in
            # _call_llm_before_deadline / _build_messages surface
            # through their own exception classes
            # (ComposerServiceError, ComposerConvergenceError).
            # Record PLUGIN_CRASH BEFORE raising — done structurally
            # by ``dispatch_with_audit``. The ``capture()`` helper
            # takes the recorder buffer (including the helper's
            # final crash record) so the route handler's
            # ``_handle_plugin_crash`` gets the complete sequence.
            _append_tool_outcome(
                response=None,
                error_class=type(tool_exc).__name__,
                error_category=None,
                error_message=type(tool_exc).__name__,
                post_version=state.version,
            )
            if isinstance(tool_exc, OperationalError):
                database_failure = tool_exc
                break
            plugin_crash = _PluginCrash(
                error=ComposerPluginCrashError.capture(
                    tool_exc,
                    state=state,
                    initial_version=initial_version,
                    tool_invocations=recorder.invocations,
                    llm_calls=recorder.llm_calls,
                ),
                cause=tool_exc,
            )
            break

        # The audited handler return already records SUCCESS or FAILED.
        # Update loop-local state from the result before appending feedback.
        version_before_tool = state.version
        dispatched = outcome.result
        if isinstance(dispatched, AdmittedDiscoveryResult):
            admitted_result: AdmittedDiscoveryResult | None = dispatched
            result = dispatched.result
        else:
            admitted_result = None
            result = dispatched
        if (
            unapplied_admission is None
            and is_mutation_tool(tool_name)
            and result.success
            and result.updated_state.version > state.version
            and result.validation.is_valid
        ):
            # The mutation has succeeded and its applied version is already
            # audited. A separate preflight failure cannot relabel that tool
            # as a crash or erase the version the route must persist.
            try:
                findings = await _pending_review_runtime_findings(result.updated_state, ctx)
            except ComposerRuntimePreflightError as preflight_exc:
                raise ComposerRuntimePreflightError(
                    original_exc=preflight_exc.original_exc,
                    partial_state=preflight_exc.partial_state,
                    tool_invocations=recorder.invocations,
                    llm_calls=recorder.llm_calls,
                    failed_turn=preflight_exc.failed_turn or ctx.failed_turn,
                ) from preflight_exc.original_exc
            if findings is not None:
                result = replace(result, runtime_preflight=findings)
        if unapplied_admission is None:
            # Only a success becomes the next delta base: a refused result's
            # validation describes the refused call (its rejection entries,
            # and for a refused full replacement nothing else), not the graph.
            # A refusal that replaced the state object drops the base so the
            # dispatcher revalidates the current state.
            if result.success:
                last_validation = result.validation
            elif result.updated_state is not state:
                last_validation = None
            state = result.updated_state
            last_runtime_preflight = result.runtime_preflight or last_runtime_preflight
        # After a successful get_plugin_schema call the plugin counts as loaded
        # for this session. The per-turn context lists the loaded plugins as
        # ``schemas_loaded_this_session`` and builds the request's schema
        # evidence from them; ``schemas_gap`` is what the state refers to
        # without that evidence. See ``prompts.build_context_string``.
        if tool_name == "get_plugin_schema" and result.success:
            schema_arguments = prepared_discovery.bound.arguments if prepared_discovery is not None else None
            if not isinstance(schema_arguments, GetPluginSchemaArgumentsModel):
                raise FrameworkBugError("Successful schema discovery lacks its admitted arguments")
            ctx.schema_disclosure.mark_plugin_schema_loaded(session_id, schema_arguments.plugin_type, schema_arguments.name)
        # §7.7 anchor tracking. A completed dispatch's audit status
        # follows ToolResult.success. For anchor purposes, set_pipeline
        # returning a validation rejection is the dominant pattern
        # observed in the Tier 1 RED, and indistinguishable from a
        # ToolArgumentError as far as the LLM's retry loop is concerned.
        #
        # Successes only break the anchor when they are MUTATION
        # successes. Discovery successes (get_plugin_schema, list_*,
        # get_pipeline_state) are observations — empirically the model
        # interleaves them between failed mutation retries (see the
        # smoke session 55895523-... where 4 set_pipeline failures
        # were broken up by 1 get_pipeline_state and 1 get_plugin_schema,
        # both successful, both irrelevant to whether the model has
        # progressed on the anchored mutation).
        #
        # Mutation means a CompositionState version advance here.
        # Blob-store side effects such as create_blob/update_blob are
        # useful work, but they do not make an empty pipeline exist.
        if unapplied_admission is not None:
            if unapplied_admission.disposition == "refused":
                anti_anchor.record_failure(tool_name, audit.retry_hash)
        elif result.success:
            if _tool_result_mutated_composition_state(version_before=version_before_tool, result=result):
                mutation_success_observed = True
                anti_anchor.record_success()
        else:
            anti_anchor.record_failure(tool_name, audit.retry_hash)
        result_json = (
            serialize_admitted_discovery_result(admitted_result) if admitted_result is not None else _serialize_tool_result(result)
        )
        if (
            tool_name in {"get_blob_content", "read_attachment", "inspect_source"}
            and admitted_result is not None
            and ctx.turn_evidence is not None
        ):
            ctx.turn_evidence.register_blob_page(
                tool_call_id=tool_call.id,
                admitted=admitted_result,
                selected_content=result_json,
                producer_call_id=ctx.turn_evidence.current_call_id("primary"),
            )
        if unapplied_admission is not None and unapplied_admission.disposition == "no_change":
            await emit_progress(
                progress,
                ComposerProgressEvent(
                    phase="using_tools",
                    headline="The pipeline is unchanged.",
                    evidence=("The tool completed successfully without a composition change or an approval proposal.",),
                    likely_next="ELSPETH will continue with the current pipeline.",
                ),
            )
        else:
            await emit_progress(progress, tool_completed_progress_event(tool_name, result.success and unapplied_admission is None))
        _append_tool_outcome(
            response=admitted_result.to_tool_result() if admitted_result is not None else result,
            error_class=None,
            error_category=None,
            error_message=None,
            post_version=state.version,
        )

        # Cached payloads omit rejection entries; only successful discovery is reusable.
        if cache_key is not None and result.success:
            discovery_cache[cache_key] = _cached_discovery_payload(admitted_result if admitted_result is not None else result)

        llm_messages.append(
            ToolResultMessage(
                tool_call.id,
                result_json,
                tool_result_content_parts(admitted_result if admitted_result is not None else result, result_json),
                ToolResultOrigin(tool_name, ToolResultVariant.COMPLETED),
            )
        )

        if not is_discovery_tool(tool_name):
            turn_has_mutation = True
        else:
            turn_has_discovery = True

        # The completed preview has its ordinary audit, message, outcome and
        # classification. An unavailable saved claim closes this issued batch;
        # P4 will persist only this executed prefix before the loop terminates.
        if ctx.edit_limits and ctx.edit_limits.refusal:
            break
        if admitted_result is not None and preview_source_proof_stop(admitted_result, state) is not None:
            break

    dispatch = _DispatchOutcome(
        state=state,
        last_validation=last_validation,
        last_runtime_preflight=last_runtime_preflight,
        tool_outcomes=tuple(tool_outcomes),
        decoded_args_by_call_id=decoded_args_by_call_id,
        private_authorings=tuple(private_authorings_by_call[outcome.call.id] for outcome in tool_outcomes),
        private_invocations=tuple(
            invocation for invocation in recorder.invocations if invocation.tool_call_id in {outcome.call.id for outcome in tool_outcomes}
        ),
        turn_has_mutation=turn_has_mutation,
        turn_has_discovery=turn_has_discovery,
        all_cache_hits=all_cache_hits,
        plugin_crash=plugin_crash,
        database_failure=database_failure,
        advisor_failure=advisor_failure,
        credential_refusal=credential_refusal,
        edit_refusal=ctx.edit_limits.refusal if ctx.edit_limits else None,
        advisor_compose_timeout=advisor_compose_timeout,
        assistant_message=assistant_message,
        raw_assistant_content=raw_assistant_content,
        assistant_tool_calls=assistant_tool_calls,
        mutation_success_observed=mutation_success_observed,
        pre_state_id=pre_state_id,
        current_state_id=current_state_id,
    )
    return dispatch, advisor_calls_used


def _source_contract_review_candidate(
    state: CompositionState,
    arguments: ReceivedToolArguments,
) -> CompositionState | None:
    """Build the state once the requested question and every other open source question are answered."""
    try:
        asked = _RequestInterpretationReviewArgumentsModel.model_validate(arguments.to_wire())
    except (PydanticValidationError, ToolArgumentError):
        return None  # The handler refuses these arguments in its own words.
    if asked.kind is not InterpretationKind.SOURCE_DATA_CONTRACT or asked.user_term != SOURCE_DATA_CONTRACT_USER_TERM:
        return None
    source_name = source_name_from_component_id(asked.affected_node_id)
    if source_name is None or source_name not in state.sources:
        return None
    source = state.sources[source_name]
    demand = current_source_data_contract_demand(state, source_name)
    if not demand:
        return None
    expected_draft = build_source_data_contract_draft(demand, sample_header_for_source(source))
    if asked.llm_draft is not None and asked.llm_draft != expected_draft:
        return None
    sources = dict(state.sources)
    for name, candidate in state.sources.items():
        # Another source's open question is no fault of this one: assume its answer too.
        open_demand = current_source_data_contract_demand(state, name)
        if not open_demand:
            continue
        options = stamp_source_options_with_guarantees(candidate.options, open_demand)
        if options is None:
            return None
        sources[name] = replace(candidate, options=options)
    return replace(state, sources=sources)


async def _interpretation_tolerant_runtime_findings(state: CompositionState, ctx: ToolBatchContext) -> ValidationResult | None:
    result = await ctx.preflight.cached_runtime_preflight(
        state,
        user_id=ctx.user_id,
        session_id=ctx.session_id,
        cache=ctx.runtime_preflight_cache,
        initial_version=ctx.initial_version,
        session_scope=ctx.session_scope,
        llm_calls=ctx.recorder.llm_calls,
        plugin_snapshot=ctx.plugin_snapshot,
        session_operation_context=ctx.session_operation_context,
        interpretation_tolerant=True,
        deadline=ctx.deadline,
    )
    return None if result.is_valid else result


async def _pending_review_runtime_findings(
    state: CompositionState,
    ctx: ToolBatchContext,
    tool_name: str | None = None,
    arguments: ReceivedToolArguments | None = None,
) -> ValidationResult | None:
    """Check a wired pending-review draft before feedback or card creation."""
    if not state.sources or not state.outputs or not interpretation_sites(state):
        return None
    findings = await _interpretation_tolerant_runtime_findings(state, ctx)
    if findings is None or tool_name != "request_interpretation_review" or arguments is None:
        return findings
    candidate = _source_contract_review_candidate(state, arguments)
    if candidate is None or await _interpretation_tolerant_runtime_findings(candidate, ctx) is not None:
        return findings
    return None


_MIN_USEFUL_ADVISOR_SECONDS: Final[float] = 5.0


def _remaining_compose_seconds(deadline: float) -> float:
    """Return the compose budget available at the advisor boundary."""

    return deadline - asyncio.get_event_loop().time()
