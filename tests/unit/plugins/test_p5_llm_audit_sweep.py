"""Regression tests for the p5 LLM-audit sweep.

#123 (maintainer ruling 2026-11-14, option a): an empty or whitespace-only
completion is recorded on the LLM call row with its real classification
(content filter / output-token budget / unexplained), never as SUCCESS, for
every provider that records through ``AuditedLLMClient`` (Azure, Bedrock) and
for the HTTP providers (OpenRouter, Gateway). Replay follows the same rule.

#128 + systems sweep F2: no credential-bearing plugin config field shows its
value in ``repr()``/``str()``, and a config validation failure does not carry
the authored input (and so a secret prefix) in its chained ``__cause__``.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import pkgutil
import re
import time
import traceback
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest
from pydantic import BaseModel, SecretStr

import elspeth.plugins
import elspeth.plugins.infrastructure.clients.llm as llm_module
from elspeth.contracts import CallStatus, CallType, NodeType
from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.completion_verdict import read_completion_finish_reason
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError, TransformErrorReason, VerificationMismatchError
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.malformed_response import MalformedResponseError
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.security.web import SSRFRefusalKind
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.infrastructure.base import BaseSink, BaseSource, BaseTransform
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient, ContentPolicyError, LLMClientError
from elspeth.plugins.infrastructure.clients.retrieval.azure_search import AzureSearchProviderConfig
from elspeth.plugins.infrastructure.config_base import PluginConfig
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.run_mode_capabilities import precheck_nonlive_plugin_names_from_raw
from elspeth.plugins.sinks.azure_blob_sink import AzureBlobSinkConfig
from elspeth.plugins.sinks.database_sink import DatabaseSinkConfig
from elspeth.plugins.sinks.dataverse import DataverseSinkConfig
from elspeth.plugins.sources.azure_blob_source import AzureBlobSourceConfig
from elspeth.plugins.sources.dataverse import DataverseSourceConfig
from elspeth.plugins.sources.llm.config import (
    AzureOpenAILLMSourceConfig,
    BedrockLLMSourceConfig,
    GatewayLLMSourceConfig,
    OpenRouterLLMSourceConfig,
)
from elspeth.plugins.transforms.azure.ai_search import AzureAISearchConfig
from elspeth.plugins.transforms.azure.analyze_lro import AnalyzeProjection
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafetyConfig
from elspeth.plugins.transforms.azure.content_understanding import AzureContentUnderstandingConfig
from elspeth.plugins.transforms.azure.document_intelligence import AzureDocumentIntelligenceConfig
from elspeth.plugins.transforms.azure.prompt_shield import AzurePromptShieldConfig
from elspeth.plugins.transforms.blob_fetch import BlobFetchConfig
from elspeth.plugins.transforms.llm.provider import CompletionEnvelope, LLMAuditParent, classify_finish_reason_failure, parse_finish_reason
from elspeth.plugins.transforms.llm.providers.azure import AzureOpenAIConfig
from elspeth.plugins.transforms.llm.providers.bedrock import BedrockConfig
from elspeth.plugins.transforms.llm.providers.gateway import GatewayConfig, _validate_gateway_success_response
from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterConfig, _validate_chat_completion_response
from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig, LangfuseTracingConfig
from elspeth.plugins.transforms.web_scrape import WebScrapeConfig
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run, register_test_node
from tests.fixtures.mock_audit import mock_audit_authority
from tests.unit.plugins.llm.test_provider_azure import _LEADER_TOKEN as _AZURE_LEADER_TOKEN
from tests.unit.plugins.llm.test_provider_azure import FakeAuditRecorder as AzureFakeAuditRecorder
from tests.unit.plugins.llm.test_provider_azure import _make_provider as _make_azure_provider
from tests.unit.plugins.llm.test_provider_bedrock import _LEADER_TOKEN as _BEDROCK_LEADER_TOKEN
from tests.unit.plugins.llm.test_provider_bedrock import MODEL as _BEDROCK_MODEL
from tests.unit.plugins.llm.test_provider_bedrock import FakeAuditRecorder as BedrockFakeAuditRecorder
from tests.unit.plugins.llm.test_provider_bedrock import _provider as _bedrock_provider
from tests.unit.plugins.llm.test_provider_bedrock import _response as _bedrock_response
from tests.unit.plugins.llm.test_provider_gateway import _completion_body, _gateway_response

_BUDGET_TEXT = "output token budget"


def _raised_by(call: Callable[[], object]) -> BaseException | None:
    """Return what ``call`` raised (or None) so every outcome lands on an assertion."""
    try:
        call()
    except Exception as exc:
        return exc
    return None


# ---------------------------------------------------------------------------
# #123: AuditedLLMClient records the classification, not SUCCESS
# ---------------------------------------------------------------------------


@dataclass
class _Message:
    content: object


@dataclass
class _Choice:
    message: object
    finish_reason: str | None


@dataclass
class _Response:
    content: object
    finish_reason: str | None
    refusal: str | None = None
    model: str = "gpt-4o"
    usage: object = None

    @property
    def choices(self) -> list[_Choice]:
        return [_Choice(message=_Message(self.content), finish_reason=self.finish_reason)]

    def model_dump(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.refusal is not None:
            message["refusal"] = self.refusal
        return {"model": self.model, "choices": [{"index": 0, "message": message, "finish_reason": self.finish_reason}]}


@dataclass
class _Recorder:
    calls: list[dict[str, Any]] = field(default_factory=list)
    next_index: int = 0

    def allocate_call_index(self, _state_id: str, **_kwargs: Any) -> int:
        index = self.next_index
        self.next_index += 1
        return index

    def record_call(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(**{**kwargs, "call_id": f"call-{len(self.calls)}"})


def _sdk(response: object) -> SimpleNamespace:
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kwargs: response)))


def _live_client(response: object, recorder: _Recorder, events: list[Any]) -> AuditedLLMClient:
    return AuditedLLMClient(
        **mock_audit_authority(),
        execution=recorder,
        state_id="state-p5",
        run_id="run-p5",
        telemetry_emit=events.append,
        underlying_client=_sdk(response),
    )


def _complete(client: AuditedLLMClient) -> BaseException | None:
    return _raised_by(lambda: client.chat_completion(model="gpt-4o", messages=[ChatMessage(role="user", content="hi")]))


def _error_dict(call: Mapping[str, Any]) -> dict[str, Any]:
    error = call["error"]
    assert error is not None, f"call recorded without an error payload: status={call['status']!r}"
    return error.to_dict()


class TestEmptyCompletionIsRecordedWithItsClassification:
    @pytest.mark.parametrize(
        ("content", "finish_reason", "refusal", "category", "text"),
        [
            pytest.param("", "content_filter", None, "content_policy", "filtered", id="empty-content-filter"),
            pytest.param("   ", "content_filter", None, "content_policy", "filtered", id="whitespace-content-filter"),
            pytest.param(None, "content_filter", None, "content_policy", "filtered", id="null-content-filter"),
            pytest.param("", "stop", "I can't help with that.", "content_policy", "filtered", id="empty-refusal"),
            pytest.param("", "length", None, "client", _BUDGET_TEXT, id="empty-length"),
            pytest.param(" \n", "length", None, "client", _BUDGET_TEXT, id="whitespace-length"),
            pytest.param(None, "length", None, "client", _BUDGET_TEXT, id="null-length"),
            pytest.param("", "stop", None, "response_processing", "without an explicit refusal", id="empty-stop"),
            pytest.param("\t", None, None, "response_processing", "without an explicit refusal", id="whitespace-no-finish-reason"),
            pytest.param(None, "stop", None, "response_processing", "without an explicit refusal", id="null-stop"),
        ],
    )
    def test_call_row_status_and_error_match_the_raised_classification(
        self, content: str | None, finish_reason: str | None, refusal: str | None, category: str, text: str
    ) -> None:
        recorder = _Recorder()
        events: list[Any] = []
        raised = _complete(_live_client(_Response(content, finish_reason, refusal), recorder, events))

        assert isinstance(raised, LLMClientError), f"empty completion returned normally (raised={raised!r})"
        assert raised.category == category
        assert raised.retryable is (category == "response_processing")
        assert text in str(raised)
        assert isinstance(raised, ContentPolicyError) is (category == "content_policy")

        assert len(recorder.calls) == 1
        call = recorder.calls[0]
        assert call["status"] is CallStatus.ERROR, "an empty completion must never be recorded as SUCCESS"
        error = _error_dict(call)
        assert error["category"] == category
        assert error["type"] == type(raised).__name__
        assert error["message"] == str(raised)
        assert error["retryable"] is raised.retryable
        # The provider's response is evidence: it is kept on the ERROR row.
        assert call["response_data"] is not None
        assert call["response_data"].to_dict()["content"].strip() == ""
        assert [event.status for event in events] == [CallStatus.ERROR]

    @pytest.mark.parametrize("content", ["", "  ", None])
    def test_tool_calls_with_empty_content_is_an_unsupported_response(self, content: str | None) -> None:
        recorder = _Recorder()
        raised = _complete(_live_client(_Response(content, "tool_calls"), recorder, []))

        assert isinstance(raised, LLMClientError)
        assert not isinstance(raised, ContentPolicyError)
        assert raised.retryable is True
        assert "tool_calls" in str(raised)
        assert recorder.calls[0]["status"] is CallStatus.ERROR
        error = _error_dict(recorder.calls[0])
        assert error["category"] == "response_processing"
        # The raised type is the type the call row records.
        assert error["type"] == type(raised).__name__ == "MalformedGenerationError"

    def test_non_empty_completion_is_still_success(self) -> None:
        recorder = _Recorder()
        client = _live_client(_Response("an answer", "stop"), recorder, [])
        response = client.chat_completion(model="gpt-4o", messages=[ChatMessage(role="user", content="hi")])

        assert response.content == "an answer"
        assert recorder.calls[0]["status"] is CallStatus.SUCCESS

    def test_shared_empty_completion_errors_are_owned_types(self) -> None:
        assert "EmptyCompletionError" in vars(llm_module)
        assert "FilteredCompletionError" in vars(llm_module)
        assert "classify_empty_completion" in vars(llm_module)
        empty_error = vars(llm_module)["EmptyCompletionError"]
        filtered_error = vars(llm_module)["FilteredCompletionError"]
        assert issubclass(empty_error, LLMClientError)
        assert issubclass(filtered_error, ContentPolicyError)


# ---------------------------------------------------------------------------
# #123: replay follows the live rule
# ---------------------------------------------------------------------------


def _replay_client(evidence: ReplayCallEvidence, recorder: _Recorder, events: list[Any]) -> AuditedLLMClient:
    class _ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            assert kwargs["call_type"] is CallType.LLM
            return evidence

    return AuditedLLMClient(
        **mock_audit_authority(),
        execution=recorder,
        state_id="state-p5",
        run_id="run-p5-replay",
        telemetry_emit=events.append,
        underlying_client=_sdk(AssertionError("replay must not dispatch")),
        call_mode_session=_ReplaySession(),
    )


def _recorded_response(content: str, finish_reason: str) -> dict[str, Any]:
    return {
        "content": content,
        "model": "gpt-4o",
        "usage": {"prompt_tokens": 9, "completion_tokens": 0},
        "raw_response": {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]},
        "pricing_model": "gpt-4o",
        "provider_cost": None,
        "provider_cost_source": "not_available",
    }


@pytest.mark.parametrize(
    ("finish_reason", "reason"),
    [
        pytest.param(None, None, id="absent"),
        pytest.param("stop", None, id="stop"),
        pytest.param("length", "llm.nonempty_length", id="length"),
        pytest.param("content_filter", "llm.nonempty_content_filter", id="content_filter"),
        pytest.param("unlisted-provider-reason", "llm.unexpected_finish_reason", id="unknown"),
    ],
)
def test_nonblank_sdk_completion_is_returned_with_its_audit_verdict(finish_reason: str | None, reason: str | None) -> None:
    recorder = _Recorder()
    events: list[Any] = []
    usage = SimpleNamespace(prompt_tokens=9, completion_tokens=3, total_tokens=12)
    client = _live_client(_Response("sample answer", finish_reason, usage=usage), recorder, events)
    messages = [ChatMessage(role="user", content="hello")]
    response = client.chat_completion(model="gpt-4o", messages=messages)

    [record] = recorder.calls
    expected_status = CallStatus.SUCCESS if reason is None else CallStatus.ERROR
    assert (classify_finish_reason_failure(parse_finish_reason(finish_reason)) is None) is (reason is None)
    assert response.content == "sample answer"
    assert response.usage.completion_tokens == 3
    assert record["status"] is expected_status
    assert [event.status for event in events] == [expected_status]
    response_data = record["response_data"].to_dict()
    assert response_data["pricing_model"] == "gpt-4o"
    assert response_data["raw_response"]["choices"][0]["finish_reason"] == finish_reason
    error_data = None if record["error"] is None else record["error"].to_dict()
    if reason is not None:
        assert error_data is not None and error_data["retryable"] is False
        assert error_data["message"] == reason
        assert error_data["type"] == ("MalformedResponseError" if reason == "llm.unexpected_finish_reason" else "UnusableCompletion")

    replay_recorder = _Recorder()
    evidence = ReplayCallEvidence(
        source_call_id="source-call",
        status=expected_status,
        response_data=response_data,
        error_data=error_data,
        latency_ms=record["latency_ms"],
        limiter_wait_ms=record["limiter_wait_ms"],
        token_usage=record["token_usage"],
    )
    replayed = _replay_client(evidence, replay_recorder, []).chat_completion(model="gpt-4o", messages=messages)
    assert replayed.content == response.content
    assert replayed.usage == response.usage
    [replay_row] = replay_recorder.calls
    assert replay_row["status"] is expected_status
    assert replay_row["latency_ms"] == record["latency_ms"]
    assert replay_row["limiter_wait_ms"] == record["limiter_wait_ms"]
    assert replay_row["source_call_id"] == "source-call"
    assert replay_row["response_data"].to_dict() == response_data


@pytest.mark.parametrize(
    ("finish_reason", "message_extras"),
    [
        ("length", {}),
        ("content_filter", {}),
        ("tool_calls", {}),
        ("unlisted-provider-reason", {}),
        ("stop", {"refusal": "declined"}),
        ("stop", {"tool_calls": [{"id": "unexpected"}]}),
    ],
)
def test_replay_refuses_nonblank_rejection_recorded_as_success(finish_reason: str, message_extras: dict[str, object]) -> None:
    recorder = _Recorder()
    response = _recorded_response("partial", finish_reason)
    response["raw_response"]["choices"][0]["message"].update(message_extras)
    evidence = ReplayCallEvidence(
        source_call_id="source-call",
        status=CallStatus.SUCCESS,
        response_data=response,
        error_data=None,
        latency_ms=1.0,
    )
    with pytest.raises(AuditIntegrityError, match="contradictory usable-response classification"):
        _replay_client(evidence, recorder, []).chat_completion(model="gpt-4o", messages=[ChatMessage(role="user", content="hello")])
    assert recorder.calls == []


@pytest.mark.parametrize(
    "raw_response",
    [
        pytest.param({}, id="missing-choices"),
        pytest.param({"choices": []}, id="empty-choices"),
        pytest.param({"choices": [None]}, id="invalid-first-choice"),
        pytest.param({"choices": [{"finish_reason": "stop"}]}, id="missing-message"),
        pytest.param({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}, id="different-content"),
        pytest.param({"choices": [{"message": {"content": "partial"}}]}, id="missing-finish"),
        pytest.param({"choices": [{"message": {"content": "partial"}, "finish_reason": 3}]}, id="invalid-finish"),
    ],
)
def test_sdk_replay_refuses_unreadable_completion_evidence(raw_response: object) -> None:
    recorder = _Recorder()
    evidence = ReplayCallEvidence(
        source_call_id="source-call",
        status=CallStatus.SUCCESS,
        response_data={**_recorded_response("partial", "stop"), "raw_response": raw_response},
        error_data=None,
        latency_ms=1.0,
    )
    with pytest.raises(AuditIntegrityError, match="unreadable completion evidence"):
        _replay_client(evidence, recorder, []).chat_completion(model="gpt-4o", messages=[ChatMessage(role="user", content="hello")])
    assert recorder.calls == []


def test_sdk_evidence_reader_requires_a_readable_first_choice() -> None:
    with pytest.raises(MalformedResponseError, match="no valid first choice"):
        read_completion_finish_reason({"choices": []}, "partial")


def test_admitted_response_containers_detach_nested_data() -> None:
    message = {"content": "admitted"}
    choice = {"message": message}
    choices = [choice]
    envelope = CompletionEnvelope({"choices": choices}, choice, message)
    pages = [1]
    warnings = ["first"]
    projection = AnalyzeProjection({"pages": pages}, None, 1, 1, warnings)

    message["content"] = "changed"
    choices.clear()
    pages.clear()
    warnings.clear()

    assert envelope.message["content"] == "admitted"
    assert envelope.choice["message"] == {"content": "admitted"}
    assert envelope.data["choices"] == ({"message": {"content": "admitted"}},)
    assert projection.fields["pages"] == (1,)
    assert projection.warnings == ("first",)


@pytest.mark.parametrize("raw_finish", [None, "length"], ids=["missing-choice", "different-finish"])
def test_sdk_live_checks_evidence_before_recording(raw_finish: str | None) -> None:
    response = _Response("partial", "stop")
    snapshot = {} if raw_finish is None else {"choices": [{"message": {"content": "partial"}, "finish_reason": raw_finish}]}
    recorder = _Recorder()
    with (
        patch.object(response, "model_dump", return_value=snapshot),
        pytest.raises(LLMClientError) as caught,
    ):
        _live_client(response, recorder, []).chat_completion(model="gpt-4o", messages=[ChatMessage(role="user", content="hello")])
    [call] = recorder.calls
    assert call["status"] is CallStatus.ERROR
    assert call["error"].type == "MalformedResponseError"
    if raw_finish == "length":
        assert isinstance(caught.value, llm_module.EmptyCompletionError)
    else:
        assert isinstance(caught.value, llm_module.MalformedGenerationError)
        assert "SDK completion evidence" in str(caught.value)


@pytest.mark.parametrize(
    ("content", "finish", "expected"),
    [
        ("{", "stop", "json_parse_failed"),
        ("{", "length", "response_truncated"),
        ("{", "content_filter", "llm.nonempty_content_filter"),
        ("{", "unrecognized", "llm.unexpected_finish_reason"),
        ("{}", "stop", None),
    ],
)
def test_sdk_checks_declared_output_before_the_single_audit_append(content: str, finish: str, expected: str | None) -> None:
    evaluated: list[str] = []

    def check(text: str) -> TransformErrorReason | None:
        evaluated.append(text)
        return {"reason": "json_parse_failed"} if text == "{" else None

    messages = [ChatMessage(role="user", content="hello")]
    recorder = _Recorder()
    events: list[Any] = []
    sdk_calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> _Response:
        sdk_calls.append(kwargs)
        return _Response(content, finish)

    client = _live_client(_Response(content, finish), recorder, events)
    client._client.chat.completions.create = create
    result = client.chat_completion(model="gpt-4o", messages=messages, completion_check=check)
    assert result.content == content
    [sdk_request] = sdk_calls
    [live] = recorder.calls
    assert "completion_check" not in sdk_request and "completion_check" not in live["request_data"].to_dict()
    status = CallStatus.SUCCESS if expected is None else CallStatus.ERROR
    assert live["status"] is status
    assert [event.status for event in events] == [status]
    error = None if live["error"] is None else live["error"].to_dict()
    if expected is None:
        assert error is None
    else:
        assert error is not None and error["message"] == expected
        assert error["retryable"] is (expected in {"response_truncated", "json_parse_failed"})
    evidence = ReplayCallEvidence(
        source_call_id="source", status=status, response_data=live["response_data"].to_dict(), error_data=error, latency_ms=1.0
    )
    replay = _replay_client(evidence, recorder, events)
    returned = replay.chat_completion(model="gpt-4o", messages=messages, completion_check=check)
    assert returned.content == content and returned.call_id == "call-2"
    assert evaluated == ([content, content] if finish == "stop" else [])
    assert [event.status for event in events] == [status, status]
    if expected in {"json_parse_failed", "response_truncated"}:
        with pytest.raises(AuditIntegrityError):
            replay.chat_completion(model="gpt-4o", messages=messages)
        assert len(recorder.calls) == 2


@pytest.mark.parametrize(("finish", "reason"), [("length", "response_truncated"), ("stop", "empty_completion")])
def test_empty_reply_uses_the_declared_contract_on_live_and_replay(finish: str, reason: str) -> None:
    recorder = _Recorder()
    messages = [ChatMessage(role="user", content="hello")]
    client = _live_client(_Response("", finish), recorder, [])
    with pytest.raises(llm_module.MalformedGenerationError) as live_error:
        client.chat_completion(model="gpt-4o", messages=messages, completion_check=lambda _: pytest.fail("blank reached parser"))
    assert live_error.value.rejection() == {"call_id": "call-1", "reason": reason}
    [record] = recorder.calls
    evidence = ReplayCallEvidence(
        source_call_id="call-1",
        status=CallStatus.ERROR,
        response_data=record["response_data"].to_dict(),
        error_data=record["error"].to_dict(),
        latency_ms=1.0,
    )
    with pytest.raises(llm_module.MalformedGenerationError) as replayed:
        _replay_client(evidence, recorder, []).chat_completion(
            model="gpt-4o", messages=messages, completion_check=lambda _: pytest.fail("blank reached parser")
        )
    assert replayed.value.rejection() == {"call_id": "call-2", "reason": reason}


@pytest.mark.parametrize(
    ("changes", "matches"),
    [
        pytest.param({"retryable": False}, True, id="boolean-false"),
        pytest.param({"retryable": 0}, False, id="numeric-zero"),
        pytest.param({"extra": None}, False, id="additional-key"),
    ],
)
def test_sdk_terminal_replay_requires_typed_error_evidence(changes: dict[str, object], matches: bool) -> None:
    live_recorder = _Recorder()
    messages = [ChatMessage(role="user", content="hello")]
    _live_client(_Response("partial", "length"), live_recorder, []).chat_completion(model="gpt-4o", messages=messages)
    [live] = live_recorder.calls
    evidence = ReplayCallEvidence(
        source_call_id="source-call",
        status=CallStatus.ERROR,
        response_data=live["response_data"].to_dict(),
        error_data={**live["error"].to_dict(), **changes},
        latency_ms=1.0,
    )
    replay_recorder = _Recorder()
    client = _replay_client(evidence, replay_recorder, [])
    if matches:
        assert client.chat_completion(model="gpt-4o", messages=messages).content == "partial"
        [replayed] = replay_recorder.calls
        assert replayed["error"].retryable is False
    else:
        with pytest.raises(AuditIntegrityError, match="invalid terminal error evidence"):
            client.chat_completion(model="gpt-4o", messages=messages)
        assert replay_recorder.calls == []


def test_sdk_verify_forwards_the_returned_completion_verdict() -> None:
    session = Mock(spec=CallModeSession)
    session.mode = RunMode.VERIFY
    recorder = _Recorder()
    client = _live_client(_Response("sample answer", "length"), recorder, [])
    client._call_mode_session = session
    messages = [ChatMessage(role="user", content="hello")]
    assert client.chat_completion(model="gpt-4o", messages=messages).content == "sample answer"
    session.admit_verify_call.assert_called_once()
    session.verify_call.assert_called_once()
    [record] = recorder.calls
    compared = session.verify_call.call_args.kwargs
    assert compared["live_status"] is record["status"] is CallStatus.ERROR
    assert compared["live_response_data"] == record["response_data"].to_dict()
    assert compared["live_error_data"] == record["error"].to_dict()


@pytest.mark.parametrize("matches", [True, False], ids=["match", "mismatch"])
@pytest.mark.parametrize("structured", [False, True], ids=["finish", "contract"])
def test_sdk_verify_persists_completion_decision(tmp_path: Path, matches: bool, structured: bool) -> None:
    """An error-only change must be visible even with identical response and status."""
    source = make_recorder_with_run(run_id="source", payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
    execution = source.execution
    messages = [ChatMessage(role="user", content="hello")]
    content = '{"count":"ten"}' if structured else "partial"

    def source_check(_text: str) -> TransformErrorReason:
        return {"reason": "missing_output_field"}

    def current_check(_text: str) -> TransformErrorReason:
        return {"reason": "missing_output_field" if matches else "field_type_mismatch"}

    with closing(source.db):
        source_op = execution.begin_operation(source.source_node_id, "source_load", coordination_token=source.coordination_token)
        source_client = AuditedLLMClient(
            execution=execution,
            state_id=None,
            operation_id=source_op.operation_id,
            run_id=source.run_id,
            telemetry_emit=lambda _event: None,
            coordination_token=source.coordination_token,
            underlying_client=_sdk(_Response(content, "length" if matches and not structured else "stop")),
        )
        source_client.chat_completion(model="gpt-4o", messages=messages, completion_check=source_check if structured else None)
        current = source.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id="current",
            run_mode=RunMode.VERIFY,
            replay_from_run_id=source.run_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        register_test_node(source.data_flow, current.run_id, source.source_node_id, node_type=NodeType.SOURCE, plugin_name="source")
        token = leader_coordination_token(source.factory, current.run_id)
        current_op = execution.begin_operation(source.source_node_id, "source_load", coordination_token=token)
        session = AuditedCallModeSession(
            source.factory,
            current_run_id=current.run_id,
            source_run_id=source.run_id,
            mode=RunMode.VERIFY,
            coordination_token=token,
        )
        client = AuditedLLMClient(
            execution=execution,
            state_id=None,
            operation_id=current_op.operation_id,
            run_id=current.run_id,
            telemetry_emit=lambda _event: None,
            coordination_token=token,
            underlying_client=_sdk(_Response(content, "stop" if structured else "length")),
            call_mode_session=session,
        )
        returned = client.chat_completion(model="gpt-4o", messages=messages, completion_check=current_check if structured else None)
        assert returned.content == content
        [source_call] = execution.get_operation_calls(source_op.operation_id)
        [current_call] = execution.get_operation_calls(current_op.operation_id)
        [decision] = execution.get_verification_decisions_for_run(current.run_id)
        assert current_call.status is CallStatus.ERROR
        assert (decision.current_call_id, decision.source_call_id) == (current_call.call_id, source_call.call_id)
        assert (decision.current_run_id, decision.source_run_id) == (current.run_id, source.run_id)
        assert decision.is_match is matches
        differences = json.loads(decision.differences_json)
        if matches:
            assert differences == {}
            session.assert_complete()
        else:
            if structured:
                assert source_call.status is CallStatus.ERROR
                assert set(differences) == {"error_hash"}
            else:
                assert differences["status"] == {"source": "success", "current": "error"}
            with pytest.raises(VerificationMismatchError, match="1 mismatches"):
                session.assert_complete()


@pytest.mark.parametrize("failure", ["empty-choices", "raw-envelope", "serialization", "conversion", "partial-usage", "unknown-usage"])
def test_sdk_replay_preserves_persisted_rejected_attempt_then_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A completed run can replay the malformed attempt before its accepted answer."""
    source = make_recorder_with_run(run_id="source", payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
    execution = source.execution
    messages = [ChatMessage(role="user", content="hello")]
    rejected_usage = TokenUsage(prompt_tokens=10, completion_tokens=5, cached_prompt_tokens=3, reasoning_tokens=2)
    if failure == "partial-usage":
        rejected_usage = TokenUsage(prompt_tokens=0)
    elif failure == "unknown-usage":
        rejected_usage = TokenUsage.unknown()
    accepted_usage = TokenUsage(prompt_tokens=9, completion_tokens=3, reported_total=12)
    failed_dump = failure not in ("empty-choices", "raw-envelope")

    def model_dump() -> dict[str, Any]:
        if failed_dump:
            raise ValueError("cannot serialize")
        return {"choices": []}

    now = 0.0
    monkeypatch.setattr(time, "perf_counter", lambda: now)
    waits = iter((1.25, 0.0))

    def acquire() -> None:
        nonlocal now
        now += next(waits)

    limiter = Mock(spec=LimiterProtocol)
    limiter.acquire.side_effect = acquire
    failed_response = SimpleNamespace(
        model=None if failure == "raw-envelope" else "gpt-4o",
        usage={**rejected_usage.to_dict(), "cost": 0.125},
        choices=[],
        model_dump=model_dump,
    )
    live_events: list[ExternalCallCompleted] = []
    replay_events: list[ExternalCallCompleted] = []
    with closing(source.db):
        original_op = execution.begin_operation(source.source_node_id, "runtime_preflight", coordination_token=source.coordination_token)
        provider = _sdk(_Response("answer", "stop", usage=accepted_usage.to_dict()))
        source_client = AuditedLLMClient(
            execution=execution,
            state_id=None,
            operation_id=original_op.operation_id,
            run_id=source.run_id,
            telemetry_emit=live_events.append,
            coordination_token=source.coordination_token,
            underlying_client=provider,
            limiter=limiter,
        )
        with (
            patch.object(
                provider.chat.completions,
                "create",
                return_value=failed_response,
                side_effect=llm_module.ProviderConversionError("stop", usage=rejected_usage) if failure == "conversion" else None,
            ),
            patch("litellm.cost_per_token", return_value=(0.1, 0.025)),
            pytest.raises(llm_module.MalformedGenerationError) as first,
        ):
            source_client.chat_completion(model="gpt-4o", messages=messages)
        source_client.chat_completion(model="gpt-4o", messages=messages)
        current = source.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id="replay",
            run_mode=RunMode.REPLAY,
            replay_from_run_id=source.run_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        register_test_node(source.data_flow, current.run_id, source.source_node_id, node_type=NodeType.SOURCE, plugin_name="source")
        token = leader_coordination_token(source.factory, current.run_id)
        op = execution.begin_operation(source.source_node_id, "runtime_preflight", coordination_token=token)
        session = AuditedCallModeSession(
            source.factory,
            current_run_id=current.run_id,
            source_run_id=source.run_id,
            mode=RunMode.REPLAY,
            coordination_token=token,
        )
        replay = AuditedLLMClient(
            execution=execution,
            state_id=None,
            operation_id=op.operation_id,
            run_id=current.run_id,
            telemetry_emit=replay_events.append,
            coordination_token=token,
            underlying_client=None,
            call_mode_session=session,
            limiter=limiter,
        )
        with pytest.raises(llm_module.MalformedGenerationError) as replayed:
            replay.chat_completion(model="gpt-4o", messages=messages)
        result = replay.chat_completion(model="gpt-4o", messages=messages)
        assert result.content == "answer"
        rejected, accepted = execution.get_operation_calls(op.operation_id)
        old_rejection, old_answer = execution.get_operation_calls(original_op.operation_id)
        assert limiter.acquire.call_count == 2
        for first_call, last_call in ((old_rejection, old_answer), (rejected, accepted)):
            assert (first_call.limiter_wait_ms, last_call.limiter_wait_ms) == (1250.0, 0.0)
            assert (first_call.latency_ms, last_call.latency_ms) == (0.0, 0.0)
        assert (rejected.status, accepted.status) == (CallStatus.ERROR, CallStatus.SUCCESS)
        assert rejected.source_call_id == old_rejection.call_id == first.value.call_id
        assert accepted.source_call_id == old_answer.call_id
        assert rejected.call_id != old_rejection.call_id
        assert replayed.value.rejection() == {"call_id": rejected.call_id, "reason": "malformed_response"}
        assert result.call_id == accepted.call_id
        assert (old_rejection.response_ref is None) is failed_dump
        assert (rejected.response_ref is None) is failed_dump
        assert old_rejection.error_json is not None
        error = json.loads(old_rejection.error_json)
        expected_source = "litellm.cost_per_token" if failure == "conversion" else "response_usage.cost"
        assert (error["provider_cost"], error["provider_cost_source"]) == (0.125, expected_source)
        assert rejected.error_json == old_rejection.error_json
        for call in (old_rejection, rejected):
            assert call.prompt_tokens == rejected_usage.prompt_tokens
            assert call.completion_tokens == rejected_usage.completion_tokens
            assert call.cached_prompt_tokens == rejected_usage.cached_prompt_tokens
            assert call.reasoning_tokens == rejected_usage.reasoning_tokens
        for events in (live_events, replay_events):
            failure_event, success_event = events
            assert (failure_event.limiter_wait_ms, success_event.limiter_wait_ms) == (1250.0, 0.0)
            assert (failure_event.latency_ms, success_event.latency_ms) == (0.0, 0.0)
            assert failure_event.status is CallStatus.ERROR
            assert failure_event.token_usage == (rejected_usage if rejected_usage.has_data else None)
            assert success_event.status is CallStatus.SUCCESS
            assert success_event.token_usage == accepted_usage
        session.assert_complete()


def _live_empty_record(content: str | None, finish_reason: str) -> tuple[BaseException | None, dict[str, Any]]:
    recorder = _Recorder()
    raised = _complete(_live_client(_Response(content, finish_reason), recorder, []))
    call = recorder.calls[0]
    response_data = call["response_data"]
    return raised, {
        "status": call["status"],
        "error": None if call["error"] is None else call["error"].to_dict(),
        "response": None if response_data is None else response_data.to_dict(),
    }


class TestReplayFollowsTheEmptyCompletionRule:
    @pytest.mark.parametrize("finish", ["stop", "tool_calls", "content_filter", "length", "unknown"])
    @pytest.mark.parametrize(
        "altered",
        [
            pytest.param({"pricing_model": "unrelated-model"}, id="pricing-model"),
            pytest.param({"provider_cost": 0.25, "provider_cost_source": "response_usage.cost"}, id="cost"),
            pytest.param({"extra": 1}, id="unrecordable-field"),
            pytest.param({"retryable": 0}, id="numeric-retry-flag"),
        ],
    )
    def test_error_with_response_requires_exact_consistent_evidence(self, finish: str, altered: dict[str, object]) -> None:
        _, live = _live_empty_record(None, finish)
        evidence = ReplayCallEvidence(
            source_call_id="conflicting-evidence",
            status=CallStatus.ERROR,
            response_data=live["response"],
            error_data={**live["error"], **altered},
            latency_ms=4.0,
        )
        recorder = _Recorder()
        events: list[Any] = []
        raised = _complete(_replay_client(evidence, recorder, events))
        assert isinstance(raised, AuditIntegrityError)
        assert recorder.calls == []
        assert events == []

    @pytest.mark.parametrize(
        ("content", "finish_reason"),
        [
            pytest.param("", "content_filter", id="filtered"),
            pytest.param(None, "content_filter", id="null-filtered"),
            pytest.param("", "length", id="length"),
            pytest.param("  ", "stop", id="unexplained"),
        ],
    )
    def test_replay_reproduces_the_live_error_and_its_evidence(self, content: str | None, finish_reason: str) -> None:
        live_raised, live = _live_empty_record(content, finish_reason)
        assert live["status"] is CallStatus.ERROR, f"live run recorded {live['status']!r} for an empty completion"
        assert live["response"] is not None

        recorder = _Recorder()
        events: list[Any] = []
        evidence = ReplayCallEvidence(
            source_call_id="source-empty",
            status=CallStatus.ERROR,
            response_data=live["response"],
            error_data=live["error"],
            latency_ms=4.0,
        )
        replay_raised = _raised_by(
            lambda: _replay_client(evidence, recorder, events).chat_completion(
                model="gpt-4o", messages=[ChatMessage(role="user", content="hi")]
            )
        )

        assert type(replay_raised) is type(live_raised), f"replay raised {replay_raised!r}, live raised {live_raised!r}"
        assert str(replay_raised) == str(live_raised)
        assert len(recorder.calls) == 1
        replayed = recorder.calls[0]
        assert replayed["status"] is CallStatus.ERROR
        assert replayed["source_call_id"] == "source-empty"
        assert replayed["error"].to_dict() == live["error"]
        assert replayed["response_data"].to_dict() == live["response"]
        assert [event.status for event in events] == [CallStatus.ERROR]

    @pytest.mark.parametrize("content", [None, "", " \n"])
    def test_tool_calls_replay_reproduces_live_error_and_writes_row(self, content: str | None) -> None:
        live_raised, live = _live_empty_record(content, "tool_calls")
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="source-tool-calls",
            status=CallStatus.ERROR,
            response_data=live["response"],
            error_data=live["error"],
            latency_ms=4.0,
        )
        replay_raised = _complete(_replay_client(evidence, recorder, []))
        assert type(replay_raised) is type(live_raised) is llm_module.MalformedGenerationError
        assert str(replay_raised) == str(live_raised)
        assert len(recorder.calls) == 1
        assert recorder.calls[0]["source_call_id"] == "source-tool-calls"
        assert recorder.calls[0]["error"].to_dict() == live["error"]
        assert recorder.calls[0]["response_data"].to_dict() == live["response"]

    @pytest.mark.parametrize(
        ("change", "value"),
        [
            ("finish_reason", "stop"),
            ("finish_reason", None),
            ("finish_reason_missing", None),
            ("choices", None),
            ("choices", {"unexpected": 1}),
            ("choices_missing", None),
            ("choices", "malformed"),
            ("choices", []),
            ("choices", ["malformed"]),
            ("choices", ["finish_reason"]),
            ("typed_content", "real text"),
            ("raw_content", "real text"),
            ("response", None),
        ],
    )
    def test_tool_call_replay_refuses_bad_recorded_evidence(self, change: str, value: object) -> None:
        _, live = _live_empty_record(None, "tool_calls")
        response = live["response"]
        assert response is not None
        raw_response = response["raw_response"]
        if change == "response":
            response = None
        elif change == "choices":
            raw_response["choices"] = value
        elif change == "choices_missing":
            del raw_response["choices"]
        elif change == "finish_reason_missing":
            del raw_response["choices"][0]["finish_reason"]
        elif change == "raw_content":
            raw_response["choices"][0]["message"]["content"] = value
        elif change == "typed_content":
            response["content"] = value
        else:
            raw_response["choices"][0]["finish_reason"] = value
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="bad-tool-evidence",
            status=CallStatus.ERROR,
            response_data=response,
            error_data=live["error"],
            latency_ms=4.0,
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError), f"accepted {change}={value!r}: {raised!r}"
        assert recorder.calls == []

    @pytest.mark.parametrize("raw_content", ["real text", " \nreal text"])
    def test_empty_completion_replay_refuses_nonblank_raw_content(self, raw_content: str) -> None:
        _, live = _live_empty_record(None, "length")
        response = live["response"]
        assert response is not None
        response["raw_response"]["choices"][0]["message"]["content"] = raw_content
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="bad-empty-evidence",
            status=CallStatus.ERROR,
            response_data=response,
            error_data=live["error"],
            latency_ms=4.0,
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert recorder.calls == []

    @pytest.mark.parametrize("finish_reason", ["length", "stop", "content_filter", "tool_calls"])
    def test_owned_verdict_requires_response_payload(self, finish_reason: str) -> None:
        _, live = _live_empty_record(None, finish_reason)
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="missing-response", status=CallStatus.ERROR, response_data=None, error_data=live["error"], latency_ms=4.0
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert recorder.calls == []

    @pytest.mark.parametrize("finish_reason", ["length", "stop", "content_filter", "tool_calls"])
    @pytest.mark.parametrize("raw_content", ["missing", 42])
    def test_owned_verdict_requires_raw_content_shape(self, finish_reason: str, raw_content: object) -> None:
        _, live = _live_empty_record(None, finish_reason)
        response = live["response"]
        assert response is not None
        message = response["raw_response"]["choices"][0]["message"]
        if raw_content == "missing":
            del message["content"]
        else:
            message["content"] = raw_content
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="bad-raw-content", status=CallStatus.ERROR, response_data=response, error_data=live["error"], latency_ms=4.0
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert recorder.calls == []

    @pytest.mark.parametrize(
        ("finish_reason", "new_reason"),
        [("length", "content_filter"), ("stop", "length"), ("content_filter", "stop"), ("tool_calls", "stop")],
    )
    def test_owned_verdict_rejects_other_valid_raw_classification(self, finish_reason: str, new_reason: str) -> None:
        _, live = _live_empty_record(None, finish_reason)
        response = live["response"]
        assert response is not None
        response["raw_response"]["choices"][0]["finish_reason"] = new_reason
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="changed-classification",
            status=CallStatus.ERROR,
            response_data=response,
            error_data=live["error"],
            latency_ms=4.0,
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert recorder.calls == []

    def test_tool_call_record_rejects_a_substituted_empty_verdict(self) -> None:
        """A tool-call response carrying the stored error of an unexplained-empty verdict is refused.

        Both halves are individually valid live evidence; only their pairing is
        inconsistent. Without the tool-call exclusion in the empty-verdict branch,
        replay would raise EmptyCompletionError and write a replay row.
        """
        _, tool_call_live = _live_empty_record(None, "tool_calls")
        _, unexplained_live = _live_empty_record("  ", "stop")
        response = tool_call_live["response"]
        assert response is not None
        assert unexplained_live["error"] is not None
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="tool-call-with-empty-verdict",
            status=CallStatus.ERROR,
            response_data=response,
            error_data=unexplained_live["error"],
            latency_ms=4.0,
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert recorder.calls == []

    def test_empty_verdict_rejects_changed_raw_refusal(self) -> None:
        _, live = _live_empty_record(None, "length")
        response = live["response"]
        assert response is not None
        response["raw_response"]["choices"][0]["message"]["refusal"] = "refused"
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="changed-refusal", status=CallStatus.ERROR, response_data=response, error_data=live["error"], latency_ms=4.0
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert recorder.calls == []

    @pytest.mark.parametrize("change", ["missing_message", "nonmapping_message", "nonmapping_choice"])
    def test_empty_verdict_requires_raw_choice_and_message(self, change: str) -> None:
        _, live = _live_empty_record(None, "length")
        response = live["response"]
        assert response is not None
        choice = response["raw_response"]["choices"][0]
        if change == "missing_message":
            del choice["message"]
        elif change == "nonmapping_message":
            choice["message"] = "bad"
        else:
            response["raw_response"]["choices"][0] = "bad"
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="bad-raw-shape", status=CallStatus.ERROR, response_data=response, error_data=live["error"], latency_ms=4.0
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert recorder.calls == []

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("type", "ContentPolicyError"),
            ("category", "client"),
            ("message", "different tool-call verdict"),
        ],
    )
    def test_mismatched_recorded_tool_calls_verdict_is_refused(self, field: str, value: str) -> None:
        _, live = _live_empty_record(None, "tool_calls")
        error = dict(live["error"])
        error[field] = value
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="mismatched",
            status=CallStatus.ERROR,
            response_data=live["response"],
            error_data=error,
            latency_ms=4.0,
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert "replayable" in str(raised) or "classification" in str(raised)
        assert recorder.calls == []

    def test_persisted_verdict_message_text_is_pinned(self) -> None:
        assert llm_module.EMPTY_COMPLETION_FILTERED_MESSAGE == "LLM returned empty content: provider refused or filtered the response"
        assert llm_module.EMPTY_COMPLETION_LENGTH_MESSAGE == "LLM exhausted the output token budget before returning content"
        assert llm_module.EMPTY_COMPLETION_UNEXPLAINED_MESSAGE == "LLM returned empty content without an explicit refusal"
        assert llm_module.UNSUPPORTED_TOOL_CALLS_MESSAGE == "LLM returned tool_calls response (not supported by ELSPETH)"

    def test_other_response_processing_record_remains_unreplayable(self) -> None:
        _, live = _live_empty_record(None, "tool_calls")
        error = dict(live["error"])
        error["type"] = "ResponseProcessingError"
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="unreplayable",
            status=CallStatus.ERROR,
            response_data=live["response"],
            error_data=error,
            latency_ms=4.0,
        )
        raised = _complete(_replay_client(evidence, recorder, []))
        assert isinstance(raised, ValueError)
        assert "response-processing" in str(raised)
        assert recorder.calls == []

    def test_replay_refuses_a_success_record_with_empty_content(self) -> None:
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="legacy-success",
            status=CallStatus.SUCCESS,
            response_data=_recorded_response("   ", "stop"),
            error_data=None,
            latency_ms=1.0,
        )
        raised = _raised_by(
            lambda: _replay_client(evidence, recorder, []).chat_completion(
                model="gpt-4o", messages=[ChatMessage(role="user", content="hi")]
            )
        )

        assert isinstance(raised, ValueError), f"replay accepted a SUCCESS record with empty content: {raised!r}"
        assert recorder.calls == []

    def test_replay_refuses_an_empty_completion_error_with_non_empty_content(self) -> None:
        recorder = _Recorder()
        evidence = ReplayCallEvidence(
            source_call_id="tampered",
            status=CallStatus.ERROR,
            response_data=_recorded_response("real text", "length"),
            error_data={
                "type": "EmptyCompletionError",
                "message": "LLM exhausted the output token budget before returning content",
                "retryable": False,
                "pricing_model": "gpt-4o",
                "provider_cost": None,
                "provider_cost_source": "not_available",
                "category": "client",
            },
            latency_ms=1.0,
        )
        raised = _raised_by(
            lambda: _replay_client(evidence, recorder, []).chat_completion(
                model="gpt-4o", messages=[ChatMessage(role="user", content="hi")]
            )
        )

        assert isinstance(raised, ValueError)
        assert recorder.calls == []


