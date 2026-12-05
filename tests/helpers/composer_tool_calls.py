"""Helpers for invoking or substituting Composer tool declarations in tests."""

from dataclasses import replace

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext, ToolHandler, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import ReceivedToolArguments
from elspeth.web.composer.tools.declarations import ToolDeclaration


def replace_raw_handler(declaration: ToolDeclaration, handler: ToolHandler) -> ToolDeclaration:
    """Build a raw declaration double without changing its registered schema metadata."""
    assert declaration.handler is not None
    return replace(declaration, json_schema=deep_thaw(declaration.json_schema), handler=handler)


def call_declared_tool(tool_name: str, raw_arguments: dict[str, object], state: CompositionState, context: ToolContext) -> ToolResult:
    """Call a named tool without the public dispatch guards or result enrichment."""
    declaration = _DECLARATIONS_BY_NAME[tool_name]
    if declaration.binding is not None:
        bound = declaration.binding.admit(
            tool_name, ReceivedToolArguments(raw_arguments), state, context, default_effects=declaration.default_effects()
        )
        return bound.run(state, context)
    assert declaration.handler is not None
    return declaration.handler(raw_arguments, state, context)
