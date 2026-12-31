"""The envelope registry is the single authority for the ToolResult wire vocabulary (elspeth-e405ad7cd2).

``ToolResult.to_dict`` emits it, ``redaction`` admits it, and the planner's
closed discovery twin projects a subset of it. The whole-tree pins that hold
those three to this module live in ``test_tool_result_envelope_gate.py``; this
file pins the registry's own shape and its leaf-module discipline.
"""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
from pydantic import BaseModel

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.plugin_semantics import FieldSemanticRequirement, SemanticEdgeContract, SemanticOutcome
from elspeth.contracts.provider_rejection import SafeRequestRejection
from elspeth.web.composer import tool_result_envelope as env
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.discovery_cache import serialize_tool_result
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.pipeline_commit import _bind_executor_content_hash
from elspeth.web.composer.redaction import redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import NodeSpec, ValidationEntry, ValidationSummary
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.execution.schemas import ValidationCheck, ValidationReadiness, ValidationResult
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.composer._helpers import _empty_state

REPO_ROOT = Path(__file__).resolve().parents[4]
LEAF = REPO_ROOT / "src" / "elspeth" / "web" / "composer" / "tool_result_envelope.py"


def test_registry_tuples_are_disjoint_and_in_emission_order() -> None:
    required = env.TOOL_RESULT_REQUIRED_KEYS
    optional = env.TOOL_RESULT_OPTIONAL_KEYS
    assert required == ("success", "validation", "affected_nodes", "version")
    assert optional == (
        "data",
        "runtime_preflight",
        "validation_delta",
        "post_call_hints",
        "plugin_schemas",
        "validation_guidance",
        "applied_component",
        "draft_changes",
    )
    assert not set(required) & set(optional)
    assert env.TOOL_RESULT_POST_DISPATCH_KEYS == ("pipeline_content_hash_schema", "pipeline_content_hash")
    assert not set(env.TOOL_RESULT_POST_DISPATCH_KEYS) & (set(required) | set(optional))


def test_tool_result_keys_drops_data_only_when_asked() -> None:
    with_data = env.tool_result_keys(data=True)
    without = env.tool_result_keys(data=False)
    assert "data" in with_data
    assert "data" not in without
    assert tuple(key for key in with_data if key != "data") == without
    assert with_data[: len(env.TOOL_RESULT_REQUIRED_KEYS)] == env.TOOL_RESULT_REQUIRED_KEYS


def test_sub_envelope_registries_are_closed_and_unique() -> None:
    for registry in (env.VALIDATION_KEYS, env.VALIDATION_DELTA_KEYS, env.APPLIED_COMPONENT_KEYS):
        assert len(set(registry)) == len(registry)
        assert all(isinstance(key, str) and key for key in registry)


def test_leaf_module_imports_nothing_from_the_web_package() -> None:
    """redaction.py and tools/_common.py both import this module; a web import here is a cycle.

    ``tools/__init__`` imports ``_dispatch``, which imports ``redaction``, so the
    registry cannot live under ``tools/`` either — it lives beside ``redaction``
    as a leaf.
    """
    tree = ast.parse(LEAF.read_text(encoding="utf-8"))
    offenders = [
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None and node.module.startswith("elspeth.web")
    ]
    offenders += [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name.startswith("elspeth.web")
    ]
    assert offenders == [], offenders


def test_guidance_typed_dicts_live_in_the_leaf_and_are_reexported() -> None:
    from elspeth.web.composer.tools import generation

    assert generation.ValidationGuidance is env.ValidationGuidance
    assert generation.ValidationCodeGuidance is env.ValidationCodeGuidance


class _Item(BaseModel):
    name: str = "canary-customer-value"


