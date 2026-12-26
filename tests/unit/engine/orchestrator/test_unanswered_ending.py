"""When a leader leaves its run for a successor instead of recording it as failed."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

from elspeth.contracts.coordination import StoreUnansweredPolicy, WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.landscape.source_lifecycle import incomplete_sources
from elspeth.core.payload_ledger.arbitration import PayloadDeadlineError
from elspeth.engine.admission import CallerLatch, WorkAdmissionRefused, confirm_user_stop
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.orchestrator.run_finalization import RunFinalization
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
    read = {"a": "exhausted", "b": "cut_short"}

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


def _heartbeat() -> RunHeartbeatThread:
    member = WorkerMembershipToken(run_id="run", worker_id="worker:beat")
    return RunHeartbeatThread(
        create_autospec(RunCoordinationRepository, instance=True), member_token=member, answered_beats=AnsweredBeats()
    )


@pytest.mark.parametrize("no_answer", [SQLiteBeginBusy, PayloadDeadlineError])
def test_asking_for_the_heartbeats_error_does_not_change_it(no_answer: type[Exception]) -> None:
    """An ending asks while it handles the run's own error. A finding is named only in the stored error's context."""
    finding = AuditIntegrityError("the worker's registration is gone")
    heartbeat = _heartbeat()
    stored = no_answer("no answer")
    stored.__context__ = finding  # as Python sets it for an error raised while the finding was handled
    heartbeat._capture_fatal(stored)

    try:
        raise _BLIP
    except SQLiteBeginBusy as pending:
        asked = RunFinalization.heartbeat_failure(heartbeat)
        left = leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, pending, {"a": "exhausted"}, run_id="run", heartbeat_failure=asked)

    assert asked is stored
    assert stored.__context__ is finding
    assert left is False


def _stored_error(kind: str) -> tuple[Exception, AuditIntegrityError | None]:
    """What the beat thread stored, and the finding that the ending has to see in it."""
    finding = AuditIntegrityError("the worker's registration is gone")
    if kind == "a_finding":
        return finding, finding
    no_answer = PayloadDeadlineError if kind == "deadline_with_a_finding" else SQLiteBeginBusy
    stored = no_answer("no answer")
    if kind == "lock_alone":
        return stored, None
    stored.__context__ = finding  # as Python sets it for an error raised while the finding was handled
    return stored, finding


@pytest.mark.parametrize("kind", ["a_finding", "lock_with_a_finding", "deadline_with_a_finding", "lock_alone"])
@pytest.mark.parametrize("asked_before", [False, True])
def test_a_check_asked_while_a_rows_stop_is_handled_does_not_change_the_heartbeats_error(kind: str, asked_before: bool) -> None:
    """With a stop in hand the row's own interruption is being handled when the handed-down check raises the stored error."""
    stored, finding = _stored_error(kind)
    links = (stored.__cause__, stored.__context__)
    heartbeat = _heartbeat()
    heartbeat._capture_fatal(stored)
    check = CallerLatch(heartbeat.check_and_raise)  # as the row processor holds the run's check
    if asked_before:
        with pytest.raises(type(stored)):
            check()

    with pytest.raises(type(stored)) as raised:
        try:
            raise WorkAdmissionRefused("shutdown requested before transform admission")
        except InterruptedError:
            confirm_user_stop(check)

    assert raised.value is stored
    assert (stored.__cause__, stored.__context__) == links
    asked = RunFinalization.heartbeat_failure(heartbeat)
    left = leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, stored, {"a": "exhausted"}, run_id="run", heartbeat_failure=asked)
    # Only an outage that names no finding leaves the run for a successor.
    assert left is (finding is None)


def test_a_heartbeat_that_failed_without_naming_an_error_keeps_the_run_from_being_left() -> None:
    heartbeat = _heartbeat()
    assert RunFinalization.heartbeat_failure(heartbeat) is None
    heartbeat._fatal_event.set()

    asked = RunFinalization.heartbeat_failure(heartbeat)

    assert type(asked) is OrchestrationInvariantError
    assert leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, {"a": "exhausted"}, run_id="run", heartbeat_failure=asked) is False
    with pytest.raises(OrchestrationInvariantError):
        heartbeat.raise_fatal_failure()


def test_leaving_a_run_is_said_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="elspeth.engine.orchestrator.unanswered_ending"):
        leaves_run_for_successor(StoreUnansweredPolicy.LEAVE, _BLIP, {"a": "exhausted"}, run_id="run-7", heartbeat_failure=None)
        leaves_run_for_successor(
            StoreUnansweredPolicy.LEAVE, RuntimeError("a plugin failed"), {"a": "exhausted"}, run_id="run-7", heartbeat_failure=None
        )

    (record,) = caplog.records
    assert record.args == ("lock", "run-7")
