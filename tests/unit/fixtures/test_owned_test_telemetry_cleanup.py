"""Owned test telemetry shuts down every owner, even when an earlier shutdown fails."""

import pytest
from tests.fixtures.operator_telemetry import owned_test_telemetry

from elspeth.web.operator_telemetry_custody import OperatorTelemetryCleanupOwner


def _owner_with_retained_failure(error: BaseException) -> OperatorTelemetryCleanupOwner:
    # A failed owner re-raises its retained errors from shutdown_sync, which is the
    # owner's own path for a cleanup that did not complete.
    owner = OperatorTelemetryCleanupOwner.create_for_application()
    owner.state = "failed"
    owner.errors.append(error)
    return owner


def test_a_failing_shutdown_does_not_skip_later_owners() -> None:
    failure = RuntimeError("first owner cleanup failed")
    with (
        pytest.MonkeyPatch.context() as monkeypatch,
        pytest.raises(RuntimeError) as raised,
        owned_test_telemetry(monkeypatch),
    ):
        _owner_with_retained_failure(failure)
        later = OperatorTelemetryCleanupOwner.create_for_application()

    assert raised.value is failure
    assert later.state == "complete"
    assert later.witness is not None


def test_every_shutdown_failure_is_raised_together() -> None:
    first = RuntimeError("first owner cleanup failed")
    second = ValueError("second owner cleanup failed")
    with (
        pytest.MonkeyPatch.context() as monkeypatch,
        pytest.raises(BaseExceptionGroup) as raised,
        owned_test_telemetry(monkeypatch),
    ):
        _owner_with_retained_failure(first)
        _owner_with_retained_failure(second)
        later = OperatorTelemetryCleanupOwner.create_for_application()

    assert list(raised.value.exceptions) == [first, second]
    assert later.state == "complete"
