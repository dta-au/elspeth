"""Construction of in-process Composer tool-result messages."""

from __future__ import annotations

from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import PROMPT_GUARD_CONTENT_PARTS_KEY, PromptGuardContentPart


def build_tool_result_message(
    tool_call_id: str,
    content: str,
    content_parts: tuple[PromptGuardContentPart, ...],
    origin: ToolResultOrigin,
) -> dict[str, str | tuple[PromptGuardContentPart, ...] | ToolResultOrigin]:
    """Build a tool-result row with its producer's origin."""
    if type(origin) is not ToolResultOrigin:
        raise AuditIntegrityError("Composer tool result requires an owned origin")
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "content": content,
        PROMPT_GUARD_CONTENT_PARTS_KEY: content_parts,
        TOOL_RESULT_ORIGIN_KEY: origin,
    }
