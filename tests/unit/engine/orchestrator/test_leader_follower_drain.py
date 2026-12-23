# tests/unit/engine/orchestrator/test_leader_follower_drain.py
"""Characterization net for LeaderFollowerDrain (archived issue elspeth-6630fb3e31).

Pins the bounded peer-lease wait and follower pending-sink drain loops extracted
from Orchestrator._execute_run. Drives the coordinator with a fake processor and
fake monotonic/sleep so the poll/latch/reap/timeout/sleep mechanics are asserted
in isolation. Must-preserve invariants covered:

  - per-iteration order shutdown -> latch -> (drain) -> reap -> recheck -> timeout -> sleep;
  - timeout BREAKS (never raises) in BOTH loops;
  - a productive drain iteration continues WITHOUT sleeping;
  - shutdown raises make_shutdown_error()'s live-counter result in both methods;
  - a coordination-latch RunWorkerEvictedError propagates;
  - the slog.warning event text + payloads are preserved.

The end-to-end behaviour through _execute_run stays covered by
test_adr030_follower_teardown and the e2e recovery multi-worker/follower suites.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.errors import RunWorkerEvictedError
from elspeth.contracts.scheduler import RemainingWork
from elspeth.engine.orchestrator.leader_follower_drain import LeaderFollowerDrain

_LEASED_UNTIL = datetime(2026, 1, 1, tzinfo=UTC)


class _FakeProcessor:
    """State-driven fake of the narrow processor surface the drain polls."""

    def __init__(self, *, peer_active: bool = False, scheduled: bool = False, wait_budget: float = 5.0) -> None:
        self.peer_active = peer_active
        self.scheduled = scheduled
        self.wait_budget = wait_budget
        self.owners = ["peer-a"]
        self.items_left = 1
        self.claims = {"item-1": _LEASED_UNTIL}
        self.reap_count = 0
        self.rows_of_open_writes_held = 0
        self.failed_work_of: dict[str, bool] = {}
        self.taken_back = 0
        self.recovered: Callable[[_FakeProcessor], int] | None = None
        self.on_reap: Callable[[_FakeProcessor], None] | None = None

    def peer_lease_wait_budget_seconds(self) -> float:
        return self.wait_budget

    def has_peer_active_leases(self) -> bool:
        return self.peer_active

    def has_scheduled_work(self) -> bool:
        return self.scheduled

    def reap_expired_peer_leases(self) -> int:
        self.reap_count += 1
        if self.on_reap is not None:
            self.on_reap(self)
        return self.reap_count if self.recovered is None else self.recovered(self)

    def peer_active_lease_owners(self) -> list[str]:
        return list(self.owners)

    def remaining_work(self) -> RemainingWork:
        return RemainingWork(rows_entered=1, by_position={(1, False): (self.items_left, 0)}, sink_handoffs=0, peer_leases=1)

    def peer_claim_deadlines(self) -> dict[str, datetime]:
        return dict(self.claims)

    def seconds_until_open_write_rows_are_free(self) -> float | None:
        return self.rows_of_open_writes_held + 0.2 if self.rows_of_open_writes_held else None

    def peers_that_left_failed_work(self) -> dict[str, bool]:
        return dict(self.failed_work_of)

    def requeue_rows_of_departed_workers(self) -> int:
        left = [worker for worker, has_left in self.failed_work_of.items() if has_left]
        self.failed_work_of = {worker: False for worker in self.failed_work_of if worker not in left}
        self.taken_back += len(left)
        return len(left)


class _FakeClock:
    """Callable returning a scripted monotonic sequence (holds the final value)."""

    def __init__(self, values: list[float]) -> None:
        self._values = list(values)

    def __call__(self) -> float:
        return self._values.pop(0) if len(self._values) > 1 else self._values[0]


class _ShutdownSentinel(Exception):
    """Stand-in for the GracefulShutdownError that make_shutdown_error() builds."""


def _make(
    processor: _FakeProcessor,
    *,
    monotonic: _FakeClock,
    sleeps: list[float],
    shutdown_set: bool | None = None,
    latch: Callable[[], None] | None = None,
) -> LeaderFollowerDrain:
    shutdown_event = None if shutdown_set is None else SimpleNamespace(is_set=lambda: shutdown_set)
    return LeaderFollowerDrain(
        processor=processor,
        run_id="run-x",
        shutdown_event=shutdown_event,  # type: ignore[arg-type]
        check_coordination_latch=latch,
        make_shutdown_error=lambda: _ShutdownSentinel(),  # type: ignore[arg-type, return-value]
        monotonic=monotonic,
        sleep=lambda s: sleeps.append(s),
        poll_interval=0.5,
    )


# =============================================================================
# wait_for_peer_leases
# =============================================================================


def test_wait_returns_immediately_when_no_peer_leases() -> None:
    proc = _FakeProcessor(peer_active=False)
    sleeps: list[float] = []
    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps)

    drain.wait_for_peer_leases()

    assert sleeps == []
    assert proc.reap_count == 0


def _holds_rows(held: int) -> _FakeProcessor:
    proc = _FakeProcessor(peer_active=False)
    proc.rows_of_open_writes_held = held
    return proc


def test_a_resume_waits_until_the_last_row_of_an_open_write_is_free() -> None:
    proc = _holds_rows(3)

    def one_ends(peer: _FakeProcessor) -> int:
        # The first two sweeps find nothing, then each one takes a row back.
        if peer.reap_count <= 2:
            return 0
        peer.rows_of_open_writes_held -= 1
        return 1

    proc.recovered = one_ends
    sleeps: list[float] = []
    with capture_logs() as logs:
        _make(proc, monotonic=_FakeClock([]), sleeps=sleeps).wait_for_rows_of_open_writes()
    assert proc.reap_count == 5
    assert sleeps == [0.5, 0.5]
    assert logs == [
        {
            "log_level": "warning",
            "event": "The resume waits for rows of a worker that has ended, because an output write needs all of its rows. "
            "It waits for at most 4 s.",
        }
    ]


@pytest.mark.parametrize("held", [0, 2], ids=["no open write", "the first sweep frees them all"])
def test_a_resume_that_need_not_wait_says_nothing(held: int) -> None:
    proc = _holds_rows(held)

    def all_end(peer: _FakeProcessor) -> int:
        peer.rows_of_open_writes_held = 0
        return held

    proc.recovered = all_end
    with capture_logs() as logs:
        _make(proc, monotonic=_FakeClock([]), sleeps=[]).wait_for_rows_of_open_writes()
    assert proc.reap_count == (1 if held else 0)
    assert logs == []


def test_a_stop_ends_the_wait_for_the_rows_of_an_open_write() -> None:
    proc = _holds_rows(1)
    with pytest.raises(_ShutdownSentinel):
        _make(proc, monotonic=_FakeClock([]), sleeps=[], shutdown_set=True).wait_for_rows_of_open_writes()
    assert proc.reap_count == 0


def test_a_lost_seat_ends_the_wait_for_the_rows_of_an_open_write() -> None:
    proc = _holds_rows(1)

    def evicted() -> None:
        raise RunWorkerEvictedError(worker_id="w1", run_id="run-x")

    with pytest.raises(RunWorkerEvictedError):
        _make(proc, monotonic=_FakeClock([]), sleeps=[], latch=evicted).wait_for_rows_of_open_writes()
    assert proc.reap_count == 0


def test_a_run_whose_peers_failed_nothing_takes_nothing_back() -> None:
    proc, sleeps = _FakeProcessor(), []
    assert _make(proc, monotonic=_FakeClock([]), sleeps=sleeps).take_back_rows_of_departed_workers() is False
    assert (proc.taken_back, proc.reap_count, sleeps) == (0, 0, [])


def test_a_failed_row_is_taken_back_when_its_worker_has_left_and_not_before() -> None:
    proc, sleeps = _FakeProcessor(), []
    proc.failed_work_of = {"peer-a": False}

    def leave(peer: _FakeProcessor) -> None:
        assert peer.taken_back == 0
        peer.failed_work_of = {"peer-a": peer.reap_count == 3}

    proc.on_reap = leave
    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps)
    assert drain.take_back_rows_of_departed_workers() is True
    assert (proc.taken_back, proc.reap_count, sleeps) == (1, 3, [0.5] * 3)
    assert drain.take_back_rows_of_departed_workers() is False


def test_a_worker_that_closes_slowly_is_named_now_and_then_and_never_ends_the_run() -> None:
    """It needs far longer than any budget. The notices come after 80 seconds and then once per peer-wait budget of 900."""
    now, polls = [0.0], 0

    def advance(_seconds: float) -> None:
        now[0] += 10.0

    proc = _FakeProcessor(wait_budget=900.0)
    proc.failed_work_of = {"peer-a": False}

    def leave(peer: _FakeProcessor) -> None:
        nonlocal polls
        polls += 1
        peer.failed_work_of = {"peer-a": polls == 200}

    proc.on_reap = leave
    drain = LeaderFollowerDrain(
        processor=proc,
        run_id="run-x",
        shutdown_event=None,
        check_coordination_latch=None,
        make_shutdown_error=lambda: pytest.fail("no stop was requested"),
        monotonic=lambda: now[0],
        sleep=advance,
    )
    with capture_logs() as logs:
        assert drain.take_back_rows_of_departed_workers() is True
    assert now[0] == 2000.0 and proc.taken_back == 1
    assert [entry["event"] for entry in logs] == [
        "The run waits for peer-a to end: it stopped on a row and is still running. "
        "Its row is processed again after that. You can stop that worker, or this run, at any time."
    ] * 3


def test_a_row_that_was_taken_back_starts_a_new_measure_of_the_peer_wait() -> None:
    """More work is owed than at the last check, which must not read as a stall."""
    proc = _FakeProcessor(peer_active=True)
    drain = _make(proc, monotonic=_FakeClock([0.0, 0.0, 100.0]), sleeps=[])

    def end_the_second_time(peer: _FakeProcessor) -> None:
        peer.peer_active = peer.reap_count % 2 == 1

    proc.on_reap = end_the_second_time
    assert drain.wait_for_peer_leases() is True
    proc.failed_work_of = {"peer-a": True}
    assert drain.take_back_rows_of_departed_workers() is True
    proc.peer_active, proc.items_left = True, 2
    assert drain.wait_for_peer_leases() is True


@pytest.mark.parametrize("wait", [LeaderFollowerDrain.take_back_rows_of_departed_workers, LeaderFollowerDrain.wait_for_rows_of_open_writes])
@pytest.mark.parametrize("ends", ["stop", "lost seat", "lost seat that also set the stop event"])
def test_a_lost_seat_and_then_a_stop_end_the_waits_of_a_leader(ends: str, wait: Callable[[LeaderFollowerDrain], object]) -> None:
    proc = _FakeProcessor()
    proc.failed_work_of, proc.rows_of_open_writes_held = {"peer-a": False}, 1

    def lost() -> None:
        raise RunWorkerEvictedError(worker_id="leader", run_id="run-x", reason="lost")

    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=[], shutdown_set="stop" in ends, latch=lost if "lost" in ends else None)
    with pytest.raises(_ShutdownSentinel if ends == "stop" else RunWorkerEvictedError):
        wait(drain)
    assert proc.reap_count == 0


def test_a_released_continuation_does_not_renew_the_wait() -> None:
    """A peer lets one claim go and takes the next, and the work left stays the same."""
    proc = _FakeProcessor(peer_active=True, wait_budget=5.0)
    sleeps: list[float] = []
    drain = _make(proc, monotonic=_FakeClock([0.0, 4.0, 5.0]), sleeps=sleeps)

    def let_go_after_two_polls(peer: _FakeProcessor) -> None:
        peer.peer_active = peer.reap_count < 2

    proc.on_reap = let_go_after_two_polls
    assert drain.wait_for_peer_leases()
    proc.on_reap = None
    proc.peer_active = True
    assert not drain.wait_for_peer_leases()
    assert sleeps == [0.5, 0.5]


def test_a_wait_without_a_peer_does_not_start_the_budget() -> None:
    proc = _FakeProcessor(peer_active=False, wait_budget=5.0)
    drain = _make(proc, monotonic=_FakeClock([1000.0]), sleeps=[])
    assert drain.wait_for_peer_leases()

    def finish(peer: _FakeProcessor) -> None:
        peer.peer_active = peer.reap_count < 3

    proc.peer_active = True
    proc.on_reap = finish
    assert drain.wait_for_peer_leases()


def _wait_while(proc: _FakeProcessor, at: Callable[[float], None]) -> tuple[bool, float, LeaderFollowerDrain]:
    """Wait with a clock that the sleeps move, and set the peers' state for each moment."""
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    proc.on_reap = lambda _peer: at(now)
    drain = LeaderFollowerDrain(
        processor=proc,
        run_id="run-x",
        shutdown_event=None,
        check_coordination_latch=None,
        make_shutdown_error=lambda: _ShutdownSentinel(),  # type: ignore[arg-type, return-value]
        monotonic=lambda: now,
        sleep=sleep,
    )
    return drain.wait_for_peer_leases(), now, drain


