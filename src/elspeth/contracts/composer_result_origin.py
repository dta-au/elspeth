"""In-process identity for Composer tool results sent to a provider."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

TOOL_RESULT_ORIGIN_KEY = "_elspeth_tool_result_origin"


class ToolResultVariant(StrEnum):
    COMPLETED = "completed"
    PLANNER_SCHEMA = "planner_schema"
    ARGUMENT_ERROR = "argument_error"
    TERMINAL_FEEDBACK = "terminal_feedback"
    SUBSTITUTION = "substitution"


@dataclass(frozen=True, slots=True)
class ToolResultOrigin:
    """The dispatched name and server-selected result form, before transport."""

    tool_name: str
    variant: ToolResultVariant
