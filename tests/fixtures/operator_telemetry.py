"""Isolated operator telemetry for tests that boot the web application.

``create_app`` installs a process-global telemetry provider through
``OperatorTelemetryCleanupOwner.create_for_application``. In a test process
that owner must use an isolated ``OwnedTestTelemetryInstallation``, never the
production installation: a production installation cannot be reset, so it
would refuse every later test that resets telemetry in the same process.

The root conftest applies :func:`owned_test_telemetry` around every test. A
fixture with a wider scope runs before that, so a module-, class-, package- or
session-scoped fixture that boots the app must apply it itself, through its own
``pytest.MonkeyPatch.context()``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest


@contextmanager
def owned_test_telemetry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give every app booted while active an isolated SDK provider with no exporter I/O.

    Owners created while active are shut down on exit. Every owner's shutdown is
    attempted even when an earlier one raises; the failures are then raised
    together (the single error, or a ``BaseExceptionGroup``).
    """
    from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult, MetricsData

    from elspeth.web import operator_telemetry
    from elspeth.web.operator_telemetry_custody import OperatorTelemetryCleanupOwner
    from elspeth.web.operator_telemetry_installation import OwnedTestTelemetryInstallation

    class OfflineExporter(MetricExporter):
        def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs: object) -> MetricExportResult:
            return MetricExportResult.SUCCESS

        def force_flush(self, timeout_millis: float = 10_000) -> bool:
            return True

        def shutdown(self, timeout_millis: float = 30_000, **kwargs: object) -> None:
            return None

    owners: list[OperatorTelemetryCleanupOwner] = []

    def create_owner(cls: type[OperatorTelemetryCleanupOwner]) -> OperatorTelemetryCleanupOwner:
        owner = cls(installation=OwnedTestTelemetryInstallation())
        owners.append(owner)
        return owner

    def factories() -> operator_telemetry.OwnedTestOperatorTelemetryFactories:
        return operator_telemetry.OwnedTestOperatorTelemetryFactories(exporter_factory=lambda **kwargs: OfflineExporter())

    monkeypatch.setattr(OperatorTelemetryCleanupOwner, "create_for_application", classmethod(create_owner))
    monkeypatch.setattr(operator_telemetry, "_production_factories", factories)
    try:
        yield
    finally:
        errors: list[BaseException] = []
        for owner in owners:
            try:
                owner.shutdown_sync()
            except BaseException as error:
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Owned test telemetry cleanup failed", errors)
