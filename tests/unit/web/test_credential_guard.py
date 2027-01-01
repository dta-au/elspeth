"""Web/Composer control-plane credential refusal tests."""

from __future__ import annotations

import base64
import hashlib
import json
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.composer_messages import AssistantMessage, UserMessage, lower_for_provider
from elspeth.web import credential_scan
from elspeth.web.composer import advisor_context, provider_gateway
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.prompt_guard import PromptGuardMode, prompt_guard_user_scope
from elspeth.web.composer.provider_gateway import ProviderGateway
from elspeth.web.composer.provider_quota import ProviderCallCustody, ProviderInvocationFamily, ProviderInvocationOwner
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionRestoreError, CompositionState
from elspeth.web.credential_guard import (
    CredentialMaterialRefused,
    credential_material_tool_arguments_projection,
    require_no_credential_material,
    require_no_credential_material_for_tool,
    require_no_credential_material_in_state,
    require_no_credential_material_in_tool_wire,
)
from elspeth.web.sessions.routes.workflow.approvals import ApprovalDecisionBody, ApprovalRequestBody
from elspeth.web.sessions.routes.workflow.library import CurateLibraryEntryRequest, PublishLibraryEntryRequest
from elspeth.web.sessions.routes.workflow.reviews import AttestBody, RequestReviewBody
from tests.fixtures import provider_custody as provider_custody_fixtures
from tests.unit.web.composer._advisor_request_builders import advisor_request
from tests.unit.web.composer._helpers import _make_llm_response, _make_settings

provider_custody = provider_custody_fixtures.provider_custody
_fenced_provider_owner = provider_custody_fixtures._fenced_provider_owner


def _credential(fill: str = "a", marker: str = "sk-") -> str:
    return marker + fill * 20 + "T3Bl" + "bkFJ" + fill.upper() * 20


def _field_mapper_node(mapping: dict[str, str]) -> dict[str, Any]:
    return {
        "id": "rename_customer",
        "node_type": "transform",
        "plugin": "field_mapper",
        "input": "rows",
        "on_success": "output",
        "on_error": "discard",
        "options": {"mapping": mapping, "schema": {"mode": "observed"}},
    }


def _field_mapper_state() -> CompositionState:
    return CompositionState.from_dict(
        {
            "sources": {},
            "nodes": [_field_mapper_node({"customer_key": "customer_id"})],
            "edges": [],
            "outputs": [],
            "metadata": {"name": "synthetic", "description": ""},
            "version": 1,
        }
    )


def test_owned_frozen_tool_arguments_are_read_through_the_same_declared_places() -> None:
    require_no_credential_material_for_tool(
        "get_plugin_schema", MappingProxyType({"plugin_type": "transform", "name": "web_scrape"}), surface="test"
    )
    node = _field_mapper_node({"customer": "customer_id"})
    node["plugin"] = "llm"
    node["options"] = MappingProxyType({"api_key": _credential()})
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("upsert_node", MappingProxyType(node), surface="test")


@pytest.mark.parametrize("surface", ("wire", "semantic", "state"))
def test_owned_field_mapper_labels_are_not_credential_slots(surface: str) -> None:
    from elspeth.plugins.transforms.field_mapper import FieldMapperConfig

    node = _field_mapper_node({"customer_key": "customer_id"})
    assert FieldMapperConfig.model_validate(node["options"]).declared_input_fields == frozenset({"customer_key"})
    if surface == "wire":
        require_no_credential_material_in_tool_wire("upsert_node", json.dumps(node), surface="test")
    elif surface == "semantic":
        require_no_credential_material_for_tool("upsert_node", node, surface="test")
    else:
        require_no_credential_material_in_state(_field_mapper_state(), surface="test")


def test_owned_field_mapper_patch_labels_are_not_credential_slots() -> None:
    patch = {"node_id": "rename_customer", "patch": {"mapping": {"customer_key": "customer_id"}}}
    require_no_credential_material_in_tool_wire("patch_node_options", json.dumps(patch), surface="test")
    require_no_credential_material_for_tool("patch_node_options", patch, surface="test")


@pytest.mark.parametrize("status", ("pending", "resolved"))
@pytest.mark.parametrize("surface", ("wire", "semantic", "state", "patch"))
def test_field_mapper_authoring_metadata_preserves_label_domain(status: str, surface: str) -> None:
    import hashlib

    from elspeth.web.interpretation_state import parse_interpretation_requirements

    draft = "Rename the customer identifier."
    node = _field_mapper_node({"customer_key": "customer_id"})
    node["options"]["interpretation_requirements"] = [
        {
            "id": "rename-review",
            "kind": "pipeline_decision",
            "user_term": "customer identifier",
            "status": status,
            "draft": draft,
            "event_id": "review-event" if status == "resolved" else None,
            "accepted_value": draft if status == "resolved" else None,
            "accepted_artifact_hash": hashlib.sha256(draft.encode()).hexdigest() if status == "resolved" else None,
            "resolved_prompt_template_hash": None,
        }
    ]
    assert parse_interpretation_requirements(node["options"])[0]["status"] == status
    data = _field_mapper_state().to_dict()
    data["nodes"] = [node]
    state = CompositionState.from_dict(data)
    if surface == "wire":
        require_no_credential_material_in_tool_wire("upsert_node", json.dumps(node), surface="test")
    elif surface == "semantic":
        require_no_credential_material_for_tool("upsert_node", node, surface="test")
    elif surface == "state":
        require_no_credential_material_in_state(state, surface="test")
    else:
        require_no_credential_material_for_tool(
            "patch_node_options",
            {"node_id": node["id"], "patch": {"mapping": {"customer_key": "customer_number"}}},
            surface="test",
        )


