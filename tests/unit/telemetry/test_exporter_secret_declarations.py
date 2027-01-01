"""Telemetry exporters declare exact secret-bearing option paths."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from elspeth.telemetry.exporter_secrets import ExporterSecretDeclaration
from elspeth.telemetry.exporters import BuiltinExportersPlugin, declared_exporter_secret_option_paths

_REVIEWED_MAPPING_FIELDS = {
    "azure_monitor": frozenset(),
    "console": frozenset(),
    "datadog": frozenset(),
    "otlp": frozenset({"headers"}),
}


def _assert_registered_mapping_declarations_are_reviewed() -> None:
    actual = {
        exporter_class().name: exporter_class.secret_option_mapping_fields
        for exporter_class in BuiltinExportersPlugin().elspeth_get_exporters()
    }
    assert actual == _REVIEWED_MAPPING_FIELDS, f"Registered exporter nested mappings need review: {actual!r}"


def test_registered_exporters_have_exact_reviewed_secret_paths() -> None:
    _assert_registered_mapping_declarations_are_reviewed()
    exporters = {exporter().name for exporter in BuiltinExportersPlugin().elspeth_get_exporters()}
    assert exporters == {"azure_monitor", "console", "datadog", "otlp"}
    assert declared_exporter_secret_option_paths("console", frozenset()) == frozenset()
    assert declared_exporter_secret_option_paths("azure_monitor", frozenset()) == frozenset({("connection_string",)})
    assert declared_exporter_secret_option_paths("datadog", frozenset()) == frozenset()
    assert declared_exporter_secret_option_paths(
        "otlp",
        frozenset({("headers",), ("headers", "authorization"), ("headers", "x-tenant")}),
    ) == frozenset({("headers", "authorization"), ("headers", "x-tenant")})


def test_unknown_exporter_declares_no_secret_path() -> None:
    assert declared_exporter_secret_option_paths("not-registered", frozenset({("headers", "authorization")})) == frozenset()


def test_every_registered_exporter_declared_secret_path_is_fingerprinted(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.config import ElspethSettings, resolve_config

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
    exercised: set[tuple[str, ...]] = set()
    for exporter_class in BuiltinExportersPlugin().elspeth_get_exporters():
        exporter = exporter_class()
        options: dict[str, object] = {}
        values: list[str] = []
        option_paths: set[tuple[str, ...]] = set()
        for index, field in enumerate(sorted(exporter_class.secret_option_fields)):
            value = f"invented-{exporter.name}-{index}-value"
            options[field] = value
            values.append(value)
            option_paths.add((field,))
        for index, field in enumerate(sorted(exporter_class.secret_option_mapping_fields)):
            value = f"invented-{exporter.name}-mapping-{index}-value"
            options[field] = {"x-invented-child": value}
            values.append(value)
            option_paths.add((field, "x-invented-child"))

        declared = declared_exporter_secret_option_paths(exporter.name, frozenset(option_paths))
        exercised.update(declared)
        settings = ElspethSettings.model_validate(
            {
                "sources": {"primary": {"plugin": "csv_source", "on_success": "output"}},
                "sinks": {"output": {"plugin": "csv_sink", "on_write_failure": "discard"}},
                "telemetry": {"exporters": [{"name": exporter.name, "options": options}]},
            }
        )
        recorded = resolve_config(settings)
        assert all(value not in repr(recorded) for value in values), exporter.name
        recorded_options = recorded["telemetry"]["exporters"][0]["options"]
        for path in declared:
            parent = recorded_options
            for segment in path[:-1]:
                parent = parent[segment]
            assert path[-1] not in parent, (exporter.name, path)
            assert f"{path[-1]}_fingerprint" in parent, (exporter.name, path)

    assert exercised, "Positive control: the live exporter registry declared no secret paths"


def test_review_gate_rejects_invented_exporter_with_undeclared_nested_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    class InventedExporter(ExporterSecretDeclaration):
        @property
        def name(self) -> str:
            return "invented_nested_mapping"

        def configure(self, config: Mapping[str, object]) -> None:
            assert isinstance(config["invented_mapping"], Mapping)

    registered = BuiltinExportersPlugin().elspeth_get_exporters()
    invented = InventedExporter()
    invented.configure({"invented_mapping": {"x-invented-child": "invented-value"}})
    monkeypatch.setattr(BuiltinExportersPlugin, "elspeth_get_exporters", lambda _self: [*registered, InventedExporter])

    with pytest.raises(AssertionError, match="need review"):
        _assert_registered_mapping_declarations_are_reviewed()
