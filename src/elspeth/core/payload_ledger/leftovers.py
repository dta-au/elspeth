"""Report, and on request remove, payload files that no ledger row accounts for.

A run that registers a payload in its own transaction installs the file a
moment before any ledger row names it. A process that dies in that window
leaves a canonical file with no digest row, or a temp that was never renamed.
Retention starts from digest rows, so it finds neither.

A file in flight looks the same on disk, so nothing here decides by looking.
The listing, the unlocked ledger read and the minimum age only choose what to
nominate. A removal also leaves every file that is not older than the start
of the oldest holder still live in this store, because a live run may have
staged it, and every file whose time falls in no span in which a worker on
record in this database was executing a run: nothing this database knows wrote it,
so the database may be older than the folder. Such a file is counted and
never removed. Each canonical nomination is then decided by the reconcile route
that purge already has: its recount, freeze and DELETING reservation commit
under the namespace lock before the unlink, so a registration that follows
finds a frozen member or a digest row and refuses. A name this module does
not recognise is reported and never opened.
"""

from __future__ import annotations

import math
import os
import re
import stat
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import islice
from threading import Event
from time import monotonic
from types import TracebackType
from typing import Self
from uuid import uuid4

from sqlalchemy import ColumnElement, Connection, FromClause, and_, exists, func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_identity import PayloadBinding, PayloadHolderKind, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadDigestState, PayloadHolderState, PayloadPermitState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, effects, executor, inline
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discovery import PurgeCursor
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.liveness import LockMode

MIN_AGE_FLOOR_SECONDS = 3600
# File times come from the host clock and holder times from the database clock. The measured difference is
# applied, a file within this margin of a live holder's start is left, and a larger difference is refused.
# A seat or worker whose heartbeat lapsed less than this long ago still counts as live.
CLOCK_MARGIN_SECONDS = 300
# A file is left for a live holder unless its time is earlier than the holder's start by more than the
# sum of two allowances: the age up to which staging reuses an unrecorded file without giving it a new time
# (so a live run can hold a file whose time is that long before its start), and the clock margin.
# The entry points under which a worker executes rows and so can write a payload file before its record:
# a run's first leader, a leader that resumes or restarts it, and a follower. A worker that only exports,
# reconciles, cancels or finalizes a run is registered under another name and explains no file.
EXECUTING_ENTRY_POINTS = ("run", "resume", "prepared-restart", "join")
# How many files one ledger window takes. The live holders and file times are read just before the window,
# and the removal step does not read them again, so one file per window keeps the time in which a run that
# starts or reuses a file goes unseen to one removal. Measured on SQLite: about 70 ms a file against 60 ms
# with ten files per window.
NOMINATIONS_PER_WINDOW = 1
_STALL_LIMIT = 3
# A run that stores the bytes of a file under removal waits while this process works, and stops when it has
# ended without finishing the removal. So a sweep that halts on contention or on a commit it could not confirm goes on with that one file, and
# takes nothing new, for up to this long before it returns. Longer than one ordinary window on purpose.
SETTLE_SECONDS = 30.0
_SETTLE_PAUSE_SECONDS = 0.2
_SETTLED_CLOSE = (executor.CloseState.NO_EPOCH, executor.CloseState.CLOSED)


def _wall_clock() -> float:
    """The host clock that stamps the files of a local payload root."""
    return time.time()


def _database_clock(conn: Connection) -> datetime:
    """The clock that stamps holders, seats and heartbeats."""
    return read_landscape_decision_time(conn)


class LeftoverClockError(PayloadLedgerError):
    """File times cannot be compared with the start of a live holder."""


def _oldest_live_start_on(conn: Connection, namespace: str, now: datetime) -> datetime | None:
    """The earliest start among the holders of this store that can still stage a payload.

    A staging holder, a share or an unadmitted run is live until its expiry.
    An admitted run is live while it is running and its leader seat or one
    of its other workers has a current heartbeat: the rule a takeover uses
    for a seat whose holder stopped without releasing it.
    """
    h, r, seat, w = holders.c, runs.c, seats.c, workers.c
    recent = now - timedelta(seconds=CLOCK_MARGIN_SECONDS)
    led = select(seat.run_id).where(seat.run_id == r.run_id, seat.leader_worker_id.is_not(None), seat.leader_heartbeat_expires_at >= recent)
    joined = select(w.worker_id).where(w.run_id == r.run_id, w.role != "leader", w.status == "active", w.heartbeat_expires_at >= recent)
    executing = select(r.run_id).where(
        r.run_id == h.holder_id,
        r.payload_generation == h.generation,
        r.status == RunStatus.RUNNING,
        r.completed_at.is_(None),
        or_(led.exists(), joined.exists()),
    )
    admitted = and_(h.kind == PayloadHolderKind.RUN, h.state == PayloadHolderState.ACTIVE, h.expires_at.is_(None), executing.exists())
    reserved = and_(h.expires_at.is_not(None), h.expires_at > recent)
    start = conn.scalar(
        select(func.min(h.created_at)).where(h.namespace == namespace, h.state != PayloadHolderState.RETIRED, or_(admitted, reserved))
    )
    if start is None:
        return None
    if type(start) is not datetime:
        raise PayloadLedgerError("Expected a holder start time")
    return start if start.tzinfo is not None else start.replace(tzinfo=now.tzinfo)


