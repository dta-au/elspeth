"""Boundary honesty tests for ``_capture_composer_llm_completion_fields``.

The function is the declared Tier-3 parse boundary for the raw provider
completion object (``@trust_boundary(source_param="response")``): malformed
shapes raise ``_MalformedLLMResponseError`` carrying only already-admitted
provider facts; nothing is coerced or fabricated.
"""

from __future__ import annotations

import json
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

import pytest

from elspeth.contracts.errors import FrameworkBugError
from elspeth.web.composer import llm_response_parsing
from elspeth.web.composer.provider_gateway import (
    _capture_composer_llm_completion_fields,
    _MalformedLLMResponseError,
)
from elspeth.web.composer.provider_thinking import native_thinking_blocks


def test_invalid_captured_reasoning_details_names_its_response_field(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm_response_parsing,
        "_reasoning_metadata_from_message",
        lambda message: {"reasoning_content": None, "reasoning_details": float("nan"), "thinking_blocks": None},
    )

    with pytest.raises(FrameworkBugError, match=r"^LLM reasoning_details contains a non-JSON value$"):
        llm_response_parsing.admit_llm_provider_metadata(None, choice=None, message=None)


def test_malformed_choices_raises_malformed_llm_response_error() -> None:
    response = SimpleNamespace(choices="not-a-sequence")
    with pytest.raises(_MalformedLLMResponseError):
        _capture_composer_llm_completion_fields(response)


def test_missing_choices_raises() -> None:
    with pytest.raises(_MalformedLLMResponseError):
        _capture_composer_llm_completion_fields(SimpleNamespace())


def test_empty_choices_raises() -> None:
    with pytest.raises(_MalformedLLMResponseError):
        _capture_composer_llm_completion_fields(SimpleNamespace(choices=[]))


def test_choice_without_message_raises() -> None:
    response = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")])
    with pytest.raises(_MalformedLLMResponseError):
        _capture_composer_llm_completion_fields(response)


def test_non_string_content_raises() -> None:
    message = SimpleNamespace(content=42, tool_calls=None)
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    with pytest.raises(_MalformedLLMResponseError):
        _capture_composer_llm_completion_fields(response)


def test_non_sequence_tool_calls_raises() -> None:
    message = SimpleNamespace(content=None, tool_calls="bad")
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    with pytest.raises(_MalformedLLMResponseError):
        _capture_composer_llm_completion_fields(response)


def test_well_formed_response_is_admitted() -> None:
    message = SimpleNamespace(content="hello", tool_calls=None)
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    admitted, tool_calls, _metadata = _capture_composer_llm_completion_fields(response)
    assert admitted.content == "hello"
    assert tool_calls == ()


def test_captured_diagnostics_and_native_replay_detach_in_their_own_shapes() -> None:
    detail = {"nested": [1, None, {"selected": True}]}
    block = {"type": "thinking", "thinking": "selected a tool", "signature": "opaque"}
    message = SimpleNamespace(content="hello", tool_calls=None, reasoning_details=[detail], thinking_blocks=[block])
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])

    _, _, metadata = _capture_composer_llm_completion_fields(response)
    detail["nested"].append("changed")
    block["thinking"] = "changed"

    details = metadata.reasoning_details
    assert type(details) is tuple and type(details[0]) is MappingProxyType
    assert details == ({"nested": (1, None, {"selected": True})},)
    assert type(metadata.thinking_blocks) is tuple and type(metadata.thinking_blocks[0]) is MappingProxyType
    assert json.dumps(native_thinking_blocks(metadata.thinking_blocks)) == (
        '[{"type": "thinking", "thinking": "selected a tool", "signature": "opaque"}]'
    )


def test_replaced_metadata_still_detaches_caller_owned_mappings() -> None:
    message = SimpleNamespace(content="hello", tool_calls=None)
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    _, _, metadata = _capture_composer_llm_completion_fields(response)
    diagnostic = {"nested": {"selected": "original"}}
    native = {"type": "thinking", "thinking": "original", "signature": "opaque"}

    replaced = replace(metadata, reasoning_details=diagnostic, thinking_blocks=(MappingProxyType(native),))
    diagnostic["nested"]["selected"] = "changed"
    native["thinking"] = "changed"

    assert type(replaced.reasoning_details) is MappingProxyType
    assert replaced.reasoning_details == {"nested": {"selected": "original"}}
    assert replaced.thinking_blocks == ({"type": "thinking", "thinking": "original", "signature": "opaque"},)
