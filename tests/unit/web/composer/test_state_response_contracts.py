"""State response shapes captured from immutable a6c58c68 producers."""

import importlib.util
import json
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from types import MappingProxyType

import pytest
from pydantic import BaseModel, JsonValue

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import (
    CompositionRestoreError,
    CompositionState,
    EdgeSpec,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool


def state_cases():
    source = SourceSpec(
        "csv", "rows", {"path": "input.csv", "schema": {"mode": "observed"}, "custom": [None, True, 1, 1.5, "é"]}, "discard", "Read source"
    )
    node = NodeSpec(
        "t1", "transform", "passthrough", "rows", "out", "discard", {"schema": {"mode": "observed"}}, None, None, None, None, None, None
    )
    aggregation = NodeSpec(
        "batch",
        "aggregation",
        "batch_stats",
        "rows",
        "out",
        "discard",
        {},
        None,
        None,
        None,
        None,
        None,
        None,
        trigger={"count": 2, "timeout_seconds": 1.5, "condition": None},
        output_mode="transform",
        expected_output_count=1,
    )
    output = OutputSpec("out", "json", {"path": "result.json", "schema": {"mode": "observed"}}, "discard", None)
    state = CompositionState(
        sources={"source": source},
        nodes=(node, aggregation),
        edges=(EdgeSpec("e1", "source", "t1", "on_success", None),),
        outputs=(output,),
        metadata=PipelineMetadata(name="Example é", description="Pipeline purpose"),
        version=7,
    )
    empty = CompositionState(sources={}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    named = replace(state, sources={"first": source, "second": replace(source, description=None)})
    blob = replace(
        state,
        sources={
            "source": replace(
                source,
                options={
                    "path": "/internal/blobs/session/data.csv",
                    "blob_ref": "blob-123",
                    "source_authoring": {
                        "modality": "llm_generated",
                        "content_hash": "a" * 64,
                        "review_event_id": None,
                        "resolved_kind": None,
                    },
                    "schema": {"mode": "observed"},
                },
            )
        },
    )
    cases = {
        "empty_full": (empty, {}),
        "empty_sources": (empty, {"component": "source"}),
        "empty_authoring": (empty, {"component": "set_pipeline_arguments"}),
        "full": (state, {}),
        "full_alias": (state, {"component": " ALL "}),
        "sources": (state, {"component": "source"}),
        "node": (state, {"component": "t1"}),
        "aggregation": (state, {"component": "batch"}),
        "output": (state, {"component": "out"}),
        "authoring": (state, {"component": "set_pipeline_arguments"}),
        "named_full": (named, {}),
        "named_authoring": (named, {"component": "set_pipeline_arguments"}),
        "blob_full": (blob, {}),
        "blob_authoring": (blob, {"component": "set_pipeline_arguments"}),
        "node_alias_collision": (replace(state, nodes=(replace(node, id="full"),)), {"component": "full"}),
        "output_alias_collision": (replace(state, outputs=(replace(output, name="full"),)), {"component": "full"}),
    }
    return cases


LEGACY_WIRES = {
    "empty_full": '{"sources": {}, "nodes": [], "outputs": [], "edges": [], "metadata": {"name": "Untitled '
    'Pipeline", "description": ""}, "inspection": {"requested_component": null, '
    '"resolved_component": "full", "accepted_full_state_aliases": ["", "full", "all", '
    '"pipeline"]}}',
    "empty_sources": '{"sources": {}}',
    "empty_authoring": '{"nodes": [], "edges": [], "outputs": [], "metadata": {"name": "Untitled Pipeline", '
    '"description": ""}, "sources": {}}',
    "full": '{"sources": {"source": {"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv", '
    '"schema": {"mode": "observed"}, "custom": [null, true, 1, 1.5, "\\u00e9"]}, '
    '"on_validation_failure": "discard", "description": "Read source"}}, "nodes": [{"id": "t1", '
    '"node_type": "transform", "plugin": "passthrough", "input": "rows", "on_success": "out", '
    '"on_error": "discard", "options": {"schema": {"mode": "observed"}}, "condition": null, "routes": '
    'null, "fork_to": null, "branches": null, "policy": null, "merge": null, "trigger": null, '
    '"output_mode": null, "expected_output_count": null, "timeout_seconds": null, "description": null, '
    '"scope_name": null, "scope_opener": null, "scope_policy": null}, {"id": "batch", "node_type": '
    '"aggregation", "plugin": "batch_stats", "input": "rows", "on_success": "out", "on_error": '
    '"discard", "options": {}, "condition": null, "routes": null, "fork_to": null, "branches": null, '
    '"policy": null, "merge": null, "trigger": {"count": 2, "timeout_seconds": 1.5, "condition": null}, '
    '"output_mode": "transform", "expected_output_count": 1, "timeout_seconds": null, "description": '
    'null, "scope_name": null, "scope_opener": null, "scope_policy": null}], "outputs": [{"sink_name": '
    '"out", "plugin": "json", "options": {"path": "result.json", "schema": {"mode": "observed"}}, '
    '"on_write_failure": "discard", "description": null}], "edges": [{"id": "e1", "from_node": '
    '"source", "to_node": "t1", "edge_type": "on_success", "label": null}], "metadata": {"name": '
    '"Example \\u00e9", "description": "Pipeline purpose"}, "inspection": {"requested_component": null, '
    '"resolved_component": "full", "accepted_full_state_aliases": ["", "full", "all", "pipeline"]}}',
    "full_alias": '{"sources": {"source": {"plugin": "csv", "on_success": "rows", "options": {"path": '
    '"input.csv", "schema": {"mode": "observed"}, "custom": [null, true, 1, 1.5, "\\u00e9"]}, '
    '"on_validation_failure": "discard", "description": "Read source"}}, "nodes": [{"id": "t1", '
    '"node_type": "transform", "plugin": "passthrough", "input": "rows", "on_success": "out", '
    '"on_error": "discard", "options": {"schema": {"mode": "observed"}}, "condition": null, '
    '"routes": null, "fork_to": null, "branches": null, "policy": null, "merge": null, "trigger": '
    'null, "output_mode": null, "expected_output_count": null, "timeout_seconds": null, '
    '"description": null, "scope_name": null, "scope_opener": null, "scope_policy": null}, {"id": '
    '"batch", "node_type": "aggregation", "plugin": "batch_stats", "input": "rows", "on_success": '
    '"out", "on_error": "discard", "options": {}, "condition": null, "routes": null, "fork_to": '
    'null, "branches": null, "policy": null, "merge": null, "trigger": {"count": 2, '
    '"timeout_seconds": 1.5, "condition": null}, "output_mode": "transform", '
    '"expected_output_count": 1, "timeout_seconds": null, "description": null, "scope_name": '
    'null, "scope_opener": null, "scope_policy": null}], "outputs": [{"sink_name": "out", '
    '"plugin": "json", "options": {"path": "result.json", "schema": {"mode": "observed"}}, '
    '"on_write_failure": "discard", "description": null}], "edges": [{"id": "e1", "from_node": '
    '"source", "to_node": "t1", "edge_type": "on_success", "label": null}], "metadata": {"name": '
    '"Example \\u00e9", "description": "Pipeline purpose"}, "inspection": {"requested_component": " ALL ", '
    '"resolved_component": "full", "accepted_full_state_aliases": ["", "full", "all", '
    '"pipeline"]}}',
    "sources": '{"sources": {"source": {"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv", '
    '"schema": {"mode": "observed"}, "custom": [null, true, 1, 1.5, "\\u00e9"]}, '
    '"on_validation_failure": "discard", "description": "Read source"}}}',
    "node": '{"node": {"id": "t1", "node_type": "transform", "plugin": "passthrough", "input": "rows", '
    '"on_success": "out", "on_error": "discard", "options": {"schema": {"mode": "observed"}}, '
    '"condition": null, "routes": null, "fork_to": null, "branches": null, "policy": null, "merge": '
    'null, "trigger": null, "output_mode": null, "expected_output_count": null, "timeout_seconds": '
    'null, "description": null, "scope_name": null, "scope_opener": null, "scope_policy": null}}',
    "aggregation": '{"node": {"id": "batch", "node_type": "aggregation", "plugin": "batch_stats", "input": '
    '"rows", "on_success": "out", "on_error": "discard", "options": {}, "condition": null, '
    '"routes": null, "fork_to": null, "branches": null, "policy": null, "merge": null, '
    '"trigger": {"count": 2, "timeout_seconds": 1.5, "condition": null}, "output_mode": '
    '"transform", "expected_output_count": 1, "timeout_seconds": null, "description": null, '
    '"scope_name": null, "scope_opener": null, "scope_policy": null}}',
    "output": '{"output": {"sink_name": "out", "plugin": "json", "options": {"path": "result.json", "schema": '
    '{"mode": "observed"}}, "on_write_failure": "discard", "description": null}}',
    "authoring": '{"nodes": [{"id": "t1", "node_type": "transform", "plugin": "passthrough", "input": "rows", '
    '"on_success": "out", "on_error": "discard", "options": {"schema": {"mode": "observed"}}, '
    '"condition": null, "routes": null, "fork_to": null, "branches": null, "policy": null, '
    '"merge": null, "trigger": null, "output_mode": null, "expected_output_count": null, '
    '"timeout_seconds": null, "description": null, "scope_name": null, "scope_opener": null, '
    '"scope_policy": null}, {"id": "batch", "node_type": "aggregation", "plugin": "batch_stats", '
    '"input": "rows", "on_success": "out", "on_error": "discard", "options": {}, "condition": '
    'null, "routes": null, "fork_to": null, "branches": null, "policy": null, "merge": null, '
    '"trigger": {"count": 2, "timeout_seconds": 1.5, "condition": null}, "output_mode": '
    '"transform", "expected_output_count": 1, "timeout_seconds": null, "description": null, '
    '"scope_name": null, "scope_opener": null, "scope_policy": null}], "edges": [{"id": "e1", '
    '"from_node": "source", "to_node": "t1", "edge_type": "on_success", "label": null}], '
    '"outputs": [{"sink_name": "out", "plugin": "json", "options": {"path": "result.json", '
    '"schema": {"mode": "observed"}}, "on_write_failure": "discard", "description": null}], '
    '"metadata": {"name": "Example \\u00e9", "description": "Pipeline purpose"}, "source": {"plugin": "csv", '
    '"on_success": "rows", "options": {"path": "input.csv", "schema": {"mode": "observed"}, '
    '"custom": [null, true, 1, 1.5, "\\u00e9"]}, "on_validation_failure": "discard", '
    '"description": "Read source"}}',
    "named_full": '{"sources": {"first": {"plugin": "csv", "on_success": "rows", "options": {"path": '
    '"input.csv", "schema": {"mode": "observed"}, "custom": [null, true, 1, 1.5, "\\u00e9"]}, '
    '"on_validation_failure": "discard", "description": "Read source"}, "second": {"plugin": '
    '"csv", "on_success": "rows", "options": {"path": "input.csv", "schema": {"mode": '
    '"observed"}, "custom": [null, true, 1, 1.5, "\\u00e9"]}, "on_validation_failure": "discard", '
    '"description": null}}, "nodes": [{"id": "t1", "node_type": "transform", "plugin": '
    '"passthrough", "input": "rows", "on_success": "out", "on_error": "discard", "options": '
    '{"schema": {"mode": "observed"}}, "condition": null, "routes": null, "fork_to": null, '
    '"branches": null, "policy": null, "merge": null, "trigger": null, "output_mode": null, '
    '"expected_output_count": null, "timeout_seconds": null, "description": null, "scope_name": '
    'null, "scope_opener": null, "scope_policy": null}, {"id": "batch", "node_type": '
    '"aggregation", "plugin": "batch_stats", "input": "rows", "on_success": "out", "on_error": '
    '"discard", "options": {}, "condition": null, "routes": null, "fork_to": null, "branches": '
    'null, "policy": null, "merge": null, "trigger": {"count": 2, "timeout_seconds": 1.5, '
    '"condition": null}, "output_mode": "transform", "expected_output_count": 1, '
    '"timeout_seconds": null, "description": null, "scope_name": null, "scope_opener": null, '
    '"scope_policy": null}], "outputs": [{"sink_name": "out", "plugin": "json", "options": '
    '{"path": "result.json", "schema": {"mode": "observed"}}, "on_write_failure": "discard", '
    '"description": null}], "edges": [{"id": "e1", "from_node": "source", "to_node": "t1", '
    '"edge_type": "on_success", "label": null}], "metadata": {"name": "Example \\u00e9", '
    '"description": "Pipeline purpose"}, "inspection": {"requested_component": null, "resolved_component": '
    '"full", "accepted_full_state_aliases": ["", "full", "all", "pipeline"]}}',
    "named_authoring": '{"nodes": [{"id": "t1", "node_type": "transform", "plugin": "passthrough", "input": '
    '"rows", "on_success": "out", "on_error": "discard", "options": {"schema": {"mode": '
    '"observed"}}, "condition": null, "routes": null, "fork_to": null, "branches": null, '
    '"policy": null, "merge": null, "trigger": null, "output_mode": null, '
    '"expected_output_count": null, "timeout_seconds": null, "description": null, '
    '"scope_name": null, "scope_opener": null, "scope_policy": null}, {"id": "batch", '
    '"node_type": "aggregation", "plugin": "batch_stats", "input": "rows", "on_success": '
    '"out", "on_error": "discard", "options": {}, "condition": null, "routes": null, '
    '"fork_to": null, "branches": null, "policy": null, "merge": null, "trigger": {"count": '
    '2, "timeout_seconds": 1.5, "condition": null}, "output_mode": "transform", '
    '"expected_output_count": 1, "timeout_seconds": null, "description": null, "scope_name": '
    'null, "scope_opener": null, "scope_policy": null}], "edges": [{"id": "e1", "from_node": '
    '"source", "to_node": "t1", "edge_type": "on_success", "label": null}], "outputs": '
    '[{"sink_name": "out", "plugin": "json", "options": {"path": "result.json", "schema": '
    '{"mode": "observed"}}, "on_write_failure": "discard", "description": null}], '
    '"metadata": {"name": "Example \\u00e9", "description": "Pipeline purpose"}, "sources": {"first": '
    '{"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv", "schema": '
    '{"mode": "observed"}, "custom": [null, true, 1, 1.5, "\\u00e9"]}, '
    '"on_validation_failure": "discard", "description": "Read source"}, "second": {"plugin": '
    '"csv", "on_success": "rows", "options": {"path": "input.csv", "schema": {"mode": '
    '"observed"}, "custom": [null, true, 1, 1.5, "\\u00e9"]}, "on_validation_failure": '
    '"discard", "description": null}}}',
    "blob_full": '{"sources": {"source": {"plugin": "csv", "on_success": "rows", "options": {"path": '
    '"<redacted-blob-source-path>", "blob_ref": "blob-123", "source_authoring": {"modality": '
    '"llm_generated", "content_hash": "'
    + "a"
    * 64
    + '", "review_event_id": null, "resolved_kind": null}, "schema": {"mode": "observed"}}, "on_validation_failure": "discard", '
    '"description": "Read source"}}, "nodes": [{"id": "t1", "node_type": "transform", "plugin": '
    '"passthrough", "input": "rows", "on_success": "out", "on_error": "discard", "options": '
    '{"schema": {"mode": "observed"}}, "condition": null, "routes": null, "fork_to": null, '
    '"branches": null, "policy": null, "merge": null, "trigger": null, "output_mode": null, '
    '"expected_output_count": null, "timeout_seconds": null, "description": null, "scope_name": '
    'null, "scope_opener": null, "scope_policy": null}, {"id": "batch", "node_type": '
    '"aggregation", "plugin": "batch_stats", "input": "rows", "on_success": "out", "on_error": '
    '"discard", "options": {}, "condition": null, "routes": null, "fork_to": null, "branches": '
    'null, "policy": null, "merge": null, "trigger": {"count": 2, "timeout_seconds": 1.5, '
    '"condition": null}, "output_mode": "transform", "expected_output_count": 1, '
    '"timeout_seconds": null, "description": null, "scope_name": null, "scope_opener": null, '
    '"scope_policy": null}], "outputs": [{"sink_name": "out", "plugin": "json", "options": '
    '{"path": "result.json", "schema": {"mode": "observed"}}, "on_write_failure": "discard", '
    '"description": null}], "edges": [{"id": "e1", "from_node": "source", "to_node": "t1", '
    '"edge_type": "on_success", "label": null}], "metadata": {"name": "Example \\u00e9", '
    '"description": "Pipeline purpose"}, "inspection": {"requested_component": null, "resolved_component": '
    '"full", "accepted_full_state_aliases": ["", "full", "all", "pipeline"]}}',
    "blob_authoring": '{"nodes": [{"id": "t1", "node_type": "transform", "plugin": "passthrough", "input": '
    '"rows", "on_success": "out", "on_error": "discard", "options": {"schema": {"mode": '
    '"observed"}}, "condition": null, "routes": null, "fork_to": null, "branches": null, '
    '"policy": null, "merge": null, "trigger": null, "output_mode": null, '
    '"expected_output_count": null, "timeout_seconds": null, "description": null, '
    '"scope_name": null, "scope_opener": null, "scope_policy": null}, {"id": "batch", '
    '"node_type": "aggregation", "plugin": "batch_stats", "input": "rows", "on_success": '
    '"out", "on_error": "discard", "options": {}, "condition": null, "routes": null, '
    '"fork_to": null, "branches": null, "policy": null, "merge": null, "trigger": {"count": '
    '2, "timeout_seconds": 1.5, "condition": null}, "output_mode": "transform", '
    '"expected_output_count": 1, "timeout_seconds": null, "description": null, "scope_name": '
    'null, "scope_opener": null, "scope_policy": null}], "edges": [{"id": "e1", "from_node": '
    '"source", "to_node": "t1", "edge_type": "on_success", "label": null}], "outputs": '
    '[{"sink_name": "out", "plugin": "json", "options": {"path": "result.json", "schema": '
    '{"mode": "observed"}}, "on_write_failure": "discard", "description": null}], "metadata": '
    '{"name": "Example \\u00e9", "description": "Pipeline purpose"}, "source": {"plugin": "csv", '
    '"on_success": "rows", "blob_id": "blob-123", "options": {"schema": {"mode": '
    '"observed"}}, "on_validation_failure": "discard", "description": "Read source"}}',
    "node_alias_collision": '{"node": {"id": "full", "node_type": "transform", "plugin": "passthrough", '
    '"input": "rows", "on_success": "out", "on_error": "discard", "options": {"schema": '
    '{"mode": "observed"}}, "condition": null, "routes": null, "fork_to": null, '
    '"branches": null, "policy": null, "merge": null, "trigger": null, "output_mode": '
    'null, "expected_output_count": null, "timeout_seconds": null, "description": null, '
    '"scope_name": null, "scope_opener": null, "scope_policy": null}}',
    "output_alias_collision": '{"output": {"sink_name": "full", "plugin": "json", "options": {"path": '
    '"result.json", "schema": {"mode": "observed"}}, "on_write_failure": "discard", '
    '"description": null}}',
}


def _contract():
    assert importlib.util.find_spec("elspeth.web.composer.tools.state_responses") is not None, "State response contract missing"
    from elspeth.web.composer.tools.state_responses import PIPELINE_STATE_RESPONSE_CONTRACT

    return PIPELINE_STATE_RESPONSE_CONTRACT


def test_state_declaration_selects_owned_response_contract():
    from elspeth.web.composer.tools.sessions import _GET_PIPELINE_STATE_DECLARATION

    assert _GET_PIPELINE_STATE_DECLARATION.response_contract is _contract()


def test_selected_discovery_admission_rejects_corrupt_real_state_producer():
    from elspeth.web.composer.discovery_response import admit_discovery_result

    state, arguments = state_cases()["full"]
    result = execute_tool("get_pipeline_state", arguments, state, _mock_catalog())
    accepted = admit_discovery_result("get_pipeline_state", result)
    assert accepted.response is not None
    assert accepted.response.to_wire() == deep_thaw(result.data)
    bad = deep_thaw(result.data)
    bad["nodes"][0]["condition"] = []
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        admit_discovery_result("get_pipeline_state", replace(result, data=bad))


@pytest.mark.parametrize("name", tuple(LEGACY_WIRES))
def test_actual_state_producer_preserves_legacy_wire(name):
    state, arguments = state_cases()[name]
    result = execute_tool("get_pipeline_state", arguments, state, _mock_catalog())
    assert result.success
    assert json.dumps(deep_thaw(result.data)) == LEGACY_WIRES[name]
    admitted = _contract().admit(result.data)
    assert json.dumps(admitted.to_wire()) == LEGACY_WIRES[name]
    assert json.dumps(admitted.readmit(_contract()).to_wire()) == LEGACY_WIRES[name]


@pytest.mark.parametrize("name", ["sources", "node", "output", "full", "authoring", "named_authoring", "changes", "page"])
def test_named_state_wire(name: str) -> None:
    import hashlib

    from elspeth.web.composer.tools import _common, state_responses
    from tests.unit.web.composer.test_pipeline_proposal import _container_ids

    cases = state_cases()
    if name == "changes":
        raw = state_responses.pipeline_state_changes(cases["empty_full"][0], cases["full"][0])
    elif name == "page":
        page = state_responses.StateInspectionPage("structure", None, "json", "{}", 0, 2, None, hashlib.sha256(b"{}").hexdigest())
        raw = state_responses.state_inspection_page_payload(page)
    else:
        state, arguments = cases[name]
        result = execute_tool("get_pipeline_state", arguments, state, _mock_catalog())
        assert result.success
        raw = result.data

    contract = _contract()
    admitted = contract.admit(raw)
    wire = admitted.to_wire()
    assert json.dumps(wire) == json.dumps(deep_thaw(raw))
    assert json.dumps(wire) == json.dumps(admitted.readmit(contract).to_wire())
    assert wire == json.loads(json.dumps(wire))  # lists, not tuples
    assert _container_ids(wire).isdisjoint(_container_ids(admitted.to_wire()))
    record, row_record = {
        "sources": (state_responses.SourceStateWire, _common._DiagnosticSourceStatePayload),
        "node": (state_responses.NodeStateWire, _common._SetPipelineNodePayload),
        "output": (state_responses.OutputStateWire, _common._DiagnosticOutputStatePayload),
        "full": (_common._FullPipelineStatePayload, _common._DiagnosticSourceStatePayload),
        "authoring": (_common._SetPipelineArgumentsPayload, _common._SetPipelineNodePayload),
        "named_authoring": (_common._SetPipelineArgumentsPayload, _common._SetPipelineNodePayload),
        "changes": (state_responses.StateChangesPayload, state_responses.StateChangePayload),
        "page": (state_responses.StateInspectionPagePayload, None),
    }[name]
    keys = list(record.__annotations__)
    if name in ("authoring", "named_authoring"):
        keys.remove("sources" if name == "authoring" else "source")
    assert list(wire) == keys
    if row_record is not None:
        if name in ("sources", "full"):
            row = wire["sources"]["source"]
        elif name in ("node", "output"):
            row = wire[name]
        else:
            row = wire["changes" if name == "changes" else "nodes"][0]
        assert list(row) == list(row_record.__annotations__)


def test_diagnostic_node_distinguishes_absent_optional_fields_from_falsey_scalars() -> None:
    from elspeth.web.composer.tools._common import _serialize_node

    state, _ = state_cases()["full"]
    bare = state.nodes[0]
    bare_saved = state.to_dict()["nodes"][0]
    bare_wire = _serialize_node(bare)
    for key in ("condition", "expected_output_count", "description"):
        assert key not in bare_saved and key in bare_wire and bare_wire[key] is None

    node = replace(bare, condition="", routes={}, fork_to=(), branches=(), trigger={}, expected_output_count=0, description="")
    saved = replace(state, nodes=(node,)).to_dict()["nodes"][0]
    emitted = _serialize_node(node)
    assert [saved[key] for key in ("routes", "fork_to", "branches", "trigger")] == [{}, [], [], {}]
    assert [emitted[key] for key in ("routes", "fork_to", "branches", "trigger")] == [{}, [], [], {}]
    assert all(bare_wire[key] is None for key in ("routes", "fork_to", "branches", "trigger"))
    assert emitted["condition"] == "" and emitted["expected_output_count"] == 0
    assert saved["description"] == emitted["description"] == ""
    assert list(emitted) == list(bare_wire)
    contract = _contract()
    for payload in (bare_wire, emitted):
        wire = {"node": payload}
        admitted = contract.admit(wire)
        assert json.dumps(admitted.to_wire()) == json.dumps(wire)
        assert json.dumps(admitted.readmit(contract).to_wire()) == json.dumps(wire)


def test_diagnostic_builder_uses_the_same_scalar_proof_as_the_current_writer() -> None:
    from elspeth.web.composer.tools._common import _serialize_full_pipeline_state

    state, _ = state_cases()["full"]
    cases = (
        (replace(state, sources={"source": replace(state.sources["source"], plugin=42)}), r"source\.plugin must be text"),
        (replace(state, nodes=(replace(state.nodes[0], plugin=42),)), r"node\.plugin must be text"),
        (replace(state, edges=(replace(state.edges[0], label=42),)), r"edge\.label must be text"),
        (replace(state, outputs=(replace(state.outputs[0], plugin=42),)), r"output\.plugin must be text"),
    )
    for invalid, message in cases:
        with pytest.raises(CompositionRestoreError, match=message):
            invalid.to_dict()
        with pytest.raises(CompositionRestoreError, match=message):
            _serialize_full_pipeline_state(invalid, requested_component=None)


def test_full_and_authoring_projections_use_the_writer_metadata_contract() -> None:
    from elspeth.web.composer.tools._common import _serialize_full_pipeline_state, _serialize_set_pipeline_arguments

    state, _ = state_cases()["full"]
    expected = state.to_dict()["metadata"]
    assert _serialize_full_pipeline_state(state, requested_component=None)["metadata"] == expected
    authoring, error = _serialize_set_pipeline_arguments(state)
    assert error is None and authoring is not None and authoring["metadata"] == expected

    # PipelineMetadata already refuses this in construction and restore. Force
    # the corruption to exercise the proof used by direct projection callers.
    object.__setattr__(state.metadata, "description", None)
    with pytest.raises(CompositionRestoreError, match=r"metadata\.description must be text"):
        state.to_dict()
    with pytest.raises(CompositionRestoreError, match=r"metadata\.description must be text"):
        _serialize_full_pipeline_state(state, requested_component=None)
    assert _serialize_set_pipeline_arguments(state) == (None, "resolved authoring review state is not safely reconstructible")


@pytest.mark.parametrize(
    "case,path,bad",
    [
        ("full", (), {"unknown": "extra"}),
        ("full", ("inspection", "requested_component"), 5),
        ("full", ("inspection", "resolved_component"), "node"),
        ("full", ("inspection", "accepted_full_state_aliases"), ["full"]),
        ("full", ("metadata", "name"), False),
        ("sources", ("sources", "source", "plugin"), 1),
        ("sources", ("sources", "source", "options", "bad"), object()),
        ("sources", ("sources", "source", "options", "bad"), float("inf")),
        ("node", ("node", "id"), False),
        ("node", ("node", "node_type"), "impostor"),
        ("node", ("node", "condition"), []),
        ("node", ("node", "routes"), {"true": 2}),
        ("node", ("node", "fork_to"), [False]),
        ("node", ("node", "branches"), {"a": 3}),
        # A trigger is shown as it is stored, also one that the settings check refuses. It must still be JSON.
        ("aggregation", ("node", "trigger", "count"), object()),
        ("aggregation", ("node", "trigger", "extra"), float("inf")),
        ("node", ("node", "expected_output_count"), True),
        ("node", ("node", "timeout_seconds"), "1"),
        ("output", ("output", "on_write_failure"), 1),
        ("full", ("edges", 0, "edge_type"), "impostor"),
        ("authoring", ("source", "inline_blob"), {}),
        ("blob_authoring", ("source", "blob_id"), None),
        ("blob_authoring", ("source", "blob_id"), ""),
    ],
)
def test_corrupt_nested_state_response_is_framework_bug(case, path, bad):
    value = json.loads(LEGACY_WIRES[case])
    if not path:
        value.update(bad)
    else:
        target = value
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = bad
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        _contract().admit(value)


def test_required_state_keys_cannot_disappear():
    for wire in LEGACY_WIRES.values():
        value = json.loads(wire)
        for key in tuple(value):
            if key == "inspection":
                # This deletion is another valid untagged variant: the exact
                # named-sources authoring response. Request custody is separate.
                continue
            changed = deepcopy(value)
            del changed[key]
            with pytest.raises(FrameworkBugError):
                _contract().admit(changed)


@pytest.mark.parametrize("path", [("sources", "source"), ("nodes", 0), ("outputs", 0), ("edges", 0), ("metadata",), ("inspection",)])
def test_required_nested_diagnostic_fields_cannot_disappear(path):
    original = json.loads(LEGACY_WIRES["full"])
    record = original
    for part in path:
        record = record[part]
    for key in record:
        changed = deepcopy(original)
        target = changed
        for part in path:
            target = target[part]
        del target[key]
        with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
            _contract().admit(changed)


def test_admitted_state_is_detached_from_mutable_raw_inputs():
    value = json.loads(LEGACY_WIRES["full"])
    admitted = _contract().admit(value)
    value["sources"]["source"]["options"]["custom"].append("later")
    assert json.dumps(admitted.to_wire()) == LEGACY_WIRES["full"]


@pytest.mark.parametrize("case", ["sources", "full", "named_authoring"])
@pytest.mark.parametrize("proxy", [False, True])
def test_state_response_constructor_detaches_sources_backing(case, proxy):
    admitted = _contract().admit(json.loads(LEGACY_WIRES[case]))
    backing = dict(admitted.value.sources)
    rebuilt = replace(admitted.value, sources=MappingProxyType(backing) if proxy else backing)
    expected_names = tuple(backing)
    backing.clear()
    assert tuple(rebuilt.sources) == expected_names
    assert json.dumps(_contract().admit(rebuilt).to_wire()) == LEGACY_WIRES[case]
    with pytest.raises(TypeError):
        rebuilt.sources["new"] = None


@pytest.mark.parametrize("case", ["full", "authoring"])
def test_state_response_constructor_detaches_sequence_arguments(case):
    admitted = _contract().admit(json.loads(LEGACY_WIRES[case]))
    nodes = list(admitted.value.nodes)
    edges = list(admitted.value.edges)
    outputs = list(admitted.value.outputs)
    rebuilt = replace(admitted.value, nodes=nodes, edges=edges, outputs=outputs)
    nodes.clear()
    edges.clear()
    outputs.clear()
    assert type(rebuilt.nodes) is tuple and rebuilt.nodes == admitted.value.nodes
    assert type(rebuilt.edges) is tuple and rebuilt.edges == admitted.value.edges
    assert type(rebuilt.outputs) is tuple and rebuilt.outputs == admitted.value.outputs
    assert json.dumps(_contract().admit(rebuilt).to_wire()) == LEGACY_WIRES[case]


def test_admitted_state_and_nested_configuration_are_immutable():
    from elspeth.web.composer.tools.state_responses import SourceStateResponse

    admitted = _contract().admit(json.loads(LEGACY_WIRES["sources"]))
    assert type(admitted.value) is SourceStateResponse
    with pytest.raises(FrozenInstanceError):
        admitted.value.sources = {}
    with pytest.raises(FrozenInstanceError):
        admitted.value.sources["source"].plugin = "changed"
    with pytest.raises(TypeError):
        admitted.value.sources["source"].options["path"] = "changed"


@pytest.mark.parametrize("field,bad", [("routes", False), ("condition", []), ("fork_to", 0), ("options", {"mutable": []})])
def test_readmit_rechecks_nominal_node_before_falsey_serializer_normalization(field, bad):
    from elspeth.web.composer.tools.state_responses import NodeStateResponse

    admitted = _contract().admit(json.loads(LEGACY_WIRES["node"]))
    assert type(admitted.value) is NodeStateResponse
    object.__setattr__(admitted.value.node, field, bad)
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        admitted.readmit(_contract())


def test_readmit_rejects_mapping_impostor_in_nominal_node_slot():
    admitted = _contract().admit(json.loads(LEGACY_WIRES["node"]))
    object.__setattr__(admitted.value, "node", json.loads(LEGACY_WIRES["node"])["node"])
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        admitted.readmit(_contract())


def test_readmit_rejects_mutable_config_leaf_inside_nominal_source():
    from elspeth.web.composer.tools.state_responses import SourceStateResponse

    admitted = _contract().admit(json.loads(LEGACY_WIRES["sources"]))
    assert type(admitted.value) is SourceStateResponse
    object.__setattr__(admitted.value.sources["source"], "options", MappingProxyType({"mutable": []}))
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        admitted.readmit(_contract())


@pytest.mark.parametrize("case", ["full", "authoring"])
@pytest.mark.parametrize("field", ["name", "description"])
def test_selected_state_metadata_rejects_null_on_initial_admission(case: str, field: str) -> None:
    contract = _contract()
    raw = json.loads(LEGACY_WIRES[case])
    assert json.dumps(contract.admit(raw).to_wire()) == LEGACY_WIRES[case]
    raw["metadata"][field] = None
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        contract.admit(raw)


@pytest.mark.parametrize("case", ["full", "authoring"])
@pytest.mark.parametrize("field", ["name", "description"])
def test_selected_state_metadata_rejects_null_on_cache_readmission(case: str, field: str) -> None:
    from elspeth.web.composer.tools.state_responses import AuthoringStateResponse, FullStateResponse

    contract = _contract()
    admitted = contract.admit(json.loads(LEGACY_WIRES[case]))
    assert isinstance(admitted.value, FullStateResponse | AuthoringStateResponse)
    assert json.dumps(admitted.readmit(contract).to_wire()) == LEGACY_WIRES[case]
    object.__setattr__(admitted.value.metadata, field, None)
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        admitted.readmit(contract)


def test_readmit_rejects_foreign_contract_identity():
    from elspeth.web.composer.tools.state_responses import PipelineStateResponseContract

    admitted = _contract().admit(json.loads(LEGACY_WIRES["node"]))
    with pytest.raises(FrameworkBugError, match="contract changed"):
        admitted.readmit(PipelineStateResponseContract())


def test_readmit_rejects_raw_mapping_substituted_for_canonical_root():
    raw = json.loads(LEGACY_WIRES["node"])
    admitted = _contract().admit(raw)
    object.__setattr__(admitted, "value", raw)
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        admitted.readmit(_contract())


def test_readmit_rejects_different_owned_variant_substituted_for_canonical_root():
    admitted = _contract().admit(json.loads(LEGACY_WIRES["node"]))
    replacement = _contract().admit(json.loads(LEGACY_WIRES["output"]))
    object.__setattr__(admitted, "value", replacement.value)
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        admitted.readmit(_contract())


@pytest.mark.parametrize("branches", [("left", "right"), {"a": "left", "b": "right"}])
def test_real_coalesce_branch_variants_remain_precise(branches):
    state, _ = state_cases()["full"]
    node = replace(
        state.nodes[0],
        node_type="coalesce",
        plugin=None,
        input="left",
        branches=branches,
        policy="require_all",
        merge="union",
        timeout_seconds=1.5,
    )
    state = replace(state, nodes=(node,))
    result = execute_tool("get_pipeline_state", {"component": node.id}, state, _mock_catalog())
    assert result.success
    assert _contract().admit(result.data).to_wire() == deep_thaw(result.data)


@pytest.mark.parametrize("timeout", [pytest.param(2, id="int"), pytest.param(2.0, id="whole-float"), 2.5])
@pytest.mark.parametrize("trigger", [False, True], ids=["barrier", "trigger"])
def test_timeout_number_retains_stored_diagnostic_and_cached_bytes(timeout: int | float, trigger: bool) -> None:
    from elspeth.web.composer.discovery_response import admit_discovery_result
    from elspeth.web.composer.pipeline_proposal import composition_content_hash
    from elspeth.web.composer.tools.state_responses import AdmittedPipelineStateResponse, NodeStateResponse

    state, _ = state_cases()["full"]
    if trigger:
        node = replace(state.nodes[1], trigger={"count": 2, "timeout_seconds": timeout})
    else:
        node = replace(
            state.nodes[0],
            node_type="coalesce",
            plugin=None,
            options={},
            branches=("left", "right"),
            timeout_seconds=timeout,
        )
    authored = replace(state, nodes=(node,))
    written = authored.to_dict()
    saved_node = written["nodes"][0]
    stored_number = (saved_node["trigger"] if trigger else saved_node)["timeout_seconds"]
    assert type(stored_number) is type(timeout) and stored_number == timeout
    restored = CompositionState.from_dict(json.loads(json.dumps(written)))
    assert json.dumps(restored.to_dict()) == json.dumps(written)
    assert composition_content_hash(restored) == composition_content_hash(authored)

    result = execute_tool("get_pipeline_state", {"component": node.id}, restored, _mock_catalog())
    assert result.success
    raw = deep_thaw(result.data)
    raw_node = raw["node"]
    wire_number = (raw_node["trigger"] if trigger else raw_node)["timeout_seconds"]
    assert type(wire_number) is type(timeout) and wire_number == timeout
    admitted = admit_discovery_result("get_pipeline_state", result)
    response = admitted.response
    assert type(response) is AdmittedPipelineStateResponse
    for projected in (response, response.readmit(_contract())):
        assert json.dumps(projected.to_wire()) == json.dumps(raw)
        assert isinstance(projected.value, NodeStateResponse)
        owned = projected.value.node
        owned_number = owned.trigger["timeout_seconds"] if trigger else owned.timeout_seconds
        assert type(owned_number) is type(timeout) and owned_number == timeout


def test_real_gate_routes_and_forks_remain_precise():
    state, _ = state_cases()["full"]
    node = replace(
        state.nodes[0],
        node_type="gate",
        plugin=None,
        on_success=None,
        condition="row['ready']",
        routes={"true": "left", "false": "right"},
        fork_to=("left", "right"),
    )
    result = execute_tool("get_pipeline_state", {"component": node.id}, replace(state, nodes=(node,)), _mock_catalog())
    assert result.success
    assert _contract().admit(result.data).to_wire() == deep_thaw(result.data)


def test_real_alias_collision_prefers_node_then_output_then_full():
    from elspeth.web.composer.tools.state_responses import FullStateResponse, NodeStateResponse, OutputStateResponse

    state, _ = state_cases()["full"]
    state = replace(state, nodes=(replace(state.nodes[0], id="full"),), outputs=(replace(state.outputs[0], name="full"),))
    for candidate, expected in [
        (state, NodeStateResponse),
        (replace(state, nodes=()), OutputStateResponse),
        (replace(state, nodes=(), outputs=()), FullStateResponse),
    ]:
        result = execute_tool("get_pipeline_state", {"component": "full"}, candidate, _mock_catalog())
        assert type(_contract().admit(result.data).value) is expected


def test_diagnostic_metadata_is_not_admitted_as_authoring_arguments(monkeypatch):
    from elspeth.web.composer.redaction import SetPipelineArgumentsModel

    def forbid_authoring_admission(*args, **kwargs):
        raise AssertionError("Authoring input model used for diagnostic response")

    monkeypatch.setattr(SetPipelineArgumentsModel, "model_validate", forbid_authoring_admission)
    admitted = _contract().admit(json.loads(LEGACY_WIRES["blob_full"]))
    assert json.dumps(admitted.to_wire()) == LEGACY_WIRES["blob_full"]


def test_raw_cycle_and_foreign_serializer_impostor_are_rejected_safely():
    class Impostor:
        def to_dict(self):
            return json.loads(LEGACY_WIRES["node"])

    value = json.loads(LEGACY_WIRES["sources"])
    value["sources"]["source"]["options"]["cycle"] = value
    for bad in (value, Impostor()):
        with pytest.raises(FrameworkBugError) as error:
            _contract().admit(bad)
        assert str(error.value) == "Invalid get_pipeline_state producer response"


def test_unrelated_model_with_matching_json_shape_is_not_owned_response():
    class ForeignModel(BaseModel):
        node: dict[str, JsonValue]

    raw = json.loads(LEGACY_WIRES["node"])
    unrelated = ForeignModel.model_validate(raw)
    assert unrelated.model_dump() == raw
    with pytest.raises(FrameworkBugError, match="get_pipeline_state"):
        _contract().admit(unrelated)
