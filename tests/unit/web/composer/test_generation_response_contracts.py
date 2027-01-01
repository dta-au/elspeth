import json
import math
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, ReadOnly, Required, TypeAliasType, Union, get_args, get_origin, get_type_hints
from unittest.mock import patch

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import PydanticSerializationError

from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_assistance import PluginAssistanceExample
from elspeth.contracts.tool_calls import StoredAssistantToolCall, StoredToolCallFunction
from elspeth.web.composer.state import CompositionRestoreError, CompositionState, SourceSpec, ValidationEntry, ValidationSummary
from elspeth.web.composer.tools import _generation_responses as responses
from elspeth.web.composer.tools import generation
from elspeth.web.composer.tools._common import diff_states
from elspeth.web.composer.tools.generation import ProofEvaluated, ProofUnavailable
from tests.unit.web.composer.test_state_response_contracts import state_cases
from tests.unit.web.composer.test_tools import (
    _empty_state,
    _handoff_strict_preflight,
    _mock_catalog,
    _stage1_valid_preview_state,
    _SyncCallRecorder,
    _tolerant_result,
    execute_tool,
)


def collect():
    state = _empty_state()
    catalog = _mock_catalog()
    results = {}
    results["diff_empty"] = execute_tool("diff_pipeline", {}, state, catalog, baseline=state)
    for kind in ("request_start", "last_validated"):
        results[f"diff_{kind}"] = execute_tool("diff_pipeline", {}, state, catalog, baseline=state, baseline_kind=kind)
    results["diff_sources"] = execute_tool(
        "diff_pipeline",
        {},
        replace(
            state,
            sources={"strange/key": SourceSpec(plugin="csv", on_success="rows", options={}, on_validation_failure="discard")},
            version=2,
        ),
        catalog,
        baseline=state,
    )
    for name, text in [
        ("explain_exact", "unknown_node_type"),
        ("explain_noisy", "LOG QUARANTINE_UNKNOWN_OUTPUT END"),
        ("explain_none", "ZZZ_UNRECOGNIZED_QQQ"),
        ("explain_hint", "unknown node_type. Expected a gate."),
    ]:
        results[name] = execute_tool("explain_validation_error", {"error_text": text}, state, catalog)
    results["assistance"] = execute_tool(
        "get_plugin_assistance", {"plugin_type": "transform", "plugin_name": "passthrough"}, state, catalog
    )
    plugin_cls = generation.get_shared_plugin_manager().get_transform_by_name("passthrough")
    with patch.object(plugin_cls, "get_agent_assistance", autospec=True, return_value=None):
        results["assistance_none"] = execute_tool(
            "get_plugin_assistance", {"plugin_type": "transform", "plugin_name": "passthrough", "issue_code": "no_help"}, state, catalog
        )
    with (
        patch.object(generation, "read_litellm_model_list", autospec=True, return_value=("plain", "odd/provider", "odd/second")),
        patch.object(generation, "get_catalog_values", autospec=True, return_value=("vendor/model",)),
    ):
        for name, args in [
            ("models_summary", {}),
            ("models_filter", {"provider": "odd/", "limit": 1}),
            ("models_empty_prefix", {"provider": ""}),
            ("models_no_match", {"provider": "missing/"}),
        ]:
            results[name] = execute_tool("list_models", args, state, catalog)
    results["preview_empty"] = execute_tool("preview_pipeline", {}, state, catalog)
    proof_state = replace(
        state,
        sources={
            "proof": SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"blob_ref": "fd818d69-6dc4-4202-8aa4-851288431b2d"},
                on_validation_failure="discard",
            )
        },
    )
    results["preview_proof"] = execute_tool("preview_pipeline", {}, proof_state, catalog)
    results["preview_structural"] = execute_tool(
        "preview_pipeline",
        {},
        _stage1_valid_preview_state(),
        catalog,
        runtime_preflight=_handoff_strict_preflight(),
        structural_preflight=_SyncCallRecorder(_tolerant_result(valid=False)),
    )
    return results


def _contract(name):
    if name.startswith("diff_"):
        return responses.DIFF_PIPELINE_RESPONSE_CONTRACT
    if name.startswith("explain_"):
        return responses.EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT
    if name.startswith("models_"):
        return responses.LIST_MODELS_RESPONSE_CONTRACT
    if name.startswith("preview_"):
        return responses.PREVIEW_PIPELINE_RESPONSE_CONTRACT
    assert name.startswith("assistance")
    return responses.PLUGIN_ASSISTANCE_RESPONSE_CONTRACT


