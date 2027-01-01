"""Capture bounded logical messages/tools, never transport kwargs or images.

The finite credential detector is not general DLP. It filters every message
unless an owned message type or explicit producer provenance says the complete
slot is ELSPETH text. Owned instructions, graph/catalog results and tool
definitions are copied without credential scanning.
"""

from __future__ import annotations

import math
import re
from typing import cast

from pydantic import JsonValue
from rfc8785 import CanonicalizationError

from elspeth.contracts.composer_provider_context import PrivateProviderContext, ProviderContextUnavailableReason
from elspeth.contracts.composer_provider_request import FunctionTool
from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT, find_credential_material
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.prompt_guard import DetachedPromptGuardEvidence
from elspeth.web.composer.bounded_json import JSON_MAX_TOTAL_UTF8_BYTES, JsonBoundaryError, JsonTraversalBudget
from elspeth.web.composer.context_budget import CONTEXT_BUDGET_TOOL_RESULT_STUB
from elspeth.web.composer.diagnostic_evidence import _POLICY, _call_for_record, _decode, _DuplicateKeys, _without_credentials
from elspeth.web.composer.protocol import ComposerAdmissionRefused
from elspeth.web.composer.provider_thinking import native_thinking_blocks
from elspeth.web.composer.redaction import MANIFEST

_DATA_URL = re.compile(r"\bdata:[^,\s]*,", re.IGNORECASE)


class _UnavailableContext(ValueError):
    """Closed reason without untrusted content or exception stringification."""

    def __init__(self, reason: ProviderContextUnavailableReason) -> None:
        super().__init__(reason)
        self.reason = reason


def _copy_json(value: object, budget: JsonTraversalBudget, depth: int = 0) -> JsonValue:
    """Detach exact finite JSON under one aggregate input/decoded-slot budget."""
    budget.check_depth(depth, label="provider context")
    if type(value) is dict:
        budget.consume_items(len(value), label="provider context")
        result: dict[str, JsonValue] = {}
        for key, child in value.items():
            if type(key) is not str:
                raise _UnavailableContext("unsupported")
            budget.consume_text(key, label="provider context")
            result[key] = _copy_json(child, budget, depth + 1)
        return result
    if type(value) is list:
        budget.consume_items(len(value), label="provider context")
        return [_copy_json(child, budget, depth + 1) for child in value]
    if type(value) is str:
        # Full Composer prompts exceed the ordinary leaf cap. The shared
        # aggregate byte budget still bounds the complete retained request.
        budget.consume_text(value, label="provider context", enforce_string_limit=False)
        # Image data URLs are unsafe even when embedded in ordinary text or
        # an encoded argument. No decoding/fetching or raw fallback occurs.
        if _DATA_URL.search(value) is not None:
            raise _UnavailableContext("unsupported")
        return value
    if value is None:
        return None
    if type(value) is bool:
        return value
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise _UnavailableContext("unsupported")


def _object(value: JsonValue) -> dict[str, JsonValue]:
    if type(value) is not dict:
        raise _UnavailableContext("unsupported")
    return value


def _text(value: JsonValue) -> str:
    if type(value) is not str:
        raise _UnavailableContext("unsupported")
    return value


def _safe_data(value: JsonValue) -> None:
    """Validate the detached owned value without credential scanning."""
    if type(value) is dict:
        for key, child in value.items():
            _text(key)
            _safe_data(child)
    elif type(value) is list:
        for child in value:
            _safe_data(child)
    elif value is not None and type(value) not in (str, bool, int, float):
        raise _UnavailableContext("unsupported")


