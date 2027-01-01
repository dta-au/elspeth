from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import _build_resume_graph, app
from elspeth.cli_helpers import instantiate_plugins_from_config
from elspeth.core.config import ElspethSettings
from elspeth.core.dag.models import GraphErrorCode, GraphValidationError

_MESSAGE = (
    'The step "protect" checks content, but the rows it rejects go to the same output as the rows that pass '
    '("main"), so it protects nothing. Remove the step if you don\'t need it, or send rejected rows to a separate output '
    "or discard them."
)


@pytest.fixture
def shared_route_settings(tmp_path: Path) -> Path:
    path = tmp_path / "settings.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "sources": {
                    "primary": {
                        "plugin": "csv",
                        "on_success": "rows",
                        "options": {
                            "path": str(tmp_path / "input.csv"),
                            "on_validation_failure": "discard",
                            "schema": {"mode": "observed"},
                        },
                    }
                },
                "transforms": [
                    {
                        "name": "protect",
                        "plugin": "azure_content_safety",
                        "input": "rows",
                        "on_success": "main",
                        "on_error": "main",
                        "options": {
                            "endpoint": "https://job230.cognitiveservices.azure.com",
                            "api_key": "test-key",
                            "fields": "all",
                            "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                            "schema": {"mode": "observed"},
                        },
                    }
                ],
                "sinks": {
                    "main": {
                        "plugin": "json",
                        "on_write_failure": "discard",
                        "options": {
                            "path": str(tmp_path / "output.jsonl"),
                            "format": "jsonl",
                            "schema": {"mode": "observed"},
                        },
                    }
                },
            }
        )
    )
    return path


@pytest.mark.parametrize(
    "arguments",
    [
        ("validate", "--settings"),
        ("run", "--settings", "--dry-run"),
    ],
)
def test_cli_validate_and_run_use_the_shared_graph_rule(shared_route_settings: Path, arguments: tuple[str, ...]) -> None:
    command = [arguments[0], arguments[1], str(shared_route_settings), *arguments[2:]]

    result = CliRunner().invoke(app, command)

    assert result.exit_code == 1
    body = " ".join(line.strip().strip("│").strip() for line in result.output.splitlines() if line.strip())
    assert _MESSAGE in body


def test_cli_validate_treats_append_outputs_with_one_target_as_one_output(
    shared_route_settings: Path,
) -> None:
    document = yaml.safe_load(shared_route_settings.read_text())
    document["transforms"][0]["on_error"] = "errors"
    shared_options = document["sinks"]["main"]["options"]
    shared_options.update(mode="append", collision_policy="append_or_create")
    document["sinks"]["errors"] = {
        "plugin": "json",
        "on_write_failure": "discard",
        "options": dict(shared_options),
    }
    shared_route_settings.write_text(yaml.safe_dump(document))

    result = CliRunner().invoke(app, ["validate", "--settings", str(shared_route_settings)])

    assert result.exit_code == 1
    body = " ".join(line.strip().strip("│").strip() for line in result.output.splitlines() if line.strip())
    assert '"errors" writes to the same place as "main"' in body


def test_resume_graph_uses_the_shared_route_rule(shared_route_settings: Path) -> None:
    settings = ElspethSettings.model_validate(yaml.safe_load(shared_route_settings.read_text()))
    plugins = instantiate_plugins_from_config(settings)

    with pytest.raises(GraphValidationError) as caught:
        _build_resume_graph(settings, plugins)

    assert caught.value.code is GraphErrorCode.CONTENT_PROTECTION_ERROR_ROUTE_SHARES_OUTPUT
    assert str(caught.value) == _MESSAGE