@pytest.fixture(scope="module")
def producer_results():
    return collect()


def test_real_producers_preserve_frozen_baseline_bytes_and_readmit(producer_results):
    baseline = json.loads(Path(__file__).with_name("fixtures").joinpath("generation_response_wire_4f206253.json").read_text())
    assert set(producer_results) == set(baseline["cases"])
    for name, result in producer_results.items():
        assert result.success is baseline["cases"][name]["success"] is True
        contract = _contract(name)
        admitted = contract.admit(result.data)
        assert json.dumps(admitted.to_wire()) == baseline["cases"][name]["data"], name
        assert json.dumps(admitted.readmit(contract).to_wire()) == baseline["cases"][name]["data"], name


def test_selected_contracts_refuse_extra_root_or_missing_required_fields(producer_results):
    for name, result in producer_results.items():
        raw = deep_thaw(result.data)
        for corrupt in ({**raw, "unpublished": True}, {key: value for key, value in raw.items() if key != next(iter(raw))}):
            with pytest.raises(FrameworkBugError):
                _contract(name).admit(corrupt)


@pytest.mark.parametrize(
    "tool_name,case",
    [
        ("diff_pipeline", "diff_sources"),
        ("explain_validation_error", "explain_noisy"),
        ("get_plugin_assistance", "assistance_none"),
        ("list_models", "models_summary"),
        ("preview_pipeline", "preview_structural"),
    ],
)
def test_declaration_selects_producer_contract_before_egress(producer_results, tool_name, case):
    from elspeth.web.composer.discovery_response import admit_discovery_result
    from elspeth.web.composer.tools._registry import response_contract_for

    assert response_contract_for(tool_name) is _contract(case)
    result = producer_results[case]
    admitted = admit_discovery_result(tool_name, result)
    assert json.dumps(admitted.to_dict()) == json.dumps(result.to_dict())


@pytest.mark.parametrize(
    "case,path,bad",
    [
        ("diff_empty", ("nodes", "added"), [1]),
        ("diff_empty", ("total_changes",), True),
        ("diff_request_start", ("baseline_kind",), "unknown"),
        ("explain_exact", ("explanation",), 7),
        ("models_summary", ("providers", "odd"), True),
        ("models_filter", ("models",), [False]),
        ("preview_structural", ("structural_preview", "failing_checks"), [{"name": "x"}]),
        ("preview_structural", ("sources", "source", "has_schema_config"), "yes"),
        ("preview_proof", ("proof_diagnostics",), [{"code": "bad"}]),
        ("preview_empty", ("preview_errors",), [{"component": "pipeline", "message": "x", "severity": "high", "error_code": 3}]),
    ],
)
def test_corrupt_nested_producer_data_is_framework_bug(producer_results, case, path, bad):
    raw = deep_thaw(producer_results[case].data)
    cursor = raw
    for part in path[:-1]:
        cursor = cursor[part]
    cursor[path[-1]] = bad
    with pytest.raises(FrameworkBugError, match="Malformed generation discovery response"):
        _contract(case).admit(raw)


def test_valid_preview_call_does_not_claim_valid_pipeline(producer_results):
    result = producer_results["preview_empty"]
    assert result.success
    wire = responses.PREVIEW_PIPELINE_RESPONSE_CONTRACT.admit(result.data).to_wire()
    assert wire["preview_is_valid"] is False


def test_proof_evidence_rejects_unknown_nested_field_and_wrong_count(producer_results):
    for key, value in (
        ("unpublished", "hidden"),
        ("observed_header_count", True),
        ("selected_record_count", True),
        ("sample_extra_record_count", "1"),
        ("all_rows_inspected", 1),
        ("blob_id", None),
    ):
        raw = deep_thaw(producer_results["preview_proof"].data)
        raw["proof_diagnostics"][0]["evidence_locator"][key] = value
        with pytest.raises(FrameworkBugError):
            responses.PREVIEW_PIPELINE_RESPONSE_CONTRACT.admit(raw)


