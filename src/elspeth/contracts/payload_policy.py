"""Bounded scheduling and storage inputs shared by payload clients."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from time import monotonic

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.payload_identity import PayloadLedgerError


def _seconds(value: float) -> None:
    if type(value) not in (float, int) or not 0 <= value <= 2**31 - 1:
        raise PayloadLedgerError("expected a finite, nonnegative scheduling interval")


class OperationDeadline(float):
    """The monotonic time by which one ledger operation must end, apart from its own work and held locks.

    The budget limits what the operation waits for, not what it does: the size
    of a payload and the speed of its storage or of the database must not end
    a run. So the clock stands still while the operation works. Every phase
    is given this same object, and a wait for a lock that somebody else holds
    is added to it. Compare :func:`deadline_end`, not the number itself,
    which is the end as first set.
    """

    def __init__(self, _end: float) -> None:
        self._added = 0.0
        self._at_work = 0
        self._work_began = 0.0
        # How often the statement limit was doubled for work that took longer.
        self.statement_factor = 1

    def extend(self, seconds: float) -> None:
        self._added += seconds

    def start_work(self) -> None:
        if self._at_work == 0:
            self._work_began = monotonic()
        self._at_work += 1

    def end_work(self, *, spent: bool) -> None:
        """End a period of work. When it is not ``spent`` well, its time counts after all."""
        self._at_work -= 1
        if self._at_work == 0 and spent:
            self._added += monotonic() - self._work_began

    @property
    def end(self) -> float:
        working = monotonic() - self._work_began if self._at_work else 0.0
        return float(self) + self._added + working


@contextmanager
def own_work(*deadlines: float) -> Iterator[None]:
    """Work of the operation itself, which none of its deadlines counts, however it ends."""
    clocks = [deadline for deadline in deadlines if isinstance(deadline, OperationDeadline)]
    for clock in clocks:
        clock.start_work()
    try:
        yield
    finally:
        for clock in clocks:
            clock.end_work(spent=True)


def deadline_end(deadline: float) -> float:
    """When ``deadline`` is reached now. A plain number is a fixed end."""
    return deadline.end if isinstance(deadline, OperationDeadline) else deadline


@dataclass(frozen=True, slots=True, kw_only=True)
class ArbitrationLimits:
    """Explicit scheduling inputs. No deployment policy is implied."""

    writer_advisory_seconds: float
    purge_advisory_seconds: float
    preference_seconds: float
    cooldown_seconds: float
    lock_timeout_ms: int
    statement_timeout_ms: int
    idle_timeout_ms: int
    confirmation_timeout_ms: int
    completion_timeout_ms: int
    batch_limit: int
    fallback_batch_limit: int

    def __post_init__(self) -> None:
        for seconds in (self.writer_advisory_seconds, self.purge_advisory_seconds, self.preference_seconds, self.cooldown_seconds):
            _seconds(seconds)
        if min(self.preference_seconds, self.cooldown_seconds) < 0.001:
            raise PayloadLedgerError("preference and cooldown must span at least one database clock tick")
        for value in (
            self.lock_timeout_ms,
            self.statement_timeout_ms,
            self.idle_timeout_ms,
            self.confirmation_timeout_ms,
            self.completion_timeout_ms,
            self.batch_limit,
            self.fallback_batch_limit,
        ):
            if type(value) is not int or not 1 <= value <= 2**31 - 1:
                raise PayloadLedgerError("expected a positive 32-bit limit")
        if self.lock_timeout_ms >= self.statement_timeout_ms or self.fallback_batch_limit > self.batch_limit:
            raise PayloadLedgerError("inconsistent lock, statement or batch limits")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReopenPolicy:
    """Caller-supplied retry limits for shard and canonical name lookup."""

    shared: bool
    max_reopens: int
    retry_seconds: float
    budget_seconds: float

    def __post_init__(self) -> None:
        if type(self.shared) is not bool or type(self.max_reopens) is not int or self.max_reopens < 1:
            raise ValueError("Expected a mount classification and a positive reopen limit")
        for interval in (self.retry_seconds, self.budget_seconds):
            try:
                if type(interval) not in (int, float) or not math.isfinite(interval) or interval < 0:
                    raise ValueError("Expected a finite nonnegative reopen interval")
            except OverflowError as exc:
                raise ValueError("Reopen interval exceeds floating-point range") from exc


_LIMITS = ArbitrationLimits(
    writer_advisory_seconds=0.12,
    purge_advisory_seconds=0.3,
    preference_seconds=10,
    cooldown_seconds=5,
    # Provisional until measured. A limit that is reached must not end a run
    # needlessly, so change these on evidence from the retry counters.
    # The lock wait covers BEGIN IMMEDIATE on SQLite, including unrelated
    # writers, and matches the busy timeout of a Landscape connection. Other
    # Landscape writes repeat that wait; a ledger phase has its own budget.
    # A statement contains its lock wait, so its limit stays the longer one.
    lock_timeout_ms=5000,
    statement_timeout_ms=6000,
    idle_timeout_ms=10000,
    # A confirmation read holds no lock. It may outlast the operation budget
    # by this much, because only it can decide a commit that was sent.
    confirmation_timeout_ms=5000,
    # The seal or abort of a claim that committed late may outlast the
    # operation budget by this much: one full lock wait.
    completion_timeout_ms=5000,
    batch_limit=10,
    fallback_batch_limit=2,
)


# Provisional until 1.0: the count and the second are uncalibrated. The second runs from the first repeat.
_REOPEN = ReopenPolicy(shared=False, max_reopens=8, retry_seconds=0, budget_seconds=1)


# Members that a check of a whole manifest reads at a time.
_MANIFEST_PAGE = 100


@dataclass(frozen=True, slots=True, kw_only=True)
class RunPayloadPolicy:
    """Bound each operation independently within a DB-timed staging lease."""

    limits: ArbitrationLimits = _LIMITS
    reopen_policy: ReopenPolicy = _REOPEN
    read_user_id: str | None = None
    read_auth_provider_type: str | None = None
    read_content_hashes: frozenset[str] = frozenset()
    max_members: int = 4
    # Payloads that are stored already are taken over in larger pages. A page
    # costs about the same statements and commits whatever its size. No bytes
    # are kept, and no database lock is held while the files are read. The
    # first page has ``max_members``. Each next one has twice as many up to this
    # number, or half as many after a page that took long. Measured with
    # payloads of 2 kB: a page of 100 saves a further 0.5 ms a payload, and
    # another writer waits longer for it. A page of a source pin names at most 100.
    adopt_members: int = 50
    # Content that one such page reads. A larger payload is a page of its own.
    adopt_bytes: int = 64 * 1024 * 1024
    staging_duration: timedelta = timedelta(minutes=10)
    # Provisional until measured. All attempts of one ledger operation share
    # this budget. It limits waits only. A wait for a held lock and the
    # operation's own work are not counted. With the completion of a late
    # claim and the last confirmation read it must stay shorter than the run
    # liveness window.
    # It is longer than the grace of a serving process that is asked to
    # stop: a stop during a longer stall ends that process hard, and the run
    # continues by takeover or resume. A wait for a removal by retention is
    # not cut to it: that ends when nothing has shown for this long that the
    # removal goes on.
    operation_seconds: float = 30
    window_seconds: float = DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

    def __post_init__(self) -> None:
        read_identity = (self.read_user_id, self.read_auth_provider_type)
        if (
            not isinstance(self.limits, ArbitrationLimits)
            or not isinstance(self.reopen_policy, ReopenPolicy)
            or (read_identity != (None, None) and any(type(value) is not str or not value.strip() for value in read_identity))
            or type(self.read_content_hashes) is not frozenset
            or any(type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in self.read_content_hashes)
            or type(self.max_members) is not int
            or self.max_members < 1
            or type(self.adopt_members) is not int
            or self.adopt_members < 1
            or type(self.adopt_bytes) is not int
            or self.adopt_bytes < 1
            or not isinstance(self.staging_duration, timedelta)
            or self.staging_duration <= timedelta(0)
            or any(type(s) not in (int, float) or not 0 < s < float("inf") for s in (self.operation_seconds, self.window_seconds))
        ):
            raise PayloadLedgerError("Expected explicit positive payload runtime limits")

    def deadline(self, *, members: int = 0) -> OperationDeadline:
        """The end of one operation. One that reads a whole manifest has the time of an operation for each page of it."""
        return OperationDeadline(monotonic() + self.operation_seconds * max(1, -(-members // _MANIFEST_PAGE)))

    def adoption_deadline(self, members: int) -> OperationDeadline:
        """The end of one page of a take-over, which reads every file: a larger page has the time of the smaller ones it replaces."""
        return OperationDeadline(monotonic() + self.operation_seconds * max(1, -(-members // self.max_members)))

    @classmethod
    def for_storage(cls, *, shared: bool) -> RunPayloadPolicy:
        """Use shared semantics for shared or uncertain mounts.

        These scheduling values are provisional. A shared lookup miss stays
        transient even if the bounded reopen attempts all return ENOENT.
        """
        if type(shared) is not bool:
            raise PayloadLedgerError("Expected a storage classification")
        return cls(reopen_policy=replace(_REOPEN, shared=True, retry_seconds=0.25)) if shared else cls()
