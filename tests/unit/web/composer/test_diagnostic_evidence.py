"""Private evidence retains authored meaning without credential/raw fallback."""

import json
from dataclasses import asdict, replace
from typing import Any, Literal, cast

import pytest

from elspeth.contracts.composer_admission import AdmissionEvidence, AdmissionScope, AdmittedOperation
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.web.composer import diagnostic_evidence
from elspeth.web.composer.diagnostic_evidence import (
    DIAGNOSTIC_EVIDENCE_KIND,
    ComposerDiagnosticEvidence,
    DiagnosticEvidenceEnvelope,
    DiagnosticEvidenceRecord,
    DiagnosticPayload,
    DiagnosticPayloadRecord,
    diagnostic_evidence_identity,
    is_diagnostic_evidence_envelope,
)
from elspeth.web.composer.diagnostic_evidence import (
    build_private_tool_evidence as _build_private_tool_evidence,
)


def build_private_tool_evidence(*args: Any, **kwargs: Any) -> ComposerDiagnosticEvidence:
    return _build_private_tool_evidence(*args, **kwargs)


def build(
    arguments: object,
    *,
    wire: str | None = None,
    result: object = None,
    tool: str = "set_metadata",
    admission: AdmittedOperation | None = None,
) -> ComposerDiagnosticEvidence:
    return build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name=tool,
        status="success",
        arguments_canonical=canonical_json(arguments),
        result_canonical=canonical_json(result) if result is not None else None,
        raw_arguments=wire,
        admission=admission,
    )


def _operation(tool: str = "set_metadata") -> AdmittedOperation:
    scope = AdmissionScope(stable_hash({"session_scope": "session:session-a"}), 1, "b" * 64, None, None)
    return AdmittedOperation(tool, "a" * 64, scope)


def _metadata(description: str) -> dict[str, object]:
    return {"patch": {"description": description}}


def _llm_node(options: dict[str, object]) -> dict[str, object]:
    return {
        "id": "classifier",
        "node_type": "transform",
        "plugin": "llm",
        "input": "rows",
        "on_success": "output",
        "on_error": "discard",
        "options": options,
    }


def _database_output(options: dict[str, object]) -> dict[str, object]:
    return {"sink_name": "warehouse", "plugin": "database", "options": options, "on_write_failure": "discard"}


@pytest.mark.parametrize("admitted", [True, False])
def test_private_admission_keeps_no_arguments_hash_beside_filtered_arguments(admitted: bool) -> None:
    operation = _operation() if admitted else None
    private_value = "AKIA" + "A" * 16
    arguments = _database_output({"url": private_value, "table": "results"})
    evidence = build(arguments, wire=canonical_json(arguments), tool="set_output", admission=operation)
    envelope = evidence.to_envelope()
    assert private_value not in json.dumps(envelope)
    assert evidence.arguments.disposition == "filtered"
    assert evidence.wire_arguments.disposition == "unavailable"
    payload = envelope["evidence"]
    assert payload["schema_version"] == "composer.private-tool-evidence.v2"
    if operation is None:
        assert payload["admission"] is None
    else:
        assert payload["admission"] == {"reference": operation.reference, "arguments_hash": None, "scope": asdict(operation.scope)}
        assert operation.arguments_hash not in json.dumps(envelope) and operation.digest not in json.dumps(envelope)
    assert ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id="session-a") == evidence


def test_private_admission_keeps_the_arguments_hash_beside_complete_arguments() -> None:
    operation = _operation()
    evidence = build(_metadata("kept"), admission=operation)
    assert evidence.arguments.disposition == "retained"
    assert evidence.admission == AdmissionEvidence(operation.reference, operation.arguments_hash, operation.scope)
    assert ComposerDiagnosticEvidence.from_envelope(evidence.to_envelope(), expected_session_id="session-a") == evidence


