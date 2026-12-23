"""Lock-assuming canonical pipeline proposal commit preparation contracts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import Engine

from elspeth.contracts.composer_admission import require_admission_reference
from elspeth.contracts.composer_audit import (
    ComposerToolInvocation,
    ComposerToolStatus,
    PipelineDispatchAuditPayload,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json as primitive_canonical_json
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.secrets import WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.audit import BufferingRecorder, DispatchAudit, begin_dispatch, dispatch_with_audit
from elspeth.web.composer.authority_hashing import (
    canonical_json_and_hash,
    composer_authority_hash,
    project_composer_authority_payload,
    restore_composer_authority_payload,
)
from elspeth.web.composer.bounded_json import JsonBoundaryError, bounded_json_loads
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.pipeline_proposal import (
    AbsentBase,
    PresentBase,
    composition_content_hash,
    is_owned_composition_state_authority,
    owned_composition_state_execution_arguments_from_restored,
    restore_owned_composition_state_authority,
)
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import semantic_redacted_pipeline_arguments_hash
from elspeth.web.composer.required_controls import required_control_refusal
from elspeth.web.composer.reviewed_source_authority import (
    resolve_owned_composition_source_authority,
)
from elspeth.web.composer.state import CompositionState, MissingRequiredControl
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation, StoredToolInvocationEnvelope
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from elspeth.web.composer.tools._common import RuntimePreflight, ToolContext, ToolResult
from elspeth.web.composer.tools._dispatch import execute_tool
from elspeth.web.composer.tools.sessions import build_set_pipeline_candidate
from elspeth.web.interpretation_state import refuse_unregistered_stored_decision_pipeline
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy
from elspeth.web.sessions.protocol import AuthoritativePipelineProposal, PipelineDispatchRecovery, SessionOperationAuthority

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _reject_duplicate_json_object_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    restored: dict[str, object] = {}
    for key, value in pairs:
        if key in restored:
            raise AuditIntegrityError(f"persisted pipeline dispatch canonical payload has duplicate JSON object key {key!r}")
        restored[key] = value
    return restored


def _validate_exact_canonical_json(payload: str) -> dict[str, JsonValue]:
    # Persisted canonical text is re-read from audit storage: decode it under
    # the shared JSON bounds so a deep or oversized payload is a typed
    # AuditIntegrityError rather than a raw RecursionError escaping the
    # integrity boundary (elspeth-b944d2324a, forensic audit G14).
    try:
        restored = bounded_json_loads(
            payload,
            label="persisted pipeline dispatch canonical payload",
            object_pairs_hook=_reject_duplicate_json_object_keys,
        )
    except JsonBoundaryError as exc:
        raise AuditIntegrityError("persisted pipeline dispatch canonical payload exceeds the JSON resource bounds") from exc
    if type(restored) is not dict:
        raise AuditIntegrityError("persisted pipeline dispatch canonical payload must be a JSON object")
    if primitive_canonical_json(restored) != payload:
        raise AuditIntegrityError("persisted pipeline dispatch canonical payload is not the exact canonical representation")
    return cast(dict[str, JsonValue], restored)


def _validate_pipeline_authority_binding(
    *,
    arguments_canonical: str,
    arguments_hash: str,
    authority_arguments_canonical: object,
    authority_arguments_hash: object,
) -> tuple[str, dict[str, JsonValue]]:
    _validate_exact_canonical_json(arguments_canonical)
    if hashlib.sha256(arguments_canonical.encode("utf-8")).hexdigest() != arguments_hash:
        raise AuditIntegrityError("pipeline dispatch generic arguments hash is malformed")
    if type(authority_arguments_canonical) is not str or type(authority_arguments_hash) is not str:
        raise AuditIntegrityError("pipeline dispatch authority arguments binding is missing")
    authority = _validate_exact_canonical_json(authority_arguments_canonical)
    if hashlib.sha256(authority_arguments_canonical.encode("utf-8")).hexdigest() != authority_arguments_hash:
        raise AuditIntegrityError("pipeline dispatch authority arguments hash is malformed")
    restored = _validate_reversible_authority_projection(
        authority,
        arguments_canonical=arguments_canonical,
        authority_arguments_canonical=authority_arguments_canonical,
    )
    return authority_arguments_hash, restored


def _validate_reversible_authority_projection(
    authority: dict[str, JsonValue],
    *,
    arguments_canonical: str,
    authority_arguments_canonical: str,
) -> dict[str, JsonValue]:
    """Prove the authority projection restores the generic arguments and re-projects exactly."""
    try:
        restored = restore_composer_authority_payload(authority)
    except ValueError as exc:
        raise AuditIntegrityError("pipeline dispatch authority projection is malformed") from exc
    if primitive_canonical_json(restored) != arguments_canonical:
        raise AuditIntegrityError("pipeline dispatch authority projection differs from generic arguments")
    if primitive_canonical_json(project_composer_authority_payload(restored)) != authority_arguments_canonical:
        raise AuditIntegrityError("pipeline dispatch authority projection is not reversible")
    return restored


def _executed_reference(status: ComposerToolStatus, reference: str | None) -> str:
    """Name the operation an executed pipeline call was admitted as."""
    if status is not ComposerToolStatus.SUCCESS:
        raise AuditIntegrityError("pipeline dispatch binding requires a successful dispatch")
    if reference is None:
        raise AuditIntegrityError("successful pipeline dispatch is missing its admission")
    return reference


@dataclass(frozen=True, slots=True)
class PipelineDispatchAuditBinding:
    """Smallest durable binding exposed by the current redacted audit store."""

    tool_call_id: str
    tool_name: str
    status: ComposerToolStatus
    arguments_hash: str
    result_hash: str
    admission_reference: str

    def __post_init__(self) -> None:
        if type(self.tool_call_id) is not str or not self.tool_call_id.strip():
            raise AuditIntegrityError("pipeline dispatch tool_call_id must be a non-empty exact string")
        if self.tool_name != "set_pipeline":
            raise AuditIntegrityError("pipeline dispatch tool_name must be set_pipeline")
        if type(self.status) is not ComposerToolStatus or self.status is not ComposerToolStatus.SUCCESS:
            raise AuditIntegrityError("pipeline dispatch binding requires a successful dispatch")
        for name, value in (
            ("arguments_hash", self.arguments_hash),
            ("result_hash", self.result_hash),
        ):
            if type(value) is not str or _SHA256_HEX.fullmatch(value) is None:
                raise AuditIntegrityError(f"pipeline dispatch {name} must be a SHA-256 hash")
        require_admission_reference(self.admission_reference)

    @classmethod
    def from_invocation(cls, invocation: ComposerToolInvocation) -> PipelineDispatchAuditBinding:
        if type(invocation) is not ComposerToolInvocation:
            raise TypeError("invocation must be an exact ComposerToolInvocation")
        if invocation.result_canonical is None or invocation.result_hash is None:
            raise AuditIntegrityError("successful pipeline dispatch is missing result_hash")
        arguments_hash, _restored_arguments = _validate_pipeline_authority_binding(
            arguments_canonical=invocation.arguments_canonical,
            arguments_hash=invocation.arguments_hash,
            authority_arguments_canonical=invocation.authority_arguments_canonical,
            authority_arguments_hash=invocation.authority_arguments_hash,
        )
        _validate_exact_canonical_json(invocation.result_canonical)
        if hashlib.sha256(invocation.result_canonical.encode("utf-8")).hexdigest() != invocation.result_hash:
            raise AuditIntegrityError("pipeline dispatch result hash is malformed")
        return cls(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            status=invocation.status,
            arguments_hash=arguments_hash,
            result_hash=invocation.result_hash,
            admission_reference=_executed_reference(
                invocation.status, invocation.admission.reference if invocation.admission is not None else None
            ),
        )

    # ``@classmethod`` must stay OUTERMOST: ``trust_boundary`` reads the wrapped
    # function's signature to resolve ``source_param``, and a ``classmethod``
    # object is not callable for ``inspect.signature``. Inverting these two
    # raises TypeError at import time, which breaks collection tree-wide.
    @classmethod
    @trust_boundary(
        tier=3,
        source="persisted redacted pipeline-dispatch envelope re-read from chat audit storage",
        source_param="envelope",
        suppresses=("R1", "R5"),
        invariant=(
            "raises AuditIntegrityError on any envelope with missing required fields or fields of incorrect type; "
            "every dict.get() value is type-checked before use and missing keys result in explicit type-check failures that raise AuditIntegrityError; "
            "auxiliary validation functions (_validate_pipeline_authority_binding, _validate_exact_canonical_json) also raise AuditIntegrityError on malformed payloads, "
            "including canonical payloads that exceed the shared bounded-JSON depth/item/byte limits (decoded through bounded_json_loads, so no RecursionError escapes); "
            "never returns a binding without fully validating and type-checking all required fields"
        ),
        test_ref="tests/unit/web/composer/test_row_union_authority_hashing.py::test_persisted_set_pipeline_binding_rejects_recomputed_authority_member_tampering",
        test_fingerprint="fbc853564ee7b848aca899183ec179fa4417dbdf1dac7309cde36afada3a7ab6",
    )
    def from_persisted_envelope(cls, envelope: Mapping[str, Any]) -> PipelineDispatchAuditBinding:
        """Restore the binding from the exact redacted envelope written to chat audit."""
        return cls.from_stored_invocation(StoredToolInvocation.from_envelope(envelope))

    @classmethod
    def from_stored_invocation(cls, invocation: StoredToolInvocation) -> PipelineDispatchAuditBinding:
        """Verify the additional pipeline authority and canonical JSON bindings."""
        if invocation.result_canonical is None or invocation.result_hash is None:
            raise AuditIntegrityError("persisted successful pipeline dispatch canonical payloads are malformed")
        try:
            _stored_authority_hash, restored_arguments = _validate_pipeline_authority_binding(
                arguments_canonical=invocation.arguments_canonical,
                arguments_hash=invocation.arguments_hash,
                authority_arguments_canonical=invocation.authority_arguments_canonical,
                authority_arguments_hash=invocation.authority_arguments_hash,
            )
            _validate_exact_canonical_json(invocation.result_canonical)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise AuditIntegrityError("persisted pipeline dispatch payload is malformed") from exc
        if type(restored_arguments) is not dict:
            raise AuditIntegrityError("persisted pipeline dispatch arguments are malformed")
        semantic_arguments_hash = semantic_redacted_pipeline_arguments_hash(restored_arguments)
        return cls(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            status=invocation.status,
            arguments_hash=semantic_arguments_hash,
            result_hash=invocation.result_hash,
            admission_reference=_executed_reference(invocation.status, invocation.admission_reference),
        )

    def to_dict(self) -> PipelineDispatchAuditPayload:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "status": self.status.value,
            "arguments_hash": self.arguments_hash,
            "result_hash": self.result_hash,
            "admission_reference": self.admission_reference,
        }

    @classmethod
    def from_payload(cls, payload: JsonValue) -> PipelineDispatchAuditBinding:
        """Restore the closed form a terminal event stores."""
        if type(payload) is not dict or payload.keys() != PipelineDispatchAuditPayload.__annotations__.keys():
            raise AuditIntegrityError("pipeline dispatch binding fields are malformed")
        fields = {name: value for name, value in payload.items() if type(value) is str}
        if len(fields) != len(payload):
            raise AuditIntegrityError("pipeline dispatch binding is malformed")
        try:
            status = ComposerToolStatus(fields.pop("status"))
        except ValueError as exc:
            raise AuditIntegrityError("pipeline dispatch binding is malformed") from exc
        return cls(status=status, **fields)


def persisted_dispatch_binding(
    invocation: ComposerToolInvocation, envelope: StoredToolInvocationEnvelope
) -> PipelineDispatchAuditBinding | None:
    """Bind a persisted call that executed a pipeline; staging one for approval executes nothing."""
    if (
        invocation.tool_name != "set_pipeline"
        or invocation.status is not ComposerToolStatus.SUCCESS
        or invocation.staged_proposal_id is not None
    ):
        return None
    return PipelineDispatchAuditBinding.from_persisted_envelope(envelope)


class PipelineCommitError(RuntimeError):
    """Leak-safe pipeline preparation failure."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        invocation: ComposerToolInvocation | None = None,
        dispatch: PipelineDispatchAuditBinding | None = None,
        missing_controls: tuple[MissingRequiredControl, ...] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.invocation = invocation
        self.dispatch = dispatch
        # Set exactly for REQUIRED_CONTROLS_CHANGED: the controls the refusal names.
        if (code == "REQUIRED_CONTROLS_CHANGED") is not bool(missing_controls):
            raise ValueError("REQUIRED_CONTROLS_CHANGED carries the missing controls, and only it does")
        self.missing_controls = missing_controls


