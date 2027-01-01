"""CLI secret expansion follows exact paths declared by registered plugins."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from elspeth.config_loading import (
    declared_cli_secret_env_names,
    declared_cli_secret_env_paths,
    declared_cli_secret_override_env_names,
)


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


def test_environment_override_of_declared_plugin_path_remains_declared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        yaml.safe_dump({"sinks": {"out": {"plugin": "database", "options": {"url": "sqlite:///literal.db"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ELSPETH_SINKS__OUT__OPTIONS__URL", "${DATABASE_SINK_URL}")

    paths = declared_cli_secret_env_paths(settings)
    assert "ELSPETH_SINKS__OUT__OPTIONS__URL" in declared_cli_secret_override_env_names(paths)
    assert "ELSPETH_SINKS__OUT__OPTIONS__URL" in declared_cli_secret_env_names(settings)


def test_declared_override_parsed_as_none_remains_an_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        yaml.safe_dump({"sinks": {"out": {"plugin": "database", "options": {"url": "sqlite:///literal.db"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ELSPETH_SINKS__OUT__OPTIONS__URL", "@none")

    paths = declared_cli_secret_env_paths(settings)

    assert "ELSPETH_SINKS__OUT__OPTIONS__URL" in declared_cli_secret_override_env_names(paths)


def test_registered_exporter_secret_path_is_routed_to_the_recorded_reader(tmp_path: Path) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        yaml.safe_dump(
            {
                "telemetry": {
                    "enabled": True,
                    "exporters": [
                        {
                            "name": "otlp",
                            "options": {"headers": {"authorization": "${OTLP_AUTH}"}},
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    assert ("telemetry", "exporters", 0, "options", "headers", "authorization") in declared_cli_secret_env_paths(settings)
    assert "OTLP_AUTH" in declared_cli_secret_env_names(settings)


@pytest.mark.parametrize(
    "document",
    (
        {"sources": {"input": {"plugin": "not-installed", "options": {}}}},
        {"transforms": ["not-an-entry"]},
        {"sinks": {"output": None}},
        {"sinks": {2026: {"plugin": "database", "options": {"url": "${DECLARED_VALUE}"}}}},
    ),
    ids=("unknown-plugin", "unreadable-entry", "empty-entry", "non-text-key"),
)
def test_declaration_discovery_never_refuses_invalid_ordinary_settings(
    tmp_path: Path,
    document: object,
) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")

    assert declared_cli_secret_env_paths(settings) == frozenset({("landscape", "url")})