def test_work_that_goes_down_renews_the_wait_and_a_stall_then_ends_it() -> None:
    proc = _FakeProcessor(peer_active=True, wait_budget=5.0)

    def finish_two_items(now: float) -> None:
        proc.items_left = 3 if now < 4 else 2 if now < 9 else 1

    finished, waited, drain = _wait_while(proc, finish_two_items)
    assert not finished
    assert waited == 15.0
    assert drain.describe_stalled_peers().startswith("The leader waited for the claims of other workers (peer-a), and in 5 seconds")


def test_a_claim_that_passes_nodes_renews_the_wait_and_a_stall_then_ends_it() -> None:
    proc = _FakeProcessor(peer_active=True, wait_budget=5.0)

    def pass_two_nodes(now: float) -> None:
        proc.claims = {"item-1": _LEASED_UNTIL + timedelta(seconds=0 if now < 4 else 4 if now < 9 else 9)}

    finished, waited, _ = _wait_while(proc, pass_two_nodes)
    assert not finished
    assert waited == 15.0


def test_an_item_handed_out_again_does_not_renew_the_wait() -> None:
    proc = _FakeProcessor(peer_active=True, wait_budget=5.0)

    def hand_out_again(now: float) -> None:
        proc.claims = {"item-1": _LEASED_UNTIL} if now < 4 else {"item-1-attempt-2": _LEASED_UNTIL + timedelta(seconds=4)}

    finished, waited, _ = _wait_while(proc, hand_out_again)
    assert not finished
    assert waited == 5.0


