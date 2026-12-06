"""Admission adapters used outside execute_tool accept and refuse exactly what their tool's binding does.

The set_pipeline candidate builder (planner, batch and commit paths) and the blob
mutation admission (batch staging path) parse received arguments themselves. These
tests drive each adapter and the registered binding with the same parity specimens,
so an adapter that admits a wider or different argument shape than its tool fails.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import ReceivedToolArguments
from elspeth.web.composer.tools.blobs import admit_blob_mutation
from elspeth.web.composer.tools.sessions import build_set_pipeline_candidate
from tests.unit.web.composer.tool_parity import ArgumentErrorFields, ToolParityFixture, ToolPath, blobs, sessions

type _Adapter = Callable[[dict[str, object], CompositionState, ToolContext], object]


def _candidate(arguments: dict[str, object], state: CompositionState, context: ToolContext) -> object:
    return build_set_pipeline_candidate(arguments, state, context)


def _blob_admission(tool_name: str) -> _Adapter:
    def admit(arguments: dict[str, object], state: CompositionState, context: ToolContext) -> object:
        return admit_blob_mutation(tool_name, arguments, state, context)

    return admit


_ADAPTERS: dict[str, _Adapter] = {
    "set_pipeline": _candidate,
    "update_blob": _blob_admission("update_blob"),
    "delete_blob": _blob_admission("delete_blob"),
}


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

    expected = fixture.paths[ToolPath.DIRECT].invalid.argument_error
    assert ArgumentErrorFields.from_error(bound.value) == expected
    assert ArgumentErrorFields.from_error(adapted.value) == expected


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

    _ADAPTERS[tool_name](fixture.valid_arguments, state, context)
