from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_freeze
from elspeth.core.config import CoalesceSettings
from elspeth.web.composer.proposals import build_tool_proposal_summary
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import SetPipelineArgumentsModel
from elspeth.web.composer.tools import get_tool_definitions, is_mutation_tool
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS, ASYNC_TOOL_EFFECTS, resolve_tool_effects
from elspeth.web.composer.tools.declarations import EffectDomain, ToolDeclaration, ToolKind
from elspeth.web.composer.tools.discovery import is_proposal_eligible_tool
from elspeth.web.composer.tools.sessions import _SESSION_AWARE_TOOL_HANDLERS
from tests.helpers.call_arguments import stand_in_redacted
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, execute_tool


def _pipeline_arguments() -> dict[str, Any]:
    return {
        "source": {"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
        "nodes": [
            {"id": "classify_severity", "node_type": "transform", "input": "rows", "plugin": "llm_classifier", "on_error": "discard"}
        ],
        "edges": [],
        "outputs": [{"sink_name": "out", "plugin": "json", "options": {"path": "output.json"}, "on_write_failure": "discard"}],
    }


def test_is_mutation_tool_uses_closed_registries() -> None:
    assert is_mutation_tool("set_pipeline") is True
    assert is_mutation_tool("set_source_from_blob") is True
    assert is_mutation_tool("get_pipeline_state") is False
    assert is_mutation_tool("preview_pipeline") is False


@pytest.mark.parametrize(
    ("tool_name", "eligible"),
    [
        ("set_pipeline", True),
        ("upsert_node", True),
        ("update_blob", True),
        ("delete_blob", True),
        ("create_blob", False),
        ("report_composer_bug", False),
        ("list_sources", False),
        ("request_interpretation_review", False),
        ("request_advisor_hint", False),
    ],
)
def test_proposal_eligibility_tracks_tool_kind_and_blob_approval(tool_name: str, eligible: bool) -> None:
    assert is_proposal_eligible_tool(tool_name) is eligible


def test_set_pipeline_summary_is_plain_language() -> None:
    summary = build_tool_proposal_summary(
        tool_name="set_pipeline",
        arguments=ReceivedToolArguments(_pipeline_arguments()),
        redacted_arguments=stand_in_redacted(
            {
                "source": {"plugin": "csv", "options": {}},
                "nodes": [{"id": "classify_severity", "plugin": "llm_classifier"}],
                "outputs": [{"name": "out", "plugin": "json"}],
            }
        ),
    )

    assert summary.summary == "Replace the pipeline with 1 input, 1 processing node, and 1 output."
    assert summary.rationale == "Requested by the current composer turn."
    assert summary.affects == ("graph", "validation", "yaml")


@pytest.mark.parametrize(
    "target",
    [{"kind": "blob", "blob_id": "old-file"}, {"kind": "unknown", "node_id": "not-an-inline-target"}, None],
)
def test_change_substring_summary_refuses_an_unrecognized_target(target: object) -> None:
    """A proposal card's effects come from admitted arguments, so a malformed target never reaches a card."""
    arguments = {
        "target": target,
        "expected_sha256": "0" * 64,
        "expected_state_id": "state",
        "edits": [{"old": "a", "replacement": "b", "replace_all": False}],
    }
    redacted = {**arguments, "edits": [{"old": "<inline-blob:1-bytes>", "replacement": "<inline-blob:1-bytes>"}]}

    with pytest.raises(ToolArgumentError) as caught:
        build_tool_proposal_summary(
            tool_name="change_substring", arguments=ReceivedToolArguments(arguments), redacted_arguments=stand_in_redacted(redacted)
        )
    assert caught.value.code == "model_validation"

    admitted = {**arguments, "target": {"kind": "node_option", "node_id": "n", "option": "prompt_template"}}
    summary = build_tool_proposal_summary(
        tool_name="change_substring",
        arguments=ReceivedToolArguments(admitted),
        redacted_arguments=stand_in_redacted({**redacted, "target": admitted["target"]}),
    )
    assert summary.summary == 'Edit prompt text on node "n" — 1 exact edit.'
    assert summary.affects == ("graph", "validation", "yaml", "interpretation")


@pytest.mark.parametrize("declaration", _REGISTERED_TOOLS, ids=lambda declaration: declaration.name)
def test_every_declared_tool_has_owned_effects(declaration: ToolDeclaration) -> None:
    if declaration.name == "set_pipeline":
        arguments = _pipeline_arguments()
    elif declaration.name == "change_substring":
        # Its effects come from the admitted model; arguments the model refuses carry none.
        arguments = {
            "target": {"kind": "prompt_part", "node_id": "n", "part_index": 0},
            "expected_sha256": "0" * 64,
            "expected_state_id": None,
            "edits": [{"old": "a", "replacement": "b", "replace_all": False}],
        }
    else:
        arguments = {}
    effects = resolve_tool_effects(declaration.name, ReceivedToolArguments(arguments))
    assert all(isinstance(domain, EffectDomain) for domain in effects.domains)
    if declaration.kind in {ToolKind.DISCOVERY, ToolKind.BLOB_DISCOVERY, ToolKind.SECRET_DISCOVERY}:
        expected = ()
    elif declaration.blob_store_only:
        expected = ("blob_store",)
    elif declaration.name == "change_substring":
        expected = ("graph", "validation", "yaml", "interpretation")
    else:
        expected = ("graph", "validation", "yaml")
    assert tuple(domain.value for domain in effects.domains) == expected


def test_effect_authority_matches_shipped_and_async_tools() -> None:
    assert set(ASYNC_TOOL_EFFECTS) == set(_SESSION_AWARE_TOOL_HANDLERS) | {"request_advisor_hint"}
    assert {declaration.name for declaration in _REGISTERED_TOOLS} | set(ASYNC_TOOL_EFFECTS) == {
        definition["name"] for definition in get_tool_definitions()
    }


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("get_pipeline_state", {}, ()),
        ("create_blob", {}, ("blob_store",)),
        ("update_blob", {"content": None}, ("blob_store",)),
        ("delete_blob", {}, ("blob_store",)),
        ("wire_blob_inline_ref", {}, ("graph", "validation", "yaml")),
        ("request_interpretation_review", {}, ("interpretation",)),
        ("request_advisor_hint", {}, ()),
    ],
)
@pytest.mark.parametrize("frozen", [False, True])
def test_summary_uses_prospective_effects(name: str, arguments: dict[str, Any], expected: tuple[str, ...], frozen: bool) -> None:
    owned: Mapping[str, Any] = deep_freeze(arguments) if frozen else arguments
    summary = build_tool_proposal_summary(tool_name=name, arguments=ReceivedToolArguments(owned), redacted_arguments=stand_in_redacted({}))
    assert summary.affects == expected


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("custody", ["inline_blob", "blob_id", "none"])
def test_set_pipeline_effects_use_admitted_custody(custody: str, frozen: bool) -> None:
    arguments = _pipeline_arguments()
    if custody == "inline_blob":
        arguments["source"]["inline_blob"] = {"filename": "input.csv", "mime_type": "text/csv", "content": "id\n1\n"}
    elif custody == "blob_id":
        arguments["source"]["blob_id"] = "custodied"
    else:
        arguments["source"]["inline_blob"] = None
    owned: Mapping[str, Any] = deep_freeze(arguments) if frozen else arguments
    SetPipelineArgumentsModel.model_validate(owned)
    expected = ("graph", "validation", "yaml", "blob_store") if custody == "inline_blob" else ("graph", "validation", "yaml")
    assert tuple(domain.value for domain in resolve_tool_effects("set_pipeline", ReceivedToolArguments(owned)).domains) == expected
    assert (
        build_tool_proposal_summary(
            tool_name="set_pipeline", arguments=ReceivedToolArguments(owned), redacted_arguments=stand_in_redacted({})
        ).affects
        == expected
    )


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("invalid", ["source_type", "sources_type", "missing", "both", "source_null", "sources_null", "nodes_type"])
@pytest.mark.parametrize("surface", ["effects", "summary"])
def test_set_pipeline_projections_reject_invalid_complete_input(invalid: str, frozen: bool, surface: str) -> None:
    arguments = _pipeline_arguments()
    SetPipelineArgumentsModel.model_validate(arguments)
    assert tuple(domain.value for domain in resolve_tool_effects("set_pipeline", ReceivedToolArguments(arguments)).domains) == (
        "graph",
        "validation",
        "yaml",
    )
    assert build_tool_proposal_summary(
        tool_name="set_pipeline", arguments=ReceivedToolArguments(arguments), redacted_arguments=stand_in_redacted({})
    ).summary == ("Replace the pipeline with 1 input, 1 processing node, and 1 output.")
    malformed = deepcopy(arguments)
    if invalid == "source_type":
        malformed["source"] = "PRIVATE_MALFORMED_SOURCE"
    elif invalid == "sources_type":
        del malformed["source"]
        malformed["sources"] = "PRIVATE_MALFORMED_SOURCE"
    elif invalid == "missing":
        del malformed["source"]
    elif invalid == "both":
        malformed["sources"] = {"other": deepcopy(arguments["source"])}
    elif invalid == "source_null":
        malformed["source"] = None
    elif invalid == "sources_null":
        del malformed["source"]
        malformed["sources"] = None
    else:
        malformed["nodes"] = "PRIVATE_MALFORMED_SOURCE"
    owned: Mapping[str, Any] = deep_freeze(malformed) if frozen else malformed
    with pytest.raises(ToolArgumentError) as caught:
        if surface == "effects":
            resolve_tool_effects("set_pipeline", ReceivedToolArguments(owned))
        else:
            build_tool_proposal_summary(
                tool_name="set_pipeline", arguments=ReceivedToolArguments(owned), redacted_arguments=stand_in_redacted({})
            )
    assert caught.value.argument == "set_pipeline arguments"
    assert "PRIVATE_MALFORMED_SOURCE" not in str(caught.value)
    # JSON-type repair guidance only for a type fault. The missing, both and
    # null cases fail the source/sources model validator (value_error), whose
    # single fixed message does not say which of the three it was.
    type_shape_guidance = ". Match the tool's declared JSON types. Supply object and array fields as actual JSON objects and arrays, not strings containing JSON."
    expected_guidance = type_shape_guidance if invalid in {"source_type", "sources_type", "nodes_type"} else ""
    assert caught.value.expected == "object conforming to SetPipelineArgumentsModel" + expected_guidance


