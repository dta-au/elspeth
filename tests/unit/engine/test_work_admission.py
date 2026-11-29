"""Work admission is one-use and preserves authority refusal precedence."""

from threading import Event

import pytest

from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.engine.admission import admit_work, advance_source


def test_permit_admits_only_one_source_advance() -> None:
    permit = admit_work(None)
    assert permit is not None
    rows = iter([1, 2])
    assert advance_source(permit, rows) == 1
    with pytest.raises(OrchestrationInvariantError, match="second operation"):
        advance_source(permit, rows)


def test_shutdown_refuses_admission() -> None:
    event = Event()
    event.set()
    assert admit_work(event) is None


def test_authority_refusal_precedes_shutdown() -> None:
    event = Event()
    event.set()

    def refuse() -> None:
        raise OrchestrationInvariantError("authority refused")

    with pytest.raises(OrchestrationInvariantError, match="authority refused"):
        admit_work(event, check_coordination_latch=refuse)