# ---------------------------------------------------------------------------
# #123: Azure and Bedrock execute_query go through the classified record
# ---------------------------------------------------------------------------


def _azure_execute(response: _Response) -> tuple[BaseException | None, AzureFakeAuditRecorder]:
    recorder = AzureFakeAuditRecorder()
    provider = _make_azure_provider(recorder)
    provider._underlying_client = _sdk(response)
    raised = _raised_by(
        lambda: provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")],
            model="gpt-4o",
            temperature=0.0,
            max_tokens=100,
            audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_AZURE_LEADER_TOKEN),
        )
    )
    return raised, recorder


def _bedrock_execute(content: str, finish_reason: str) -> tuple[BaseException | None, BedrockFakeAuditRecorder]:
    recorder = BedrockFakeAuditRecorder()
    provider = _bedrock_provider(recorder=recorder)
    with patch("litellm.completion", return_value=_bedrock_response(content=content, finish_reason=finish_reason)):
        raised = _raised_by(
            lambda: provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model=_BEDROCK_MODEL,
                temperature=0.0,
                max_tokens=64,
                audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_BEDROCK_LEADER_TOKEN),
            )
        )
    return raised, recorder


_PROVIDER_CASES = [
    pytest.param("", "length", "client", _BUDGET_TEXT, id="length"),
    pytest.param("  ", "stop", "response_processing", "without an explicit refusal", id="unexplained"),
    pytest.param("", "content_filter", "content_policy", "filtered", id="filtered"),
]