class PipelineCommitMismatchError(PipelineCommitError):
    """Candidate and audited executor produced different composition content."""

    def __init__(self, invocation: ComposerToolInvocation | None, dispatch: PipelineDispatchAuditBinding) -> None:
        super().__init__(
            "pipeline candidate/executor content mismatch",
            code="CANDIDATE_EXECUTOR_MISMATCH",
            invocation=invocation,
            dispatch=dispatch,
        )


@dataclass(frozen=True, slots=True)
class PipelineCommitConfig:
    data_dir: str
    session_engine: Engine | None
    session_operation_context: SessionOperationContext
    session_operation_authority: SessionOperationAuthority
    secret_service: WebSecretResolver | None
    user_id: str | None
    user_message_content: str | None
    max_blob_storage_per_session_bytes: int
    runtime_preflight: RuntimePreflight | None
    timeout_seconds: float
    # Server-authored secret→destination allowlist (elspeth-f3c1aafd25).
    # ``None`` is the deny-by-default posture at the wire gate, never an allow.
    secret_wiring_policy: SecretWiringPolicy | None = None

    def __post_init__(self) -> None:
        if type(self.session_operation_context) is not SessionOperationContext:
            raise TypeError("pipeline commit requires the actual session operation context")
        if self.session_operation_authority is None:
            raise TypeError("pipeline commit requires the service-owned session operation authority")
        if type(self.data_dir) is not str or not self.data_dir.strip():
            raise ValueError("data_dir must be a non-empty exact string")
        if self.user_id is not None and (type(self.user_id) is not str or not self.user_id.strip()):
            raise ValueError("user_id must be a non-empty exact string or None")
        if self.user_message_content is not None and type(self.user_message_content) is not str:
            raise TypeError("user_message_content must be an exact string or None")
        if type(self.max_blob_storage_per_session_bytes) is not int or self.max_blob_storage_per_session_bytes <= 0:
            raise ValueError("max_blob_storage_per_session_bytes must be a positive exact integer")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, int | float):
            raise TypeError("timeout_seconds must be a finite positive number")
        if not math.isfinite(float(self.timeout_seconds)) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a finite positive number")


