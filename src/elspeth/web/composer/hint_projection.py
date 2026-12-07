"""Project plugin-authored guidance for the receiving Composer tool offer."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from functools import cache
from typing import Any, cast, overload

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance, admit_composer_hint
from elspeth.contracts.prompt_guard import PROMPT_GUARD_CONTENT_PARTS_KEY
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSummary
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
from elspeth.web.composer.prompt_guard_rendering import json_content_parts


@cache
def _composer_tool_names() -> frozenset[str]:
    """Names from the sync, async, MCP and planner registrars."""
    from elspeth.composer_mcp.server import _build_tool_defs
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.pipeline_planner import planner_terminal_tool_definition
    from elspeth.web.composer.tools._dispatch import get_tool_definitions

    return frozenset(
        [
            *(definition["name"] for definition in get_tool_definitions()),
            *(definition["name"] for definition in _build_tool_defs()),
            planner_terminal_tool_definition(dialect=ToolContractDialect.NONE)["function"]["name"],
        ]
    )


def validate_hint_requirements(hints: tuple[ComposerHint, ...]) -> None:
    """Fail catalog startup when a plugin declares an unavailable tool."""
    registered = _composer_tool_names()
    for hint in hints:
        unknown = hint.requires_tools - registered
        if unknown:
            raise ValueError(f"unknown composer tool in hint requirements: {sorted(unknown)}")


@overload
def project_source_card(card: PluginSummary, offered: frozenset[str]) -> PluginSummary: ...


@overload
def project_source_card(card: PluginSchemaInfo, offered: frozenset[str]) -> PluginSchemaInfo: ...


@overload
def project_source_card(card: PluginAssistance, offered: frozenset[str]) -> PluginAssistance: ...


@overload
def project_source_card(card: tuple[ComposerHint, ...], offered: frozenset[str]) -> tuple[ComposerHint, ...]: ...


def project_source_card(
    card: PluginSummary | PluginSchemaInfo | PluginAssistance | tuple[ComposerHint, ...],
    offered: frozenset[str],
) -> PluginSummary | PluginSchemaInfo | PluginAssistance | tuple[ComposerHint, ...]:
    """Keep only hints whose complete declared requirement is in the offer."""
    if type(offered) is not frozenset:
        raise TypeError("offered Composer tools must be a frozenset")
    if isinstance(card, tuple):
        return tuple(hint for hint in card if hint.requires_tools <= offered)
    if isinstance(card, PluginAssistance):
        hints = tuple(hint for hint in cast(tuple[ComposerHint, ...], card.composer_hints) if hint.requires_tools <= offered)
        return replace(card, composer_hints=hints)
    if isinstance(card, PluginSummary | PluginSchemaInfo):
        hints = tuple(hint for hint in card.composer_hints if hint.requires_tools <= offered)
        return card.model_copy(update={"composer_hints": hints})
    raise TypeError("unsupported Composer source card")


def _project_json_value(value: object, offered: frozenset[str]) -> tuple[object, bool]:
    """Project only structurally identified annotated card fields in JSON."""
    if type(value) is list:
        items = [_project_json_value(item, offered) for item in value]
        return [item for item, _ in items], any(changed for _, changed in items)
    if type(value) is not dict:
        return value, False
    is_card = (
        value.get("plugin_type") in ("source", "transform", "sink")
        and (type(value.get("name")) is str or type(value.get("plugin_name")) is str)
        and type(value.get("composer_hints")) is list
    )
    output = dict(value)
    changed = False
    for key, child in value.items():
        if key == "composer_hints" and is_card:
            if type(child) is not list:
                raise TypeError("composer_hints must be a list in a tool result")
            hints = tuple(admit_composer_hint(hint) for hint in child)
            selected = project_source_card(hints, offered)
            if len(selected) != len(hints):
                output[key] = [hint.to_wire() for hint in selected]
                changed = True
        elif key in {"content", "result_canonical"} and type(child) is str:
            try:
                nested = json.loads(child)
            except json.JSONDecodeError:
                continue
            projected_value, nested_changed = _project_json_value(nested, offered)
            if nested_changed:
                output[key] = json.dumps(projected_value, ensure_ascii=False)
                changed = True
        else:
            projected_value, nested_changed = _project_json_value(child, offered)
            if nested_changed:
                output[key] = projected_value
                changed = True
    return output, changed


def project_request_messages[T](messages: list[T], offered: frozenset[str]) -> list[T]:
    """Copy current tool rows for a provider request; leave evidence untouched."""
    projected_messages = deepcopy(messages)
    for item in projected_messages:
        message = cast(dict[str, Any], item)
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if type(content) is not str:
            continue
        try:
            decoded = json.loads(content)
        except json.JSONDecodeError:
            continue
        projected, changed = _project_json_value(decoded, offered)
        if changed:
            rendered = json.dumps(projected, ensure_ascii=False)
            message["content"] = rendered
            message[PROMPT_GUARD_CONTENT_PARTS_KEY] = json_content_parts(rendered, ensure_ascii=False)
    return projected_messages


def project_wire_result[T](result: T, offered: frozenset[str]) -> T:
    """Project an immediate agent-facing tool response without altering input."""
    if type(result) is not dict:
        raise TypeError("Composer tool result must be a JSON object")
    projected, _ = _project_json_value(result, offered)
    return cast(T, projected)


def project_hatch_transcript(transcript: AdvisorVisibleTranscript, offered: frozenset[str]) -> AdvisorVisibleTranscript:
    """Derive a request-only transcript view without changing its event owner."""
    if type(transcript) is not AdvisorVisibleTranscript:
        raise TypeError("hatch transcript must be an owned visible transcript")
    projected, changed = _project_json_value(json.loads(transcript.provider_json), offered)
    if not changed:
        return transcript
    return replace(
        transcript,
        binding=stable_hash({"transcript": transcript.binding, "offered": sorted(offered)}),
        provider_json=json.dumps(projected, ensure_ascii=False),
    )
