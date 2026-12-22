"""Report, and on request remove, payload files that no ledger row accounts for.

A run that registers a payload in its own transaction installs the file a
moment before any ledger row names it. A process that dies in that window
leaves a canonical file with no digest row, or a temp that was never renamed.
Retention starts from digest rows, so it finds neither.

A file in flight looks the same on disk, so nothing here decides by looking.
The listing, the unlocked ledger read and the minimum age only choose what to
nominate. A removal also leaves every file that is not older than the start
of the oldest holder still live in this store, because a live run may have
staged it. Each canonical nomination is then decided by the reconcile route
that purge already has: its recount, freeze and DELETING reservation commit
under the namespace lock before the unlink, so a registration that follows
finds a frozen member or a digest row and refuses. A name this module does
not recognise is reported and never opened.
"""

from __future__ import annotations

import math
import os
import re
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice
from threading import Event
from time import monotonic
from types import TracebackType
from typing import Self
from uuid import uuid4

from sqlalchemy import Connection, and_, func, or_, select

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_identity import PayloadBinding, PayloadHolderKind, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadHolderState, PayloadPermitState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, effects, executor
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discovery import PurgeCursor
from elspeth.core.payload_ledger.liveness import LockMode

MIN_AGE_FLOOR_SECONDS = 3600
# File times come from the host clock and holder times from the database clock. The measured difference is
# applied, a file within this margin of a live holder's start is left, and a larger difference is refused.
# A seat or worker whose heartbeat lapsed less than this long ago still counts as live.
CLOCK_MARGIN_SECONDS = 300
# A run that stages a payload reuses an unrecorded file that is already there, and sets the file's time to
# now only when the file is more than this old. So a live run can hold a file whose time is up to this long
# before the run's start. This copies the staging rule's limit until both can name one constant.
STAGED_REUSE_SECONDS = 60
# A file is left for a live holder unless its time is earlier than the holder's start by more than this.
HELD_MARGIN_SECONDS = STAGED_REUSE_SECONDS + CLOCK_MARGIN_SECONDS
_STALL_LIMIT = 3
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
    return STAGED_REUSE_SECONDS + CLOCK_MARGIN_SECONDS


@dataclass(frozen=True, slots=True)
class _Limits:
    """Host-clock bounds. A file changed after ``aged`` is too recent; one changed after ``unheld`` may belong to a live holder."""

    aged: float
    unheld: float

    @property
    def removable(self) -> float:
        return min(self.aged, self.unheld)