def _held_margin() -> float:
    return inline.STAGING_REFRESH_SECONDS + CLOCK_MARGIN_SECONDS


def _aware(value: datetime, like: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=like.tzinfo)


def _executing_workers(namespace: str) -> tuple[FromClause, tuple[ColumnElement[bool], ...]]:
    """The workers of this store's runs that execute rows, each with the leader seat while the seat still names it."""
    h, r, seat, w = holders.c, runs.c, seats.c, workers.c
    held = (
        select(h.holder_id)
        .where(h.namespace == namespace, h.kind == PayloadHolderKind.RUN, h.holder_id == r.run_id, h.kind == r.payload_holder_kind)
        .exists()
    )
    source = workers.join(runs, r.run_id == w.run_id).outerjoin(seats, (seat.run_id == w.run_id) & (seat.leader_worker_id == w.worker_id))
    return source, (held, w.entry_point.in_(EXECUTING_ENTRY_POINTS))


def _last_span_end_on(conn: Connection, namespace: str, like: datetime) -> datetime | None:
    """The latest end of any span that ``_worker_spans_on`` can give. None when no worker on record executed a run.

    A file later than this is later than everything this database knows
    about a writer, which is how a folder looks to a database older than it.
    """
    seat, w = seats.c, workers.c
    source, executing = _executing_workers(namespace)
    ends = conn.execute(
        select(func.max(w.heartbeat_expires_at), func.max(seat.leader_heartbeat_expires_at)).select_from(source).where(*executing)
    ).one()
    if any(end is not None and type(end) is not datetime for end in ends):
        raise PayloadLedgerError("Expected worker times")
    return max((_aware(end, like) for end in ends if end is not None), default=None)


def _worker_spans_on(conn: Connection, namespace: str, earliest: datetime, latest: datetime) -> tuple[tuple[datetime, datetime], ...]:
    """When a worker that can write a payload was on record, for the workers whose span can contain a time in the range.

    Only a worker that executes a run writes a file before its record, so
    only such a worker gives a span. It starts at the worker's registration
    and ends at the last heartbeat deadline that this worker itself wrote:
    on its own row, and on the leader seat while the seat still names it.
    Times that others write (a completion, an eviction, a departure at the
    end of the run, a later holder of the seat) are not used: they could
    stretch a worker over a time in which it was not there. A deadline that
    is too early only leaves a true leftover in place.
    """
    seat, w = seats.c, workers.c
    source, executing = _executing_workers(namespace)
    found = conn.execute(
        select(w.registered_at, w.heartbeat_expires_at, seat.leader_heartbeat_expires_at)
        .select_from(source)
        .where(
            *executing,
            w.registered_at <= latest,
            or_(w.heartbeat_expires_at >= earliest, seat.leader_heartbeat_expires_at >= earliest),
        )
    )
    spans: list[tuple[datetime, datetime]] = []
    for start, *ends in found:
        if type(start) is not datetime or any(end is not None and type(end) is not datetime for end in ends):
            raise PayloadLedgerError("Expected worker times")
        begin = _aware(start, earliest)
        spans.append((begin, max([begin, *(_aware(end, earliest) for end in ends if end is not None)])))
    return tuple(spans)


@dataclass(frozen=True, slots=True)
class _Limits:
    """Host-clock bounds. A file changed after ``aged`` is too recent; one changed after ``unheld`` may belong to a live holder.

    ``ahead`` is the database clock less the host clock, in seconds, as measured for this read.
    """

    aged: float
    unheld: float
    ahead: float = 0.0
    live_since: datetime | None = None

    @property
    def removable(self) -> float:
        return min(self.aged, self.unheld)