def test_wait_times_out_warns_and_returns_with_half_second_cadence() -> None:
    proc = _FakeProcessor(peer_active=True, wait_budget=5.0)  # never clears
    sleeps: list[float] = []
    # iter1 sets the deadline to 5 -> sleep; iter2 check 1.0 (<5) -> sleep; iter3 check 999 (>=5) -> timeout.
    drain = _make(proc, monotonic=_FakeClock([0.0, 1.0, 999.0]), sleeps=sleeps)

    with capture_logs() as logs:
        drain.wait_for_peer_leases()

    assert sleeps == [0.5, 0.5]
    events = [e["event"] for e in logs]
    assert any(str(e).startswith("Bounded peer-lease wait timed out") for e in events)


def test_wait_breaks_when_reap_clears_the_dead_peer() -> None:
    proc = _FakeProcessor(peer_active=True)

    def _clear(p: _FakeProcessor) -> None:
        p.peer_active = False

    proc.on_reap = _clear
    sleeps: list[float] = []
    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps)

    drain.wait_for_peer_leases()

    assert proc.reap_count == 1
    assert sleeps == []  # broke at the post-reap recheck, never reached sleep


def test_wait_raises_make_shutdown_error_on_shutdown() -> None:
    proc = _FakeProcessor(peer_active=True)
    sleeps: list[float] = []
    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps, shutdown_set=True)

    with pytest.raises(_ShutdownSentinel):
        drain.wait_for_peer_leases()