@pytest.mark.parametrize("validate_arguments", [False, True])
def test_set_pipeline_dispatch_retains_safe_model_rejection(validate_arguments: bool) -> None:
    arguments = _pipeline_arguments()
    arguments["nodes"] = []
    arguments["source"]["on_success"] = "out"
    arguments["source"]["options"]["schema"] = {"mode": "observed"}
    arguments["outputs"][0]["options"]["schema"] = {"mode": "observed"}
    SetPipelineArgumentsModel.model_validate(arguments)
    state = _empty_state()
    result = execute_tool("set_pipeline", arguments, state, _mock_catalog(), validate_arguments=validate_arguments)
    assert result.success
    malformed = {**arguments, "source": "PRIVATE_MALFORMED_SOURCE"}
    with pytest.raises(ToolArgumentError) as caught:
        execute_tool(
            "set_pipeline",
            malformed,
            state,
            _mock_catalog(),
            validate_arguments=validate_arguments,
            raise_schema_argument_errors=validate_arguments,
        )
    assert "PRIVATE_MALFORMED_SOURCE" not in str(caught.value)
    assert state == _empty_state()


@pytest.mark.parametrize("tool", ["upsert_node", "set_pipeline"])
@pytest.mark.parametrize("kind", ["coalesce", "row_union"])
def test_authoring_tools_store_normalized_nodes(tool: str, kind: str) -> None:
    node = {"id": "joiner", "node_type": kind, "input": "right", "on_success": "joined", "branches": ["right", "left"]}
    if tool == "set_pipeline":
        arguments = _pipeline_arguments()
        arguments["source"]["options"]["schema"] = {"mode": "observed"}
        arguments["outputs"][0]["options"]["schema"] = {"mode": "observed"}
        arguments["nodes"] = [node]
    else:
        arguments = node

    result = execute_tool(tool, arguments, _empty_state(), _mock_catalog())
    assert result.success, result
    stored = result.updated_state.to_dict()["nodes"][0]
    if kind == "coalesce":
        assert stored["merge"] == CoalesceSettings.model_fields["merge"].default
        assert stored["policy"] == CoalesceSettings.model_fields["policy"].default
    else:
        assert stored["branches"] == {"right": "right", "left": "left"}
        assert list(stored["branches"]) == ["right", "left"]


