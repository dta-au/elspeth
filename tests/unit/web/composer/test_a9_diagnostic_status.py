"""Private diagnostic identity and status follow the producer's evidence domain."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic_ns
from unittest.mock import Mock
from uuid import UUID

import pytest
from pydantic import JsonValue

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus
from elspeth.contracts.composer_llm_audit import ComposerLLMCall, ComposerLLMCallStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.composer.audit import (
    PrivateCandidateDisposition,
    PrivateCandidateStatus,
    PrivateCandidateWithoutResult,
    PrivateCandidateWithResult,
    PrivatePlannerCandidate,
    begin_dispatch,
    finish_plugin_crash,
)
from elspeth.web.composer.audit_storage import (
    ComposerOperationFailureFacts,
    private_diagnostic_drafts,
    private_operation_failure_draft,
    private_tool_invocation_draft,
)
from elspeth.web.composer.authority_hashing import project_composer_authority_payload
from elspeth.web.composer.diagnostic_evidence import (
    ComposerDiagnosticEvidence,
    DiagnosticEvidenceIdentity,
    build_private_tool_evidence,
    diagnostic_evidence_identity,
)
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from elspeth.web.composer.planning_application import PlanningApplication
from elspeth.web.composer.private_diagnostic_facts import capture_failure_facts, capture_received_response
from elspeth.web.composer.provider_context import capture_provider_context
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error

_SESSION = UUID("22222222-2222-4222-8222-222222222222")
_FENCE = SessionOperationFence(str(_SESSION), "compose-fence", "lease", 4)
_CONTEXT = SessionOperationContext(_FENCE, SessionOperationKind.COMPOSE)
# The planner mints a UUID namespace; the provider gateway passes the
# provider's own call id, which may contain the separator.
_NAMESPACE = "33333333-3333-4333-8333-333333333333"
_GATEWAY_NAMESPACE = "provider:call:7"
_CALL_DIGEST = sha256(b"call-a").hexdigest()

# Each domain's statuses, read from its producers (expected values are
# written here, not imported from the reader's table).
_EXPECTED_STATUSES: dict[str, frozenset[str]] = {
    "tool-authoring": frozenset(status.value for status in ComposerToolStatus),
    "tool-failure": frozenset({"tool_failure"}),
    "provider-failure": frozenset({"provider_failure"}),
    "provider-request": frozenset({"provider_request"}),
    "planner-candidate": frozenset(status.value for status in PrivateCandidateStatus),
    "operation-failure": frozenset({"operation_failure"}),
    "planner-response": frozenset({"received_response"}),
}
# Spellings used elsewhere (rejection codes, batch dispositions, older fixtures)
# that no evidence writer stores; every domain must refuse them.
_RETIRED_SPELLINGS = frozenset({"refused", "argument_error", "received", "failure"})
_EVERY_STATUS = sorted(frozenset().union(*_EXPECTED_STATUSES.values()) | {"not_a_status"} | _RETIRED_SPELLINGS)


def _tool_evidence(status: str, *, tool_name: str = "upsert_node") -> ComposerDiagnosticEvidence:
    arguments = {"nodes": [], "outputs": []}
    return build_private_tool_evidence(
        session_id=_FENCE.session_id,
        operation_id=_FENCE.operation_id,
        operation_epoch=_FENCE.operation_epoch,
        tool_call_id="call-a",
        tool_name=tool_name,
        status=status,
        arguments_canonical=canonical_json(arguments),
        authority_arguments_canonical=canonical_json(project_composer_authority_payload(arguments))
        if tool_name == "set_pipeline"
        else None,
        result_canonical=None,
    )


def _read(envelope: object) -> ComposerDiagnosticEvidence:
    return ComposerDiagnosticEvidence.from_envelope(
        envelope, expected_session_id=_FENCE.session_id, expected_operation_id=_FENCE.operation_id
    )


def _with_payload(original: ComposerDiagnosticEvidence, **changes: JsonValue) -> dict[str, JsonValue]:
    """A self-consistent envelope whose stored evidence carries the changes."""
    payload = original.to_dict()
    payload.update(changes)
    envelope = original.to_envelope()
    envelope["evidence_id"] = payload["evidence_id"]
    envelope["evidence"] = payload
    envelope["evidence_sha256"] = sha256(canonical_json(payload).encode()).hexdigest()
    return envelope


@pytest.mark.parametrize("status", ["not_a_tool_status", "operation_failure"])
def test_non_dispatch_status_refused_for_tool_authoring(status: str) -> None:
    original = _tool_evidence("success")
    payload = original.to_dict()
    payload["status"] = status
    envelope = original.to_envelope()
    envelope["evidence"] = payload
    envelope["evidence_sha256"] = sha256(canonical_json(payload).encode()).hexdigest()

    try:
        restored = _read(envelope)
    except AuditIntegrityError:
        return
    raise AssertionError(f"Expected tool-authoring status refusal, admitted {restored.status!r}")


@pytest.mark.parametrize("status", list(ComposerToolStatus), ids=lambda status: status.value)
def test_tool_authoring_status_round_trips(status: ComposerToolStatus) -> None:
    original = _tool_evidence(status.value)
    assert _read(original.to_envelope()) == original


def _single_envelope(draft: AuditMessageDraft) -> object:
    assert draft.tool_calls is not None
    (envelope,) = draft.tool_calls
    return envelope


def _operation_failure() -> object:
    original = RuntimeError("Operation failure control")
    capture = ComposerOperationFailureFacts("durable-operation", "request", _CONTEXT, capture_failure_facts(original))
    failure = project_composer_operation_error(original, request_id="request", diagnostic_id="11111111-1111-4111-8111-111111111111")
    return _single_envelope(private_operation_failure_draft(capture, failure=failure))


def test_operation_failure_draft_round_trips() -> None:
    assert _read(_operation_failure()).status == "operation_failure"


def _provider_call(*, failure: Exception | None = None, retain_request: bool = False) -> ComposerLLMCall:
    messages = [{"role": "user", "content": "Build a pipeline."}]
    return build_llm_call_record(
        model_requested="test/model",
        messages=messages,
        tools=None,
        status=ComposerLLMCallStatus.TIMEOUT,
        started_at=datetime.now(UTC),
        started_ns=monotonic_ns(),
        temperature=None,
        seed=None,
        error_class="TimeoutError",
        error_message="Provider request timed out",
        failure=failure,
        private_request=capture_provider_context(messages=messages, tools=None) if retain_request else None,
    )


def _provider_diagnostic(call: ComposerLLMCall) -> object:
    (draft,) = private_diagnostic_drafts(call, context=_CONTEXT)
    return _single_envelope(draft)


def test_provider_request_draft_round_trips() -> None:
    call = _provider_call(retain_request=True)
    assert call.private_request is not None
    restored = _read(_provider_diagnostic(call))
    assert restored.status == "provider_request"
    assert restored.arguments.content == call.private_request.canonical


def _dispatch_failure() -> ComposerToolInvocation:
    audit = begin_dispatch("call-a", "get_pipeline_state", {}, version_before=1, actor="user:alice")
    return finish_plugin_crash(audit, exc=RuntimeError("Dispatch failure control"))


def _tool_authoring() -> object:
    draft = private_tool_invocation_draft(_dispatch_failure(), session_id=_FENCE.session_id, session_operation_context=_CONTEXT)
    return _single_envelope(draft)


def _tool_failure() -> object:
    (draft,) = private_diagnostic_drafts(_dispatch_failure(), context=_CONTEXT)
    return _single_envelope(draft)


def _planner_receipt(*, namespace: str = _NAMESPACE, ordinal: int = 1, summary: bool = False) -> object:
    calls = [] if summary else [{"id": "call-a", "function": {"name": "get_pipeline_state", "arguments": "{}"}}]
    response = {"choices": [{"message": {"tool_calls": calls}}]}
    receipts = capture_received_response(response, namespace=namespace, ordinal=ordinal, known_tools=frozenset({"get_pipeline_state"}))
    return _provider_diagnostic(replace(_provider_call(), private_diagnostics=receipts))


def _planner_candidate(disposition: PrivateCandidateDisposition | None = None) -> object:
    candidate = PrivatePlannerCandidate(
        evidence_id=diagnostic_evidence_identity("planner-candidate", f"{_NAMESPACE}:1:call-a"),
        tool_call_id="call-a",
        tool_name="emit_pipeline_proposal",
        arguments_canonical='{"pipeline":{}}',
        authority_arguments_canonical='{"pipeline":{}}',
        raw_arguments='{"pipeline":{}}',
    )
    if disposition is not None:
        candidate = replace(candidate, disposition=disposition)
    (draft,) = PlanningApplication._pipeline_planner_audit_drafts(
        Mock(spec=PlanningApplication),
        session_id=_SESSION,
        llm_calls=(),
        planner_attempts=(),
        invocations=(),
        withheld_replies=(),
        private_candidates=(candidate,),
        session_operation_context=_CONTEXT,
    )
    return _single_envelope(draft)


_PRODUCERS = [
    pytest.param(_tool_authoring, "tool-authoring", ComposerToolStatus.PLUGIN_CRASH.value, id="tool-authoring"),
    pytest.param(_tool_failure, "tool-failure", "tool_failure", id="tool-failure"),
    pytest.param(
        lambda: _provider_diagnostic(_provider_call(failure=TimeoutError())), "provider-failure", "provider_failure", id="provider-failure"
    ),
    pytest.param(
        lambda: _provider_diagnostic(_provider_call(retain_request=True)), "provider-request", "provider_request", id="provider-request"
    ),
    pytest.param(_planner_candidate, "planner-candidate", "received_not_dispatched", id="planner-candidate"),
    pytest.param(_operation_failure, "operation-failure", "operation_failure", id="operation-failure"),
    pytest.param(_planner_receipt, "planner-response", "received_response", id="planner-response-slot"),
    pytest.param(lambda: _planner_receipt(summary=True), "planner-response", "received_response", id="planner-response-summary"),
    pytest.param(
        lambda: _planner_receipt(namespace=_GATEWAY_NAMESPACE),
        "planner-response",
        "received_response",
        id="planner-response-gateway-namespace",
    ),
    pytest.param(
        lambda: _planner_receipt(namespace=_GATEWAY_NAMESPACE, ordinal=12, summary=True),
        "planner-response",
        "received_response",
        id="planner-response-gateway-summary",
    ),
]


@pytest.mark.parametrize(("producer", "domain", "produced_status"), _PRODUCERS)
def test_producer_record_round_trips(producer: Callable[[], object], domain: str, produced_status: str) -> None:
    envelope = producer()
    original = _read(envelope)
    assert original.status == produced_status
    assert original.evidence_id.split(":", 1)[0] == domain
    assert original.to_envelope() == deep_thaw(envelope)


@pytest.mark.parametrize(("producer", "domain", "produced_status"), _PRODUCERS)
def test_each_domain_admits_exactly_its_writers_statuses(producer: Callable[[], object], domain: str, produced_status: str) -> None:
    original = _read(producer())
    assert original.status == produced_status
    assert DiagnosticEvidenceIdentity.parse(original.evidence_id).statuses == _EXPECTED_STATUSES[domain]


@pytest.mark.parametrize(("producer", "domain", "produced_status"), _PRODUCERS)
@pytest.mark.parametrize("status", _EVERY_STATUS)
def test_stored_status_is_admitted_only_in_its_domain(
    producer: Callable[[], object], domain: str, produced_status: str, status: str
) -> None:
    original = _read(producer())
    assert original.status == produced_status
    envelope = _with_payload(original, status=status)
    if status in _EXPECTED_STATUSES[domain]:
        assert _read(envelope).status == status
    else:
        with pytest.raises(AuditIntegrityError):
            _read(envelope)


@pytest.mark.parametrize(("producer", "domain", "produced_status"), _PRODUCERS)
@pytest.mark.parametrize("status", _EVERY_STATUS)
def test_constructed_status_is_admitted_only_in_its_domain(
    producer: Callable[[], object], domain: str, produced_status: str, status: str
) -> None:
    original = _read(producer())
    assert original.status == produced_status
    if status in _EXPECTED_STATUSES[domain]:
        assert replace(original, status=status).status == status
    else:
        with pytest.raises(AuditIntegrityError):
            replace(original, status=status)


@pytest.mark.parametrize(
    "disposition",
    [
        PrivateCandidateWithoutResult(PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED),
        PrivateCandidateWithoutResult(PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED),
        PrivateCandidateWithoutResult(PrivateCandidateStatus.ACCEPTED),
        PrivateCandidateWithResult(PrivateCandidateStatus.REJECTED, '{"code":"rejected"}'),
        PrivateCandidateWithResult(PrivateCandidateStatus.ARG_ERROR, '{"code":"arg_error"}'),
    ],
    ids=lambda disposition: disposition.status.value,
)
def test_every_planner_candidate_status_round_trips(disposition: PrivateCandidateDisposition) -> None:
    envelope = _planner_candidate(disposition)
    restored = _read(envelope)
    assert restored.status == disposition.status.value
    assert restored.to_envelope() == deep_thaw(envelope)


@pytest.mark.parametrize("tool_name", ["upsert_node", "set_pipeline", "get_pipeline_state"])
def test_tool_authoring_status_gate_holds_for_every_tool(tool_name: str) -> None:
    original = _tool_evidence("success", tool_name=tool_name)
    assert _read(original.to_envelope()) == original
    with pytest.raises(AuditIntegrityError):
        _read(_with_payload(original, status="tool_failure"))
    with pytest.raises(AuditIntegrityError):
        _tool_evidence("tool_failure", tool_name=tool_name)


@pytest.mark.parametrize("status", ["garbage", "tool_failure", "received_response", "received_not_dispatched"])
def test_builder_refuses_a_status_outside_the_tool_authoring_domain(status: str) -> None:
    with pytest.raises(AuditIntegrityError):
        _tool_evidence(status)


_UNRECOGNISED_IDENTITIES = [
    pytest.param(f"Tool-authoring:{_CALL_DIGEST}", "success", id="case-changed"),
    pytest.param(f"tool-authoring{_CALL_DIGEST}", "success", id="missing-separator"),
    pytest.param(f" tool-authoring:{_CALL_DIGEST}", "success", id="leading-space"),
    pytest.param("bogus", "success", id="unknown"),
    pytest.param(f"bogus:{_CALL_DIGEST}", "success", id="unknown-domain"),
    pytest.param(f"tool-failure:{_CALL_DIGEST}", "garbage", id="other-domain-wrong-status"),
    pytest.param("tool-authoring:not-a-hash", "success", id="non-hex-correlation"),
    pytest.param("tool-authoring:", "success", id="empty-correlation"),
    pytest.param(f"tool-authoring:{_CALL_DIGEST.upper()}", "success", id="uppercase-digest"),
    pytest.param(f"tool-authoring:{_CALL_DIGEST[:-1]}", "success", id="short-digest"),
    pytest.param(f"tool-authoring:{_CALL_DIGEST}0", "success", id="long-digest"),
    pytest.param(f"planner-candidate:{_CALL_DIGEST}:1", "accepted", id="hash-domain-extra-component"),
    pytest.param(f"planner-response:{_CALL_DIGEST}", "received_response", id="receipt-without-ordinal-or-slot"),
    pytest.param("planner-response::1:summary", "received_response", id="receipt-no-namespace"),
    pytest.param(f"planner-response:{_NAMESPACE}:0:summary", "received_response", id="receipt-zero-ordinal"),
    pytest.param(f"planner-response:{_NAMESPACE}:01:0", "received_response", id="receipt-noncanonical-ordinal"),
    pytest.param(f"planner-response:{_NAMESPACE}:+1:0", "received_response", id="receipt-signed-ordinal"),
    pytest.param(f"planner-response:{_NAMESPACE}:{chr(0x0661)}:0", "received_response", id="receipt-non-ascii-ordinal"),
    pytest.param(f"planner-response:{_NAMESPACE}:1:32", "received_response", id="receipt-outside-slot-range"),
    pytest.param(f"planner-response:{_NAMESPACE}:1:00", "received_response", id="receipt-noncanonical-slot"),
    pytest.param(f"planner-response:{_NAMESPACE}:1:other", "received_response", id="receipt-unknown-slot"),
    pytest.param(f"planner-response:{_NAMESPACE}:1:summary:extra", "received_response", id="receipt-extra-component"),
]


@pytest.mark.parametrize(("evidence_id", "status"), _UNRECOGNISED_IDENTITIES)
def test_unrecognised_stored_identity_is_refused(evidence_id: str, status: str) -> None:
    original = _tool_evidence("success")
    with pytest.raises(AuditIntegrityError):
        _read(_with_payload(original, evidence_id=evidence_id, status=status))


@pytest.mark.parametrize(("evidence_id", "status"), _UNRECOGNISED_IDENTITIES)
def test_unrecognised_constructed_identity_is_refused(evidence_id: str, status: str) -> None:
    original = _tool_evidence("success")
    with pytest.raises(AuditIntegrityError):
        replace(original, evidence_id=evidence_id, status=status)


@pytest.mark.parametrize(
    ("namespace", "ordinal", "slot"),
    [(_NAMESPACE, "1", "0"), (_NAMESPACE, "1", "31"), (_GATEWAY_NAMESPACE, "1", "summary"), ("a:1:0", "12", "summary")],
)
def test_receipt_identity_is_parsed_from_the_right(namespace: str, ordinal: str, slot: str) -> None:
    original = _read(_planner_receipt())
    evidence_id = f"planner-response:{namespace}:{ordinal}:{slot}"
    assert _read(_with_payload(original, evidence_id=evidence_id)).evidence_id == evidence_id


@pytest.mark.parametrize("status", [None, 1, ["success"], {"status": "success"}], ids=["none", "int", "list", "object"])
def test_non_string_stored_status_is_an_integrity_error(status: JsonValue) -> None:
    payload = _tool_evidence("success").to_dict()
    payload["status"] = status
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_dict(payload)


@pytest.mark.parametrize("evidence_id", [None, 1, [f"tool-authoring:{_CALL_DIGEST}"]], ids=["none", "int", "list"])
def test_non_string_stored_evidence_id_is_an_integrity_error(evidence_id: JsonValue) -> None:
    payload = _tool_evidence("success").to_dict()
    payload["evidence_id"] = evidence_id
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_dict(payload)


@pytest.mark.parametrize("field", ["status", "evidence_id"])
@pytest.mark.parametrize("value", [None, 1, ["success"]], ids=["none", "int", "list"])
def test_non_string_constructed_identity_or_status_is_an_integrity_error(field: str, value: object) -> None:
    original = _tool_evidence("success")
    with pytest.raises(AuditIntegrityError):
        if field == "status":
            replace(original, status=value)
        else:
            replace(original, evidence_id=value)


def _released_identity(domain: str, correlation: str) -> str:
    """The hashed identity every release since the store shipped has written."""
    return f"{domain}:{sha256(correlation.encode('utf-8')).hexdigest()}"


# Every identity shape and status the released writers stored, spelled out
# independently of the current producers, so a narrowed reader cannot strand
# stored records.
_RELEASED_RECORDS = [
    *((_released_identity("tool-authoring", "call-a"), status) for status in ("success", "arg_error", "cancelled", "plugin_crash")),
    (_released_identity("tool-failure", "call-a"), "tool_failure"),
    (_released_identity("provider-failure", "provider-call-a"), "provider_failure"),
    (_released_identity("provider-failure", "legacy:2026-01-01T00:00:00+00:00:3"), "provider_failure"),
    (_released_identity("provider-request", "provider-call-a"), "provider_request"),
    *(
        (_released_identity("planner-candidate", f"{_NAMESPACE}:2:call-a"), status)
        for status in ("received_not_dispatched", "candidate_evaluation_started", "rejected", "arg_error", "accepted")
    ),
    (_released_identity("operation-failure", "operation:operation-a"), "operation_failure"),
    (f"planner-response:{_NAMESPACE}:2:0", "received_response"),
    (f"planner-response:{_NAMESPACE}:2:31", "received_response"),
    (f"planner-response:{_NAMESPACE}:2:summary", "received_response"),
    (f"planner-response:{_NAMESPACE}:17:15", "received_response"),
    (f"planner-response:{_GATEWAY_NAMESPACE}:1:0", "received_response"),
    (f"planner-response:{_GATEWAY_NAMESPACE}:1:summary", "received_response"),
]


@pytest.mark.parametrize(("evidence_id", "status"), _RELEASED_RECORDS)
def test_released_record_shape_is_still_read_and_written(evidence_id: str, status: str) -> None:
    original = _read(_planner_receipt())
    stored = _read(_with_payload(original, evidence_id=evidence_id, status=status))
    assert (stored.evidence_id, stored.status) == (evidence_id, status)
    constructed = replace(original, evidence_id=evidence_id, status=status)
    assert (constructed.evidence_id, constructed.status) == (evidence_id, status)
