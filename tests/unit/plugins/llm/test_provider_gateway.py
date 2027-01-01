# tests/unit/plugins/llm/test_provider_gateway.py
"""Tests for GatewayLLMProvider — the ELSPETH pipeline provider that talks to
the Phase 1 compatibility gateway (contract major 1).

Uses respx to intercept real HTTP traffic through the genuine
``AuditedHTTPClient`` the provider constructs internally (unlike the
OpenRouter provider tests, which monkeypatch ``_get_http_client`` with a
fake). This exercises the real transport-row recording path so the
two-audit-row assertion is meaningful.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError, RuntimePreflightFailedError
from elspeth.contracts.generation import ModelCheckRefused
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.engine.orchestrator.runtime_preflight import _runtime_preflight_is_retryable
from elspeth.engine.retry import RetryManager
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
from elspeth.plugins.infrastructure.clients.llm import (
    ContentPolicyError,
    ContextLengthError,
    LLMClientError,
    MalformedGenerationError,
    NetworkError,
    RateLimitError,
    ServerError,
)
from elspeth.plugins.transforms.llm.provider import FinishReason, LLMAuditParent, LLMProvider, LLMQueryResult
from elspeth.plugins.transforms.llm.providers.gateway import (
    GatewayLLMProvider,
    _validate_gateway_success_response,
    _validate_readyz_payload,
)
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import make_context
from tests.unit.plugins.llm.test_transform import _make_config, _make_transform_with_mock_provider

_ENDPOINT = "https://gateway.example.com/v1"
_READYZ_ROOT = "https://gateway.example.com"
_CONTRACT_HEADER = "X-ELSPETH-LLM-Gateway-Contract"
_BODY_SENTINEL = "SENTINEL-do-not-leak-92f1a3"


# Mock-only authority: these providers use FakeAuditRecorder, never a database.
_LEADER_TOKEN = CoordinationToken(run_id="run-1", worker_id="leader-1", leader_epoch=1)
_MEMBER_TOKEN = _LEADER_TOKEN.membership
_WORK_ITEM = Mock(spec=TokenWorkItem)


def test_replay_mode_reaches_gateway_completion_and_readyz_transport() -> None:
    session = SimpleNamespace(mode=RunMode.REPLAY)
    api_key = "gateway-replay-key-123456"
    provider = GatewayLLMProvider(
        endpoint=_ENDPOINT,
        api_key=api_key,
        contract_major=1,
        required_capabilities=("usage",),
        recorder=FakeAuditRecorder(),
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        call_mode_session=session,
    )
    with patch("elspeth.plugins.transforms.llm.providers.gateway.AuditedHTTPClient", autospec=True) as transport:
        transport.return_value.get.return_value = _gateway_response(_readyz_body())
        provider._get_http_client(LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN))
        provider._check_readyz(operation_id="op-1", model="standard", coordination_token=_LEADER_TOKEN)
    assert transport.call_args_list[0].kwargs["call_mode_session"] is session
    assert transport.call_args_list[1].kwargs["call_mode_session"] is session
    assert all(call.kwargs["known_sent_values"].replaced_text(api_key) == REDACTED_CREDENTIAL_TEXT for call in transport.call_args_list)


@pytest.mark.parametrize("source_problem", ["missing", "ambiguous"])
def test_verify_semantic_request_preflight_refuses_egress(source_problem: str) -> None:
    class VerifySession:
        mode = RunMode.VERIFY

        def preflight_verify_request(self, **kwargs: Any) -> str:
            assert kwargs["call_type"] is CallType.LLM
            assert kwargs["request_data"]["model"] == "standard"
            raise AuditIntegrityError(f"Source request is {source_problem}")

    recorder = FakeAuditRecorder()
    provider = GatewayLLMProvider(
        endpoint=_ENDPOINT,
        api_key="test-key",
        contract_major=1,
        required_capabilities=("usage",),
        recorder=recorder,
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        call_mode_session=VerifySession(),
    )
    with (
        patch.object(provider, "_get_http_client", side_effect=AssertionError("HTTP must not be constructed")) as transport,
        pytest.raises(AuditIntegrityError, match=source_problem),
    ):
        provider.execute_query(
            [ChatMessage(role="user", content="hello")],
            model="standard",
            temperature=0.0,
            max_tokens=32,
            audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
        )

    transport.assert_not_called()
    assert recorder.operation_calls == []


@dataclass
class FakeAuditRecorder:
    call_indexes: list[int] = field(default_factory=list)
    allocated_state_ids: list[str | None] = field(default_factory=list)
    allocated_operation_ids: list[str] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    operation_calls: list[dict[str, Any]] = field(default_factory=list)

    def allocate_call_index(self, state_id: str | None, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        self.allocated_state_ids.append(state_id)
        return len(self.allocated_state_ids) - 1

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: CoordinationToken) -> int:
        self.allocated_operation_ids.append(operation_id)
        return len(self.allocated_operation_ids) - 1

    begin_call = begin_recording

    def record_call(self, **call: Any) -> SimpleNamespace:
        self.calls.append(call)
        return SimpleNamespace(
            call_id=call.get("call_id") or f"call-{len(self.calls)}",
            request_ref=f"request-{len(self.calls)}",
            response_ref=f"response-{len(self.calls)}",
        )

    def record_operation_call(self, **call: Any) -> SimpleNamespace:
        self.operation_calls.append(call)
        return SimpleNamespace(
            call_id=call.get("call_id") or f"operation-call-{len(self.operation_calls)}",
            request_ref=f"operation-request-{len(self.operation_calls)}",
            response_ref=f"operation-response-{len(self.operation_calls)}",
        )


@dataclass
class FakeTelemetryEmit:
    events: list[Any] = field(default_factory=list)

    def __call__(self, event: Any) -> None:
        self.events.append(event)


@pytest.fixture()
def audit_recorder() -> FakeAuditRecorder:
    return FakeAuditRecorder()


@pytest.fixture()
def telemetry_emit() -> FakeTelemetryEmit:
    return FakeTelemetryEmit()


@pytest.fixture()
def provider(audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit) -> GatewayLLMProvider:
    return GatewayLLMProvider(
        endpoint=_ENDPOINT,
        api_key="test-bearer-token",
        contract_major=1,
        required_capabilities=(),
        timeout_seconds=30.0,
        recorder=audit_recorder,
        run_id="run-1",
        telemetry_emit=telemetry_emit,
    )


def _completion_body(
    *,
    content: str = "Hello",
    model: str = "standard",
    finish_reason: str | None = "stop",
    usage: dict[str, int] | None = None,
    response_format_echo: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "gwcmpl-req-1",
        "object": "chat.completion",
        "created": 1_700_000_000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
    }
    if usage is not None:
        body["usage"] = usage
    if response_format_echo is not None:
        body["_response_format_echo"] = response_format_echo
    return body


def _gateway_response(
    body: dict[str, Any],
    *,
    status_code: int = 200,
    contract_header: str | None = "1",
) -> httpx.Response:
    headers = {"content-type": "application/json"}
    if contract_header is not None:
        headers[_CONTRACT_HEADER] = contract_header
    return httpx.Response(status_code=status_code, json=body, headers=headers)


def test_completion_envelope_requires_a_choice_object() -> None:
    from elspeth.contracts.malformed_response import MalformedResponseError
    from elspeth.plugins.transforms.llm.providers.gateway import _gateway_completion_parser

    response = _gateway_response({"choices": [False]})
    with pytest.raises(MalformedResponseError, match=r"choices\[0\]"):
        _gateway_completion_parser(contract_major=1).transport(response)


def _error_body(code: str, *, message: str = "sanitized", retryable: bool = False, sentinel: bool = False) -> dict[str, Any]:
    error: dict[str, Any] = {
        "message": message if not sentinel else _BODY_SENTINEL,
        "type": "gateway_error",
        "code": code,
        "retryable": retryable,
        "request_id": "req-1",
    }
    return {"error": error}


def _readyz_body(
    *,
    ready: bool = True,
    contract_major: int = 1,
    model_aliases: list[str] | None = None,
    capabilities: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "ready": ready,
        "contract_major": contract_major,
        "adapter": {"name": "reference_v1_invoke", "version": "1.0.0", "adapter_api_major": 1, "fingerprint": "abc123"},
        "capabilities": capabilities if capabilities is not None else ["text", "usage"],
        "model_aliases": model_aliases if model_aliases is not None else ["standard"],
        "mapping_generation": "gen-1",
        "oauth_fixed_lifetime": False,
        "errors": [],
    }


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestExecuteQueryHappyPath:
    @respx.mock
    def test_parses_success_response(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(
                _completion_body(content="Hi there", model="standard", usage={"prompt_tokens": 10, "completion_tokens": 5})
            )
        )
        result = provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_row(
                member_token=_MEMBER_TOKEN,
                work_item=_WORK_ITEM,
                state_id="state-1",
                token_id="tok-1",
            ),
        )

        assert isinstance(result, LLMQueryResult)
        assert result.content == "Hi there"
        assert result.model == "standard"
        assert result.finish_reason is FinishReason.STOP
        assert result.usage.prompt_tokens == 10
        assert result.usage.completion_tokens == 5

    @respx.mock
    def test_success_cleanup_failure_surfaces_and_emits_system_health(
        self,
        provider: GatewayLLMProvider,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))

        with (
            patch.object(AuditedHTTPClient, "close", autospec=True, side_effect=RuntimeError("close failed")),
            pytest.raises(RuntimeError, match="close failed"),
        ):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="token-1"
                ),
            )

        assert any(call["status"] is CallStatus.SUCCESS for call in audit_recorder.calls)
        assert type(telemetry_emit.events[-1]).__name__ == "ResourceCleanupFailed"
        assert provider._http_clients == {}
        assert provider._http_client_refs == {}

    @respx.mock
    def test_mapped_provider_error_remains_primary_when_cleanup_fails(
        self,
        provider: GatewayLLMProvider,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_error_body("upstream_unavailable", sentinel=True), status_code=503)
        )

        with (
            patch.object(AuditedHTTPClient, "close", autospec=True, side_effect=RuntimeError("close failed")),
            pytest.raises(ServerError) as exc_info,
        ):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_operation(coordination_token=_LEADER_TOKEN, operation_id="operation-1"),
            )

        assert _BODY_SENTINEL not in str(exc_info.value)
        assert type(telemetry_emit.events[-1]).__name__ == "ResourceCleanupFailed"
        assert provider._http_clients == {}
        assert provider._http_client_refs == {}

    @respx.mock
    def test_sends_contract_header_and_bearer(self, provider: GatewayLLMProvider) -> None:
        route = respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))
        provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_row(
                member_token=_MEMBER_TOKEN,
                work_item=_WORK_ITEM,
                state_id="state-1",
                token_id="tok-1",
            ),
        )
        sent = route.calls.last.request
        assert sent.headers["authorization"] == "Bearer test-bearer-token"
        assert sent.headers[_CONTRACT_HEADER] == "1"

    @respx.mock
    def test_max_tokens_none_omitted_from_body(self, provider: GatewayLLMProvider) -> None:
        route = respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))
        provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=None,
            audit_parent=LLMAuditParent.for_row(
                member_token=_MEMBER_TOKEN,
                work_item=_WORK_ITEM,
                state_id="state-1",
                token_id="tok-1",
            ),
        )
        sent_body = json.loads(route.calls.last.request.content)
        assert "max_tokens" not in sent_body

    @respx.mock
    @pytest.mark.parametrize(
        "response_format",
        [
            {"type": "json_object"},
            {"type": "json_schema", "json_schema": {"name": "Answer", "schema": {"type": "object"}}},
        ],
    )
    def test_response_format_forwarded_unchanged(self, provider: GatewayLLMProvider, response_format: dict[str, Any]) -> None:
        route = respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))
        provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_row(
                member_token=_MEMBER_TOKEN,
                work_item=_WORK_ITEM,
                state_id="state-1",
                token_id="tok-1",
            ),
            response_format=response_format,
        )
        sent_body = json.loads(route.calls.last.request.content)
        assert sent_body["response_format"] == response_format

    @respx.mock
    def test_exactly_one_http_call_per_execute_query(self, provider: GatewayLLMProvider) -> None:
        """ELSPETH owns all retry policy — the provider must contain no retry loop."""
        route = respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))
        provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_row(
                member_token=_MEMBER_TOKEN,
                work_item=_WORK_ITEM,
                state_id="state-1",
                token_id="tok-1",
            ),
        )
        assert route.call_count == 1


# ---------------------------------------------------------------------------
# Contract header verification
# ---------------------------------------------------------------------------


class TestContractHeader:
    @respx.mock
    def test_missing_contract_header_rejected_for_retry(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(), contract_header=None))
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert isinstance(exc_info.value, MalformedGenerationError)
        assert exc_info.value.retryable

    @respx.mock
    def test_mismatched_contract_header_rejected_for_retry(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(), contract_header="2"))
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert isinstance(exc_info.value, MalformedGenerationError)
        assert exc_info.value.retryable


# ---------------------------------------------------------------------------
# Error-code mapping — every gateway code, mapped by code ONLY
# ---------------------------------------------------------------------------


def _failure_of(provider: GatewayLLMProvider, response: httpx.Response) -> LLMClientError:
    respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=response)
    with pytest.raises(LLMClientError) as found:
        provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="tok-1"),
        )
    return found.value


# What a status says when the gateway itself gave no code: tried again, and service away. 599 stands for a status that nobody knows.
_FINAL, _AWAY, _THIS_REQUEST = (False, False), (True, True), (True, False)
_BY_STATUS = {
    **dict.fromkeys((400, 401, 402, 403, 404, 408, 409, 413, 422, 500, 507, 520, 599), _FINAL),
    **dict.fromkeys((429, 502, 503, 521, 522, 523, 529), _AWAY),
    **dict.fromkeys((504, 524), _THIS_REQUEST),
}
_FOREIGN_BODIES: dict[str, dict[str, Any]] = {
    "page": {"html": "<html><body>private-page-text</body></html>"},
    "empty": {"content": b""},
    "document": {"json": {"message": "private-page-text"}},
    "document-with-a-code": {"json": {"error": {"code": "private-page-text"}}},
}


class TestAnswerInFrontOfTheGateway:
    @respx.mock
    @pytest.mark.parametrize("body", _FOREIGN_BODIES)
    @pytest.mark.parametrize("status", _BY_STATUS)
    def test_the_status_decides_without_a_gateway_code(self, provider: GatewayLLMProvider, status: int, body: str) -> None:
        error = _failure_of(provider, httpx.Response(status, **_FOREIGN_BODIES[body]))
        assert error.retryable is _BY_STATUS[status][0]
        assert "private-page-text" not in str(error)

    @respx.mock
    @pytest.mark.parametrize("body", _FOREIGN_BODIES)
    @pytest.mark.parametrize("status", _BY_STATUS)
    def test_the_status_says_whether_the_gateway_is_away(self, provider: GatewayLLMProvider, status: int, body: str) -> None:
        assert _failure_of(provider, httpx.Response(status, **_FOREIGN_BODIES[body])).service_away is _BY_STATUS[status][1]

    @respx.mock
    @pytest.mark.parametrize("status", [status for status in _BY_STATUS if status != 429])
    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("internal_error", _FINAL),
            ("a_code_of_a_later_gateway", _FINAL),
            ("upstream_unavailable", _AWAY),
            ("oauth_token_unavailable", _AWAY),
            ("upstream_rate_limited", _AWAY),
            ("upstream_timeout", _THIS_REQUEST),
        ],
    )
    def test_the_code_of_the_gateway_decides_unless_the_status_says_busy(
        self, provider: GatewayLLMProvider, status: int, code: str, expected: tuple[bool, bool]
    ) -> None:
        error = _failure_of(provider, _gateway_response(_error_body(code), status_code=status))
        assert (error.retryable, error.service_away) == expected
        assert error.refusal is None

    @respx.mock
    @pytest.mark.parametrize("status", [401, 402, 502, 503, 504, 521])
    @pytest.mark.parametrize(
        "declared", [{"error": {"code": "content_policy_rejected"}}, {"choices": [{"finish_reason": "content_filter"}]}]
    )
    def test_a_declared_stop_in_a_broken_answer_decides_first(
        self, provider: GatewayLLMProvider, status: int, declared: dict[str, Any]
    ) -> None:
        """A readable stop still holds when the body is labelled as HTML."""
        response = httpx.Response(status, content=json.dumps(declared).encode(), headers={"content-type": "text/html"})
        error = _failure_of(provider, response)
        assert not error.retryable and not error.wait_for_service

    @respx.mock
    def test_declared_stop_survives_invalid_json_number_on_503(self, provider: GatewayLLMProvider) -> None:
        """An invalid number elsewhere in the reply cannot turn a refusal into a retry."""
        response = httpx.Response(
            503,
            content=b'{"error":{"code":"content_policy_rejected"},"usage":{"total_tokens":NaN}}',
            headers={"content-type": "application/json", _CONTRACT_HEADER: "1"},
        )
        error = _failure_of(provider, response)
        assert isinstance(error, ContentPolicyError)
        assert (error.retryable, error.service_away) == _FINAL


class TestErrorCodeMapping:
    @respx.mock
    @pytest.mark.parametrize(
        ("code", "expected_exc", "expected_retryable"),
        [
            ("invalid_request", LLMClientError, False),
            ("contract_mismatch", LLMClientError, False),
            ("model_not_allowed", LLMClientError, False),
            ("capability_unsupported", LLMClientError, False),
            ("context_length_exceeded", ContextLengthError, False),
            ("content_policy_rejected", ContentPolicyError, False),
            ("upstream_rate_limited", RateLimitError, True),
            ("upstream_timeout", NetworkError, True),
            ("upstream_unavailable", ServerError, True),
            ("oauth_token_unavailable", ServerError, True),
            ("upstream_unauthorized", LLMClientError, False),
            ("upstream_request_rejected", LLMClientError, False),
            ("upstream_response_invalid", LLMClientError, False),
            ("internal_error", LLMClientError, False),
            # ELSPETH's own bearer was rejected by the gateway's inbound
            # auth layer — named explicitly (not just falling through to
            # the anonymous default branch) so this is diagnosable.
            ("inbound_authentication_failed", LLMClientError, False),
        ],
    )
    def test_maps_each_gateway_code(
        self,
        provider: GatewayLLMProvider,
        code: str,
        expected_exc: type[LLMClientError],
        expected_retryable: bool,
    ) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_error_body(code), status_code=400))
        with pytest.raises(expected_exc) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert exc_info.value.retryable is expected_retryable

    @respx.mock
    def test_maps_on_code_only_ignoring_http_status(self, provider: GatewayLLMProvider) -> None:
        """A rate-limit code delivered with an unrelated HTTP status must
        still classify as RateLimitError — ELSPETH maps on code, not status."""
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_error_body("upstream_rate_limited"), status_code=500)
        )
        with pytest.raises(RateLimitError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    @respx.mock
    def test_unknown_code_is_non_retryable(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_error_body("some_future_code_we_dont_know"), status_code=400)
        )
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert exc_info.value.retryable is False

    @respx.mock
    def test_missing_code_is_non_retryable(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response({"error": {"message": "oops"}}, status_code=400))
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert exc_info.value.retryable is False

    @respx.mock
    def test_malformed_error_body_is_non_retryable(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=httpx.Response(
                status_code=500,
                content=b"not json at all",
                headers={"content-type": "text/plain", _CONTRACT_HEADER: "1"},
            )
        )
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert exc_info.value.retryable is False

    @respx.mock
    def test_error_body_sentinel_never_leaks_into_exception_message(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_error_body("internal_error", sentinel=True), status_code=500)
        )
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert _BODY_SENTINEL not in str(exc_info.value)

    @respx.mock
    def test_sentinel_in_code_field_never_leaks(self, provider: GatewayLLMProvider) -> None:
        """Even if a malicious/buggy gateway places the sentinel in the
        ``code`` field itself, it must never appear in the raised message —
        it simply falls through as an unrecognized code."""
        body = {"error": {"message": "x", "type": "gateway_error", "code": _BODY_SENTINEL, "retryable": False, "request_id": "r"}}
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(body, status_code=400))
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert _BODY_SENTINEL not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Success-path leak guard — CRITICAL fix-round-1 regression coverage.
#
# The error-envelope leak tests above only probe the error path (fix-round-1
# critical finding: the static-constant discipline covered the error path
# but NOT the success-validation path, where three sites interpolated
# agency-controlled body data — top-level JSON keys, finish_reason, and a
# usage dict key — directly into exception messages). These call
# ``_validate_gateway_success_response`` directly, mirroring how the
# reviewer proved the leak, and assert the sentinel appears in NONE of the
# messages raised along that path.
# ---------------------------------------------------------------------------


class TestSuccessPathLeakGuard:
    def test_sentinel_in_top_level_key_never_leaks(self) -> None:
        """A sentinel-named top-level key with no 'choices' must not leak
        via ``list(data.keys())``-style interpolation."""
        body = _completion_body()
        del body["choices"]
        body[_BODY_SENTINEL] = "irrelevant"
        response = _gateway_response(body)
        with pytest.raises(LLMClientError) as exc_info:
            _validate_gateway_success_response(response, usage_required=False)
        assert _BODY_SENTINEL not in str(exc_info.value)

    def test_sentinel_in_finish_reason_never_leaks(self) -> None:
        """A sentinel placed in ``finish_reason`` alongside blank content
        must not leak via an f-string embedding the raw value."""
        body = _completion_body(content="   ", finish_reason=_BODY_SENTINEL)
        response = _gateway_response(body)
        with pytest.raises(LLMClientError) as exc_info:
            _validate_gateway_success_response(response, usage_required=False)
        assert _BODY_SENTINEL not in str(exc_info.value)

    def test_sentinel_in_usage_key_name_never_leaks(self) -> None:
        """A sentinel-named usage key carrying a non-finite float must not
        leak via an f-string embedding the raw key name.

        Built from raw bytes (not the ``json=`` kwarg, which round-trips
        through stdlib ``json.dumps`` and rejects ``Infinity`` outright) —
        mirrors how the provider itself parses it via
        ``reject_nonfinite_constant``.
        """
        body = _completion_body()
        raw = json.dumps(body).encode()
        # Splice a non-finite usage value in as a raw JSON literal — the
        # gateway's own parser (``reject_nonfinite_constant``) accepts the
        # bare token the same way OpenRouter's does.
        raw = raw[:-1] + f', "usage": {{"{_BODY_SENTINEL}": Infinity}}}}'.encode()
        response = httpx.Response(
            status_code=200,
            content=raw,
            headers={"content-type": "application/json", _CONTRACT_HEADER: "1"},
        )
        with pytest.raises(LLMClientError) as exc_info:
            _validate_gateway_success_response(response, usage_required=False)
        assert _BODY_SENTINEL not in str(exc_info.value)

    @respx.mock
    def test_end_to_end_success_path_sentinels_never_leak(self, provider: GatewayLLMProvider) -> None:
        """Same three sentinel placements, driven through the real
        execute_query() HTTP path rather than the validator directly."""
        body = _completion_body(content="   ", finish_reason=_BODY_SENTINEL)
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(body))
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert _BODY_SENTINEL not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Transport-level failures
# ---------------------------------------------------------------------------


class TestTransportErrors:
    @respx.mock
    def test_connect_error_raises_network_error(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(side_effect=httpx.ConnectError("refused"))
        with pytest.raises(NetworkError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    @respx.mock
    def test_timeout_raises_network_error(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(side_effect=httpx.ReadTimeout("timed out"))
        with pytest.raises(NetworkError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )


# ---------------------------------------------------------------------------
# Usage handling — required vs not, never zeros
# ---------------------------------------------------------------------------


class TestUsageHandling:
    @respx.mock
    def test_usage_required_but_absent_is_retryable(self, audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit) -> None:
        provider = GatewayLLMProvider(
            endpoint=_ENDPOINT,
            api_key="test-bearer-token",
            contract_major=1,
            required_capabilities=("usage",),
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
        )
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(usage=None)))
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert isinstance(exc_info.value, MalformedGenerationError)
        assert exc_info.value.retryable

    @respx.mock
    def test_usage_absent_and_not_required_is_unknown_never_zeros(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(usage=None)))
        result = provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_row(
                member_token=_MEMBER_TOKEN,
                work_item=_WORK_ITEM,
                state_id="state-1",
                token_id="tok-1",
            ),
        )
        assert result.usage.prompt_tokens is None
        assert result.usage.completion_tokens is None
        assert result.usage.reported_total is None


# ---------------------------------------------------------------------------
# Blank content
# ---------------------------------------------------------------------------


class TestBlankContent:
    @respx.mock
    def test_blank_content_with_tool_calls_finish_reason_is_retryable(self, provider: GatewayLLMProvider) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_completion_body(content="", finish_reason="tool_calls"))
        )
        with pytest.raises(LLMClientError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert isinstance(exc_info.value, MalformedGenerationError)
        assert exc_info.value.retryable

    @respx.mock
    def test_blank_content_without_a_refusal_is_not_content_policy(self, provider: GatewayLLMProvider) -> None:
        # Missing content alone does not establish a content-policy refusal (#123).
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_completion_body(content="   ", finish_reason="stop"))
        )
        with pytest.raises(MalformedGenerationError, match="without an explicit refusal"):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )


# ---------------------------------------------------------------------------
# model field validation
# ---------------------------------------------------------------------------


class TestModelValidation:
    @respx.mock
    def test_non_string_model_rejected(self, provider: GatewayLLMProvider) -> None:
        body = _completion_body()
        body["model"] = 42
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(body))
        with pytest.raises(LLMClientError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    @respx.mock
    def test_empty_model_rejected(self, provider: GatewayLLMProvider) -> None:
        body = _completion_body()
        body["model"] = ""
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(body))
        with pytest.raises(LLMClientError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )


# ---------------------------------------------------------------------------
# Two audit rows: transport (HTTP) + semantic (LLM)
# ---------------------------------------------------------------------------


class TestAuditRows:
    @respx.mock
    def test_success_records_two_rows(self, provider: GatewayLLMProvider, audit_recorder: FakeAuditRecorder) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))
        provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_row(
                member_token=_MEMBER_TOKEN,
                work_item=_WORK_ITEM,
                state_id="state-1",
                token_id="tok-1",
            ),
        )
        assert len(audit_recorder.calls) == 2
        call_types = [call["call_type"] for call in audit_recorder.calls]
        assert CallType.HTTP in call_types
        assert CallType.LLM in call_types

        llm_call = next(call for call in audit_recorder.calls if call["call_type"] == CallType.LLM)
        assert llm_call["status"] == CallStatus.SUCCESS

    @respx.mock
    def test_operation_parent_keeps_transport_and_logical_calls_together(
        self,
        provider: GatewayLLMProvider,
        audit_recorder: FakeAuditRecorder,
    ) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))

        provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="standard",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_operation(coordination_token=_LEADER_TOKEN, operation_id="operation-1"),
        )

        assert audit_recorder.calls == []
        assert len(audit_recorder.operation_calls) == 2
        assert {call["call_type"] for call in audit_recorder.operation_calls} == {CallType.HTTP, CallType.LLM}
        assert all(call["operation_id"] == "operation-1" for call in audit_recorder.operation_calls)

    @respx.mock
    def test_operation_parent_failure_records_only_operation_errors_and_releases_client(
        self,
        provider: GatewayLLMProvider,
        audit_recorder: FakeAuditRecorder,
    ) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_error_body("upstream_unavailable"), status_code=503)
        )

        with pytest.raises(ServerError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_operation(coordination_token=_LEADER_TOKEN, operation_id="operation-1"),
            )

        assert audit_recorder.calls == []
        assert audit_recorder.allocated_state_ids == []
        assert audit_recorder.allocated_operation_ids == ["operation-1", "operation-1"]
        assert len(audit_recorder.operation_calls) == 2
        assert {call["call_type"] for call in audit_recorder.operation_calls} == {CallType.HTTP, CallType.LLM}
        assert all(call["operation_id"] == "operation-1" for call in audit_recorder.operation_calls)
        assert all(call["status"] == CallStatus.ERROR for call in audit_recorder.operation_calls)
        assert provider._http_clients == {}
        assert provider._http_client_refs == {}

    def test_semantic_row_carries_approved_prompt_artifact_hash(
        self, audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit
    ) -> None:
        provider = GatewayLLMProvider(
            endpoint=_ENDPOINT,
            api_key="test-bearer-token",
            contract_major=1,
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
            approved_prompt_artifact_hash="c" * 64,
        )
        with respx.mock:
            respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body()))
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        llm_call = next(call for call in audit_recorder.calls if call["call_type"] == CallType.LLM)
        assert llm_call["approved_prompt_artifact_hash"] == "c" * 64

    @respx.mock
    def test_error_records_two_rows(self, provider: GatewayLLMProvider, audit_recorder: FakeAuditRecorder) -> None:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_error_body("internal_error"), status_code=500))
        with pytest.raises(LLMClientError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="standard",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )
        assert len(audit_recorder.calls) == 2
        llm_call = next(call for call in audit_recorder.calls if call["call_type"] == CallType.LLM)
        assert llm_call["status"] == CallStatus.ERROR


# ---------------------------------------------------------------------------
# close()
# ---------------------------------------------------------------------------


class TestConstructorValidation:
    """Direct construction re-validates config-shape invariants defensively —
    mirrors the existing endpoint re-validation, extended to contract_major
    (fix-round-1 minor: the constructor checked endpoint but not
    contract_major on the same defensive path)."""

    def test_rejects_unsupported_contract_major(self, audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit) -> None:
        with pytest.raises(ValueError, match="not supported"):
            GatewayLLMProvider(
                endpoint=_ENDPOINT,
                api_key="test-bearer-token",
                contract_major=2,
                recorder=audit_recorder,
                run_id="run-1",
                telemetry_emit=telemetry_emit,
            )


class TestClose:
    def test_close_clears_clients(self, provider: GatewayLLMProvider) -> None:
        provider._get_http_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="tok-1")
        )
        assert len(provider._http_clients) == 1
        provider.close()
        assert len(provider._http_clients) == 0

    def test_satisfies_llm_provider_protocol(self, provider: GatewayLLMProvider) -> None:
        assert isinstance(provider, LLMProvider)


# ---------------------------------------------------------------------------
# runtime_preflight — both halves required
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["success", "unknown", "malformed", "refused"])
@respx.mock
def test_governance_covers_preflight_completion_without_charging_readiness(
    audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit, mode: str
) -> None:
    events: list[str] = []

    def before() -> str:
        events.append("before")
        if mode == "refused":
            raise RuntimeError("quota refused")
        return "attempt-1"

    def after(attempt_id: str, call_id: str) -> None:
        assert attempt_id == "attempt-1"
        assert call_id == attempt_id
        assert audit_recorder.operation_calls[-1]["call_type"] is CallType.LLM
        events.append("after")

    provider = GatewayLLMProvider(
        endpoint=_ENDPOINT,
        api_key="test-key",
        contract_major=1,
        recorder=audit_recorder,
        run_id="run-1",
        telemetry_emit=telemetry_emit,
        llm_call_governance=LLMCallGovernance(before_call=before, after_call=after),
    )
    ready = respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=_readyz_body(), headers={_CONTRACT_HEADER: "1"}))
    body = _completion_body(usage=None if mode == "unknown" else {"prompt_tokens": 10, "completion_tokens": 5})
    if mode == "malformed":
        del body["choices"]
    completion = respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(body))
    if mode == "refused":
        with pytest.raises(RuntimeError, match="quota refused"):
            provider.runtime_preflight(operation_id="op-1", temperature=0.0, model="standard", coordination_token=_LEADER_TOKEN)
    elif mode == "malformed":
        with pytest.raises(LLMClientError):
            provider.runtime_preflight(operation_id="op-1", temperature=0.0, model="standard", coordination_token=_LEADER_TOKEN)
    else:
        provider.runtime_preflight(operation_id="op-1", temperature=0.0, model="standard", coordination_token=_LEADER_TOKEN)
    assert ready.call_count == 1
    assert completion.call_count == (0 if mode == "refused" else 1)
    assert events == (["before"] if mode == "refused" else ["before", "after"])
    llm_calls = [call for call in audit_recorder.operation_calls if call["call_type"] is CallType.LLM]
    assert len(llm_calls) == (0 if mode == "refused" else 1)
    if mode == "unknown":
        assert llm_calls[0]["token_usage"].prompt_tokens is None


class TestRuntimePreflight:
    @respx.mock
    @pytest.mark.parametrize(
        "status, code", [(401, None), (403, None), (401, "inbound_authentication_failed"), (502, "upstream_unauthorized")]
    )
    def test_key_refusal_is_a_startup_diagnosis_and_a_row_wait(
        self, provider: GatewayLLMProvider, audit_recorder: FakeAuditRecorder, status: int, code: str | None
    ) -> None:
        def response() -> httpx.Response:
            return httpx.Response(status) if code is None else _gateway_response(_error_body(code), status_code=status)

        row = _failure_of(provider, response())
        assert type(row) is LLMClientError and str(row) == "Gateway LLM request failed"
        recorded = audit_recorder.calls[-1]["error"]
        assert (recorded.type, recorded.message) == ("LLMClientError", str(row))
        assert recorded.category == ("client" if status == 403 else "key_refused")
        assert not recorded.retryable and row.wait_for_service is (status != 403)
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=_gateway_response(_readyz_body()))
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=response())
        transform, mock = _make_transform_with_mock_provider(
            _make_config(provider="gateway", endpoint=_ENDPOINT, model="standard", api_key="test-key")
        )
        transform.node_id = "transform_score_1"
        transform.step_name = "score"
        transform.key_entry = "MODEL"
        mock.runtime_preflight.side_effect = provider.runtime_preflight
        ctx = make_context(run_id="run-1", coordination_token=_LEADER_TOKEN)
        ctx.operation_id = "op-1"
        with pytest.raises(RuntimePreflightFailedError) as caught:
            transform.runtime_preflight(ctx)
        assert isinstance(caught.value.cause, ModelCheckRefused) is (status != 403)
        if isinstance(caught.value.cause, ModelCheckRefused):
            assert (caught.value.cause.step, caught.value.cause.key_entry) == ("score", "MODEL")
        assert str(caught.value.cause) == ("Gateway LLM request failed" if status == 403 else "The model service refused the key.")

    @respx.mock
    def test_readiness_uses_only_status_even_with_a_completion_code(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=_gateway_response(_error_body("internal_error"), status_code=401))
        with pytest.raises(LLMClientError) as caught:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert caught.value.refusal == "key_refused"

    @respx.mock
    @pytest.mark.parametrize("status", _BY_STATUS)
    def test_readyz_http_failure(self, provider: GatewayLLMProvider, status: int) -> None:
        ready = respx.get(f"{_READYZ_ROOT}/readyz").respond(status)
        with pytest.raises(LLMClientError) as caught:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert ready.call_count == 1
        assert (caught.value.retryable, caught.value.service_away) == _BY_STATUS[status]
        assert caught.value.refusal == {401: "key_refused", 402: "no_credit"}.get(status)
        if status == 403:
            assert str(caught.value) == "Gateway reports not ready"

    @respx.mock
    def test_preflight_succeeds_when_ready_and_completion_works(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=_readyz_body(), headers={_CONTRACT_HEADER: "1"}))
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(content="ok")))
        provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")

    @respx.mock
    def test_preflight_fails_when_readyz_reports_not_ready(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(
            return_value=httpx.Response(503, json=_readyz_body(ready=False), headers={_CONTRACT_HEADER: "1"})
        )
        with pytest.raises(LLMClientError):
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")

    @respx.mock
    def test_preflight_fails_when_contract_major_mismatched(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(
            return_value=httpx.Response(200, json=_readyz_body(contract_major=2), headers={_CONTRACT_HEADER: "1"})
        )
        with pytest.raises(LLMClientError) as caught:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert not caught.value.retryable

    @respx.mock
    def test_preflight_fails_when_model_alias_absent(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(
            return_value=httpx.Response(200, json=_readyz_body(model_aliases=["other-model"]), headers={_CONTRACT_HEADER: "1"})
        )
        with pytest.raises(LLMClientError):
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")

    @respx.mock
    def test_preflight_fails_when_required_capability_missing(
        self, audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit
    ) -> None:
        provider = GatewayLLMProvider(
            endpoint=_ENDPOINT,
            api_key="test-bearer-token",
            contract_major=1,
            required_capabilities=("json_schema",),
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
        )
        respx.get(f"{_READYZ_ROOT}/readyz").mock(
            return_value=httpx.Response(200, json=_readyz_body(capabilities=["text", "usage"]), headers={_CONTRACT_HEADER: "1"})
        )
        with pytest.raises(LLMClientError) as caught:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert not caught.value.retryable

    @respx.mock
    def test_preflight_fails_when_readyz_ok_but_completion_fails(self, provider: GatewayLLMProvider) -> None:
        """A readiness document alone is NOT accepted as health — the
        completion call must also succeed."""
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=_readyz_body(), headers={_CONTRACT_HEADER: "1"}))
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=_gateway_response(_error_body("upstream_unavailable"), status_code=503)
        )
        with pytest.raises(ServerError):
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")

    @respx.mock
    def test_preflight_readyz_transport_error_raises_network_error(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(side_effect=httpx.ConnectError("refused"))
        with pytest.raises(NetworkError):
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")

    @respx.mock
    def test_preflight_smoke_test_request_shape(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=_readyz_body(), headers={_CONTRACT_HEADER: "1"}))
        route = respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(content="ok")))
        provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        sent_body = json.loads(route.calls.last.request.content)
        assert sent_body["model"] == "standard"
        assert sent_body["max_tokens"] == 32

    @respx.mock
    def test_preflight_fails_when_readyz_contract_header_missing(self, provider: GatewayLLMProvider) -> None:
        """readyz echoes the contract header too — verified the same way as
        the completions path (fix-round-1 minor)."""
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=_readyz_body()))
        with pytest.raises(LLMClientError) as exc_info:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert isinstance(exc_info.value, MalformedGenerationError)
        assert exc_info.value.retryable

    @respx.mock
    def test_preflight_fails_when_readyz_contract_header_mismatched(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=_readyz_body(), headers={_CONTRACT_HEADER: "2"}))
        with pytest.raises(LLMClientError) as exc_info:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert isinstance(exc_info.value, MalformedGenerationError)
        assert exc_info.value.retryable

    @respx.mock
    def test_preflight_fails_when_capabilities_key_missing(self, provider: GatewayLLMProvider) -> None:
        """A missing ``capabilities`` key is a malformed document, NOT an
        empty declared set — with no required_capabilities configured, the
        old behavior silently passed. This must fail closed instead
        (fix-round-1 minor)."""
        body = _readyz_body()
        del body["capabilities"]
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=body, headers={_CONTRACT_HEADER: "1"}))
        with pytest.raises(LLMClientError) as exc_info:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert isinstance(exc_info.value, MalformedGenerationError) and exc_info.value.retryable

    @respx.mock
    def test_preflight_fails_when_adapter_block_missing(self, provider: GatewayLLMProvider) -> None:
        """readyz's ``adapter`` identity block must be present and shaped
        right — a document that omits it (but otherwise says ``ready``)
        must not pass (fix-round-1 important finding: adapter identity was
        never checked at all)."""
        body = _readyz_body()
        del body["adapter"]
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=body, headers={_CONTRACT_HEADER: "1"}))
        with pytest.raises(LLMClientError) as exc_info:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert isinstance(exc_info.value, MalformedGenerationError) and exc_info.value.retryable

    @respx.mock
    @pytest.mark.parametrize(
        "malformed_adapter",
        [
            {"name": "", "version": "1.0.0", "adapter_api_major": 1, "fingerprint": "abc"},  # blank name
            {"name": "x", "version": "1.0.0", "adapter_api_major": "1", "fingerprint": "abc"},  # non-int major
            {"name": "x", "version": "1.0.0", "adapter_api_major": True, "fingerprint": "abc"},  # bool, not int
            {"name": "x", "version": "1.0.0", "fingerprint": "abc"},  # missing adapter_api_major
        ],
    )
    def test_preflight_fails_when_adapter_block_malformed(self, provider: GatewayLLMProvider, malformed_adapter: dict[str, Any]) -> None:
        body = _readyz_body()
        body["adapter"] = malformed_adapter
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=body, headers={_CONTRACT_HEADER: "1"}))
        with pytest.raises(LLMClientError) as exc_info:
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert isinstance(exc_info.value, MalformedGenerationError) and exc_info.value.retryable

    @respx.mock
    def test_preflight_captures_adapter_identity_as_forensic_metadata(self, provider: GatewayLLMProvider) -> None:
        respx.get(f"{_READYZ_ROOT}/readyz").mock(return_value=httpx.Response(200, json=_readyz_body(), headers={_CONTRACT_HEADER: "1"}))
        respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(content="ok")))
        provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard")
        assert provider._last_readyz_adapter_identity == {
            "name": "reference_v1_invoke",
            "version": "1.0.0",
            "adapter_api_major": 1,
            "fingerprint": "abc123",
        }


@pytest.mark.parametrize(
    "bad",
    [[], {**_readyz_body(), "ready": 1}, {**_readyz_body(), "contract_major": True}, {**_readyz_body(), "adapter": None}],
    ids=["array", "non-bool-ready", "invalid-contract-shape", "invalid-adapter"],
)
@respx.mock
def test_readiness_document_shape_recovers_through_runtime_retry(
    provider: GatewayLLMProvider, audit_recorder: FakeAuditRecorder, bad: object
) -> None:
    ready = respx.get(f"{_READYZ_ROOT}/readyz").mock(
        side_effect=[
            httpx.Response(200, json=bad, headers={_CONTRACT_HEADER: "1"}),
            httpx.Response(200, json=_readyz_body(), headers={_CONTRACT_HEADER: "1"}),
        ]
    )
    smoke = respx.post(f"{_ENDPOINT}/chat/completions").mock(return_value=_gateway_response(_completion_body(content="ok")))
    manager = RetryManager(RuntimeRetryConfig(max_attempts=2, base_delay=1.0, max_delay=2.0, jitter=0.0, exponential_base=2.0))
    retried: list[BaseException] = []
    manager.execute_with_retry(
        lambda: provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="standard"),
        is_retryable=_runtime_preflight_is_retryable,
        on_retry=lambda index, exc: retried.append(exc),
        check_coordination_latch=None,
    )
    [error] = retried
    assert isinstance(error, MalformedGenerationError) and error.reason == "malformed_response"
    assert ready.call_count == 2 and smoke.call_count == 1
    assert [(call["call_type"], call["status"]) for call in audit_recorder.operation_calls] == [
        (CallType.HTTP, CallStatus.ERROR),
        (CallType.HTTP, CallStatus.SUCCESS),
        (CallType.HTTP, CallStatus.SUCCESS),
        (CallType.LLM, CallStatus.SUCCESS),
    ]


class TestReadyzPayloadBoundary:
    """Direct honesty proof for the ``_validate_readyz_payload`` boundary.

    The preflight tests above drive the same checks through ``runtime_preflight``;
    this one invokes the decorated function on its ``response`` parameter so the
    ``@trust_boundary`` gate can bind a raising assertion to it.
    """

    def test_not_ready_document_raises(self) -> None:
        response = httpx.Response(200, json=_readyz_body(ready=False), headers={_CONTRACT_HEADER: "1"})
        with pytest.raises(LLMClientError) as exc_info:
            _validate_readyz_payload(response, contract_major=1, model="standard", required_capabilities=())
        assert exc_info.value.retryable is False


@pytest.mark.parametrize(
    ("body", "family", "reason"),
    [
        pytest.param([], "MalformedResponseError", "readiness.invalid_document", id="non-object"),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, "ResponseRefusedError", "json.local_limit", id="deep-json"),
        pytest.param({**_readyz_body(), "ready": 1}, "MalformedResponseError", "readiness.invalid_document", id="ready-type"),
        pytest.param(
            {**_readyz_body(), "model_aliases": "standard"}, "MalformedResponseError", "readiness.invalid_document", id="alias-container"
        ),
        pytest.param(_readyz_body(ready=False), "ServiceReportedFailureError", "readiness.not_ready", id="not-ready"),
        pytest.param(_readyz_body(contract_major=2), "ResponseRefusedError", "contract_mismatch", id="contract-mismatch"),
        pytest.param(_readyz_body(model_aliases=[]), "ResponseRefusedError", "model_not_served", id="model"),
        pytest.param(_readyz_body(capabilities=[]), "ResponseRefusedError", "capability_missing", id="capability"),
        pytest.param(_readyz_body(), None, None, id="ready"),
    ],
)
@respx.mock
def test_readiness_audits_adapter_admission(body: object, family: str | None, reason: str | None) -> None:
    import json
    from contextlib import closing

    from tests.fixtures.landscape import make_recorder_with_run

    setup = make_recorder_with_run()
    with closing(setup.db):
        op = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
        provider = GatewayLLMProvider(
            endpoint=_ENDPOINT,
            api_key="test-key",
            contract_major=1,
            required_capabilities=("usage",),
            recorder=setup.factory.plugin_audit_writer(),
            run_id=setup.run_id,
            telemetry_emit=FakeTelemetryEmit(),
        )
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        respx.get(f"{_READYZ_ROOT}/readyz").respond(200, content=content, headers={_CONTRACT_HEADER: "1"})
        if reason is None:
            provider._check_readyz(operation_id=op.operation_id, model="standard", coordination_token=setup.coordination_token)
            assert provider._last_readyz_adapter_identity == _readyz_body()["adapter"]
        else:
            with pytest.raises(LLMClientError) as exc:
                provider._check_readyz(operation_id=op.operation_id, model="standard", coordination_token=setup.coordination_token)
            assert exc.value.retryable is (family == "MalformedResponseError")
            assert isinstance(exc.value, MalformedGenerationError) is (family == "MalformedResponseError")
            assert provider._last_readyz_adapter_identity is None
        [call] = setup.execution.get_operation_calls(op.operation_id)
        assert call.status is (CallStatus.ERROR if reason else CallStatus.SUCCESS)
        if reason:
            assert call.error_json is not None
            assert json.loads(call.error_json) == {"type": family, "reason": reason, "message": reason, "status_code": 200}
