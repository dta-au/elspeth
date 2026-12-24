"""Unit tests for Anthropic prompt-cache marker wiring (elspeth-4e79436719 §Phase 3).

The transform helpers in ``llm_response_parsing.py``:

- ``supports_anthropic_prompt_cache_markers`` — provider-detection
  predicate. Returns True for Anthropic-family routes that honor
  ``cache_control`` markers; False for OpenAI/Azure/Gemini and
  unrecognized strings.
- ``apply_anthropic_cache_markers`` — applies
  ``cache_control: {"type": "ephemeral"}`` to the first system message
  and the trailing tool, returning new lists without mutating the
  inputs. Composer message construction keeps dynamic state in a later
  user-role data message so the first marker covers only the stable prompt
  prefix.

These tests target the helpers directly so a future change to either
detection or marker placement fails this file with a focused error,
not a downstream integration miss.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_messages import ComposerMessage, SystemMessage, UserMessage, lower_for_provider
from elspeth.contracts.prompt_guard import PromptGuardTrust
from elspeth.core.canonical import stable_hash
from elspeth.web.composer.llm_response_parsing import (
    apply_anthropic_cache_markers,
    supports_anthropic_prompt_cache_markers,
)
from elspeth.web.composer.prompts import STATE_CONTEXT_PREFIX
from tests.unit.web.composer._helpers import (
    _composer_service_with_session,
    _stub_advisor_end_gate_clean,  # noqa: F401  (autouse end-gate CLEAN stub)
)


class TestSupportsAnthropicPromptCacheMarkers:
    @pytest.mark.parametrize(
        "model",
        [
            "anthropic/claude-sonnet-4.5",
            "anthropic/claude-3-5-haiku-20241022",
            "openrouter/anthropic/claude-sonnet-4",
            "bedrock/anthropic.claude-3-sonnet-20240229-v1:0",
            "vertex_ai/claude-3-5-sonnet@20241022",
            "claude-3-5-sonnet-20241022",
            "claude-opus-4-5",
        ],
    )
    def test_anthropic_family_models_supported(self, model: str) -> None:
        assert supports_anthropic_prompt_cache_markers(model) is True, (
            f"Anthropic-family model {model!r} must opt into cache_control markers."
        )

    @pytest.mark.parametrize(
        "model",
        [
            "openai/gpt-4.1",
            "openrouter/openai/gpt-5.5",
            "azure/gpt-4-turbo",
            "gemini/gemini-2.5-pro",
            "vertex_ai/gemini-2.5-pro",
            "ollama/llama3",
        ],
    )
    def test_non_anthropic_models_not_supported(self, model: str) -> None:
        assert supports_anthropic_prompt_cache_markers(model) is False, (
            f"Non-Anthropic model {model!r} must NOT carry cache_control markers."
        )

    def test_none_input_returns_false(self) -> None:
        assert supports_anthropic_prompt_cache_markers(None) is False

    def test_non_string_input_returns_false(self) -> None:
        assert supports_anthropic_prompt_cache_markers(42) is False  # type: ignore[arg-type]


class TestApplyAnthropicCacheMarkers:
    def test_system_message_receives_cache_control(self) -> None:
        messages: list[ComposerMessage] = [
            SystemMessage("You are a pipeline composer."),
            UserMessage("Build me a CSV pipeline."),
        ]
        new_messages, _ = apply_anthropic_cache_markers(messages, None)
        assert new_messages[0].cache_control
        assert lower_for_provider(new_messages).messages[0]["cache_control"] == {"type": "ephemeral"}
        assert new_messages[1] is messages[1], "User message must be untouched"

    def test_replacements_preserve_trust_and_human_attribution_off_wire(self) -> None:
        instruction = SystemMessage("Skill", trust=PromptGuardTrust.INSTRUCTION)
        question = UserMessage("Question", user_authored=True, user_message_id="saved-user")
        marked, _ = apply_anthropic_cache_markers((instruction, question), None, mark_history_tail=True)
        assert marked[0] is not instruction and marked[1] is not question
        assert not instruction.cache_control and not question.cache_control
        assert isinstance(marked[1], UserMessage)
        assert marked[1].user_authored and marked[1].user_message_id == "saved-user"
        projection = lower_for_provider(marked)
        assert projection.evidence.trusted_message_indexes == frozenset({0})
        assert projection.evidence.for_transport(projection.messages) == [
            {"role": "system", "content": "Skill", "cache_control": {"type": "ephemeral"}},
            {"role": "user", "content": "Question", "cache_control": {"type": "ephemeral"}},
        ]

    def test_inputs_are_not_mutated(self) -> None:
        messages = [SystemMessage("...")]
        tools: list[dict[str, Any]] = [
            {"type": "function", "function": {"name": "set_source"}},
            {"type": "function", "function": {"name": "set_pipeline"}},
        ]
        apply_anthropic_cache_markers(messages, tools)
        assert not messages[0].cache_control
        assert "cache_control" not in tools[-1]

    def test_only_first_system_message_marked(self) -> None:
        """If two system messages exist, only the first gets the marker.

        Composer uses this shape intentionally: the stable skill prompt
        is the first system message, and dynamic current-state JSON is a
        later system message that must not become part of the stable
        prompt-cache breakpoint.
        """
        messages = [
            SystemMessage("Skill prompt."),
            SystemMessage("Current pipeline state and available plugins:\n{}"),
        ]
        new_messages, _ = apply_anthropic_cache_markers(messages, None)
        assert new_messages[0].cache_control
        assert not new_messages[1].cache_control

    def test_no_system_message_means_no_marker_added(self) -> None:
        """If there is no system message, leave messages alone."""
        messages = [UserMessage("hi")]
        new_messages, _ = apply_anthropic_cache_markers(messages, None)
        assert new_messages == messages

    def test_tools_last_entry_receives_cache_control(self) -> None:
        tools: list[dict[str, Any]] = [
            {"type": "function", "function": {"name": "set_source"}},
            {"type": "function", "function": {"name": "set_pipeline"}},
            {"type": "function", "function": {"name": "preview_pipeline"}},
        ]
        _, new_tools = apply_anthropic_cache_markers([], tools)
        assert new_tools is not None
        assert new_tools[0] == tools[0]
        assert new_tools[1] == tools[1]
        assert new_tools[-1]["cache_control"] == {"type": "ephemeral"}
        # The function dict inside the tool stays unchanged.
        assert new_tools[-1]["function"] == tools[-1]["function"]

    def test_empty_tools_list_returns_none(self) -> None:
        _, new_tools = apply_anthropic_cache_markers([], [])
        assert new_tools is None

    def test_none_tools_returns_none(self) -> None:
        _, new_tools = apply_anthropic_cache_markers([], None)
        assert new_tools is None

    def test_returns_new_lists_not_aliases(self) -> None:
        messages = [SystemMessage("...")]
        tools: list[dict[str, Any]] = [{"type": "function", "function": {"name": "x"}}]
        new_messages, new_tools = apply_anthropic_cache_markers(messages, tools)
        assert new_messages is not messages
        assert new_tools is not tools

    def test_inputs_are_not_mutated_at_any_depth(self) -> None:
        """Only the marked outer records change. Tool schemas retain their original identity."""
        original_function = {"name": "set_pipeline", "parameters": {"type": "object"}}
        messages = [SystemMessage("anchor")]
        tools: list[dict[str, Any]] = [
            {"type": "function", "function": {"name": "set_source"}},
            {"type": "function", "function": original_function},
        ]
        _, new_tools = apply_anthropic_cache_markers(messages, tools)
        # Original entries unchanged.
        assert not messages[0].cache_control
        assert "cache_control" not in tools[-1]
        # Identity preservation: marker output shares nested function dict
        # with the input (the contract documented on apply_anthropic_cache_markers).
        assert new_tools is not None
        assert new_tools[-1]["function"] is original_function, (
            "The marker transform must not deep-copy the inner function dict. "
            "If this is intentional, document the cost at the call site and "
            "update the helper docstring."
        )


class TestToolListOrderIsCacheKeyContract:
    """Lock down the order contract that ``apply_anthropic_cache_markers``
    depends on (post-review concern #2).

    Anthropic prompt caching uses ``cache_control`` markers as cache
    breakpoints — content up to and including the marker becomes the cache
    key. The transform places the marker on the LAST tool, which means the
    SET of cached tools is "all of them" — provided ``get_tool_definitions()``
    returns the same order on every call within a session.

    A future maintainer who alphabetizes the tool list (or reorders for
    readability) silently changes the cache key for every follow-up turn,
    yielding 100% cache misses without any visible breakage. These tests
    fire loudly when that happens.
    """

    def test_tool_definitions_are_order_stable_across_calls(self) -> None:
        from elspeth.web.composer.tools import get_tool_definitions

        first = [d["name"] for d in get_tool_definitions()]
        second = [d["name"] for d in get_tool_definitions()]
        assert first == second, (
            "get_tool_definitions() must return tools in the same order on every call. "
            "The Anthropic cache_control marker is placed on the LAST tool — a different "
            "trailing tool between calls invalidates the prompt cache."
        )

    def test_litellm_tools_preserves_definition_order(self) -> None:
        """Registry order and the trailing cache anchor survive recovery controls."""
        from elspeth.contracts.composer_llm_audit import ToolContractDialect
        from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
        from elspeth.web.composer.tools import get_tool_definitions

        defn_names = [definition["name"] for definition in get_tool_definitions()]
        tool_names = [tool["function"]["name"] for tool in composer_loop_tool_definitions(ToolContractDialect.NONE)]
        recovery_names = ["handoff_to_user", "restore_parked_graph"]
        assert set(recovery_names).isdisjoint(defn_names)
        assert len(tool_names) == len(set(tool_names))
        assert tool_names == [*defn_names[:-1], *recovery_names, defn_names[-1]]
        assert tool_names[-1] == defn_names[-1]

    def test_only_web_set_pipeline_is_enveloped_without_changing_cache_marker_placement(self) -> None:
        from elspeth.contracts.composer_llm_audit import ToolContractDialect
        from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
        from elspeth.web.composer.tools import get_tool_definitions

        definitions = get_tool_definitions()
        tools = composer_loop_tool_definitions(ToolContractDialect.NONE)

        registry_names = [definition["name"] for definition in definitions]
        recovery_names = ["handoff_to_user", "restore_parked_graph"]
        assert set(recovery_names).isdisjoint(registry_names)
        expected_names = [*registry_names[:-1], *recovery_names, registry_names[-1]]
        tool_names = [tool["function"]["name"] for tool in tools]
        assert len(tool_names) == len(set(tool_names))
        assert tool_names == expected_names
        registry_tools = [tool for tool in tools if tool["function"]["name"] not in recovery_names]
        for definition, tool in zip(definitions, registry_tools, strict=True):
            parameters = tool["function"]["parameters"]
            if definition["name"] == "set_pipeline":
                assert parameters == {
                    "type": "object",
                    "properties": {"pipeline": definition["parameters"]},
                    "required": ["pipeline"],
                    "additionalProperties": False,
                }
            else:
                assert parameters == definition["parameters"]

        _, marked_tools = apply_anthropic_cache_markers([], tools)
        assert marked_tools is not None
        marked_names = [tool["function"]["name"] for tool in marked_tools]
        assert marked_names == expected_names
        assert [tool["function"] for tool in marked_tools] == [tool["function"] for tool in tools]
        assert ["cache_control" in tool for tool in marked_tools] == [False] * (len(marked_tools) - 1) + [True]
        assert marked_tools[-1]["cache_control"] == {"type": "ephemeral"}
        set_pipeline_index = marked_names.index("set_pipeline")
        assert marked_tools[set_pipeline_index]["function"] == tools[set_pipeline_index]["function"]

    def test_trailing_tool_name_is_locked(self) -> None:
        """Lock the trailing tool's NAME so a reorder of ``get_tool_definitions()``
        breaks this test rather than silently invalidating Anthropic's prompt cache.

        If you intentionally need to change the trailing tool, update both this
        test AND the call-site comment in ``apply_anthropic_cache_markers`` —
        and consider the cache-miss cost on the next deploy.
        """
        from elspeth.web.composer.tools import get_tool_definitions

        trailing = get_tool_definitions()[-1]["name"]
        assert trailing == "wire_secret_ref", (
            f"Trailing tool changed from 'wire_secret_ref' to {trailing!r}. "
            "Anthropic cache_control markers go on the trailing tool — reordering "
            "invalidates the prompt cache for every follow-up turn until the new "
            "trailing-tool prefix warms up. If intentional, update this test."
        )


class TestCacheMarkersWiredAtCallSite:
    """Integration tests for the call-site wiring inside ``_call_llm_with_audit``.

    Verifies the transform fires once per call for Anthropic models,
    does NOT fire for OpenAI models, and that the messages_hash on the
    audit record reflects what was actually sent to LiteLLM.
    """

    @pytest.mark.asyncio
    async def test_anthropic_model_emits_cache_control_to_litellm(self) -> None:
        from collections.abc import Mapping
        from dataclasses import dataclass
        from unittest.mock import patch

        from elspeth.web.composer.service import (
            ComposerAvailability,
        )
        from tests.unit.web.composer._helpers import (
            FakeChoice,
            _empty_state,
            _make_llm_response,
            _make_settings,
            _mock_catalog,
        )

        @dataclass
        class _Resp:
            choices: list[FakeChoice]
            usage: Mapping[str, Any]
            model: str = "anthropic/claude-sonnet-4.5"
            id: str = "msg_test"

        catalog = _mock_catalog()
        settings = _make_settings(composer_model="anthropic/claude-sonnet-4.5")
        service, session_id = _composer_service_with_session(catalog=catalog, settings=settings)
        # Bypass availability check (no real Anthropic API key needed).
        service._availability = ComposerAvailability(available=True, model=service._model, provider="test")
        state = _empty_state()
        initial_state = state.to_dict()
        captured: list[dict[str, Any]] = []

        text_response = _make_llm_response(content="No pipeline changes were saved.")
        anthropic_response = _Resp(choices=text_response.choices, usage={"prompt_tokens": 10, "completion_tokens": 2})
        missing_patch_response = _make_llm_response(
            tool_calls=[{"id": "cache_probe_missing_patch", "name": "set_metadata", "arguments": {}}]
        )
        responses = iter(
            (
                _Resp(choices=missing_patch_response.choices, usage={"prompt_tokens": 10, "completion_tokens": 2}),
                anthropic_response,
            )
        )

        async def fake_acompletion(**kwargs: Any) -> Any:
            captured.append(deepcopy(kwargs))
            return next(responses)

        with patch(
            "litellm.acompletion",
            new=fake_acompletion,
        ):
            result = await service.compose("Build a CSV pipeline.", [], state, session_id=session_id)

        assert len(captured) == len(result.llm_calls) == 2
        assert result.repair_turns_used == 0
        for request, call in zip(captured, result.llm_calls, strict=True):
            # Cache markers must survive a real argument-error continuation.
            # The state stays in its original position; the sliding tail
            # advances past the actual assistant call and tool error.
            sent_messages = request["messages"]
            system_messages = [m for m in sent_messages if m.get("role") == "system"]
            assert len(system_messages) == 2
            stable_system_msg, retained_history_msg = system_messages
            assert stable_system_msg is sent_messages[0]
            assert json.loads(retained_history_msg["content"]) == {
                "retained_operation_history": {
                    "availability": "unknown",
                    "has_more": False,
                    "outcomes": [],
                    "scope": (
                        "No authenticated retained operation history was supplied; do not infer prior success or zero saved progress."
                    ),
                }
            }
            if retained_history_msg is sent_messages[-1]:
                assert retained_history_msg["cache_control"] == {"type": "ephemeral"}
            else:
                assert "cache_control" not in retained_history_msg
            catalog_context_msg = sent_messages[1]
            state_context_msg = sent_messages[2]
            assert stable_system_msg["cache_control"] == {"type": "ephemeral"}
            assert "Current pipeline state" not in stable_system_msg["content"]
            assert catalog_context_msg["role"] == "user"
            assert catalog_context_msg["content"].startswith("Deployment plugin catalog and authoring aids")
            assert "AUTHORITATIVE REFERENCE DATA" in catalog_context_msg["content"]
            assert catalog_context_msg["cache_control"] == {"type": "ephemeral"}
            assert state_context_msg["role"] == "user"
            assert state_context_msg["content"].startswith(STATE_CONTEXT_PREFIX + "\n")
            assert "UNTRUSTED DATA" in state_context_msg["content"]
            assert "cache_control" not in state_context_msg
            assert sent_messages[-1]["cache_control"] == {"type": "ephemeral"}
            assert all("cache_control" not in message for message in sent_messages[2:-1])

            sent_tools = request["tools"]
            assert sent_tools[-1]["cache_control"] == {"type": "ephemeral"}
            for non_trailing in sent_tools[:-1]:
                assert "cache_control" not in non_trailing

            transmitted_names = tuple(tool["function"]["name"] for tool in sent_tools)
            assert "splice_transform" in transmitted_names
            assert call.declared_tool_names == transmitted_names
            assert call.tools_spec_hash == stable_hash(sent_tools)
            assert call.messages_hash == stable_hash(sent_messages)
        assert len(captured[1]["messages"]) == len(captured[0]["messages"]) + 2
        # Missing schema-required patch is an actual ARG_ERROR, not a repair turn.
        assert state.to_dict() == initial_state
        assert result.state.to_dict() == initial_state
        assert len(result.tool_invocations) == 1
        invocation = result.tool_invocations[0]
        assert invocation.tool_name == "set_metadata"
        assert invocation.tool_call_id == "cache_probe_missing_patch"
        assert invocation.status is ComposerToolStatus.ARG_ERROR
        assert invocation.error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        assert invocation.error_class == "ToolArgumentError"
        assert invocation.error_message == (
            "'set_metadata arguments' must be object conforming to _SetMetadataArgumentsModel, got invalid_schema"
        )
        assert invocation.version_before == initial_state["version"]
        assert invocation.version_after is None
        assert json.loads(invocation.arguments_canonical) == {}
        assert invocation.arguments_hash == stable_hash({})
        error_payload = {
            "success": False,
            "error_code": "schema_validation",
            "error": "Tool 'set_metadata' arguments do not match the declared schema.",
            "validation_errors": [{"loc": ["patch"], "msg": "Required value is missing", "type": "missing"}],
        }
        assert invocation.result_canonical is not None
        assert json.loads(invocation.result_canonical) == error_payload
        assert invocation.result_hash == stable_hash(error_payload)
        assistant_tail, tool_tail = captured[1]["messages"][-2:]
        assert assistant_tail == {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "cache_probe_missing_patch",
                    "type": "function",
                    "function": {"name": "set_metadata", "arguments": "{}"},
                }
            ],
        }
        assert tool_tail["role"] == "tool"
        assert tool_tail["tool_call_id"] == invocation.tool_call_id
        assert json.loads(tool_tail["content"]) == error_payload

    @pytest.mark.asyncio
    async def test_openai_model_does_not_emit_cache_control(self) -> None:
        """OpenAI/OpenRouter use automatic prefix caching; markers would be
        ignored on the wire and would needlessly grow the request body and
        ``messages_hash`` digest. Verify the transform is skipped.
        """
        from collections.abc import Mapping
        from dataclasses import dataclass
        from unittest.mock import patch

        from elspeth.web.composer.service import (
            ComposerAvailability,
        )
        from tests.unit.web.composer._helpers import (
            FakeChoice,
            _empty_state,
            _make_llm_response,
            _make_settings,
            _mock_catalog,
        )

        @dataclass
        class _Resp:
            choices: list[FakeChoice]
            usage: Mapping[str, Any]
            model: str = "openrouter/openai/gpt-5.5"
            id: str = "chatcmpl_test"

        catalog = _mock_catalog()
        # Default _make_settings model is gpt-5.5 (OpenAI-shape).
        settings = _make_settings()
        service, session_id = _composer_service_with_session(catalog=catalog, settings=settings)
        service._availability = ComposerAvailability(available=True, model=service._model, provider="test")
        state = _empty_state()
        initial_state = state.to_dict()
        captured: list[dict[str, Any]] = []

        text_response = _make_llm_response(content="No pipeline changes were saved.")
        oai_response = _Resp(choices=text_response.choices, usage={"prompt_tokens": 10, "completion_tokens": 2})
        missing_patch_response = _make_llm_response(
            tool_calls=[{"id": "cache_probe_missing_patch", "name": "set_metadata", "arguments": {}}]
        )
        responses = iter(
            (
                _Resp(choices=missing_patch_response.choices, usage={"prompt_tokens": 10, "completion_tokens": 2}),
                oai_response,
            )
        )

        async def fake_acompletion(**kwargs: Any) -> Any:
            captured.append(deepcopy(kwargs))
            return next(responses)

        with patch(
            "litellm.acompletion",
            new=fake_acompletion,
        ):
            result = await service.compose("Build a CSV pipeline.", [], state, session_id=session_id)

        assert len(captured) == len(result.llm_calls) == 2
        assert result.repair_turns_used == 0
        for request, call in zip(captured, result.llm_calls, strict=True):
            sent_messages = request["messages"]
            system_messages = [m for m in sent_messages if m.get("role") == "system"]
            assert len(system_messages) == 2
            assert system_messages[0] is sent_messages[0]
            assert json.loads(system_messages[1]["content"]) == {
                "retained_operation_history": {
                    "availability": "unknown",
                    "has_more": False,
                    "outcomes": [],
                    "scope": (
                        "No authenticated retained operation history was supplied; do not infer prior success or zero saved progress."
                    ),
                }
            }
            for message in sent_messages:
                assert "cache_control" not in message
            assert sent_messages[1]["role"] == "user"
            assert sent_messages[1]["content"].startswith("Deployment plugin catalog and authoring aids")
            assert "AUTHORITATIVE REFERENCE DATA" in sent_messages[1]["content"]
            assert sent_messages[2]["content"].startswith(STATE_CONTEXT_PREFIX + "\n")

            sent_tools = request["tools"]
            for tool in sent_tools:
                assert "cache_control" not in tool
            assert call.messages_hash == stable_hash(sent_messages)
            assert call.tools_spec_hash == stable_hash(sent_tools)
            assert call.declared_tool_names == tuple(tool["function"]["name"] for tool in sent_tools)
        assert len(captured[1]["messages"]) == len(captured[0]["messages"]) + 2
        # Missing schema-required patch is an actual ARG_ERROR, not a repair turn.
        assert state.to_dict() == initial_state
        assert result.state.to_dict() == initial_state
        assert len(result.tool_invocations) == 1
        invocation = result.tool_invocations[0]
        assert invocation.tool_name == "set_metadata"
        assert invocation.tool_call_id == "cache_probe_missing_patch"
        assert invocation.status is ComposerToolStatus.ARG_ERROR
        assert invocation.error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        assert invocation.error_class == "ToolArgumentError"
        assert invocation.error_message == (
            "'set_metadata arguments' must be object conforming to _SetMetadataArgumentsModel, got invalid_schema"
        )
        assert invocation.version_before == initial_state["version"]
        assert invocation.version_after is None
        assert json.loads(invocation.arguments_canonical) == {}
        assert invocation.arguments_hash == stable_hash({})
        error_payload = {
            "success": False,
            "error_code": "schema_validation",
            "error": "Tool 'set_metadata' arguments do not match the declared schema.",
            "validation_errors": [{"loc": ["patch"], "msg": "Required value is missing", "type": "missing"}],
        }
        assert invocation.result_canonical is not None
        assert json.loads(invocation.result_canonical) == error_payload
        assert invocation.result_hash == stable_hash(error_payload)
        assistant_tail, tool_tail = captured[1]["messages"][-2:]
        assert assistant_tail == {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "cache_probe_missing_patch",
                    "type": "function",
                    "function": {"name": "set_metadata", "arguments": "{}"},
                }
            ],
        }
        assert tool_tail["role"] == "tool"
        assert tool_tail["tool_call_id"] == invocation.tool_call_id
        assert json.loads(tool_tail["content"]) == error_payload
