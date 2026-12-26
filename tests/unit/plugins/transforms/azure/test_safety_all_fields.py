"""Shared row-level guarantees for Azure safety transforms."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from threading import Event
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import CallType, TransformResult
from elspeth.contracts.errors import CapacityError, PluginRetryableError
from elspeth.plugins.infrastructure.batching.ports import CollectorOutputPort
from elspeth.plugins.infrastructure.row_time_limit import RowTimeLimit
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety
from elspeth.plugins.transforms.azure.document_intelligence import AzureDocumentIntelligence
from elspeth.plugins.transforms.azure.prompt_shield import AzurePromptShield
from elspeth.plugins.transforms.keyword_filter import KeywordFilter
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms.azure.safety_http import (
    _create_mock_http_response,
    _patch_httpx_client,
)


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_all_fields_rejects_row_with_no_scannable_text(plugin_type: type[AzureContentSafety] | type[AzurePromptShield]) -> None:
    """A security control cannot validate a row without analyzing any field."""
    options: dict[str, Any] = {
        "endpoint": "https://test.cognitiveservices.azure.com",
        "api_key": "test-key",
        "fields": "all",
        "schema": {"mode": "observed"},
    }
    if plugin_type is AzureContentSafety:
        options["thresholds"] = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}

    transform = plugin_type(options)
    collector = CollectorOutputPort()
    ctx = make_context()
    transform.on_start(ctx)
    transform.connect_output(collector, max_pending=1)

    try:
        with patch.object(transform, "_get_http_client", side_effect=AssertionError("unexpected Azure request")) as get_client:
            transform.accept(make_pipeline_row({"id": 1, "count": 42}), ctx)
            transform.flush_batch_processing(timeout=10.0)
            get_client.assert_not_called()

        assert len(collector.results) == 1
        _, result, _ = collector.results[0]
        assert isinstance(result, TransformResult)
        assert result.status == "error"
        assert result.reason == {"reason": "no_scannable_fields"}
    finally:
        transform.close()


@contextmanager
def _started(plugin_type: type[AzureContentSafety] | type[AzurePromptShield], answer: Any) -> Iterator[tuple[Any, Any]]:
    options: dict[str, Any] = {
        "endpoint": "https://test.cognitiveservices.azure.com",
        "api_key": "test-key",
        "fields": ["content"],
        "schema": {"mode": "observed"},
    }
    if plugin_type is AzureContentSafety:
        options["thresholds"] = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}
    ctx = make_context()
    with contextmanager(_patch_httpx_client)() as client:
        client.post.side_effect = [answer]
        transform = plugin_type(options)
        transform.on_start(ctx)
        yield transform, ctx


def _process(plugin_type: type[AzureContentSafety] | type[AzurePromptShield], answer: Any) -> TransformResult:
    with _started(plugin_type, answer) as (transform, ctx):
        return transform._process_single_with_state(make_pipeline_row({"content": "text"}), "test-state-id", ctx=ctx)


@pytest.mark.parametrize("fields", [["https://b.example/x"], ["https://b.example/x", "https://c.example/y"]])
@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_reason_of_a_redirect_has_no_target(plugin_type: type[AzureContentSafety] | type[AzurePromptShield], fields: list[str]) -> None:
    result = _process(plugin_type, httpx.Response(302, headers=[("location", value) for value in fields]))
    assert result.reason == {
        "reason": "api_error",
        "error_type": "http_error",
        "status_code": 302,
        "message": "HTTP 302: redirects are not followed",
    }
    assert result.retryable is False


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_error_text_has_the_recorded_address(plugin_type: type[AzureContentSafety] | type[AzurePromptShield]) -> None:
    with pytest.raises(PluginRetryableError) as error:
        _process(plugin_type, httpx.ReadError("line b'x: https://u:canary-value@c.example/a'"))
    assert "https://c.example/a" in str(error.value) and "canary-value" not in str(error.value)


@pytest.mark.parametrize("network_retry_deadline", [None, 0.0])
def test_analyze_error_text_has_the_recorded_address(network_retry_deadline: float | None) -> None:
    transform = AzureDocumentIntelligence.__new__(AzureDocumentIntelligence)
    transform._shutdown = Event()
    limit = RowTimeLimit(lambda: 0.0, session=None, state_id="test-state-id", call_type=CallType.HTTP)

    def fail() -> None:
        raise httpx.ReadError("line b'x: https://u:canary-value@c.example/a'")

    with pytest.raises(PluginRetryableError) as error:
        transform._http_call_with_capacity_retry(
            fail, deadline=1.0, limit=limit, error_type="submit", network_retry_deadline=network_retry_deadline
        )
    assert "https://c.example/a" in str(error.value) and "canary-value" not in str(error.value)


@pytest.mark.parametrize("status", [400, 429])
@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_text_of_an_error_answer_has_the_recorded_address(
    plugin_type: type[AzureContentSafety] | type[AzurePromptShield], status: int
) -> None:
    answer = httpx.Response(status, extensions={"reason_phrase": b"see https://u:canary-value@c.example/a"})
    with _started(plugin_type, answer) as (transform, ctx):
        if status == 400:
            text = transform._analyze_field_once("text", "content", "test-state-id", ctx=ctx).reason["message"]
        else:
            # The row's reason has this text when the time for retries is over.
            with pytest.raises(CapacityError) as error:
                transform._analyze_field_once("text", "content", "test-state-id", ctx=ctx)
            text = str(error.value)
    assert "https://c.example/a" in text and "canary-value" not in text


type AzureSafetyTransform = AzureContentSafety | AzurePromptShield
type AzureSafetyTransformType = type[AzureContentSafety] | type[AzurePromptShield]

_CONTENT_SAFE = {
    "categoriesAnalysis": [
        {"category": "Hate", "severity": 0},
        {"category": "Violence", "severity": 0},
        {"category": "Sexual", "severity": 0},
        {"category": "SelfHarm", "severity": 0},
    ]
}
_CONTENT_BLOCKED = {
    "categoriesAnalysis": [
        {"category": "Hate", "severity": 4},
        {"category": "Violence", "severity": 0},
        {"category": "Sexual", "severity": 0},
        {"category": "SelfHarm", "severity": 0},
    ]
}
_SHIELD_SAFE = {
    "userPromptAnalysis": {"attackDetected": False},
    "documentsAnalysis": [{"attackDetected": False}],
}
_SHIELD_BLOCKED = {
    "userPromptAnalysis": {"attackDetected": True},
    "documentsAnalysis": [{"attackDetected": True}],
}


def _azure_options(
    plugin_type: AzureSafetyTransformType,
    *,
    fields: str | list[str] = "all",
    analysis_type: str = "both",
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "endpoint": "https://test.cognitiveservices.azure.com",
        "api_key": "test-key",
        "fields": fields,
        "schema": {"mode": "observed"},
    }
    if plugin_type is AzureContentSafety:
        options["thresholds"] = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}
    else:
        options["analysis_type"] = analysis_type
    return options


def _answer(plugin_type: AzureSafetyTransformType, *, blocked: bool = False, status: int = 200) -> httpx.Response:
    if status != 200:
        return httpx.Response(status)
    if plugin_type is AzureContentSafety:
        return _create_mock_http_response(_CONTENT_BLOCKED if blocked else _CONTENT_SAFE)
    return _create_mock_http_response(_SHIELD_BLOCKED if blocked else _SHIELD_SAFE)


def _request_bytes(request_call: Any) -> bytes:
    return httpx.Request("POST", request_call.args[0], json=request_call.kwargs["json"]).content


def _submitted_text(request_body: dict[str, Any]) -> str:
    if "text" in request_body:
        return request_body["text"]
    user_prompt = request_body["userPrompt"]
    if user_prompt:
        return user_prompt
    [document] = request_body["documents"]
    return document


def _run_scan(
    plugin_type: AzureSafetyTransformType,
    row: dict[str, object],
    *,
    fields: str | list[str] = "all",
    analysis_type: str = "both",
    blocked: bool = False,
    status: int = 200,
) -> tuple[TransformResult, list[dict[str, Any]], list[bytes]]:
    ctx = make_context(state_id="state-all-fields")
    with contextmanager(_patch_httpx_client)() as client:
        client.post.return_value = _answer(plugin_type, blocked=blocked, status=status)
        transform: AzureSafetyTransform = plugin_type(_azure_options(plugin_type, fields=fields, analysis_type=analysis_type))
        transform.on_start(ctx)
        try:
            result = transform._process_single_with_state(
                make_pipeline_row(row),
                "state-all-fields",
                ctx=ctx,
            )
            requests = [request_call.kwargs["json"] for request_call in client.post.call_args_list]
            request_bytes = [_request_bytes(request_call) for request_call in client.post.call_args_list]
        finally:
            transform.close()
    return result, requests, request_bytes


def _warnings(result: TransformResult) -> list[str]:
    assert result.status == "success"
    assert result.success_reason is not None
    return result.success_reason.get("validation_warnings", [])


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param({"title": "one", "body": "two"}, "body\ntwo\ntitle\none", id="object"),
        pytest.param({"b": "c", 1: "a"}, "a\nb\nc", id="object-with-a-key-that-is-no-text"),
        pytest.param(["one", "two"], "one\ntwo", id="list"),
        pytest.param([{"a": "one"}, {"b": "two"}], "a\none\nb\ntwo", id="list-of-objects"),
    ],
)
def test_all_mode_sends_one_joined_text_for_each_object_or_list(
    plugin_type: AzureSafetyTransformType,
    value: object,
    expected: str,
) -> None:
    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"subject": value})

    assert result.status == "success"
    assert [_submitted_text(request) for request in requests] == [expected]


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_all_mode_preserves_top_level_field_order(plugin_type: AzureSafetyTransformType) -> None:
    row = {
        "object": {"a": "one"},
        "list": ["two", "three"],
        "objects": [{"b": "four"}],
    }

    result, requests, _request_bytes_seen = _run_scan(plugin_type, row)

    assert result.status == "success"
    assert [_submitted_text(request) for request in requests] == ["a\none", "two\nthree", "b\nfour"]


@pytest.mark.parametrize(
    ("analysis_type", "expected"),
    [
        pytest.param("both", {"userPrompt": "a\none", "documents": ["a\none"]}, id="both"),
        pytest.param("user_prompt", {"userPrompt": "a\none", "documents": []}, id="user-prompt"),
        pytest.param("document", {"userPrompt": "", "documents": ["a\none"]}, id="document"),
    ],
)
def test_prompt_shield_joined_text_request_body(analysis_type: str, expected: dict[str, object]) -> None:
    result, requests, _request_bytes_seen = _run_scan(
        AzurePromptShield,
        {"subject": {"a": "one"}},
        analysis_type=analysis_type,
    )

    assert result.status == "success"
    assert requests == [expected]


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_finding_in_joined_text_names_top_level_field(plugin_type: AzureSafetyTransformType) -> None:
    result, requests, _request_bytes_seen = _run_scan(
        plugin_type,
        {"subject": {"nested": "blocked"}},
        blocked=True,
    )

    assert len(requests) == 1
    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["field"] == "subject"


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_finding_in_a_middle_field_ends_the_row(plugin_type: AzureSafetyTransformType) -> None:
    row = {"first": "one", "second": "two", "third": "three"}
    ctx = make_context(state_id="state-middle-field")
    with contextmanager(_patch_httpx_client)() as client:
        client.post.side_effect = [_answer(plugin_type), _answer(plugin_type, blocked=True), _answer(plugin_type)]
        transform: AzureSafetyTransform = plugin_type(_azure_options(plugin_type))
        transform.on_start(ctx)
        try:
            result = transform._process_single_with_state(make_pipeline_row(row), "state-middle-field", ctx=ctx)
            texts = [_submitted_text(request_call.kwargs["json"]) for request_call in client.post.call_args_list]
        finally:
            transform.close()

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["field"] == "second"
    assert texts == ["one", "two"]


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
@pytest.mark.parametrize(
    ("mode", "length"),
    [
        pytest.param("all-plain", 10_000, id="all-plain-at-limit"),
        pytest.param("all-plain", 10_001, id="all-plain-over-limit"),
        pytest.param("named-plain", 10_000, id="named-plain-at-limit"),
        pytest.param("named-plain", 10_001, id="named-plain-over-limit"),
        pytest.param("all-joined", 10_000, id="all-joined-at-limit"),
        pytest.param("all-joined", 10_001, id="all-joined-over-limit"),
    ],
)
def test_text_length_boundary(plugin_type: AzureSafetyTransformType, mode: str, length: int) -> None:
    if mode == "all-joined":
        row: dict[str, object] = {"subject": {"k": "x" * (length - 2)}}
        fields: str | list[str] = "all"
    else:
        row = {"subject": "x" * length}
        fields = ["subject"] if mode == "named-plain" else "all"

    result, requests, _request_bytes_seen = _run_scan(plugin_type, row, fields=fields)

    if length == 10_000:
        assert result.status == "success"
        assert len(requests) == 1
        assert len(_submitted_text(requests[0])) == 10_000
    else:
        assert result.status == "error"
        assert result.reason == {
            "reason": "invalid_input",
            "field": "subject",
            "error_type": "field_too_long",
            "field_length": 10_001,
        }
        assert result.retryable is False
        assert requests == []


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_ten_thousand_non_bmp_code_points_pass(plugin_type: AzureSafetyTransformType) -> None:
    text = "\U00010000" * 10_000

    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"subject": text})

    assert len(text) == 10_000
    assert result.status == "success"
    assert [_submitted_text(request) for request in requests] == [text]


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_later_overlong_field_prevents_every_call(plugin_type: AzureSafetyTransformType) -> None:
    result, requests, _request_bytes_seen = _run_scan(
        plugin_type,
        {"first": "fine", "second": "x" * 10_001},
    )

    assert result.reason == {
        "reason": "invalid_input",
        "field": "second",
        "error_type": "field_too_long",
        "field_length": 10_001,
    }
    assert requests == []


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_service_400_ends_only_the_row(plugin_type: AzureSafetyTransformType) -> None:
    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"subject": "within limit"}, status=400)

    assert len(requests) == 1
    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "api_error"
    assert result.reason["status_code"] == 400
    assert result.retryable is False


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_overlong_text_is_absent_from_result_and_logs(
    plugin_type: AzureSafetyTransformType,
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = "synthetic-sensitive-canary"
    text = marker + "x" * 10_001

    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"subject": text})

    assert requests == []
    assert marker not in str(result.reason)
    assert marker not in str(result.success_reason)
    assert marker not in caplog.text


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_unscanned_values_keep_one_warning_per_top_level_field(plugin_type: AzureSafetyTransformType) -> None:
    result, requests, _request_bytes_seen = _run_scan(
        plugin_type,
        {
            "safe": "text",
            "count": 7,
            "day": date(2026, 12, 27),
            "nothing": None,
            "object": {"blob": b"bytes"},
        },
    )

    assert [_submitted_text(request) for request in requests] == ["text", "blob"]
    assert _warnings(result) == [
        "field 'count' not scanned: its value is no text (actual_type=int)",
        "field 'day' not scanned: its value is no text (actual_type=date)",
        "field 'nothing' not scanned: its value is no text (actual_type=NoneType)",
        "field 'object' not scanned: a value inside it is no text (actual_type=bytes)",
    ]


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(MappingProxyType({1: 2, 3: 4}), id="object-with-numbers-only"),
        pytest.param(["", ""], id="list-with-empty-strings-only"),
        pytest.param(MappingProxyType({"": ""}), id="object-with-empty-strings-only"),
    ],
)
def test_container_without_nonempty_text_has_no_call_or_warning(
    plugin_type: AzureSafetyTransformType,
    value: object,
) -> None:
    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"safe": "text", "empty": value})

    assert [_submitted_text(request) for request in requests] == ["text"]
    assert _warnings(result) == []


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_keyword_filter_keeps_adjacent_strings_separate_while_azure_joins_them(
    plugin_type: AzureSafetyTransformType,
) -> None:
    row = make_pipeline_row({"subject": ["sec", "ret"]})
    keyword = KeywordFilter(
        {
            "fields": "all",
            "blocked_patterns": ["sec\\nret"],
            "schema": {"mode": "observed"},
        }
    )

    keyword_result = keyword.process(row, make_context())
    azure_result, requests, _request_bytes_seen = _run_scan(plugin_type, row.to_dict())

    assert keyword_result.status == "success"
    assert azure_result.status == "success"
    assert [_submitted_text(request) for request in requests] == ["sec\nret"]


@pytest.mark.parametrize(
    ("plugin_type", "expected_bytes"),
    [
        pytest.param(
            AzureContentSafety,
            [b'{"text":"one"}', b'{"text":""}'],
            id="content-safety",
        ),
        pytest.param(
            AzurePromptShield,
            [
                b'{"userPrompt":"one","documents":["one"]}',
                b'{"userPrompt":"","documents":[""]}',
            ],
            id="prompt-shield",
        ),
    ],
)
def test_flat_row_request_bodies_stay_byte_identical(
    plugin_type: AzureSafetyTransformType,
    expected_bytes: list[bytes],
) -> None:
    result, requests, request_bytes_seen = _run_scan(plugin_type, {"first": "one", "second": "", "count": 2})

    assert result.status == "success"
    assert len(requests) == 2
    assert request_bytes_seen == expected_bytes