def test_field_mapper_authoring_metadata_names_are_not_credential_slots() -> None:
    node = _field_mapper_node({"customer_key": "customer_id"})
    node["options"]["interpretation_requirements"] = [{"api_key": "low-entropy-secret"}]
    require_no_credential_material_in_tool_wire("upsert_node", json.dumps(node), surface="test")
    require_no_credential_material_for_tool("upsert_node", node, surface="test")


def test_field_mapper_authoring_metadata_known_format_is_still_scanned() -> None:
    node = _field_mapper_node({"customer_key": "customer_id"})
    node["options"]["interpretation_requirements"] = [{"draft": _credential()}]
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_in_tool_wire("upsert_node", json.dumps(node), surface="test")
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("upsert_node", node, surface="test")


@pytest.mark.parametrize("tool", ("set_pipeline", "emit_pipeline_proposal", "splice_transform"))
def test_owned_field_mapper_labels_cover_identity_bearing_tool_domains(tool: str) -> None:
    node = _field_mapper_node({"customer_key": "customer_id"})
    arguments = (
        {"predecessor_id": "source", "successor_id": "output", "node": {"plugin": node["plugin"], "options": node["options"]}}
        if tool == "splice_transform"
        else {"pipeline": {"nodes": [node]}}
    )
    require_no_credential_material_in_tool_wire(tool, json.dumps(arguments), surface="test")
    require_no_credential_material_for_tool(tool, arguments, surface="test")


@pytest.mark.parametrize("change", ("token", "private_key", "url"))
def test_field_mapper_domain_refuses_recognized_value_formats(change: str) -> None:
    node = _field_mapper_node({"customer_key": "customer_id"})
    node["options"]["mapping"]["customer_key"] = {
        "token": _credential(),
        "private_key": "-----BEGIN PRIVATE KEY-----",  # secret-scan: allow-this-line
        "url": "https://synthetic:password@example.test",
    }[change]
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("upsert_node", node, surface="test")


def _guard_component_payload(component_type: str, plugin: object, *, option_values: dict[str, str]) -> dict[str, Any]:
    component = {"plugin": plugin, "options": option_values}
    state_data: dict[str, Any] = {
        "sources": {},
        "nodes": [],
        "edges": [],
        "outputs": [],
        "metadata": {"name": "", "description": ""},
        "version": 1,
    }
    if component_type == "source":
        state_data["sources"] = {"source": {"on_success": "output", "on_validation_failure": "discard", **component}}
    elif component_type == "transform":
        state_data["nodes"] = [
            {"id": "transform", "node_type": "transform", "input": "rows", "on_success": "output", "on_error": "discard", **component}
        ]
    else:
        state_data["outputs"] = [{"name": "output", "on_write_failure": "discard", **component}]
    return state_data


@pytest.mark.parametrize(("component_type", "plugin"), [("source", "csv"), ("transform", "field_mapper"), ("sink", "json")])
@pytest.mark.parametrize("credential", [False, True], ids=["ordinary", "credential"])
def test_state_guard_scans_admitted_components(component_type: str, plugin: str, credential: bool) -> None:
    synthetic = _credential()
    options = {"api_key": synthetic} if credential else {"note": "ordinary"}
    state = CompositionState.from_dict(_guard_component_payload(component_type, plugin, option_values=options))

    if credential:
        with pytest.raises(CredentialMaterialRefused) as refusal:
            require_no_credential_material_in_state(state, surface="test_surface")
        assert synthetic not in str(refusal.value)
        assert synthetic not in json.dumps(refusal.value.to_payload())
    else:
        require_no_credential_material_in_state(state, surface="test_surface")


@pytest.mark.parametrize(("component_type", "field"), [("source", "source"), ("transform", "node"), ("sink", "output")])
@pytest.mark.parametrize("plugin", [[], {}], ids=["list", "mapping"])
@pytest.mark.parametrize("credential", [False, True], ids=["ordinary", "credential"])
def test_malformed_component_plugins_are_rejected_at_restore_and_do_not_hide_tool_wire_credentials(
    component_type: str, field: str, plugin: object, credential: bool
) -> None:
    synthetic = _credential()
    options = {"api_key": synthetic} if credential else {"note": "ordinary"}
    stored = _guard_component_payload(component_type, plugin, option_values=options)

    with pytest.raises(CompositionRestoreError) as restore:
        CompositionState.from_dict(stored)
    assert str(restore.value) == f"{field}.plugin must be text"

    # The provider's raw tool-argument scan is independent of stored-state
    # admission. A malformed plugin must not hide options from that scan.
    arguments = {name: stored[name] for name in ("sources", "nodes", "edges")}
    arguments["outputs"] = [
        {("sink_name" if key == "name" else key): value for key, value in output.items()} for output in stored["outputs"]
    ]
    wire = json.dumps(arguments)
    if credential:
        with pytest.raises(CredentialMaterialRefused) as refusal:
            require_no_credential_material_in_tool_wire("set_pipeline", wire, surface="composer_provider_response")
        payload = refusal.value.to_payload()
        assert payload["failure_code"] == "credential_material_rejected"
        assert payload["surface"] == "composer_provider_response"
        assert synthetic not in str(refusal.value)
        assert synthetic not in json.dumps(payload)
    else:
        require_no_credential_material_in_tool_wire("set_pipeline", wire, surface="composer_provider_response")


def test_state_guard_still_scans_database_url_as_a_credential_field() -> None:
    state = CompositionState.from_dict(
        {
            "sources": {},
            "nodes": [],
            "edges": [],
            "outputs": [{"name": "output", "plugin": "database", "options": {"url": "low-entropy-secret"}, "on_write_failure": "discard"}],
            "metadata": {"name": "", "description": ""},
            "version": 1,
        }
    )

    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_in_state(state, surface="test_surface")