@pytest.mark.parametrize("count_key", ["selected_record_count", "sample_extra_record_count"])
def test_preview_contract_preserves_json_warning_and_record_counts(producer_results, count_key):
    raw = deep_thaw(producer_results["preview_proof"].data)
    diagnostic = raw["proof_diagnostics"][0]
    diagnostic["severity"] = "warning"
    diagnostic["evidence_locator"].update({count_key: 2, "all_rows_inspected": False})
    admitted = responses.PREVIEW_PIPELINE_RESPONSE_CONTRACT.admit(raw)
    assert admitted.to_wire() == raw
    assert admitted.readmit(responses.PREVIEW_PIPELINE_RESPONSE_CONTRACT).to_wire() == raw


def test_preview_contract_admits_declared_input_type_budget_evidence(producer_results):
    raw = deep_thaw(producer_results["preview_proof"].data)
    evidence = {
        "source": "pipeline",
        "max_declared_input_type_checks": 10_000,
    }
    raw["proof_diagnostics"][0]["evidence_locator"] = evidence

    wire = responses.PREVIEW_PIPELINE_RESPONSE_CONTRACT.admit(raw).to_wire()

    assert wire["proof_diagnostics"][0]["evidence_locator"] == evidence
    evidence["blob_source_count"] = 1
    with pytest.raises(FrameworkBugError, match="Invalid pipeline proof evidence"):
        responses.PREVIEW_PIPELINE_RESPONSE_CONTRACT.admit(raw)


def test_failed_diff_has_one_closed_answer_on_all_surfaces(tmp_path):
    from elspeth.composer_mcp.server import _dispatch_tool
    from elspeth.web.composer.discovery_response import admit_discovery_result
    from elspeth.web.composer.pipeline_planner import _ParsedToolCall, _serialize_provider_discovery_result
    from elspeth.web.composer.received_arguments import ReceivedToolArguments
    from elspeth.web.dependencies import create_catalog_service

    state = _empty_state()
    result = execute_tool("diff_pipeline", {}, state, _mock_catalog())
    admitted = admit_discovery_result("diff_pipeline", result)
    expected = {"error": "No comparison baseline is available.", "error_code": "diff_baseline_unavailable"}
    call = _ParsedToolCall(call_id="diff", name="diff_pipeline", raw_arguments="{}", arguments=ReceivedToolArguments({}))
    planner = json.loads(_serialize_provider_discovery_result(call=call, result=admitted))
    mcp = _dispatch_tool("diff_pipeline", {}, state, create_catalog_service(), tmp_path)
    for wire in (result.to_dict(), admitted.to_dict(), planner, mcp):
        assert wire["success"] is False
        assert wire["validation"]["errors"][0]["error_code"] == expected["error_code"]
        assert wire["data"] == expected
    for bad in (None, {"error_code": expected["error_code"]}, expected | {"extra": True}, expected | {"error": "other"}):
        with pytest.raises(FrameworkBugError):
            admit_discovery_result("diff_pipeline", replace(result, data=bad))
    with pytest.raises(FrameworkBugError, match="Failed discovery response has unexpected data"):
        admit_discovery_result("get_pipeline_state", result)
    with pytest.raises(FrameworkBugError, match="Failed discovery response has unexpected data"):
        admit_discovery_result("diff_pipeline", replace(result, validation=state.validate()))


@pytest.mark.parametrize(
    ("case", "code"),
    [("explain_exact", "unknown_node_type"), ("explain_hint", "unknown_node_type"), ("explain_noisy", "quarantine_unknown_output")],
)
def test_successful_explanation_code_survives(producer_results, case, code):
    wire = responses.EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT.admit(producer_results[case].data).to_wire()
    assert wire["error_code"] == code


def test_unknown_explanation_does_not_acquire_a_code(producer_results):
    wire = responses.EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT.admit(producer_results["explain_none"].data).to_wire()
    assert "error_code" not in wire


