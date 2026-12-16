"""In-process identity for Composer tool results sent to a provider."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import JsonValue

from elspeth.contracts.errors import AuditIntegrityError

TOOL_RESULT_ORIGIN_KEY = "_elspeth_tool_result_origin"


class ToolResultVariant(StrEnum):
    COMPLETED = "completed"
    PLANNER_SCHEMA = "planner_schema"
    ARGUMENT_ERROR = "argument_error"
    TERMINAL_FEEDBACK = "terminal_feedback"
    SUBSTITUTION = "substitution"

    def matches_tool(self, name: JsonValue) -> bool:
        if self is ToolResultVariant.PLANNER_SCHEMA:
            return name == "get_plugin_schema"
        if self is ToolResultVariant.TERMINAL_FEEDBACK:
            return name == "emit_pipeline_proposal"
        return True


@dataclass(frozen=True, slots=True)
class ToolResultOrigin:
    """The dispatched name and server-selected result form, before transport."""

    tool_name: str
    variant: ToolResultVariant

    def __post_init__(self) -> None:
        if type(self.tool_name) is not str or type(self.variant) is not ToolResultVariant or not self.variant.matches_tool(self.tool_name):
            raise AuditIntegrityError("Tool result origin has an invalid tool or result variant")
