"""Work admission is one-use and preserves authority refusal precedence."""

from threading import Event
from typing import Any
from unittest.mock import Mock

import pytest

from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.engine.admission import (
    CallerLatch,
    StartedWorkHandedBack,
    admit_work,
    advance_source,
    caller_latch,
    hand_back_on_host_stop,
    shutdown_requested,
    user_stop_requested,
)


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


def test_a_stop_is_the_users_only_after_the_callers_authority_was_asked() -> None:
    event = Event()
    asked: list[bool] = []

    def refuse() -> None:
        raise OrchestrationInvariantError("authority refused")

    # No stop in hand: there is nothing to tell apart, and the caller is not asked.
    assert user_stop_requested(event, check_coordination_latch=refuse) is False
    assert user_stop_requested(None, check_coordination_latch=refuse) is False

    event.set()
    assert user_stop_requested(event, check_coordination_latch=lambda: asked.append(True)) is True
    assert asked == [True]
    assert user_stop_requested(event, check_coordination_latch=None) is True
    with pytest.raises(OrchestrationInvariantError, match="authority refused"):
        user_stop_requested(event, check_coordination_latch=refuse)


def test_a_caller_latch_knows_its_own_refusal_and_keeps_it() -> None:
    answers: list[Exception | None] = [None, TimeoutError("lease"), None]

    def check() -> None:
        answer = answers.pop(0)
        if answer is not None:
            raise answer

    latch = CallerLatch(check)
    latch()
    with pytest.raises(TimeoutError) as first:
        latch()
    with pytest.raises(TimeoutError) as again:
        latch()

    assert again.value is first.value
    assert answers == [None], "a caller that refused is not asked again"
    assert latch.raised(first.value)
    # Another error of the same class and text is not the caller's.
    assert not latch.raised(TimeoutError("lease"))
    assert not CallerLatch(check).raised(first.value)
    assert caller_latch(None) is None


def test_an_interrupt_during_the_check_is_not_kept_as_the_callers_refusal() -> None:
    answers: list[BaseException | None] = [KeyboardInterrupt(), None]

    def check() -> None:
        answer = answers.pop(0)
        if answer is not None:
            raise answer

    latch = CallerLatch(check)
    with pytest.raises(KeyboardInterrupt) as interrupt:
        latch()

    assert not latch.raised(interrupt.value)
    latch()
    assert answers == []


def test_shutdown_signal_reads_absent_clear_and_set() -> None:
    event = Event()
    assert shutdown_requested(None) is False
    assert shutdown_requested(event) is False
    event.set()
    assert shutdown_requested(event) is True


class _Answers(Event):
    """A signal whose reader answers a fixed value instead of a boolean."""

    def __init__(self, answer: object) -> None:
        super().__init__()
        self._answer = answer

    def is_set(self) -> Any:
        return self._answer


@pytest.mark.parametrize("stand_in", [Mock(spec=Event), _Answers(1), _Answers(None)], ids=["specced-mock", "answers-1", "answers-none"])
def test_shutdown_signal_that_does_not_answer_a_boolean_is_refused(stand_in: Event) -> None:
    """A stand-in must not read as a stop request, nor as a clear signal."""
    with pytest.raises(OrchestrationInvariantError, match="not bool"):
        shutdown_requested(stand_in)
    with pytest.raises(OrchestrationInvariantError, match="not bool"):
        admit_work(stand_in)


def test_only_a_hosts_stop_hands_a_row_in_work_back() -> None:
    stop = Event()
    stop.set()

    hand_back_on_host_stop(stop, stop_cause=None)
    hand_back_on_host_stop(stop, stop_cause=lambda: StopCause.USER)
    with pytest.raises(StartedWorkHandedBack):
        hand_back_on_host_stop(stop, stop_cause=lambda: StopCause.HOST)


def _names_the_host() -> StopCause:
    """The shape of a caller's answer about the cause, for the stand-ins below."""
    return StopCause.HOST


def test_the_cause_of_a_stop_is_asked_only_with_the_stop_in_hand() -> None:
    """The caller settles the cause before it sets the signal, so an answer read earlier would be about no stop at all."""
    cause = Mock(spec=_names_the_host, return_value=StopCause.HOST)

    hand_back_on_host_stop(None, stop_cause=cause)
    hand_back_on_host_stop(Event(), stop_cause=cause)

    cause.assert_not_called()


@pytest.mark.parametrize(
    "answer", ["host", "user", True, None, Mock(spec=StopCause)], ids=["host-text", "user-text", "true", "none", "mock"]
)
def test_a_cause_that_is_no_stop_cause_is_refused(answer: object) -> None:
    """A stand-in must not read as a host's stop, nor as a user's."""
    stop = Event()
    stop.set()
    with pytest.raises(OrchestrationInvariantError, match="not StopCause"):
        hand_back_on_host_stop(stop, stop_cause=Mock(spec=_names_the_host, return_value=answer))
