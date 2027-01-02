"""The run counter answers one request at a time."""

import math

import pytest

from elspeth.contracts.rate_limit import RunCallDecision


def test_grant_or_precise_delay() -> None:
    assert RunCallDecision(True, None).allowed
    refusal = RunCallDecision(False, 0.000001)
    assert not refusal.allowed
    assert refusal.retry_after == 0.000001


@pytest.mark.parametrize(
    ("allowed", "delay"),
    [
        (True, 0.1),
        (1, None),
        (0, 1.0),
        (False, None),
        (False, True),
        (False, "1"),
        (False, 0.0),
        (False, -1.0),
        (False, math.nan),
        (False, math.inf),
        (False, -math.inf),
    ],
)
def test_invalid_counter_answer(allowed: bool, delay: float | None) -> None:
    with pytest.raises(ValueError):
        RunCallDecision(allowed, delay)