def test_private_evidence_is_stored_with_these_fields_in_this_order() -> None:
    arguments = {"plugin": "llm", "options": {"api_key": "private-value"}}
    envelope = json.loads(json.dumps(build(arguments, tool="upsert_node", admission=_operation("upsert_node")).to_envelope()))
    assert list(envelope) == [
        "_kind",
        "session_id",
        "operation_id",
        "operation_epoch",
        "tool_call_id",
        "evidence_id",
        "evidence",
        "evidence_sha256",
    ]
    evidence = envelope["evidence"]
    assert list(evidence) == [
        "admission",
        "schema_version",
        "detector_version",
        "session_id",
        "operation_id",
        "operation_epoch",
        "tool_call_id",
        "tool_name",
        "status",
        "evidence_id",
        "arguments",
        "authority_arguments",
        "result",
        "wire_arguments",
    ]
    assert list(evidence["arguments"]) == ["disposition", "encoding", "content", "retained_sha256", "reasons"]
    assert evidence["arguments"]["reasons"] == ["credential_field"]
    assert evidence["authority_arguments"] is None
    assert list(DiagnosticEvidenceEnvelope.__annotations__) == list(envelope)
    assert list(DiagnosticEvidenceRecord.__annotations__) == list(evidence)
    assert list(DiagnosticPayloadRecord.__annotations__) == list(evidence["arguments"])


def _incomplete_arguments(disposition: str) -> DiagnosticPayload:
    if disposition == "filtered":
        return build(_llm_node({"api_key": "private-value"}), tool="upsert_node").arguments
    return DiagnosticPayload(disposition, "json", None, None, ("not_recorded",) if disposition == "unavailable" else ())


@pytest.mark.parametrize("disposition", sorted(diagnostic_evidence._DISPOSITIONS - {"retained"}))
def test_no_record_keeps_an_arguments_hash_without_the_complete_arguments(disposition: str) -> None:
    """Every writer constructs this record, and every reader restores it, so its own check covers them all."""
    operation = _operation()
    complete = build(_metadata("kept"), admission=operation)
    assert complete.admission is not None and complete.admission.arguments_hash == operation.arguments_hash
    incomplete = _incomplete_arguments(disposition)
    assert incomplete.disposition == disposition
    with pytest.raises(AuditIntegrityError, match="does not match the arguments"):
        replace(complete, arguments=incomplete)
    allowed = replace(complete, arguments=incomplete, admission=replace(complete.admission, arguments_hash=None))
    envelope = allowed.to_envelope()
    envelope["evidence"]["admission"]["arguments_hash"] = operation.arguments_hash
    envelope["evidence_sha256"] = stable_hash(envelope["evidence"])
    with pytest.raises(AuditIntegrityError, match="does not match the arguments"):
        ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id="session-a")


def test_a_record_with_the_complete_arguments_must_keep_their_hash() -> None:
    evidence = build(_metadata("kept"), admission=_operation())
    assert evidence.admission is not None
    with pytest.raises(AuditIntegrityError, match="does not match the arguments"):
        replace(evidence, admission=replace(evidence.admission, arguments_hash=None))


@pytest.mark.parametrize("arguments", [None, '{"_canonicalization_error":"ValueError"}'], ids=["not-recorded", "sentinel"])
def test_the_builder_drops_the_arguments_hash_when_it_cannot_keep_the_arguments(arguments: str | None) -> None:
    operation = _operation()
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name="set_metadata",
        status="success",
        arguments_canonical=arguments,
        result_canonical=None,
        admission=operation,
    )
    assert evidence.arguments.disposition == "unavailable"
    assert evidence.admission == AdmissionEvidence(operation.reference, None, operation.scope)


@pytest.mark.parametrize("change", ["old", "missing", "malformed", "type"])
def test_private_evidence_refuses_an_unreadable_admission_after_rehash(change: str) -> None:
    arguments = _metadata("ordinary")
    envelope = build(arguments, wire=canonical_json(arguments), admission=_operation()).to_envelope()
    payload = envelope["evidence"]
    if change == "old":
        payload["schema_version"] = "composer.private-tool-evidence.v1"
        del payload["admission"]
    elif change == "missing":
        del payload["admission"]
    elif change == "malformed":
        payload["admission"]["reference"] = payload["admission"]["reference"].upper()
    else:
        payload["admission"] = 1
    envelope["evidence_sha256"] = stable_hash(payload)
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id="session-a")