def _reader(node_id: str) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type="transform",
        plugin="passthrough",
        input="shared",
        on_success=f"{node_id}_out",
        on_error="discard",
        options={},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def test_full_result_orders_the_bounded_display_and_full_delta_independently() -> None:
    state = replace(_empty_state(), nodes=(_reader("reader_b"), _reader("reader_a")), version=4)
    message = (
        "Duplicate consumer for connection 'shared': node 'reader_b' (reader_b) and node 'reader_a' (reader_a). Use a gate for fan-out."
    )
    new_error = ValidationEntry("connection:shared", message, "high", error_code="duplicate_connection_consumer")
    old_error = ValidationEntry("node:old", "old error", "high")
    new_warning = ValidationEntry("node:new", "new warning", "medium")
    old_warning = ValidationEntry("node:old", "old warning", "low")
    stable_warning = ValidationEntry("graph", "same warning", "low")
    suggestion = ValidationEntry("graph", "suggest a repair", "low")
    semantic = SemanticEdgeContract(
        "source",
        "reader_b",
        "passthrough",
        None,
        "value",
        "value",
        None,
        FieldSemanticRequirement("value", frozenset(), frozenset(), "example_requirement"),
        SemanticOutcome.UNKNOWN,
    )
    before = ValidationSummary(False, (old_error,), (old_warning, stable_warning))
    after = ValidationSummary(False, (new_error,), (new_warning, stable_warning), (suggestion,), semantic_contracts=(semantic,))
    check = ValidationCheck(
        name="plugin_enablement",
        passed=False,
        detail="cannot proceed",
        request_rejection=SafeRequestRejection(reason_code=None, reason_disposition="absent", reason_source="sdk_body"),
        affected_nodes=("reader_b",),
        outcome_code=None,
    )
    preflight = ValidationResult(
        is_valid=False,
        checks=[check],
        errors=[],
        readiness=ValidationReadiness(authoring_valid=True, execution_ready=False, completion_ready=False, blockers=[]),
    )
    model = _Item()
    result = ToolResult(
        True,
        state,
        after,
        ("reader_b", "reader_a"),
        data={"rows": (model,)},
        prior_validation=before,
        runtime_preflight=preflight,
        post_call_hints=(ComposerHint("inspect", requires_tools=frozenset({"inspect_source"})),),
        plugin_schemas={"transform/example": {"type": "object"}},
        validation_guidance={"codes": {}, "explain_tool": "explain_validation_error"},
        applied_component={"nodes": []},
        draft_changes=("Edge removed.",),
        _wire_validation=replace(after, warnings=()),
    )
    error_payload = {
        "component": "connection:shared",
        "message": message,
        "severity": "high",
        "error_code": "duplicate_connection_consumer",
    }
    expected = {
        "success": True,
        "validation": {
            "is_valid": False,
            "errors": [error_payload],
            "warnings": [],
            "suggestions": [{"component": "graph", "message": "suggest a repair", "severity": "low"}],
            "semantic_contracts": [
                {
                    "from_id": "source",
                    "to_id": "reader_b",
                    "consumer_plugin": "passthrough",
                    "producer_plugin": None,
                    "producer_field": "value",
                    "consumer_field": "value",
                    "outcome": "unknown",
                    "requirement_code": "example_requirement",
                }
            ],
            "graph_repair_suggestions": [
                {
                    "code": "duplicate_connection_consumer",
                    "reason": "One connection feeds one processing node; each duplicate_connection_consumer error names its connection and readers. "
                    "A routing_only rewire preserves a transform's options.",
                }
            ],
        },
        "affected_nodes": ["reader_b", "reader_a"],
        "version": 4,
        "data": {"rows": [{"name": "canary-customer-value"}]},
        "runtime_preflight": {
            "is_valid": False,
            "checks": [
                {
                    "name": "plugin_enablement",
                    "passed": False,
                    "detail": "cannot proceed",
                    "request_rejection": {
                        "category": "request_rejected",
                        "exception_type": "BadRequestError",
                        "reason_code": None,
                        "reason_disposition": "absent",
                        "reason_source": "sdk_body",
                        "diagnostic_reference": None,
                        "retryable": False,
                    },
                    "affected_nodes": ["reader_b"],
                    "outcome_code": None,
                }
            ],
            "errors": [],
            "warnings": [],
            "readiness": {"authoring_valid": True, "execution_ready": False, "completion_ready": False, "blockers": []},
            "semantic_contracts": [],
        },
        "validation_delta": {
            "new_errors": [error_payload],
            "resolved_errors": [{"component": "node:old", "message": "old error", "severity": "high"}],
            "new_warnings": [{"component": "node:new", "message": "new warning", "severity": "medium"}],
            "resolved_warnings": [{"component": "node:old", "message": "old warning", "severity": "low"}],
        },
        "post_call_hints": [{"text": "inspect", "requires_tools": ["inspect_source"]}],
        "plugin_schemas": {"transform/example": {"type": "object"}},
        "validation_guidance": {"codes": {}, "explain_tool": "explain_validation_error"},
        "applied_component": {"nodes": []},
        "draft_changes": ["Edge removed."],
    }
    raw = result.to_dict()
    assert tuple(raw) == env.tool_result_keys(data=True)
    assert raw["data"]["rows"][0] is model
    assert raw["runtime_preflight"]["checks"][0]["affected_nodes"] == ("reader_b",)
    assert serialize_tool_result(result) == json.dumps(expected)
    del expected["data"]
    assert json.dumps(result.to_dict(include_data=False)) == json.dumps(expected)
    # The declaration-selected wrapper forwards every augmentation, but owns
    # the different data encoder and bounded-read decision.
    admitted = admit_discovery_result("get_blob_content", replace(result, data=_blob_data()))
    expected_admitted = {
        "success": True,
        "affected_nodes": ["reader_b", "reader_a"],
        "version": 4,
        "data": _blob_data(),
        **{key: value for key, value in expected.items() if key in env.TOOL_RESULT_OPTIONAL_KEYS},
    }
    assert serialize_admitted_discovery_result(admitted) == json.dumps(expected_admitted)


