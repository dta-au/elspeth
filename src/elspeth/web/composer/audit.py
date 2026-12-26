"""In-memory buffering recorder + dispatch helper for the web composer.

The web composer runs the LLM tool-use loop inside a single request scope.
Recording each :class:`ComposerToolInvocation` to the database from inside
the loop would tightly couple the composer service to the SQLAlchemy
engine and fragment a single logical turn into N small transactions —
neither is desirable.

Instead, the service uses a :class:`BufferingRecorder` to collect
invocations during the compose loop, surfaces them on
:class:`ComposerResult` (and on the three partial-state-carrier
exceptions: :class:`ComposerConvergenceError`,
:class:`ComposerPluginCrashError`,
:class:`ComposerRuntimePreflightError`), and the route handler persists
the entire ordered batch in a single transaction alongside the assistant
message.

Each invocation lands as one ``role=tool`` chat message whose
``tool_calls`` JSON column carries a ``{"_kind": "audit", "invocation":
{...}}`` envelope. The discriminator distinguishes audit-side payloads
from assistant-side OpenAI tool_calls request payloads (which use the
same column on assistant rows).

Helper architecture
-------------------

This module owns the per-dispatch audit envelope (`_DispatchAudit`,
`_begin_dispatch`, `_finish_*`) AND the structural enforcement helper
:func:`dispatch_with_audit`. The helper guarantees "exactly one
``recorder.record(...)`` per dispatch, fires in ``finally`` regardless
of which path was taken" — structurally mirroring the ``try/finally``
shape used by ``composer_mcp/server.py:call_tool`` and
``AuditedLLMClient.chat_completion``. Pulling these helpers out of
``service.py`` and into a single module makes the contract a structural
property of the helper, not a procedural property of the loop.

Layer: L3 (application). Imports L0 (contracts.composer_audit), L1
(core.canonical), L3 (web.composer.protocol), and stdlib only.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, Protocol, TypedDict, TypeIs, assert_never
from uuid import UUID

import rfc8785
from pydantic import BaseModel, ValidationError

from elspeth.contracts.composer_admission import AdmittedOperation
from elspeth.contracts.composer_audit import (
    CanonicalValidationCode,
    CanonicalValidationDiagnostic,
    ComposerToolInvocation,
    ComposerToolRecorder,
    ComposerToolStatus,
    PrivateToolAuthoring,
    SchemaViolation,
    ToolArgumentErrorCategory,
)
from elspeth.contracts.composer_llm_audit import (
    ComposerLLMCall,
    ComposerLLMCallRecorder,
    ComposerLLMCallStatus,
    LLMCallAuditEnvelope,
    LLMCallPublicRecord,
)
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttempt, ComposerPlannerAttemptRecorder, PlannerAttemptAuditEnvelope
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.literal_values import literal_values
from elspeth.web.composer.authority_hashing import canonical_json_and_hash, project_composer_authority_payload
from elspeth.web.composer.call_arguments import CustodySafeArguments, DispatchArguments, UndecodedCallText, sent_field_count
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.composer.withheld_replies import WithheldReply, WithheldReplyOrigin
from elspeth.web.credential_guard import CredentialMaterialRefused

if TYPE_CHECKING:
    from elspeth.web.composer.discovery_response import AdmittedDiscoveryPayload
    from elspeth.web.composer.provider_quota import ProviderCallCustody
    from elspeth.web.composer.tools._common import ToolResultPayload


__all__ = [
    "BufferingRecorder",
    "DispatchAudit",
    "DispatchOutcome",
    "begin_dispatch",
    "begin_dispatch_or_arg_error",
    "build_canonicalization_sentinel",
    "canonicalize_pydantic_cause",
    "canonicalize_schema_violations",
    "dispatch_with_audit",
    "finish_arg_error",
    "finish_cancelled",
    "finish_plugin_crash",
    "finish_success",
    "interleave_planner_audit_records",
    "llm_call_audit_envelope",
    "llm_call_audit_summary",
    "planner_attempt_audit_envelope",
    "planner_attempt_audit_summary",
    "rebind_dispatch_arguments",
]

_CANCELLATION_REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "cancelled",
        "coordinator_cancelled",
        "sibling_failure",
    }
)


# ---------------------------------------------------------------------------
# Audit-payload normalization + sentinel-diagnostic helpers.
#
# Centralized at the audit ingress (consumed by ``finish_success`` /
# ``finish_arg_error`` / ``begin_dispatch_or_arg_error``) so every audit
# row goes through the same Pydantic-aware normalization and the same
# sentinel-shape discipline. This is the single choke point on the
# SUCCESS path: regular dispatch (via ``_result_to_audit_payload`` →
# ``ToolResult.to_dict``) AND cache-hit replay (which hand-builds a
# slim audit dict in ``service.py``) both flow through ``finish_success``.
# Mirrors the working pattern already used by the standalone composer
# MCP server (``composer_mcp/server.py:_ensure_serializable``).
# ---------------------------------------------------------------------------


def _normalize_audit_payload(value: Any) -> Any:
    """Convert Pydantic ``BaseModel`` instances to plain dicts recursively.

    The web composer audit path canonicalizes payloads via
    :func:`elspeth.core.canonical.canonical_json`, which delegates to
    :mod:`rfc8785` — a JCS implementation that rejects non-JSON types
    including Pydantic ``BaseModel``. Discovery tools
    (``list_sources`` / ``list_transforms`` / ``list_sinks`` /
    ``get_plugin_schema``) carry ``PluginSummary`` /
    ``PluginSchemaInfo`` instances through ``ToolResult.data``, so
    without this normalization the audit canonicalization fails and
    the sentinel-fallback obliterates the actual result body.

    This is the same shape as
    ``composer_mcp/server.py:_ensure_serializable``. The web composer
    centralizes it at the audit ingress (rather than at the dispatch
    boundary) because the SUCCESS path has two call sites — regular
    dispatch via ``ToolResult.to_dict`` and cache-hit replay via a
    hand-built audit dict — and only ``finish_success`` is downstream
    of both.

    Containers (``Mapping``, ``list``, ``tuple``) are walked
    recursively. Scalars and opaque objects pass through unchanged
    (rfc8785 will reject anything that survives this pass that it
    can't serialize, and the sentinel-canonical fallback will fire).
    """
    if isinstance(value, BaseModel):
        return value.model_dump()
    if isinstance(value, Mapping):
        return {k: _normalize_audit_payload(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_normalize_audit_payload(item) for item in value]
    return value


class CanonicalizationSentinel(TypedDict):
    """What an audit row holds in place of a payload that has no canonical form."""

    _canonicalization_error: str
    _canonicalization_detail: NotRequired[str]
    _payload_keys: NotRequired[list[str]]


def build_canonicalization_sentinel(
    exc: BaseException,
    payload: Any,
) -> CanonicalizationSentinel:
    """Build the sentinel that replaces a non-canonicalizable audit payload.

    The status-quo sentinel records only
    ``{"_canonicalization_error": "<exc class>"}`` which makes a
    recurrence opaque: an auditor reading
    ``result_canonical='{"_canonicalization_error":"CanonicalizationError"}'``
    cannot tell *what* failed without correlating with operational
    logs. This helper enriches the sentinel with bounded, leak-safe
    diagnostic metadata so the audit trail itself is sufficient
    forensic evidence.

    Sentinel shape:

    - ``_canonicalization_error`` — exception class name (status quo).
    - ``_canonicalization_detail`` — exception ``str(exc)`` only when
      ``exc`` is exactly the base :class:`rfc8785.CanonicalizationError`,
      whose three messages are type-name or JCS-rule strings
      (``"unsupported type: <class 'X'>"``, ``"object keys must be
      strings"``, ``"input contains non-UTF-8 codepoints"``). Its two
      subclasses echo the offending value, measured on rfc8785:
      ``IntegerDomainError`` is ``"<the integer> exceeds safe integer
      domain for JSON floats"`` and ``FloatDomainError`` is ``"<the
      float> is not representable in JCS"`` — so for them, as for every
      other ``ValueError`` / ``TypeError`` (``core/canonical.py``'s
      Decimal check interpolates the value too), the detail is omitted
      and the class name in ``_canonicalization_error`` says which rule
      failed. The payload is the planner's tool arguments or a tool
      result, which can carry values the planner copied from a user's
      data, and the sentinel is persisted in the Tier-1 audit row.
    - ``_payload_keys`` — sorted top-level keys of the failed payload
      when it is a Mapping. Keys are schema metadata (names like
      "data", "validation", "version"); values are NOT captured. This
      lets an auditor identify the failure shape (discovery-tool
      result vs compose-state mutation vs unparseable arguments)
      without leaking content.

    All captured metadata is bounded: no payload values, no exception
    messages from non-allowlisted classes, no recursion into nested
    structures.
    """
    sentinel: CanonicalizationSentinel = {"_canonicalization_error": type(exc).__name__}
    if type(exc) is rfc8785.CanonicalizationError:
        # Exactly the base class: its messages are type/rule strings. The
        # domain subclasses carry the value (see above). The 512-char cap
        # is belt-and-braces against a future rfc8785 inlining a longer
        # schema fragment.
        sentinel["_canonicalization_detail"] = str(exc)[:512]
    if isinstance(payload, Mapping):
        sentinel["_payload_keys"] = sorted(str(k) for k in payload)
    return sentinel


class PrivateCandidateStatus(StrEnum):
    """Closed planner decisions, with the existing private evidence spellings."""

    RECEIVED_NOT_DISPATCHED = "received_not_dispatched"
    CANDIDATE_EVALUATION_STARTED = "candidate_evaluation_started"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    ARG_ERROR = "arg_error"


PrivateCandidateStatusWithoutResult = Literal[
    PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED,
    PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED,
    PrivateCandidateStatus.ACCEPTED,
]
PrivateCandidateStatusWithResult = Literal[PrivateCandidateStatus.REJECTED, PrivateCandidateStatus.ARG_ERROR]

_PRIVATE_CANDIDATE_WITHOUT_RESULT_STATUSES: Final = frozenset(literal_values(PrivateCandidateStatusWithoutResult))
_PRIVATE_CANDIDATE_WITH_RESULT_STATUSES: Final = frozenset(literal_values(PrivateCandidateStatusWithResult))


@dataclass(frozen=True, slots=True)
class PrivateCandidateWithoutResult:
    status: PrivateCandidateStatusWithoutResult

    def __post_init__(self) -> None:
        if not isinstance(self.status, PrivateCandidateStatus) or self.status not in _PRIVATE_CANDIDATE_WITHOUT_RESULT_STATUSES:
            raise AuditIntegrityError("Private candidate disposition requires a status without a result")


@dataclass(frozen=True, slots=True)
class PrivateCandidateWithResult:
    status: PrivateCandidateStatusWithResult
    result_canonical: str

    def __post_init__(self) -> None:
        if not isinstance(self.status, PrivateCandidateStatus) or self.status not in _PRIVATE_CANDIDATE_WITH_RESULT_STATUSES:
            raise AuditIntegrityError("Private candidate disposition requires a status with a result")
        if type(self.result_canonical) is not str:
            raise AuditIntegrityError("Private candidate disposition requires an exact string result")


type PrivateCandidateDisposition = PrivateCandidateWithoutResult | PrivateCandidateWithResult

_PRIVATE_CANDIDATE_TERMINAL_STATUSES: Final[frozenset[PrivateCandidateStatus]] = frozenset(
    {PrivateCandidateStatus.ACCEPTED, PrivateCandidateStatus.REJECTED, PrivateCandidateStatus.ARG_ERROR}
)


@dataclass(frozen=True, slots=True)
class PrivatePlannerCandidate:
    """Immutable received candidate; never a public audit or replay carrier."""

    evidence_id: str
    tool_call_id: str
    tool_name: str
    arguments_canonical: str
    authority_arguments_canonical: str | None
    raw_arguments: str
    disposition: PrivateCandidateDisposition = PrivateCandidateWithoutResult(PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED)
    canonicalization_error_class: str | None = None
    admission: AdmittedOperation | None = None

    def __post_init__(self) -> None:
        if self.admission is not None and (
            type(self.admission) is not AdmittedOperation
            or self.admission.tool_name != self.tool_name
            or self.canonicalization_error_class is not None
            or self.disposition.status is PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED
        ):
            raise AuditIntegrityError("Planner candidate does not match its admission")
        if self.canonicalization_error_class is None:
            if type(self.authority_arguments_canonical) is not str:
                raise AuditIntegrityError("Planner candidate requires canonical authority arguments")
        elif self.authority_arguments_canonical is not None or self.disposition.status in (
            PrivateCandidateStatus.ACCEPTED,
            PrivateCandidateStatus.REJECTED,
        ):
            raise AuditIntegrityError("A noncanonical planner candidate cannot supply authority or a validation decision")

    @property
    def status(self) -> str:
        # Private diagnostic evidence requires an exact str, not a StrEnum.
        return self.disposition.status.value

    @property
    def result_canonical(self) -> str | None:
        match self.disposition:
            case PrivateCandidateWithoutResult():
                return None
            case PrivateCandidateWithResult(result_canonical=result):
                return result
            case _ as unreachable:
                assert_never(unreachable)


class ComposerToolFailure(Exception):
    """Recorded tool evidence awaiting an audit-only fatal unwind drain."""

    def __init__(
        self,
        original_exception: Exception | BaseExceptionGroup[BaseException],
        *,
        tool_invocations: tuple[ComposerToolInvocation, ...],
        llm_calls: tuple[ComposerLLMCall, ...],
    ) -> None:
        super().__init__("Composer tool failed before its audit checkpoint.")
        self.original_exception = original_exception
        self.tool_invocations = tool_invocations
        self.llm_calls = llm_calls


class ComposerToolCancellation(asyncio.CancelledError):
    """A child dispatch cancelled before its current batch reached P4."""

    def __init__(
        self,
        original_cancellation: asyncio.CancelledError,
        *,
        tool_invocations: tuple[ComposerToolInvocation, ...],
        llm_calls: tuple[ComposerLLMCall, ...],
    ) -> None:
        super().__init__()
        self.original_cancellation = original_cancellation
        self.tool_invocations = tool_invocations
        self.llm_calls = llm_calls


class BufferingRecorder(
    ComposerToolRecorder,
    ComposerLLMCallRecorder,
    ComposerPlannerAttemptRecorder,
):
    """In-memory buffer for composer audit records and candidate dispositions.

    Used inside :meth:`ComposerServiceImpl._compose_loop`. After Phase 3,
    compose-loop tool rows are committed by
    ``SessionServiceProtocol.persist_compose_turn_async`` inside the loop;
    the route-layer ``tool_invocations`` drain is retained only for older
    non-loop carriers. LLM calls, their exact-once semantic planner attempts,
    and withheld replies still use this buffer as their
    route-persisted staging area. Private candidates retain received arguments
    while their explicit disposition settles. All channels use the same locking
    discipline, and each exposed tuple is an immutable point-in-time snapshot.

    Threading: ``record()`` is safe to call from any thread. The compose
    loop dispatches synchronously to a worker via ``run_sync_in_worker``
    and records from the asyncio event loop, but the lock is cheap
    insurance for any future restructure that spawns parallel workers.
    """

    def __init__(self) -> None:
        self._invocations: list[ComposerToolInvocation] = []
        self._llm_calls: list[ComposerLLMCall] = []
        self._planner_attempts: list[ComposerPlannerAttempt] = []
        self._withheld_replies: list[WithheldReply] = []
        self._visible_tool_events: list[tuple[ComposerToolInvocation, VisibleToolEvent]] = []
        self._private_candidates: list[PrivatePlannerCandidate] = []
        self._private_authorings: dict[str, PrivateToolAuthoring] = {}
        self._lock = threading.Lock()

    def record(self, invocation: ComposerToolInvocation) -> None:
        with self._lock:
            authoring = self._private_authorings.get(invocation.tool_call_id)
            if authoring is not None:
                invocation = replace(invocation, private_authoring=authoring)
            self._invocations.append(invocation)

    def record_private_tool_authoring(self, authoring: PrivateToolAuthoring) -> None:
        """Bind receipt stages before any invocation can escape through unwind."""
        if type(authoring) is not PrivateToolAuthoring:
            raise TypeError("private authoring must be an owned receipt")
        with self._lock:
            previous = self._private_authorings.get(authoring.tool_call_id)
            if previous is not None and (previous.tool_name != authoring.tool_name or previous.raw_arguments != authoring.raw_arguments):
                raise AuditIntegrityError("private authoring changed its received dispatch identity")
            if any(invocation.tool_call_id == authoring.tool_call_id for invocation in self._invocations):
                raise AuditIntegrityError("private authoring changed after its invocation closed")
            self._private_authorings[authoring.tool_call_id] = authoring

    def record_private_candidate(self, candidate: PrivatePlannerCandidate) -> None:
        with self._lock:
            if any(existing.evidence_id == candidate.evidence_id for existing in self._private_candidates):
                raise AuditIntegrityError("planner private candidate identity repeats")
            self._private_candidates.append(candidate)

    def admit_private_candidate(self, evidence_id: str, admission: AdmittedOperation) -> None:
        """Bind a validated terminal proposal before making any domain decision."""
        with self._lock:
            for index, candidate in enumerate(self._private_candidates):
                if candidate.evidence_id == evidence_id:
                    if (
                        candidate.admission is not None
                        or candidate.disposition.status is not PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED
                    ):
                        raise AuditIntegrityError("Expected one admission for the started planner candidate")
                    self._private_candidates[index] = replace(candidate, admission=admission)
                    return
            raise AuditIntegrityError("planner private candidate identity is absent")

    def settle_private_candidate(self, evidence_id: str, *, disposition: PrivateCandidateDisposition) -> None:
        """Advance one candidate along received -> started -> terminal; a terminal record never changes."""
        with self._lock:
            for index, candidate in enumerate(self._private_candidates):
                if candidate.evidence_id == evidence_id:
                    current = candidate.disposition.status
                    if current is PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED:
                        allowed = disposition.status is PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED
                    elif current is PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED:
                        allowed = disposition.status in _PRIVATE_CANDIDATE_TERMINAL_STATUSES
                    else:
                        allowed = False
                    if not allowed:
                        raise AuditIntegrityError("planner private candidate settlement must move received -> started -> terminal")
                    self._private_candidates[index] = replace(candidate, disposition=disposition)
                    return
            raise AuditIntegrityError("planner private candidate identity is absent")

    @property
    def private_candidates(self) -> tuple[PrivatePlannerCandidate, ...]:
        with self._lock:
            return tuple(self._private_candidates)

    def record_llm_call(self, call: ComposerLLMCall, *, provider_custody: ProviderCallCustody | None = None) -> None:
        from elspeth.web.composer.provider_quota import retain_provider_audit

        if not (provider_custody.retain_audit(call) if provider_custody is not None else retain_provider_audit(call)):
            return
        with self._lock:
            self._llm_calls.append(call)

    def record_planner_attempt(self, attempt: ComposerPlannerAttempt) -> None:
        """Append one semantic planner response disposition."""
        with self._lock:
            self._planner_attempts.append(attempt)

    def record_visible_tool_event(self, invocation: ComposerToolInvocation, event: VisibleToolEvent) -> None:
        """Link ordinary visible evidence to the actual recorded invocation."""
        if type(invocation) is not ComposerToolInvocation or type(event) is not VisibleToolEvent:
            raise AuditIntegrityError("Visible tool event lacks nominal invocation custody")
        with self._lock:
            if not any(item is invocation for item in self._invocations) or any(
                item is invocation for item, _event in self._visible_tool_events
            ):
                raise AuditIntegrityError("Visible tool event lacks a unique recorded invocation")
            self._visible_tool_events.append((invocation, event))

    @property
    def visible_tool_events(self) -> tuple[tuple[ComposerToolInvocation, VisibleToolEvent], ...]:
        with self._lock:
            return tuple(self._visible_tool_events)

    def record_withheld_reply(self, origin: WithheldReplyOrigin, content: str) -> None:
        """Stage a model reply its producer will not publish.

        For a producer that holds no session write context (the pipeline
        planner). A blank reply has no words to keep and is not staged; the
        caller that holds the session persists the rest as
        ``composer_withheld_reply`` audit rows.
        """
        if not content.strip():
            return
        with self._lock:
            self._withheld_replies.append(WithheldReply(origin=origin, content=content))

    @property
    def withheld_replies(self) -> tuple[WithheldReply, ...]:
        """Snapshot staged unpublished replies as an immutable tuple."""
        with self._lock:
            return tuple(self._withheld_replies)

    @property
    def invocations(self) -> tuple[ComposerToolInvocation, ...]:
        """Snapshot the current buffer as an immutable tuple."""
        with self._lock:
            return tuple(self._invocations)

    @property
    def llm_calls(self) -> tuple[ComposerLLMCall, ...]:
        """Snapshot the current LLM-call buffer as an immutable tuple."""
        with self._lock:
            return tuple(self._llm_calls)

    @property
    def planner_attempts(self) -> tuple[ComposerPlannerAttempt, ...]:
        """Snapshot semantic planner attempts as an immutable tuple."""
        with self._lock:
            return tuple(self._planner_attempts)

    def resolve_session(self, session_id: str) -> None:
        """Protocol no-op — the in-memory buffer has nothing to flush.

        Implemented to satisfy :class:`ComposerToolRecorder`. The
        web composer's session_id is known at compose() entry, so
        there is no pre-resolution buffer to drain. ``session_id``
        is accepted but ignored.
        """
        del session_id  # explicit unused-arg discard
        return


def _public_llm_call_audit_payload(call: ComposerLLMCall) -> LLMCallPublicRecord:
    record = call.to_dict()
    return {
        "call_id": record["call_id"],
        "model_requested": record["model_requested"],
        "model_returned": record["model_returned"],
        "status": record["status"],
        "finish_reason": record["finish_reason"],
        "prompt_tokens": record["prompt_tokens"],
        "completion_tokens": record["completion_tokens"],
        "total_tokens": record["total_tokens"],
        "cached_prompt_tokens": record["cached_prompt_tokens"],
        "cache_creation_input_tokens": record["cache_creation_input_tokens"],
        "cache_read_input_tokens": record["cache_read_input_tokens"],
        "reasoning_tokens": record["reasoning_tokens"],
        "reasoning_withholds": record["reasoning_withholds"],
        "latency_ms": record["latency_ms"],
        "provider_request_id": record["provider_request_id"],
        "messages_hash": record["messages_hash"],
        "tools_spec_hash": record["tools_spec_hash"],
        "declared_tool_names": record["declared_tool_names"],
        "started_at": record["started_at"],
        "finished_at": record["finished_at"],
        "error_class": record["error_class"],
        "error_message": record["error_message"],
        "temperature": record["temperature"],
        "seed": record["seed"],
        "provider_cost": record["provider_cost"],
        "provider_cost_source": record["provider_cost_source"],
        "pricing_model": record["pricing_model"],
        "max_completion_tokens_requested": record["max_completion_tokens_requested"],
        "planner_policy_hash": record["planner_policy_hash"],
        "planner_call_ordinal": record["planner_call_ordinal"],
        "provider_served": record["provider_served"],
        "tool_contract_dialect": record["tool_contract_dialect"],
        "strict_tool_count": record["strict_tool_count"],
        "request_byte_split": record["request_byte_split"],
        "context_budget": record["context_budget"],
        "rejection_reason_source": record["rejection_reason_source"],
    }


def llm_call_audit_envelope(call: ComposerLLMCall) -> LLMCallAuditEnvelope:
    """Wrap a public-safe LLM call projection in the ``tool_calls`` envelope.

    Provider reasoning artifacts (``reasoning_content``, ``reasoning_details``,
    ``thinking_blocks``) can contain hidden prompt or tool context, so the
    session-visible sidecar exposes only metadata, hashes, usage, cost, and
    bounded error fields.
    """

    return {"_kind": "llm_call_audit", "call": _public_llm_call_audit_payload(call)}


def planner_attempt_audit_envelope(attempt: ComposerPlannerAttempt) -> PlannerAttemptAuditEnvelope:
    """Wrap one value-free semantic planner attempt for durable storage."""
    return {"_kind": "planner_attempt_audit", "attempt": attempt.to_dict()}


def planner_attempt_audit_summary(attempt: ComposerPlannerAttempt) -> str:
    """Render the bounded operator-facing projection of a planner attempt."""
    return json.dumps(
        {
            "_kind": "planner_attempt_audit",
            "ordinal": attempt.ordinal,
            "planner_call_ordinal": attempt.planner_call_ordinal,
            "phase": attempt.phase.value,
            "outcome": attempt.outcome.value,
            "planner_code": attempt.planner_code.value if attempt.planner_code is not None else None,
            "led_to": attempt.led_to.value,
        }
    )


def interleave_planner_audit_records(
    llm_calls: tuple[ComposerLLMCall, ...],
    planner_attempts: tuple[ComposerPlannerAttempt, ...],
) -> tuple[ComposerLLMCall | ComposerPlannerAttempt, ...]:
    """Validate and interleave one physical/logical planner evidence cohort.

    Physical provider failures have no semantic attempt. Every provider
    response, including a malformed response, has exactly one attempt placed
    immediately after its matching LLM-call row. Physical ordinal gaps are
    therefore expected while logical attempt ordinals remain contiguous.
    """
    if type(llm_calls) is not tuple or any(type(call) is not ComposerLLMCall for call in llm_calls):
        raise AuditIntegrityError("planner LLM evidence must be an exact ComposerLLMCall tuple")
    if type(planner_attempts) is not tuple or any(type(attempt) is not ComposerPlannerAttempt for attempt in planner_attempts):
        raise AuditIntegrityError("planner attempt evidence must be an exact ComposerPlannerAttempt tuple")
    if tuple(attempt.ordinal for attempt in planner_attempts) != tuple(range(1, len(planner_attempts) + 1)):
        raise AuditIntegrityError("planner semantic attempt ordinals must be contiguous")
    attempts_by_physical: dict[int, ComposerPlannerAttempt] = {}
    for attempt in planner_attempts:
        if attempt.planner_call_ordinal in attempts_by_physical:
            raise AuditIntegrityError("planner physical call ordinal has multiple semantic attempts")
        attempts_by_physical[attempt.planner_call_ordinal] = attempt
    records: list[ComposerLLMCall | ComposerPlannerAttempt] = []
    observed_physical: set[int] = set()
    previous_physical_ordinal: int | None = None
    expected_semantic_ordinal = 1
    for call in llm_calls:
        planner_call_ordinal = call.planner_call_ordinal
        if planner_call_ordinal is None:
            raise AuditIntegrityError("planner LLM call is missing its physical ordinal")
        if planner_call_ordinal in observed_physical:
            raise AuditIntegrityError("planner LLM physical ordinals must be unique")
        if previous_physical_ordinal is not None and planner_call_ordinal <= previous_physical_ordinal:
            raise AuditIntegrityError("planner LLM physical ordinals must be strictly increasing")
        observed_physical.add(planner_call_ordinal)
        previous_physical_ordinal = planner_call_ordinal
        records.append(call)
        matching_attempt: ComposerPlannerAttempt | None = None
        if planner_call_ordinal in attempts_by_physical:
            matching_attempt = attempts_by_physical[planner_call_ordinal]
        response_received = call.status in {
            ComposerLLMCallStatus.SUCCESS,
            ComposerLLMCallStatus.MALFORMED_RESPONSE,
        }
        if response_received and matching_attempt is None:
            raise AuditIntegrityError("planner semantic response has no planner attempt")
        if not response_received and matching_attempt is not None:
            raise AuditIntegrityError("provider transport failure cannot own a semantic planner attempt")
        if matching_attempt is not None:
            if matching_attempt.ordinal != expected_semantic_ordinal:
                raise AuditIntegrityError("planner response order must match semantic attempt order")
            records.append(matching_attempt)
            expected_semantic_ordinal += 1
    if set(attempts_by_physical) - observed_physical:
        raise AuditIntegrityError("planner attempt references an absent physical call")
    return tuple(records)


# Terminal states that are simply "the turn ended normally". ``stop`` is a
# completed answer; ``tool_calls`` is the ordinary terminal state of every
# healthy iteration of a tool-using loop. Rendering either on the summary
# line would put a badge on every row and train the reader to ignore it.
_ROUTINE_FINISH_REASONS: Final[frozenset[str]] = frozenset({"stop", "tool_calls"})


class _LLMCallAuditSummary(TypedDict):
    _kind: Literal["llm_call_audit"]
    status: str
    model_requested: str
    model_returned: str | None
    total_tokens: int | None
    reasoning_tokens: int | None
    provider_cost: float | None
    finish_reason: NotRequired[str]


def llm_call_audit_summary(call: ComposerLLMCall) -> str:
    """Build the human-facing ``content`` summary for an LLM-call audit row.

    Sibling of :func:`llm_call_audit_envelope`. The envelope is the forensic
    record — complete, but only visible to someone who opens the
    ``tool_calls`` JSON column. This string is what the message-list view
    actually renders, so it carries the short projection an operator reads
    without digging.

    Every drain site that persists an LLM-call audit row
    (``sessions/routes/_helpers._persist_llm_calls`` and
    ``composer/service._persist_pipeline_planner_audit``) builds its
    ``content`` here, so both rows are the same projection.

    Abnormal finish reasons
    -----------------------
    ``finish_reason`` is included **only** when it is present and is not a
    routine terminal state. The gap this closes is operator-facing: a turn
    truncated at the token ceiling (``length``) renders as a half-finished
    answer with nothing saying so, which reads as model flakiness — an
    operator tunes prompts or swaps models when the fix was raising
    ``max_tokens``. ``content_filter`` has the same shape: a provider
    refusal looks like an ELSPETH bug.

    - ``stop`` / ``tool_calls`` are omitted — see
      :data:`_ROUTINE_FINISH_REASONS`.
    - Everything else surfaces, including values we do not recognise:
      unknown is fail-visible, not fail-quiet, because an unrecognised
      provider term is precisely the case nobody has triaged yet.
    - The value is rendered verbatim as recorded — no normalisation, no
      mapping onto a house vocabulary, so the summary and the envelope
      never disagree about what the provider said.
    - ``None`` omits the key entirely rather than emitting ``null``; the
      envelope is where absence is recorded explicitly.

    The key is appended last so a call with no finish reason — and one that
    finished routinely — serialises byte-for-byte as it did before this
    projection carried the field at all.

    This is presentation only. An abnormal finish reason is now *visible*;
    it is never fatal, and no control flow keys off it.
    """
    summary: _LLMCallAuditSummary = {
        "_kind": "llm_call_audit",
        "status": call.status.value,
        "model_requested": call.model_requested,
        "model_returned": call.model_returned,
        "total_tokens": call.total_tokens,
        "reasoning_tokens": call.reasoning_tokens,
        "provider_cost": call.provider_cost,
    }
    finish_reason = call.finish_reason
    if finish_reason is not None and finish_reason not in _ROUTINE_FINISH_REASONS:
        summary["finish_reason"] = finish_reason
    return json.dumps(summary)


# ---------------------------------------------------------------------------
# Per-dispatch audit envelope.
# Hoisted from web/composer/service.py so the helper :func:`dispatch_with_audit`
# below can construct invocations directly. The names DispatchAudit /
# begin_dispatch / finish_* (no leading underscore) reflect that these are now
# the public seam other compose-loop sites import — service.py imports them
# alongside the helper. The leading-underscore aliases (_DispatchAudit etc.)
# remain available as private re-exports for any future callsite that wants to
# preserve the old name.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DispatchAudit:
    """Per-call timing + canonical-arguments envelope for the audit trail.

    Captured at the start of every dispatch branch in
    :meth:`ComposerServiceImpl._compose_loop` so each branch's invocation
    record carries consistent ``started_at`` / ``arguments_canonical`` /
    ``version_before`` regardless of which path the call ultimately
    follows. The branch-specific finalizers (``finish_*``) read fields
    from here to construct the final :class:`ComposerToolInvocation`.

    ``strict_sent`` and ``wire_conformant`` are the wire facts the caller
    knew before dispatch (see :class:`ComposerToolInvocation`); every
    finalizer copies them onto the invocation. ``None`` means unknown or not
    applicable. ``sent_field_count`` is copied by :func:`finish_arg_error` only.
    """

    tool_call_id: str
    tool_name: str
    arguments_canonical: str
    arguments_hash: str
    version_before: int
    started_at: datetime
    started_ns: int
    actor: str
    authority_arguments_canonical: str | None = None
    authority_arguments_hash: str | None = None
    strict_sent: bool | None = None
    wire_conformant: bool | None = None
    admission: AdmissionCapture | None = None
    sent_field_count: int | None = None

    @property
    def operation(self) -> AdmittedOperation | None:
        return self.admission.operation if self.admission is not None else None

    @property
    def retry_hash(self) -> str:
        """Compare admitted meaning, retaining received evidence for pre-binding refusals."""
        operation = self.operation
        return operation.digest if operation is not None else self.arguments_hash

    @property
    def binding_arguments_hash(self) -> str:
        """Return the semantic binding when this dispatch defines one."""
        return self.authority_arguments_hash or self.arguments_hash


def begin_dispatch(
    tool_call_id: str,
    tool_name: str,
    arguments: DispatchArguments,
    *,
    version_before: int,
    actor: str,
    strict_sent: bool | None = None,
    wire_conformant: bool | None = None,
    admission: AdmissionCapture | None = None,
) -> DispatchAudit:
    """Open a per-call audit envelope.

    ``arguments`` are the custody-safe arguments of the call, or a record
    that says why it has none. Text that was never decoded is recorded
    bounded, so the trail still shows what the LLM tried; it defines no
    authority binding.

    ``strict_sent`` / ``wire_conformant`` are the caller's wire facts for
    this call. Callers that sent no wire schema leave the ``None`` defaults;
    the compose loop passes them.
    """
    wire = arguments.to_wire()
    canon, h = canonical_json_and_hash(wire)
    authority_canon, authority_hash = (
        canonical_json_and_hash(project_composer_authority_payload(wire))
        if tool_name == "set_pipeline" and type(arguments) is not UndecodedCallText
        else (None, None)
    )
    return DispatchAudit(
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        arguments_canonical=canon,
        arguments_hash=h,
        version_before=version_before,
        started_at=datetime.now(UTC),
        started_ns=time.monotonic_ns(),
        actor=actor,
        authority_arguments_canonical=authority_canon,
        authority_arguments_hash=authority_hash,
        admission=admission,
        strict_sent=strict_sent,
        wire_conformant=wire_conformant,
        sent_field_count=sent_field_count(arguments),
    )


def begin_dispatch_or_arg_error(
    tool_call_id: str,
    tool_name: str,
    arguments: DispatchArguments,
    *,
    version_before: int,
    actor: str,
    strict_sent: bool | None = None,
    wire_conformant: bool | None = None,
    admission: AdmissionCapture | None = None,
) -> tuple[DispatchAudit, BaseException | None]:
    """Open an audit envelope without letting malformed args bypass audit.

    ``json.loads`` accepts non-standard constants like ``NaN`` and
    ``Infinity``. The canonicalizer rejects those values, which is
    correct, but that rejection can happen before the compose loop has an
    audit row. This helper mirrors the standalone MCP path: store a
    canonical sentinel for the arguments, return the canonicalization
    exception to the caller, and let the caller record ARG_ERROR.
    """
    try:
        return (
            begin_dispatch(
                tool_call_id,
                tool_name,
                arguments,
                version_before=version_before,
                actor=actor,
                strict_sent=strict_sent,
                wire_conformant=wire_conformant,
                admission=admission,
            ),
            None,
        )
    except (ValueError, TypeError) as exc:
        # Undecoded text has no top-level keys of its own to name.
        sentinel = build_canonicalization_sentinel(
            exc,
            None if type(arguments) is UndecodedCallText else arguments.to_wire(),
        )
        sentinel_canonical, sentinel_hash = canonical_json_and_hash(sentinel)
        return (
            DispatchAudit(
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                arguments_canonical=sentinel_canonical,
                arguments_hash=sentinel_hash,
                version_before=version_before,
                started_at=datetime.now(UTC),
                started_ns=time.monotonic_ns(),
                actor=actor,
                strict_sent=strict_sent,
                wire_conformant=wire_conformant,
                sent_field_count=sent_field_count(arguments),
            ),
            exc,
        )


def rebind_dispatch_arguments(
    audit: DispatchAudit,
    arguments: CustodySafeArguments,
) -> DispatchAudit:
    """Bind an open dispatch envelope to final custody-safe arguments.

    Timing, actor, tool identity, and version snapshot remain those captured
    before validation.  Only the authority-bearing argument canonicalization
    changes, before custody I/O or any durable proposal write occurs.
    """
    wire = arguments.to_wire()
    arguments_canonical, arguments_hash = canonical_json_and_hash(wire)
    authority_canonical, authority_hash = (
        canonical_json_and_hash(project_composer_authority_payload(wire)) if audit.tool_name == "set_pipeline" else (None, None)
    )
    return replace(
        audit,
        arguments_canonical=arguments_canonical,
        arguments_hash=arguments_hash,
        authority_arguments_canonical=authority_canonical,
        authority_arguments_hash=authority_hash,
    )


def finish_success(
    audit: DispatchAudit,
    *,
    result_payload: Mapping[str, Any],
    version_after: int,
    cache_hit: bool = False,
    staged_proposal_id: UUID | None = None,
    refused_before_admission: bool = False,
) -> ComposerToolInvocation:
    """Record a completed ToolResult, including a domain refusal.

    ``refused_before_admission`` states that the caller refused the call
    before it opened an attempt. Such a record has no admitted operation.
    """
    success = result_payload["success"]
    if type(success) is not bool:
        raise TypeError("Completed tool result success must be a bool")
    status = ComposerToolStatus.SUCCESS if success else ComposerToolStatus.FAILED
    return _finish_completed(
        audit,
        result_payload=result_payload,
        status=status,
        version_after=version_after,
        cache_hit=cache_hit,
        staged_proposal_id=staged_proposal_id,
        refused_before_admission=refused_before_admission,
    )


def finish_advisor_disposition(
    audit: DispatchAudit,
    *,
    result_payload: object,
    version_after: int,
) -> ComposerToolInvocation:
    """Record a manual advisor hint disposition, not a ToolResult."""
    if audit.tool_name != "request_advisor_hint" or type(result_payload) is not dict or "success" in result_payload:
        raise TypeError("Advisor disposition must use the advisor envelope, without a ToolResult success field")
    return _finish_completed(
        audit, result_payload=result_payload, status=ComposerToolStatus.SUCCESS, version_after=version_after, cache_hit=False
    )


def _finish_completed(
    audit: DispatchAudit,
    *,
    result_payload: object,
    status: ComposerToolStatus,
    version_after: int,
    cache_hit: bool,
    staged_proposal_id: UUID | None = None,
    refused_before_admission: bool = False,
) -> ComposerToolInvocation:
    """Record a handler return with the completed operation's outcome.

    A completed refusal has ``success=False`` and retains its exact
    result and revision. This is distinct from a rejected argument, an
    exception, or cancellation. Advisor hint envelopes without a
    ToolResult success field retain their own disposition vocabulary.

    Crash-on-anomaly (no sentinel fallback)
    ---------------------------------------
    ``result_payload`` is the completed handler output of a composer tool
    handler (``ToolResult.to_dict()`` — our own code). It is a
    first-party authored value, so a non-finite float or non-serializable
    type here means one of our handlers produced un-canonicalizable
    output: a bug in our code, not malformed external data. Per the trust
    model, ``canonical_json`` / ``stable_hash`` on our own dispatch output
    is a Tier-1-equivalent act — it crashes on anomaly rather than
    substituting a degraded sentinel and reporting SUCCESS (which would
    launder our bug into a clean-looking audit row). The audit record is
    still guaranteed: :func:`dispatch_with_audit`'s ``finally`` clause
    catches the raise, records PLUGIN_CRASH, and re-raises — so the
    failure surfaces loudly *with* an audit row, not silently. (Contrast
    the ARG_ERROR path, where the composer-LLM authors the tool
    *arguments* — genuinely Tier-3 — and
    :func:`build_canonicalization_sentinel` does produce a bounded
    sentinel rather than crash.)

    Pydantic normalization (elspeth-281f259235 fix)
    -----------------------------------------------
    Before canonicalization, ``result_payload`` is run through
    :func:`_normalize_audit_payload` which converts any nested Pydantic
    ``BaseModel`` instances to plain dicts. Discovery tool results
    (``list_sources``, ``list_transforms``, ``list_sinks``,
    ``get_plugin_schema``) carry ``PluginSummary`` / ``PluginSchemaInfo``
    instances on ``ToolResult.data``; without this step canonicalization
    would reject the ``BaseModel`` and crash the success path on output
    that is in fact legitimate — normalization keeps well-formed handler
    results canonicalizable so only genuine anomalies trip the crash.
    """
    if audit.operation is None and (
        status is ComposerToolStatus.SUCCESS or not (refused_before_admission or (audit.admission is not None and audit.admission.refused))
    ):
        raise FrameworkBugError("A completed tool call must record the operation it was admitted as")
    normalized = _normalize_audit_payload(result_payload)
    # ``result_payload`` is the completed output of a composer tool handler —
    # ``ToolResult.to_dict()`` (our own code building structured catalog/state
    # data). It is a first-party authored value, not an external-origin one: the
    # composer-LLM authors tool *arguments* (handled on the ARG_ERROR path), never
    # the handler's *result*. A non-finite float or non-serializable object here
    # therefore means one of our handlers produced un-canonicalizable output —
    # a bug in our code, not malformed external data. Per the trust model,
    # ``canonical_json`` on our own dispatch output is a Tier-1-equivalent act:
    # crash on anomaly rather than substituting a degraded sentinel and reporting
    # SUCCESS, which would launder our bug into a clean-looking audit row.
    canon, result_hash = canonical_json_and_hash(normalized)
    return ComposerToolInvocation(
        tool_call_id=audit.tool_call_id,
        tool_name=audit.tool_name,
        arguments_canonical=audit.arguments_canonical,
        arguments_hash=audit.arguments_hash,
        result_canonical=canon,
        result_hash=result_hash,
        status=status,
        error_class=None,
        error_message=None,
        version_before=audit.version_before,
        version_after=version_after,
        started_at=audit.started_at,
        finished_at=datetime.now(UTC),
        latency_ms=(time.monotonic_ns() - audit.started_ns) // 1_000_000,
        actor=audit.actor,
        cache_hit=cache_hit,
        staged_proposal_id=str(staged_proposal_id) if staged_proposal_id is not None else None,
        authority_arguments_canonical=audit.authority_arguments_canonical,
        authority_arguments_hash=audit.authority_arguments_hash,
        admission=audit.operation,
        strict_sent=audit.strict_sent,
        wire_conformant=audit.wire_conformant,
    )


def finish_arg_error(
    audit: DispatchAudit,
    *,
    error_class: str,
    error_category: ToolArgumentErrorCategory,
    error_message: str,
    error_payload: Mapping[str, Any] | None = None,
) -> ComposerToolInvocation:
    """Build an ARG_ERROR invocation record.

    ``error_class`` is the name of the exception class raised (or
    constructed) at the calling site; ``error_category`` is its closed
    :class:`ToolArgumentErrorCategory`.

    ``error_message`` is already-redacted at the dispatch boundary —
    callers MUST pass safe-by-construction text (``ToolArgumentError.args[0]``,
    a known schema-failure summary, or a class-name-only fallback).

    ``error_payload``, when supplied, is canonicalized into
    ``result_canonical`` so the audit trail records what was sent back
    to the LLM. Pre-dispatch ARG_ERROR sites pass a structured dict
    that mirrors the ``role=tool`` content the LLM saw.

    ``version_after = None`` — ARG_ERROR means the dispatch did not
    complete (the handler either was never reached or raised before
    producing a result). Aligned with the standalone MCP recorder
    (``server.py:call_tool``) so a Tier-1 verifier can apply a single
    invariant: "version_after is None on paths that did not complete".
    """
    normalized_error_payload = _normalize_audit_payload(error_payload) if error_payload is not None else None
    result_canonical, result_hash = (
        canonical_json_and_hash(normalized_error_payload) if normalized_error_payload is not None else (None, None)
    )
    return ComposerToolInvocation(
        tool_call_id=audit.tool_call_id,
        tool_name=audit.tool_name,
        arguments_canonical=audit.arguments_canonical,
        arguments_hash=audit.arguments_hash,
        result_canonical=result_canonical,
        result_hash=result_hash,
        status=ComposerToolStatus.ARG_ERROR,
        error_class=error_class,
        error_message=error_message,
        version_before=audit.version_before,
        version_after=None,
        started_at=audit.started_at,
        finished_at=datetime.now(UTC),
        latency_ms=(time.monotonic_ns() - audit.started_ns) // 1_000_000,
        actor=audit.actor,
        authority_arguments_canonical=audit.authority_arguments_canonical,
        authority_arguments_hash=audit.authority_arguments_hash,
        admission=audit.operation,
        strict_sent=audit.strict_sent,
        wire_conformant=audit.wire_conformant,
        error_category=error_category,
        sent_field_count=audit.sent_field_count,
    )


def finish_cancelled(
    audit: DispatchAudit,
    *,
    exc: asyncio.CancelledError,
) -> ComposerToolInvocation:
    """Build a CANCELLED invocation with a closed, value-free reason code.

    ``Task.cancel(message)`` carries its message through
    :class:`asyncio.CancelledError`. The message is an external value at this
    audit boundary, so only coordinator-authored codes from the closed set are
    persisted; arbitrary text falls back to the generic ``cancelled`` code.
    """
    reason = "cancelled"
    if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in _CANCELLATION_REASON_CODES:
        reason = exc.args[0]
    return ComposerToolInvocation(
        tool_call_id=audit.tool_call_id,
        tool_name=audit.tool_name,
        arguments_canonical=audit.arguments_canonical,
        arguments_hash=audit.arguments_hash,
        result_canonical=None,
        result_hash=None,
        status=ComposerToolStatus.CANCELLED,
        error_class="CancelledError",
        error_message=reason,
        version_before=audit.version_before,
        version_after=None,
        started_at=audit.started_at,
        finished_at=datetime.now(UTC),
        latency_ms=(time.monotonic_ns() - audit.started_ns) // 1_000_000,
        actor=audit.actor,
        authority_arguments_canonical=audit.authority_arguments_canonical,
        authority_arguments_hash=audit.authority_arguments_hash,
        admission=audit.operation,
        strict_sent=audit.strict_sent,
        wire_conformant=audit.wire_conformant,
    )


def finish_plugin_crash(
    audit: DispatchAudit,
    *,
    exc: BaseException,
) -> ComposerToolInvocation:
    """Build a PLUGIN_CRASH invocation record.

    ``error_message`` is the class name only — plugin exception
    messages can carry secrets, DB URLs, filesystem paths. The full
    cause chain remains on ``__cause__`` for ASGI / server-log
    machinery; this record is for the audit trail, which is
    operator-readable.

    Accepts ``BaseException`` (not just ``Exception``) so the helper
    can record the narrow re-raise classes (``AssertionError``,
    ``MemoryError``, ``RecursionError``, ``SystemError``) before
    propagating. Constructing a frozen dataclass from pre-captured
    scalar fields is not poisoned-memory work — the audit envelope
    was opened before the crash, the version snapshot and timing
    are already in hand, and writing the record is a single in-memory
    list append.
    """
    from elspeth.web.composer.private_diagnostic_facts import capture_failure_facts

    cls_name = type(exc).__name__
    return ComposerToolInvocation(
        tool_call_id=audit.tool_call_id,
        tool_name=audit.tool_name,
        arguments_canonical=audit.arguments_canonical,
        arguments_hash=audit.arguments_hash,
        result_canonical=None,
        result_hash=None,
        status=ComposerToolStatus.PLUGIN_CRASH,
        error_class=cls_name,
        error_message=cls_name,
        private_failure=capture_failure_facts(exc),
        version_before=audit.version_before,
        version_after=None,
        started_at=audit.started_at,
        finished_at=datetime.now(UTC),
        latency_ms=(time.monotonic_ns() - audit.started_ns) // 1_000_000,
        actor=audit.actor,
        authority_arguments_canonical=audit.authority_arguments_canonical,
        authority_arguments_hash=audit.authority_arguments_hash,
        admission=audit.operation,
        strict_sent=audit.strict_sent,
        wire_conformant=audit.wire_conformant,
    )


# ---------------------------------------------------------------------------
# Structural dispatch helper.
# ---------------------------------------------------------------------------


class AuditedDispatchResult(Protocol):
    """What a dispatched handler returns: a result that states its own audit payload."""

    def to_dict(self) -> ToolResultPayload | AdmittedDiscoveryPayload: ...


@dataclass(frozen=True, slots=True)
class DispatchOutcome[ResultT: AuditedDispatchResult]:
    """Outcome of a completed dispatch, including a domain refusal.

    The helper :func:`dispatch_with_audit` returns this when
    ``do_dispatch`` returns normally. It carries the handler's result
    plus the post-dispatch state-version so the caller can advance
    its loop-local ``state`` reference and continue.

    ARG_ERROR and PLUGIN_CRASH paths re-raise instead of returning;
    the caller catches those in narrowed except blocks (just like
    today, but the audit record is already written).

    ``result`` has the type ``do_dispatch`` returns (a ``ToolResult`` for
    ``execute_tool``), so the caller reads it without a cast.
    """

    result: ResultT
    version_after: int


# The closed message an ARG_ERROR row records for a credential refusal at
# dispatch. It names the refusal and holds nothing from the arguments.
CREDENTIAL_REFUSAL_ERROR_MESSAGE: Final[str] = "credential_material_rejected"


async def dispatch_with_audit[ResultT: AuditedDispatchResult](
    *,
    recorder: ComposerToolRecorder,
    audit: DispatchAudit,
    do_dispatch: Callable[[], Awaitable[ResultT]],
    version_after_provider: Callable[[ResultT], int],
    arg_error_payload_factory: Callable[[ToolArgumentError], Mapping[str, Any]],
) -> DispatchOutcome[ResultT]:
    """Run a tool dispatch under the audit envelope.

    Structural guarantee: this helper performs **exactly one**
    ``recorder.record(...)`` call per dispatch, in a ``finally`` clause
    that runs regardless of which path the dispatch took — including
    ``BaseException`` subclasses (``asyncio.CancelledError``,
    ``SystemExit``, ``KeyboardInterrupt``, ``GeneratorExit``) that the
    typed except handlers do not catch. This mirrors the
    ``try/finally`` shape used by ``composer_mcp/server.py:call_tool``
    and ``AuditedLLMClient.chat_completion``: every code path that
    enters the dispatch envelope leaves an audit record before
    propagating.

    Paths
    -----
    SUCCESS / FAILED
        ``do_dispatch`` returned a completed result. The ``finally`` clause
        records its operation outcome and post-dispatch revision via
        :func:`finish_success`. If
        :func:`finish_success` raises while canonicalizing first-party
        handler output (a bug producing un-canonicalizable data), the
        ``finally`` clause records PLUGIN_CRASH and re-raises — the
        failure cannot bypass audit. Returns :class:`DispatchOutcome`.

    ARG_ERROR
        ``do_dispatch`` raised :class:`ToolArgumentError`. The except
        block captures the exception and the structured
        ``error_payload`` from ``arg_error_payload_factory`` (which the
        caller uses to also produce the LLM-facing tool message); the
        ``finally`` clause records ARG_ERROR via
        :func:`finish_arg_error` and the exception re-raises so the
        caller's ``except ToolArgumentError`` block runs the
        LLM-message-append branch unchanged. If feedback construction
        fails, the escaping exception determines the audit status instead.

    ARG_ERROR (credential refusal)
        ``do_dispatch`` raised :class:`CredentialMaterialRefused`: the
        dispatcher's credential scan refused the model's arguments before
        any handler ran. The ``finally`` clause records ARG_ERROR with
        :attr:`ToolArgumentErrorCategory.CREDENTIAL_MATERIAL` and a closed
        message, so storage keeps no argument value, and the refusal
        re-raises for the caller to end the turn.

    PLUGIN_CRASH (narrow re-raise)
        ``do_dispatch`` raised one of
        ``(AssertionError, MemoryError, RecursionError, SystemError)``.
        These were originally re-raised WITHOUT an audit record because
        the implementer worried about poisoned-memory work. That worry
        was misjudged: the audit envelope is already populated with
        pre-captured scalars (``audit`` is frozen), and constructing
        a :class:`ComposerToolInvocation` from those scalars plus
        ``type(exc).__name__`` is pure scalar work. The except block
        captures the exception; the ``finally`` clause records
        :class:`ComposerToolStatus.PLUGIN_CRASH` before the exception
        propagates. Closes blocker B2 from the panel review (2026-05-04).

    PLUGIN_CRASH (general)
        ``do_dispatch`` raised any other ``Exception`` subclass. Same
        pattern: capture in except, record in ``finally``, propagate
        so the caller's ``except Exception`` block can wrap with
        :meth:`ComposerPluginCrashError.capture`.

    CANCELLED / PLUGIN_CRASH (BaseException)
        ``do_dispatch`` raised an exception that does NOT inherit from
        ``Exception``. The ``finally`` clause detects the propagating
        exception via :func:`sys.exc_info`. It records
        :class:`asyncio.CancelledError` as CANCELLED with a bounded reason
        code, because coordinator cancellation is not a plugin defect. It
        records ``SystemExit``, ``KeyboardInterrupt``, and ``GeneratorExit``
        as PLUGIN_CRASH. In both cases the exception keeps propagating. The audit
        invariant — "if it's not recorded, it didn't happen" — now
        holds even at interpreter-shutdown boundaries; the in-memory
        list append is safe even if the persistence layer never gets
        the chance to flush.

    Args:
        recorder: the active :class:`ComposerToolRecorder` (typically a
            :class:`BufferingRecorder` in the web composer).
        audit: the open audit envelope from :func:`begin_dispatch`.
        do_dispatch: an async callable that performs the actual handler
            call (e.g. ``await run_sync_in_worker(execute_tool, ...)``).
        version_after_provider: extracts the post-dispatch state version
            from the handler's return value. The compose loop knows the
            shape (``ToolResult.updated_state.version``); the helper
            accepts a callback rather than coupling to that type.
        arg_error_payload_factory: builds the structured ``error_payload``
            recorded into ``result_canonical`` on the ARG_ERROR path so
            the audit row mirrors the LLM-facing tool message.

    Returns:
        :class:`DispatchOutcome` carrying the handler result and the
        captured ``version_after``.

    Raises:
        ``ToolArgumentError``: re-raised after recording ARG_ERROR.
        ``CredentialMaterialRefused``: re-raised after recording ARG_ERROR.
        ``AssertionError``/``MemoryError``/``RecursionError``/``SystemError``:
            re-raised after recording PLUGIN_CRASH.
        ``Exception`` (other classes): re-raised after recording PLUGIN_CRASH.
        ``asyncio.CancelledError``: propagates after the ``finally`` clause
            records CANCELLED via :func:`sys.exc_info`.
        Other ``BaseException`` subclasses (``SystemExit``,
            ``KeyboardInterrupt``, ``GeneratorExit``): propagate after the
            ``finally`` clause records PLUGIN_CRASH.
    """
    # The dispatch path controls the finally branch. The completed arm
    # selects SUCCESS or FAILED from the serialized operation result.
    # If neither branch has a disposition on finally entry, recover the
    # propagating exception via ``sys.exc_info``.
    status: ComposerToolStatus | None = None
    completed: DispatchOutcome[ResultT] | None = None
    arg_error_exc: ToolArgumentError | None = None
    arg_error_payload: Mapping[str, Any] | None = None
    credential_refusal: CredentialMaterialRefused | None = None
    crash_exc: BaseException | None = None
    try:
        try:
            result = await do_dispatch()
        except ToolArgumentError as exc:
            # ARG_ERROR dispatch site — handler raised at the Tier-3
            # boundary. The redaction discipline (class-name + safe
            # args[0]) is enforced by ToolArgumentError's
            # safe-by-construction message: see the ToolArgumentError
            # docstring in protocol.py. Capture here; record in finally.
            # Commit the refusal only after projection succeeds. Otherwise
            # finally records the escaping failure with its original context.
            arg_error_payload = arg_error_payload_factory(exc)
            arg_error_exc = exc
            status = ComposerToolStatus.ARG_ERROR
            raise
        except CredentialMaterialRefused as refused:
            # The dispatcher's credential scan, not a plugin fault. Capture
            # here; record a value-free ARG_ERROR in finally.
            status = ComposerToolStatus.ARG_ERROR
            credential_refusal = refused
            raise
        except (AssertionError, MemoryError, RecursionError, SystemError) as narrow_exc:
            # Narrow re-raise — capture for finally. The audit envelope
            # is already populated with pre-captured scalars; building
            # the invocation does not touch poisoned memory or
            # invariant-broken state. Closes B2: the prior bare
            # ``raise`` here exited the compose loop with an unrecorded
            # dispatch — an audit hole on the most invariant-critical
            # class of failure.
            status = ComposerToolStatus.PLUGIN_CRASH
            crash_exc = narrow_exc
            raise
        except Exception as plugin_exc:
            # General PLUGIN_CRASH path — caller wraps with
            # ComposerPluginCrashError.capture(...) which threads the
            # recorder buffer through to the route handler.
            status = ComposerToolStatus.PLUGIN_CRASH
            crash_exc = plugin_exc
            raise

        # Completed path. The final recorder.record(...) lives in
        # ``finally`` for structural symmetry; here we only capture the
        # handler result and post-dispatch version. If ``finish_success``
        # raises while canonicalizing first-party handler output, the
        # ``finally`` clause records PLUGIN_CRASH and re-raises (see the
        # try/except around finish_success below), so a canonicalization
        # failure cannot skip the audit record.
        completed = DispatchOutcome(result=result, version_after=version_after_provider(result))
        return completed
    finally:
        # Single record point — fires on every exit, including
        # BaseException subclasses (CancelledError, SystemExit,
        # KeyboardInterrupt, GeneratorExit) that the typed except
        # handlers above do not catch. We reconstruct the exception via
        # sys.exc_info() and record CANCELLED for coordinator cancellation
        # or PLUGIN_CRASH for other BaseException subclasses before it leaves.
        if status is None and completed is None:
            current_exc = sys.exc_info()[1]
            if current_exc is None:
                raise RuntimeError("dispatch_with_audit: no completed result or propagating exception")
            if isinstance(current_exc, asyncio.CancelledError):
                recorder.record(finish_cancelled(audit, exc=current_exc))
            else:
                recorder.record(finish_plugin_crash(audit, exc=current_exc))
        elif completed is not None:
            if completed.version_after is None:
                raise RuntimeError("dispatch_with_audit: completed dispatch has no version_after")
            try:
                invocation = finish_success(
                    audit,
                    result_payload=_result_to_audit_payload(completed.result),
                    version_after=completed.version_after,
                )
            except Exception as exc:
                recorder.record(finish_plugin_crash(audit, exc=exc))
                raise
            recorder.record(invocation)
        elif status is ComposerToolStatus.ARG_ERROR and credential_refusal is not None:
            recorder.record(
                finish_arg_error(
                    audit,
                    error_class=type(credential_refusal).__name__,
                    error_category=ToolArgumentErrorCategory.CREDENTIAL_MATERIAL,
                    error_message=CREDENTIAL_REFUSAL_ERROR_MESSAGE,
                )
            )
        elif status is ComposerToolStatus.ARG_ERROR:
            if arg_error_exc is None:
                raise RuntimeError("dispatch_with_audit: ARG_ERROR status with no captured exception")
            safe_message = arg_error_exc.args[0] if arg_error_exc.args else "tool argument error"
            recorder.record(
                finish_arg_error(
                    audit,
                    error_class=type(arg_error_exc).__name__,
                    error_category=arg_error_exc.category,
                    error_message=str(safe_message),
                    error_payload=arg_error_payload,
                )
            )
        else:  # ComposerToolStatus.PLUGIN_CRASH (typed handlers)
            if crash_exc is None:
                raise RuntimeError("dispatch_with_audit: PLUGIN_CRASH status with no captured exception")
            recorder.record(finish_plugin_crash(audit, exc=crash_exc))


def _result_to_audit_payload(result: AuditedDispatchResult) -> Mapping[str, Any]:
    """Coerce a handler result into the canonicalizable audit payload.

    The compose-loop's tool handler returns a ``ToolResult`` dataclass
    that exposes ``to_dict()``. The helper is callback-driven and
    doesn't import the concrete type, but it does need a ``Mapping``
    for :func:`finish_success`. A ``to_dict`` attribute is the canonical
    seam the compose loop already used at the earlier success site
    (``recorder.record(_finish_success(audit, result_payload=result.to_dict(), ...))``).

    If ``result`` is already a ``Mapping`` (e.g. tests passing a dict
    directly), pass through. Anything else without ``to_dict`` is a
    callsite contract violation and crashes loud — exactly the
    offensive-programming discipline the project prefers.
    """
    if isinstance(result, Mapping):
        return result
    to_dict = result.to_dict
    payload = to_dict()
    if not isinstance(payload, Mapping):
        raise TypeError(f"dispatch_with_audit: result.to_dict() returned {type(payload).__name__}, expected Mapping")
    return payload


# Pydantic ``__cause__`` canonicalization for ARG_ERROR (spec §4.2.6).


_MAX_PYDANTIC_CAUSE_ERRORS = 8
_MAX_PYDANTIC_CAUSE_LOC_DEPTH = 4
_SAFE_PYDANTIC_CAUSE_LOC_FIELDS = frozenset(
    {
        "affected_node_id",
        "blob_id",
        "branches",
        "condition",
        "content",
        "count",
        "description",
        "edge_type",
        "edges",
        "expected_output_count",
        "filename",
        "fork_to",
        "from_node",
        "id",
        "inline_blob",
        "input",
        "kind",
        "label",
        "llm_draft",
        "merge",
        "metadata",
        "mime_type",
        "name",
        "node",
        "node_id",
        "node_type",
        "nodes",
        "on_error",
        "on_success",
        "on_validation_failure",
        "on_write_failure",
        "option_key",
        "options",
        "output_mode",
        "outputs",
        "patch",
        "plugin",
        "policy",
        "predecessor_id",
        "routes",
        "sink_name",
        "source",
        "source_name",
        "sources",
        "successor_id",
        "target",
        "target_id",
        "timeout_seconds",
        "to_node",
        "trigger",
        "user_term",
    }
)
# The fixed message per closed validation code. Shared by the pydantic
# canonicaliser below and the S-gate violation renderer, so the model reads
# one vocabulary whichever gate rejected the call.
VALIDATION_ERROR_MESSAGES: Final[Mapping[CanonicalValidationCode, str]] = MappingProxyType(
    {
        "invalid": "Validation failed",
        "invalid_choice": "Value is not an allowed choice",
        "invalid_type": "Value has invalid type",
        "invalid_value": "Value is invalid",
        "missing": "Required value is missing",
        "out_of_bounds": "Value is outside allowed bounds",
        "unexpected": "Unexpected value",
        "truncated": f"Validation produced more than {_MAX_PYDANTIC_CAUSE_ERRORS} errors",
    }
)

_CANONICAL_VALIDATION_CODES: Final = frozenset(literal_values(CanonicalValidationCode))


def _is_canonical_validation_code(code: str) -> TypeIs[CanonicalValidationCode]:
    return code in _CANONICAL_VALIDATION_CODES


def _canonical_validation_diagnostic(loc: Iterable[str], code: CanonicalValidationCode) -> CanonicalValidationDiagnostic:
    return {"loc": list(loc), "msg": VALIDATION_ERROR_MESSAGES[code], "type": code}


def canonicalize_pydantic_cause(exc: BaseException | None) -> list[CanonicalValidationDiagnostic] | None:
    """Canonicalize a Pydantic ``ValidationError`` chained on ``__cause__``.

    F2 disposition (spec §4.2.6): promoted-handler ``ToolArgumentError``
    sites raise ``from pydantic.ValidationError``. The chained
    ``ValidationError`` carries field-name detail (``loc``/``msg``/``type``)
    that is auditably valuable for recovery flows in Phase 3+, but
    ``ValidationError.errors()`` also exposes ``input``/``url``/``ctx``
    fields that are leak vectors — ``input`` is the rejected value
    verbatim (Tier-3, secret-bearing), ``url`` is a Pydantic docs URL
    with no audit value, and ``ctx`` may carry the rejected value in
    its context dict.

    This helper produces a closed, bounded projection. Raw Pydantic
    locations, messages, and type strings are all Tier-3 values:
    validators can embed rejected values in messages and typed mappings
    can place user-controlled keys in locations. The projection therefore
    emits only closed schema-owned field names or generic path tokens,
    fixed error codes, and fixed messages. At most eight errors and four
    location components per error survive.

    Behaviour
    ---------
    - ``exc is None`` → ``None`` (no chained cause to canonicalize).
    - ``exc`` is not a ``pydantic.ValidationError`` → ``None`` (the
      helper opts out cleanly so non-Pydantic causes don't synthesize
      empty audit fields).
    - ``exc.errors()`` returns empty (shouldn't happen for a real
      ValidationError but defensively) → ``None`` (recording
      ``validation_errors: []`` has no audit value; the absence of the
      key is the signal).
    - More than eight errors → one fixed ``truncated`` diagnostic,
      selected via ``error_count()`` without materializing ``errors()``.
    - Otherwise → at most eight closed diagnostic dictionaries.

    Tier discipline
    ---------------
    Pydantic's ``__cause__`` is a Tier-3 boundary input. This helper sits
    at the Tier-3 → Tier-1 audit-record boundary, so the defensive closed
    projection is the correct discipline. ``exc.errors()`` itself is not
    wrapped in a
    ``try/except`` — if Pydantic's own ``errors()`` raises, that is a
    Pydantic-internal bug and must propagate (offensive programming).
    """
    if exc is None:
        return None
    if not isinstance(exc, ValidationError):
        return None
    error_count = exc.error_count()
    if error_count == 0:
        return None
    if error_count > _MAX_PYDANTIC_CAUSE_ERRORS:
        return [_canonical_validation_diagnostic((), "truncated")]
    raw_errors = exc.errors()
    if not raw_errors:
        return None

    def error_code(raw_type: object) -> CanonicalValidationCode:
        value = raw_type if type(raw_type) is str and len(raw_type) <= 128 else ""
        if value == "missing":
            return "missing"
        if value == "extra_forbidden":
            return "unexpected"
        if value in {"enum", "literal_error"}:
            return "invalid_choice"
        if any(marker in value for marker in ("greater_than", "less_than", "multiple_of", "too_long", "too_short")):
            return "out_of_bounds"
        if "parsing" in value or value.endswith("_type"):
            return "invalid_type"
        if value in {"assertion_error", "value_error"}:
            return "invalid_value"
        return "invalid"

    canonicalized: list[CanonicalValidationDiagnostic] = []
    for err in raw_errors[:_MAX_PYDANTIC_CAUSE_ERRORS]:
        code = error_code(err["type"])
        loc = (
            (
                "index"
                if type(piece) is int
                else piece
                if type(piece) is str and piece in _SAFE_PYDANTIC_CAUSE_LOC_FIELDS
                else "field"
                if position == 0
                else "item"
            )
            for position, piece in enumerate(err["loc"][:_MAX_PYDANTIC_CAUSE_LOC_DEPTH])
        )
        canonicalized.append(_canonical_validation_diagnostic(loc, code))
    return canonicalized


def canonicalize_schema_violations(violations: tuple[SchemaViolation, ...]) -> list[CanonicalValidationDiagnostic] | None:
    """Render S-gate violations in the pydantic canonicaliser's shape (S1 T9).

    The violations are already closed (owned ``SchemaViolation``: declared
    names or generic tokens, a closed code), so this only applies the same
    eight-error cap and fixed messages as :func:`canonicalize_pydantic_cause`.
    ``()`` → ``None``: the absence of ``validation_errors`` is the signal.
    """
    if not violations:
        return None
    if len(violations) > _MAX_PYDANTIC_CAUSE_ERRORS:
        return [_canonical_validation_diagnostic((), "truncated")]
    canonicalized: list[CanonicalValidationDiagnostic] = []
    for violation in violations:
        code = violation.code.value
        if not _is_canonical_validation_code(code):
            raise AuditIntegrityError("Schema violation code is outside the canonical validation vocabulary")
        canonicalized.append(_canonical_validation_diagnostic(violation.loc, code))
    return canonicalized
