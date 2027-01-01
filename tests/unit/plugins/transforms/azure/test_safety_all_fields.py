"""Shared row-level guarantees for Azure safety transforms."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from threading import Event
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import Mock, patch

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
def test_all_fields_preserves_no_text_row_without_call_and_records_skip(
    plugin_type: type[AzureContentSafety] | type[AzurePromptShield],
) -> None:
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
        assert result.status == "success"
        assert result.row is not None
        assert result.row.to_dict() == {"id": 1, "count": 42}
        assert result.success_reason == {
            "action": "skipped",
            "metadata": {"fields_checked": 0},
            "validation_warnings": [
                "field 'id' not scanned: nothing to check",
                "field 'count' not scanned: nothing to check",
            ],
        }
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
    answers: list[httpx.Response] | None = None,
) -> tuple[TransformResult, list[dict[str, Any]], list[bytes]]:
    ctx = make_context(state_id="state-all-fields")
    with contextmanager(_patch_httpx_client)() as client:
        if answers is None:
            client.post.return_value = _answer(plugin_type, blocked=blocked, status=status)
        else:
            client.post.side_effect = answers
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
        pytest.param("all-plain", 9_999, id="all-plain-below-limit"),
        pytest.param("all-plain", 10_000, id="all-plain-at-limit"),
        pytest.param("all-plain", 10_001, id="all-plain-over-limit"),
        pytest.param("all-plain", 100_000, id="all-plain-one-hundred-thousand"),
        pytest.param("named-plain", 10_001, id="named-plain-over-limit"),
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

    submitted = [_submitted_text(request) for request in requests]
    expected_calls = {9_999: 1, 10_000: 1, 10_001: 2, 100_000: 11}[length]
    expected_text = "k\n" + "x" * (length - 2) if mode == "all-joined" else "x" * length
    assert result.status == "success"
    assert len(submitted) == expected_calls
    assert all(len(text) <= 10_000 for text in submitted)
    assert submitted[0] + "".join(text[1_000:] for text in submitted[1:]) == expected_text


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_long_text_records_one_audited_call_per_part(plugin_type: AzureSafetyTransformType) -> None:
    ctx = make_context(state_id="state-part-audit")
    recorder = cast(Mock, ctx.landscape)
    with contextmanager(_patch_httpx_client)() as client:
        client.post.return_value = _answer(plugin_type)
        transform: AzureSafetyTransform = plugin_type(_azure_options(plugin_type, fields=["subject"]))
        transform.on_start(ctx)
        try:
            result = transform._process_single_with_state(
                make_pipeline_row({"subject": "x" * 19_001}),
                "state-part-audit",
                ctx=ctx,
            )
        finally:
            transform.close()

    assert result.status == "success"
    assert client.post.call_count == 3
    assert recorder.record_call.call_count == 3


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_every_overlap_length_marker_around_each_cut_is_whole_in_one_part(plugin_type: AzureSafetyTransformType) -> None:
    text = "".join(chr(0x10000 + index) for index in range(100_000))

    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"subject": text})

    submitted = [_submitted_text(request) for request in requests]
    ranges = [(text.index(part[0]), text.index(part[0]) + len(part)) for part in submitted]
    assert result.status == "success"
    assert submitted[0] + "".join(part[1_000:] for part in submitted[1:]) == text
    for cut in range(10_000, len(text), 9_000):
        for marker_start in range(cut - 1_000, min(cut + 1, len(text) - 999)):
            marker_end = marker_start + 1_000
            assert any(start <= marker_start and marker_end <= end for start, end in ranges)


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
@pytest.mark.parametrize("bad_part", [1, 2, 3], ids=["first", "middle", "last"])
def test_long_text_stops_at_the_first_bad_part(plugin_type: AzureSafetyTransformType, bad_part: int) -> None:
    answers = [_answer(plugin_type, blocked=index == bad_part) for index in range(1, 4)]

    result, requests, _request_bytes_seen = _run_scan(
        plugin_type,
        {"subject": "x" * 19_001},
        answers=answers,
    )

    assert result.status == "error"
    assert len(requests) == bad_part
    assert result.reason is not None
    assert {key: result.reason[key] for key in ("field", "part_index", "part_count", "part_start", "part_end")} == {
        "field": "subject",
        "part_index": bad_part,
        "part_count": 3,
        "part_start": (bad_part - 1) * 9_000,
        "part_end": min((bad_part - 1) * 9_000 + 10_000, 19_001),
    }


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_long_text_reports_a_middle_part_service_failure(plugin_type: AzureSafetyTransformType) -> None:
    result, requests, _request_bytes_seen = _run_scan(
        plugin_type,
        {"subject": "x" * 19_001},
        answers=[_answer(plugin_type), _answer(plugin_type, status=400), _answer(plugin_type)],
    )

    assert result.status == "error"
    assert len(requests) == 2
    assert result.reason is not None
    assert result.reason["reason"] == "api_error"
    assert result.reason["error_type"] == "http_error"
    assert result.reason["status_code"] == 400
    assert {key: result.reason[key] for key in ("field", "part_index", "part_count", "part_start", "part_end")} == {
        "field": "subject",
        "part_index": 2,
        "part_count": 3,
        "part_start": 9_000,
        "part_end": 19_000,
    }


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_long_text_reports_a_middle_part_malformed_response(plugin_type: AzureSafetyTransformType) -> None:
    result, requests, _request_bytes_seen = _run_scan(
        plugin_type,
        {"subject": "x" * 19_001},
        answers=[_answer(plugin_type), _create_mock_http_response({"unexpectedField": "value"}), _answer(plugin_type)],
    )

    assert result.status == "error"
    assert len(requests) == 2
    assert result.reason is not None
    assert result.reason["reason"] == "api_error"
    assert result.reason["error_type"] == "malformed_response"
    assert {key: result.reason[key] for key in ("field", "part_index", "part_count", "part_start", "part_end")} == {
        "field": "subject",
        "part_index": 2,
        "part_count": 3,
        "part_start": 9_000,
        "part_end": 19_000,
    }


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_many_parts_stop_at_row_timeout_without_resending(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AzureSafetyTransformType,
) -> None:
    transform: AzureSafetyTransform = plugin_type(_azure_options(plugin_type, fields=["subject"]) | {"max_capacity_retry_seconds": 10})
    ctx = make_context(state_id="state-part-timeout")
    transform.on_start(ctx)
    clock = 0.0
    calls = 0
    confirmed: list[dict[str, object]] = []

    def confirm(_limit: RowTimeLimit, outcome: TransformResult) -> TransformResult:
        assert outcome.reason is not None
        confirmed.append(dict(outcome.reason))
        return outcome

    def analyze(*_args: object, **_kwargs: object) -> None:
        nonlocal calls, clock
        calls += 1
        if calls == 5:
            clock = 11.0
        return None

    monkeypatch.setattr("elspeth.plugins.transforms.azure.base.time.monotonic", lambda: clock)
    monkeypatch.setattr(transform, "_analyze_field_with_capacity_retry", analyze)
    monkeypatch.setattr(RowTimeLimit, "confirm", confirm)
    try:
        result = transform._process_single_with_state(
            make_pipeline_row({"subject": "x" * 100_000}),
            "state-part-timeout",
            ctx=ctx,
        )
    finally:
        transform.close()

    assert result.status == "error"
    assert not result.retryable
    assert calls == 5
    assert result.reason is not None
    assert result.reason["reason"] == "retry_timeout"
    assert result.reason["error_type"] == "row_deadline_exceeded"
    assert confirmed == [result.reason]
    assert {key: result.reason[key] for key in ("field", "part_index", "part_count", "part_start", "part_end")} == {
        "field": "subject",
        "part_index": 6,
        "part_count": 11,
        "part_start": 45_000,
        "part_end": 55_000,
    }


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_long_text_capacity_limit_is_confirmed_with_its_position(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AzureSafetyTransformType,
) -> None:
    transform: AzureSafetyTransform = plugin_type(_azure_options(plugin_type, fields=["subject"]))
    ctx = make_context(state_id="state-part-capacity")
    transform.on_start(ctx)
    confirmed: list[dict[str, object]] = []

    def capacity_timeout(*_args: object, limit: RowTimeLimit, **_kwargs: object) -> TransformResult:
        return transform._capacity_retry_timeout_result(CapacityError(429, "capacity"), limit)

    def confirm(_limit: RowTimeLimit, outcome: TransformResult) -> TransformResult:
        assert outcome.reason is not None
        confirmed.append(dict(outcome.reason))
        return outcome

    monkeypatch.setattr(transform, "_analyze_field_with_capacity_retry", capacity_timeout)
    monkeypatch.setattr(RowTimeLimit, "confirm", confirm)
    try:
        result = transform._process_single_with_state(
            make_pipeline_row({"subject": "x" * 19_001}),
            "state-part-capacity",
            ctx=ctx,
        )
    finally:
        transform.close()

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "retry_timeout"
    assert confirmed == [result.reason]


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_non_bmp_code_points_are_partitioned_without_change(plugin_type: AzureSafetyTransformType) -> None:
    text = "\U00010000" * 10_001

    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"subject": text})

    submitted = [_submitted_text(request) for request in requests]
    assert len(text) == 10_001
    assert result.status == "success"
    assert [len(part) for part in submitted] == [10_000, 1_001]
    assert submitted[0] + submitted[1][1_000:] == text


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_later_long_field_is_checked_after_the_earlier_field(plugin_type: AzureSafetyTransformType) -> None:
    result, requests, _request_bytes_seen = _run_scan(
        plugin_type,
        {"first": "fine", "second": "x" * 10_001},
    )

    assert result.status == "success"
    assert [_submitted_text(request) for request in requests] == ["fine", "x" * 10_000, "x" * 1_001]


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
def test_long_text_is_absent_from_result_and_logs(
    plugin_type: AzureSafetyTransformType,
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = "synthetic-sensitive-canary"
    text = marker + "x" * 10_001

    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"subject": text})

    assert len(requests) == 2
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
        "field 'count' not scanned: nothing to check",
        "field 'day' not scanned: its value is no text (actual_type=date)",
        "field 'nothing' not scanned: nothing to check",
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
def test_container_without_nonempty_text_has_no_call_and_records_omission(
    plugin_type: AzureSafetyTransformType,
    value: object,
) -> None:
    result, requests, _request_bytes_seen = _run_scan(plugin_type, {"safe": "text", "empty": value})

    assert [_submitted_text(request) for request in requests] == ["text"]
    assert _warnings(result) == ["field 'empty' not scanned: nothing to check"]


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
            [b'{"text":"one"}'],
            id="content-safety",
        ),
        pytest.param(
            AzurePromptShield,
            [
                b'{"userPrompt":"one","documents":["one"]}',
            ],
            id="prompt-shield",
        ),
    ],
)
def test_real_text_request_body_stays_byte_identical_while_no_text_is_omitted(
    plugin_type: AzureSafetyTransformType,
    expected_bytes: list[bytes],
) -> None:
    result, requests, request_bytes_seen = _run_scan(plugin_type, {"first": "one", "second": "", "count": 2})

    assert result.status == "success"
    assert len(requests) == 1
    assert request_bytes_seen == expected_bytes