def test_wait_propagates_latch_eviction() -> None:
    proc = _FakeProcessor(peer_active=True)
    sleeps: list[float] = []

    def _evict() -> None:
        raise RunWorkerEvictedError(worker_id="w1", run_id="run-x")

    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps, latch=_evict)

    with pytest.raises(RunWorkerEvictedError):
        drain.wait_for_peer_leases()


# =============================================================================
# drain_pending_sink_work
# =============================================================================


def test_drain_redrains_late_pending_sink_until_quiescent() -> None:
    proc = _FakeProcessor(peer_active=False, scheduled=True)
    sleeps: list[float] = []
    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps)
    calls = {"n": 0}

    def _drain_and_flush() -> bool:
        calls["n"] += 1
        proc.scheduled = False  # this pass consumed the last PENDING_SINK row
        return True

    drain.drain_pending_sink_work(_drain_and_flush)

    assert calls["n"] == 1
    assert sleeps == []  # productive iteration continued without sleeping


def test_drain_productive_iteration_does_not_sleep_before_quiescing() -> None:
    proc = _FakeProcessor(peer_active=False, scheduled=True)
    sleeps: list[float] = []
    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps)
    calls = {"n": 0}

    def _drain_and_flush() -> bool:
        calls["n"] += 1
        if calls["n"] >= 2:
            proc.scheduled = False
        return True  # progress every pass

    drain.drain_pending_sink_work(_drain_and_flush)

    assert calls["n"] == 2
    assert sleeps == []  # every iteration was productive -> continue, never slept


def test_drain_times_out_warns_and_returns() -> None:
    proc = _FakeProcessor(peer_active=True, scheduled=False)  # peer never clears, no drainable work
    sleeps: list[float] = []
    horizon = 3.0 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
    # deadline base=0 -> deadline=240; iter1 check 1.0 (<240) -> sleep; iter2 check huge -> timeout.
    drain = _make(proc, monotonic=_FakeClock([0.0, 1.0, horizon + 1.0]), sleeps=sleeps)

    with capture_logs() as logs:
        drain.drain_pending_sink_work(lambda: False)

    assert sleeps == [0.5]
    events = [e["event"] for e in logs]
    assert any(str(e).startswith("Bounded follower-drain wait timed out") for e in events)


def test_drain_raises_make_shutdown_error_on_shutdown() -> None:
    proc = _FakeProcessor(scheduled=True)
    sleeps: list[float] = []
    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps, shutdown_set=True)

    with pytest.raises(_ShutdownSentinel):
        drain.drain_pending_sink_work(lambda: True)


def test_drain_propagates_latch_eviction() -> None:
    proc = _FakeProcessor(scheduled=True)
    sleeps: list[float] = []

    def _evict() -> None:
        raise RunWorkerEvictedError(worker_id="w1", run_id="run-x")

    drain = _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps, latch=_evict)

    with pytest.raises(RunWorkerEvictedError):
        drain.drain_pending_sink_work(lambda: True)
