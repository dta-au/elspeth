"""Dedicated run-level heartbeat thread (ADR-030 §A.3, slice 4).

Each leader and follower starts a :class:`RunHeartbeatThread` after admission.
The leader stops it before releasing the seat. A follower stops it before
departing its membership.
The thread shares ZERO Python state with the ``RowProcessor`` — it
communicates through :class:`threading.Event` flags:

- ``_stop_event``: set by the owner to signal the thread to exit; also used
  as the clock/sleep primitive via ``_stop_event.wait(interval)`` so that unit
  tests can inject a fast-forwarding ``wait_fn`` without real wall-clock sleeps.
- ``_skip_final_beat_event``: set only for a known-terminal follower whose
  membership row may already be departed, preventing shutdown from
  misclassifying that clean departure as eviction.
- ``_coordination_lost_event``: set by the thread when ``worker_heartbeat``
    returns ``WorkerMembershipLost`` (this worker's registry row left ``active``)
  OR when the snapshot's ``leader_worker_id`` differs from our own worker_id
  (deposed — another process took the seat). The drain loop raises
  :class:`~elspeth.contracts.errors.RunWorkerEvictedError` at the next
  boundary by polling :meth:`check_and_raise`. The FIRST of those two
  observations is latched beside the Event as ``_coordination_lost_reason``
  and carried on that error; the beat loop does not stop at the latch, so a
  later observation is logged but cannot displace the one that latched.
- ``_fatal_event``: set when a Tier-1 integrity failure must be re-raised by
  the drain thread at its next boundary.

Design invariants enforced here:

- **BUSY = liveness-unknown** — a heartbeat ``OperationalError`` whose DBAPI
  evidence is SQLite write-lock contention or PostgreSQL lock/deadlock
  SQLSTATE (``_is_lock_contention``), a ``SQLiteBeginBusy`` (how a refused
  write lock arrives from a SQLCipher Landscape), or a
  rolled-back lease deadline rejection (``LeaseDeadlineExpiredError``), is
  logged at DEBUG and counted toward the ``heartbeat_degraded`` threshold
  ``k``; the thread never sets the latch on either. An ``OperationalError``
  that is NOT contention (unable to open the database file, disk I/O error, a
  readonly database) is an audit-store failure carrying no liveness evidence,
  and latches like any other non-contention failure.
- **Never self-terminate on DB errors** — the per-tick try/except contains
  contention and continues looping; every other error latches a fatal failure
  for the drain thread. A failure of the thread's own clock or diagnostic
  channel also latches a fatal cause before the thread exits. Tier-1 integrity errors
  (e.g. a vanished ``run_workers`` row) are corruption, not contention — they
  latch a fatal exception that ``check_and_raise`` re-raises at the next
  drain boundary (fail closed; the thread still never raises on its own
  stack).
- **Both rows in one transaction** — ``worker_heartbeat`` (the repository
  verb) updates ``run_workers`` and, for the leader, ``run_coordination`` in a
  single BEGIN IMMEDIATE transaction; the two liveness clocks cannot skew in
  the worker-fresher-than-seat direction.
- **Deterministic testability** — inject ``wait_fn`` (defaults to
  ``stop_event.wait``); unit tests step the beat with ``_step_beat()`` and an
  injected ``wait_fn=lambda _: False`` to drive ticks without sleeping. The
  beat itself carries no clock: its deadline is the Landscape database's own
  time (ADR-047). ``now_fn`` (defaults to ``datetime.now(UTC)``) stamps only
  the forensic ``heartbeat_degraded`` record.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.exc import OperationalError

# Module import (not a from-import of TIER_1_ERRORS): the tuple is lazily
# materialized via PEP 562 __getattr__, so only live attribute access sees
# late registrations — a from-import would snapshot a stale/empty tuple.
import elspeth.contracts.errors as contract_errors
from elspeth.contracts.coordination import (
    DEFAULT_RUN_HEARTBEAT_SECONDS,
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    CoordinationSnapshot,
    WorkerMembershipLost,
    WorkerMembershipToken,
)
from elspeth.contracts.errors import RunWorkerEvictedError
from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.lease_deadlines import LeaseDeadlineExpiredError

__all__ = ["RunHeartbeatThread"]

logger = logging.getLogger(__name__)

# After this many consecutive BUSY failures (DB error ticks) the thread emits
# a ``heartbeat_degraded`` coordination event so a later eviction is
# diagnosable as "could not reach the DB" rather than "process died".
_DEFAULT_DEGRADED_THRESHOLD: int = 3


def _is_lock_contention(exc: OperationalError) -> bool:
    """Recognize SQLite busy/locked and PostgreSQL lock/deadlock contention.

    PostgreSQL's DBAPI SQLSTATE is authoritative independently of diagnostic
    text. Lock-not-available and deadlock-victim errors roll back the tick;
    query cancellation (57014) proves no lock contention and remains fatal.
    The optional psycopg drivers expose different foreign exception fields,
    admitted here without requiring either driver on SQLite installations.

    ``begin_write`` takes the WAL write lock at BEGIN IMMEDIATE and raises
    ``OperationalError("database is locked")`` after the 5000 ms busy_timeout
    poll; SQLITE_LOCKED renders as "database table is locked". Both driver
    messages end in "is locked" and neither says anything about this worker's
    liveness, which is what makes the BUSY = liveness-unknown arm legitimate.

    The message is read from the DBAPI exception (``exc.orig``), never from
    ``str(exc)``: SQLAlchemy's rendering appends ``[SQL: <statement>]``, so a
    statement that merely mentions a lock would read as contention. An
    ``OperationalError`` carrying no DBAPI exception at all proves nothing
    about contention and is reported as non-contention — this predicate gates
    a fatal latch, so its unknown case must fail closed.

    PostgreSQL's shorter lock timeout fires before its statement timeout so
    the server reports the specific lock SQLSTATE. Statement timeouts and
    explicit query cancellation remain fatal database failures.

    Every other ``OperationalError`` — unable to open the database file, disk
    I/O error, a readonly database — is an audit-store failure rather than
    contention, and the heartbeat must not silently count it as a busy tick.
    """
    origin = exc.orig
    if origin is None:
        return False
    sqlstate = getattr(origin, "sqlstate", None)
    if sqlstate is None:
        sqlstate = getattr(origin, "pgcode", None)
    if sqlstate is not None:
        return type(sqlstate) is str and sqlstate in {"55P03", "40P01"}
    return "is locked" in str(origin).lower()


class _HeartbeatRepository(Protocol):
    """Repository operations required by ``RunHeartbeatThread``."""

    def worker_heartbeat(
        self, *, member_token: WorkerMembershipToken, window_seconds: float
    ) -> CoordinationSnapshot | WorkerMembershipLost: ...

    def record_heartbeat_degraded(self, *, member_token: WorkerMembershipToken, failures: int, now: datetime) -> None: ...


class RunHeartbeatThread:
    """Daemon thread that beats the run-worker (and, for leaders, the seat) row.

    Lifecycle::

        thread = RunHeartbeatThread(repo, member_token=member_token, now_fn=..., ...)
        thread.start()
        try:
            # run body — call thread.check_and_raise() at every boundary
            ...
        finally:
            thread.stop()   # blocks until the thread exits

    Parameters
    ----------
    repo:
        :class:`~elspeth.core.landscape.run_coordination_repository.RunCoordinationRepository`
        instance backed by the run's engine, typed structurally here to avoid
        importing the concrete repository into the orchestrator layer.
    member_token:
        This worker's :class:`~elspeth.contracts.coordination.WorkerMembershipToken`
        (run_id + worker_id). The heartbeat is a MEMBER write (ADR-030 D4):
        a follower carries the token ``admit_follower`` returned, a leader
        derives its own from its coordination token
        (``CoordinationToken.membership``). Also used to detect seat
        deposition (snapshot ``leader_worker_id`` ≠ our ``worker_id``).
    heartbeat_seconds:
        Beat cadence; defaults to
        :data:`~elspeth.contracts.coordination.DEFAULT_RUN_HEARTBEAT_SECONDS`
        (15 s).
    window_seconds:
        Liveness window passed to ``worker_heartbeat``; defaults to
        :data:`~elspeth.contracts.coordination.DEFAULT_RUN_LIVENESS_WINDOW_SECONDS`
        (80 s).
    now_fn:
        Callable returning the current UTC datetime, used only for the
        forensic ``recorded_at`` of the ``heartbeat_degraded`` event; the
        beat's deadline is database time (ADR-047).
    wait_fn:
        Called as ``wait_fn(interval_seconds) -> bool`` (same signature as
        :meth:`threading.Event.wait`); returns ``True`` when the stop event
        was signalled.  Defaults to ``_stop_event.wait``.  Inject
        ``lambda _: False`` in unit tests to step beats synchronously.
    degraded_threshold:
        Number of consecutive busy failures before a ``heartbeat_degraded``
        event is recorded.
    stop_timeout_seconds:
        Maximum time shutdown waits for the thread. Exceeding this raises
        ``TimeoutError`` so teardown cannot release a seat while a beat is
        still in flight.
    """

    def __init__(
        self,
        repo: _HeartbeatRepository,
        *,
        member_token: WorkerMembershipToken,
        heartbeat_seconds: float = DEFAULT_RUN_HEARTBEAT_SECONDS,
        window_seconds: float = DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        now_fn: Callable[[], datetime] | None = None,
        wait_fn: Callable[[float], bool] | None = None,
        degraded_threshold: int = _DEFAULT_DEGRADED_THRESHOLD,
        stop_timeout_seconds: float = 30.0,
    ) -> None:
        if not math.isfinite(stop_timeout_seconds) or stop_timeout_seconds <= 0:
            raise ValueError("stop_timeout_seconds must be finite and positive")
        self._repo = repo
        self._token = member_token
        self._heartbeat_seconds = heartbeat_seconds
        self._window_seconds = window_seconds
        self._now_fn: Callable[[], datetime] = now_fn if now_fn is not None else lambda: datetime.now(UTC)
        self._degraded_threshold = degraded_threshold
        self._stop_timeout_seconds = stop_timeout_seconds

        self._stop_event = threading.Event()
        self._skip_final_beat_event = threading.Event()
        # wait_fn defaults to _stop_event.wait after construction so that
        # injected wait_fn overrides are honoured while still allowing the
        # default binding to reference the instance's own Event.
        self._wait_fn: Callable[[float], bool] = wait_fn if wait_fn is not None else self._stop_event.wait

        self._coordination_lost_event = threading.Event()
        # WHICH coordination loss was observed, latched beside the Event by
        # _latch_coordination_lost and read by check_and_raise. ``None`` until
        # one is observed: before the first beat nothing has been witnessed,
        # and a raiser that cannot name the loss must say so rather than assert
        # one — RunWorkerEvictedError renders a None reason as its base message
        # verbatim.
        self._coordination_lost_reason: str | None = None

        # Fatal-integrity latch (elspeth-d0ce4e12af): a Tier-1 error from
        # worker_heartbeat is corruption, not contention — the beat thread
        # stores it here and check_and_raise() re-raises it at the drain
        # boundary. Same single-writer/single-reader Event+attribute shape as
        # the coordination-lost latch; DISTINCT from it so the follower
        # finalize-departure read-only view (coordination_lost) is unaffected.
        self._fatal_event = threading.Event()
        self._fatal_exc: BaseException | None = None

        self._thread = threading.Thread(target=self._run, daemon=True, name=f"run-heartbeat:{member_token.run_id[:8]}")
        self._consecutive_busy: int = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the background thread."""
        self._thread.start()

    def stop(self, *, final_beat: bool = True) -> None:
        """Signal the thread to stop and join within the shutdown budget.

        Must be called (in a ``finally`` block) before every ``release_seat``
        call so that the thread cannot beat the seat after the release vacates
        it.  A follower that has already observed terminal run state may pass
        ``final_beat=False``: finalization can atomically depart its membership
        row before the follower stops, so another beat would misclassify that
        clean departure as eviction.  Idempotent — safe to call more than once.
        """
        if not final_beat:
            self._skip_final_beat_event.set()
        self._stop_event.set()
        if self._thread.ident is None:
            return
        self._thread.join(timeout=self._stop_timeout_seconds)
        if self._thread.is_alive():
            # Do not pretend the thread quiesced: callers must not release a
            # seat that an in-flight beat could still extend. If the blocked
            # call later returns, exit without starting another final beat.
            self._skip_final_beat_event.set()
            raise TimeoutError(f"run heartbeat for {self._token.run_id!r} did not stop within {self._stop_timeout_seconds}s")

    @property
    def coordination_lost(self) -> bool:
        """True when the heartbeat latch is set (worker row left 'active').

        Read-only view for callers that need to test the flag WITHOUT raising
        (e.g. the follower drain loop discriminates between a finalize-departure
        clean exit and a true eviction before propagating
        :class:`~elspeth.contracts.errors.RunWorkerEvictedError`).
        """
        return self._coordination_lost_event.is_set()

    def check_and_raise(self) -> None:
        """Raise the latched coordination failure, if any.

        Call this at every claim/node boundary in the drain loop.  The thread
        itself never raises on the drain thread — it only sets a latch and
        lets the drain raise cleanly at its next checkpoint.

        Checked in fail-closed priority order:

        1. Fatal-integrity latch — a Tier-1 error captured by the beat thread
           (e.g. ``AuditIntegrityError`` for a vanished registry row) is
           re-raised verbatim; audit corruption outranks eviction semantics.
        2. Coordination-lost latch — ``WorkerMembershipLost`` or seat
           deposition raises
           :class:`~elspeth.contracts.errors.RunWorkerEvictedError`, carrying
           the latched ``reason`` so the operator can tell WHICH of the two
           coordination losses occurred.
        """
        self.raise_fatal_failure()
        if self._coordination_lost_event.is_set():
            # Read after the Event check: the latch is one-shot
            # (_latch_coordination_lost assigns the reason BEFORE setting the
            # Event and never rewrites it afterwards), so the Event supplies
            # the happens-before edge AND the value cannot change between the
            # publication check and the raise — the reported loss is always the
            # one that actually latched.
            raise RunWorkerEvictedError(
                worker_id=self._token.worker_id,
                run_id=self._token.run_id,
                reason=self._coordination_lost_reason,
            )

    def raise_fatal_failure(self) -> None:
        """Surface fatal thread failures, including the final shutdown beat.

        Owners call this after joining and completing mandatory teardown.
        Membership loss is deliberately separate: finalization may already
        have departed the membership, but cannot excuse an integrity failure.
        """
        if self._fatal_event.is_set():
            if self._fatal_exc is None:
                # Unreachable by construction (exc stored before the event is
                # set, same thread) — but a bare latch must still fail closed.
                raise contract_errors.OrchestrationInvariantError("fatal heartbeat latch set without a stored exception")
            raise self._fatal_exc

    # ------------------------------------------------------------------
    # Internal — the beat loop
    # ------------------------------------------------------------------

    def _run(self) -> None:
        """Beat until stopped; transport failures of the thread itself too."""
        try:
            while not self._wait_fn(self._heartbeat_seconds):
                self._beat_once()
            # Join includes a final beat unless membership already departed.
            if not self._skip_final_beat_event.is_set() and not self._coordination_lost_event.is_set():
                self._beat_once()
        except BaseException as exc:
            # A failure of the clock or last-resort logger is outside the
            # repository handlers. Transport it to the owner too: an uncaught
            # daemon exception would otherwise leave a healthy-looking latch.
            self._capture_fatal(exc)

    def _capture_fatal(self, exc: BaseException) -> None:
        """Publish the first fatal cause; later failures keep their own logs.

        Only the beat thread writes this latch. The drain reads the exception
        after the event is set, so its identity cannot change between the
        publication check and the raise, even when another beat fails.
        """
        if not self._fatal_event.is_set():
            self._fatal_exc = exc
            self._fatal_event.set()
        elif self._fatal_exc is not exc:
            if self._fatal_exc is None:
                raise contract_errors.OrchestrationInvariantError("fatal heartbeat latch set without a stored exception")
            self._fatal_exc.add_note(f"Additional heartbeat failure: {type(exc).__name__}")

    def _latch_coordination_lost(self, reason: str) -> None:
        """Publish the FIRST coordination loss; later observations keep their logs.

        Same one-shot discipline as :meth:`_capture_fatal`. Only the beat thread
        writes this latch, and the reason is assigned before the event is set
        and never rewritten after, so the drain — which reads the reason only
        once the event is set — cannot report a loss other than the one that
        latched.

        The guard is load-bearing, not defensive: ``_run`` has no break on this
        latch, so ``_beat_once`` re-enters on every subsequent tick and the site
        that fired fires AGAIN while its condition holds. Both conditions
        persist — a membership refusal is permanent under single-use identity, and
        a deposed leader whose row is still 'active' keeps receiving a snapshot
        naming the foreign seat holder. Without the guard each of those repeats
        would store into a field the drain thread reads once it has seen the
        Event, and the Event orders only the FIRST publication. Whether the
        OTHER site can also fire after the first is not something this module
        establishes, and the guard does not depend on it.
        """
        if not self._coordination_lost_event.is_set():
            self._coordination_lost_reason = reason
            self._coordination_lost_event.set()

    def _beat_once(self) -> None:
        """Execute one heartbeat tick; NEVER raises.

        Outcomes:
        1. ``worker_active=True``, and (if leader) snapshot
           ``leader_worker_id==our_id`` → healthy; reset busy counter.
        2. ``WorkerMembershipLost`` (the membership fence refused this beat —
           ADR-030 D4; the repository returns the refusal as this declared
           outcome) → coordination lost; latch the flag.
           For a LEADER ONLY: foreign ``leader_worker_id`` (deposed) also
           latches.  A follower seeing a foreign leader is the NORMAL case
           (the follower is never the leader); follower deposed-latch is
           triggered only by ``WorkerMembershipLost`` (eviction/departure).
        3. ``TIER_1_ERRORS`` (audit-integrity / framework invariant, e.g. a
           vanished registry row) → corruption, not contention: latch the
           exception for ``check_and_raise()`` to re-raise at the next drain
           boundary (fail closed); never raises on this thread's stack.
        4. Lock contention ``OperationalError`` (``_is_lock_contention``:
           SQLite lock contention or PostgreSQL lock timeout) or
           ``SQLiteBeginBusy`` (the same refusal from SQLCipher) →
           liveness-unknown; DEBUG log, count toward degraded threshold,
           continue.
        5. Any other ``OperationalError`` (unable to open the database file,
           disk I/O error, readonly database) → an audit-store failure with no
           liveness evidence: latch it for the drain thread and log it.
        6. Any other exception (programming error / repository contract
           regression) → latch the failure for the drain thread and log it.

        ADR-030 §B: ``snapshot.worker_role`` discriminates leader vs follower
        so that the deposed-latch is role-gated.  The field defaults to
        "leader" for backward-compat with tests that construct snapshots
        without the field.
        """
        try:
            snapshot = self._repo.worker_heartbeat(
                member_token=self._token,
                window_seconds=self._window_seconds,
            )
            # Reset busy counter on any successful DB round-trip.
            self._consecutive_busy = 0

            # LATCH: evicted/departed — our registry row left 'active'.
            # Applies to BOTH leaders and followers: if the run_workers row is
            # no longer active the worker must stop (evicted by leader, or
            # departed at finalize).
            if isinstance(snapshot, WorkerMembershipLost):
                logger.warning(
                    "run_heartbeat: worker %r row left 'active' in run %r (evicted or departed)",
                    self._token.worker_id,
                    self._token.run_id,
                )
                # Only what this outcome actually witnesses: the membership
                # fence refused the beat. WorkerMembershipLost carries no seat
                # state and does not distinguish eviction from departure, so
                # the reason names neither.
                self._latch_coordination_lost(
                    "heartbeat refused by the membership fence: our run_workers row is no longer 'active' (no seat state observed)"
                )
                return

            # LATCH: deposed — seat taken by another process.
            # LEADER ONLY: a leader seeing a foreign leader_worker_id means it
            # has been deposed and must stop.  A FOLLOWER seeing a foreign
            # leader_worker_id is the NORMAL, HEALTHY case (§B.2: trigger
            # evaluation is leader-only; the follower always has a different
            # leader_worker_id from its own worker_id) and must NOT latch.
            is_leader = snapshot.worker_role == "leader"
            if is_leader and snapshot.leader_worker_id is not None and snapshot.leader_worker_id != self._token.worker_id:
                logger.warning(
                    "run_heartbeat: seat taken by %r (our worker_id=%r) in run %r",
                    snapshot.leader_worker_id,
                    self._token.worker_id,
                    self._token.run_id,
                )
                self._latch_coordination_lost(f"seat taken by {snapshot.leader_worker_id!r} (our worker_id={self._token.worker_id!r})")
                return

        except contract_errors.TIER_1_ERRORS as exc:
            # FATAL: audit-integrity / framework-invariant failure — e.g. the
            # worker's registry row vanished (corruption/tampering, not
            # contention). The swallow-and-continue doctrine is scoped to DB
            # contention; a logical integrity assertion must fail closed
            # (elspeth-d0ce4e12af). The thread never raises on its own stack:
            # latch the exception and let check_and_raise() surface it at the
            # next drain boundary.
            self._capture_fatal(exc)
            logger.error(
                "run_heartbeat: Tier-1 integrity failure for worker %r in run %r — failing closed at next drain boundary",
                self._token.worker_id,
                self._token.run_id,
                exc_info=exc,
            )
        except (OperationalError, SQLiteBeginBusy, LeaseDeadlineExpiredError) as exc:
            if isinstance(exc, OperationalError) and not _is_lock_contention(exc):
                # NOT contention: an operational failure of the audit store
                # itself (unable to open the database file, disk I/O error, a
                # readonly database). It carries no evidence about this
                # worker's liveness, so counting it as a busy tick would let
                # the run keep traversing while its beat never lands. Fail
                # closed at the next drain boundary, like every other
                # non-contention failure this thread sees.
                self._capture_fatal(exc)
                logger.error(
                    "run_heartbeat: non-contention operational failure for worker %r in run %r — failing closed at next drain boundary",
                    self._token.worker_id,
                    self._token.run_id,
                    exc_info=exc,
                )
                return
            # BUSY = liveness-unknown (design §A.3): count toward degraded
            # threshold but never crash and never set the latch. A deadline
            # guard rejects before commit and rolls the heartbeat back; the
            # next tick starts a new operation.
            self._consecutive_busy += 1
            logger.debug(
                "run_heartbeat: busy for worker %r in run %r (consecutive=%d): %s",
                self._token.worker_id,
                self._token.run_id,
                self._consecutive_busy,
                exc,
            )
            if self._consecutive_busy >= self._degraded_threshold:
                self._emit_degraded()
        except Exception as exc:
            # Keep the heartbeat thread alive while making the owned-contract
            # failure authoritative at the next drain boundary.
            self._capture_fatal(exc)
            logger.error(
                "run_heartbeat: unexpected error for worker %r in run %r — failing closed at next drain boundary",
                self._token.worker_id,
                self._token.run_id,
                exc_info=exc,
            )

    def _emit_degraded(self) -> None:
        """Emit the ``heartbeat_degraded`` event; latches any failure, never raises.

        ``record_heartbeat_degraded`` delegates to the repository's
        best-effort recorder, which already catches every ``SQLAlchemyError``
        and a busy SQLCipher BEGIN (``SQLiteBeginBusy``) and reports it as the
        declared ``LOST_TO_DB_FAULT`` result, so a store that is busy or
        refuses the write never reaches this frame. Anything that does
        reach it is a breach of that owned contract rather than a DB
        availability event, and is latched for ``check_and_raise`` at the next
        drain boundary. Raising on this stack instead would kill the beat
        thread before it can latch coordination-lost, so the latch is the
        fail-closed form available here.
        """
        try:
            self._repo.record_heartbeat_degraded(
                member_token=self._token,
                failures=self._consecutive_busy,
                now=self._now_fn(),
            )
        except contract_errors.TIER_1_ERRORS as exc:
            self._capture_fatal(exc)
            logger.error("run_heartbeat: degraded event integrity failed", exc_info=exc)
        except Exception as exc:
            # Every remaining failure — a broken repository contract, a
            # programming fault — is authoritative, not DB availability. The
            # caller is an exception handler, so re-raising here would kill
            # the beat thread instead of notifying its owner.
            self._capture_fatal(exc)
            logger.error("run_heartbeat: degraded event invariant failed", exc_info=exc)

    # ------------------------------------------------------------------
    # Test seam: step a single beat synchronously
    # ------------------------------------------------------------------

    def _step_beat(self) -> None:
        """Execute exactly one ``_beat_once()`` call on the caller's thread.

        FOR UNIT TESTS ONLY.  Do NOT call from the drain loop.
        """
        self._beat_once()