@dataclass(frozen=True, slots=True)
class PreparedPipelineCommit:
    result: ToolResult
    candidate_content_hash: str
    executor_content_hash: str
    invocation: ComposerToolInvocation
    dispatch: PipelineDispatchAuditBinding

    def __post_init__(self) -> None:
        if type(self.result) is not ToolResult:
            raise TypeError("result must be an exact ToolResult")
        if type(self.invocation) is not ComposerToolInvocation:
            raise TypeError("invocation must be an exact ComposerToolInvocation")
        if type(self.dispatch) is not PipelineDispatchAuditBinding:
            raise TypeError("dispatch must be an exact PipelineDispatchAuditBinding")
        for name, value in (
            ("candidate_content_hash", self.candidate_content_hash),
            ("executor_content_hash", self.executor_content_hash),
        ):
            if type(value) is not str or _SHA256_HEX.fullmatch(value) is None:
                raise AuditIntegrityError(f"{name} must be a SHA-256 hash")


@dataclass(frozen=True, slots=True)
class RecoveredPipelineCommit:
    """Candidate rebuilt against one durable executor-content binding."""

    result: ToolResult
    candidate_content_hash: str
    executor_content_hash: str
    dispatch: PipelineDispatchAuditBinding


class _PipelineContentHashExtension(TypedDict):
    """Commit-only fields appended to the canonical dispatch result."""

    pipeline_content_hash_schema: Literal["composer.pipeline-dispatch-result.v1"]
    pipeline_content_hash: str