class TestProvidersRecordTheClassification:
    @pytest.mark.parametrize(("content", "finish_reason", "category", "text"), _PROVIDER_CASES)
    def test_azure(self, content: str, finish_reason: str, category: str, text: str) -> None:
        raised, recorder = _azure_execute(_Response(content, finish_reason))

        assert isinstance(raised, LLMClientError), f"azure accepted an empty completion: {raised!r}"
        assert raised.category == category
        assert text in str(raised)
        assert len(recorder.operation_calls) == 1
        call = recorder.operation_calls[0]
        assert call["status"] is CallStatus.ERROR
        assert _error_dict(call)["category"] == category

    @pytest.mark.parametrize(("content", "finish_reason", "category", "text"), _PROVIDER_CASES)
    def test_bedrock(self, content: str, finish_reason: str, category: str, text: str) -> None:
        raised, recorder = _bedrock_execute(content, finish_reason)

        assert isinstance(raised, LLMClientError), f"bedrock accepted an empty completion: {raised!r}"
        assert raised.category == category
        assert text in str(raised)
        assert len(recorder.operation_calls) == 1
        call = recorder.operation_calls[0]
        assert call["status"] is CallStatus.ERROR
        assert _error_dict(call)["category"] == category

    @pytest.mark.parametrize(("content", "finish_reason", "category", "text"), _PROVIDER_CASES)
    def test_gateway_uses_the_same_classification(self, content: str, finish_reason: str, category: str, text: str) -> None:
        body = _completion_body(content=content, finish_reason=finish_reason)
        raised = _raised_by(lambda: _validate_gateway_success_response(_gateway_response(body), usage_required=False))

        assert isinstance(raised, LLMClientError)
        assert raised.category == category
        assert text in str(raised)

    @pytest.mark.parametrize(("content", "finish_reason", "category", "text"), _PROVIDER_CASES)
    def test_openrouter_uses_the_same_classification(self, content: str, finish_reason: str, category: str, text: str) -> None:
        body = _completion_body(content=content, finish_reason=finish_reason)
        raised = _raised_by(lambda: _validate_chat_completion_response(_gateway_response(body, contract_header=None)))

        assert isinstance(raised, LLMClientError)
        assert raised.category == category
        assert text in str(raised)
        assert type(raised).__name__ in {"EmptyCompletionError", "FilteredCompletionError", "MalformedGenerationError"}


