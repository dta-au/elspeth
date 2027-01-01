"""The chat invocation writer and its read-back entry points agree on attribution."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest

from elspeth.contracts.composer_admission import AdmissionScope, AdmittedOperation
from elspeth.contracts.composer_audit import ComposerToolInvocation
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory, AdvisorTranscriptOwner
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope, redacted_tool_invocation_content_and_record
from elspeth.web.composer.hint_projection import project_advisor_transcript
from elspeth.web.composer.pipeline_commit import PipelineDispatchAuditBinding
from elspeth.web.composer.stored_tool_invocation import (
    ListedToolInvocation,
    StoredToolInvocation,
    UnexpectedInvocationFields,
    project_tool_invocation_listing,
    require_readable_stored_tool_invocations,
)
from elspeth.web.sessions.proposal_authority import _pipeline_dispatch_recovery_from_envelope
from elspeth.web.sessions.routes._helpers import _tool_call_outcomes_by_call_id
from tests.helpers.proposal_admission import stored_admission
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.composer.test_advisor_transcript import _row
from tests.unit.web.composer.test_row_union_authority_hashing import _dispatch_result, _pipeline

_CALL_ID = "stored-dispatch"


def _operation(session_id: str) -> AdmittedOperation:
    scope = AdmissionScope(stable_hash({"session_scope": f"session:{session_id}"}), 1, "c" * 64, None, None)
    return AdmittedOperation("set_pipeline", "a" * 64, scope)


def _admitted_dispatch(operation: AdmittedOperation) -> ComposerToolInvocation:
    dispatch = begin_dispatch(_CALL_ID, "set_pipeline", _pipeline(("a", "c", "b")), version_before=1, actor="test")
    return replace(finish_success(dispatch, result_payload=_dispatch_result(), version_after=2), admission=operation)


def test_admission_is_verified_and_never_displayed() -> None:
    operation = _operation(str(uuid4()))
    invocation = _admitted_dispatch(operation)
    content, stored = redacted_tool_invocation_content_and_record(invocation)
    envelope = json.loads(json.dumps(stored.to_envelope()))
    assert StoredToolInvocation.from_envelope(envelope) == stored
    assert stored.admission_reference == operation.reference
    listing = project_tool_invocation_listing(stored, content)
    assert ListedToolInvocation.from_envelope(json.loads(json.dumps(listing))).tool_call_id == _CALL_ID
    assert "admission_" not in json.dumps(listing)
    assert envelope == stored.to_envelope()
    assert operation.reference not in content


def test_the_stored_call_refers_to_its_operation_without_describing_the_arguments() -> None:
    operation = _operation(str(uuid4()))
    content, envelope = redacted_tool_invocation_content_and_envelope(_admitted_dispatch(operation))
    record = json.dumps([content, envelope])
    assert operation.reference in record
    for derived in (operation.arguments_hash, operation.digest, operation.scope.content_hash, operation.scope.subject_hash):
        assert derived not in record


@pytest.mark.parametrize("change", ["missing", "null", "type", "malformed"])
def test_listing_rejects_changed_admission_evidence(change: str) -> None:
    operation = _operation(str(uuid4()))
    content, original = redacted_tool_invocation_content_and_envelope(_admitted_dispatch(operation))
    envelope = json.loads(json.dumps(original))
    payload = envelope["invocation"]
    assert payload["admission_reference"] == operation.reference
    assert _listing(content, envelope) == ("applied", 2)
    if change == "missing":
        del payload["admission_reference"]
    else:
        # A successful call always has an operation, so its absence is not a legitimate null.
        payload["admission_reference"] = {"null": None, "type": 1, "malformed": operation.digest}[change]
    with pytest.raises(AuditIntegrityError, match="field admission_reference is malformed" if change in {"missing", "type"} else None):
        _listing(content, envelope)


def test_a_successful_call_cannot_be_written_without_its_operation() -> None:
    invocation = replace(_admitted_dispatch(_operation(str(uuid4()))), admission=None)
    with pytest.raises(AuditIntegrityError, match="no admitted operation"):
        redacted_tool_invocation_content_and_record(invocation)


def _advisor(content: str, envelope: dict[str, object]) -> object:
    session_id = uuid4()
    current = _row(session_id, "user", "Continue", writer="route_user_message", sequence_no=2)
    tool = _row(session_id, "audit", content, tool_calls=[envelope], sequence_no=1)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session_id),
        actor_user_id="actor",
        current_request_id=str(current.id),
        request=current.content,
        records=(tool, current),
    )
    delivery = project_advisor_transcript(AdvisorTranscriptOwner(request=current.content, history=history).snapshot())
    event = json.loads(delivery.provider_json)["events"][0]
    return event["history_availability"]


def _binding(_content: str, envelope: dict[str, object]) -> object:
    return PipelineDispatchAuditBinding.from_persisted_envelope(envelope).tool_call_id


def _recovery(_content: str, envelope: dict[str, object]) -> object:
    recovered = _pipeline_dispatch_recovery_from_envelope(json.loads(json.dumps(envelope)), expected_tool_call_id=_CALL_ID)
    assert recovered is not None and recovered.binding.tool_call_id == _CALL_ID
    return recovered.executor_content_hash


def _listing(content: str, envelope: dict[str, object]) -> object:
    row = _row(uuid4(), "tool", content, tool_calls=[envelope], tool_call_id=_CALL_ID)
    outcome = _tool_call_outcomes_by_call_id([row], state_versions_by_id={})[_CALL_ID]
    return outcome.outcome.value, outcome.applied_state_version


@pytest.mark.parametrize(
    "reader",
    [
        pytest.param(_advisor, id="advisor"),
        pytest.param(_binding, id="dispatch-binding"),
        pytest.param(_recovery, id="proposal-recovery"),
        pytest.param(_listing, id="message-listing"),
    ],
)
@pytest.mark.parametrize("variant", ["invalid", "missing"])
def test_stored_invocation_variants_at_reader_entry_points(reader: Callable[[str, dict[str, object]], object], variant: str) -> None:
    dispatch = begin_dispatch(_CALL_ID, "set_pipeline", _pipeline(("a", "c", "b")), version_before=1, actor="test")
    invocation = finish_success(dispatch, result_payload=_dispatch_result(), version_after=2)
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    payload = envelope["invocation"]
    assert type(payload) is dict and payload["result_variant"] == "completed"

    if variant == "invalid":
        payload["result_variant"] = "planner_schema"
        with pytest.raises(AuditIntegrityError, match="invalid stored result variant"):
            reader(content, envelope)
    else:
        del payload["result_variant"], payload["display_result_variant"]
        with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
            reader(content, envelope)


def test_outcome_listing_refuses_mismatched_canonical_hashes() -> None:
    dispatch = begin_dispatch(_CALL_ID, "set_pipeline", _pipeline(("a", "c", "b")), version_before=1, actor="test")
    invocation = finish_success(dispatch, result_payload=_dispatch_result(), version_after=2)
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    payload = envelope["invocation"]
    assert type(payload) is dict
    payload["arguments_hash"] = "a hash that does not match the stored arguments"
    with pytest.raises(AuditIntegrityError, match="canonical binding is invalid"):
        _listing(content, envelope)


def test_missing_variant_precedes_the_canonical_hash_check() -> None:
    """A missing result variant fails even when the stored hashes also mismatch."""
    dispatch = begin_dispatch(_CALL_ID, "set_pipeline", _pipeline(("a", "c", "b")), version_before=1, actor="test")
    invocation = finish_success(dispatch, result_payload=_dispatch_result(), version_after=2)
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    payload = envelope["invocation"]
    assert type(payload) is dict
    del payload["result_variant"], payload["display_result_variant"]
    payload["arguments_hash"] = "a hash that does not match the stored arguments"
    with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
        _listing(content, envelope)


def test_fork_history_checks_canonical_hashes_only_before_the_target() -> None:
    session_id = uuid4()
    target = _row(session_id, "user", "Continue", writer="route_user_message", sequence_no=1)
    dispatch = begin_dispatch(_CALL_ID, "list_sources", {}, version_before=1, actor="test")
    invocation = finish_success(dispatch, result_payload={"success": True, "data": {"sources": []}}, version_after=1)
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    envelope["invocation"]["arguments_canonical"] = '{"changed":true}'
    audit_row = _row(session_id, "audit", content, tool_calls=[envelope], sequence_no=2)
    messages = (target, audit_row)

    with pytest.raises(AuditIntegrityError, match="canonical binding is invalid"):
        require_readable_stored_tool_invocations(messages)
    require_readable_stored_tool_invocations(messages, before=target.id)


_EMPTY_ARGUMENTS = "{}"
_EMPTY_ARGUMENTS_HASH = sha256(_EMPTY_ARGUMENTS.encode()).hexdigest()
_AUTHORITY_ARGUMENTS = {
    "authority_arguments_canonical": _EMPTY_ARGUMENTS,
    "authority_arguments_hash": _EMPTY_ARGUMENTS_HASH,
}
_ERROR_CATEGORY = {"error_category": None}
_WIRE_FACTS = {**_ERROR_CATEGORY, "strict_sent": None, "wire_conformant": None}
_COMPLETED_VARIANTS = {"display_result_variant": "completed", "result_variant": "completed"}
_SUBSTITUTION_VARIANT = {"display_result_variant": "substitution"}


def _bind_admission(payload: dict[str, object]) -> None:
    """Give a completed call its operation. Other calls may have none."""
    payload.update(stored_admission(str(payload["tool_name"])) if payload["status"] == "success" else {"admission_reference": None})


MISSING_VARIANT_CASES = (
    ("success", {}, "success", 2),
    ("null-after", {}, "plugin_crash", None),
    ("cancelled", {}, "cancelled", None),
    ("authority", _AUTHORITY_ARGUMENTS, "success", 2),
    ("category", _ERROR_CATEGORY, "success", 1),
    ("category-and-authority", {**_ERROR_CATEGORY, **_AUTHORITY_ARGUMENTS}, "success", 2),
    ("argument-error", {"error_category": "schema_shape"}, "arg_error", None),
    ("wire-facts", _WIRE_FACTS, "success", 1),
    ("wire-facts-and-authority", {**_WIRE_FACTS, **_AUTHORITY_ARGUMENTS}, "success", 2),
    ("completed-refusal", _WIRE_FACTS, "failed", 1),
)


def _historical_invocation_payload(
    content: str,
    *,
    status: str = "success",
    version_after: int | None = 2,
) -> dict[str, object]:
    has_result = status in {"success", "failed"}
    return {
        "tool_call_id": _CALL_ID,
        "tool_name": "list_sources",
        "arguments_canonical": _EMPTY_ARGUMENTS,
        "arguments_hash": _EMPTY_ARGUMENTS_HASH,
        "result_canonical": content if has_result else None,
        "result_hash": sha256(content.encode()).hexdigest() if has_result else None,
        "status": status,
        "error_class": None if has_result else "RuntimeError",
        "error_message": None if has_result else "Tool call interrupted",
        "version_before": 1,
        "version_after": version_after,
        "started_at": "2026-05-04T00:00:00+00:00",
        "finished_at": "2026-05-04T00:00:00+00:00",
        "latency_ms": 0,
        "actor": "test",
        "cache_hit": False,
    }


@pytest.mark.parametrize(
    ("fields", "status", "version_after", "expected"),
    [
        *(pytest.param(fields, status, after, None, id=name) for name, fields, status, after in MISSING_VARIANT_CASES),
        pytest.param({**_WIRE_FACTS, **_COMPLETED_VARIANTS}, "success", 1, ("completed", None), id="b97db2390d-canonical-and-display"),
        pytest.param(
            {**_WIRE_FACTS, **_AUTHORITY_ARGUMENTS, **_COMPLETED_VARIANTS},
            "success",
            2,
            ("applied", 2),
            id="5b75b533ec-canonical-display-and-authority",
        ),
        pytest.param({**_WIRE_FACTS, **_SUBSTITUTION_VARIANT}, "cancelled", None, ("cancelled", None), id="5b75b533ec-display-only"),
        pytest.param(
            {**_WIRE_FACTS, **_AUTHORITY_ARGUMENTS, **_SUBSTITUTION_VARIANT},
            "cancelled",
            None,
            ("cancelled", None),
            id="641013df2b-display-only-and-authority",
        ),
    ],
)
def test_listing_classifies_valid_invocations_and_refuses_missing_variants(
    fields: dict[str, object], status: str, version_after: int | None, expected: tuple[str, int | None] | None
) -> None:
    content = '{"success": false}' if status == "failed" else '{"success": true}'
    payload = _historical_invocation_payload(content, status=status, version_after=version_after)
    payload.update(fields)
    if "authority_arguments_canonical" in fields or version_after == 2:
        payload["tool_name"] = "set_pipeline"
    envelope = {"_kind": "audit", "invocation": payload}
    if expected is None:
        with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
            _listing(content, envelope)
        with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
            StoredToolInvocation.from_envelope(envelope)
    else:
        _bind_admission(payload)
        assert _listing(content, envelope) == expected


@pytest.mark.parametrize(
    ("field", "omit"),
    [
        pytest.param("version_before", True, id="missing-version-before"),
        pytest.param("version_before", False, id="null-version-before"),
        pytest.param("version_after", True, id="missing-version-after"),
    ],
)
def test_listing_and_full_decoder_refuse_unwritten_versions(field: str, omit: bool) -> None:
    content = '{"success": true}'
    payload = _historical_invocation_payload(content)
    payload["tool_name"] = "set_pipeline"
    payload.update(_WIRE_FACTS, **_COMPLETED_VARIANTS)
    _bind_admission(payload)
    if omit:
        del payload[field]
    else:
        payload[field] = None
    envelope = {"_kind": "audit", "invocation": payload}

    with pytest.raises(AuditIntegrityError, match=f"Historical tool audit field {field} is malformed"):
        _listing(content, envelope)
    with pytest.raises(AuditIntegrityError, match=f"Historical tool audit field {field} is malformed"):
        StoredToolInvocation.from_envelope(envelope)


@pytest.mark.parametrize(
    ("remove", "overrides", "reason"),
    [
        pytest.param("strict_sent", {}, "field strict_sent is malformed", id="missing-nullable-wire-fact"),
        pytest.param(None, {"wire_conformant": 1}, "field wire_conformant is malformed", id="integer-wire-flag"),
        pytest.param(None, {"started_at": None}, "field started_at is malformed", id="null-start-time"),
        pytest.param("authority_arguments_hash", _AUTHORITY_ARGUMENTS, "authority binding is incomplete", id="partial-authority-pair"),
        pytest.param(
            None,
            {"authority_arguments_canonical": None, "authority_arguments_hash": None},
            "field authority_arguments_canonical is malformed",
            id="null-authority-pair",
        ),
    ],
)
def test_tagged_invocation_readers_require_the_current_field_shape(remove: str | None, overrides: dict[str, object], reason: str) -> None:
    content = '{"success":true}'
    payload = _historical_invocation_payload(content, version_after=1)
    payload.update(_WIRE_FACTS, **_COMPLETED_VARIANTS, **overrides)
    _bind_admission(payload)
    if remove is not None:
        del payload[remove]
    envelope = {"_kind": "audit", "invocation": payload}
    with pytest.raises(AuditIntegrityError, match=reason):
        _listing(content, envelope)
    with pytest.raises(AuditIntegrityError, match=reason):
        StoredToolInvocation.from_envelope(envelope)


@pytest.mark.parametrize("key", ["session_id", "extra_field"])
@pytest.mark.parametrize("outer", [True, False])
def test_invocation_readers_refuse_unwritten_fields_and_accept_the_neighbour(key: str, outer: bool) -> None:
    content = '{"success":true}'
    payload = _historical_invocation_payload(content, version_after=1)
    payload.update(_WIRE_FACTS, **_COMPLETED_VARIANTS)
    _bind_admission(payload)
    envelope = {"_kind": "audit", "invocation": payload}
    bad = json.loads(json.dumps(envelope))
    (bad if outer else bad["invocation"])[key] = "opaque"
    with pytest.raises(UnexpectedInvocationFields):
        _listing(content, bad)
    with pytest.raises(UnexpectedInvocationFields):
        StoredToolInvocation.from_envelope(bad)
    stored = StoredToolInvocation.from_envelope(envelope)
    listed = project_tool_invocation_listing(stored, content)
    damaged_listing = json.loads(json.dumps(listed))
    (damaged_listing if outer else damaged_listing["invocation"])[key] = "opaque"
    with pytest.raises(UnexpectedInvocationFields):
        ListedToolInvocation.from_envelope(damaged_listing)
    assert ListedToolInvocation.from_envelope(json.loads(json.dumps(listed))).tool_call_id == _CALL_ID
    assert _listing(content, envelope) == ("completed", None)
    assert StoredToolInvocation.from_envelope(envelope).display_variant.value == "completed"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("authority_arguments_hash", "0" * 64),
        ("stored_authority_arguments_hash", _EMPTY_ARGUMENTS_HASH),
        ("stored_arguments_hash", _EMPTY_ARGUMENTS_HASH),
        ("stored_result_hash", None),
    ],
)
def test_storage_refuses_inconsistent_authority_or_listing_references(key: str, value: object) -> None:
    content = '{"success":true}'
    payload = _historical_invocation_payload(content)
    payload.update(_WIRE_FACTS, **_AUTHORITY_ARGUMENTS, **_COMPLETED_VARIANTS, tool_name="set_pipeline")
    _bind_admission(payload)
    envelope = {"_kind": "audit", "invocation": payload}
    assert StoredToolInvocation.from_envelope(envelope).authority_arguments_hash == _EMPTY_ARGUMENTS_HASH
    payload[key] = value
    with pytest.raises(AuditIntegrityError):
        StoredToolInvocation.from_envelope(envelope)


@pytest.mark.parametrize(
    ("key", "replacement"),
    [
        ("stored_arguments_hash", "0" * 64),
        ("stored_result_hash", None),
        ("stored_result_hash", "xyz"),
        ("stored_authority_arguments_hash", "f" * 64),
        ("arguments_hash", _EMPTY_ARGUMENTS_HASH),
        ("result_hash", None),
        ("authority_arguments_hash", _EMPTY_ARGUMENTS_HASH),
        ("status", "unknown"),
        ("result_variant", "substitution"),
        ("display_result_variant", None),
        ("version_before", True),
        ("version_after", 2.0),
        ("latency_ms", None),
        ("finished_at", 5),
        ("actor", None),
        ("admission_reference", None),
    ],
)
def test_listed_invocation_keeps_stored_references_separate_from_rendered_bytes(key: str, replacement: object) -> None:
    content = '{"success":true}'
    payload = _historical_invocation_payload(content)
    payload.update(_WIRE_FACTS, **_AUTHORITY_ARGUMENTS, **_COMPLETED_VARIANTS, tool_name="set_pipeline")
    _bind_admission(payload)
    envelope = {"_kind": "audit", "invocation": payload}
    stored = StoredToolInvocation.from_envelope(envelope)
    with pytest.raises(AuditIntegrityError):
        ListedToolInvocation.from_envelope(envelope)

    envelope = json.loads(json.dumps(project_tool_invocation_listing(stored, '{"success": true}')))
    payload = envelope["invocation"]
    listed = ListedToolInvocation.from_envelope(envelope)
    assert (listed.tool_call_id, listed.tool_name) == (_CALL_ID, "set_pipeline")
    assert listed.status is stored.status
    assert (listed.version_before, listed.version_after) == (1, 2)
    assert (listed.started_at, listed.finished_at, listed.latency_ms) == (stored.started_at, stored.finished_at, 0)
    assert payload["stored_result_hash"] == stored.result_hash
    assert payload["result_canonical"] != stored.result_canonical
    with pytest.raises(AuditIntegrityError):
        StoredToolInvocation.from_envelope(envelope)

    payload[key] = replacement
    with pytest.raises(AuditIntegrityError):
        ListedToolInvocation.from_envelope(envelope)


def test_listed_invocation_has_no_result_reference_for_cancelled_call() -> None:
    payload = _historical_invocation_payload("", status="cancelled", version_after=None)
    payload.update(_WIRE_FACTS, **_SUBSTITUTION_VARIANT)
    _bind_admission(payload)
    envelope = {"_kind": "audit", "invocation": payload}
    stored = StoredToolInvocation.from_envelope(envelope)
    envelope = json.loads(json.dumps(project_tool_invocation_listing(stored, None)))
    payload = envelope["invocation"]
    listed = ListedToolInvocation.from_envelope(envelope)
    assert listed.status.value == "cancelled" and listed.version_after is None
    payload["stored_result_hash"] = _EMPTY_ARGUMENTS_HASH
    with pytest.raises(AuditIntegrityError):
        ListedToolInvocation.from_envelope(envelope)
