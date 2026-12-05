"""Invoke Composer tool declarations in tests."""

from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import ReceivedToolArguments


def call_declared_tool(tool_name: str, raw_arguments: dict[str, object], state: CompositionState, context: ToolContext) -> ToolResult:
    """Call a named tool without the public dispatch guards or result enrichment."""
    declaration = _DECLARATIONS_BY_NAME[tool_name]
    bound = declaration.binding.admit(
        tool_name, ReceivedToolArguments(raw_arguments), state, context, default_effects=declaration.default_effects()
    )
    return bound.run(state, context)
