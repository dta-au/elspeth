"""Azure safety long-text slices and service errors through the real engine.

The production-path shape follows
``test_transform_failure_counts.test_one_failed_row_among_rows_that_completed_the_transform_counts_once``:
a three-row ``ListSource`` feeds one transform, its named ``on_error`` sink,
and a normal output sink through ``ExecutionGraph.from_plugin_instances``.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from elspeth.contracts import RunStatus
from elspeth.core.config import SourceSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety
from elspeth.plugins.transforms.azure.prompt_shield import AzurePromptShield
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.factories import wire_transforms
from tests.fixtures.plugins import CollectSink, ListSource
from tests.unit.plugins.transforms.azure.safety_http import (
    _create_mock_http_response,
    _patch_httpx_client,
)

type AzureSafetyTransformType = type[AzureContentSafety] | type[AzurePromptShield]


def _options(plugin_type: AzureSafetyTransformType) -> dict[str, object]:
    options: dict[str, object] = {
        "endpoint": "https://test.cognitiveservices.azure.com",
        "api_key": "test-key",
        "fields": ["text"],
        "schema": {"mode": "observed"},
    }
    if plugin_type is AzureContentSafety:
        options["thresholds"] = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}
    return options


def _safe_answer(plugin_type: AzureSafetyTransformType) -> httpx.Response:
    if plugin_type is AzureContentSafety:
        return _create_mock_http_response(
            {
                "categoriesAnalysis": [
                    {"category": "Hate", "severity": 0},
                    {"category": "Violence", "severity": 0},
                    {"category": "Sexual", "severity": 0},
                    {"category": "SelfHarm", "severity": 0},
                ]
            }
        )
    return _create_mock_http_response(
        {
            "userPromptAnalysis": {"attackDetected": False},
            "documentsAnalysis": [{"attackDetected": False}],
        }
    )


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_long_middle_row_is_checked_in_slices_and_run_finishes(
    tmp_path: Path,
    plugin_type: AzureSafetyTransformType,
) -> None:
    rows = [
        {"id": 1, "text": "first"},
        {"id": 2, "text": "x" * 10_001},
        {"id": 3, "text": "third"},
    ]
    source = ListSource(rows, on_success="primary_out")
    transform = plugin_type(_options(plugin_type))
    transform.on_error = "quarantine"
    output = CollectSink("output")
    quarantine = CollectSink("quarantine")
    wired = wire_transforms([as_transform(transform)], source_connection="primary_out", final_sink="output")
    sinks = {"output": output, "quarantine": quarantine}
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(transform)],
        sinks={name: as_sink(sink) for name, sink in sinks.items()},
        sink_effect_modes={"output": "write", "quarantine": "write"},
    )
    graph = ExecutionGraph.from_plugin_instances(
        sources=config.sources,
        source_settings_map={"primary": SourceSettings(plugin=source.name, on_success="primary_out", options={})},
        transforms=wired,
        sinks=config.sinks,
        aggregations={},
        gates=[],
    )
    database = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        with contextmanager(_patch_httpx_client)() as client:
            client.post.return_value = _safe_answer(plugin_type)
            result = Orchestrator(database).run(
                config,
                graph=graph,
                payload_store=FilesystemPayloadStore(tmp_path / "payloads"),
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            submitted = [request_call.kwargs["json"] for request_call in client.post.call_args_list]
    finally:
        database.close()

    assert result.status is RunStatus.COMPLETED
    assert output.results == rows
    assert quarantine.results == []
    assert len(submitted) == 4
    if plugin_type is AzureContentSafety:
        texts = [str(body["text"]) for body in submitted]
    else:
        texts = [str(body["userPrompt"]) for body in submitted]
    long_parts = [text for text in texts if set(text) == {"x"}]
    assert sorted(text for text in texts if text not in long_parts) == ["first", "third"]
    assert [len(text) for text in long_parts] == [10_000, 1_001]


@pytest.mark.parametrize("plugin_type", [AzureContentSafety, AzurePromptShield])
def test_service_400_uses_error_route_and_later_row_finishes(
    tmp_path: Path,
    plugin_type: AzureSafetyTransformType,
) -> None:
    rows = [
        {"id": 1, "text": "first"},
        {"id": 2, "text": "second"},
        {"id": 3, "text": "third"},
    ]
    source = ListSource(rows, on_success="primary_out")
    transform = plugin_type(_options(plugin_type))
    transform.on_error = "quarantine"
    output = CollectSink("output")
    quarantine = CollectSink("quarantine")
    wired = wire_transforms([as_transform(transform)], source_connection="primary_out", final_sink="output")
    sinks = {"output": output, "quarantine": quarantine}
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(transform)],
        sinks={name: as_sink(sink) for name, sink in sinks.items()},
        sink_effect_modes={"output": "write", "quarantine": "write"},
    )
    graph = ExecutionGraph.from_plugin_instances(
        sources=config.sources,
        source_settings_map={"primary": SourceSettings(plugin=source.name, on_success="primary_out", options={})},
        transforms=wired,
        sinks=config.sinks,
        aggregations={},
        gates=[],
    )
    database = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        with contextmanager(_patch_httpx_client)() as client:
            # By text, not by order: rows are checked in parallel.
            def answer(_url: str, *, json: dict[str, object], **_kwargs: object) -> httpx.Response:
                return httpx.Response(400) if "second" in json.values() else _safe_answer(plugin_type)

            client.post.side_effect = answer
            result = Orchestrator(database).run(
                config,
                graph=graph,
                payload_store=FilesystemPayloadStore(tmp_path / "payloads"),
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            submitted = [request_call.kwargs["json"] for request_call in client.post.call_args_list]
    finally:
        database.close()

    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert output.results == [rows[0], rows[2]]
    assert quarantine.results == [rows[1]]
    assert len(submitted) == 3