def test_private_admission_requires_an_admitted_origin() -> None:
    for identity, status in (
        ("planner-response:namespace:1:0", "received_response"),
        (diagnostic_evidence_identity("planner-candidate", "namespace:1:call-a"), "received_not_dispatched"),
        (diagnostic_evidence_identity("tool-failure", "call-a"), "tool_failure"),
    ):
        with pytest.raises(AuditIntegrityError):
            build_private_tool_evidence(
                session_id="session-a",
                operation_id="operation-a",
                operation_epoch=1,
                tool_call_id="call-a",
                evidence_id=identity,
                tool_name="emit_pipeline_proposal",
                status=status,
                arguments_canonical="{}",
                authority_arguments_canonical="{}",
                result_canonical=None,
                admission=_operation("emit_pipeline_proposal"),
            )


@pytest.mark.parametrize("tool", ("upsert_node", "splice_transform", "set_pipeline", "emit_pipeline_proposal"))
@pytest.mark.parametrize("authoring_metadata", (False, True))
def test_private_evidence_preserves_owned_field_mapper_labels(tool: str, authoring_metadata: bool) -> None:
    node = {
        "id": "rename_customer",
        "node_type": "transform",
        "plugin": "field_mapper",
        "input": "rows",
        "on_success": "output",
        "on_error": "discard",
        "options": {"mapping": {"customer_key": "customer_id"}, "schema": {"mode": "observed"}},
    }
    if authoring_metadata:
        node["options"]["interpretation_requirements"] = [
            {"id": "rename-review", "kind": "pipeline_decision", "user_term": "customer identifier", "status": "pending"}
        ]
    arguments = (
        node
        if tool == "upsert_node"
        else {"node": {"plugin": "field_mapper", "options": node["options"]}}
        if tool == "splice_transform"
        else {"pipeline": {"nodes": [node]}}
    )
    evidence = build(arguments, tool=tool)
    assert evidence.arguments.disposition == "retained"
    assert json.loads(evidence.arguments.content) == arguments


def test_private_field_mapper_projection_keeps_names_and_filters_recognized_formats() -> None:
    patch = {"node_id": "rename_customer", "patch": {"mapping": {"customer_key": "customer_id"}}}
    evidence = build(patch, tool="patch_node_options")
    assert evidence.arguments.disposition == "retained"
    assert json.loads(evidence.arguments.content) == patch
    node = {
        "id": "rename_customer",
        "node_type": "transform",
        "plugin": "field_mapper",
        "input": "rows",
        "on_success": "output",
        "on_error": "discard",
        "options": {"mapping": {"customer_key": "customer_id"}, "schema": {"mode": "observed"}, "api_key": "low-entropy-secret"},
    }
    evidence = build(node, tool="upsert_node")
    assert evidence.arguments.disposition == "filtered"
    assert "low-entropy-secret" not in evidence.arguments.content
    assert json.loads(evidence.arguments.content)["options"]["api_key"].startswith("<text filtered:")
    node["options"]["mapping"] = {"api_key": "customer_id"}
    evidence = build(node, tool="upsert_node")
    assert json.loads(evidence.arguments.content)["options"]["mapping"] == {"api_key": "customer_id"}
    del node["options"]["api_key"]
    candidate = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20
    node["options"]["interpretation_requirements"] = [{"draft": candidate}]
    evidence = build(node, tool="upsert_node")
    assert evidence.arguments.disposition == "filtered"
    assert candidate not in evidence.arguments.content


@pytest.mark.parametrize("mismatch", ("operation", "request", "fence", "epoch"))
def test_operation_failure_capture_rejects_other_request_or_fence(mismatch: str) -> None:
    from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
    from elspeth.web.composer.audit_storage import ComposerOperationFailureFacts
    from elspeth.web.composer.private_diagnostic_facts import capture_failure_facts

    context = SessionOperationContext(SessionOperationFence("session-a", "compose-fence", "lease", 4), SessionOperationKind.COMPOSE)
    capture = ComposerOperationFailureFacts("durable-operation", "request", context, capture_failure_facts(RuntimeError("Private fact")))
    capture.validate_for(durable_operation_id="durable-operation", request_id="request", context=context)
    altered = replace(
        context,
        fence=replace(
            context.fence,
            operation_id="other-fence" if mismatch == "fence" else "compose-fence",
            operation_epoch=5 if mismatch == "epoch" else 4,
        ),
    )
    with pytest.raises(AuditIntegrityError):
        capture.validate_for(
            durable_operation_id="another-operation" if mismatch == "operation" else "durable-operation",
            request_id="another-request" if mismatch == "request" else "request",
            context=altered,
        )