def _declared_option_calls(tool_name: str, value: object) -> tuple[dict[str, Any], ...]:
    source = {"plugin": "llm", "options": {"api_key": value}}
    node = {"plugin": "llm", "options": {"api_key": value}}
    output = {"plugin": "database", "options": {"url": value}}
    if tool_name in {"set_source", "set_source_from_blob", "set_source_from_blobs"}:
        return (source,)
    if tool_name == "patch_source_options":
        return ({"patch": {"api_key": value}},)
    if tool_name == "upsert_node":
        return (node,)
    if tool_name == "splice_transform":
        return ({"node": node},)
    if tool_name == "patch_node_options":
        return ({"patch": {"api_key": value}},)
    if tool_name == "set_output":
        return (output,)
    if tool_name == "patch_output_options":
        return ({"patch": {"url": value}},)
    if tool_name == "set_pipeline":
        return (
            {"sources": {"records": source}, "nodes": [], "outputs": []},
            {"sources": {}, "nodes": [node], "outputs": []},
            {"sources": {}, "nodes": [], "outputs": [output]},
        )
    if tool_name == "emit_pipeline_proposal":
        return ({"pipeline": {"nodes": [node]}},)
    raise AssertionError(f"uncovered options tool: {tool_name}")


@pytest.mark.parametrize(
    "tool_name",
    (
        "set_source",
        "set_source_from_blob",
        "set_source_from_blobs",
        "patch_source_options",
        "upsert_node",
        "splice_transform",
        "patch_node_options",
        "set_output",
        "patch_output_options",
        "set_pipeline",
        "emit_pipeline_proposal",
    ),
)
def test_each_options_tool_refuses_plain_declared_values_and_allows_references(tool_name: str) -> None:
    for arguments in _declared_option_calls(tool_name, "ordinary-private-value"):
        with pytest.raises(CredentialMaterialRefused):
            require_no_credential_material_for_tool(tool_name, arguments, surface="composer_tool_arguments")

    for reference in ({"secret_ref": "NAME"}, "${NAME}"):
        for arguments in _declared_option_calls(tool_name, reference):
            require_no_credential_material_for_tool(tool_name, arguments, surface="composer_tool_arguments")


def test_undeclared_secret_sounding_option_name_does_not_make_an_ordinary_value_a_credential() -> None:
    require_no_credential_material_for_tool(
        "set_source",
        {"plugin": "csv", "options": {"api_key": "ordinary-value"}},
        surface="composer_tool_arguments",
    )


def test_unknown_plugin_does_not_borrow_transform_declarations() -> None:
    require_no_credential_material_for_tool(
        "upsert_node",
        {"plugin": "not_registered", "options": {"api_key": "ordinary-private-value", "path": "ordinary/location.txt"}},
        surface="composer_tool_arguments",
    )
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool(
            "upsert_node",
            {"plugin": "not_registered", "options": {"ordinary": _credential()}},
            surface="composer_tool_arguments",
        )


def test_nested_declared_option_is_refused_at_tool_admission() -> None:
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool(
            "set_output",
            {"plugin": "dataverse", "options": {"auth": {"client_secret": "ordinary-private-value"}}},
            surface="composer_tool_arguments",
        )


@pytest.mark.parametrize("text", ["111-22-3333", "4111 1111 1111 1111"])
def test_workflow_metadata_keeps_text_that_looks_like_personal_data(text: str) -> None:
    assert ApprovalRequestBody(approver_identity_id="reviewer", note=text).note == text
    assert ApprovalDecisionBody(decision="approved", note=text).note == text
    assert RequestReviewBody(state_id="state", note=text).note == text
    assert AttestBody(verdict="signed_off", note=text).note == text
    assert PublishLibraryEntryRequest(title=text).title == text
    assert CurateLibraryEntryRequest(note=text).note == text


def test_structured_refusal_contains_only_closed_evidence() -> None:
    candidate = _credential()

    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material({"ordinary": candidate}, (), surface="test_surface")

    payload = caught.value.to_payload()
    assert payload == {
        "error_type": "credential_material_rejected",
        "failure_code": "credential_material_rejected",
        "detail": (
            'This content seems to contain a secret key: text starting with "sk-" (API key), in line 1. '
            "It was stopped. Please remove the key. If this is not a key, please contact your administrator."
        ),
        "category": "token_shape",
        "surface": "test_surface",
        "detector_version": "4",
    }
    assert candidate not in repr(caught.value)
    assert candidate not in repr(payload)


def test_user_refusal_names_only_the_fixed_signature_and_line() -> None:
    candidate = _credential("u", "sk-proj-")

    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material(f"first\nsecond\n{candidate}", (), surface="web_message_ingress")

    assert caught.value.detail == (
        'Your message seems to contain a secret key: text starting with "sk-proj-" (OpenAI API key), in line 3. '
        "It was not sent to the model. Please remove the key and store it under Secrets instead. "
        "If this is not a key, please contact your administrator."
    )
    assert candidate not in caught.value.detail
    assert candidate[8:] not in caught.value.detail


def test_middle_marker_and_declared_path_refusals_name_safe_metadata() -> None:
    azure_candidate = "a" * 76 + "+ASt" + "b" * 5 + "A" + "=="

    with pytest.raises(CredentialMaterialRefused) as azure:
        require_no_credential_material(azure_candidate, (), surface="web_message_ingress")
    with pytest.raises(CredentialMaterialRefused) as typed:
        require_no_credential_material({"api_key": "literal-value"}, (("api_key",),), surface="web_message_ingress")

    assert 'text containing "+ASt" (Azure Storage key)' in azure.value.detail
    assert azure_candidate not in azure.value.detail
    assert 'secret value in field "api_key"' in typed.value.detail


