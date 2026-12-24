"""Argument path specimens for the transforms tool plane."""

from dataclasses import replace
from hashlib import sha256

import pytest

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import EffectDomain, ToolEffects
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_prompt_patch_reviews import _approved_state
from tests.unit.web.composer.test_splice_transform_tool import _arguments as _splice_arguments
from tests.unit.web.composer.test_splice_transform_tool import _state as _splice_state
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_parity import (
    Admission,
    ArgumentErrorFields,
    ExpectedOutcome,
    ToolParityFixture,
    argument_paths,
    model_error,
)

_NO_EFFECTS = ToolEffects()
_GRAPH_EFFECTS = ToolEffects((EffectDomain.GRAPH, EffectDomain.VALIDATION, EffectDomain.YAML))
_EDIT_EFFECTS = ToolEffects((*_GRAPH_EFFECTS.domains, EffectDomain.INTERPRETATION))
_READ = ExpectedOutcome(True, Admission.MODEL_ADMITTED, _NO_EFFECTS)
_WRITE = ExpectedOutcome(True, Admission.MODEL_ADMITTED, _GRAPH_EFFECTS, state_advanced=True)
_GENERIC_EXPECTED = "an object conforming to the declared argument schema"
_EXTRA = SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=False)
_EMPTY_INVENTORY_EXTRA = SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=True)


def _inventory(_request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _empty_state(), _context()


def _graph(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _splice_state(), _context(data_dir=str(request.getfixturevalue("tmp_path")))


def _metadata(_request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return replace(_empty_state(), metadata=PipelineMetadata(name="Orders", description="Saved description")), _context()


def _prompt(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _approved_state(structured=True), _context(data_dir=str(request.getfixturevalue("tmp_path")), current_state_id="state-1")


def _write_with_extra_field(name: str, model_name: str, arguments: dict[str, object]) -> ToolParityFixture:
    label = f"{name} arguments"
    return ToolParityFixture(
        name,
        argument_paths(name, _WRITE, model_error(label, f"object conforming to {model_name}"), schema_violation=_EXTRA),
        _graph,
        arguments,
        {**arguments, "unexpected": True},
    )


def _inventory_fixture(name: str) -> ToolParityFixture:
    return ToolParityFixture(
        name,
        argument_paths(
            name, _READ, model_error("tool arguments", _GENERIC_EXPECTED), discovery=True, schema_violation=_EMPTY_INVENTORY_EXTRA
        ),
        _inventory,
        {},
        {"unexpected": True},
    )


_SET_METADATA_ERROR = ArgumentErrorFields(
    "set_metadata arguments",
    "an object with a nonblank patch.name",
    "invalid value",
    ToolArgumentErrorCategory.MODEL_VALIDATION,
    "invalid_metadata_name",
    (SchemaViolation(("patch", "name"), SchemaViolationCode.INVALID_VALUE),),
)
_CHANGE_SUBSTRING_ARGUMENTS: dict[str, object] = {
    "target": {"kind": "prompt_part", "node_id": "code_themes", "part_index": 0},
    "expected_sha256": sha256(b"Classify ").hexdigest(),
    "expected_state_id": "state-1",
    "edits": [{"old": "Classify", "replacement": "Assess", "replace_all": False}],
}
_CHANGE_SUBSTRING_ERROR = model_error(
    "tool arguments",
    _GENERIC_EXPECTED + ". Match the tool's declared JSON types. Supply object and array fields as actual JSON objects "
    "and arrays, not strings containing JSON.",
)

FIXTURES: tuple[ToolParityFixture, ...] = (
    _inventory_fixture("list_transforms"),
    _inventory_fixture("list_sinks"),
    _write_with_extra_field(
        "upsert_node", "_UpsertNodeArgumentsModel", {"id": "extra_queue", "node_type": "queue", "input": "extra_queue"}
    ),
    _write_with_extra_field("splice_transform", "SpliceTransformArgumentsModel", _splice_arguments()),
    _write_with_extra_field(
        "upsert_edge",
        "_UpsertEdgeArgumentsModel",
        {"id": "before-after", "from_node": "before", "to_node": "after", "edge_type": "on_success", "label": "Pass rows"},
    ),
    _write_with_extra_field("remove_node", "_RemoveByIdArgumentsModel", {"id": "after"}),
    _write_with_extra_field("remove_edge", "_RemoveByIdArgumentsModel", {"id": "before-after"}),
    ToolParityFixture(
        "set_metadata",
        argument_paths("set_metadata", _WRITE, _SET_METADATA_ERROR),
        _metadata,
        {"patch": {"description": ""}},
        {"patch": {"name": "  "}},
    ),
    _write_with_extra_field("patch_node_options", "PatchNodeOptionsArgumentsModel", {"node_id": "after", "patch": {}}),
    ToolParityFixture(
        "inspect_prompt_targets",
        argument_paths(
            "inspect_prompt_targets",
            _READ,
            model_error("tool arguments", _GENERIC_EXPECTED),
            discovery=True,
            schema_violation=SchemaViolation((), SchemaViolationCode.UNEXPECTED),
        ),
        _prompt,
        {"node_id": "code_themes"},
        {"node_id": "code_themes", "unexpected": True},
    ),
    ToolParityFixture(
        "change_substring",
        argument_paths(
            "change_substring",
            ExpectedOutcome(True, Admission.MODEL_ADMITTED, _EDIT_EFFECTS, state_advanced=True),
            _CHANGE_SUBSTRING_ERROR,
        ),
        _prompt,
        _CHANGE_SUBSTRING_ARGUMENTS,
        {**_CHANGE_SUBSTRING_ARGUMENTS, "target": {"kind": "prompt_part", "node_id": "code_themes", "part_index": 0.0}},
    ),
)