def test_operation_failure_draft_preserves_bounded_facts_and_final_support_identity() -> None:
    from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
    from elspeth.web.composer.audit_storage import ComposerOperationFailureFacts, private_operation_failure_draft
    from elspeth.web.composer.private_diagnostic_facts import capture_failure_facts
    from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error

    context = SessionOperationContext(SessionOperationFence("session-a", "compose-fence", "lease", 4), SessionOperationKind.COMPOSE)
    original = ExceptionGroup("Private group", [RuntimeError("ordinary private detail " * 80) for _ in range(12)])
    facts = capture_failure_facts(original)
    capture = ComposerOperationFailureFacts("durable-operation", "request", context, facts)
    selected = project_composer_operation_error(original, request_id="request", diagnostic_id="11111111-1111-4111-8111-111111111111")
    draft = private_operation_failure_draft(capture, failure=selected)
    assert draft.role == "audit" and draft.inherit_composition_state is False
    assert draft.composition_state_id is None
    assert len(facts.canonical.encode("utf-8")) <= 8192
    evidence = ComposerDiagnosticEvidence.from_envelope(
        draft.tool_calls[0], expected_session_id="session-a", expected_operation_id="compose-fence"
    )
    assert evidence.result.content == facts.canonical
    assert evidence.tool_call_id == "operation:durable-operation"
    assert evidence.evidence_id.startswith("operation-failure:")
    assert evidence.status == "operation_failure"
    assert json.loads(evidence.arguments.content) == {
        "durable_operation_id": "durable-operation",
        "request_id": "request",
        "diagnostic_id": selected.diagnostic_id,
        "failure_code": "operation_failed",
        "correlation_kind": "internal_operation",
    }
    assert "ordinary private detail" not in selected.model_dump_json()


def test_complete_nested_authored_values_and_result_survive() -> None:
    arguments = _llm_node(
        {
            "provider": "openrouter",
            "model": "ordinary-model",
            "prompt_template": "Classify {{ row.case_study }}",
            "lookup": {"references": [{"id": "complex", "text": "Long normal policy"}], "enabled": False, "optional": None},
            "temperature": 0,
            "api_key": {"secret_ref": "classification_provider", "secret_scope": "user"},
        }
    )
    result = {"success": False, "error": "Review reference missing", "candidate": arguments}
    evidence = build(arguments, wire=json.dumps(arguments, indent=2), result=result, tool="upsert_node")
    assert json.loads(evidence.arguments.content) == arguments
    assert json.loads(evidence.result.content) == result
    assert evidence.wire_arguments.content == json.dumps(arguments, indent=2)
    assert evidence.arguments.disposition == "retained"
    restored = ComposerDiagnosticEvidence.from_envelope(evidence.to_envelope(), expected_session_id="session-a")
    assert restored == evidence


@pytest.mark.parametrize(
    "wire",
    [
        '{"patch":{"description":"first"},"patch":{"description":"last"}}',
        '{"patch":{"description":"last"},"patch":{"description":"first"}}',
        '{"patch":{"description":"first"},"pa\\u0074ch":{"description":"last"}}',
        '{"patch":{"description":"ordinary"}',
        '{"patch":{"description":"ordinary"}} trailing',
    ],
)
def test_ambiguous_or_malformed_wire_never_falls_back_to_raw(wire: str) -> None:
    arguments = _metadata("ordinary")
    evidence = build(arguments, wire=wire)
    assert evidence.wire_arguments.content is None
    assert evidence.wire_arguments.disposition == "unavailable"
    assert json.loads(evidence.arguments.content) == arguments