def _encoded_tool_json(
    value: JsonValue,
    *,
    tool_name: str,
    budget: JsonTraversalBudget,
    reasons: set[str],
    scan: bool,
    tool_result: bool = False,
) -> str:
    if tool_name not in MANIFEST and tool_name != "emit_pipeline_proposal":
        raise _UnavailableContext("unsupported")
    if type(value) is not str:
        raise _UnavailableContext("unsupported")
    # The context budget replaces a shed tool result with this one constant,
    # which is server-authored plain text, not JSON. It is admitted by exact
    # equality, and only as a result: any other non-JSON text, including the
    # constant with anything added, and the constant as arguments, still fails.
    if tool_result and value == CONTEXT_BUDGET_TOOL_RESULT_STUB:
        return value
    try:
        decoded = _decode(value)
    except _DuplicateKeys:
        raise _UnavailableContext("duplicate_keys") from None
    except JsonBoundaryError:
        raise
    except ValueError:
        raise _UnavailableContext("malformed_json") from None
    decoded = _copy_json(decoded, budget)
    if not scan:
        return value
    slot_reasons: set[str] = set()
    projected = _without_credentials(decoded, slot_reasons) if tool_result else _call_for_record(decoded, tool_name, slot_reasons)
    reasons.update(slot_reasons)
    return canonical_json(projected) if slot_reasons else value


def _message_content(content: JsonValue, *, reasons: set[str], scan: bool) -> None:
    if content is None:
        return
    if type(content) is str:
        return
    if type(content) is not list:
        raise _UnavailableContext("unsupported")
    for block_value in content:
        block = _object(block_value)
        if set(block) - {"type", "text", "cache_control"} or "type" not in block or "text" not in block:
            raise _UnavailableContext("unsupported")
        if block["type"] != "text":
            raise _UnavailableContext("unsupported")
        text = _text(block["text"])
        if scan and find_credential_material(text, _POLICY) is not None:
            reasons.add("recognized_credential")
            block["text"] = REDACTED_CREDENTIAL_TEXT


def _check_messages(
    messages: JsonValue,
    budget: JsonTraversalBudget,
    *,
    credential_scan_message_indexes: frozenset[int],
    reasons: set[str],
) -> None:
    if type(messages) is not list:
        raise _UnavailableContext("unsupported")
    calls: dict[str, str] = {}
    for index, message_value in enumerate(messages):
        message = _object(message_value)
        scan = index in credential_scan_message_indexes
        if set(message) - {"role", "content", "tool_calls", "tool_call_id", "name", "cache_control", "thinking_blocks"}:
            raise _UnavailableContext("unsupported")
        if "role" not in message:
            raise _UnavailableContext("unsupported")
        role = message["role"]
        if type(role) is not str or role not in {"system", "developer", "user", "assistant", "tool"}:
            raise _UnavailableContext("unsupported")
        if "thinking_blocks" in message:
            if role != "assistant":
                raise _UnavailableContext("unsupported")
            try:
                native_thinking_blocks(message["thinking_blocks"])
            except ComposerAdmissionRefused:
                raise _UnavailableContext("unsupported") from None
        if role != "tool" and "tool_call_id" in message:
            raise _UnavailableContext("unsupported")
        if "name" in message:
            _text(message["name"])
        if role == "tool":
            if "tool_call_id" not in message or "content" not in message:
                raise _UnavailableContext("unsupported")
            call_id = _text(message["tool_call_id"])
            if call_id not in calls:
                raise _UnavailableContext("unsupported")
            message["content"] = _encoded_tool_json(
                message["content"],
                tool_name=calls.pop(call_id),
                budget=budget,
                reasons=reasons,
                scan=scan,
                tool_result=True,
            )
        elif "content" in message:
            content = message["content"]
            _message_content(content, reasons=reasons, scan=scan)
            if scan and type(content) is str and find_credential_material(content, _POLICY) is not None:
                reasons.add("recognized_credential")
                message["content"] = REDACTED_CREDENTIAL_TEXT
        if "tool_calls" in message:
            if role != "assistant" or type(message["tool_calls"]) is not list:
                raise _UnavailableContext("unsupported")
            for call_value in message["tool_calls"]:
                call = _object(call_value)
                if set(call) != {"id", "type", "function"} or call["type"] != "function":
                    raise _UnavailableContext("unsupported")
                call_id = _text(call["id"])
                function = _object(call["function"])
                if set(function) != {"name", "arguments"} or call_id in calls:
                    raise _UnavailableContext("unsupported")
                name = _text(function["name"])
                function["arguments"] = _encoded_tool_json(function["arguments"], tool_name=name, budget=budget, reasons=reasons, scan=scan)
                calls[call_id] = name
    if calls:
        raise _UnavailableContext("unsupported")


