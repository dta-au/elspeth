"""Argument path specimens for the transforms tool plane."""

from dataclasses import replace
from hashlib import sha256

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.protocol import SchemaViolation, SchemaViolationCode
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
    ParitySurface,
    PathOutcomes,
    ToolParityFixture,
)

_NO_EFFECTS = ToolEffects()
_GRAPH_EFFECTS = ToolEffects((EffectDomain.GRAPH, EffectDomain.VALIDATION, EffectDomain.YAML))
_EDIT_EFFECTS = ToolEffects((*_GRAPH_EFFECTS.domains, EffectDomain.INTERPRETATION))
_READ = ExpectedOutcome(True, Admission.MODEL_ADMITTED, _NO_EFFECTS)
_WRITE = ExpectedOutcome(True, Admission.MODEL_ADMITTED, _GRAPH_EFFECTS, state_advanced=True)
_MUTATION_PATHS = (ParitySurface.DIRECT, ParitySurface.AUDITED, ParitySurface.APPROVAL_REPLAY)


def _inventory(_request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _empty_state(), _context()


def _graph(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _splice_state(), _context(data_dir=str(request.getfixturevalue("tmp_path")))


def _metadata(_request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return replace(_empty_state(), metadata=PipelineMetadata(name="Orders", description="Saved description")), _context()


def _prompt(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _approved_state(structured=True), _context(data_dir=str(request.getfixturevalue("tmp_path")), current_state_id="state-1")


def _model_refusal(label: str, model_name: str) -> ExpectedOutcome:
    return ExpectedOutcome(
        False,
        Admission.MODEL_REJECTED,
        None,
        argument_error=ArgumentErrorFields(
            label, f"object conforming to {model_name}", "ValidationError", ToolArgumentErrorCategory.MODEL_VALIDATION
        ),
    )


def _extra_field_paths(
    valid: ExpectedOutcome, direct_invalid: ExpectedOutcome, name: str, *, discovery: bool
) -> dict[ParitySurface, PathOutcomes]:
    model_error = direct_invalid.argument_error
    audited = ExpectedOutcome(
        False,
        Admission.NOT_REACHED,
        None,
        argument_error=ArgumentErrorFields(
            model_error.argument if model_error is not None else "tool arguments",
            model_error.expected if model_error is not None else "an object conforming to the declared argument schema",
            "invalid_schema",
            ToolArgumentErrorCategory.SCHEMA_SHAPE,
            "schema_validation",
            (SchemaViolation((), SchemaViolationCode.UNEXPECTED),),
        ),
    )
    paths = {
        ParitySurface.DIRECT: PathOutcomes(valid, direct_invalid),
        ParitySurface.AUDITED: PathOutcomes(valid, audited),
        ParitySurface.APPROVAL_REPLAY: PathOutcomes(
            valid,
            ExpectedOutcome(
                False,
                Admission.NOT_REACHED,
                None,
                error_message=f"Invalid arguments for tool '{name}': arguments contains unsupported properties.",
            ),
        ),
    }
    if discovery:
        paths[ParitySurface.DISCOVERY] = PathOutcomes(valid, audited)
    return paths


def _write_with_extra_field(name: str, model_name: str, arguments: dict[str, object]) -> ToolParityFixture:
    label = f"{name} arguments"
    return ToolParityFixture(
        name,
        _extra_field_paths(_WRITE, _model_refusal(label, model_name), name, discovery=False),
        _graph,
        arguments,
        {**arguments, "unexpected": True},
    )


def _inventory_fixture(name: str) -> ToolParityFixture:
    return ToolParityFixture(
        name,
        _extra_field_paths(
            _READ,
            ExpectedOutcome(
                False,
                Admission.MODEL_REJECTED,
                None,
                argument_error=ArgumentErrorFields(
                    "tool arguments",
                    "an object conforming to the declared argument schema",
                    "ValidationError",
                    ToolArgumentErrorCategory.MODEL_VALIDATION,
                ),
            ),
            name,
            discovery=True,
        ),
        _inventory,
        {},
        {"unexpected": True},
    )


_SET_METADATA = PathOutcomes(_WRITE, _model_refusal("set_metadata arguments", "_SetMetadataArgumentsModel"))
_CHANGE_SUBSTRING_ARGUMENTS: dict[str, object] = {
    "target": {"kind": "prompt_part", "node_id": "code_themes", "part_index": 0},
    "expected_sha256": sha256(b"Classify ").hexdigest(),
    "expected_state_id": "state-1",
    "edits": [{"old": "Classify", "replacement": "Assess", "replace_all": False}],
}
_CHANGE_SUBSTRING = PathOutcomes(
    ExpectedOutcome(True, Admission.MODEL_ADMITTED, _EDIT_EFFECTS, state_advanced=True),
    ExpectedOutcome(
        False,
        Admission.MODEL_REJECTED,
        _NO_EFFECTS,
        error_code="invalid_arguments",
        error_message="Invalid exact-edit arguments; inspect the target and retry.",
    ),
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
        dict.fromkeys(_MUTATION_PATHS, _SET_METADATA),
        _metadata,
        {"patch": {"description": ""}},
        {"patch": {"name": "  "}},
    ),
    _write_with_extra_field("patch_node_options", "PatchNodeOptionsArgumentsModel", {"node_id": "after", "patch": {}}),
    ToolParityFixture(
        "inspect_prompt_targets",
        _extra_field_paths(
            _READ,
            ExpectedOutcome(
                False,
                Admission.MODEL_REJECTED,
                _NO_EFFECTS,
                error_code="invalid_arguments",
                error_message="Specify one node_id to inspect.",
            ),
            "inspect_prompt_targets",
            discovery=True,
        ),
        _prompt,
        {"node_id": "code_themes"},
        {"node_id": "code_themes", "unexpected": True},
    ),
    ToolParityFixture(
        "change_substring",
        dict.fromkeys(_MUTATION_PATHS, _CHANGE_SUBSTRING),
        _prompt,
        _CHANGE_SUBSTRING_ARGUMENTS,
        {**_CHANGE_SUBSTRING_ARGUMENTS, "target": {"kind": "prompt_part", "node_id": "code_themes", "part_index": 0.0}},
    ),
)
