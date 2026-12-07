"""Argument path specimens for the outputs tool plane."""

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.protocol import SchemaViolation, SchemaViolationCode
from elspeth.web.composer.state import CompositionState, OutputSpec
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import GRAPH_EFFECTS
from tests.unit.web.composer.test_output_rejection_contracts import _context, _options
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_parity import (
    Admission,
    ArgumentErrorFields,
    ExpectedOutcome,
    ParitySurface,
    PathOutcomes,
    ToolParityFixture,
)


def _plain(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _empty_state(), _context(data_dir=str(request.getfixturevalue("tmp_path")), session_id="test-session")


def _existing(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    state, context = _plain(request)
    return state.with_output(OutputSpec(name="main", plugin="json", options=_options(), on_write_failure="discard")), context


def _paths(name: str, model: str, missing: str) -> dict[ParitySurface, PathOutcomes]:
    argument = f"{name} arguments"
    expected = f"object conforming to {model}"
    valid = ExpectedOutcome(True, Admission.MODEL_ADMITTED, GRAPH_EFFECTS, state_advanced=True)
    return {
        ParitySurface.DIRECT: PathOutcomes(
            valid,
            ExpectedOutcome(
                False,
                Admission.MODEL_REJECTED,
                None,
                argument_error=ArgumentErrorFields(argument, expected, "ValidationError", ToolArgumentErrorCategory.MODEL_VALIDATION),
            ),
        ),
        ParitySurface.AUDITED: PathOutcomes(
            valid,
            ExpectedOutcome(
                False,
                Admission.NOT_REACHED,
                None,
                argument_error=ArgumentErrorFields(
                    argument,
                    expected,
                    "invalid_schema",
                    ToolArgumentErrorCategory.SCHEMA_SHAPE,
                    "SCHEMA_VALIDATION",
                    (SchemaViolation((missing,), SchemaViolationCode.MISSING),),
                ),
            ),
        ),
        ParitySurface.APPROVAL_REPLAY: PathOutcomes(
            valid,
            ExpectedOutcome(
                False,
                Admission.NOT_REACHED,
                None,
                error_message=f"Invalid arguments for tool '{name}': arguments.{missing} is missing required property.",
            ),
        ),
    }


FIXTURES: tuple[ToolParityFixture, ...] = (
    ToolParityFixture(
        "set_output",
        _paths("set_output", "_SetOutputArgumentsModel", "options"),
        _plain,
        {"sink_name": "main", "plugin": "json", "on_write_failure": "discard", "options": _options()},
        {"sink_name": "main", "plugin": "json", "on_write_failure": "discard"},
    ),
    ToolParityFixture(
        "remove_output",
        _paths("remove_output", "_RemoveOutputArgumentsModel", "sink_name"),
        _existing,
        {"sink_name": "main"},
        {},
    ),
    ToolParityFixture(
        "patch_output_options",
        _paths("patch_output_options", "PatchOutputOptionsArgumentsModel", "patch"),
        _existing,
        {"sink_name": "main", "patch": {"encoding": "utf-8"}},
        {"sink_name": "main"},
    ),
)
