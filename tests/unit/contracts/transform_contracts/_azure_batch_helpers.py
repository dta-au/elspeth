# tests/unit/contracts/transform_contracts/_azure_batch_helpers.py
"""Shared helpers for Azure batch transform contract tests.

Three Azure transform contract test files (content_safety, prompt_shield,
multi_query) share the same BatchTransformMixin contract surface. The
generic plumbing — submit a row, wait for the OutputPort, collect a single
TransformResult — was triplicated. This module hosts the common helpers.

Per-service response shape factories deliberately remain in their respective
test files because they encode each Azure service's distinct contract
surface (severity threshold / dual attack types / JSON parse failure). Do
not move them here.

Leading underscore on the module name marks it as a test-internal helper
(pytest will not collect it as a test module).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from elspeth.contracts import TransformResult
from elspeth.plugins.infrastructure.batching.mixin import BatchTransformMixin
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_streaming_response

from .test_batch_transform_protocol import CollectingOutputPort

if TYPE_CHECKING:
    from elspeth.contracts.plugin_context import PluginContext


@dataclass(slots=True)
class AzureBatchResponse:
    """Serve a fresh, unread JSON response for every row and retry."""

    data: dict[str, Any]
    status_code: int = 200

    def set_response(self, data: dict[str, Any], *, status_code: int = 200) -> None:
        self.data = data
        self.status_code = status_code

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return make_streaming_response(
            self.status_code,
            body=json.dumps(self.data).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )


def mock_azure_http(monkeypatch: pytest.MonkeyPatch, default_data: dict[str, Any]) -> AzureBatchResponse:
    """Keep HTTPX request construction and streaming, replacing only network I/O."""
    response = AzureBatchResponse(default_data)
    transport = httpx.MockTransport(response.handle_request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", transport.handle_request)
    return response


def submit_and_collect_single_result(
    started_transform: BatchTransformMixin,
    row_data: dict[str, Any],
    ctx: PluginContext,
    output_port: CollectingOutputPort,
) -> TransformResult:
    """Submit one row through a started batch transform, return the single result.

    Wraps the common pattern: ``accept(row, ctx)`` then wait on the OutputPort
    for exactly one result, asserting both arrival and shape (one
    ``TransformResult`` tuple). Used by Azure batch contract tests that
    exercise per-service response handling on a single submission.
    """
    started_transform.accept(make_pipeline_row(row_data), ctx)

    arrived = output_port.wait_for_results(1, timeout=10.0)
    assert arrived, "Result did not arrive via OutputPort within timeout"

    results = output_port.get_results()
    assert len(results) == 1
    _token, result, _state_id = results[0]
    assert isinstance(result, TransformResult)
    return result