def test_assistance_example_wire_has_fresh_containers() -> None:
    expected = {
        "plugin_type": "source",
        "plugin_name": "csv",
        "issue_code": None,
        "summary": None,
        "suggested_fixes": [],
        "examples": [
            {"title": "Fields", "before": {"fields": ["a"]}, "after": {"fields": ["b"]}},
            {"title": "Empty", "before": {}, "after": None},
        ],
        "composer_hints": [],
    }
    expected_json = json.dumps(expected)
    response = responses.AssistanceResponse.model_validate(json.loads(expected_json))
    first = response.model_dump(mode="json")
    second = response.model_dump(mode="json")
    assert TypeAdapter(responses.AssistanceExample).json_schema(mode="serialization") == {
        "$defs": {"JsonValue": {}},
        "$ref": "#/$defs/JsonValue",
    }
    assert first == second == expected
    assert json.dumps(first) == json.dumps(second) == expected_json
    assert first is not second
    for key in ("examples", "suggested_fixes", "composer_hints"):
        assert first[key] is not second[key]
    for left, right in zip(first["examples"], second["examples"], strict=True):
        assert left is not right
        for key in ("before", "after"):
            if left[key] is not None:
                assert left[key] is not right[key]
                assert all(left[key][name] is not right[key][name] for name in left[key])


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("damaged", ["text", 1, ("a",)])
def test_assistance_example_that_is_neither_object_nor_null_is_refused(side: str, damaged: object) -> None:
    response = responses.AssistanceResponse.model_validate(
        {
            "plugin_type": "source",
            "plugin_name": "csv",
            "issue_code": None,
            "summary": None,
            "suggested_fixes": [],
            "examples": [{"title": "Fields", "before": {"fields": ["a"]}, "after": None}],
            "composer_hints": [],
        }
    )
    object.__setattr__(response.examples[0], side, damaged)
    # Pydantic wraps what a serializer raises.
    with pytest.raises(PydanticSerializationError, match=f"FrameworkBugError: .* {side} is neither an object nor null"):
        responses.PLUGIN_ASSISTANCE_RESPONSE_CONTRACT.encode(response)


def test_assistance_reuses_owned_examples_and_closes_json_leaves(producer_results):
    raw = deep_thaw(producer_results["assistance"].data)
    raw["examples"] = [PluginAssistanceExample("Example", before={"strange/key": [None, 1, True, {"nested": 2.5}]}, after=None)]
    admitted = responses.PLUGIN_ASSISTANCE_RESPONSE_CONTRACT.admit(raw)
    assert admitted.to_wire()["examples"][0]["before"] == {"strange/key": [None, 1, True, {"nested": 2.5}]}
    for bad in (object(), math.inf, {1: "bad"}):
        malformed = {**raw, "examples": [{"title": "Example", "before": {"value": bad}, "after": None}]}
        with pytest.raises(FrameworkBugError):
            responses.PLUGIN_ASSISTANCE_RESPONSE_CONTRACT.admit(malformed)


class _UnrelatedModel(BaseModel):
    grammar: str = "x"


class _Impostor:
    def to_dict(self):
        return {"error_text": "x", "explanation": "x", "suggested_fix": "x"}


@pytest.mark.parametrize("value", [None, object(), _UnrelatedModel(), _Impostor()])
def test_selected_contracts_reject_unowned_carriers(value):
    for name in ("diff_empty", "explain_exact", "models_summary", "preview_empty", "assistance"):
        with pytest.raises(FrameworkBugError):
            _contract(name).admit(value)


def test_owned_response_revalidation_catches_corruption(producer_results):
    contract = responses.EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT
    owned = contract.parse(producer_results["explain_exact"].data)
    with pytest.raises(ValidationError):
        owned.explanation = "changed"
    corrupt = owned.model_copy(update={"explanation": object()})
    with pytest.raises(FrameworkBugError):
        contract.admit(corrupt)


def test_cached_assistance_rejects_raw_example_replacement(producer_results):
    contract = responses.PLUGIN_ASSISTANCE_RESPONSE_CONTRACT
    raw = deep_thaw(producer_results["assistance"].data)
    example = {"title": "Example", "before": {"value": [1, True, None]}, "after": None}
    raw["examples"] = [example]
    admitted = contract.admit(raw)
    assert admitted.readmit(contract).to_wire() == admitted.to_wire()

    owned = contract.parse(raw)
    corrupt = owned.model_copy(update={"examples": (example,)})
    with pytest.raises(FrameworkBugError):
        contract.admit(corrupt)


