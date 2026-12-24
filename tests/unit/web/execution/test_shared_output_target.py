"""Web validation and the planner's repair advice for two outputs with one path."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretBytes

from elspeth.core.dag.models import GraphErrorCode
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.config import WebSettings
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool


def _output(name: str, **options: Any) -> OutputSpec:
    base = {"path": "outputs/rows.jsonl", "format": "jsonl", "schema": {"mode": "observed"}}
    return OutputSpec(name=name, plugin="json", options={**base, **options}, on_write_failure="discard")


def _state(tmp_path: Path, *outputs: OutputSpec) -> CompositionState:
    blobs = tmp_path / "blobs" / "test-session"
    blobs.mkdir(parents=True, exist_ok=True)
    (blobs / "input.csv").write_text("name\nAda\n", encoding="utf-8")
    options = {"path": str(blobs / "input.csv"), "schema": {"mode": "observed"}}
    sources = {
        f"from_{name}": SourceSpec(plugin="csv", on_success=name, options=options, on_validation_failure="discard")
        for name in ("first", "second")
    }
    return CompositionState(sources=sources, nodes=(), edges=(), outputs=outputs, metadata=PipelineMetadata(), version=1)


def _validate(tmp_path: Path, state: CompositionState) -> Any:
    settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=10,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=5,
        composer_timeout_seconds=30.0,
        composer_rate_limit_per_minute=60,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
    )
    return validate_pipeline_for_trained_operator(state, settings, yaml_generator, session_id="test-session")


_REPAIRS = {
    "own path": {"path": "outputs/other.jsonl", "mode": "write", "collision_policy": "fail_if_exists"},
    "append": {"mode": "append", "collision_policy": "append_or_create"},
    "auto_increment": {"mode": "write", "collision_policy": "auto_increment"},
}


@pytest.mark.parametrize("repair", _REPAIRS)
def test_web_refuses_one_path_for_two_outputs_and_each_named_repair_clears_it(tmp_path: Path, repair: str) -> None:
    taken = {"mode": "write", "collision_policy": "fail_if_exists"}
    refused = _state(tmp_path, _output("first", **taken), _output("second", **taken))
    result = _validate(tmp_path, refused)
    assert not result.is_valid
    (error,) = result.errors
    assert error.component_id == "second"
    assert error.component_type == "sink"
    assert "Outputs 'first', 'second' write to the same target" in error.message

    first = taken if repair == "own path" else _REPAIRS[repair]
    repaired = replace(refused, outputs=(_output("first", **first), _output("second", **_REPAIRS[repair])))
    assert _validate(tmp_path, repaired).is_valid


def test_the_refusal_carries_its_code_to_the_planner_and_the_code_gives_the_advice(tmp_path: Path) -> None:
    taken = {"mode": "write", "collision_policy": "fail_if_exists"}
    state = _state(tmp_path, _output("first", **taken), _output("second", **taken))
    result = _validate(tmp_path, state)
    code = GraphErrorCode.OUTPUTS_SHARE_WRITE_TARGET.value
    assert [error.error_code for error in result.errors] == [code]

    preview = execute_tool("preview_pipeline", {}, state, _mock_catalog(), runtime_preflight=lambda _state: result).to_dict()
    assert [error["error_code"] for error in preview["runtime_preflight"]["errors"]] == [code]

    advice = explain_validation_code(code)
    assert advice is not None
    explanation, fix = advice
    assert "same file or object" in explanation
    assert "its own options.path" in fix
    assert "collision_policy='append_or_create'" in fix
    explained = execute_tool("explain_validation_error", {"error_text": code}, state, _mock_catalog()).data
    assert (explained["error_code"], explained["explanation"], explained["suggested_fix"]) == (code, explanation, fix)
