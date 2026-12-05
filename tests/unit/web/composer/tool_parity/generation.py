"""Argument path specimens for the generation tool plane."""

from __future__ import annotations

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.protocol import SchemaViolation, SchemaViolationCode
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import generation
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import ToolEffects
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_parity import (
    Admission,
    ArgumentErrorFields,
    ExpectedOutcome,
    PathOutcomes,
    ToolParityFixture,
    ToolPath,
)

PENDING: frozenset[str] = frozenset()
_GENERIC_EXPECTATION = "an object conforming to the declared argument schema"
_TYPE_EXPECTATION = (
    _GENERIC_EXPECTATION + ". Match the tool's declared JSON types. Supply object and array fields as actual JSON objects "
    "and arrays, not strings containing JSON."
)
_MODEL_CATALOG = [f"demo/model-{index:02d}" for index in range(60)]


def _read_context(_request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    state = _empty_state()
    return state, _context(baseline=state, baseline_kind="last_validated")


def _models_context(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    monkeypatch: pytest.MonkeyPatch = request.getfixturevalue("monkeypatch")
    monkeypatch.setattr(generation, "read_litellm_model_list", lambda: _MODEL_CATALOG)
    return _read_context(request)


def _schema_refusal_paths(
    name: str,
    invalid_field: str | None,
    *,
    model_type_hint: bool,
) -> dict[ToolPath, PathOutcomes]:
    success = ExpectedOutcome(True, Admission.MODEL_ADMITTED, ToolEffects())
    if invalid_field is None:
        violation = SchemaViolation(loc=(), code=SchemaViolationCode.UNEXPECTED)
        reason = "arguments contains unsupported properties"
    else:
        violation = SchemaViolation(loc=(invalid_field,), code=SchemaViolationCode.INVALID_TYPE)
        reason = f"arguments.{invalid_field} must be of type string"
    schema_error = ExpectedOutcome(
        False,
        Admission.NOT_REACHED,
        None,
        argument_error=ArgumentErrorFields(
            "tool arguments",
            _TYPE_EXPECTATION if invalid_field is not None else _GENERIC_EXPECTATION,
            "invalid_schema",
            ToolArgumentErrorCategory.SCHEMA_SHAPE,
            code="SCHEMA_VALIDATION",
            schema_violations=(violation,),
        ),
    )
    return {
        ToolPath.DIRECT: PathOutcomes(
            success,
            ExpectedOutcome(
                False,
                Admission.MODEL_REJECTED,
                None,
                argument_error=ArgumentErrorFields(
                    "tool arguments",
                    _TYPE_EXPECTATION if model_type_hint else _GENERIC_EXPECTATION,
                    "ValidationError",
                    ToolArgumentErrorCategory.MODEL_VALIDATION,
                ),
            ),
        ),
        ToolPath.AUDITED: PathOutcomes(success, schema_error),
        ToolPath.DISCOVERY: PathOutcomes(success, schema_error),
        ToolPath.APPROVAL_REPLAY: PathOutcomes(
            success,
            ExpectedOutcome(False, Admission.NOT_REACHED, None, error_message=f"Invalid arguments for tool '{name}': {reason}."),
        ),
    }


def _no_args(name: str) -> ToolParityFixture:
    return ToolParityFixture(name, _schema_refusal_paths(name, None, model_type_hint=False), _read_context, {}, {"extra": True})


FIXTURES: tuple[ToolParityFixture, ...] = (
    ToolParityFixture(
        "get_plugin_schema",
        _schema_refusal_paths("get_plugin_schema", "name", model_type_hint=True),
        _read_context,
        {"plugin_type": "source", "name": "csv"},
        {"plugin_type": "source", "name": 3},
    ),
    _no_args("get_expression_grammar"),
    ToolParityFixture(
        "explain_validation_error",
        _schema_refusal_paths("explain_validation_error", "error_text", model_type_hint=True),
        _read_context,
        {"error_text": "no_source_configured"},
        {"error_text": 3},
    ),
    ToolParityFixture(
        "get_plugin_assistance",
        _schema_refusal_paths("get_plugin_assistance", "plugin_name", model_type_hint=True),
        _read_context,
        {"plugin_type": "source", "plugin_name": "csv"},
        {"plugin_type": "source", "plugin_name": 3},
    ),
    _no_args("get_audit_info"),
    ToolParityFixture(
        "list_models",
        _schema_refusal_paths("list_models", "provider", model_type_hint=False),
        _models_context,
        {"provider": "demo/"},
        {"provider": None},
    ),
    _no_args("preview_pipeline"),
    _no_args("diff_pipeline"),
)
