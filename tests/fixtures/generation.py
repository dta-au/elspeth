"""Run a real OpenRouter transform against controlled HTTP responses."""

from pathlib import Path
from typing import Any

import httpx

from elspeth.cli_helpers import instantiate_plugins_from_config
from elspeth.core.config import ElspethSettings, RetrySettings, SinkSettings, SourceSettings, TransformSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.engine.orchestrator import PipelineConfig


def completion(content: str, *, finish_reason: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "openai/gpt-5",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        },
    )


def generation_settings(tmp_path: Path, *, queries: int = 0, pool_size: int = 1, budget: int | None = 2) -> ElspethSettings:
    source = tmp_path / "input.csv"
    fields = [f"text{i}" for i in range(queries)] if queries else ["text"]
    values = [f"item{i}" for i in range(queries)] if queries else ["sample"]
    source.write_text(",".join(fields) + "\n" + ",".join(values) + "\n")
    output_fields = [{"suffix": "score", "type": "integer"}]
    options: dict[str, Any] = {
        "provider": "openrouter",
        "model": "openai/gpt-5",
        "api_key": "test-key",
        "required_input_fields": fields,
        "schema": {"mode": "observed"},
    }
    if queries:
        options["prompt_template"] = "Score {{ row.item }}"
        options["pool_size"] = pool_size
        options["queries"] = {f"q{i}": {"input_fields": {"item": field}, "output_fields": output_fields} for i, field in enumerate(fields)}
    else:
        options["prompt_template"] = "Score {{ row.text }}"
        options["output_fields"] = output_fields
    return ElspethSettings(
        sources={
            "primary": SourceSettings(
                plugin="csv",
                on_success="rows",
                options={
                    "path": str(source),
                    "on_validation_failure": "discard",
                    "schema": {"mode": "fixed", "fields": [f"{field}: str" for field in fields]},
                },
            )
        },
        transforms=[
            TransformSettings(name="classify", plugin="llm", input="rows", on_success="output", on_error="discard", options=options)
        ],
        sinks={
            "output": SinkSettings(
                plugin="json", on_write_failure="discard", options={"path": str(tmp_path / "output.json"), "schema": {"mode": "observed"}}
            )
        },
        retry=RetrySettings() if budget is None else RetrySettings(max_attempts=budget),
    )


def generation_pipeline(settings: ElspethSettings) -> tuple[ExecutionGraph, PipelineConfig]:
    plugins = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=plugins.sources,
        source_settings_map=plugins.source_settings_map,
        transforms=plugins.transforms,
        sinks=plugins.sinks,
    )
    config = PipelineConfig(sources=plugins.sources, transforms=[item.plugin for item in plugins.transforms], sinks=plugins.sinks)
    return graph, config