@pytest.mark.parametrize(
    "surface",
    [
        "composer_provider_response",
        "composer_planner_response",
        "composer_advisor_response",
        "composer_provider_thinking",
        "composer_tool_arguments",
        "composer_tool_batch",
        "composer_provider_response",
        "composer_recovery_reply",
    ],
)
def test_model_output_refusal_identifies_model_and_keeps_evidence_closed(surface: str) -> None:
    candidate = _credential()

    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material({"ordinary": candidate}, (), surface=surface)

    detail = (
        "The model's answer held something that looks like a secret key, so it was blocked. "
        "ELSPETH discarded that answer. Please try the request again; if this keeps happening, contact your administrator."
    )
    assert str(caught.value) == detail
    assert caught.value.from_model_output
    assert caught.value.to_payload() == {
        "error_type": "credential_material_rejected",
        "failure_code": "credential_material_rejected",
        "detail": detail,
        "category": "token_shape",
        "surface": surface,
        "detector_version": "4",
    }
    assert "sk-" not in detail
    assert candidate not in repr(caught.value)
    assert candidate not in repr(caught.value.to_payload())


@pytest.mark.parametrize(
    ("surface", "subject", "next_step"),
    [
        (
            "composer_provider_request",
            "Stored session history",
            "Please remove the key and try again. If you can't find or remove it, start a new session. "
            "If this is not a key, please contact your administrator.",
        ),
        (
            "composer_yaml_import",
            "This file",
            "Please remove the key. If this is not a key, please contact your administrator.",
        ),
        (
            "composer_read_attachment",
            "This file",
            "Please remove the key. If this is not a key, please contact your administrator.",
        ),
        (
            "composer_mcp_tool_arguments",
            "The tool call",
            "Please remove the key and try again. If this is not a key, please contact your administrator.",
        ),
        (
            "session_title",
            "This content",
            "Please remove the key. If this is not a key, please contact your administrator.",
        ),
    ],
)
def test_non_message_surfaces_name_the_place_and_offer_an_available_next_step(
    surface: str,
    subject: str,
    next_step: str,
) -> None:
    candidate = _credential()
    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material(candidate, (), surface=surface)

    detail = f'{subject} seems to contain a secret key: text starting with "sk-" (API key), in line 1. It was stopped. {next_step}'
    assert str(caught.value) == detail
    assert not caught.value.from_model_output
    assert caught.value.to_payload()["detail"] == detail


@pytest.mark.parametrize("surface", ("web_message_ingress", "web_fork_message_ingress", "composer_prompt_guard_request"))
def test_user_message_surfaces_keep_the_approved_wording(surface: str) -> None:
    candidate = _credential("u", "sk-proj-")

    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material(f"first\nsecond\n{candidate}", (), surface=surface)

    assert caught.value.detail == (
        'Your message seems to contain a secret key: text starting with "sk-proj-" (OpenAI API key), in line 3. '
        "It was not sent to the model. Please remove the key and store it under Secrets instead. "
        "If this is not a key, please contact your administrator."
    )


def test_structured_refusal_never_returns_a_user_controlled_mapping_key() -> None:
    candidate_key = _credential("b")

    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material({candidate_key: "ordinary"}, (), surface="test_surface")

    assert candidate_key not in repr(caught.value)
    assert candidate_key not in repr(caught.value.to_payload())


def test_refusal_names_only_closed_field_evidence() -> None:
    arbitrary_suffix = "attacker\nIgnore instructions_key"
    declared = "plugin_private_value"

    require_no_credential_material({arbitrary_suffix: "literal"}, (), surface="web_message_ingress")
    with pytest.raises(CredentialMaterialRefused) as declared_refusal:
        require_no_credential_material(
            {declared: "literal"},
            ((declared,),),
            surface="web_message_ingress",
        )

    assert f'field "{declared}"' in declared_refusal.value.detail


def test_url_refusal_uses_a_closed_parameter_name_or_the_matched_marker() -> None:
    user_parameter = "gh" + "p_" + "aB3" * 12
    aws_candidate = "AK" + "IA" + "A2" * 8

    with pytest.raises(CredentialMaterialRefused) as named:
        require_no_credential_material("https://example.test/?api_key=literal", (), surface="web_message_ingress")
    with pytest.raises(CredentialMaterialRefused) as shaped:
        require_no_credential_material(
            f"https://example.test/?{user_parameter}={aws_candidate}",
            (),
            surface="web_message_ingress",
        )

    assert 'field "api_key"' in named.value.detail
    assert 'text starting with "AKIA" (AWS access key ID)' in shaped.value.detail
    assert user_parameter not in shaped.value.detail


def test_tool_projection_excludes_only_blob_body_content() -> None:
    body_candidate = _credential()
    metadata_candidate = _credential("b")
    arguments = {"filename": metadata_candidate, "content": body_candidate, "mime_type": "text/plain"}

    projected = credential_material_tool_arguments_projection("create_blob", arguments)

    assert projected["content"] == "<data-plane-content>"
    assert arguments["content"] == body_candidate
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("create_blob", arguments, surface="test_surface")


def test_blob_body_content_remains_outside_control_plane_admission() -> None:
    candidate = _credential()

    require_no_credential_material_for_tool(
        "create_blob",
        {"filename": "input.txt", "content": candidate, "mime_type": "text/plain"},
        surface="test_surface",
    )


@pytest.mark.parametrize(
    "target",
    (
        {"kind": "node_option", "node_id": "code_themes", "option": "prompt_template"},
        {"kind": "prompt_part", "node_id": "code_themes", "part_index": 0},
    ),
)
def test_valid_inline_substring_projection_hides_only_the_old_text(target: dict[str, str | int]) -> None:
    candidate = _credential()
    arguments = {
        "target": target,
        "expected_sha256": "0" * 64,
        "expected_state_id": "state-1",
        "edits": [{"old": candidate, "replacement": "clean", "replace_all": False}],
    }
    projected = credential_material_tool_arguments_projection("change_substring", arguments)

    assert projected["edits"][0]["old"] == "<text-to-replace>"
    assert arguments["edits"][0]["old"] == candidate
    require_no_credential_material_for_tool("change_substring", arguments, surface="composer_tool_arguments")