def test_unknown_tool_rejects_summary_and_effect_lookup() -> None:
    with pytest.raises(AssertionError, match="Unknown composer tool"):
        resolve_tool_effects("unknown", ReceivedToolArguments({}))
    with pytest.raises(AssertionError, match="Unknown composer tool"):
        build_tool_proposal_summary(tool_name="unknown", arguments=ReceivedToolArguments({}), redacted_arguments=stand_in_redacted({}))


def test_effect_resolution_rejects_corrupted_owned_kind() -> None:
    declaration = ToolDeclaration(
        name="corrupted",
        binding=_REGISTERED_TOOLS[0].binding,
        kind=ToolKind.DISCOVERY,
        description="Exercise an owned declaration corrupted after admission.",
        json_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    object.__setattr__(declaration, "kind", "unknown")
    with pytest.raises(AssertionError, match="Unsupported tool kind"):
        declaration.resolve_effects(ReceivedToolArguments({}))


def test_named_inputs_and_mixed_processing_nodes() -> None:
    arguments = deep_freeze(
        {
            "sources": {
                "first": {"plugin": "csv", "on_success": "first_rows", "on_validation_failure": "discard"},
                "second": {"plugin": "csv", "on_success": "second_rows", "on_validation_failure": "discard"},
            },
            "nodes": [
                {"id": "t", "node_type": "transform", "input": "first_rows", "on_error": "discard"},
                {"id": "g", "node_type": "gate", "input": "second_rows", "on_error": "discard"},
                {"id": "c", "node_type": "collector", "input": "union"},
            ],
            "edges": [],
            "outputs": [
                {"sink_name": "out_a", "plugin": "json", "on_write_failure": "discard"},
                {"sink_name": "out_b", "plugin": "json", "on_write_failure": "discard"},
            ],
        }
    )
    SetPipelineArgumentsModel.model_validate(arguments)
    summary = build_tool_proposal_summary(
        tool_name="set_pipeline", arguments=ReceivedToolArguments(arguments), redacted_arguments=stand_in_redacted({})
    )
    assert summary.summary == "Replace the pipeline with 2 inputs, 3 processing nodes, and 2 outputs."


@pytest.mark.parametrize(
    ("name", "key", "expected"),
    [
        ("set_source", "plugin", "Set the pipeline source to safe-label."),
        ("patch_node_options", "node_id", 'Update options for node "safe-label".'),
        ("patch_output_options", "sink_name", 'Update options for output "safe-label".'),
        ("update_blob", "blob_id", 'Overwrite session file "safe-label".'),
        ("delete_blob", "blob_id", 'Delete session file "safe-label".'),
    ],
)
def test_labels_only_use_redacted_arguments(name: str, key: str, expected: str) -> None:
    summary = build_tool_proposal_summary(
        tool_name=name,
        arguments=ReceivedToolArguments({key: "SECRET_SENTINEL_RAW", "content": "SECRET_SENTINEL_RAW"}),
        redacted_arguments=stand_in_redacted({key: "safe-label"}),
    )
    assert summary.summary == expected
    assert "SECRET_SENTINEL_RAW" not in repr((summary, summary.redacted_arguments.value))


def test_redacted_blob_identifier_uses_generic_file_label() -> None:
    summary = build_tool_proposal_summary(
        tool_name="delete_blob", arguments=ReceivedToolArguments({}), redacted_arguments=stand_in_redacted({"blob_id": "<redacted>"})
    )
    assert summary.summary == "Delete a session file."


def test_patch_node_options_summary_names_target_node() -> None:
    summary = build_tool_proposal_summary(
        tool_name="patch_node_options",
        arguments=ReceivedToolArguments({"node_id": "classify_severity", "patch": {"model": "claude-haiku-4-5"}}),
        redacted_arguments=stand_in_redacted({"node_id": "classify_severity", "patch": {"model": "claude-haiku-4-5"}}),
    )

    assert summary.summary == 'Update options for node "classify_severity".'
    assert summary.affects == ("graph", "validation", "yaml")
