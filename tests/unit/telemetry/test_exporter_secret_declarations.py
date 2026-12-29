"""Telemetry exporters declare exact secret-bearing option paths."""

from __future__ import annotations

from elspeth.telemetry.exporters import BuiltinExportersPlugin, declared_exporter_secret_option_paths


def test_registered_exporters_have_exact_reviewed_secret_paths() -> None:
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