def test_escaped_credentials_are_filtered_and_wire_withheld() -> None:
    arguments = _llm_node(
        {"provider": "openrouter", "model": "ordinary-model", "prompt_template": "ordinary", "api_key": "opaque credential"}
    )
    wire = json.dumps(arguments).replace("api_key", "api\\u005fkey")
    recognized = "AKIA" + "R" * 16
    evidence = build(
        arguments,
        wire=wire,
        result={"ordinary_name": recognized, "explanation": "benign"},
        tool="upsert_node",
    )
    assert evidence.arguments.disposition == "filtered"
    assert json.loads(evidence.arguments.content)["options"]["api_key"] == "<redacted-secret>"
    assert "opaque credential" not in json.dumps(evidence.to_envelope())
    assert recognized not in json.dumps(evidence.to_envelope())
    assert evidence.result.disposition == "filtered"
    assert evidence.wire_arguments.content is None


def test_filter_findings_not_output_equality_decide_raw_eligibility() -> None:
    arguments = _database_output({"url": "<redacted-secret>", "table": "results"})
    wire = canonical_json(arguments)
    evidence = build(arguments, wire=wire, tool="set_output")
    assert evidence.wire_arguments.content is None
    assert evidence.arguments.disposition == "filtered"


@pytest.mark.parametrize(
    "marker",
    [{"secret_ref": "not-a-valid-name"}, {"secret_ref": "safe", "extra": "ordinary"}, {"secret_ref": "safe", "secret_scope": "invalid"}],
)
def test_invalid_secret_reference_is_removed(marker: object) -> None:
    arguments = _llm_node({"api_key": marker})
    evidence = build(arguments, tool="upsert_node")
    assert json.loads(evidence.arguments.content)["options"] == {"api_key": "<redacted-secret>"}


def test_plugin_declared_credential_and_structural_option_name() -> None:
    evidence = build(_database_output({"url": "opaque credential", "table": "output"}), tool="set_output")
    assert json.loads(evidence.arguments.content)["options"] == {"url": "<redacted-secret>", "table": "output"}
    evidence = build({"name": "provider", "option_key": "api_key", "target": "node", "target_id": "classifier"}, tool="wire_secret_ref")
    assert json.loads(evidence.arguments.content)["option_key"] == "api_key"


def test_nested_reference_data_does_not_acquire_plugin_credential_semantics() -> None:
    arguments = _llm_node(
        {
            "provider": "openrouter",
            "model": "ordinary-model",
            "prompt_template": "ordinary",
            "lookup": {"reference": {"plugin": "database", "options": {"url": "ordinary reference text"}}},
        }
    )
    assert json.loads(build(arguments, tool="upsert_node").arguments.content) == arguments


def test_unrelated_safe_wire_is_not_bound_to_other_arguments() -> None:
    evidence = build(_metadata("actual arguments"), wire=canonical_json(_metadata("different arguments")))
    assert evidence.wire_arguments.content is None
    assert evidence.wire_arguments.reasons == ("semantic_mismatch",)


def test_safe_wire_is_not_invented_for_alternate_cohort() -> None:
    evidence = build(_metadata("ordinary"))
    assert evidence.wire_arguments.reasons == ("not_recorded",)
    assert evidence.result.disposition == "not_returned"
    assert evidence.result.content is None


def test_filtered_content_tampering_and_cross_bindings_fail_closed() -> None:
    evidence = build(_metadata("ordinary"))
    envelope = evidence.to_envelope()
    envelope["evidence"]["arguments"]["content"] = '{"prompt":"changed"}'
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id="session-a")
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_envelope(evidence.to_envelope(), expected_session_id="other-session")
    envelope = evidence.to_envelope()
    envelope["tool_call_id"] = "different-call"
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id="session-a")
    assert is_diagnostic_evidence_envelope({"_kind": DIAGNOSTIC_EVIDENCE_KIND, "malformed": True})


def test_payload_cannot_claim_absence_with_retained_content() -> None:
    evidence = build(_metadata("ordinary"))
    with pytest.raises(AuditIntegrityError):
        replace(evidence.arguments, disposition="unavailable")