def test_inline_substring_replacement_remains_in_credential_projection() -> None:
    candidate = _credential()
    arguments = {
        "target": {"kind": "node_option", "node_id": "code_themes", "option": "prompt_template"},
        "edits": [{"old": "benign", "replacement": candidate, "replace_all": False}],
    }

    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("change_substring", arguments, surface="composer_tool_arguments")


def test_benign_inline_substring_edit_passes_credential_projection() -> None:
    arguments = {
        "target": {"kind": "node_option", "node_id": "code_themes", "option": "prompt_template"},
        "edits": [{"old": "benign", "replacement": "clean", "replace_all": False}],
    }
    assert credential_material_tool_arguments_projection("change_substring", arguments) == arguments
    require_no_credential_material_for_tool("change_substring", arguments, surface="test_surface")


def test_invalid_blob_substring_fragments_are_scanned_by_credential_guard() -> None:
    candidate = _credential()
    arguments = {
        "target": {"kind": "blob", "blob_id": "test-blob"},
        "edits": [{"old": candidate, "replacement": candidate, "replace_all": False}],
    }
    projected = credential_material_tool_arguments_projection("change_substring", arguments)
    assert projected == arguments
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("change_substring", arguments, surface="composer_tool_arguments")


def test_wire_secret_ref_scans_the_option_name_without_treating_it_as_a_secret_value() -> None:
    arguments = {"name": "OPENROUTER_API_KEY", "target": "source", "option_key": "api_key"}

    require_no_credential_material_for_tool("wire_secret_ref", arguments, surface="test_surface")

    assert arguments["option_key"] == "api_key"
    assert credential_material_tool_arguments_projection("wire_secret_ref", arguments) == {
        "name": "OPENROUTER_API_KEY",
        "target": "source",
        "structural_option_name": "api_key",
    }


def test_wire_secret_ref_rejects_a_credential_embedded_in_the_structural_option_name() -> None:
    candidate = _credential()

    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool(
            "wire_secret_ref",
            {"name": "OPENROUTER_API_KEY", "target": "source", "option_key": candidate},
            surface="test_surface",
        )


def test_set_pipeline_wire_projection_excludes_nested_inline_blob_body_only() -> None:
    body_candidate = _credential()
    metadata_candidate = _credential("b")
    arguments = {
        "pipeline": {
            "source": {
                "plugin": "csv",
                "options": {},
                "inline_blob": {"filename": metadata_candidate, "content": body_candidate},
            }
        }
    }

    projected = credential_material_tool_arguments_projection("set_pipeline", arguments)

    assert projected["pipeline"]["source"]["inline_blob"]["content"] == "<data-plane-content>"
    assert arguments["pipeline"]["source"]["inline_blob"]["content"] == body_candidate
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("set_pipeline", arguments, surface="test_surface")


def test_set_pipeline_wire_allows_nested_inline_blob_body_content() -> None:
    candidate = _credential()
    raw = '{"pipeline":{"source":{"plugin":"csv","options":{},"inline_blob":{"filename":"input.csv","content":"' + candidate + '"}}}}'

    require_no_credential_material_in_tool_wire("set_pipeline", raw, surface="test_surface")


def test_valid_tool_wire_is_decoded_before_scanning_json_escapes() -> None:
    raw = json.dumps({"note": _credential()}).replace("-", r"\u002d")

    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_in_tool_wire("unknown_tool", raw, surface="test_surface")


@pytest.mark.parametrize("entrance", ("provider-door", "batch", "dispatcher"))
def test_each_tool_guard_refuses_a_declared_literal_inside_the_set_pipeline_envelope_with_nonfinite_json(entrance: str) -> None:
    literal = "ordinary-private-value"
    raw = (
        '{"pipeline":{"nodes":[{"id":"step","node_type":"transform","plugin":"llm",'
        '"options":{"api_key":"ordinary-private-value","temperature":NaN}}]}}'
    )
    with pytest.raises(CredentialMaterialRefused) as caught:
        if entrance == "dispatcher":
            require_no_credential_material_for_tool("set_pipeline", json.loads(raw)["pipeline"], surface="composer_tool_arguments")
        else:
            require_no_credential_material_in_tool_wire("set_pipeline", raw, surface="composer_provider_response")
    assert literal not in json.dumps(caught.value.to_payload())


@pytest.mark.parametrize(
    "raw",
    (
        '{"api_key":' + json.dumps(_credential()) + ',"api_key":null}',
        '{"api_key":null,"api_key":' + json.dumps(_credential()) + ',"api_key":null}',
        '{"patch":{"api_key":' + json.dumps(_credential()) + ',"api_key":null}}',
        '{"patch":{"api_key":' + json.dumps(_credential()) + '},"patch":{}}',
        '{"patch":[{"options":{"api_key":' + json.dumps(_credential()) + '},"options":1}],"patch":2}',
        '{"api_key":' + json.dumps(_credential()) + ',"api\\u005fkey":null}',
        '{"patch":{"options":{"api_key":' + json.dumps(_credential()) + ',"api\\u005fkey":null}}}',
        '{"patch":[1,{"api_key":' + json.dumps(_credential()) + ',"api\\u005fkey":null}]}',
    ),
    ids=[f"repeated-declared-{number}" for number in range(1, 9)],
)
def test_every_member_of_a_tool_wire_is_scanned(raw: str) -> None:
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_in_tool_wire("unknown_tool", raw, surface="test_surface")
    require_no_credential_material_in_tool_wire(
        "unknown_tool",
        raw.replace(json.dumps(_credential()), "null"),
        surface="test_surface",
    )


