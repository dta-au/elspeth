"""Built-in telemetry exporters.

This package provides exporters for shipping telemetry events to various
observability platforms. Exporters are discovered via pluggy hooks.

Available exporters:
- ConsoleExporter: Write events to stdout/stderr for testing and debugging
- OTLPExporter: Export to OTLP-compatible backends (Jaeger, Tempo, etc.)
- AzureMonitorExporter: Export to Azure Monitor / Application Insights
- DatadogExporter: Export to Datadog APM

Usage:
    from elspeth.telemetry.exporters import ConsoleExporter, OTLPExporter

Plugin registration:
    Exporters are registered via the elspeth_get_exporters hook.
    The BuiltinExportersPlugin in this module registers all built-in exporters.
"""

from elspeth.telemetry.errors import TELEMETRY_TRANSPORT_ERRORS
from elspeth.telemetry.exporter_secrets import ExporterSecretDeclaration
from elspeth.telemetry.exporters.azure_monitor import AzureMonitorExporter
from elspeth.telemetry.exporters.console import ConsoleExporter
from elspeth.telemetry.exporters.datadog import DatadogExporter
from elspeth.telemetry.exporters.otlp import OTLPExporter
from elspeth.telemetry.hookspecs import hookimpl


class BuiltinExportersPlugin:
    """Plugin that registers built-in telemetry exporters."""

    @hookimpl
    def elspeth_get_exporters(self) -> list[type[object]]:
        """Return built-in exporter classes."""
        return [ConsoleExporter, OTLPExporter, AzureMonitorExporter, DatadogExporter]


def declared_exporter_secret_option_paths(name: str, option_paths: frozenset[tuple[str, ...]]) -> frozenset[tuple[str, ...]]:
    """Return exact owned secret paths for one registered exporter."""
    registry: dict[str, type[ExporterSecretDeclaration]] = {}
    for exporter_class in BuiltinExportersPlugin().elspeth_get_exporters():
        if not issubclass(exporter_class, ExporterSecretDeclaration):
            raise TypeError("Built-in exporter must declare secret option fields")
        exporter = exporter_class()
        registry[exporter.name] = exporter_class
    declared_exporter_class = registry.get(name)
    if declared_exporter_class is None:
        return frozenset()
    return declared_exporter_class.declared_secret_option_paths(option_paths)


__all__ = [
    "TELEMETRY_TRANSPORT_ERRORS",
    "AzureMonitorExporter",
    "BuiltinExportersPlugin",
    "ConsoleExporter",
    "DatadogExporter",
    "OTLPExporter",
    "declared_exporter_secret_option_paths",
]
