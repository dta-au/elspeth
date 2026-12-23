"""LeaderFollowerDrain: bounded peer-lease wait + follower pending-sink drain.

Extracted from ``Orchestrator._execute_run`` (archived issue elspeth-6630fb3e31). The
fresh-run method used to inline two near-duplicate bespoke poll / latch / reap /
timeout / sleep loops:

1. **Peer-lease wait** — before the unresolved-scheduler-work invariant fires,
   wait (bounded) for peer followers to finish any in-flight LEASED items so a
   just-claimed row (LEASED, ``pending_sink_name IS NULL``) doesn't trip the
   invariant. In the single-worker case ``has_peer_active_leases()`` is False
   immediately and the loop is skipped.
2. **Follower pending-sink drain** — after the leader's own sink writes, re-drain
   the PENDING_SINK rows produced by follower workers until both no peer holds an
   in-flight lease and no undrained PENDING_SINK row remains.

Both are now ``wait_for_peer_leases()`` and ``drain_pending_sink_work()`` here.
The caller's ``drain_and_flush`` closure accumulates results in pending_tokens
and consumes each group after its sink write. This coordinator owns polling.

Behaviour-preserving. Invariants held exactly:
  - per-iteration order: shutdown → latch → (drain) → reap → recheck → timeout → sleep;
  - timeout BREAKS (never raises) in both loops; the peer wait times out only
    when the run's remaining work has stopped going down and no peer passes
    from node to node;
  - a productive drain iteration ``continue``\\ s without sleeping;
  - the ``slog.warning`` payloads (run_id, still_leased_peers, waited_seconds,
    has_scheduled_work) are unchanged. The event text is preserved; only the
    emitting logger name moves from ``…orchestrator.core`` to this module.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Protocol

import structlog

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

if TYPE_CHECKING:
    import threading
    from datetime import datetime

    from elspeth.contracts.errors import GracefulShutdownError
    from elspeth.contracts.scheduler import RemainingWork

slog = structlog.get_logger(__name__)


class PeerLeaseProcessor(Protocol):
    """The narrow processor surface the drain coordinator polls (duck-typed)."""

    def peer_lease_wait_budget_seconds(self) -> float: ...

    def has_peer_active_leases(self) -> bool: ...

    def has_scheduled_work(self) -> bool: ...

    def reap_expired_peer_leases(self) -> int: ...

    def peer_active_lease_owners(self) -> Sequence[str]: ...

    def remaining_work(self) -> RemainingWork: ...

    def peer_claim_deadlines(self) -> Mapping[str, datetime]: ...

    def seconds_until_open_write_rows_are_free(self) -> float | None: ...

    def peers_that_left_failed_work(self) -> Mapping[str, bool]: ...

    def requeue_rows_of_departed_workers(self) -> int: ...


class LeaderFollowerDrain:
    """Bounded peer-lease wait and follower pending-sink drain for a fresh run.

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
        self._peer_wait_deadline = 0.0
        self._last_check: tuple[RemainingWork, Mapping[str, datetime]] | None = None

    def wait_for_rows_of_open_writes(self) -> None:
        """Wait until a resume can take every row of each output write that is not finished.

        Such a write is finished with exactly the rows it was reserved for. The
        rows of a former leader are free as soon as it has left the run. When
        its registration cannot tell, its leases end by time, one after another,
        and a resume that took the first of them would hold a part of a write.
        Only the leader leases rows for an output, so nobody renews these
        leases, and the wait ends with the last of them. The rows that a joined
        worker processes are not among them, and neither start nor extend it.
        """
        told = False
        while (seconds_left := self._processor.seconds_until_open_write_rows_are_free()) is not None:
            self._raise_if_the_leader_must_end()
            if self._processor.reap_expired_peer_leases():
                continue
            if not told:
                told = True
                slog.warning(
                    "The resume waits for rows of a worker that has ended, because an output write needs all of its rows. "
                    f"It waits for at most {math.ceil(seconds_left)} s."
                )
            self._sleep(self._poll_interval)

    def wait_for_peer_leases(self) -> bool:
        """Wait (bounded) for peer followers to finish in-flight LEASED items.

        Each iteration honours shutdown (SIGINT) and the coordination latch
        (epoch deposition), and reaps a dead peer's expired lease to READY
        within the liveness window.

        Return False when the run did not get closer to its end for
        ``peer_lease_wait_budget_seconds()``. All rounds share one deadline and
        one measure of the work left. When the deadline passes, less work than
        at the last check buys another budget, whether a peer or the leader
        itself did it. So does a claim whose lease was renewed since then: a
        worker renews an item lease only at a node boundary or after a plugin
        call, never on a timer, and a claim has a finite number of both. A
        continuation that is only released, or an item handed out again, buys
        nothing. The work left cannot go down for ever, so the rounds together
        stay bounded.
        """
        peer_wait_seconds = self._processor.peer_lease_wait_budget_seconds()
        while self._processor.has_peer_active_leases():
            # SIGINT during the wait: surface the graceful-shutdown path
            # rather than spinning.
            if self._shutdown_event is not None and self._shutdown_event.is_set():
                raise self._make_shutdown_error()
            # Epoch deposition during the wait: check_and_raise surfaces
            # RunWorkerEvictedError so the deposed leader runs its INTERRUPTED
            # ceremony instead of spinning.
            if self._check_coordination_latch is not None:
                self._check_coordination_latch()
            # Actively reap a dead peer's expired lease (recovers it to READY
            # within the liveness window).
            self._processor.reap_expired_peer_leases()
            if not self._processor.has_peer_active_leases():
                break
            if self._last_check is None:
                self._last_check = (self._processor.remaining_work(), self._processor.peer_claim_deadlines())
                self._peer_wait_deadline = self._monotonic() + peer_wait_seconds
            elif self._monotonic() >= self._peer_wait_deadline:
                work, claims = self._last_check
                self._last_check = (self._processor.remaining_work(), self._processor.peer_claim_deadlines())
                renewed = any(claim in claims and deadline > claims[claim] for claim, deadline in self._last_check[1].items())
                if renewed or self._last_check[0].advanced_since(work):
                    self._peer_wait_deadline = self._monotonic() + peer_wait_seconds
                    continue
                still_leased = self._processor.peer_active_lease_owners()
                slog.warning(
                    "Bounded peer-lease wait timed out; falling through to the unresolved-work invariant",
                    run_id=self._run_id,
                    still_leased_peers=list(still_leased),
                    waited_seconds=peer_wait_seconds,
                )
                return False
            self._sleep(self._poll_interval)
        return True

    def take_back_rows_of_departed_workers(self) -> bool:
        """Return to READY the rows that a worker failed without an outcome before it left the run.

        Return whether there were any; the caller then processes them. A worker
        that failed a row this way ends. Until it has, it is still a member of
        the run, and membership alone admits some of its writes for the row, so
        the leader waits until it has left or maintenance has evicted it for a
        heartbeat that stopped. The wait has no limit of its own: a worker that
        closes slowly is no error of the run. The rounds are bounded by the
        workers that leave: a row that fails again in the leader ends the run
        with its error.
        """
        next_notice = self._monotonic() + DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
        while peers := self._processor.peers_that_left_failed_work():
            self._raise_if_the_leader_must_end()
            if any(peers.values()):
                # More work is owed than at the last check of a peer wait.
                self._last_check = None
                return self._processor.requeue_rows_of_departed_workers() > 0
            self._processor.reap_expired_peer_leases()
            if self._monotonic() >= next_notice:
                next_notice = self._monotonic() + self._processor.peer_lease_wait_budget_seconds()
                slog.warning(
                    f"The run waits for {', '.join(sorted(peers))} to end: it stopped on a row and is still running. "
                    "Its row is processed again after that. You can stop that worker, or this run, at any time."
                )
            self._sleep(self._poll_interval)
        return False

    def _raise_if_the_leader_must_end(self) -> None:
        """Raise for a lost seat, then for a stop.

        A caller that lost its authority sets the stop event as well, and the
        run must not end as if a user had stopped it.
        """
        if self._check_coordination_latch is not None:
            self._check_coordination_latch()
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            raise self._make_shutdown_error()

    def describe_stalled_peers(self) -> str:
        """Say what a wait that returned False had waited for."""
        owners = ", ".join(self._processor.peer_active_lease_owners()) or "none any more"
        return (
            f"The leader waited for the claims of other workers ({owners}), and in "
            f"{self._processor.peer_lease_wait_budget_seconds():g} seconds no worker finished a node or an item. "
            "Stop the workers that hang, then resume the run"
        )

    def drain_pending_sink_work(self, drain_and_flush: Callable[[], bool]) -> None:
        """Re-drain follower PENDING_SINK rows until both conditions are false.

        ``drain_and_flush`` drains, accumulates and flushes follower results.
        It returns True when it made progress (follower results were
        drained and flushed) so the loop re-checks immediately without sleeping.
        Bounded by ``3 x DEFAULT_RUN_LIVENESS_WINDOW_SECONDS``; on timeout it warns
        and returns, relying on complete_run's quiescence backstop (a residual
        PENDING_SINK row fails the run loudly — the resumable exactly-once
        fail-direction — never a silent lost row).
        """
        drain_deadline = self._monotonic() + (3.0 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS)
        while self._processor.has_peer_active_leases() or self._processor.has_scheduled_work():
            if self._shutdown_event is not None and self._shutdown_event.is_set():
                raise self._make_shutdown_error()
            if self._check_coordination_latch is not None:
                self._check_coordination_latch()

            if self._processor.has_scheduled_work() and drain_and_flush():
                # Made progress this iteration; re-check immediately.
                continue

            # No drainable work this pass but a peer still holds a lease that
            # could yet produce a PENDING_SINK row.  Actively reap a dead peer,
            # then wait briefly — bounded.
            if not (self._processor.has_peer_active_leases() or self._processor.has_scheduled_work()):
                break
            self._processor.reap_expired_peer_leases()
            if not (self._processor.has_peer_active_leases() or self._processor.has_scheduled_work()):
                break
            if self._monotonic() >= drain_deadline:
                slog.warning(
                    "Bounded follower-drain wait timed out; relying on complete_run quiescence backstop",
                    run_id=self._run_id,
                    still_leased_peers=list(self._processor.peer_active_lease_owners()),
                    has_scheduled_work=self._processor.has_scheduled_work(),
                    waited_seconds=3.0 * DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                )
                break
            self._sleep(self._poll_interval)
