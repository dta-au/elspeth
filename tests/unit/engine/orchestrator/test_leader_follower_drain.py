# tests/unit/engine/orchestrator/test_leader_follower_drain.py
"""The leader's peer wait and follower pending-sink drain (archived issue elspeth-6630fb3e31).

Drives the coordinator with a fake processor and fake monotonic/sleep so the
poll/latch/reap/warn/sleep mechanics are asserted in isolation:

  - per-iteration order latch -> shutdown -> (drain) -> reap -> recheck -> warn -> sleep;
  - neither loop ends while a peer holds a claim; each says so once per interval;
  - work that no peer holds ends the pending-sink drain after its bound (never raises);
  - a productive drain iteration continues WITHOUT sleeping;
  - shutdown raises make_shutdown_error()'s live-counter result in both methods;
  - a coordination-latch RunWorkerEvictedError propagates.

The end-to-end behaviour through _execute_run stays covered by
test_adr030_follower_teardown and the e2e recovery multi-worker/follower suites.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.errors import RunWorkerEvictedError
from elspeth.engine.orchestrator.leader_follower_drain import PEER_WAIT_WARNING_SECONDS, LeaderFollowerDrain

# Every scripted wait here ends; the longest one covers 10,000 seconds of a peer's work
# and stays below this number of questions. Both loops ask for peer leases in every
# round, so a loop that lost its way out fails its test and does not run on.
_MOST_QUESTIONS = 10_000


class _FakeProcessor:
    """State-driven fake of the narrow processor surface the drain polls."""

    def __init__(self, *, peer_active: bool = False, scheduled: bool = False) -> None:
        self.peer_active = peer_active
        self.scheduled = scheduled
        self.owners = ["peer-a"]
        self.reap_count = 0
        self.rows_of_open_writes_held = 0
        self.failed_work_of: dict[str, bool] = {}
        self.taken_back = 0
        self.recovered: Callable[[_FakeProcessor], int] | None = None
        self.on_reap: Callable[[_FakeProcessor], None] | None = None
        self.questions = 0

    def has_peer_active_leases(self) -> bool:
        self.questions += 1
        assert self.questions <= _MOST_QUESTIONS, "the loop has no way out"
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
    monotonic: Callable[[], float],
    sleeps: list[float],
    sleep: Callable[[float], None] | None = None,
    poll_interval: float = 0.5,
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
        sleep=sleep if sleep is not None else sleeps.append,
        poll_interval=poll_interval,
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
    assert _make(proc, monotonic=_FakeClock([0.0]), sleeps=sleeps).take_back_rows_of_departed_workers() is False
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
    """It needs far longer than any budget. The notices come after 80 seconds and then every 900."""
    now, polls = [0.0], 0

    def advance(_seconds: float) -> None:
        now[0] += 10.0

    proc = _FakeProcessor()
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


def _run_until(proc: _FakeProcessor, seconds: float, call: Callable[[LeaderFollowerDrain], None]) -> tuple[float, list[float]]:
    """Let the peers finish after this time on a clock that the sleeps move; return the time and when it warned."""
    now = 0.0
    warned: list[float] = []

    def sleep(pause: float) -> None:
        nonlocal now
        now += pause

    def finish(peer: _FakeProcessor) -> None:
        peer.peer_active = now < seconds

    proc.on_reap = finish
    drain = _make(proc, monotonic=lambda: now, sleeps=[], sleep=sleep, poll_interval=5.0)
    with capture_logs() as logs:
        call(drain)
    for entry in logs:
        assert entry["event"].startswith("The run waits for other workers")
        assert entry["still_leased_peers"] == ["peer-a"]
        warned.append(entry["waited_seconds"])
    return now, warned


@pytest.mark.parametrize(
    "call",
    [LeaderFollowerDrain.wait_for_peer_leases, lambda drain: drain.drain_pending_sink_work(lambda: False)],
    ids=["peer-wait", "pending-sink-drain"],
)
def test_the_leader_waits_for_a_peer_without_a_limit_and_says_so_seldom(call: Callable[[LeaderFollowerDrain], None]) -> None:
    ended, warned = _run_until(_FakeProcessor(peer_active=True), 10_000.0, call)

    assert ended == 10_000.0
    assert warned == [PEER_WAIT_WARNING_SECONDS * n for n in range(1, 12)]


def test_the_leader_says_nothing_about_a_short_wait() -> None:
    assert _run_until(_FakeProcessor(peer_active=True), 60.0, LeaderFollowerDrain.wait_for_peer_leases) == (60.0, [])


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


def test_drain_ends_over_work_that_no_peer_holds() -> None:
    proc = _FakeProcessor(peer_active=False, scheduled=True)  # work that this drain cannot finish
    sleeps: list[float] = []
    horizon = 3.0 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
    drain = _make(proc, monotonic=_FakeClock([0.0, 1.0, horizon + 1.0]), sleeps=sleeps)

    with capture_logs() as logs:
        drain.drain_pending_sink_work(lambda: False)

    assert sleeps == [0.5]
    assert [entry["event"].partition(";")[0] for entry in logs] == ["Work that no worker holds stayed open"]


def test_drain_gives_unheld_work_its_full_bound_after_a_long_wait_for_a_peer() -> None:
    proc = _FakeProcessor(peer_active=True, scheduled=True)
    now = 0.0

    def sleep(pause: float) -> None:
        nonlocal now
        now += pause
        proc.peer_active = now < 1_000.0

    drain = _make(proc, monotonic=lambda: now, sleeps=[], sleep=sleep, poll_interval=10.0)
    drain.drain_pending_sink_work(lambda: False)

    assert now == 990.0 + 3.0 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS


def test_drain_bounds_standstill_and_not_the_length_of_the_work() -> None:
    proc = _FakeProcessor(peer_active=False, scheduled=True)
    now = 0.0
    passes = 0

    def sleep(pause: float) -> None:
        nonlocal now
        now += pause

    def slow_write() -> bool:
        nonlocal now, passes
        passes += 1
        if passes > 3:
            return False
        now += 1_000.0
        return True

    _make(proc, monotonic=lambda: now, sleeps=[], sleep=sleep, poll_interval=10.0).drain_pending_sink_work(slow_write)

    assert now == 3_000.0 + 3.0 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS


@pytest.mark.parametrize("loop", ["wait", "drain"])
def test_a_lost_authority_is_reported_before_the_stop_it_raised(loop: str) -> None:
    """A caller that lost its authority sets the stop signal too. Its refusal is what leaves the loop."""

    class _LeaseLost(Exception):
        pass

    def refuse() -> None:
        raise _LeaseLost

    drain = _make(_FakeProcessor(peer_active=True), monotonic=_FakeClock([0.0]), sleeps=[], shutdown_set=True, latch=refuse)

    with pytest.raises(_LeaseLost):
        if loop == "wait":
            drain.wait_for_peer_leases()
        else:
            drain.drain_pending_sink_work(lambda: False)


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