def _check_tools(tools: JsonValue) -> None:
    if tools is None:
        return
    if type(tools) is not list:
        raise _UnavailableContext("unsupported")
    for tool_value in tools:
        tool = _object(tool_value)
        if set(tool) - {"type", "function", "cache_control"} or "type" not in tool or "function" not in tool:
            raise _UnavailableContext("unsupported")
        if tool["type"] != "function":
            raise _UnavailableContext("unsupported")
        function = _object(tool["function"])
        if set(function) - {"name", "description", "parameters", "strict"} or "name" not in function:
            raise _UnavailableContext("unsupported")
        _text(function["name"])
        if "description" in function:
            _text(function["description"])
        if "parameters" in function:
            _safe_data(function["parameters"])
        if "strict" in function and type(function["strict"]) is not bool:
            raise _UnavailableContext("unsupported")
        if "cache_control" in tool:
            _safe_data(tool["cache_control"])


def capture_provider_context(
    *, messages: object, tools: list[FunctionTool] | None, evidence: DetachedPromptGuardEvidence | None = None
) -> PrivateProviderContext:
    """Snapshot only explicitly supplied ordered messages/tools before await.

    ``None`` means tools omitted; an empty list means an explicitly empty list.
    This preparation receipt never asserts that the SDK or remote provider
    received the request. Physical dispatch remains the call owner's fact.
    """
    try:
        if evidence is not None and (type(evidence) is not DetachedPromptGuardEvidence or type(messages) is not list):
            raise _UnavailableContext("unsupported")
        budget = JsonTraversalBudget()
        context = _object(
            _copy_json(
                {
                    "schema_version": "composer.provider-context.v1",
                    "capture_boundary": "prepared_litellm_messages_and_tools",
                    "messages": messages,
                    "tools": tools,
                },
                budget,
            )
        )
        context_messages = context["messages"]
        if evidence is None:
            if type(context_messages) is not list:
                raise _UnavailableContext("unsupported")
            scan_indexes: set[int] = set()
            for index, message in enumerate(context_messages):
                if (
                    type(message) is dict
                    and "role" in message
                    and type(message["role"]) is str
                    and message["role"] in {"user", "assistant", "tool"}
                ):
                    scan_indexes.add(index)
            credential_scan_message_indexes = frozenset(scan_indexes)
        else:
            credential_scan_message_indexes = evidence.credential_scan_message_indexes
        reasons: set[str] = set()
        _check_messages(
            context_messages,
            budget,
            credential_scan_message_indexes=credential_scan_message_indexes,
            reasons=reasons,
        )
        _check_tools(context["tools"])
        content = canonical_json(context)
        if len(content.encode("utf-8")) > JSON_MAX_TOTAL_UTF8_BYTES:
            raise JsonBoundaryError("provider context exceeds encoded bounds")
        if reasons:
            ordered_reasons = cast(
                tuple[ProviderContextUnavailableReason, ...],
                tuple(reason for reason in ("credential_field", "recognized_credential", "unsupported") if reason in reasons),
            )
            return PrivateProviderContext(disposition="filtered", canonical=content, reasons=ordered_reasons)
        return PrivateProviderContext(disposition="retained", canonical=content)
    except JsonBoundaryError:
        return PrivateProviderContext(disposition="unavailable", canonical=None, reasons=("bounds",))
    except _UnavailableContext as exc:
        return PrivateProviderContext(disposition="unavailable", canonical=None, reasons=(exc.reason,))
    except CanonicalizationError:
        return PrivateProviderContext(disposition="unavailable", canonical=None, reasons=("unsupported",))