@dataclass(frozen=True, slots=True, kw_only=True)
class LeftoverProgress:
    """One bounded step: what one listing page showed and what one ledger window did.

    ``leftovers`` and ``temps`` are the names found old enough and unaccounted
    for at listing time. Only ``removed`` and ``removed_temps`` were deleted.
    ``later`` counts the unrecorded files of any age whose time is after
    everything this database knows of a writer, and ``refused`` says that a
    removal stopped for them.
    """

    more: bool
    stopped: bool = False
    contention: bool = False
    stalled: bool = False
    listed: int = 0
    registered: int = 0
    leftovers: tuple[str, ...] = ()
    young: tuple[str, ...] = ()
    held: tuple[str, ...] = ()
    unplaced: tuple[str, ...] = ()
    temps: tuple[effects.OrphanTemp, ...] = ()
    young_temps: tuple[effects.OrphanTemp, ...] = ()
    held_temps: tuple[effects.OrphanTemp, ...] = ()
    unplaced_temps: tuple[effects.OrphanTemp, ...] = ()
    leftover_bytes: int = 0
    oldest: float | None = None
    newest: float | None = None
    held_since: datetime | None = None
    later: int = 0
    later_newest: float | None = None
    refused: bool = False
    attributed_temps: int = 0
    unknown: tuple[effects.UnattributedName, ...] = ()
    vanished: int = 0
    ledger: executor.PurgeProgress | None = None
    temp_results: tuple[tuple[effects.OrphanTemp, effects.TempResult], ...] = ()

    @property
    def removed(self) -> tuple[str, ...]:
        if self.ledger is None:
            return ()
        return tuple(
            item.issuance.reservation.member.sha256 for item in self.ledger.dispositions if item.state is PayloadPermitState.REMOVED
        )

    @property
    def removed_temps(self) -> tuple[effects.OrphanTemp, ...]:
        return tuple(temp for temp, result in self.temp_results if result is effects.TempResult.REMOVED)

    @property
    def halted(self) -> bool:
        """The caller must not continue this sweep. A later invocation may."""
        return bool(
            self.stopped
            or self.refused
            or self.contention
            or self.stalled
            or (self.ledger is not None and self.ledger.close not in _SETTLED_CLOSE)
        )


@dataclass(slots=True)
class _Page:
    listed: int = 0
    registered: int = 0
    leftovers: tuple[str, ...] = ()
    young: tuple[str, ...] = ()
    held: tuple[str, ...] = ()
    unplaced: tuple[str, ...] = ()
    temps: tuple[effects.OrphanTemp, ...] = ()
    young_temps: tuple[effects.OrphanTemp, ...] = ()
    held_temps: tuple[effects.OrphanTemp, ...] = ()
    unplaced_temps: tuple[effects.OrphanTemp, ...] = ()
    leftover_bytes: int = 0
    oldest: float | None = None
    newest: float | None = None
    held_since: datetime | None = None
    later: int = 0
    later_newest: float | None = None
    attributed_temps: int = 0
    unknown: tuple[effects.UnattributedName, ...] = ()
    vanished: int = 0


def _temp(namespace: str, entry: effects.UnattributedName) -> effects.OrphanTemp | None:
    match = re.fullmatch(r"\.([0-9a-f]{64})\.([0-9a-f]{32})\.tmp", entry.name)
    if match is None or entry.shard != match[1][:2]:
        return None
    return effects.OrphanTemp(namespace=namespace, sha256=match[1], temp_id=match[2])


def _unaccounted() -> ColumnElement[bool]:
    """Whether a digest row accounts for no file that has its name.

    A removal that ended before its request leaves the first shape: no writer
    ever acquired the digest, and the row holds no receipt and no protection.
    A digest on record as deleted accounts for no file either. An open
    quarantine speaks for whatever has the name.
    """
    d, a, q = digests.c, acquisitions.c, quarantine.c
    acquired = exists().where(a.namespace == d.namespace, a.sha256 == d.sha256)
    disputed = exists().where(q.namespace == d.namespace, q.sha256 == d.sha256, q.clearance_event_id.is_(None))
    returned = and_(d.state == PayloadDigestState.ACTIVE, d.byte_receipt.is_(None), d.protection_hint == 0, ~acquired)
    return and_(or_(d.state == PayloadDigestState.DELETED, returned), ~disputed)