def test_revalidation_checks_nested_owned_values_and_nominal_subclasses(producer_results):
    contract = responses.LIST_MODELS_RESPONSE_CONTRACT
    owned = contract.parse(producer_results["models_summary"].data)
    assert type(owned) is responses.ModelProvidersResponse
    owned.providers["odd"] = True
    with pytest.raises(FrameworkBugError):
        contract.admit(owned)

    filtered = contract.parse(producer_results["models_filter"].data)
    assert type(filtered) is responses.ModelListResponse
    corrupt = filtered.model_copy(update={"models": list(filtered.models)})
    with pytest.raises(FrameworkBugError):
        contract.admit(corrupt)

    class ImpostorExplanation(responses.ExplanationResponse):
        pass

    impostor = ImpostorExplanation.model_validate(deep_thaw(producer_results["explain_exact"].data))
    with pytest.raises(FrameworkBugError):
        responses.EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT.admit(impostor)


def test_raw_and_admitted_state_diff_keep_current_values_and_order() -> None:
    baseline = state_cases()["full"][0].to_dict()
    current = state_cases()["full"][0].to_dict()
    current["version"] = 8
    source = baseline["sources"]["source"]
    baseline["sources"] = {"west": source, "south": source, "east": source}
    current["sources"] = {"north": source, "central": source, "west": {**source, "description": "Edited source"}}
    for family, identifier, changed_field in (
        ("nodes", "id", "description"),
        ("edges", "id", "label"),
        ("outputs", "name", "description"),
    ):
        record = baseline[family][0]
        baseline[family] = [{**record, identifier: item} for item in ("old_z", "old_a", "shared")]
        current[family] = [{**record, identifier: item} for item in ("new_z", "new_a")] + [
            {**record, identifier: "shared", changed_field: "Edited record"}
        ]

    baseline_validation = ValidationSummary(
        True,
        (),
        tuple(ValidationEntry("pipeline", message, "low") for message in ("old z", "same", "old a", "old z")),
    )
    current_validation = ValidationSummary(
        True,
        (),
        tuple(ValidationEntry("pipeline", message, "low") for message in ("new z", "same", "new a", "new z")),
    )
    raw = diff_states(
        CompositionState.from_dict(baseline),
        CompositionState.from_dict(current),
        baseline_kind="last_validated",
        baseline_validation=baseline_validation,
        current_validation=current_validation,
    )
    ordered = {"added": ["new_z", "new_a"], "removed": ["old_z", "old_a"], "modified": ["shared"]}
    expected = {
        "from_version": 7,
        "sources_changed": True,
        "metadata_changed": False,
        "nodes": ordered,
        "edges": ordered,
        "outputs": ordered,
        "baseline_kind": "last_validated",
        "sources": {"added": ["central", "north"], "removed": ["east", "south"], "modified": ["west"]},
        "warnings_introduced": ["new a", "new z"],
        "warnings_resolved": ["old a", "old z"],
        "total_changes": 16,
    }
    assert json.dumps(raw) == json.dumps(expected)
    for block in (raw["nodes"], raw["edges"], raw["outputs"], raw["sources"]):
        assert all(type(values) is list for values in block.values())
    assert raw["nodes"]["added"] is not raw["edges"]["added"]
    contract = responses.DIFF_PIPELINE_RESPONSE_CONTRACT
    admitted = contract.admit(raw)
    assert json.dumps(admitted.to_wire()) == json.dumps(expected)
    assert json.dumps(admitted.readmit(contract).to_wire()) == json.dumps(expected)


@pytest.mark.parametrize("order_changed", [None, [], ["sources", "metadata"], ["nodes", "nodes"], ["sources", "nodes", "edges"]])
def test_diff_order_is_absent_or_names_reordered_collections(order_changed: object) -> None:
    state, _ = state_cases()["full"]
    validation = ValidationSummary(True, (), ())
    raw = diff_states(state, state, baseline_validation=validation, current_validation=validation)
    raw["total_changes"] = 2
    responses.DIFF_PIPELINE_RESPONSE_CONTRACT.admit({**raw, "order_changed": ["sources", "nodes"]})
    with pytest.raises(FrameworkBugError):
        responses.DIFF_PIPELINE_RESPONSE_CONTRACT.admit({**raw, "order_changed": order_changed})


