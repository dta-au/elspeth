# tests/unit/plugins/llm/test_provider_protocol.py
"""Tests for LLMProvider protocol and DTOs."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from enum import StrEnum
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest

from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.completion_verdict import CompletionCheck
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.generation import LLMClientError, MalformedGenerationError
from elspeth.contracts.malformed_response import MalformedResponseReason, ResponseRefusedReason
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.llm_pricing import provider_cost_from_response
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.transforms.llm.provider import (
    CompletionParser,
    FinishReason,
    FinishReasonFailure,
    LLMAuditParent,
    LLMProvider,
    LLMQueryResult,
    UnrecognizedFinishReason,
    classify_finish_reason_failure,
    parse_finish_reason,
)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"usage":{"reasoning_tokens":0,"cache_read_input_tokens":9}}', TokenUsage(reasoning_tokens=0, cache_read_input_tokens=9)),
        (b'{"usage":{"reasoning_tokens":true,"cache_read_input_tokens":-1}}', TokenUsage()),
        (b'{"usage":null}', TokenUsage()),
        (b"[]", TokenUsage()),
        (b"invalid json", TokenUsage()),
    ],
)
def test_http_usage_observation_retains_only_reported_counters(body: bytes, expected: TokenUsage) -> None:
    parser = CompletionParser()
    parser.observe_error(httpx.Response(400, content=body))
    assert parser.usage == expected


@pytest.mark.parametrize("method,status", [("HEAD", 200), ("POST", 103), ("POST", 204), ("POST", 205), ("POST", 304)])
def test_http_usage_and_price_remain_unknown_without_content(method: str, status: int) -> None:
    parser = CompletionParser()
    response = httpx.Response(status, request=httpx.Request(method, "https://example.com/"))
    assert not parser.observe_error(response)
    assert parser.data is None
    assert parser.usage == TokenUsage.unknown()
    assert provider_cost_from_response(parser.data, pricing_model="test-model") == (None, "not_available")


@pytest.mark.parametrize(
    ("metadata", "expected", "retryable"),
    [
        ("NaN", MalformedResponseReason.INVALID_JSON, True),
        ("1e999", ResponseRefusedReason.JSON_LIMIT, False),
        ("[]", MalformedResponseReason.COMPLETION_ENVELOPE, True),
    ],
)
def test_transport_and_semantics_share_one_rejected_parse(
    metadata: str, expected: MalformedResponseReason | ResponseRefusedReason, retryable: bool
) -> None:
    parser = CompletionParser()
    response = httpx.Response(200, text='{"choices":[],"usage":{"completion_tokens":11},"meta":' + metadata + "}")
    with patch.object(json, "loads", wraps=json.loads) as loads:
        assert parser.transport.classify(response) is expected
        with pytest.raises(LLMClientError) as caught:
            parser.require(response)
        assert caught.value.retryable is retryable
        assert isinstance(caught.value, MalformedGenerationError) is retryable
        assert parser.usage == TokenUsage(completion_tokens=11)
        assert loads.call_count == 1


class _IdentifierEnum(StrEnum):
    VALUE = "identifier-value"


class _FormattingString(str):
    def __str__(self) -> str:
        return "formatted-differently"


def test_llm_audit_parent_accepts_row_and_operation_forms() -> None:
    token = CoordinationToken(run_id="run-1", worker_id="leader-1", leader_epoch=1)
    claim = Mock(spec=TokenWorkItem)
    row = LLMAuditParent.for_row(state_id="state-1", token_id="token-1", member_token=token.membership, work_item=claim)
    operation = LLMAuditParent.for_operation(operation_id="operation-1", coordination_token=token)

    assert row.client_kwargs() == {
        "state_id": "state-1",
        "token_id": "token-1",
        "operation_id": None,
        "coordination_token": None,
        "member_token": token.membership,
        "work_item": claim,
    }
    assert operation.client_kwargs() == {
        "state_id": None,
        "token_id": None,
        "operation_id": "operation-1",
        "coordination_token": token,
        "member_token": None,
        "work_item": None,
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"state_id": "state-1"},
        {"token_id": "token-1"},
        {"operation_id": "operation-1", "state_id": "state-1", "token_id": "token-1"},
        {"operation_id": " "},
    ],
)
def test_llm_audit_parent_rejects_invalid_parentage(kwargs: dict[str, str]) -> None:
    with pytest.raises((TypeError, ValueError)):
        LLMAuditParent(**kwargs)


@pytest.mark.parametrize(
    ("kwargs", "field_name"),
    [
        ({"state_id": 1, "token_id": "token-1"}, "state_id"),
        ({"state_id": "state-1", "token_id": 1}, "token_id"),
        ({"operation_id": 1}, "operation_id"),
    ],
)
def test_llm_audit_parent_rejects_non_string_ids_with_type_error(
    kwargs: dict[str, object],
    field_name: str,
) -> None:
    with pytest.raises(TypeError, match=rf"{field_name} must be a string"):
        LLMAuditParent(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [_IdentifierEnum.VALUE, _FormattingString("identifier-value")])
@pytest.mark.parametrize(
    "kwargs",
    [
        {"state_id": "state-1", "token_id": "token-1"},
        {"operation_id": "operation-1"},
    ],
)
def test_llm_audit_parent_rejects_string_subclasses_before_identity_use(
    value: str,
    kwargs: dict[str, str],
) -> None:
    field_name = "operation_id" if "operation_id" in kwargs else "state_id"
    kwargs[field_name] = value

    with pytest.raises(TypeError, match=rf"{field_name} must be a string"):
        LLMAuditParent(**kwargs)


@pytest.mark.parametrize("finish_reason", [FinishReason.STOP, None])
def test_finish_reason_classifier_accepts_success_forms(finish_reason: FinishReason | None) -> None:
    assert classify_finish_reason_failure(finish_reason) is None


@pytest.mark.parametrize(
    ("finish_reason", "expected"),
    [
        (
            FinishReason.LENGTH,
            FinishReasonFailure(
                reason="response_truncated",
                finish_reason="length",
                error_message="Response truncated (finish_reason=length)",
            ),
        ),
        (
            FinishReason.CONTENT_FILTER,
            FinishReasonFailure(
                reason="content_filtered",
                finish_reason="content_filter",
                error_message="Response blocked by provider content filter",
            ),
        ),
        (
            FinishReason.TOOL_CALLS,
            FinishReasonFailure(
                reason="unexpected_finish_reason",
                finish_reason="tool_calls",
                error_message="Unexpected finish reason",
            ),
        ),
        (
            UnrecognizedFinishReason("safety_filter"),
            FinishReasonFailure(
                reason="unexpected_finish_reason",
                finish_reason="safety_filter",
                error_message="Unexpected finish reason",
            ),
        ),
    ],
)
def test_finish_reason_classifier_returns_provider_neutral_failure(
    finish_reason: FinishReason | UnrecognizedFinishReason,
    expected: FinishReasonFailure,
) -> None:
    assert classify_finish_reason_failure(finish_reason) == expected


class TestLLMQueryResult:
    """Tests for the LLMQueryResult frozen dataclass."""

    def test_is_frozen(self) -> None:
        result = LLMQueryResult(
            content="hello",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
        )
        with pytest.raises(FrozenInstanceError):
            result.content = "modified"  # type: ignore[misc]

    def test_fields(self) -> None:
        usage = TokenUsage.known(10, 5)
        result = LLMQueryResult(
            content="hello",
            usage=usage,
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        assert result.content == "hello"
        assert result.usage is usage
        assert result.model == "gpt-4o"
        assert result.finish_reason == FinishReason.STOP
        # raw_response is NOT on LLMQueryResult
        assert not hasattr(result, "raw_response")

    def test_post_init_rejects_empty_content(self) -> None:
        with pytest.raises(ValueError, match="content must be non-empty"):
            LLMQueryResult(
                content="",
                usage=TokenUsage.unknown(),
                model="gpt-4o",
            )

    def test_post_init_rejects_whitespace_content(self) -> None:
        with pytest.raises(ValueError, match="content must be non-empty"):
            LLMQueryResult(
                content="   ",
                usage=TokenUsage.unknown(),
                model="gpt-4o",
            )

    def test_post_init_rejects_empty_model(self) -> None:
        with pytest.raises(ValueError, match="model must be non-empty"):
            LLMQueryResult(
                content="hello",
                usage=TokenUsage.unknown(),
                model="",
            )

    def test_post_init_rejects_whitespace_model(self) -> None:
        with pytest.raises(ValueError, match="model must be non-empty"):
            LLMQueryResult(
                content="hello",
                usage=TokenUsage.unknown(),
                model="   ",
            )

    def test_finish_reason_defaults_to_none(self) -> None:
        result = LLMQueryResult(
            content="hello",
            usage=TokenUsage.unknown(),
            model="gpt-4o",
        )
        assert result.finish_reason is None

    def test_post_init_rejects_wrong_usage_type(self) -> None:
        """usage must be a TokenUsage instance, not a dict or other type.

        Bug: elspeth-42cb31ce6f. Without runtime validation, a caller
        passing a dict or None for usage succeeds at construction and
        explodes later when the transform accesses .prompt_tokens.
        """
        with pytest.raises(TypeError, match="usage"):
            LLMQueryResult(
                content="hello",
                usage={"prompt_tokens": 10, "completion_tokens": 5},  # type: ignore[arg-type]
                model="gpt-4o",
            )

    def test_post_init_rejects_none_usage(self) -> None:
        """usage=None must be rejected — TokenUsage.unknown() exists for that."""
        with pytest.raises(TypeError, match="usage"):
            LLMQueryResult(
                content="hello",
                usage=None,  # type: ignore[arg-type]
                model="gpt-4o",
            )

    def test_post_init_rejects_wrong_finish_reason_type(self) -> None:
        """finish_reason must be ParsedFinishReason, not a raw string.

        Bug: elspeth-42cb31ce6f. A raw string like "stop" bypasses the
        FinishReason enum and UnrecognizedFinishReason sentinel.
        """
        with pytest.raises(TypeError, match="finish_reason"):
            LLMQueryResult(
                content="hello",
                usage=TokenUsage.unknown(),
                model="gpt-4o",
                finish_reason="stop",  # type: ignore[arg-type]  # deliberate: tests rejection of raw string (must use FinishReason.STOP)
            )


class TestFinishReason:
    """Tests for FinishReason StrEnum."""

    def test_enum_values(self) -> None:
        assert FinishReason.STOP.value == "stop"
        assert FinishReason.LENGTH.value == "length"
        assert FinishReason.CONTENT_FILTER.value == "content_filter"
        assert FinishReason.TOOL_CALLS.value == "tool_calls"

    def test_from_string(self) -> None:
        assert FinishReason("stop") is FinishReason.STOP
        assert FinishReason("length") is FinishReason.LENGTH


class TestParseFinishReason:
    """Tests for parse_finish_reason helper."""

    def test_none_returns_none(self) -> None:
        assert parse_finish_reason(None) is None

    def test_valid_stop(self) -> None:
        assert parse_finish_reason("stop") is FinishReason.STOP

    def test_valid_length(self) -> None:
        assert parse_finish_reason("length") is FinishReason.LENGTH

    def test_valid_content_filter(self) -> None:
        assert parse_finish_reason("content_filter") is FinishReason.CONTENT_FILTER

    def test_valid_tool_calls(self) -> None:
        assert parse_finish_reason("tool_calls") is FinishReason.TOOL_CALLS

    def test_unknown_returns_unrecognized_sentinel(self) -> None:
        result = parse_finish_reason("end_turn")
        assert isinstance(result, UnrecognizedFinishReason)
        assert result.raw == "end_turn"

    def test_empty_string_returns_unrecognized_sentinel(self) -> None:
        result = parse_finish_reason("")
        assert isinstance(result, UnrecognizedFinishReason)
        assert result.raw == ""


class TestLLMProviderProtocol:
    """Tests for the LLMProvider protocol."""

    def test_is_runtime_checkable(self) -> None:
        # Verify @runtime_checkable allows isinstance checks.
        # Without the decorator, isinstance() would raise TypeError.
        assert not isinstance(object(), LLMProvider)

    def test_mock_provider_satisfies_protocol(self) -> None:
        class MockProvider:
            def execute_query(
                self,
                messages: Sequence[ChatMessage],
                *,
                model: str,
                temperature: float | None,
                max_tokens: int | None,
                audit_parent: LLMAuditParent,
                response_format: dict[str, Any] | None = None,
                completion_check: CompletionCheck | None = None,
                timing: CallTiming | None = None,
            ) -> LLMQueryResult:
                return LLMQueryResult(
                    content="test",
                    usage=TokenUsage.unknown(),
                    model=model,
                )

            def runtime_preflight(
                self, *, operation_id: str, model: str, temperature: float | None, coordination_token: CoordinationToken
            ) -> None:
                del operation_id, model

            def close(self) -> None:
                pass

        provider = MockProvider()
        assert isinstance(provider, LLMProvider)