# ---------------------------------------------------------------------------
# #128 / F2: credentials never appear in repr() or str()
# ---------------------------------------------------------------------------

_SENTINEL = "SENTINELSECRET-p5-7f3a91"  # secret-scan: allow-this-line

_CREDENTIAL_FIELDS: list[tuple[type[BaseModel], str]] = [
    (OpenRouterConfig, "api_key"),
    (GatewayConfig, "api_key"),
    (AzureBlobSourceConfig, "connection_string"),
    (AzureBlobSourceConfig, "sas_token"),
    (AzureBlobSourceConfig, "client_secret"),
    (AzureBlobSinkConfig, "connection_string"),
    (AzureBlobSinkConfig, "sas_token"),
    (AzureBlobSinkConfig, "client_secret"),
    (AzureContentSafetyConfig, "api_key"),
    (AzurePromptShieldConfig, "api_key"),
    (AzureAISearchConfig, "api_key"),
    (AzureSearchProviderConfig, "api_key"),
]

# Tier 2 tracing options are a free-form dict that carries a Langfuse
# secret_key or an Application Insights connection string.
_TRACING_CARRIERS: list[type[BaseModel]] = [
    AzureOpenAIConfig,
    OpenRouterConfig,
    BedrockConfig,
    GatewayConfig,
    AzureOpenAILLMSourceConfig,
    OpenRouterLLMSourceConfig,
    BedrockLLMSourceConfig,
    GatewayLLMSourceConfig,
]


