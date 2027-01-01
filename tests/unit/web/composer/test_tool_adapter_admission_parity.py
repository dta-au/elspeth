"""Admission adapters used outside execute_tool accept and refuse exactly what their tool's binding does.

The set_pipeline candidate builder (planner, batch and commit paths) and the blob
mutation admission (batch staging path) must use their registered bindings. These
tests drive each adapter and the registered binding with the same parity specimens,
so an adapter that admits a wider or different argument shape than its tool fails.

A refusal's public fields are deliberately canonical (the model name is not in them),
so the model that refused is read from the pydantic error the refusal is raised from.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.composer.tools.blobs import admit_blob_mutation
from elspeth.web.composer.tools.sessions import SetPipelineCandidate, build_set_pipeline_candidate
from tests.unit.web.composer.tool_parity import ArgumentErrorFields, ParitySurface, ToolParityFixture, blobs, sessions

type _Adapter = Callable[[dict[str, object], CompositionState, ToolContext], object]


def _candidate(arguments: dict[str, object], state: CompositionState, context: ToolContext) -> object:
    return build_set_pipeline_candidate(arguments, state, context)


def _blob_admission(tool_name: str) -> _Adapter:
    def admit(arguments: dict[str, object], state: CompositionState, context: ToolContext) -> object:
        return admit_blob_mutation(tool_name, ReceivedToolArguments(arguments), state, context)

    return admit


_ADAPTERS: dict[str, _Adapter] = {
    "set_pipeline": _candidate,
    "update_blob": _blob_admission("update_blob"),
    "delete_blob": _blob_admission("delete_blob"),
}


def _admitted(tool_name: str, outcome: object) -> bool:
    """Whether an adapter's return value means it admitted the arguments.

    The blob admission returns None when the mutation may proceed and a failure
    result otherwise; the candidate builder returns a candidate that says whether it
    may be committed or proposed.
    """
    if tool_name == "set_pipeline":
        assert type(outcome) is SetPipelineCandidate
        return outcome.acceptable
    return outcome is None


def _refusing_model(error: ToolArgumentError) -> str:
    """The title of the pydantic model whose validation the refusal was raised from."""
    cause = error.__cause__
    assert type(cause) is ValidationError, f"refusal not raised from model validation: {type(cause).__name__}"
    return cause.title


def _fixture(tool_name: str) -> ToolParityFixture:
    specimens: tuple[ToolParityFixture, ...] = (*blobs.FIXTURES, *sessions.FIXTURES)
    (fixture,) = (fixture for fixture in specimens if fixture.tool_name == tool_name)
    return fixture


@pytest.mark.parametrize("tool_name", sorted(_ADAPTERS))
def test_adapter_refuses_model_invalid_arguments_exactly_as_the_binding(request: pytest.FixtureRequest, tool_name: str) -> None:
    fixture = _fixture(tool_name)
    declaration = _DECLARATIONS_BY_NAME[tool_name]
    state, context = fixture.context_factory(request)

    with pytest.raises(ToolArgumentError) as bound:
        declaration.binding.admit(
            tool_name,
            ReceivedToolArguments(fixture.model_invalid_arguments),
            state,
            context,
            default_effects=declaration.default_effects(),
        )
    with pytest.raises(ToolArgumentError) as adapted:
        _ADAPTERS[tool_name](fixture.model_invalid_arguments, state, context)

    expected = fixture.paths[ParitySurface.DIRECT].binding_error
    assert ArgumentErrorFields.from_error(bound.value) == expected
    assert ArgumentErrorFields.from_error(adapted.value) == expected
    assert _refusing_model(bound.value) == declaration.binding.model.__name__
    assert _refusing_model(adapted.value) == declaration.binding.model.__name__


@pytest.mark.parametrize("tool_name", sorted(_ADAPTERS))
def test_adapter_admits_the_arguments_its_binding_admits(request: pytest.FixtureRequest, tool_name: str) -> None:
    fixture = _fixture(tool_name)
    declaration = _DECLARATIONS_BY_NAME[tool_name]
    state, context = fixture.context_factory(request)

    bound = declaration.binding.admit(
        tool_name,
        ReceivedToolArguments(fixture.valid_arguments),
        state,
        context,
        default_effects=declaration.default_effects(),
    )
    assert isinstance(bound.arguments, declaration.binding.model)

    assert _admitted(tool_name, _ADAPTERS[tool_name](fixture.valid_arguments, state, context))


@pytest.mark.parametrize("tool_name", sorted(_ADAPTERS))
def test_adapter_consumes_its_registered_admission_without_running_the_handler(request: pytest.FixtureRequest, tool_name: str) -> None:
    fixture = _fixture(tool_name)
    declaration = _DECLARATIONS_BY_NAME[tool_name]
    state, context = fixture.context_factory(request)
    admitted = declaration.binding.admit(
        tool_name, ReceivedToolArguments(fixture.valid_arguments), state, context, default_effects=declaration.default_effects()
    )
    assert admitted.arguments is not None
    # Deliberately supply a different model from what parsing the received bytes
    # locally would produce. Parsing before or after the binding must fail here.
    with (
        patch.object(ToolArgumentBinding, "admit", autospec=True, return_value=admitted) as admit,
        patch.object(BoundToolCall, "run", side_effect=AssertionError("preview executed the mutation")),
    ):
        outcome = _ADAPTERS[tool_name](fixture.model_invalid_arguments, state, context)
    admit.assert_called_once_with(
        declaration.binding,
        tool_name,
        ReceivedToolArguments(fixture.model_invalid_arguments),
        state,
        context,
        default_effects=declaration.default_effects(),
    )
    assert admit.call_args.args[0] is declaration.binding
    assert _admitted(tool_name, outcome)


@pytest.mark.parametrize("missing", ["session", "storage"])
def test_blob_preview_preserves_update_precondition_and_delete_validation_order(request: pytest.FixtureRequest, missing: str) -> None:
    update = _fixture("update_blob")
    delete = _fixture("delete_blob")
    state, context = update.context_factory(request)
    context = replace(context, session_engine=None) if missing == "session" else replace(context, data_dir=None)
    refusal = admit_blob_mutation("update_blob", ReceivedToolArguments(update.model_invalid_arguments), state, context)
    assert refusal is not None and not refusal.success
    expected = "Blob tools require session context." if missing == "session" else "Blob tools require data_dir for storage."
    assert refusal.validation.errors[0].message == expected
    with pytest.raises(ToolArgumentError):
        admit_blob_mutation("delete_blob", ReceivedToolArguments(delete.model_invalid_arguments), state, context)
    assert admit_blob_mutation("delete_blob", ReceivedToolArguments(delete.valid_arguments), state, context) == refusal


def test_pipeline_candidate_accepts_frozen_received_arguments(request: pytest.FixtureRequest) -> None:
    fixture = _fixture("set_pipeline")
    state, context = fixture.context_factory(request)
    received = ReceivedToolArguments(fixture.valid_arguments)
    assert build_set_pipeline_candidate(received.value, state, context).acceptable
    assert received == ReceivedToolArguments(fixture.valid_arguments)
