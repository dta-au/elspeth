"""Redacted storage projection for composer tool-invocation evidence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, cast, final

from pydantic import ValidationError as PydanticValidationError

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, PrivateFailureFacts, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ComposerLLMCall
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import canonical_json as primitive_canonical_json
from elspeth.contracts.hashing import canonical_json_loads, is_lower_sha256_hex
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.authority_hashing import (
    composer_authority_canonical_json,
    project_composer_authority_payload,
    restore_composer_authority_payload,
)
from elspeth.web.composer.call_arguments import (
    InvalidCallArguments,
    RecordedArguments,
    RedactedToolArguments,
    RefusedCallArguments,
    StoredCallArguments,
)
from elspeth.web.composer.diagnostic_evidence import (
    ComposerDiagnosticEvidence,
    DiagnosticPayload,
    build_private_tool_evidence,
    diagnostic_evidence_identity,
)
from elspeth.web.composer.pipeline_custody import inline_custody_manifest_redaction_input
from elspeth.web.composer.pipeline_proposal import (
    is_owned_composition_state_authority,
    owned_composition_state_review_arguments,
)
from elspeth.web.composer.redaction import (
    MANIFEST,
    redact_arg_error_response,
    redact_failure_response,
    redact_tool_call_response,
)
from elspeth.web.composer.redaction_telemetry import OtelRedactionTelemetry
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation, StoredToolInvocationEnvelope
from elspeth.web.composer.tool_error_payloads import (
    arg_error_arguments,
    unknown_tool_arguments_redaction,
    unknown_tool_response_redaction,
)
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.composer_operations import ComposerOperationError


@final
@dataclass(frozen=True, slots=True)
class ComposerOperationFailureFacts:
    """Immutable private failure capture bound to its original live operation."""

    durable_operation_id: str
    request_id: str | None
    context: SessionOperationContext
    facts: PrivateFailureFacts

    def __post_init__(self) -> None:
        if (
            type(self.durable_operation_id) is not str
            or not self.durable_operation_id
            or (self.request_id is not None and type(self.request_id) is not str)
            or type(self.context) is not SessionOperationContext
            or type(self.facts) is not PrivateFailureFacts
        ):
            raise AuditIntegrityError("Operation failure facts lack nominal correlation")

    def validate_for(self, *, durable_operation_id: str, request_id: str | None, context: SessionOperationContext) -> None:
        if self.durable_operation_id != durable_operation_id or self.request_id != request_id or self.context != context:
            raise AuditIntegrityError("Operation failure facts belong to another exact request or fence")


def private_operation_failure_draft(capture: ComposerOperationFailureFacts, *, failure: ComposerOperationError) -> AuditMessageDraft:
    """Correlate private captured facts with the actually selected public outcome."""
    if type(capture) is not ComposerOperationFailureFacts or type(failure) is not ComposerOperationError:
        raise AuditIntegrityError("Operation failure projection is not nominal")
    correlation = "operation:" + capture.durable_operation_id
    evidence = build_private_tool_evidence(
        session_id=capture.context.fence.session_id,
        operation_id=capture.context.fence.operation_id,
        operation_epoch=capture.context.fence.operation_epoch,
        evidence_id=diagnostic_evidence_identity("operation-failure", correlation),
        tool_call_id=correlation,
        tool_name="composer_failure",
        status="operation_failure",
        arguments_canonical=canonical_json(
            {
                "durable_operation_id": capture.durable_operation_id,
                "request_id": capture.request_id,
                "diagnostic_id": failure.diagnostic_id,
                "failure_code": failure.failure_code,
                "correlation_kind": "internal_operation",
            }
        ),
        result_canonical=capture.facts.canonical,
        own_arguments=True,
    )
    return AuditMessageDraft(
        role="audit",
        content="Private credential-filtered operation failure facts",
        tool_calls=(evidence.to_envelope(),),
        inherit_composition_state=False,
    )


def private_failure_evidence(
    facts: PrivateFailureFacts,
    *,
    identity: str,
    tool_call_id: str,
    status: str,
    context: SessionOperationContext,
) -> ComposerDiagnosticEvidence:
    if type(facts) is not PrivateFailureFacts:
        raise AuditIntegrityError("private failure facts are not nominal")
    return build_private_tool_evidence(
        session_id=context.fence.session_id,
        operation_id=context.fence.operation_id,
        operation_epoch=context.fence.operation_epoch,
        tool_call_id=tool_call_id,
        evidence_id=identity,
        tool_name="composer_failure",
        status=status,
        arguments_canonical=None,
        result_canonical=facts.canonical,
    )


def private_diagnostic_drafts(
    record: ComposerToolInvocation | ComposerLLMCall,
    *,
    context: SessionOperationContext,
    composition_state_id: str | None = None,
) -> tuple[AuditMessageDraft, ...]:
    evidence: list[ComposerDiagnosticEvidence] = []
    if type(record) is ComposerToolInvocation:
        identity = diagnostic_evidence_identity("tool-failure", record.tool_call_id)
        call_id = record.tool_call_id
        status = "tool_failure"
    elif type(record) is ComposerLLMCall:
        call_id = record.call_id or f"legacy:{record.started_at.isoformat()}:{record.planner_call_ordinal}"
        identity = diagnostic_evidence_identity("provider-failure", call_id)
        status = "provider_failure"
        if record.private_request is not None:
            request = record.private_request
            evidence.append(
                ComposerDiagnosticEvidence(
                    session_id=context.fence.session_id,
                    operation_id=context.fence.operation_id,
                    operation_epoch=context.fence.operation_epoch,
                    tool_call_id=call_id,
                    evidence_id=diagnostic_evidence_identity("provider-request", call_id),
                    tool_name="composer_provider_context",
                    status="provider_request",
                    arguments=DiagnosticPayload(
                        request.disposition,
                        "json",
                        request.canonical,
                        hashlib.sha256(request.canonical.encode("utf-8")).hexdigest() if request.canonical is not None else None,
                        request.reasons,
                    ),
                    authority_arguments=None,
                    result=DiagnosticPayload("not_returned", "json", None, None),
                    wire_arguments=DiagnosticPayload("unavailable", "wire_text", None, None, ("not_recorded",)),
                )
            )
        retained_arguments_remaining = 1024 * 1024
        for receipt in record.private_diagnostics:
            item = build_private_tool_evidence(
                session_id=context.fence.session_id,
                operation_id=context.fence.operation_id,
                operation_epoch=context.fence.operation_epoch,
                tool_call_id=receipt.tool_call_id,
                evidence_id=receipt.evidence_id,
                tool_name=receipt.tool_name,
                status="received_response",
                arguments_canonical=receipt.arguments_canonical,
                result_canonical=receipt.result_canonical,
                raw_arguments=receipt.raw_arguments,
            )
            if item.arguments.content is not None:
                size = len(item.arguments.content.encode("utf-8"))
                if size > retained_arguments_remaining:
                    facts = json.loads(receipt.result_canonical)
                    facts["argument_disposition"] = "canonical_bounds"
                    item = build_private_tool_evidence(
                        session_id=context.fence.session_id,
                        operation_id=context.fence.operation_id,
                        operation_epoch=context.fence.operation_epoch,
                        tool_call_id=receipt.tool_call_id,
                        evidence_id=receipt.evidence_id,
                        tool_name=receipt.tool_name,
                        status="received_response",
                        arguments_canonical=None,
                        raw_arguments=None,
                        result_canonical=canonical_json(facts),
                    )
                else:
                    retained_arguments_remaining -= size
            evidence.append(item)
    else:
        raise AuditIntegrityError("private diagnostic owner is not nominal")
    if record.private_failure is not None:
        evidence.append(
            private_failure_evidence(record.private_failure, identity=identity, tool_call_id=call_id, status=status, context=context)
        )
    return tuple(
        AuditMessageDraft(
            role="audit",
            content="Private credential-filtered diagnostic facts",
            tool_calls=(item.to_envelope(),),
            composition_state_id=composition_state_id if type(record) is ComposerToolInvocation else None,
            inherit_composition_state=type(record) is ComposerToolInvocation,
        )
        for item in evidence
    )


def _hash_canonical_payload(canonical_payload: str) -> str:
    return hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()


_SEAL: Final = object()


@final
@dataclass(frozen=True, slots=True, init=False)
class RecordedObject:
    """One JSON object read back from canonical audit text, held frozen.

    Only :meth:`decode` and :meth:`checked` hold the seal, so an instance
    proves that its text was read.

    The tool that was called decides its keys, so only a schema or the
    redaction manifest reads further than :attr:`is_refusal`.
    """

    value: Mapping[str, Any] = field(repr=False)

    def __init__(self, seal: object, value: Mapping[str, Any]) -> None:
        if seal is not _SEAL:
            raise AuditIntegrityError("A recorded object is made from its canonical text")
        object.__setattr__(self, "value", value)
        self.__post_init__()

    def __post_init__(self) -> None:
        freeze_fields(self, "value")

    @classmethod
    def decode(cls, canonical_payload: str) -> RecordedObject:
        """Decode Tier-1 canonical audit JSON, failing closed on corruption.

        Dispatch always authors a mapping through ``canonical_json``. A
        payload that no longer decodes to an object is therefore corruption,
        and it must not pass for an absent one: a caller would then bypass
        manifest redaction and persist the damaged raw payload.
        """
        try:
            decoded = canonical_json_loads(canonical_payload)
        except ValueError as exc:
            raise AuditIntegrityError("Tier 1 audit anomaly: composer tool-invocation canonical payload is not valid JSON.") from exc
        if type(decoded) is not dict:
            raise AuditIntegrityError("Tier 1 audit anomaly: composer tool-invocation canonical payload must decode to a JSON object.")
        return cls(_SEAL, decoded)

    @classmethod
    def checked(cls, canonical_payload: str, payload_hash: str, *, label: str) -> RecordedObject:
        """Decode, and require the exact canonical text and its recorded hash."""
        recorded = cls.decode(canonical_payload)
        if primitive_canonical_json(recorded.value) != canonical_payload:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: {label} is not the exact canonical representation.")
        if _hash_canonical_payload(canonical_payload) != payload_hash:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: {label} hash mismatch.")
        return recorded

    @property
    def is_refusal(self) -> bool:
        """Whether a tool result says that the tool refused."""
        return "success" in self.value and self.value["success"] is False

    def executor_content_hash(self) -> str | None:
        """Return the pipeline hash the executor put in a ``set_pipeline`` result, or ``None`` when it put none."""
        if "pipeline_content_hash_schema" not in self.value and "pipeline_content_hash" not in self.value:
            return None
        if (
            "pipeline_content_hash_schema" not in self.value
            or self.value["pipeline_content_hash_schema"] != "composer.pipeline-dispatch-result.v1"
        ):
            raise AuditIntegrityError("pipeline dispatch executor-content schema is malformed")
        if "pipeline_content_hash" not in self.value:
            raise AuditIntegrityError("pipeline dispatch content hash is malformed")
        content_hash = self.value["pipeline_content_hash"]
        if not is_lower_sha256_hex(content_hash):
            raise AuditIntegrityError("pipeline dispatch content hash is malformed")
        return content_hash

    def to_wire(self) -> dict[str, Any]:
        """Return a fresh plain copy in the recorded key order."""
        return cast(dict[str, Any], deep_thaw(self.value))


def _validated_invocation_arguments(invocation: ComposerToolInvocation) -> RecordedArguments:
    """Validate both argument bindings and restore authored pipeline order."""
    arguments = RecordedObject.checked(
        invocation.arguments_canonical,
        invocation.arguments_hash,
        label="composer tool-invocation arguments",
    )
    authority_canonical = invocation.authority_arguments_canonical
    authority_hash = invocation.authority_arguments_hash
    if invocation.tool_name != "set_pipeline":
        if authority_canonical is not None or authority_hash is not None:
            raise AuditIntegrityError("non-set_pipeline invocation carries a set-pipeline authority binding")
        return RecordedArguments.of_checked_record(arguments.value)
    if authority_canonical is None and authority_hash is None:
        if invocation.status is ComposerToolStatus.SUCCESS:
            raise AuditIntegrityError("successful set_pipeline invocation is missing its authority binding")
        return RecordedArguments.of_checked_record(arguments.value)
    if type(authority_canonical) is not str or type(authority_hash) is not str:
        raise AuditIntegrityError("set_pipeline invocation authority binding is incomplete")
    authority = RecordedObject.checked(
        authority_canonical,
        authority_hash,
        label="set_pipeline authority arguments",
    )
    try:
        restored = restore_composer_authority_payload(authority.to_wire())
    except ValueError as exc:
        raise AuditIntegrityError("set_pipeline invocation authority projection is malformed") from exc
    if primitive_canonical_json(restored) != invocation.arguments_canonical:
        raise AuditIntegrityError("set_pipeline invocation authority projection differs from its tool arguments")
    if primitive_canonical_json(project_composer_authority_payload(restored)) != authority_canonical:
        raise AuditIntegrityError("set_pipeline invocation authority projection is not reversible")
    return RecordedArguments.of_checked_record(restored)


def _redacted_arguments(
    invocation: ComposerToolInvocation,
    recorded: RecordedArguments,
    *,
    telemetry: OtelRedactionTelemetry,
) -> StoredCallArguments:
    if invocation.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED:
        return RefusedCallArguments()
    if invocation.status == ComposerToolStatus.ARG_ERROR:
        return arg_error_arguments(error_class=invocation.error_class, field_count=invocation.sent_field_count)
    if invocation.tool_name not in MANIFEST:
        return unknown_tool_arguments_redaction(telemetry=telemetry)
    arguments = recorded.to_wire()
    review_arguments = (
        owned_composition_state_review_arguments(arguments)
        if invocation.tool_name == "set_pipeline" and is_owned_composition_state_authority(arguments)
        else arguments
    )
    redaction_input = (
        inline_custody_manifest_redaction_input(review_arguments) if invocation.tool_name == "set_pipeline" else review_arguments
    )
    custody_projection = redaction_input != review_arguments
    try:
        redacted = RedactedToolArguments.of_call(invocation.tool_name, redaction_input, telemetry=telemetry)
    except PydanticValidationError:
        if invocation.status not in {ComposerToolStatus.PLUGIN_CRASH, ComposerToolStatus.CANCELLED}:
            raise
        failure_projection = redact_failure_response(
            status=invocation.status.value,
            error_class=invocation.error_class,
            error_message=invocation.error_message,
        )
        return InvalidCallArguments(error_class=failure_projection["error_class"], field_count=len(arguments))
    return redacted.with_inline_content_marked() if custody_projection else redacted


def _redacted_result_canonical(
    invocation: ComposerToolInvocation,
    *,
    telemetry: OtelRedactionTelemetry,
) -> str | None:
    if invocation.status is ComposerToolStatus.FAILED:
        _validate_refusal_result(invocation)
    result = RecordedObject.decode(invocation.result_canonical) if invocation.result_canonical is not None else None
    if result is not None:
        _validate_successful_result(invocation.status, result)
    if invocation.status in {ComposerToolStatus.PLUGIN_CRASH, ComposerToolStatus.CANCELLED}:
        return None
    if result is None:
        return None
    if invocation.status == ComposerToolStatus.ARG_ERROR:
        return canonical_json(
            redact_arg_error_response(
                error_class=invocation.error_class,
                error_category=invocation.error_category,
                error_message=invocation.error_message,
                result=result.to_wire(),
            )
        )
    if invocation.tool_name not in MANIFEST:
        return canonical_json(unknown_tool_response_redaction())
    return canonical_json(redact_tool_call_response(invocation.tool_name, result.to_wire(), telemetry=telemetry))


def _validate_refusal_result(invocation: ComposerToolInvocation) -> None:
    """Only a completed refusal has a result to verify."""
    if invocation.database_interrupted:
        return
    if invocation.result_canonical is None or invocation.result_hash is None:
        raise AuditIntegrityError("Completed tool refusal is missing its result binding")
    result = RecordedObject.checked(invocation.result_canonical, invocation.result_hash, label="completed tool refusal")
    if not result.is_refusal:
        raise AuditIntegrityError("Failed tool invocation does not carry a refusal result")


def _validate_successful_result(status: ComposerToolStatus, result: RecordedObject) -> None:
    if status is ComposerToolStatus.SUCCESS and result.is_refusal:
        raise AuditIntegrityError("Successful tool invocation carries a refusal result")


def redacted_tool_invocation_content_and_envelope(
    invocation: ComposerToolInvocation,
) -> tuple[str, StoredToolInvocationEnvelope]:
    """Return the redacted display content and its chat storage envelope."""
    content, stored = redacted_tool_invocation_content_and_record(invocation)
    return content, stored.to_envelope()


def redacted_tool_invocation_content_and_record(
    invocation: ComposerToolInvocation,
) -> tuple[str, StoredToolInvocation]:
    """Return the one manifest-redacted projection allowed in chat storage.

    ``ComposerToolInvocation`` retains exact in-memory arguments/results for
    convergence and audit binding. Chat storage is a separate persistence
    boundary: hashes are recomputed over the redacted canonical payloads, and
    the canonical pipeline executor hash is carried forward explicitly so
    later proposal settlement can still verify the exact execution result.
    """

    telemetry = OtelRedactionTelemetry()
    arguments = _validated_invocation_arguments(invocation)
    redacted_arguments = _redacted_arguments(invocation, arguments, telemetry=telemetry).to_wire()
    arguments_canonical = canonical_json(redacted_arguments)
    result_canonical = _redacted_result_canonical(invocation, telemetry=telemetry)
    arg_error_projection = (
        redact_arg_error_response(
            error_class=invocation.error_class,
            error_category=invocation.error_category,
            error_message=invocation.error_message,
            result=RecordedObject.decode(invocation.result_canonical).to_wire() if invocation.result_canonical is not None else None,
        )
        if invocation.status == ComposerToolStatus.ARG_ERROR
        else None
    )
    failure_projection = (
        redact_failure_response(
            status=invocation.status.value,
            error_class=invocation.error_class,
            error_message=invocation.error_message,
        )
        if invocation.status in {ComposerToolStatus.PLUGIN_CRASH, ComposerToolStatus.CANCELLED}
        or invocation.database_interrupted
        or (invocation.status is ComposerToolStatus.SUCCESS and result_canonical is None)
        else None
    )
    if invocation.tool_name == "set_pipeline" and invocation.status is ComposerToolStatus.SUCCESS:
        executor_content_hash = (
            RecordedObject.decode(invocation.result_canonical).executor_content_hash() if invocation.result_canonical is not None else None
        )
        if executor_content_hash is not None:
            if result_canonical is None:
                raise AuditIntegrityError("pipeline dispatch redacted result is missing")
            result_canonical = canonical_json(
                {
                    **RecordedObject.decode(result_canonical).to_wire(),
                    "pipeline_content_hash_schema": "composer.pipeline-dispatch-result.v1",
                    "pipeline_content_hash": executor_content_hash,
                }
            )

    error_projection = arg_error_projection if arg_error_projection is not None else failure_projection
    error_class = error_projection["error_class"] if error_projection is not None else invocation.error_class
    error_message = error_projection["error_message"] if error_projection is not None else invocation.error_message
    if (error_class is not None and type(error_class) is not str) or (error_message is not None and type(error_message) is not str):
        raise AuditIntegrityError("Public tool invocation error projection is malformed")
    stored = StoredToolInvocation.for_write(
        invocation,
        arguments_canonical=arguments_canonical,
        authority_arguments_canonical=(
            composer_authority_canonical_json(redacted_arguments) if invocation.tool_name == "set_pipeline" else None
        ),
        result_canonical=result_canonical,
        error_class=error_class,
        error_message=error_message,
    )

    if arg_error_projection is not None:
        content = canonical_json(arg_error_projection)
    elif failure_projection is not None:
        content = canonical_json(failure_projection)
    elif result_canonical is not None:
        content = result_canonical
    else:
        content = canonical_json(
            redact_failure_response(
                status="failure",
                error_class=invocation.error_class,
                error_message=invocation.error_message,
            )
        )
    return content, stored


def private_tool_invocation_draft(
    invocation: ComposerToolInvocation,
    *,
    session_id: str,
    session_operation_context: SessionOperationContext,
    composition_state_id: str | None = None,
) -> AuditMessageDraft:
    """Keep credential-filtered authoring beside its display in one cohort."""
    from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence

    _validated_invocation_arguments(invocation)
    if invocation.status is ComposerToolStatus.FAILED:
        _validate_refusal_result(invocation)
    elif invocation.result_canonical is not None:
        if invocation.result_hash is None:
            raise AuditIntegrityError("private tool evidence result has no binding")
        result = RecordedObject.checked(invocation.result_canonical, invocation.result_hash, label="private tool result")
        _validate_successful_result(invocation.status, result)
    fence = session_operation_context.fence
    if fence.session_id != session_id:
        raise AuditIntegrityError("private tool evidence belongs to another session")
    authoring = invocation.private_authoring
    evidence = build_private_tool_evidence(
        session_id=session_id,
        operation_id=fence.operation_id,
        operation_epoch=fence.operation_epoch,
        tool_call_id=invocation.tool_call_id,
        tool_name=invocation.tool_name,
        status=invocation.status.value,
        admission=invocation.admission,
        arguments_canonical=authoring.arguments_canonical if authoring is not None else invocation.arguments_canonical,
        authority_arguments_canonical=(
            authoring.authority_arguments_canonical if authoring is not None else invocation.authority_arguments_canonical
        ),
        raw_arguments=authoring.raw_arguments if authoring is not None else None,
        result_canonical=invocation.result_canonical,
        error_category=invocation.error_category.value if invocation.error_category is not None else None,
    )
    return AuditMessageDraft(
        role="audit",
        content="Private credential-filtered tool evidence",
        tool_calls=(evidence.to_envelope(),),
        composition_state_id=composition_state_id,
    )


__all__ = ["private_tool_invocation_draft", "redacted_tool_invocation_content_and_envelope"]