class TestCredentialsAreHiddenFromRepr:
    @pytest.mark.parametrize(("model", "name"), _CREDENTIAL_FIELDS, ids=lambda v: v.__name__ if isinstance(v, type) else v)
    def test_credential_field_value_not_in_repr_or_str(self, model: type[BaseModel], name: str) -> None:
        instance = model.model_construct(**{name: _SENTINEL})
        assert _SENTINEL not in repr(instance), f"{model.__name__}.{name} shows its value in repr()"
        assert _SENTINEL not in str(instance), f"{model.__name__}.{name} shows its value in str()"
        # Positive control: the field is really set, so the absence is the repr's doing.
        assert instance.model_dump()[name] == _SENTINEL

    @pytest.mark.parametrize("model", _TRACING_CARRIERS, ids=lambda m: m.__name__)
    def test_tracing_options_not_in_repr_or_str(self, model: type[BaseModel]) -> None:
        tracing = {"provider": "langfuse", "public_key": "pk-public", "secret_key": _SENTINEL, "host": "https://cloud.langfuse.com"}
        instance = model.model_construct(tracing=tracing)
        assert _SENTINEL not in repr(instance), f"{model.__name__}.tracing shows its secret_key in repr()"
        assert _SENTINEL not in str(instance)

    def test_validated_openrouter_config_hides_api_key(self) -> None:
        config = OpenRouterConfig.from_dict(
            {
                "model": "openai/gpt-4o-mini",
                "api_key": _SENTINEL,
                "prompt_template": "Analyze: {{ row.text }}",
                "schema": {"mode": "observed"},
                "required_input_fields": [],
            }
        )
        assert config.api_key == _SENTINEL
        assert _SENTINEL not in repr(config)
        assert _SENTINEL not in str(config)

    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(
                lambda: LangfuseTracingConfig(public_key="pk", secret_key=_SENTINEL, host="https://cloud.langfuse.com"), id="langfuse"
            ),
            pytest.param(lambda: AzureAITracingConfig(connection_string=_SENTINEL), id="azure-ai"),
        ],
    )
    def test_tracing_dataclasses_hide_credentials(self, build: Callable[[], object]) -> None:
        config = build()
        assert _SENTINEL not in repr(config)
        assert _SENTINEL not in str(config)


