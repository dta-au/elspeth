"""LeaderFollowerDrain: the leader's peer wait and follower pending-sink drain.

Two poll loops of the leader at end of input:

1. **Peer wait** (``wait_for_peer_leases``) — wait for peer followers to finish
   their in-flight LEASED items, so a just-claimed row (LEASED,
   ``pending_sink_name IS NULL``) does not trip the unresolved-work invariant.
   In the single-worker case ``has_peer_active_leases()`` is False immediately
   and the loop is skipped.
2. **Follower pending-sink drain** (``drain_pending_sink_work``) — after the
   leader's own sink writes, re-drain the PENDING_SINK rows produced by follower
   workers until both no peer holds an in-flight lease and no undrained
   PENDING_SINK row remains. The caller's ``drain_and_flush`` closure accumulates
   results in pending_tokens and consumes each group after its sink write.

Neither loop ends while a peer holds a claim: a long wait never fails a run.
Every iteration runs lease maintenance, which takes a dead peer's rows back
after its heartbeat ran out, and a hung peer's rows after the longest call that
the transforms state (``engine/item_stall.py``).

Per-iteration order: latch → shutdown → (drain) → reap → recheck → warn → sleep.
A productive drain iteration ``continue``s without sleeping.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Protocol

import structlog

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

if TYPE_CHECKING:
    import threading

    from elspeth.contracts.errors import GracefulShutdownError

slog = structlog.get_logger(__name__)

# How often the leader says that it still waits for other workers.
PEER_WAIT_WARNING_SECONDS = 900.0


class PeerLeaseProcessor(Protocol):
    """The narrow processor surface the drain coordinator polls (duck-typed)."""

    def has_peer_active_leases(self) -> bool: ...

    def has_scheduled_work(self) -> bool: ...

    def reap_expired_peer_leases(self) -> int: ...

    def peer_active_lease_owners(self) -> Sequence[str]: ...


class LeaderFollowerDrain:
    """Peer wait and follower pending-sink drain at the end of a run.

    All wall-clock and processor seams are injected so the loops are unit-testable
    with a fake processor and fake ``monotonic`` / ``sleep``. ``make_shutdown_error``
    is a zero-arg callable (NOT a pre-built exception) so it reads the run's live
    counters at raise time, matching the source loop / sink-flush shutdown path.
    """

    def __init__(
        self,
        *,
        processor: PeerLeaseProcessor,
        run_id: str,
        shutdown_event: threading.Event | None,
        check_coordination_latch: Callable[[], None] | None,
        make_shutdown_error: Callable[[], GracefulShutdownError],
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        poll_interval: float = 0.5,
    ) -> None:
        self._processor = processor
        self._run_id = run_id
        self._shutdown_event = shutdown_event
        self._check_coordination_latch = check_coordination_latch
        self._make_shutdown_error = make_shutdown_error
        # Resolve the wall-clock seams HERE (construction time), NOT as import-time
        # default args: the fresh-run call site constructs this inside the run, so a
        # test that patches ``…orchestrator.leader_drain.time.monotonic`` / ``.sleep``
        # (the shared time module) around the run is honoured — matching the
        # pre-extraction inline loops, which resolved ``time.monotonic()`` /
        # ``time.sleep()`` at call time. Unit tests inject fakes explicitly.
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._sleep = sleep if sleep is not None else time.sleep
        self._poll_interval = poll_interval

    def wait_for_peer_leases(self) -> None:
        """Wait until no peer holds an in-flight LEASED item.

        Each iteration asks the caller's authority first (the coordination
        latch), then reads the stop signal, and reaps a dead or hung peer's
        lease to READY.
        The wait has no limit of its own, because a peer may work on a valid
        row for as long as its transforms state.
        """
        started = self._monotonic()
        next_warning = started + PEER_WAIT_WARNING_SECONDS
        while self._processor.has_peer_active_leases():
            # Authority first. A caller that lost its authority raises the
            # same signal as a stop, so the latch is asked before the
            # signal is read: its error leaves the run RUNNING, and only a
            # stop it lets through takes the graceful-shutdown path.
            if self._check_coordination_latch is not None:
                self._check_coordination_latch()
            # A stop during the wait: surface the graceful-shutdown path
            # rather than spinning.
            if self._shutdown_event is not None and self._shutdown_event.is_set():
                raise self._make_shutdown_error()
            # Reap a dead peer's expired lease so it becomes READY within the
            # liveness window rather than blocking for the full lease TTL.
            self._processor.reap_expired_peer_leases()
            if not self._processor.has_peer_active_leases():
                break
            next_warning = self._warn_while_waiting(started, next_warning)
            self._sleep(self._poll_interval)

    def _warn_while_waiting(self, started: float, next_warning: float) -> float:
        """Say once per interval that the run still waits; return when to say it next."""
        now = self._monotonic()
        if now < next_warning:
            return next_warning
        slog.warning(
            "The run waits for other workers that still process rows. Stop a worker only if it hangs; its rows then go to another one.",
            run_id=self._run_id,
            still_leased_peers=list(self._processor.peer_active_lease_owners()),
            waited_seconds=now - started,
        )
        return now + PEER_WAIT_WARNING_SECONDS

    def drain_pending_sink_work(self, drain_and_flush: Callable[[], bool]) -> None:
        """Re-drain follower PENDING_SINK rows until both conditions are false.

        ``drain_and_flush`` drains, accumulates and flushes follower results.
        It returns True when it made progress (follower results were
        drained and flushed) so the loop re-checks immediately without sleeping.
        While a peer holds a claim the loop goes on without a limit. Work that
        no peer holds and this drain cannot finish is bounded by
        ``3 x DEFAULT_RUN_LIVENESS_WINDOW_SECONDS`` without progress: then it
        warns and returns, relying on complete_run's quiescence backstop (a
        residual PENDING_SINK row fails the run loudly — the resumable
        exactly-once fail-direction — never a silent lost row).
        """
        started = self._monotonic()
        next_warning = started + PEER_WAIT_WARNING_SECONDS
        unheld_work_seconds = 3.0 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
        drain_deadline = started + unheld_work_seconds
        while self._processor.has_peer_active_leases() or self._processor.has_scheduled_work():
            # Authority first, as in wait_for_peer_leases.
            if self._check_coordination_latch is not None:
                self._check_coordination_latch()
            if self._shutdown_event is not None and self._shutdown_event.is_set():
                raise self._make_shutdown_error()

            if self._processor.has_scheduled_work() and drain_and_flush():
                # Made progress this iteration; re-check immediately. The bound
                # measures standstill, not the length of the work.
                drain_deadline = self._monotonic() + unheld_work_seconds
                continue

            # No drainable work this pass but a peer still holds a lease that
            # could yet produce a PENDING_SINK row.  Actively reap a dead peer,
            # then wait briefly.
            if not (self._processor.has_peer_active_leases() or self._processor.has_scheduled_work()):
                break
            self._processor.reap_expired_peer_leases()
            if not (self._processor.has_peer_active_leases() or self._processor.has_scheduled_work()):
                break
            if self._processor.has_peer_active_leases():
                next_warning = self._warn_while_waiting(started, next_warning)
                drain_deadline = self._monotonic() + unheld_work_seconds
            elif self._monotonic() >= drain_deadline:
                slog.warning(
                    "Work that no worker holds stayed open; relying on complete_run quiescence backstop",
                    run_id=self._run_id,
                    waited_seconds=unheld_work_seconds,
                )
                break
            self._sleep(self._poll_interval)