def test_planner_evidence_identity_is_separate_from_tool_call_identity() -> None:
    arguments = {"nodes": [], "edges": [], "outputs": []}
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=2,
        tool_call_id="reused-call",
        evidence_id="planner-response:provider-b:1:0",
        tool_name="emit_pipeline_proposal",
        status="received_response",
        arguments_canonical=canonical_json(arguments),
        result_canonical=None,
    )
    assert evidence.tool_call_id == "reused-call"
    assert evidence.evidence_id == "planner-response:provider-b:1:0"
    envelope = evidence.to_envelope()
    # Another well-formed identity, so the refusal comes from the envelope binding.
    envelope["evidence_id"] = "planner-response:provider-b:1:1"
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id="session-a")


def test_ordered_pipeline_authority_survives_filtering() -> None:
    from elspeth.web.composer.authority_hashing import composer_authority_canonical_json, restore_composer_authority_payload

    arguments = {
        "sources": {
            "second": {"plugin": "csv", "options": {"path": "second.csv"}},
            "first": {"plugin": "csv", "options": {"path": "first.csv"}},
        },
        "nodes": [{"node_type": "row_union", "branches": {"z": "z-edge", "a": "a-edge"}}],
    }
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name="set_pipeline",
        status="success",
        arguments_canonical=canonical_json(arguments),
        result_canonical=None,
        authority_arguments_canonical=composer_authority_canonical_json(arguments),
    )
    restored = restore_composer_authority_payload(json.loads(evidence.authority_arguments.content))
    assert list(restored["sources"]) == ["second", "first"]
    assert list(restored["nodes"][0]["branches"]) == ["z", "a"]


def test_recognized_key_credentials_are_removed_without_key_collision() -> None:
    secret_a = "sk-or-v1-" + "a" * 40
    secret_b = "sk-or-v1-" + "b" * 40
    arguments = {"patch": {"description": "ordinary", "unexpected": {secret_a: "one", secret_b: "two"}}}
    evidence = build(arguments, result={"ordinary": secret_a})
    assert json.loads(evidence.arguments.content) == {"patch": {"description": "ordinary", "unexpected": {}}}
    assert secret_a not in json.dumps(evidence.to_envelope())
    assert secret_b not in json.dumps(evidence.to_envelope())


def test_large_admitted_candidate_is_retained_beyond_old_scrubber_width() -> None:
    arguments = _llm_node(
        {
            "provider": "openrouter",
            "model": "ordinary-model",
            "prompt_template": "ordinary",
            "lookup": {"references": [f"ordinary-reference-{index}" for index in range(700)]},
        }
    )
    assert json.loads(build(arguments, tool="upsert_node").arguments.content) == arguments


def test_malformed_wrapper_is_not_misrepresented_as_authored_json() -> None:
    evidence = build({"_unparseable_arguments": '{"api\\u005fkey":"opaque"', "_truncated": False})
    assert evidence.arguments.content is None
    assert evidence.arguments.reasons == ("canonical_sentinel",)


def test_oversized_original_wire_is_explicitly_unavailable() -> None:
    evidence = build(_metadata("ordinary"), wire='"' + "a" * 1_048_576 + '"')
    assert evidence.wire_arguments.content is None
    assert evidence.wire_arguments.reasons == ("bounds",)


def test_outer_epoch_requires_exact_integer() -> None:
    envelope = build(_metadata("ordinary")).to_envelope()
    envelope["operation_epoch"] = True
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id="session-a")


@pytest.mark.parametrize("field", ["schema_version", "detector_version", "operation_epoch", "tool_name", "evidence_id"])
def test_stored_metadata_requires_exact_primitive_types(field: str) -> None:
    data = build(_metadata("ordinary")).to_dict()
    data[field] = True
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_dict(data)


@pytest.mark.parametrize("version", ["1", "2", "3", "5"])
def test_evidence_from_another_detector_version_is_refused(version: str) -> None:
    data = build(_metadata("ordinary")).to_dict()
    assert data["detector_version"] == "4"

    data["detector_version"] = version
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_dict(data)


def test_valid_reference_in_plugin_declared_slot_is_retained() -> None:
    arguments = _database_output({"url": {"secret_ref": "database_connection", "secret_scope": "org"}, "table": "results"})
    assert json.loads(build(arguments, tool="set_output").arguments.content) == arguments