class LeftoverSweep:
    """Use as a context manager. Without a qualification it reports and changes nothing.

    Each step reads at most one listing page and opens at most one canonical
    ledger window and one temp window. No transaction, arbitration scope or
    dispatch authority survives the return. An interrupted sweep leaves
    committed reconcile work that the first step of the next sweep recovers.
    """

    def __init__(
        self,
        db: LandscapeDB,
        binding: PayloadBinding,
        *,
        min_age_seconds: float,
        policy: executor.PurgePolicy,
        actor_id: str | None = None,
        qualification: executor.PurgeQualification | None = None,
        database_is_current: bool = False,
        stop: Event | None = None,
    ) -> None:
        require_no_active_transaction(db.engine)
        if not isinstance(db, LandscapeDB) or not isinstance(binding, PayloadBinding):
            raise PayloadBindingError("Expected a Landscape and a bound payload root")
        if type(policy) is not executor.PurgePolicy or (stop is not None and not isinstance(stop, Event)):
            raise PayloadLedgerError("Expected a bounded sweep policy and cooperative stop event")
        if type(min_age_seconds) not in (float, int) or not MIN_AGE_FLOOR_SECONDS <= min_age_seconds < 2**31:
            raise PayloadLedgerError("Expected a minimum file age of at least one hour")
        if type(database_is_current) is not bool:
            raise PayloadLedgerError("Expected a yes or no on whether this is the newest copy of the database")
        if qualification is None:
            if actor_id is not None or database_is_current:
                raise PayloadLedgerError("A report has no actor and takes no statement about the database")
        else:
            if type(qualification) is not executor.PurgeQualification:
                raise PayloadBindingError("Missing explicit removal qualification")
            qualification.require_target(db, binding)
            if type(actor_id) is not str or not 1 <= len(actor_id) <= 128 or "\x00" in actor_id:
                raise PayloadLedgerError("Expected a removal actor")
        self._db = db
        self._binding = binding
        self._qualification = qualification
        self._policy = policy
        self._actor_id = actor_id
        self._min_age = min_age_seconds
        self._current = database_is_current
        self._stop = stop
        self.operation_id = uuid4().hex
        self._cursor = PurgeCursor()
        self._cutoff: datetime | None = None
        if qualification is not None:
            with db.read_only_connection() as conn:
                self._cutoff = read_landscape_decision_time(conn)
        self._listing = effects.nominate(binding)
        self._exhausted = False
        self._closed = False
        # Earlier committed reconcile work is recovered before any new listing.
        self._ledger_due = qualification is not None
        self._stalls = 0
        self._canonical: tuple[str, ...] = ()
        self._temps: deque[effects.OrphanTemp] = deque()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self._closed = True
        self._listing.close()

    @property
    def removing(self) -> bool:
        return self._qualification is not None

    def _stopping(self) -> bool:
        return self._stop is not None and self._stop.is_set()

    def _more(self) -> bool:
        return self._ledger_due or not self._exhausted or bool(self._canonical or self._temps)

    def _limits_on(self, conn: Connection) -> _Limits:
        """Read the live holders as the ledger rows are read: unlocked, to narrow what is nominated."""
        host = _wall_clock()
        now = _database_clock(conn)
        start = _oldest_live_start_on(conn, self._binding.namespace, now)
        aged = host - self._min_age
        ahead = now.timestamp() - host
        if abs(ahead) > CLOCK_MARGIN_SECONDS:
            raise LeftoverClockError(
                "The database clock and this host's clock differ by more than five minutes. "
                "File times cannot be compared with the times of the runs on record. Correct the clocks and run the command again."
            )
        if start is None:
            return _Limits(aged=aged, unheld=math.inf, ahead=ahead)
        # Strictly earlier than the start, less the margin, in host time.
        return _Limits(
            aged=aged, unheld=math.nextafter(start.timestamp() - ahead - _held_margin(), -math.inf), ahead=ahead, live_since=start
        )

    def _placed(self, limits: _Limits, times: list[float]) -> Callable[[float], bool]:
        """Whether a file time lies in a span in which a run on record was executing, with the clock margin on both sides."""
        if not times:
            return lambda _: False
        margin = timedelta(seconds=CLOCK_MARGIN_SECONDS)
        with self._db.read_only_connection() as conn:
            zone = _database_clock(conn).tzinfo or UTC

            def at(when: float) -> datetime:
                return datetime.fromtimestamp(when + limits.ahead, tz=zone)

            spans = _worker_spans_on(conn, self._binding.namespace, at(min(times)) - margin, at(max(times)) + margin)
        return lambda when: any(start - margin <= at(when) <= end + margin for start, end in spans)

    def _covered_on(self, conn: Connection, limits: _Limits) -> float:
        """The host time up to which this database knows of a worker that could have written a file, with the clock margin."""
        last = _last_span_end_on(conn, self._binding.namespace, _database_clock(conn))
        return -math.inf if last is None else last.timestamp() - limits.ahead + CLOCK_MARGIN_SECONDS

    def _limits(self) -> _Limits:
        with self._db.read_only_connection() as conn:
            return self._limits_on(conn)

    def _stats(self, names: Iterable[tuple[str, str]]) -> dict[tuple[str, str], os.stat_result | None]:
        """What each (shard, name) is now, without following a link. None when the name is gone."""
        found: dict[tuple[str, str], os.stat_result | None] = {}
        by_shard: dict[str, list[str]] = {}
        for shard, name in names:
            by_shard.setdefault(shard, []).append(name)
        if not by_shard:
            return found
        with effects._root(self._binding) as root_fd:
            for shard, members in by_shard.items():
                try:
                    with effects._shard(root_fd, shard) as shard_fd:
                        for name in members:
                            try:
                                found[shard, name] = os.stat(name, dir_fd=shard_fd, follow_symlinks=False)
                            except FileNotFoundError:
                                found[shard, name] = None
                except FileNotFoundError:
                    found.update({(shard, name): None for name in members})
        return found

    def _read_page(self) -> _Page:
        size = self._policy.page_size
        entries = tuple(islice(self._listing, size))
        self._exhausted = len(entries) < size
        namespace = self._binding.namespace
        canonical = sorted({entry.sha256 for entry in entries if isinstance(entry, effects.CanonicalNomination)})
        unknown: list[effects.UnattributedName] = []
        named: dict[str, effects.OrphanTemp] = {}
        for entry in entries:
            if isinstance(entry, effects.UnattributedName):
                temp = _temp(namespace, entry)
                if temp is None:
                    unknown.append(entry)
                else:
                    named[temp.temp_id] = temp
        registered: set[str] = set()
        attributed: set[str] = set()
        with self._db.read_only_connection() as conn:
            limits = self._limits_on(conn)
            covered = self._covered_on(conn, limits)
            if canonical:
                found = select(digests.c.sha256).where(digests.c.namespace == namespace, digests.c.sha256.in_(canonical), ~_unaccounted())
                registered = set(conn.scalars(found))
            if named:
                # A temp identity is unique across namespaces. Any row keeps the file.
                attributed = set(conn.scalars(select(acquisitions.c.temp_id).where(acquisitions.c.temp_id.in_(sorted(named)))))
        absent = [key for key in canonical if key not in registered]
        orphans = [temp for temp_id, temp in sorted(named.items()) if temp_id not in attributed]
        stats = self._stats([(key[:2], key) for key in absent] + [(temp.sha256[:2], temp.name) for temp in orphans])
        page = _Page(listed=len(entries), registered=len(registered), attributed_temps=len(attributed))
        old_keys: list[str] = []
        young_keys: list[str] = []
        held_keys: list[str] = []
        unplaced_keys: list[str] = []
        old_temps: list[effects.OrphanTemp] = []
        young_temps: list[effects.OrphanTemp] = []
        held_temps: list[effects.OrphanTemp] = []
        unplaced_temps: list[effects.OrphanTemp] = []
        placed = self._placed(
            limits,
            [
                effects.file_age_anchor(info)
                for info in stats.values()
                if info is not None and effects._regular(info) and effects.file_age_anchor(info) <= limits.aged
            ],
        )
        times: list[float] = []

        def sort[T](shard: str, name: str, item: T, old: list[T], young: list[T], held: list[T], unplaced: list[T]) -> None:
            info = stats[shard, name]
            if info is None:
                page.vanished += 1
                return
            if not effects._regular(info):
                # A link, a folder or a second name is not a payload file, whatever it is called.
                unknown.append(effects.UnattributedName(shard, name))
                return
            when = effects.file_age_anchor(info)
            if when > covered:
                # Later than every worker on record, whatever its age: the sign of a database older than the folder.
                page.later += 1
                page.later_newest = when if page.later_newest is None else max(page.later_newest, when)
            if when > limits.aged:
                young.append(item)
            elif not placed(when):
                # No run on record was executing at this file's time, so nothing this database knows wrote it.
                unplaced.append(item)
            elif when > limits.unheld:
                # Old enough, but a holder that is still live started before this file's time and may have staged it.
                held.append(item)
            else:
                old.append(item)
                page.leftover_bytes += info.st_size
                times.append(when)

        for key in absent:
            sort(key[:2], key, key, old_keys, young_keys, held_keys, unplaced_keys)
        for temp in orphans:
            sort(temp.sha256[:2], temp.name, temp, old_temps, young_temps, held_temps, unplaced_temps)
        page.unknown = tuple(unknown)
        page.leftovers, page.young, page.held, page.unplaced = tuple(old_keys), tuple(young_keys), tuple(held_keys), tuple(unplaced_keys)
        page.temps, page.young_temps, page.held_temps = tuple(old_temps), tuple(young_temps), tuple(held_temps)
        page.unplaced_temps = tuple(unplaced_temps)
        if held_keys or held_temps:
            page.held_since = limits.live_since
        if times:
            page.oldest, page.newest = min(times), max(times)
        return page

    def _batch(self) -> executor.PurgeProgress:
        if self._cutoff is None or self._actor_id is None:
            raise PayloadLedgerError("A report cannot open a ledger window")
        # The live holders and the age are read again just before nomination, so a name that was replaced
        # since the listing, or that a run starting since then may have staged, waits.
        newest = self._limits().removable
        window, later = self._canonical[:NOMINATIONS_PER_WINDOW], self._canonical[NOMINATIONS_PER_WINDOW:]
        stats = self._stats((key[:2], key) for key in window)
        window = tuple(
            key
            for key in window
            if (info := stats[key[:2], key]) is not None and effects._regular(info) and effects.file_age_anchor(info) <= newest
        )
        self._canonical = window + later
        ledger = executor.execute_reconcile_batch(
            self._db,
            self._binding,
            candidates=window,
            cutoff=self._cutoff,
            actor_id=self._actor_id,
            policy=self._policy,
            qualification=self._qualification,
            cursor=self._cursor,
            stop=self._stop,
        )
        self._cursor = ledger.cursor
        self._canonical = self._canonical[len(ledger.nominated) :]
        return ledger

    def _remove_temps(self, results: list[tuple[effects.OrphanTemp, effects.TempResult]]) -> None:
        if self._qualification is None or self._actor_id is None:
            raise PayloadLedgerError("A report cannot remove a temporary payload")
        older_than = self._limits().removable
        with arbitration.arbitrate(
            self._db,
            self._binding,
            LockMode.EXCLUSIVE,
            limits=self._policy.arbitration,
            deadline=monotonic() + self._policy.batch_seconds,
            owner_id=uuid4().hex,
        ) as scope:
            local = self._qualification.qualify(scope)
            for _ in range(min(scope.batch_limit, len(self._temps))):
                if self._stopping():
                    raise effects.EffectStopped("Payload sweep stopped")
                temp = self._temps[0]
                result = effects.cleanup_orphan_temp(
                    scope,
                    temp,
                    older_than=older_than,
                    operation_id=self.operation_id,
                    actor_id=self._actor_id,
                    local=local,
                    stop=self._stop,
                )
                results.append((temp, result))
                self._temps.popleft()

    def settle(self, seconds: float) -> Iterator[LeftoverProgress]:
        """Finish the removal that was begun, with no new nomination, until it is settled or the time ends.

        Each attempt is the recovery that the next invocation would make
        first. A request whose result is not recorded cannot be finished
        here, and a stop request ends the attempts.
        """
        if self._cutoff is None or self._actor_id is None or self._qualification is None:
            raise PayloadLedgerError("A report has nothing to finish")
        require_no_active_transaction(self._db.engine)
        end = monotonic() + seconds
        while not self._closed:
            try:
                ledger = executor.execute_reconcile_batch(
                    self._db,
                    self._binding,
                    candidates=(),
                    cutoff=self._cutoff,
                    actor_id=self._actor_id,
                    policy=self._policy,
                    qualification=self._qualification,
                    cursor=PurgeCursor(),
                    stop=self._stop,
                )
            except (PayloadCommitUnknown, PayloadContentionError, PayloadDeadlineError):
                ledger = None
            if ledger is not None:
                waiting = ledger.contention or ledger.more or ledger.close not in _SETTLED_CLOSE
                self._ledger_due = waiting
                yield self._progress(_Page(), stopped=ledger.stopped, contention=waiting and not ledger.stopped, ledger=ledger)
                if not waiting or ledger.stopped or ledger.unresolved or ledger.quarantine_ids:
                    return
            if self._stopping() or monotonic() >= end:
                return
            time.sleep(_SETTLE_PAUSE_SECONDS)

    def under_removal(self) -> tuple[str, ...]:
        """Up to ten digests of this store whose removal is recorded as begun and not as ended. Empty when it cannot be read."""
        try:
            with self._db.read_only_connection() as conn:
                found = conn.scalars(
                    select(digests.c.sha256)
                    .where(digests.c.namespace == self._binding.namespace, digests.c.state == PayloadDigestState.DELETING)
                    .order_by(digests.c.sha256)
                    .limit(10)
                )
                return tuple(found)
        except SQLAlchemyError:
            return ()

    def step(self) -> LeftoverProgress:
        """Read one page, or continue queued work, and return what happened."""
        require_no_active_transaction(self._db.engine)
        if self._closed:
            raise PayloadLedgerError("Payload sweep is closed")
        if self._stopping():
            return LeftoverProgress(more=self._more(), stopped=True)
        removing = self.removing
        page = _Page()
        if not self._ledger_due and not self._canonical and not self._temps and not self._exhausted:
            page = self._read_page()
            if removing and page.later and not self._current:
                # Nothing of this page is queued, and the caller must not continue.
                return self._progress(page, refused=True)
            if removing:
                self._canonical = page.leftovers
                self._temps.extend(page.temps)
        ledger = None
        stalled = False
        if removing and (self._ledger_due or self._canonical):
            ledger = self._batch()
            halted = ledger.stopped or ledger.contention or ledger.close not in _SETTLED_CLOSE
            self._ledger_due = ledger.more and not halted
            pending = ledger.more or bool(self._canonical)
            if halted or not pending or ledger.nominated or ledger.dispositions or ledger.pages:
                self._stalls = 0
            else:
                self._stalls += 1
                stalled = self._stalls >= _STALL_LIMIT
        stopped = ledger is not None and ledger.stopped
        contention = ledger is not None and ledger.contention
        results: list[tuple[effects.OrphanTemp, effects.TempResult]] = []
        if removing and self._temps and not (stopped or contention or stalled) and (ledger is None or ledger.close in _SETTLED_CLOSE):
            try:
                self._remove_temps(results)
            except (effects.EffectStopped, PayloadDeadlineError):
                stopped = True
            except PayloadContentionError:
                contention = True
        return self._progress(page, stopped=stopped, contention=contention, stalled=stalled, ledger=ledger, results=tuple(results))

    def _progress(
        self,
        page: _Page,
        *,
        stopped: bool = False,
        refused: bool = False,
        contention: bool = False,
        stalled: bool = False,
        ledger: executor.PurgeProgress | None = None,
        results: tuple[tuple[effects.OrphanTemp, effects.TempResult], ...] = (),
    ) -> LeftoverProgress:
        return LeftoverProgress(
            more=self._more(),
            stopped=stopped,
            refused=refused,
            contention=contention,
            stalled=stalled,
            listed=page.listed,
            registered=page.registered,
            leftovers=page.leftovers,
            young=page.young,
            held=page.held,
            unplaced=page.unplaced,
            temps=page.temps,
            young_temps=page.young_temps,
            held_temps=page.held_temps,
            unplaced_temps=page.unplaced_temps,
            leftover_bytes=page.leftover_bytes,
            oldest=page.oldest,
            newest=page.newest,
            held_since=page.held_since,
            later=page.later,
            later_newest=page.later_newest,
            attributed_temps=page.attributed_temps,
            unknown=page.unknown,
            vanished=page.vanished,
            ledger=ledger,
            temp_results=results,
        )


