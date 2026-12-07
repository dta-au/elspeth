"""Base-first REQUEST fixtures.

Before changing Composer messages to ChatMessage, run
``python tests/unit/web/composer/_request_pin_remeasure.py`` on the new base,
update any moved literal digests, then make the carrier change without moving
those digests. Only this module's message constructors change in that phase.
"""

from __future__ import annotations

from typing import Any

from elspeth.contracts.prompt_guard import (
    PROMPT_GUARD_CONTENT_PARTS_KEY,
    PROMPT_GUARD_TOOL_ARGUMENT_PARTS_KEY,
    PROMPT_GUARD_TRUST_KEY,
    PromptGuardContentPart,
    PromptGuardToolArgumentParts,
    PromptGuardTrust,
)
from elspeth.web.composer.prompts import CATALOG_CONTEXT_PREFIX


def request_inputs(
    *,
    content: str | None = "reply",
    content_missing: bool = False,
    tool_calls: bool | None = True,
    with_tools: bool | None = True,
    trust: bool = True,
    reference_partition: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    """Composer producer shapes; options vary the presence cases they distinguish."""
    # prompts.py:636,642: instruction and catalog reference messages.
    system: dict[str, Any] = {"role": "system", "content": "Skill \u03b1\n"}
    catalog: dict[str, Any] = {"role": "user", "content": CATALOG_CONTEXT_PREFIX + "catalog \u03b2"}
    if trust:
        system[PROMPT_GUARD_TRUST_KEY] = PromptGuardTrust.INSTRUCTION
        catalog[PROMPT_GUARD_TRUST_KEY] = PromptGuardTrust.REFERENCE
    # pipeline_planner.py:1913,1919,1935-1937 and tool_batch.py:1186-1202:
    # assistant content and conditional tool_calls (including present-empty).
    assistant: dict[str, Any] = {"role": "assistant"}
    if not content_missing:
        assistant["content"] = content
    if tool_calls is not None:
        assistant["tool_calls"] = (
            [{"id": "call-1", "type": "function", "function": {"name": "inspect", "arguments": '{"z":1,"a":2}'}}] if tool_calls else []
        )
    # tool_batch.py:1352: tool result plus exact content partition.
    tool: dict[str, Any] = {"role": "tool", "tool_call_id": "call-1", "content": '{"result":"\u03b3"}'}
    if trust:
        tool[PROMPT_GUARD_CONTENT_PARTS_KEY] = (PromptGuardContentPart('{"result":"\u03b3"}'),)
    # prompts.py:674: current user request.
    user: dict[str, Any] = {"role": "user", "content": "Please continue"}
    if reference_partition:
        # prompts.py:542: producer-owned content partitions can credit only their reference portion.
        user[PROMPT_GUARD_CONTENT_PARTS_KEY] = (
            PromptGuardContentPart("Please ", PromptGuardTrust.REFERENCE),
            PromptGuardContentPart("continue"),
        )
    messages = [system, catalog, assistant, tool, user]
    # planner_tool_definitions / tool_batch.py: tool order and definition shape.
    tools = [{"type": "function", "function": {"name": "inspect", "parameters": {"type": "object"}}}]
    return messages, (tools if with_tools else [] if with_tools is False else None)


def projection_inputs(*, trust: bool = True, tool_calls: bool | None = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Owned trust and partition shapes from prompts.py:636,642 and tool_batch.py:637."""
    messages, tools = request_inputs(trust=trust, tool_calls=tool_calls)
    if trust:
        assistant = messages[2]
        assistant[PROMPT_GUARD_TOOL_ARGUMENT_PARTS_KEY] = (PromptGuardToolArgumentParts(0, (PromptGuardContentPart('{"z":1,"a":2}'),)),)
    assert tools is not None
    return messages, tools


def runtime_inputs():
    """Runtime ChatMessage shapes from plugins/transforms/llm/transform.py:363,369."""
    from elspeth.contracts.chat_parts import ChatMessage, ImagePart, TextPart

    # Valid PNG signature; the runtime carrier owns image bytes and metadata.
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\nimage-payload", blob_ref="blob-1")
    return [ChatMessage(role="system", content="runtime skill"), ChatMessage(role="user", content=(TextPart("look"), image))]


def audit_inputs() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """prompts.py:636,642,674: text-only sent request for durable audit."""
    return [
        {"role": "system", "content": "Skill \u03b1"},
        {"role": "user", "content": "Reference \u03b2"},
        {"role": "user", "content": "Please continue"},
    ], [{"type": "function", "function": {"name": "inspect", "parameters": {"type": "object"}}}]