def test_pipeline_output_declared_slot_is_filtered_in_the_call() -> None:
    """What a real result holds: test_recorded_call.py::test_no_real_result_and_no_state_ever_holds_a_literal_from_a_secret_option."""
    arguments = {"outputs": {"warehouse": {"plugin": "database", "options": {"url": "opaque credential", "table": "benign"}}}}
    evidence = build(arguments, tool="set_pipeline", result={"success": False})
    assert "opaque credential" not in json.dumps(evidence.to_envelope())
    assert (evidence.arguments.disposition, evidence.result.disposition) == ("filtered", "retained")


@pytest.mark.parametrize("content", ['{"x":1,"x":2}', '{ "x": 1 }', "NaN"])
def test_corrupt_owned_canonical_source_fails_closed(content: str) -> None:
    with pytest.raises(AuditIntegrityError):
        build_private_tool_evidence(
            session_id="session-a",
            operation_id="operation-a",
            operation_epoch=1,
            tool_call_id="call-a",
            tool_name="set_metadata",
            status="success",
            arguments_canonical=content,
            result_canonical=None,
        )


def test_pipeline_envelope_wire_is_eligible_for_same_semantic_candidate() -> None:
    arguments = {"sources": {}, "nodes": [], "edges": [], "outputs": []}
    wire = json.dumps({"pipeline": arguments}, indent=2)
    evidence = build(arguments, wire=wire, tool="set_pipeline")
    assert evidence.wire_arguments.content == wire


def test_plugin_schema_covers_existing_output_edits() -> None:
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name="patch_output_options",
        status="success",
        arguments_canonical=canonical_json({"sink_name": "database_output", "patch": {"url": "opaque credential", "table": "benign"}}),
        result_canonical=None,
    )
    assert json.loads(evidence.arguments.content)["patch"] == {"url": "<redacted-secret>", "table": "benign"}


def test_pluginless_output_patch_filters_declared_secret_and_undeclared_places() -> None:
    arguments = {
        "sink_name": "database_output",
        "url": "ordinary outer URL",
        "patch": {
            "url": "opaque database credential",
            "table": "output",
            "reference": {"url": "ordinary reference URL", "options": {"url": "ordinary nested options URL"}},
        },
    }
    evidence = build(arguments, tool="patch_output_options", wire=json.dumps(arguments))
    projected = json.loads(evidence.arguments.content)
    assert projected["patch"]["url"] == "<redacted-secret>"
    assert projected["url"].startswith("<text filtered:")
    assert projected["patch"]["reference"]["url"].startswith("<text filtered:")
    assert evidence.wire_arguments.content is None


def test_plugin_declared_slot_does_not_spread_to_nested_reference_urls() -> None:
    arguments = _llm_node(
        {
            "provider": "openrouter",
            "model": "ordinary-model",
            "prompt_template": "ordinary",
            "api_key": "opaque credential",
            "lookup": {"reference": {"url": "ordinary reference URL"}},
        }
    )
    projected = json.loads(build(arguments, tool="upsert_node").arguments.content)
    assert projected["options"]["api_key"] == "<redacted-secret>"
    assert projected["options"]["lookup"] == arguments["options"]["lookup"]


def test_failure_arguments_are_owned_only_when_the_caller_says_so() -> None:
    arguments = {"private_fact": "ordinary internal value"}
    model_call = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        evidence_id=diagnostic_evidence_identity("operation-failure", "operation-a"),
        tool_name="composer_failure",
        status="operation_failure",
        arguments_canonical=canonical_json(arguments),
        result_canonical=None,
    )
    owned = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-b",
        evidence_id=diagnostic_evidence_identity("operation-failure", "operation-b"),
        tool_name="composer_failure",
        status="operation_failure",
        arguments_canonical=canonical_json(arguments),
        result_canonical=None,
        own_arguments=True,
    )

    assert "ordinary internal value" not in cast(str, model_call.arguments.content)
    assert json.loads(cast(str, owned.arguments.content)) == arguments


