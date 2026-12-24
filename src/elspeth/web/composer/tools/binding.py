"""Pair a tool's argument model and handler before erasing their shared type."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Never

from pydantic import BaseModel, ValidationError

from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext, ToolResult, _validate_mutation_arguments
from elspeth.web.composer.tools.admitted_arguments import AdmittedArguments, project_admitted_arguments
from elspeth.web.composer.tools.declarations import ToolEffects


@dataclass(frozen=True, slots=True)
class ReceivedToolArguments:
    """The received, unadmitted tool arguments, held frozen for evidence and admission only.

    ``deep_thaw(value)`` is a fresh mutable copy; for a decoded JSON object it equals what was received.
    """

    value: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        freeze_fields(self, "value")


type _Run = Callable[[CompositionState, ToolContext], ToolResult]
type _Precondition = Callable[[CompositionState, ToolContext], ToolResult | None]
type _Translate = Callable[[ReceivedToolArguments, ValidationError], ToolArgumentError]
# The model/handler pairing is existential here. Only the generic binding
# closure can supply the concrete model, so consumers may inspect but not call.
type _TypedHandler = (
    Callable[[Never, CompositionState, ToolContext], ToolResult]
    | Callable[[Never, ReceivedToolArguments, CompositionState, ToolContext], ToolResult]
)


@dataclass(frozen=True, slots=True)
class BoundToolCall:
    """One admitted attempt, or an admission refusal with no model or effects."""

    tool_name: str
    arguments: BaseModel | None = field(repr=False)
    admitted_arguments: AdmittedArguments | None = field(init=False)
    effects: ToolEffects
    _run: _Run

    def __post_init__(self) -> None:
        projection = project_admitted_arguments(self.arguments) if self.arguments is not None else None
        object.__setattr__(self, "admitted_arguments", projection)

    def run(self, state: CompositionState, context: ToolContext) -> ToolResult:
        return self._run(state, context)


@dataclass(frozen=True, slots=True)
class ToolArgumentBinding:
    """Type-erased registration whose closures retain the model/handler pairing."""

    model: type[BaseModel]
    label: str
    _bind: Callable[[str, ReceivedToolArguments, ToolEffects], BoundToolCall]
    _effects: Callable[[ReceivedToolArguments], ToolEffects] | None
    _precondition: _Precondition | None
    typed_handler: _TypedHandler = field(repr=False)
    takes_received: bool

    def admit(
        self,
        tool_name: str,
        received: ReceivedToolArguments,
        state: CompositionState,
        context: ToolContext,
        *,
        default_effects: ToolEffects,
    ) -> BoundToolCall:
        if self._precondition is not None:
            refusal = self._precondition(state, context)
            if refusal is not None:
                return BoundToolCall(tool_name, None, ToolEffects(), lambda _state, _context: refusal)
        return self._bind(tool_name, received, default_effects)

    def effects_of_received(self, tool_name: str, received: ReceivedToolArguments, *, default_effects: ToolEffects) -> ToolEffects:
        """Resolve effects for callers that do not run or hold an admitted call."""
        if self._effects is None:
            return default_effects
        return self._effects(received)


def bind_arguments[M: BaseModel](
    model: type[M],
    handler: Callable[[M, CompositionState, ToolContext], ToolResult],
    *,
    label: str,
    effects: Callable[[M], ToolEffects] | None = None,
    precondition: _Precondition | None = None,
    translate: _Translate | None = None,
) -> ToolArgumentBinding:
    """Bind a synchronous handler to the concrete model it consumes."""

    def handle(admitted: M, _received: ReceivedToolArguments, state: CompositionState, context: ToolContext) -> ToolResult:
        return handler(admitted, state, context)

    return _bind_arguments(model, handle, label, effects, precondition, translate, typed_handler=handler, takes_received=False)


def bind_arguments_with_received[M: BaseModel](
    model: type[M],
    handler: Callable[[M, ReceivedToolArguments, CompositionState, ToolContext], ToolResult],
    *,
    label: str,
    effects: Callable[[M], ToolEffects] | None = None,
    precondition: _Precondition | None = None,
    translate: _Translate | None = None,
) -> ToolArgumentBinding:
    """Bind a handler that also needs the received arguments as evidence."""
    return _bind_arguments(model, handler, label, effects, precondition, translate, typed_handler=handler, takes_received=True)


def _bind_arguments[M: BaseModel](
    model: type[M],
    handler: Callable[[M, ReceivedToolArguments, CompositionState, ToolContext], ToolResult],
    label: str,
    effects: Callable[[M], ToolEffects] | None,
    precondition: _Precondition | None,
    translate: _Translate | None,
    *,
    typed_handler: _TypedHandler,
    takes_received: bool,
) -> ToolArgumentBinding:
    def parse(received: ReceivedToolArguments) -> M:
        if translate is None:
            return _validate_mutation_arguments(model, deep_thaw(received.value), label)
        try:
            return model.model_validate(deep_thaw(received.value))
        except ValidationError as exc:
            raise translate(received, exc) from exc

    def bind(tool_name: str, received: ReceivedToolArguments, default_effects: ToolEffects) -> BoundToolCall:
        admitted = parse(received)

        def run(state: CompositionState, context: ToolContext) -> ToolResult:
            return handler(admitted, received, state, context)

        return BoundToolCall(tool_name, admitted, default_effects if effects is None else effects(admitted), run)

    def effects_of_raw(received: ReceivedToolArguments) -> ToolEffects:
        assert effects is not None
        return effects(parse(received))

    return ToolArgumentBinding(
        model, label, bind, effects_of_raw if effects is not None else None, precondition, typed_handler, takes_received
    )