@pytest.mark.parametrize(
    "raw",
    (
        '{"name":"a","name":"b","api_key":"plain-words"}',
        '{"name":"a","name":"b","api\\u005fkey":"plain-words"}',
        '{"name":"a","name":"b","token":"plain-words"}',
        '{"name":"a","name":"b","db_password":"plain-words"}',
    ),
)
def test_final_undeclared_wire_members_keep_ordinary_values(raw: str) -> None:
    require_no_credential_material_in_tool_wire("unknown_tool", raw, surface="test_surface")


@pytest.mark.parametrize("end", ("", '","note":null}'))
def test_malformed_tool_wire_is_scanned_before_raw_audit(end: str) -> None:
    raw = '{"note":"' + _credential() + end

    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_in_tool_wire("unknown_tool", raw, surface="test_surface")


def test_tool_wire_rejects_maker_format_inside_a_reference_name() -> None:
    arguments = {"api_key": {"secret_ref": "ghp_" + "a" * 36}}
    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material_in_tool_wire(
            "unknown_tool",
            json.dumps(arguments),
            surface="test_surface",
        )

    assert repr(arguments) not in repr(caught.value.to_payload())


def test_tool_wire_keeps_an_ordinary_oversized_reference_name_for_schema_validation() -> None:
    require_no_credential_material_in_tool_wire(
        "unknown_tool",
        json.dumps({"api_key": {"secret_ref": "a" * 500}}),
        surface="test_surface",
    )


async def _send_provider_request(
    provider_custody: ProviderCallCustody,
    *messages: UserMessage | AssistantMessage,
    prompt_guard_mode: PromptGuardMode = "required",
) -> None:
    projection = lower_for_provider(messages)
    await provider_gateway._litellm_acompletion(
        provider_custody=provider_custody,
        model="openai/test-model",
        prompt_guard_mount=None,
        prompt_guard_mode=prompt_guard_mode,
        prompt_guard_role="composer",
        prompt_guard_evidence=projection.evidence,
        messages=projection.messages,
    )


@pytest.mark.asyncio
async def test_provider_request_is_refused_before_transport(monkeypatch: pytest.MonkeyPatch, provider_custody: ProviderCallCustody) -> None:
    transport_calls: list[dict[str, Any]] = []

    async def transport(**kwargs: Any) -> object:
        transport_calls.append(kwargs)
        raise AssertionError("credential-bearing request reached transport")

    import litellm

    monkeypatch.setattr(litellm, "acompletion", transport)
    with pytest.raises(CredentialMaterialRefused) as caught:
        await _send_provider_request(provider_custody, UserMessage(_credential()))

    assert caught.value.surface == "composer_provider_request"
    assert transport_calls == []


@pytest.mark.asyncio
async def test_base64_sha512_prompt_reaches_transport_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm

    checksum = base64.b64encode(hashlib.sha512(b"ordinary row value").digest()).decode()
    transport_calls: list[dict[str, Any]] = []

    async def transport(**kwargs: Any) -> object:
        transport_calls.append(kwargs)
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"message": {"role": "assistant", "content": "received", "tool_calls": None}}],
            usage={"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
        )

    monkeypatch.setattr(litellm, "acompletion", transport)
    recorder = BufferingRecorder()
    with _fenced_provider_owner() as (composer, owner, _coordinator):
        custody = owner.mint(ProviderInvocationFamily.PRIMARY)
        with prompt_guard_user_scope(checksum):
            await composer._provider_gateway._call_llm_with_audit(
                [UserMessage(checksum)],
                [],
                timeout=5.0,
                recorder=recorder,
                provider_custody=custody,
            )
        assert custody.attempt is None

    assert len(transport_calls) == 1
    assert transport_calls[0]["messages"][-1]["content"] == checksum


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "category"),
    [
        # 400 KiB message: the detector scans the whole string, so a credential
        # placed past the default 256 KiB cap is still found by pattern.
        pytest.param(" " * (300 * 1024) + _credential() + " " * (100 * 1024), "token_shape", id="credential_past_256KiB"),
        # 2 MiB - 1 bytes, the largest string under the cap: a credential near
        # the END is still found, so nothing under the cap goes unscanned.
        pytest.param(
            " " * (2 * 1024 * 1024 - 1 - len(_credential()) - 4) + _credential() + " " * 4, "token_shape", id="credential_at_end_of_2MiB"
        ),
        # A maximum-size YAML import (524,288 characters), all 4-byte characters
        # except the credential, fits under the cap: it is scanned, and the
        # trailing credential is found.
        pytest.param("\U00010400" * (524_288 - len(_credential())) + _credential(), "token_shape", id="max_import_of_4_byte_chars"),
    ],
)
async def test_provider_request_scans_large_messages_under_the_cap(
    monkeypatch: pytest.MonkeyPatch, provider_custody: ProviderCallCustody, content: str, category: str
) -> None:
    transport_calls: list[dict[str, Any]] = []

    async def transport(**kwargs: Any) -> object:
        transport_calls.append(kwargs)
        raise AssertionError("request reached transport")

    import litellm

    monkeypatch.setattr(litellm, "acompletion", transport)
    with pytest.raises(CredentialMaterialRefused) as caught:
        await _send_provider_request(provider_custody, UserMessage(content))

    assert caught.value.surface == "composer_provider_request"
    assert caught.value.finding.category == category
    assert transport_calls == []