_SECRETISH = re.compile(
    r"(api_key|apikey|secret|password|passwd|connection_string|sas_token|access_key|session_token|bearer|^token$|_token$|credential|private_key)",
    re.IGNORECASE,
)
# Lease identities (coordination/membership tokens) and pagination cursors are
# not credentials.
_NOT_SECRET = re.compile(
    r"(_env$|_ref$|_name$|_field|max_|_fingerprint|_id$|auth_mode|_mode$|^token_|^coordination_token$|^member_token$|^next_token$)",
    re.IGNORECASE,
)


def _credential_carrier(model: type, name: str) -> bool:
    """URL, endpoint, host and connection fields can carry userinfo or query secrets."""
    if model is WebScrapeConfig and name in {"query", "headers"}:
        return True
    if name.startswith("field_") or name.endswith(("_field", "_fingerprint", "_ip_field")) or name == "allowed_hosts":
        return False
    return bool(re.search(r"(^|_)(url|endpoint|host|origin|dsn)(s)?$|connection_string", name))


def _plugin_modules() -> list[Any]:
    modules = []
    for info in pkgutil.walk_packages(elspeth.plugins.__path__, "elspeth.plugins."):
        modules.append(importlib.import_module(info.name))
    return modules


def test_every_plugin_credential_field_hides_its_value() -> None:
    """Registry-backed runtime census includes provider variants and delegated configs."""
    leaking: list[str] = []
    checked = 0
    seen: set[type] = set()
    manager = get_shared_plugin_manager()
    plugins = (*manager.get_sources(), *manager.get_transforms(), *manager.get_sinks())
    assert len(plugins) >= 60
    registry_models = {
        model
        for plugin in plugins
        if (model := cast(type[BaseSource] | type[BaseTransform] | type[BaseSink], plugin).config_model) is not None
    }
    assert registry_models
    for module in _plugin_modules():
        for value in list(vars(module).values()):
            if not isinstance(value, type) or value in seen or not value.__module__.startswith("elspeth.plugins."):
                continue
            seen.add(value)
            if value not in registry_models and not value.__name__.endswith(("Config", "Auth")):
                continue
            if issubclass(value, BaseModel):
                for name, info in value.model_fields.items():
                    if (_SECRETISH.search(name) and not _NOT_SECRET.search(name)) or _credential_carrier(value, name):
                        checked += 1
                        if info.repr and SecretStr not in _annotation_members(info.annotation):
                            leaking.append(f"{value.__module__}.{value.__qualname__}.{name}")
            elif dataclasses.is_dataclass(value):
                for dc_field in dataclasses.fields(value):
                    if (_SECRETISH.search(dc_field.name) and not _NOT_SECRET.search(dc_field.name)) or _credential_carrier(
                        value, dc_field.name
                    ):
                        checked += 1
                        if dc_field.repr:
                            leaking.append(f"{value.__module__}.{value.__qualname__}.{dc_field.name}")
    # Control: the walk must actually reach the known credential fields.
    assert registry_models <= seen, "registry configs were omitted from the runtime model walk"
    assert checked >= 30, f"census found only {checked} credential fields; the walk is broken"
    assert _credential_carrier(DatabaseSinkConfig, "url")
    assert _credential_carrier(AzureOpenAIConfig, "endpoint")
    assert _credential_carrier(LangfuseTracingConfig, "host")
    assert _credential_carrier(WebScrapeConfig, "query")
    assert _credential_carrier(WebScrapeConfig, "headers")
    assert leaking == [], "\n".join(leaking)


