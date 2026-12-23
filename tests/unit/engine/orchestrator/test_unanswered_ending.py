"""When a leader leaves its run for a successor instead of recording it as failed."""

from __future__ import annotations

import pytest

from elspeth.contracts.coordination import StoreUnansweredPolicy
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.landscape.source_lifecycle import incomplete_sources
from elspeth.engine.orchestrator.unanswered_ending import leaves_run_for_successor

_BLIP = SQLiteBeginBusy("the write lock was not obtained")
_ALL_STATES = [state.value for state in RunSourceLifecycleState]


@pytest.mark.parametrize("first", _ALL_STATES)
@pytest.mark.parametrize("second", _ALL_STATES)
def test_a_run_is_left_only_when_every_source_was_read_to_its_end(first: str, second: str) -> None:
    states = {"a": first, "b": second}

    left = leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, states, run_id="run", heartbeat_failure=None)

    assert left is (incomplete_sources(states) == {})


def test_a_run_without_sources_is_not_left() -> None:
    assert leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, {}, run_id="run", heartbeat_failure=None) is False


def test_a_run_is_not_left_by_default_or_for_another_error() -> None:
    read = {"a": "exhausted", "b": "loaded"}

    assert leaves_run_for_successor(StoreUnansweredPolicy.FAIL, _BLIP, read, run_id="run", heartbeat_failure=None) is False
    assert (
        leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, RuntimeError("a plugin failed"), read, run_id="run", heartbeat_failure=None)
        is False
    )
    assert leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, read, run_id="run", heartbeat_failure=None) is True


def test_another_fatal_error_of_the_heartbeat_thread_keeps_the_run_from_being_left() -> None:
    read = {"a": "exhausted"}

    for finding in (AuditIntegrityError("the worker's registration is gone"), RuntimeError("the clock failed")):
        assert leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, read, run_id="run", heartbeat_failure=finding) is False
    same_outage = SQLiteBeginBusy("the write lock was not obtained")
    assert leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, read, run_id="run", heartbeat_failure=same_outage) is True


def test_leaving_a_run_is_said_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="elspeth.engine.orchestrator.unanswered_ending"):
        leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, {"a": "loaded"}, run_id="run-7", heartbeat_failure=None)
        leaves_run_for_successor(
            StoreUnansweredPolicy.LEAVE, RuntimeError("a plugin failed"), {"a": "loaded"}, run_id="run-7", heartbeat_failure=None
        )

    (record,) = caplog.records
    assert record.args == ("lock", "run-7")