@pytest.mark.asyncio
async def test_provider_request_over_the_cap_is_a_counted_skip_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch, provider_custody: ProviderCallCustody
) -> None:
    # Past the 2 MiB cap the scan stops (best effort): the request is not refused for
    # credentials and continues to the next control, here the prompt guard.
    skips: list[dict[str, str]] = []

    class _Recorder:
        def add(self, value: int, attributes: dict[str, str]) -> None:
            skips.append(dict(attributes))

    async def transport(**kwargs: Any) -> object:
        raise AssertionError("request reached transport")

    import litellm

    from elspeth.web.composer.prompt_guard import PromptGuardRefused

    monkeypatch.setattr(litellm, "acompletion", transport)
    monkeypatch.setattr(credential_scan, "_CREDENTIAL_SCAN_SKIPPED_COUNTER", _Recorder())
    with pytest.raises(PromptGuardRefused):
        await _send_provider_request(provider_custody, UserMessage(" " * (2 * 1024 * 1024 + 1)))

    assert skips == [{"surface": "composer_provider_request", "reason": "string_bytes"}]


class _SkipRecorder:
    def __init__(self) -> None:
        self.skips: list[dict[str, str]] = []

    def add(self, value: int, attributes: dict[str, str]) -> None:
        assert value == 1
        self.skips.append(dict(attributes))


def _long_conversation(count: int) -> list[UserMessage | AssistantMessage]:
    return [UserMessage(f"turn {index}") if index % 2 == 0 else AssistantMessage(f"turn {index}") for index in range(count)]


async def _refuse_transport(**kwargs: Any) -> object:
    raise AssertionError("request reached transport")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "last_message",
    [
        pytest.param(UserMessage(_credential()), id="user_message"),
        pytest.param(AssistantMessage(_credential()), id="assistant_message"),
    ],
)
async def test_provider_request_scans_every_message_of_a_long_request(
    monkeypatch: pytest.MonkeyPatch, provider_custody: ProviderCallCustody, last_message: UserMessage | AssistantMessage
) -> None:
    # Message 600 of 600. Scanned as one tree, the 600-item list stopped at the
    # width limit (512) before any message was read, so this went unscanned.
    import litellm

    monkeypatch.setattr(litellm, "acompletion", _refuse_transport)
    recorder = _SkipRecorder()
    monkeypatch.setattr(credential_scan, "_CREDENTIAL_SCAN_SKIPPED_COUNTER", recorder)
    with pytest.raises(CredentialMaterialRefused) as caught:
        await _send_provider_request(provider_custody, *_long_conversation(599), last_message)

    assert caught.value.surface == "composer_provider_request"
    assert caught.value.finding.category == "token_shape"
    assert recorder.skips == []


@pytest.mark.asyncio
async def test_provider_request_with_many_messages_is_scanned_without_a_skip(
    monkeypatch: pytest.MonkeyPatch, provider_custody: ProviderCallCustody
) -> None:
    # A request of more than 512 messages is not a traversal limit: it is
    # accepted by the credential scan and goes on to the next control.
    import litellm

    from elspeth.web.composer.prompt_guard import PromptGuardRefused

    monkeypatch.setattr(litellm, "acompletion", _refuse_transport)
    recorder = _SkipRecorder()
    monkeypatch.setattr(credential_scan, "_CREDENTIAL_SCAN_SKIPPED_COUNTER", recorder)
    with pytest.raises(PromptGuardRefused):
        await _send_provider_request(provider_custody, *_long_conversation(600))

    assert recorder.skips == []


@pytest.mark.asyncio
async def test_provider_request_keeps_scanning_the_messages_after_a_skipped_one(
    monkeypatch: pytest.MonkeyPatch, provider_custody: ProviderCallCustody
) -> None:
    # A limit inside one message skips that message only (counted); a
    # credential in a later message is still refused.
    import litellm

    monkeypatch.setattr(litellm, "acompletion", _refuse_transport)
    recorder = _SkipRecorder()
    monkeypatch.setattr(credential_scan, "_CREDENTIAL_SCAN_SKIPPED_COUNTER", recorder)
    with pytest.raises(CredentialMaterialRefused) as caught:
        await _send_provider_request(
            provider_custody,
            UserMessage(" " * (2 * 1024 * 1024 + 1)),
            AssistantMessage("noted"),
            UserMessage(_credential()),
        )

    assert caught.value.finding.category == "token_shape"
    assert recorder.skips == [{"surface": "composer_provider_request", "reason": "string_bytes"}]


@pytest.mark.asyncio
async def test_serialized_state_credential_is_refused_before_provider_transport(
    monkeypatch: pytest.MonkeyPatch, provider_custody: ProviderCallCustody
) -> None:
    transport_calls: list[dict[str, Any]] = []

    async def transport(**kwargs: Any) -> object:
        transport_calls.append(kwargs)
        raise AssertionError("serialized credential reached transport")

    import litellm

    monkeypatch.setattr(litellm, "acompletion", transport)
    with pytest.raises(CredentialMaterialRefused):
        await _send_provider_request(provider_custody, UserMessage(json.dumps({"password": _credential("s")})))

    assert transport_calls == []