def test_planner_emit_authority_preserves_wrapped_pipeline_order() -> None:
    from elspeth.web.composer.authority_hashing import project_composer_authority_payload, restore_composer_authority_payload

    pipeline = {"sources": {"z": {"plugin": "csv"}, "a": {"plugin": "csv"}}, "nodes": [], "edges": [], "outputs": []}
    arguments = {"pipeline": pipeline}
    authority = {"pipeline": project_composer_authority_payload(pipeline)}
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="emit-a",
        evidence_id=diagnostic_evidence_identity("planner-candidate", "namespace-a:1:emit-a"),
        tool_name="emit_pipeline_proposal",
        status="received_not_dispatched",
        arguments_canonical=canonical_json(arguments),
        authority_arguments_canonical=canonical_json(authority),
        result_canonical=None,
        raw_arguments=json.dumps(arguments),
    )
    retained_authority = json.loads(evidence.authority_arguments.content)
    assert list(restore_composer_authority_payload(retained_authority["pipeline"])["sources"]) == ["z", "a"]
    assert evidence.wire_arguments.content == json.dumps(arguments)
    assert ComposerDiagnosticEvidence.from_envelope(evidence.to_envelope(), expected_session_id="session-a") == evidence


def test_authority_projection_bound_does_not_lose_admitted_generic_arguments() -> None:
    from elspeth.web.composer.authority_hashing import composer_authority_canonical_json

    arguments = {"sources": {f"source_{index}": None for index in range(3400)}, "nodes": [], "edges": [], "outputs": []}
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name="set_pipeline",
        status="arg_error",
        arguments_canonical=canonical_json(arguments),
        authority_arguments_canonical=composer_authority_canonical_json(arguments),
        result_canonical=None,
    )
    assert json.loads(evidence.arguments.content) == arguments
    assert evidence.authority_arguments.disposition == "unavailable"
    assert evidence.authority_arguments.reasons == ("bounds",)


def test_raw_number_outside_canonical_domain_is_explicitly_unavailable() -> None:
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name="set_metadata",
        status="arg_error",
        arguments_canonical=canonical_json({"_canonicalization_error": "unsupported numeric domain"}),
        result_canonical=None,
        raw_arguments='{"value":1152921504606846976}',
        error_category="canonicalization",
    )
    assert evidence.arguments.disposition == "unavailable"
    assert evidence.wire_arguments.disposition == "unavailable"
    assert evidence.wire_arguments.reasons == ("unsupported",)
    assert evidence.wire_arguments.content is None


def test_owned_canonical_number_outside_canonical_domain_is_corruption() -> None:
    with pytest.raises(AuditIntegrityError):
        build_private_tool_evidence(
            session_id="session-a",
            operation_id="operation-a",
            operation_epoch=1,
            tool_call_id="call-a",
            tool_name="set_metadata",
            status="success",
            arguments_canonical='{"value":1152921504606846976}',
            result_canonical=None,
        )


def test_owned_integral_float_canonical_roundtrip_is_preserved() -> None:
    arguments = _llm_node({"provider": "openrouter", "model": "ordinary-model", "prompt_template": "ordinary", "temperature": 1e17})
    evidence = build(arguments, result={"threshold": 1e17}, tool="upsert_node")
    assert evidence.arguments.content == canonical_json(arguments)
    assert evidence.result.disposition == "retained"
    assert ComposerDiagnosticEvidence.from_envelope(evidence.to_envelope(), expected_session_id="session-a") == evidence


@pytest.mark.parametrize(
    ("tool", "component_type", "ordinary_name"),
    (
        ("patch_source_options", "source", "path"),
        ("patch_node_options", "transform", "prompt_template"),
        ("patch_output_options", "sink", "table"),
    ),
)
def test_a_patch_that_names_no_plugin_withholds_every_declared_option(tool: str, component_type: str, ordinary_name: str) -> None:
    from elspeth.web.composer.recorded_call import _plugin_schemas
    from elspeth.web.secrets.ref_policy import plugin_secret_config_paths

    component = cast(Literal["source", "transform", "sink"], component_type)
    declared = sorted(
        {path for plugin in _plugin_schemas(component) for path in plugin_secret_config_paths(component, plugin) if len(path) == 1}
    )
    assert declared
    for (name,) in declared:
        evidence = build({"patch": {name: "plain private words", ordinary_name: "plain open words"}}, tool=tool)
        assert json.loads(evidence.arguments.content)["patch"][ordinary_name] == "plain open words"
        assert "plain private words" not in evidence.arguments.content
