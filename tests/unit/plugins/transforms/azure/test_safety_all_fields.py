"""Shared row-level guarantees for Azure safety transforms."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event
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
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms.azure.safety_http import _patch_httpx_client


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