@pytest.mark.asyncio
async def test_provider_response_is_refused_before_release(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _credential()

    async def completion(**_kwargs: Any) -> object:
        return _make_llm_response(content=f"provider repeated {candidate}")

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", completion)
    gateway = ProviderGateway(
        model="openai/test-model",
        settings=_make_settings(composer_model="openai/test-model"),
        endpoint_base_url=None,
        endpoint_api_key=None,
    )

    projection = lower_for_provider([UserMessage("ordinary")])
    with pytest.raises(CredentialMaterialRefused) as caught:
        await gateway._call_llm(projection.messages, [], prompt_guard_evidence=projection.evidence)

    assert caught.value.surface == "composer_provider_response"
    assert candidate not in repr(caught.value.to_payload())


@pytest.mark.asyncio
async def test_provider_reasoning_is_withheld_before_release(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _credential()
    response = _make_llm_response(content="ordinary")
    response.choices[0].message.__dict__["reasoning_content"] = candidate

    async def completion(**_kwargs: Any) -> object:
        return response

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", completion)
    gateway = ProviderGateway(
        model="openai/test-model",
        settings=_make_settings(composer_model="openai/test-model"),
        endpoint_base_url=None,
        endpoint_api_key=None,
    )

    projection = lower_for_provider([UserMessage("ordinary")])
    admitted = await gateway._call_llm(projection.messages, [], prompt_guard_evidence=projection.evidence)
    assert admitted.provider_metadata.reasoning_content is None
    assert admitted.provider_metadata.reasoning_withholds[0].surface == "composer_provider_response"
    assert candidate not in repr(admitted)


@pytest.mark.asyncio
async def test_text_provider_reasoning_keeps_visible_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _credential()
    response = _make_llm_response(content="ordinary")
    response.choices[0].message.__dict__["reasoning_content"] = candidate

    async def completion(**_kwargs: Any) -> object:
        return response

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", completion)
    gateway = ProviderGateway(
        model="openai/test-model",
        settings=_make_settings(composer_model="openai/test-model"),
        endpoint_base_url=None,
        endpoint_api_key=None,
    )

    projection = lower_for_provider([UserMessage("ordinary")])
    admitted = await gateway._call_text_llm(projection.messages, prompt_guard_evidence=projection.evidence)
    assert admitted.choices[0].message.content == "ordinary"


_REQUEST_CANDIDATE = _credential("r")


async def _credential_request_on(
    path: str,
    composer: ComposerServiceImpl,
    owner: ProviderInvocationOwner,
    recorder: BufferingRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if path == "advisor":
        # The advisor masks token shapes in its own arguments before building the
        # request, so a credential reaches its outgoing scan only through content
        # that masking does not cover. Turn the masking off to put one there.
        monkeypatch.setattr(advisor_context, "_redact_sensitive_content", lambda text: text)
        await composer._advisor_checkpoint._call_advisor_with_audit(
            advisor_request(trigger="proactive_security_safety", problem_summary=_REQUEST_CANDIDATE),
            recorder=recorder,
            provider_owner=owner,
        )
        return
    custody = owner.mint(ProviderInvocationFamily.PRIMARY)
    messages = [UserMessage(_REQUEST_CANDIDATE)]
    try:
        if path == "tools":
            await composer._provider_gateway._call_llm_with_audit(messages, [], timeout=5.0, recorder=recorder, provider_custody=custody)
        else:
            await composer._provider_gateway._call_text_llm_with_audit(messages, timeout=5.0, recorder=recorder, provider_custody=custody)
    finally:
        # Nothing was admitted: the refusal comes before the attempt is begun.
        assert custody.attempt is None
        assert custody.call is None


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["tools", "text", "advisor"])
async def test_a_refused_outgoing_request_writes_no_call_record(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    # The outgoing-request scan runs before provider admission, so a refusal
    # there sends nothing, charges nothing and leaves no call record.
    import litellm

    monkeypatch.setattr(litellm, "acompletion", _refuse_transport)
    recorder = BufferingRecorder()
    with _fenced_provider_owner() as (composer, owner, _coordinator), pytest.raises(CredentialMaterialRefused) as caught:
        await _credential_request_on(path, composer, owner, recorder, monkeypatch)

    # The advisor's user content is scanned whole, as prepared, before the per-message scan.
    assert caught.value.surface == ("composer_advisor_complete_content" if path == "advisor" else "composer_provider_request")
    assert recorder.llm_calls == ()
    assert _REQUEST_CANDIDATE not in repr(caught.value.to_payload())


@pytest.mark.asyncio
async def test_a_refused_provider_response_is_recorded_as_a_malformed_response(monkeypatch: pytest.MonkeyPatch) -> None:
    # Control for the test above: a response refusal follows a real dispatch,
    # so its call is recorded, as a malformed response.
    import litellm

    candidate = _credential("p")

    async def transport(**kwargs: Any) -> object:
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"message": {"role": "assistant", "content": f"provider repeated {candidate}", "tool_calls": None}}],
            usage={"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        )

    monkeypatch.setattr(litellm, "acompletion", transport)
    recorder = BufferingRecorder()
    with _fenced_provider_owner() as (composer, owner, _coordinator):
        custody = owner.mint(ProviderInvocationFamily.PRIMARY)
        with prompt_guard_user_scope("Reply."), pytest.raises(CredentialMaterialRefused) as caught:
            await composer._provider_gateway._call_llm_with_audit(
                [UserMessage("Reply.")],
                [],
                timeout=5.0,
                recorder=recorder,
                provider_custody=custody,
            )
        assert custody.attempt is None

    assert caught.value.surface == "composer_provider_response"
    assert [call.status for call in recorder.llm_calls] == [ComposerLLMCallStatus.MALFORMED_RESPONSE]
    assert [call.error_message for call in recorder.llm_calls] == ["credential_material_rejected"]


def test_pipeline_data_and_sink_modules_do_not_import_control_plane_guard() -> None:
    """The bounded claim must not silently expand into row/blob mutation."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[3]
    excluded_data_plane_modules = (
        repo / "src/elspeth/engine/executors/sink.py",
        repo / "src/elspeth/plugins/infrastructure/clients/llm.py",
        repo / "src/elspeth/web/blobs/service.py",
        repo / "src/elspeth/telemetry/manager.py",
    )
    for module in excluded_data_plane_modules:
        source = module.read_text(encoding="utf-8")
        assert "credential_guard" not in source
        assert "find_credential_material" not in source