@dataclass(slots=True)
class LeftoverTotals:
    """Counts over one sweep. Bounded: no list grows with the folder."""

    removing: bool
    operation_id: str
    listed: int = 0
    registered: int = 0
    leftovers: int = 0
    young: int = 0
    held: int = 0
    unplaced: int = 0
    temps: int = 0
    young_temps: int = 0
    held_temps: int = 0
    unplaced_temps: int = 0
    leftover_bytes: int = 0
    oldest: float | None = None
    newest: float | None = None
    held_since: datetime | None = None
    later: int = 0
    later_newest: float | None = None
    refused: bool = False
    attributed_temps: int = 0
    unknown: int = 0
    vanished: int = 0
    removed: int = 0
    removed_bytes: int = 0
    already_absent: int = 0
    now_referenced: int = 0
    occupied: int = 0
    failed: int = 0
    unresolved: int = 0
    quarantined: int = 0
    pending: int = 0
    removed_temps: int = 0
    retained_temps: int = 0
    failed_temps: int = 0
    absent_temps: int = 0
    blocked: bool = False
    finished: bool = False
    # Digests of the files whose removal was begun and is not finished when the sweep returns. At most a few.
    begun: tuple[str, ...] = ()

    def add(self, step: LeftoverProgress) -> None:
        self.listed += step.listed
        self.registered += step.registered
        self.leftovers += len(step.leftovers)
        self.young += len(step.young)
        self.held += len(step.held)
        self.unplaced += len(step.unplaced)
        self.temps += len(step.temps)
        self.young_temps += len(step.young_temps)
        self.held_temps += len(step.held_temps)
        self.unplaced_temps += len(step.unplaced_temps)
        self.leftover_bytes += step.leftover_bytes
        if step.held_since is not None:
            self.held_since = step.held_since if self.held_since is None else min(self.held_since, step.held_since)
        if step.oldest is not None and step.newest is not None:
            self.oldest = step.oldest if self.oldest is None else min(self.oldest, step.oldest)
            self.newest = step.newest if self.newest is None else max(self.newest, step.newest)
        self.later += step.later
        if step.later_newest is not None:
            self.later_newest = step.later_newest if self.later_newest is None else max(self.later_newest, step.later_newest)
        self.refused |= step.refused
        self.attributed_temps += step.attributed_temps
        self.unknown += len(step.unknown)
        self.vanished += step.vanished
        for _, result in step.temp_results:
            if result is effects.TempResult.REMOVED:
                self.removed_temps += 1
            elif result is effects.TempResult.RETAINED:
                self.retained_temps += 1
            elif result is effects.TempResult.FAILED:
                self.failed_temps += 1
            else:
                self.absent_temps += 1
        ledger = step.ledger
        if ledger is not None:
            for item in ledger.dispositions:
                if item.state is PayloadPermitState.REMOVED:
                    self.removed += 1
                    self.removed_bytes += item.removed_bytes or 0
                elif item.state in (PayloadPermitState.ABSENT, PayloadPermitState.LOGICAL):
                    self.already_absent += 1
                else:
                    self.failed += 1
            self.now_referenced += len(ledger.withdrawn)
            self.occupied += len(ledger.occupied)
            # A later window can resolve what an earlier one reported.
            self.unresolved = max(0, self.unresolved + len(ledger.unresolved) - len(ledger.resolved))
            self.quarantined += len(ledger.quarantine_ids)
            # The last window's view of unfinished work is the one that stands.
            self.pending = len(ledger.pending_members)
            self.blocked |= ledger.blocked
        self.blocked |= step.halted
        self.finished = not step.more and not step.halted

    @property
    def complete(self) -> bool:
        """A report is complete when the listing ended. A removal also needs nothing left outstanding."""
        return self.finished and not (
            self.removing and (self.blocked or self.pending or self.unresolved or self.failed or self.failed_temps)
        )

    @property
    def unexplained(self) -> int:
        """Files whose time no run on record covers. They are left and explained, and are not a failure."""
        return self.unplaced + self.unplaced_temps

    @property
    def exit_code(self) -> int:
        return 0 if self.complete and not self.refused else 1


