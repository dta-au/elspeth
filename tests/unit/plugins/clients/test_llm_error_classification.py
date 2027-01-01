# tests/plugins/clients/test_llm_error_classification.py
"""Tests for LLM client error classification and retry behavior."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from elspeth.contracts import CallStatus
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.generation import EXHAUSTED_CREDIT_CODES
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.plugins.infrastructure.clients.llm import (
    AuditedLLMClient,
    ContentPolicyError,
    ContextLengthError,
    LLMClientError,
    NetworkError,
    RateLimitError,
    ServerError,
    _classify_llm_error,
)
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.mock_audit import mock_audit_authority

_RETRYABLE_CLASSES = {"rate_limit", "server", "network"}


class _CreateCompletionFake:
    def __init__(self) -> None:
        self.side_effect: BaseException | None = None
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> object:
        self.calls.append(kwargs)
        if self.side_effect is not None:
            raise self.side_effect
        return SimpleNamespace(choices=[])


class _OpenAIClientFake:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=_CreateCompletionFake()))


class TestErrorClassification:
    """Test error classification logic."""

    def test_rate_limit_errors_are_retryable(self) -> None:
        """Rate limit errors (429) should be classified as retryable."""
        # Error with explicit 429 code
        error_429 = Exception("Error 429: Rate limit exceeded")
        assert (_classify_llm_error(error_429) in _RETRYABLE_CLASSES) is True

        # Error with "rate" in message
        error_rate = Exception("Rate limit has been exceeded")
        assert (_classify_llm_error(error_rate) in _RETRYABLE_CLASSES) is True

    def test_non_rate_substrings_do_not_trigger_rate_limit_retry(self) -> None:
        """Words containing 'rate' (e.g., enumerate) should not be retryable."""
        non_rate_errors = [
            Exception("400 Bad Request: enumerate at least one item"),
            Exception("Configuration error: inaccurate model id"),
        ]

        for error in non_rate_errors:
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is False, f"Failed for: {error}"

    def test_server_errors_are_retryable(self) -> None:
        """Server errors (5xx) should be classified as retryable."""
        server_errors = [
            Exception("500 Internal Server Error"),
            Exception("502 Bad Gateway"),
            Exception("503 Service Unavailable"),
            Exception("504 Gateway Timeout"),
            Exception("529 Model Overloaded"),  # Azure-specific
        ]

        for error in server_errors:
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is True, f"Failed for: {error}"

    def test_network_errors_are_retryable(self) -> None:
        """Network/connection errors should be classified as retryable."""
        network_errors = [
            Exception("Connection timeout"),
            Exception("Request timed out"),
            Exception("Connection refused by server"),
            Exception("Connection reset by peer"),
            Exception("Connection aborted"),
            Exception("Network unreachable"),
            Exception("Host unreachable"),
            Exception("DNS resolution failed"),
            Exception("getaddrinfo failed"),
        ]

        for error in network_errors:
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is True, f"Failed for: {error}"

    def test_client_errors_are_not_retryable(self) -> None:
        """Client errors (4xx except 429) should not be retryable."""
        client_errors = [
            Exception("400 Bad Request"),
            Exception("401 Unauthorized"),
            Exception("403 Forbidden"),
            Exception("404 Not Found"),
            Exception("422 Unprocessable Entity"),
        ]

        for error in client_errors:
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is False, f"Failed for: {error}"

    def test_content_policy_errors_are_not_retryable(self) -> None:
        """Content policy violations should not be retryable."""
        policy_errors = [
            Exception("Your request was rejected by our safety system"),
            Exception("Content policy violation detected"),
            Exception("content_policy_violation"),
        ]

        for error in policy_errors:
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is False, f"Failed for: {error}"

    def test_context_length_errors_are_not_retryable(self) -> None:
        """Context length exceeded errors should not be retryable."""
        context_errors = [
            Exception("This model's maximum context length is 8192 tokens"),
            Exception("context_length_exceeded"),
            Exception("Maximum context length exceeded"),
            # Anthropic via OpenRouter wording — was previously misclassified as
            # generic "client" (so audit reason became llm_call_failed instead
            # of context_length_exceeded).
            Exception("prompt is too long: 202814 tokens > 200000 maximum"),
        ]

        for error in context_errors:
            assert _classify_llm_error(error) == "context_length", f"Failed for: {error}"
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is False, f"Failed for: {error}"

    def test_unknown_errors_are_not_retryable(self) -> None:
        """Unknown errors should default to non-retryable (conservative)."""
        unknown_errors = [
            Exception("Something went wrong"),
            Exception("Unexpected error occurred"),
            Exception("No clue what happened"),
        ]

        for error in unknown_errors:
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is False, f"Failed for: {error}"


class TestLLMClientExceptionTypes:
    """Test that correct exception types are raised."""

    @pytest.fixture
    def mock_execution(self) -> Mock:
        """Create a mock ExecutionRepository."""
        execution = Mock(spec=ExecutionRepository)
        execution.begin_call.side_effect = partial(begin_recording, execution)
        return execution

    @pytest.fixture
    def mock_openai_client(self) -> _OpenAIClientFake:
        """Create a fake OpenAI client."""
        return _OpenAIClientFake()

    def test_rate_limit_raises_rate_limit_error(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Rate limit error (429) should raise RateLimitError."""
        # Configure mock to raise rate limit error
        mock_openai_client.chat.completions.create.side_effect = Exception("429 Rate limit exceeded")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(RateLimitError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        assert exc_info.value.retryable is True
        assert str(exc_info.value) == "LLM provider request failed"
        assert "429" in str(exc_info.value.__cause__)

    def test_non_rate_substring_error_raises_non_retryable_llm_client_error(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Non-rate errors containing 'rate' substrings should not raise RateLimitError."""
        mock_openai_client.chat.completions.create.side_effect = Exception("400 Bad Request: enumerate at least one item")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(LLMClientError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        assert type(exc_info.value) is LLMClientError
        assert exc_info.value.retryable is False
        assert str(exc_info.value) == "LLM provider request failed"
        assert "enumerate" in str(exc_info.value.__cause__)

        mock_execution.record_call.assert_called_once()
        call_args = mock_execution.record_call.call_args
        assert call_args.kwargs["status"] == CallStatus.ERROR
        assert call_args.kwargs["error"].retryable is False

    def test_server_error_raises_server_error(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Server error (503) should raise ServerError."""
        mock_openai_client.chat.completions.create.side_effect = Exception("503 Service Unavailable")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(ServerError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        assert exc_info.value.retryable is True
        assert str(exc_info.value) == "LLM provider request failed"
        assert "503" in str(exc_info.value.__cause__)

    def test_network_error_raises_network_error(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Network timeout should raise NetworkError."""
        mock_openai_client.chat.completions.create.side_effect = Exception("Connection timeout")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(NetworkError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        assert exc_info.value.retryable is True
        assert str(exc_info.value) == "LLM provider request failed"
        assert "timeout" in str(exc_info.value.__cause__).lower()

    def test_content_policy_raises_content_policy_error(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Content policy violation should raise ContentPolicyError."""
        mock_openai_client.chat.completions.create.side_effect = Exception("Your request was rejected by our safety system")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(ContentPolicyError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        assert exc_info.value.retryable is False
        assert str(exc_info.value) == "LLM provider request failed"
        assert "safety system" in str(exc_info.value.__cause__).lower()

    def test_context_length_raises_context_length_error(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Context length exceeded should raise ContextLengthError."""
        mock_openai_client.chat.completions.create.side_effect = Exception("This model's maximum context length is 8192 tokens")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(ContextLengthError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        assert exc_info.value.retryable is False
        assert str(exc_info.value) == "LLM provider request failed"
        assert "context length" in str(exc_info.value.__cause__).lower()

    def test_client_error_raises_llm_client_error_non_retryable(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Client error (401) should raise non-retryable LLMClientError."""
        mock_openai_client.chat.completions.create.side_effect = Exception("401 Unauthorized: Invalid API key")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(LLMClientError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        assert exc_info.value.retryable is False
        assert str(exc_info.value) == "LLM provider request failed"
        assert "401" in str(exc_info.value.__cause__)

    @pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
    def test_configured_address_response_is_a_non_retryable_row_error(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
        status_code: int,
    ) -> None:
        response = httpx.Response(status_code, request=httpx.Request("POST", "https://configured.example/v1"))
        mock_openai_client.chat.completions.create.side_effect = httpx.HTTPStatusError(
            "external text", request=response.request, response=response
        )
        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(LLMClientError) as caught:
            client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="test")])

        assert caught.value.retryable is False
        assert str(caught.value) == (
            "The service answered with a redirect, and ELSPETH does not follow it. Put the service's final address in the settings."
        )

    def test_audit_trail_records_retryable_flag(
        self,
        mock_execution: Mock,
        mock_openai_client: _OpenAIClientFake,
    ) -> None:
        """Audit trail should record correct retryable flag."""
        # Test retryable error
        mock_openai_client.chat.completions.create.side_effect = Exception("503 Service Unavailable")

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=mock_openai_client,
        )

        with pytest.raises(ServerError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        # Verify recorder was called with retryable=True
        mock_execution.record_call.assert_called_once()
        call_args = mock_execution.record_call.call_args
        assert call_args.kwargs["status"] == CallStatus.ERROR
        assert call_args.kwargs["error"].retryable is True

        # Reset and test non-retryable error
        mock_execution.reset_mock()
        mock_openai_client.chat.completions.create.side_effect = Exception("401 Unauthorized")

        with pytest.raises(LLMClientError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="test")],
            )

        # Verify recorder was called with retryable=False
        mock_execution.record_call.assert_called_once()
        call_args = mock_execution.record_call.call_args
        assert call_args.kwargs["status"] == CallStatus.ERROR
        assert call_args.kwargs["error"].retryable is False


class TestAzureSpecificCodes:
    """Test Azure-specific error codes."""

    @pytest.mark.parametrize(
        "status_code,message,expected",
        [
            (429, "Capacity unavailable", "rate_limit"),
            (401, "Credential rejected; reference 503", "key_refused"),
            (402, "Account reference 429", "no_credit"),
            (400, "content_filter", "content_policy"),
        ],
    )
    def test_azure_status_and_filter_codes(self, status_code: int, message: str, expected: str) -> None:
        assert _classify_llm_error(_StatusCodeError(message, status_code)) == expected

    @pytest.mark.parametrize(
        ("status", "code", "expected"),
        [
            *((429, code, "no_credit") for code in sorted(EXHAUSTED_CREDIT_CODES)),
            (429, "rate_limit_exceeded", "rate_limit"),
            (429, "slow_down", "rate_limit"),
            (429, None, "rate_limit"),
            (403, "credit_balance_exhausted", "client"),
        ],
    )
    def test_only_a_balance_code_identifies_exhausted_credit(self, status: int, code: str | None, expected: str) -> None:
        error = _StatusCodeError("credit_balance_exhausted", status)
        error.__dict__["code"] = code
        assert _classify_llm_error(error) == expected

    def test_azure_529_model_overloaded_is_retryable(self) -> None:
        """Azure 529 (model overloaded) should be retryable."""
        error = Exception("529: The model is currently overloaded")
        assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is True

    def test_azure_other_5xx_codes_are_retryable(self) -> None:
        """Other 5xx codes used by Azure should be retryable."""
        # Azure may use various 5xx codes for capacity issues
        azure_errors = [
            Exception("500: Internal server error from Azure"),
            Exception("502: Bad gateway from Azure OpenAI"),
            Exception("504: Gateway timeout from Azure"),
        ]

        for error in azure_errors:
            assert (_classify_llm_error(error) in _RETRYABLE_CLASSES) is True, f"Failed for: {error}"


class _StatusCodeError(Exception):
    def __init__(self, message: str, status_code: object) -> None:
        super().__init__(message)
        self.status_code = status_code


class _RaisingStatusCodeError(Exception):
    @property
    def status_code(self) -> int:
        raise AssertionError("status_code property must not be invoked")


class TestBedrockSpecificShapes:
    """Pin LiteLLM's real Bedrock wrapper text and status metadata."""

    def test_bedrock_context_window_wrapper_is_context_length(self) -> None:
        error = Exception("BedrockException: Context Window Error - Input is too long for requested model.")

        assert _classify_llm_error(error) == "context_length"

    def test_bedrock_service_unavailable_hardcoded_503_is_server(self) -> None:
        error = _StatusCodeError("BedrockException - Internal server error", status_code=503)

        assert _classify_llm_error(error) == "server"

    @pytest.mark.parametrize("status_code", [None, True, "503", [], {}])
    def test_non_exact_int_status_metadata_is_not_server(self, status_code: object) -> None:
        error = _StatusCodeError("BedrockException - Internal server error", status_code=status_code)

        assert _classify_llm_error(error) == "unknown"

    def test_status_code_property_is_not_invoked(self) -> None:
        assert _classify_llm_error(_RaisingStatusCodeError("BedrockException - Internal server error")) == "unknown"