def _bind_executor_content_hash(
    invocation: ComposerToolInvocation,
    *,
    executor_content_hash: str,
) -> ComposerToolInvocation:
    if invocation.result_canonical is None:
        raise AuditIntegrityError("successful pipeline dispatch is missing canonical result")
    try:
        payload = canonical_json_loads(invocation.result_canonical)
    except json.JSONDecodeError as exc:
        raise AuditIntegrityError("successful pipeline dispatch result is malformed") from exc
    if type(payload) is not dict:
        raise AuditIntegrityError("successful pipeline dispatch result must be a mapping")
    if "pipeline_content_hash" in payload or "pipeline_content_hash_schema" in payload:
        raise AuditIntegrityError("pipeline dispatch result uses a reserved content binding field")
    extension: _PipelineContentHashExtension = {
        "pipeline_content_hash_schema": "composer.pipeline-dispatch-result.v1",
        "pipeline_content_hash": executor_content_hash,
    }
    payload.update(extension)
    result_canonical, result_hash = canonical_json_and_hash(payload)
    return replace(
        invocation,
        result_canonical=result_canonical,
        result_hash=result_hash,
    )


def _dispatch_binding_for_own_invocation(
    invocation: ComposerToolInvocation,
    *,
    audit: DispatchAudit,
) -> PipelineDispatchAuditBinding:
    """Bind the dispatch this commit just recorded without re-reading its own text.

    Module-private, for exactly one caller: ``prepare_pipeline_proposal_commit``,
    where ``audit`` is the envelope it opened with :func:`begin_dispatch` and
    ``invocation`` is :func:`_bind_executor_content_hash`'s return for the one
    invocation that dispatch recorded. Ownership is proved by object identity:
    the argument texts must be the very strings ``begin_dispatch`` produced
    (``finish_success`` and ``replace`` copy the references), so their
    canonicality and their SHA-256 bindings hold by construction, as do the
    result text and hash ``_bind_executor_content_hash`` produced from one
    serialization. Anything else — an equal but separately built string, a
    missing authority binding — takes the full :meth:`from_invocation` path.

    The authority projection's reversibility is a property of the arguments,
    not of how the text was produced, so it is still proved here exactly as
    the full path proves it.
    """
    authority_canonical = audit.authority_arguments_canonical
    authority_hash = audit.authority_arguments_hash
    if (
        type(invocation) is not ComposerToolInvocation
        or type(authority_canonical) is not str
        or type(authority_hash) is not str
        or invocation.arguments_canonical is not audit.arguments_canonical
        or invocation.arguments_hash is not audit.arguments_hash
        or invocation.authority_arguments_canonical is not authority_canonical
        or invocation.authority_arguments_hash is not authority_hash
        or invocation.result_canonical is None
        or invocation.result_hash is None
    ):
        return PipelineDispatchAuditBinding.from_invocation(invocation)
    _validate_reversible_authority_projection(
        _validate_exact_canonical_json(authority_canonical),
        arguments_canonical=audit.arguments_canonical,
        authority_arguments_canonical=authority_canonical,
    )
    return PipelineDispatchAuditBinding(
        tool_call_id=invocation.tool_call_id,
        tool_name=invocation.tool_name,
        status=invocation.status,
        arguments_hash=authority_hash,
        result_hash=invocation.result_hash,
        admission_reference=_executed_reference(
            invocation.status, invocation.admission.reference if invocation.admission is not None else None
        ),
    )


