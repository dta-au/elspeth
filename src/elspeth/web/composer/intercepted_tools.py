"""The tools a model can call that the declared tool registry does not run.

A ``ToolDeclaration`` binds a synchronous handler. The tools here are answered
elsewhere: by an async session handler, by the planner, by the turn itself, or
by the standalone MCP server. They still need one argument model, a stated
place for their arguments, and a surface that offers them, so that nothing
reaches a model without an owner in one of the two registries.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from pydantic import BaseModel

from elspeth.composer_mcp.session_tools import SESSION_TOOL_MODELS
from elspeth.contracts.errors import FrameworkBugError
from elspeth.web.composer.recovery_controls import HandoffArguments, RestoreArguments
from elspeth.web.composer.redaction import MANIFEST, SetPipelineArgumentsModel
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.sessions import RequestAdvisorHintArgumentsModel, _RequestInterpretationReviewArgumentsModel

type ToolSurface = Literal["freeform", "planner", "mcp"]

type ArgumentCustody = Literal[
    # Stored through this tool's own redaction MANIFEST entry.
    "manifest",
    # The candidate is stored as a ``set_pipeline`` proposal, under that entry.
    "set_pipeline_manifest",
    # The message becomes the visible reply. No tool invocation is stored.
    "assistant_reply",
    # Written as received to the standalone server's own local record.
    "local_record",
]


@dataclass(frozen=True, slots=True)
class InterceptedTool:
    name: str
    model: type[BaseModel]
    custody: ArgumentCustody
    surfaces: frozenset[ToolSurface]


_TOOLS: Final = (
    InterceptedTool("request_advisor_hint", RequestAdvisorHintArgumentsModel, "manifest", frozenset({"freeform"})),
    InterceptedTool("request_interpretation_review", _RequestInterpretationReviewArgumentsModel, "manifest", frozenset({"freeform"})),
    InterceptedTool("emit_pipeline_proposal", SetPipelineArgumentsModel, "set_pipeline_manifest", frozenset({"planner"})),
    InterceptedTool("handoff_to_user", HandoffArguments, "assistant_reply", frozenset({"freeform", "planner"})),
    InterceptedTool("restore_parked_graph", RestoreArguments, "assistant_reply", frozenset({"freeform", "planner"})),
    *(InterceptedTool(name, model, "local_record", frozenset({"mcp"})) for name, model in SESSION_TOOL_MODELS.items()),
)

INTERCEPTED_TOOLS: Final[Mapping[str, InterceptedTool]] = MappingProxyType({tool.name: tool for tool in _TOOLS})

if len(INTERCEPTED_TOOLS) != len(_TOOLS) or INTERCEPTED_TOOLS.keys() & _DECLARATIONS_BY_NAME.keys():
    raise RuntimeError("A tool name has more than one owner")
if {tool.name for tool in _TOOLS if tool.custody == "manifest"} != INTERCEPTED_TOOLS.keys() & MANIFEST.keys():
    raise RuntimeError("Intercepted tool custody diverges from the redaction MANIFEST")


def require_owned_tools(surface: ToolSurface, sent: Iterable[str]) -> None:
    """Refuse a tool list that offers a tool without an owner, or omits one its surface answers.

    Callers pass the names of the list they send, so a tool added to that list
    alone cannot escape the check.
    """
    names = list(sent)
    owned = {tool.name for tool in _TOOLS if surface in tool.surfaces}
    offered = set(names)
    registered = offered & _DECLARATIONS_BY_NAME.keys()
    # The freeform loop answers every registered tool. The other surfaces answer a chosen part of them.
    omitted = surface == "freeform" and registered != _DECLARATIONS_BY_NAME.keys()
    if len(offered) != len(names) or offered - registered != owned or omitted:
        raise FrameworkBugError(f"The {surface} tool list does not match the declared tools")