@pytest.mark.parametrize("identity", ["node.id", "edge.id", "output.name"])
@pytest.mark.parametrize("bad_side", ["baseline", "current"])
def test_raw_diff_refuses_unchecked_in_memory_component_identity(identity: str, bad_side: str) -> None:
    state, _ = state_cases()["full"]
    if identity == "node.id":
        malformed = replace(state, nodes=(replace(state.nodes[0], id=42),))
    elif identity == "edge.id":
        malformed = replace(state, edges=(replace(state.edges[0], id=42),))
    else:
        malformed = replace(state, outputs=(replace(state.outputs[0], name=42),))
    baseline, current = (malformed, state) if bad_side == "baseline" else (state, malformed)
    field = identity.replace(".", r"\.")
    validation = ValidationSummary(True, (), ())
    with pytest.raises(CompositionRestoreError, match=rf"{field} must be text"):
        diff_states(baseline, current, baseline_validation=validation, current_validation=validation)


_ADMITTED_AS: dict[Any, Any] = {
    responses.ProofEvidencePayload: responses.ProofEvidence,
    responses.ProofDiagnosticPayload: responses.ProofDiagnostic,
    responses.StructuralCheckPayload: responses.StructuralCheck,
    responses.StructuralErrorPayload: responses.StructuralError,
    responses.StructuralPreviewPayload: responses.StructuralPreview,
}


def _value_types(annotation: Any) -> frozenset[Any]:
    """The types a field takes, without what only one form has: its qualifiers, its validator, list or tuple."""
    if type(annotation) is TypeAliasType:
        return _value_types(annotation.__value__)
    origin, arguments = get_origin(annotation), get_args(annotation)
    if origin in (ReadOnly, Required, Annotated):
        return _value_types(arguments[0])
    if origin in (Union, UnionType):
        return frozenset().union(*map(_value_types, arguments))
    if origin in (list, tuple, Sequence):
        return frozenset({("several", _value_types(arguments[0]))})
    return frozenset({_ADMITTED_AS.get(annotation, annotation)})


@pytest.mark.parametrize(("built", "admitted"), _ADMITTED_AS.items())
def test_a_built_preview_record_has_the_fields_its_admission_expects(built: Any, admitted: Any) -> None:
    assert tuple(built.__annotations__) == tuple(admitted.model_fields)
    required, optional = resolve_payload_schema_key_sets(built)
    assert required == {name for name, field in admitted.model_fields.items() if field.is_required()}
    absent = {type(None)}  # The admission holds None for a key that was left out.
    built_types = {name: _value_types(hint) for name, hint in get_type_hints(built, include_extras=True).items()}
    assert {name: types | absent if name in optional else types for name, types in built_types.items()} == {
        name: _value_types(field.annotation) for name, field in admitted.model_fields.items()
    }
    assert {name for name in optional if absent <= built_types[name]} == ({"plugin", "field"} if optional else set())


@pytest.mark.parametrize(
    "record",
    [responses.ProofEvidencePayload, responses.ProofDiagnosticPayload, StoredToolCallFunction, StoredAssistantToolCall],
)
def test_a_record_that_is_held_frozen_declares_every_field_read_only(record: Any) -> None:
    hints = get_type_hints(record, include_extras=True)
    outside_required = {name: get_args(hint)[0] if get_origin(hint) is Required else hint for name, hint in hints.items()}
    assert {name for name, hint in outside_required.items() if get_origin(hint) is not ReadOnly} == set()


def _proof_diagnostic(**changed: Any) -> dict[str, Any]:
    return {
        "code": "source_blob_unavailable",
        "severity": "blocking",
        "message": "Not available.",
        "suggested_repair": None,
        "evidence_locator": {"source": "blob"},
    } | changed


@pytest.mark.parametrize("outcome", [ProofEvaluated, ProofUnavailable])
@pytest.mark.parametrize("missing", [*responses.ProofDiagnosticPayload.__annotations__, "source"])
def test_a_proof_outcome_refuses_an_incomplete_diagnostic(outcome: Any, missing: str) -> None:
    sound = _proof_diagnostic()
    assert len(outcome((sound,)).diagnostics) == 1
    damaged = (
        {name: value for name, value in sound.items() if name != missing} if missing != "source" else _proof_diagnostic(evidence_locator={})
    )
    with pytest.raises(AuditIntegrityError, match="lacks a required field"):
        outcome((sound, damaged))