async def prepare_pipeline_proposal_commit(
    *,
    authority: AuthoritativePipelineProposal,
    current_state: CompositionState,
    current_state_id: UUID | None,
    policy_catalog: PolicyCatalogView,
    plugin_snapshot: PluginAvailabilitySnapshot,
    config: PipelineCommitConfig,
    recorder: BufferingRecorder,
    actor: str,
    recovery: PipelineDispatchRecovery | None = None,
) -> PreparedPipelineCommit | RecoveredPipelineCommit:
    """Revalidate and audited-dispatch exact arguments; never settle state.

    ``recovery`` is an execution an interrupted earlier attempt recorded.
    It must have started from this base and produced this candidate, and is never repeated.
    """
    recovery_dispatch = recovery.binding if recovery is not None else None
    if type(authority) is not AuthoritativePipelineProposal:
        raise TypeError("authority must be an exact AuthoritativePipelineProposal")
    if config.session_operation_context.fence.session_id != str(authority.row.session_id):
        raise AuditIntegrityError("pipeline commit context does not match the proposal session")
    if authority.row.status != "pending":
        raise PipelineCommitError("pipeline proposal is not pending", code="NOT_PENDING")
    if policy_catalog.snapshot is not plugin_snapshot:
        raise ValueError("plugin_snapshot_catalog_mismatch")
    if type(authority.proposal.base) is AbsentBase:
        if current_state_id is not None:
            raise PipelineCommitError("pipeline proposal base changed", code="BASE_CONFLICT")
    elif type(authority.proposal.base) is PresentBase:
        if current_state_id != authority.proposal.base.state_id:
            raise PipelineCommitError("pipeline proposal base changed", code="BASE_CONFLICT")
        if composition_content_hash(current_state) != authority.proposal.base.composition_content_hash:
            raise PipelineCommitError("pipeline proposal base content changed", code="BASE_CONFLICT")
    else:
        raise AuditIntegrityError("pipeline proposal base is malformed")

    pipeline_arguments = deep_thaw(authority.proposal.pipeline)
    if type(pipeline_arguments) is not dict:
        raise AuditIntegrityError("authoritative pipeline arguments must thaw to an exact mapping")
    if composer_authority_hash(pipeline_arguments) != authority.row.tool_arguments_hash:
        raise AuditIntegrityError("authoritative pipeline arguments do not match the proposal row")
    # The proposal's pipeline is stored. A decision review in it whose term
    # this release does not register refuses the session before the candidate
    # is built, so the proposal is neither committed nor rejected as a
    # validation failure. (A head holding one is refused by the dispatched
    # tool's preservation guard.)
    refuse_unregistered_stored_decision_pipeline(pipeline_arguments)
    owned_state_authority = is_owned_composition_state_authority(pipeline_arguments)
    proposed_state: CompositionState | None = None
    execution_arguments: Mapping[str, Any]
    if owned_state_authority:
        proposed_state = restore_owned_composition_state_authority(
            pipeline_arguments,
            version=current_state.version + 1,
        )
        execution_arguments = owned_composition_state_execution_arguments_from_restored(proposed_state)
        proposed_content_hash = composition_content_hash(proposed_state)
    else:
        execution_arguments = pipeline_arguments
        proposed_content_hash = None

    deadline = asyncio.get_running_loop().time() + float(config.timeout_seconds)

    async def bounded(func: Any, *args: Any, **kwargs: Any) -> Any:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise PipelineCommitError("pipeline commit preparation timed out", code="TIMEOUT")
        try:
            return await asyncio.wait_for(run_sync_in_worker(func, *args, **kwargs), timeout=remaining)
        except TimeoutError as exc:
            raise PipelineCommitError("pipeline commit preparation timed out", code="TIMEOUT") from exc

    prior_validation = (await bounded(policy_catalog.validate_composition_state, current_state)).validation
    if owned_state_authority:
        assert proposed_state is not None
        reviewed_source_authority = await bounded(
            resolve_owned_composition_source_authority,
            engine=config.session_engine,
            session_id=str(authority.row.session_id),
            user_id=config.user_id,
            state=proposed_state,
        )
    else:
        reviewed_source_authority = None
    context = ToolContext(
        catalog=policy_catalog,
        plugin_snapshot=plugin_snapshot,
        data_dir=config.data_dir,
        require_data_dir_for_paths=True,
        require_explicit_file_sink_policy=True,
        session_engine=config.session_engine,
        session_operation_context=config.session_operation_context,
        session_operation_authority=config.session_operation_authority,
        session_id=str(authority.row.session_id),
        secret_service=config.secret_service,
        secret_wiring_policy=config.secret_wiring_policy,
        user_id=config.user_id,
        baseline=current_state,
        baseline_kind="request_start",
        current_validation=prior_validation,
        runtime_preflight=config.runtime_preflight,
        max_blob_storage_per_session_bytes=config.max_blob_storage_per_session_bytes,
        user_message_id=str(authority.row.user_message_id) if authority.row.user_message_id is not None else None,
        user_message_content=config.user_message_content,
        composer_model_identifier=authority.row.composer_model_identifier,
        composer_model_version=authority.row.composer_model_version,
        composer_provider=authority.row.composer_provider,
        composer_skill_hash=authority.row.composer_skill_hash,
        tool_arguments_hash=authority.row.tool_arguments_hash,
        reviewed_source_authority=reviewed_source_authority,
        _interpretation_requirements_are_internal=True,
    )

    prepared = AdmissionCapture.for_call(
        "set_pipeline", current_state, session_scope=f"session:{authority.row.session_id}", plugin_snapshot=plugin_snapshot
    )
    try:
        candidate = await bounded(
            build_set_pipeline_candidate,
            execution_arguments,
            current_state,
            context,
            admission=prepared,
        )
    except ToolArgumentError as exc:
        raise PipelineCommitError(exc.safe_message, code="ARGUMENT_ERROR", dispatch=recovery_dispatch) from exc
    if not candidate.acceptable or candidate.prepared_inline_blob is not None or candidate.prepared_prompt_blobs:
        raise PipelineCommitError("pipeline proposal failed current candidate validation", code="VALIDATION_FAILED")
    candidate_hash = composition_content_hash(candidate.result.updated_state)
    if proposed_content_hash is not None and candidate_hash != proposed_content_hash:
        raise AuditIntegrityError("owned composition-state candidate differs from the exact proposed content")

    if prepared.operation is None:
        raise AuditIntegrityError("pipeline commit candidate was built without its admission")
    if recovery is not None:
        # The dispatch ran under this proposal's own call ID, and the service matched its arguments
        # with the proposal. The same base and the same resulting pipeline make it this acceptance.
        if recovery.version_before != current_state.version:
            raise AuditIntegrityError("recovered pipeline dispatch started from another base")
        if candidate_hash != recovery.executor_content_hash:
            raise PipelineCommitMismatchError(None, recovery.binding)

    # What the user accepts is what commits, and the server never adds a
    # required control itself. If the controls this deployment requires, or
    # their availability to this user, differ from when the proposal was made,
    # the candidate can leave an LLM step without one; refuse it whole and
    # name the controls rather than commit an uncovered graph.
    control_refusal = await bounded(
        required_control_refusal, current_state, candidate.result.updated_state, plugin_snapshot, policy_catalog
    )
    if control_refusal is not None:
        raise PipelineCommitError(
            control_refusal.message,
            code="REQUIRED_CONTROLS_CHANGED",
            dispatch=recovery_dispatch,
            missing_controls=control_refusal.missing_controls,
        )

    if candidate_hash == composition_content_hash(current_state):
        raise PipelineCommitError("pipeline proposal does not change the current composition", code="NO_CHANGE", dispatch=recovery_dispatch)

    if recovery is not None:
        return RecoveredPipelineCommit(
            result=candidate.result,
            candidate_content_hash=candidate_hash,
            executor_content_hash=recovery.executor_content_hash,
            dispatch=recovery.binding,
        )

    execution = AdmissionCapture.for_call(
        "set_pipeline",
        current_state,
        session_scope=f"session:{authority.row.session_id}",
        plugin_snapshot=plugin_snapshot,
    )
    audit = begin_dispatch(
        authority.row.tool_call_id,
        "set_pipeline",
        CustodySafeArguments.of_stored_proposal(authority),
        version_before=current_state.version,
        actor=actor,
        admission=execution,
    )
    before_count = len(recorder.invocations)

    async def execute_exact() -> ToolResult:
        return cast(
            ToolResult,
            await bounded(
                execute_tool,
                "set_pipeline",
                execution_arguments,
                current_state,
                policy_catalog,
                admission=execution,
                plugin_snapshot=plugin_snapshot,
                data_dir=config.data_dir,
                require_explicit_file_sink_policy=True,
                session_engine=config.session_engine,
                session_operation_context=config.session_operation_context,
                session_operation_authority=config.session_operation_authority,
                session_id=str(authority.row.session_id),
                secret_service=config.secret_service,
                secret_wiring_policy=config.secret_wiring_policy,
                user_id=config.user_id,
                baseline=current_state,
                baseline_kind="request_start",
                prior_validation=prior_validation,
                runtime_preflight=config.runtime_preflight,
                max_blob_storage_per_session_bytes=config.max_blob_storage_per_session_bytes,
                user_message_id=str(authority.row.user_message_id) if authority.row.user_message_id is not None else None,
                user_message_content=config.user_message_content,
                composer_model_identifier=authority.row.composer_model_identifier,
                composer_model_version=authority.row.composer_model_version,
                composer_provider=authority.row.composer_provider,
                composer_skill_hash=authority.row.composer_skill_hash,
                tool_arguments_hash=authority.row.tool_arguments_hash,
                reviewed_source_authority=context.reviewed_source_authority,
                raise_schema_argument_errors=True,
                _interpretation_requirements_are_internal=True,
            ),
        )

    try:
        outcome = await dispatch_with_audit(
            recorder=recorder,
            audit=audit,
            do_dispatch=execute_exact,
            version_after_provider=lambda result: result.updated_state.version,
            arg_error_payload_factory=lambda exc: arg_error_payload(exc, "set_pipeline"),
        )
    except ToolArgumentError as exc:
        # ARG_ERROR remains buffered evidence, never a SUCCESS-only binding.
        raise PipelineCommitError(exc.safe_message, code="ARGUMENT_ERROR") from exc
    result = outcome.result
    if type(result) is not ToolResult:
        raise AuditIntegrityError("pipeline executor returned a non-ToolResult")
    captured = recorder.invocations[before_count:]
    if len(captured) != 1:
        raise AuditIntegrityError("pipeline commit dispatch must produce exactly one audit invocation")
    invocation = captured[0]
    if invocation.status is ComposerToolStatus.FAILED:
        raise PipelineCommitError(
            "pipeline proposal failed current executor validation",
            code="VALIDATION_FAILED",
            invocation=invocation,
        )
    executor_hash = composition_content_hash(result.updated_state)
    invocation = _bind_executor_content_hash(invocation, executor_content_hash=executor_hash)
    binding = _dispatch_binding_for_own_invocation(invocation, audit=audit)
    if not result.validation.is_valid:
        raise PipelineCommitError(
            "pipeline proposal failed current executor validation",
            code="VALIDATION_FAILED",
            invocation=invocation,
            dispatch=binding,
        )
    if candidate_hash != executor_hash:
        raise PipelineCommitMismatchError(invocation, binding)
    return PreparedPipelineCommit(
        result=result,
        candidate_content_hash=candidate_hash,
        executor_content_hash=executor_hash,
        invocation=invocation,
        dispatch=binding,
    )


__all__ = [
    "PipelineCommitConfig",
    "PipelineCommitError",
    "PipelineCommitMismatchError",
    "PipelineDispatchAuditBinding",
    "PreparedPipelineCommit",
    "RecoveredPipelineCommit",
    "prepare_pipeline_proposal_commit",
]