def _annotation_members(annotation: object) -> set[object]:
    import typing

    members = {annotation}
    for arg in typing.get_args(annotation):
        members |= _annotation_members(arg)
    return members


def test_census_detects_a_planted_leak() -> None:
    """Negative control for the census predicate."""

    class _Planted(BaseModel):
        api_key: str = "x"
        endpoint: str = "https://example.test"

    info = _Planted.model_fields["api_key"]
    assert _SECRETISH.search("api_key") and not _NOT_SECRET.search("api_key")
    assert info.repr and SecretStr not in _annotation_members(info.annotation)
    assert _credential_carrier(_Planted, "endpoint")
    assert _Planted.model_fields["endpoint"].repr


# ---------------------------------------------------------------------------
# F2: the chained ValidationError of from_dict carries no secret prefix
# ---------------------------------------------------------------------------


class TestConfigErrorsCarryNoAuthoredInput:
    @pytest.mark.parametrize(
        ("kind", "plugin_name", "provider", "field", "host"),
        [
            ("source", "llm", "gateway", "endpoint", "example.test/v1"),
            ("transform", "llm", "gateway", "endpoint", "example.test/v1"),
            ("source", "llm", "openrouter", "base_url", "example.test/v1"),
            ("transform", "llm", "openrouter", "base_url", "example.test/v1"),
        ],
    )
    def test_registry_llm_port_error_contains_no_authored_text(
        self, kind: str, plugin_name: str, provider: str, field: str, host: str
    ) -> None:
        manager = get_shared_plugin_manager()
        plugin = manager.get_source_by_name(plugin_name) if kind == "source" else manager.get_transform_by_name(plugin_name)
        config_model = plugin.get_config_model({"provider": provider})
        assert config_model is not None
        marker = "p5-port-" + "runtime-secret"
        options = {"provider": provider, "model": "test-model", "api_key": "test-key", field: f"https://example.test:{marker}/v1"}
        raised = _raised_by(lambda: config_model.from_dict(options))
        assert raised is not None
        assert field in str(raised)
        assert raised.__cause__ is not None
        assert field in str(raised.__cause__)
        for item in (raised, raised.__cause__, raised.__context__):
            if item is not None:
                assert marker not in str(item)
                assert marker not in "".join(traceback.format_exception(item))

    @pytest.mark.parametrize(
        ("kind", "plugin_name", "field", "model"),
        [
            ("source", "dataverse", "environment_url", DataverseSourceConfig),
            ("sink", "dataverse", "environment_url", DataverseSinkConfig),
            ("source", "azure_blob", "account_url", AzureBlobSourceConfig),
            ("sink", "azure_blob", "account_url", AzureBlobSinkConfig),
            ("transform", "azure_content_safety", "endpoint", AzureContentSafetyConfig),
            ("transform", "azure_prompt_shield", "endpoint", AzurePromptShieldConfig),
            ("transform", "azure_content_understanding", "endpoint", AzureContentUnderstandingConfig),
            ("transform", "azure_document_intelligence", "endpoint", AzureDocumentIntelligenceConfig),
        ],
    )
    def test_registry_scheme_error_contains_no_authored_text(self, kind: str, plugin_name: str, field: str, model: type[BaseModel]) -> None:
        manager = get_shared_plugin_manager()
        plugin = (
            manager.get_source_by_name(plugin_name)
            if kind == "source"
            else manager.get_sink_by_name(plugin_name)
            if kind == "sink"
            else manager.get_transform_by_name(plugin_name)
        )
        assert cast(type[BaseSource] | type[BaseSink] | type[BaseTransform], plugin).config_model is model
        marker = "p5-scheme-" + "runtime-secret"
        options: dict[str, object] = {field: f"{marker}://example.test"}
        if plugin_name == "azure_blob":
            options.update(use_managed_identity=True, schema={"mode": "observed"}, container="items", blob_path="items.json")
            if kind == "source":
                options["on_validation_failure"] = "discard"
        raised = _raised_by(lambda: model.from_dict(options))
        assert raised is not None
        assert field in str(raised)
        assert raised.__cause__ is not None
        assert field in str(raised.__cause__)
        for item in (raised, raised.__cause__, raised.__context__):
            if item is not None:
                assert marker not in str(item)
                assert marker not in "".join(traceback.format_exception(item))

    def test_fixed_url_refusal_explains_distinct_operator_options(self) -> None:
        import typing

        # Imported here, not at module level: the base tree has no such helper, and the
        # rest of this module must still collect there.
        from elspeth.core.security.web import configured_url_refusal_message

        kinds = typing.get_args(SSRFRefusalKind)
        assert len(kinds) == 12
        assert len({configured_url_refusal_message(cast(SSRFRefusalKind, kind)) for kind in kinds}) == len(kinds)
        messages = {
            "forbidden_scheme": configured_url_refusal_message("forbidden_scheme"),
            "blocked_range": configured_url_refusal_message("blocked_range"),
            "origin_not_allowed": configured_url_refusal_message("origin_not_allowed"),
        }
        assert len(set(messages.values())) == 3
        assert "url" in messages["forbidden_scheme"]
        assert "http.allowed_hosts" in messages["blocked_range"]
        assert "http.allowed_origins" in messages["origin_not_allowed"]
        # Uniqueness alone cannot tell two swapped instructions apart: pin the meaning
        # each refusal kind gives the operator.
        assert "well-formed" in configured_url_refusal_message("malformed_url")
        assert "port" not in configured_url_refusal_message("malformed_url")
        assert "numeric port" in configured_url_refusal_message("invalid_port")
        assert "greater than zero" in configured_url_refusal_message("port_zero")
        assert "credentials" in configured_url_refusal_message("credentials_in_url")
        assert "hostname" in configured_url_refusal_message("missing_hostname")

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://example.test/{}",
            "https:///{}",
            "https://127.0.0.1/{}",
        ],
    )
    def test_azure_search_refusal_never_echoes_endpoint(self, endpoint: str) -> None:
        secret = "p5-endpoint-" + "runtime-secret"
        raised = _raised_by(lambda: AzureSearchProviderConfig.model_validate({"endpoint": endpoint.format(secret)}))
        assert raised is not None
        assert "endpoint" in str(raised)
        assert secret not in "".join(traceback.format_exception(raised))

    @pytest.mark.parametrize("model", [WebScrapeConfig, BlobFetchConfig])
    def test_fixed_url_refusal_never_echoes_url(self, model: type[BaseModel]) -> None:
        secret = "p5-fixed-" + "runtime-secret"
        options: dict[str, object] = {
            "schema": {"mode": "observed"},
            "url": f"ftp://example.test/{secret}",
            "http": {"abuse_contact": "test@example.com", "scraping_reason": "Public page retrieval"},
        }
        if model is WebScrapeConfig:
            options.update(content_field="content", fingerprint_field="fingerprint")
        else:
            options["http"] = {"abuse_contact": "test@example.com", "fetch_reason": "Public document retrieval"}
        raised = _raised_by(lambda: model.model_validate(options))
        assert raised is not None
        assert "url" in str(raised)
        assert secret not in "".join(traceback.format_exception(raised))

    @pytest.mark.parametrize(
        ("model", "field"),
        [
            (AzureSearchProviderConfig, "endpoint"),
            (AzureOpenAILLMSourceConfig, "endpoint"),
            (AzureOpenAIConfig, "endpoint"),
            (DataverseSourceConfig, "environment_url"),
            (DataverseSinkConfig, "environment_url"),
        ],
    )
    def test_malformed_authority_never_exposes_password(self, model: type[BaseModel], field: str) -> None:
        secret = "p5-url-" + "runtime-password"
        url = f"https://user:{secret}@exam\uff0fple.test"
        raised = _raised_by(lambda: model.model_validate({field: url}))
        assert raised is not None
        assert field in str(raised)
        assert secret not in "".join(traceback.format_exception(raised))
        for chained in (raised.__cause__, raised.__context__):
            assert chained is None or secret not in "".join(traceback.format_exception(chained))

    def test_database_url_password_is_hidden_but_retained(self) -> None:
        password = "p5-db-" + "runtime-password"
        url = f"postgresql://user:{password}@example.test/db"  # secret-scan: allow-this-line
        config = DatabaseSinkConfig.from_dict({"url": url, "table": "records", "schema": {"mode": "observed"}})
        assert config.url == url
        assert password not in repr(config)
        assert password not in str(config)

    def test_nonlive_precheck_chained_traceback_hides_tracing_secret(self) -> None:
        secret = "p5-tracing-" + "runtime-secret"
        raw = {"transforms": [{"plugin": "llm", "options": {"tracing": {"provider": "langfuse", "secret_key": secret}}}]}
        raised = _raised_by(lambda: precheck_nonlive_plugin_names_from_raw(raw))
        assert raised is not None
        assert raised.__cause__ is not None
        rendered = str(raised) + str(raised.__cause__) + "".join(traceback.format_exception(raised))
        assert "tracing" in rendered
        assert secret not in rendered

    def test_missing_field_error_traceback_does_not_show_a_leading_secret(self) -> None:
        options = {
            "api_key": _SENTINEL,
            "endpoint": "https://x.cognitiveservices.azure.com",
            "fields": ["a"],
            "schema": {"mode": "observed"},
        }  # "thresholds" is missing -> a model-level error whose input is the whole dict
        raised = _raised_by(lambda: AzureContentSafetyConfig.from_dict(options))

        assert raised is not None
        rendered = "".join(traceback.format_exception(raised))
        assert "thresholds" in rendered  # positive control: the error is the one we built
        assert _SENTINEL[:12] not in rendered, "a secret prefix reached the rendered traceback"

    def test_plugin_config_base_hides_input_in_errors(self) -> None:
        assert PluginConfig.model_config.get("hide_input_in_errors") is True

    def test_azure_search_provider_config_error_hides_input(self) -> None:
        raised = _raised_by(lambda: AzureSearchProviderConfig.model_validate({"api_key": _SENTINEL}))

        assert raised is not None
        assert _SENTINEL[:12] not in "".join(traceback.format_exception(raised))


