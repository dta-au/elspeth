"""CLI secret expansion follows exact paths declared by registered plugins."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from elspeth.config_loading import declared_cli_secret_env_paths


def _nested_option(path: tuple[str, ...]) -> dict[str, object]:
    value: object = "${DECLARED_VALUE}"
    for segment in reversed(path):
        value = {segment: value}
    assert type(value) is dict
    return value


@pytest.mark.parametrize(
    ("section", "position", "plugin", "secret_path"),
    (
        ("transforms", 0, "aws_textract_document_analysis", ("aws_secret_access_key",)),
        ("transforms", 0, "aws_textract_inline_analysis", ("aws_session_token",)),
        ("transforms", 0, "azure_ai_search", ("api_key",)),
        ("transforms", 0, "web_scrape", ("auth", "credential")),
        ("sources", "input", "azure_blob", ("connection_string",)),
        ("sources", "input", "dataverse", ("auth", "client_secret")),
        ("sinks", "output", "database", ("url",)),
        ("sinks", "output", "power_automate", ("auth", "trigger_url_secret")),
    ),
)
def test_declared_plugin_secret_path_is_routed_to_the_recorded_reader(
    tmp_path: Path,
    section: str,
    position: str | int,
    plugin: str,
    secret_path: tuple[str, ...],
) -> None:
    entry = {"plugin": plugin, "options": _nested_option(secret_path)}
    section_value: object = [entry] if type(position) is int else {position: entry}
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump({section: section_value}), encoding="utf-8")

    paths = declared_cli_secret_env_paths(settings)

    assert (section, position, "options", *secret_path) in paths
