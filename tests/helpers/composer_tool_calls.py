"""Invoke Composer tool declarations in tests."""

from dataclasses import replace

from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.declarations import EffectDomain
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.source_proof import checked_preview


def call_declared_tool(tool_name: str, raw_arguments: dict[str, object], state: CompositionState, context: ToolContext) -> ToolResult:
    """Call a named tool without the public dispatch guards or result enrichment."""
    declaration = _DECLARATIONS_BY_NAME[tool_name]
    bound = declaration.binding.admit(
        tool_name, ReceivedToolArguments(raw_arguments), state, context, default_effects=declaration.default_effects()
    )
    if EffectDomain.BLOB_STORE in bound.effects.domains and context.effect_origin is None:
        binder = effect_binder(context.session_engine, context.session_operation_context, tool_name, context.user_message_id)
        if binder is not None:
            context = replace(context, effect_origin=binder())
    return checked_preview(tool_name, bound.run(state, context))