@pytest.mark.parametrize("finish", ["stop", "length", "tool_calls"])
def test_declared_refusal_precedes_contract_with_content(finish: str) -> None:
    """A declared refusal wins even with nonempty malformed text and another finish signal."""
    recorder = _Recorder()
    raised = _complete(_live_client(_Response("not JSON", finish, "declined"), recorder, []))
    assert isinstance(raised, ContentPolicyError) and not raised.retryable
    assert len(recorder.calls) == 1 and recorder.calls[0]["status"] is CallStatus.ERROR
    assert _error_dict(recorder.calls[0])["category"] == "content_policy"


@pytest.mark.parametrize("provider", ["gateway", "openrouter"])
@pytest.mark.parametrize(
    "finish,content,refusal,reason",
    [
        ("stop", "", None, "empty_completion"),
        ("tool_calls", "", None, "unexpected_tool_calls"),
        ("stop", "{", "declined", None),
        ("content_filter", "", None, None),
        ("unknown", "", None, None),
        ("stop", 42, None, "malformed_response"),
    ],
    ids=["empty", "tools", "refusal", "filter", "unknown", "wire"],
)
def test_http_generation_verdict(provider: str, finish: str, content: object, refusal: str | None, reason: str | None) -> None:
    """Both HTTP boundaries expose the same retry classification before structured parsing."""
    body = _completion_body(content="ok", finish_reason=finish)
    body["choices"][0]["message"] = {"content": content, "refusal": refusal}
    response = _gateway_response(body)
    with pytest.raises(LLMClientError) as caught:
        if provider == "gateway":
            _validate_gateway_success_response(response, usage_required=False)
        else:
            _validate_chat_completion_response(response)
    if reason is None:
        assert not caught.value.retryable
    else:
        assert isinstance(caught.value, llm_module.MalformedGenerationError) and caught.value.retryable
        assert caught.value.reason == reason