def open_shards(binding: PayloadBinding) -> tuple[str, ...]:
    """The shard folders that a group or others can write to. The listing refuses to enter one."""
    found: list[str] = []
    with effects._root(binding) as root_fd, os.scandir(root_fd) as entries:
        for entry in entries:
            if re.fullmatch(r"[0-9a-f]{2}", entry.name) is None or not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                found.append(entry.name)
    return tuple(sorted(found))


def run_sweep(sweep: LeftoverSweep, observe: Callable[[LeftoverProgress], None]) -> LeftoverTotals:
    """Step until the listing and the queued work end, or until a step says to stop."""
    totals = LeftoverTotals(removing=sweep.removing, operation_id=sweep.operation_id)
    while True:
        try:
            step = sweep.step()
        except PayloadCommitUnknown:
            if not sweep.removing:
                raise
            # The commit may have taken effect. The attempts below read what stands and go on from there.
            attempts = 0
            for attempt in sweep.settle(SETTLE_SECONDS):
                attempts += 1
                totals.add(attempt)
                observe(attempt)
            if not attempts:
                raise
            totals.blocked = True
            totals.finished = False
            totals.begun = sweep.under_removal()
            return totals
        else:
            totals.add(step)
            observe(step)
            if not step.halted and step.more:
                continue
            # A stop request and a refusal are the caller's wish. Everything else that halts a removal is finished first.
            # A request with no recorded result is reported, and no attempt here can finish it.
            unresolved = step.ledger is not None and bool(step.ledger.unresolved or step.ledger.quarantine_ids)
            unfinished = sweep.removing and step.halted and not (step.stopped or step.refused or unresolved)
        if unfinished:
            for attempt in sweep.settle(SETTLE_SECONDS):
                totals.add(attempt)
                observe(attempt)
            totals.finished = False
        if sweep.removing and totals.blocked and not step.refused:
            totals.begun = sweep.under_removal()
        return totals
