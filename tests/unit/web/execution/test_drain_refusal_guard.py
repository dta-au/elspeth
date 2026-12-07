"""The drain refusal guard preserves only the measured lifecycle refusal."""

from __future__ import annotations

import pytest

from elspeth.web.execution import service as execution_service
from elspeth.web.required_executor import RequiredGenerationUnavailable


def test_drain_recording_family_is_exactly_the_measured_refusal() -> None:
    assert (RequiredGenerationUnavailable,) == execution_service._DRAIN_RECORDING_REFUSALS


def test_drain_refusal_rethrows_original() -> None:
    original = ValueError("original")
    with pytest.raises(ValueError) as raised, execution_service._preserve_original_on_drain(original, run_id="run", step="record"):
        raise RequiredGenerationUnavailable("draining")
    assert raised.value is original


def test_non_drain_runtime_fault_is_not_contained() -> None:
    class UnrelatedRecordFault(RuntimeError):
        pass

    original = ValueError("original")
    unrelated = UnrelatedRecordFault("broken record")
    with (
        pytest.raises(UnrelatedRecordFault) as raised,
        execution_service._preserve_original_on_drain(original, run_id="run", step="record"),
    ):
        raise unrelated
    assert raised.value is unrelated
