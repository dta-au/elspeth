"""Argument path specimens for the sessions tool plane."""

from __future__ import annotations

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import GRAPH_EFFECTS
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_parity import (
    Admission,
    ArgumentErrorFields,
    ExpectedOutcome,
    ParitySurface,
    PathOutcomes,
    ToolParityFixture,
)
from tests.unit.web.composer.tool_parity.generation import _read_context, _schema_refusal_paths

SET_PIPELINE_MODEL_ERROR = ArgumentErrorFields(
    "set_pipeline arguments",
    "object conforming to SetPipelineArgumentsModel",
    "ValidationError",
    ToolArgumentErrorCategory.MODEL_VALIDATION,
)


def _write_context(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _empty_state(), _context(data_dir=str(request.getfixturevalue("tmp_path")), session_id="test-session")


def _pipeline() -> dict[str, object]:
    return {
        "source": {
            "plugin": "csv",
            "on_success": "results",
            "on_validation_failure": "discard",
            "options": {"path": "blobs/test-session/input.csv", "schema": {"mode": "observed"}},
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "results",
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {
                    "path": "outputs/test-session/out.json",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
            }
        ],
    }


def pipeline_with_invalid_timeout() -> dict[str, object]:
    # The in-process schema check accepts this as positive, but the model also requires finiteness.
    return {**_pipeline(), "nodes": [{"id": "join", "node_type": "coalesce", "input": "branch", "timeout_seconds": float("inf")}]}


_WRITE_OUTCOMES = PathOutcomes(
    ExpectedOutcome(True, Admission.MODEL_ADMITTED, GRAPH_EFFECTS, state_advanced=True),
    ExpectedOutcome(False, Admission.MODEL_REJECTED, None, argument_error=SET_PIPELINE_MODEL_ERROR),
)
FIXTURES: tuple[ToolParityFixture, ...] = (
    ToolParityFixture(
        "get_pipeline_state",
        _schema_refusal_paths("get_pipeline_state", "component", model_type_hint=False),
        _read_context,
        {},
        {"component": None},
    ),
    ToolParityFixture(
        "set_pipeline",
        dict.fromkeys((ParitySurface.DIRECT, ParitySurface.AUDITED, ParitySurface.APPROVAL_REPLAY), _WRITE_OUTCOMES),
        _write_context,
        _pipeline(),
        pipeline_with_invalid_timeout(),
    ),
)