@dataclass(frozen=True, slots=True, kw_only=True)
class LeftoverProgress:
    """One bounded step: what one listing page showed and what one ledger window did.

    ``leftovers`` and ``temps`` are the names found old enough and unaccounted
    for at listing time. Only ``removed`` and ``removed_temps`` were deleted.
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
    temps: tuple[effects.OrphanTemp, ...] = ()
    young_temps: tuple[effects.OrphanTemp, ...] = ()
    held_temps: tuple[effects.OrphanTemp, ...] = ()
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
            self.stopped or self.contention or self.stalled or (self.ledger is not None and self.ledger.close not in _SETTLED_CLOSE)
        )


@dataclass(slots=True)
class _Page:
    listed: int = 0
    registered: int = 0
    leftovers: tuple[str, ...] = ()
    young: tuple[str, ...] = ()
    held: tuple[str, ...] = ()
    temps: tuple[effects.OrphanTemp, ...] = ()
    young_temps: tuple[effects.OrphanTemp, ...] = ()
    held_temps: tuple[effects.OrphanTemp, ...] = ()
    attributed_temps: int = 0
    unknown: tuple[effects.UnattributedName, ...] = ()
    vanished: int = 0


def _temp(namespace: str, entry: effects.UnattributedName) -> effects.OrphanTemp | None:
    match = re.fullmatch(r"\.([0-9a-f]{64})\.([0-9a-f]{32})\.tmp", entry.name)
    if match is None or entry.shard != match[1][:2]:
        return None
    return effects.OrphanTemp(namespace=namespace, sha256=match[1], temp_id=match[2])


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
        stop: Event | None = None,
    ) -> None:
        require_no_active_transaction(db.engine)
        if not isinstance(db, LandscapeDB) or not isinstance(binding, PayloadBinding):
            raise PayloadBindingError("Expected a Landscape and a bound payload root")
        if type(policy) is not executor.PurgePolicy or (stop is not None and not isinstance(stop, Event)):
            raise PayloadLedgerError("Expected a bounded sweep policy and cooperative stop event")
        if type(min_age_seconds) not in (float, int) or not MIN_AGE_FLOOR_SECONDS <= min_age_seconds < 2**31:
            raise PayloadLedgerError("Expected a minimum file age of at least one hour")
        if qualification is None:
            if actor_id is not None:
                raise PayloadLedgerError("A report has no actor")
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
        if start is None:
            return _Limits(aged=aged, unheld=math.inf)
        ahead = now.timestamp() - host
        if abs(ahead) > CLOCK_MARGIN_SECONDS:
            raise LeftoverClockError(
                "The database clock and this host's clock differ by more than five minutes while a run or holder is live. "
                "Leftover files cannot be told apart from that run's files. Correct the clocks or wait for the run to end."
            )
        # Strictly earlier than the start, less the margin, in host time.
        return _Limits(aged=aged, unheld=math.nextafter(start.timestamp() - ahead - _held_margin(), -math.inf))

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
            if canonical:
                found = select(digests.c.sha256).where(digests.c.namespace == namespace, digests.c.sha256.in_(canonical))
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
        old_temps: list[effects.OrphanTemp] = []
        young_temps: list[effects.OrphanTemp] = []
        held_temps: list[effects.OrphanTemp] = []

        def sort[T](shard: str, name: str, item: T, old: list[T], young: list[T], held: list[T]) -> None:
            info = stats[shard, name]
            if info is None:
                page.vanished += 1
            elif not effects._regular(info):
                # A link, a folder or a second name is not a payload file, whatever it is called.
                unknown.append(effects.UnattributedName(shard, name))
            elif effects.file_age_anchor(info) > limits.aged:
                young.append(item)
            else:
                # Old enough, but a holder that is still live started before this file's time and may have staged it.
                (old if effects.file_age_anchor(info) <= limits.unheld else held).append(item)

        for key in absent:
            sort(key[:2], key, key, old_keys, young_keys, held_keys)
        for temp in orphans:
            sort(temp.sha256[:2], temp.name, temp, old_temps, young_temps, held_temps)
        page.unknown = tuple(unknown)
        page.leftovers, page.young, page.held = tuple(old_keys), tuple(young_keys), tuple(held_keys)
        page.temps, page.young_temps, page.held_temps = tuple(old_temps), tuple(young_temps), tuple(held_temps)
        return page

    def _batch(self) -> executor.PurgeProgress:
        if self._cutoff is None or self._actor_id is None:
            raise PayloadLedgerError("A report cannot open a ledger window")
        # The live holders and the age are read again just before nomination, so a name that was replaced
        # since the listing, or that a run starting since then may have staged, waits.
        newest = self._limits().removable
        stats = self._stats((key[:2], key) for key in self._canonical)
        self._canonical = tuple(
            key
            for key in self._canonical
            if (info := stats[key[:2], key]) is not None and effects._regular(info) and effects.file_age_anchor(info) <= newest
        )
        ledger = executor.execute_reconcile_batch(
            self._db,
            self._binding,
            candidates=self._canonical,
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
        return LeftoverProgress(
            more=self._more(),
            stopped=stopped,
            contention=contention,
            stalled=stalled,
            listed=page.listed,
            registered=page.registered,
            leftovers=page.leftovers,
            young=page.young,
            held=page.held,
            temps=page.temps,
            young_temps=page.young_temps,
            held_temps=page.held_temps,
            attributed_temps=page.attributed_temps,
            unknown=page.unknown,
            vanished=page.vanished,
            ledger=ledger,
            temp_results=tuple(results),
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
    temps: int = 0
    young_temps: int = 0
    held_temps: int = 0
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
    absent_temps: int = 0
    blocked: bool = False
    finished: bool = False

    def add(self, step: LeftoverProgress) -> None:
        self.listed += step.listed
        self.registered += step.registered
        self.leftovers += len(step.leftovers)
        self.young += len(step.young)
        self.held += len(step.held)
        self.temps += len(step.temps)
        self.young_temps += len(step.young_temps)
        self.held_temps += len(step.held_temps)
        self.attributed_temps += step.attributed_temps
        self.unknown += len(step.unknown)
        self.vanished += step.vanished
        for _, result in step.temp_results:
            if result is effects.TempResult.REMOVED:
                self.removed_temps += 1
            elif result is effects.TempResult.RETAINED:
                self.retained_temps += 1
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
        return self.finished and not (self.removing and (self.blocked or self.pending or self.unresolved or self.failed))

    @property
    def exit_code(self) -> int:
        return 0 if self.complete else 1


def run_sweep(sweep: LeftoverSweep, observe: Callable[[LeftoverProgress], None]) -> LeftoverTotals:
    """Step until the listing and the queued work end, or until a step says to stop."""
    totals = LeftoverTotals(removing=sweep.removing, operation_id=sweep.operation_id)
    while True:
        step = sweep.step()
        totals.add(step)
        observe(step)
        if step.halted or not step.more:
            return totals