@pytest.mark.parametrize(
    ("data", "thawed"),
    [
        pytest.param({}, {}, id="empty-dict"),
        pytest.param(MappingProxyType({"x": (1,)}), {"x": [1]}, id="proxy"),
        pytest.param([], [], id="empty-list"),
        pytest.param(({"x": (1,)},), [{"x": [1]}], id="tuple"),
        pytest.param(None, None, id="absent"),
    ],
)
def test_failure_omits_empty_augmentations_but_not_empty_data_or_delta(data: object, thawed: object) -> None:
    validation = ValidationSummary(False, (ValidationEntry("node:test", "refused", "high"),))
    result = ToolResult(
        False,
        _empty_state(),
        validation,
        (),
        data=data,
        prior_validation=validation,
        post_call_hints=(),
        plugin_schemas={},
        applied_component={},
    )
    expected = {
        "success": False,
        "validation": {
            "is_valid": False,
            "errors": [{"component": "node:test", "message": "refused", "severity": "high"}],
            "warnings": [],
            "suggestions": [],
            "semantic_contracts": [],
            "graph_repair_suggestions": [],
        },
        "affected_nodes": [],
        "version": 1,
    }
    if thawed is not None:
        expected["data"] = thawed
    expected["validation_delta"] = {"new_errors": [], "resolved_errors": [], "new_warnings": [], "resolved_warnings": []}
    assert json.dumps(result.to_dict()) == json.dumps(expected)
    if thawed is not None:
        first = result.to_dict()["data"]
        assert first == thawed
        assert first is not result.to_dict()["data"]


def _blob_data() -> dict[str, object]:
    return {
        "blob_id": "blob-ex",
        "filename": "example.txt",
        "mime_type": "text/plain",
        "content": "canary",
        "truncated": False,
        "size_bytes": 6,
        "created_by": "assistant",
        "creation_modality": "llm_generated",
        "content_hash": "a" * 64,
        "total_chars": 6,
        "start_char": 0,
        "end_char": 6,
        "next_offset_chars": None,
    }


def test_planner_bounded_blob_envelope_is_admitted_before_disclosure() -> None:
    state = replace(_empty_state(), version=4)
    data = _blob_data()
    result = ToolResult(True, state, state.validate(), (), data=data)
    assert "validation" in result.to_dict(include_data=False)
    admitted = admit_discovery_result("get_blob_content", result)
    assert serialize_admitted_discovery_result(admitted) == json.dumps({"success": True, "affected_nodes": [], "version": 4, "data": data})
    redacted = redact_tool_call_response("get_blob_content", admitted.to_dict(), telemetry=NoopRedactionTelemetry())
    assert redacted["data"]["content"] == "<redacted-blob-content>"
    assert redacted["data"]["content_hash"] == "a" * 64
    assert "canary" not in json.dumps(redacted)
    with pytest.raises(FrameworkBugError):
        admit_discovery_result("get_blob_content", replace(result, data={**data, "unregistered_field": 1}))


def test_content_binding_is_commit_only_and_preserves_canonical_result_and_disclosure() -> None:
    model = _Item()
    result = ToolResult(True, replace(_empty_state(), version=4), ValidationSummary(True, ()), (), data=model)
    raw = result.to_dict()
    assert raw["data"] is model
    assert tuple(raw) == ("success", "validation", "affected_nodes", "version", "data")
    invocation = finish_success(
        begin_dispatch("fixture", "set_pipeline", {}, version_before=3, actor="composer"), result_payload=raw, version_after=4
    )
    bound = _bind_executor_content_hash(invocation, executor_content_hash="a" * 64)
    assert bound.result_canonical == (
        '{"affected_nodes":[],"data":{"name":"canary-customer-value"},'
        '"pipeline_content_hash":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
        '"pipeline_content_hash_schema":"composer.pipeline-dispatch-result.v1","success":true,'
        '"validation":{"errors":[],"graph_repair_suggestions":[],"is_valid":true,"semantic_contracts":[],"suggestions":[],"warnings":[]},'
        '"version":4}'
    )
    assert bound.result_hash == "b95e7a0ad1f40bce303ef44ed9377ab81354b64baca454750b5b20a67788764f"
    redacted = redact_tool_call_response("set_pipeline", json.loads(bound.result_canonical), telemetry=NoopRedactionTelemetry())
    assert redacted["data"] == "<redacted-response-mapping>"
    assert redacted["pipeline_content_hash"] == "<redacted-response-text>"
    assert redacted["pipeline_content_hash_schema"] == "composer.pipeline-dispatch-result.v1"
    assert "canary-customer-value" not in json.dumps(redacted)
