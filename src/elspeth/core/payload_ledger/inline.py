"""Register an executing RUN's payloads inside the transaction that records them.

Staging runs outside any transaction: one read of the digest rows, then the
byte work, then an exact seal that no ledger row backs yet. Registration runs
inside the owner's write transaction: it locks and checks the authority, rereads
the digest rows under the namespace lock, compares them and the files with what
staging saw, and inserts the attempt, acquisition and claim already sealed
beside the publication. Any difference is refused before the first write.

Only two digest shapes are registered here: a digest with no row whose bytes
the caller supplies, and an ACTIVE, receipted, protected digest. The first
install of a digest carries a receipt that every writer computes alike, so
writers that stage the same new bytes at once share one digest row. No lock
orders their installs: a file that another writer's identical install has
replaced is verified again in place and kept. Every other
shape, and every acquisition this module cannot prove safe, returns to the
two-phase protocol in ``store.py``, which stays the authority for its refusals.

An entry is the only memory of a staged attempt. Whether its registration
committed is never remembered from the commit call: an entry whose transaction
has ended is read back from the claims before it is trusted.
"""

from __future__ import annotations

import errno
import json
import os
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import batched
from random import uniform
from threading import Lock, RLock
from time import monotonic, sleep, time
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import uuid4
from weakref import ReferenceType, WeakKeyDictionary, ref

from sqlalchemy import BindParameter, Connection, DateTime, Executable, Row, bindparam, func, literal, null, select
from sqlalchemy.engine import Engine, RootTransaction
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import RunLeadershipLostError, RunMembershipLostError, SchedulerLeaseLostError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAttemptError,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadPublicationError,
    PayloadRunMode,
    PayloadUnderRemovalError,
)
from elspeth.contracts.payload_policy import OperationDeadline, deadline_end, own_work
from elspeth.contracts.payload_store import IntegrityError
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.fenced_proofs import open_fenced_proofs, proofs_on
from elspeth.core.landscape.journal import defer_journal_delivery
from elspeth.core.landscape.lease_deadlines import has_issued_deadline
from elspeth.core.landscape.run_coordination_repository import _leader_deadline_key
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import (
    FROZEN_MEMBER_STATES,
    SQLITE_SCHEMA_EPOCH,
    PayloadAttemptState,
    PayloadAuditEventKind,
    PayloadClaimState,
    PayloadDigestState,
    PayloadHolderState,
    PayloadPermitState,
    PayloadProvisioningState,
)
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_store_identity_table as identity
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as start_permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.schema import token_work_items_table as work_items
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.arbitration import PhaseWaits, _transaction
from elspeth.core.payload_ledger.durability import POSTGRES_DURABILITY_COLUMNS, _require_local, durable_phase, require_postgres_route
from elspeth.core.payload_ledger.protection import PayloadProtectionError
from elspeth.core.payload_ledger.provisioning import _owned_fd
from elspeth.core.payload_ledger.publication import PUBLICATION_RECEIPT_PAGE_SIZE, PublicationReceipt, write_publications_on
from elspeth.core.payload_ledger.transitions import DigestVersion, transition_digest

if TYPE_CHECKING:
    from elspeth.core.payload_ledger.store import LedgerStore

type _FileIdentity = tuple[int, int, int, int]


class PayloadRegistrationRace(PayloadLedgerError):
    """A digest or its file changed between staging and the owner's transaction.

    Nothing was written. Roll the transaction back, acquire again and rerun the unit of work.
    """


class _Unrecognised(Exception):
    """The file is not in a shape this module installs or verifies. The two-phase protocol decides."""


class _Replaced(_Unrecognised):
    """The name was given to another file while this one was being verified. Verify it again."""


@dataclass(frozen=True, slots=True)
class _Member:
    sha256: str
    supplied: bool
    temp_id: str | None
    # Staging saw no digest row and expects to insert it.
    fresh: bool
    file: _FileIdentity


@dataclass(slots=True, eq=False)
class Staged:
    """One staged attempt. ``pending`` names the transaction that last inserted its rows.

    The reference is weak: a transaction leads to its connection and engine, and ``_MAPS`` lives as long as that
    engine. Its connection holds an open transaction, so one that is gone has ended.
    """

    sealed: SealedAttempt
    members: tuple[_Member, ...]
    registered: bool = False
    pending: ReferenceType[RootTransaction] | None = None

    @property
    def _open(self) -> RootTransaction | None:
        transaction = None if self.pending is None else self.pending()
        return transaction if transaction is not None and transaction.is_active else None

    def written_in(self, transaction: RootTransaction | None) -> bool:
        return transaction is not None and self._open is transaction

    @property
    def in_flight(self) -> bool:
        """Its rows were inserted in a transaction that has not ended."""
        return not self.registered and self._open is not None

    @property
    def undecided(self) -> bool:
        """Its rows were inserted in a transaction that has ended. Only the claims say how."""
        return not self.registered and self.pending is not None and self._open is None


_CAPACITY = 4096
# The most digests one read of undecided attempts names.
_READ_PAGE = 100
# Rows of one statement of an insert that returns them. An individual SQLite connection can have the traditional
# 999-variable limit, and the claims have the most columns.
_INSERT_ROWS = 999 // len(claims.c)
# An unregistered file older than this is given a new modification time when it is staged again.
# A younger one keeps its time, so a file in use can be this much older than the acquisition that
# uses it. Anything that judges such a file by its age must allow more than this.
STAGING_REFRESH_SECONDS = 60.0


@dataclass(slots=True, eq=False)
class StagedMap:
    """Bounded memory of this process's deferred attempts on one database and payload root.

    Every writer in the process shares it, so a payload one writer has staged
    is registered before another writer acquires the same digest. Another
    process sees a payload only once its registration has committed.

    Dropping a registered entry loses nothing: its seal is then checked like a
    two-phase seal. An entry that is not registered is settled before it is dropped.
    An entry whose transaction is still open can be neither, so it stays in addition
    to the capacity until that transaction has ended.
    """

    capacity: int = _CAPACITY
    lock: RLock = field(default_factory=RLock)
    entries: OrderedDict[str, Staged] = field(default_factory=OrderedDict)
    # The newest entry naming each digest. At most one of a digest's entries is unregistered.
    newest: dict[str, Staged] = field(default_factory=dict)
    # Shard directories whose own name this process has made durable.
    shards: set[str] = field(default_factory=set)

    def find(self, attempt_id: str) -> Staged | None:
        with self.lock:
            return self.entries[attempt_id] if attempt_id in self.entries else None

    def add(self, entry: Staged) -> None:
        with self.lock:
            self.entries[entry.sealed.attempt_id] = entry
            for member in entry.members:
                self.newest[member.sha256] = entry

    def add_first(self, entry: Staged) -> bool:
        """Add the entry unless another unregistered one names a digest of it. False means it was not added."""
        with self.lock:
            if any(member.sha256 in self.newest and not self.newest[member.sha256].registered for member in entry.members):
                return False
            self.add(entry)
            return True

    def discard(self, entry: Staged) -> None:
        with self.lock:
            if entry.sealed.attempt_id in self.entries:
                del self.entries[entry.sealed.attempt_id]
            for member in entry.members:
                if member.sha256 in self.newest and self.newest[member.sha256] is entry:
                    del self.newest[member.sha256]

    def naming(self, keys: list[str]) -> list[Staged]:
        with self.lock:
            found = {id(self.newest[key]): self.newest[key] for key in keys if key in self.newest}
            return list(found.values())

    def unregistered_installs(self, holder: HolderKey) -> list[Staged]:
        """The holder's unregistered attempts that installed a payload, so that no row may name its file yet."""
        with self.lock:
            return [
                entry
                for entry in self.entries.values()
                if not entry.registered and entry.sealed.authority.holder == holder and any(member.fresh for member in entry.members)
            ]

    def surplus(self) -> list[Staged]:
        """The oldest entries over the bound. Those of an open transaction do not count: nothing can decide them yet."""
        with self.lock:
            if len(self.entries) <= self.capacity:
                return []
            free = [entry for entry in self.entries.values() if not entry.in_flight]
            return free[: max(0, len(free) - self.capacity)]

    def oldest_ended(self) -> list[Staged]:
        """One page of the oldest entries that are registered or whose transaction has ended."""
        with self.lock:
            page: list[Staged] = []
            named = 0
            for entry in self.entries.values():
                if entry.registered or entry.undecided:
                    page.append(entry)
                    named += len(entry.members)
                    if named >= _READ_PAGE:
                        break
            return page

    def oldest_unregistered(self) -> list[Staged]:
        """One page of the oldest entries that no transaction holds open and that no claim backs, all of one authority."""
        with self.lock:
            page: list[Staged] = []
            named = 0
            for entry in self.entries.values():
                if entry.registered or entry.in_flight or (page and entry.sealed.authority != page[0].sealed.authority):
                    continue
                if page and named + len(entry.members) > _READ_PAGE:
                    break
                page.append(entry)
                named += len(entry.members)
            return page


_MAPS: WeakKeyDictionary[Engine, dict[tuple[str, str, str], StagedMap]] = WeakKeyDictionary()
_MAPS_LOCK = Lock()


def staging_of(db: LandscapeDB, binding: PayloadBinding) -> StagedMap:
    key = (binding.namespace, binding.store_id, binding.root_id)
    with _MAPS_LOCK:
        if db.engine not in _MAPS:
            _MAPS[db.engine] = {}
        maps = _MAPS[db.engine]
        if key not in maps:
            maps[key] = StagedMap()
        return maps[key]


# ---------------------------------------------------------------- statements, built once

_NS: BindParameter[str] = bindparam("ns")
_KEYS: BindParameter[str] = bindparam("keys", expanding=True)
_HELD: BindParameter[str] = bindparam("held", expanding=True)
_OPERATIONS: BindParameter[str] = bindparam("operation_ids", expanding=True)
_PUBLICATIONS: BindParameter[str] = bindparam("publication_ids", expanding=True)
_RUN: BindParameter[str] = bindparam("run_id")
_GENERATION: BindParameter[int] = bindparam("generation")

_h, _r, _s, _w, _wi, _d, _c = holders.c, runs.c, seats.c, workers.c, work_items.c, digests.c, claims.c
_run_kind = PayloadHolderKind.RUN.value
_holder_run = holders.join(
    runs, (_r.run_id == _h.holder_id) & (_r.payload_holder_kind == _h.kind) & (_r.payload_generation == _h.generation)
)
_run_live = (
    (_h.namespace == _NS)
    & (_h.kind == _run_kind)
    & (_h.holder_id == _RUN)
    & (_h.generation == _GENERATION)
    & (_h.reservation_id == bindparam("reservation_id"))
    & (_h.state == PayloadHolderState.ACTIVE.value)
    & _h.expires_at.is_(None)
    & (_r.payload_mode == PayloadRunMode.RUNNABLE.value)
    & _r.payload_admission_hash.is_not(None)
    & (_r.status == RunStatus.RUNNING.value)
    & _r.completed_at.is_(None)
    & _r.payloads_purged_at.is_(None)
)
_prepared = (
    select(start_permits.c.run_id)
    .where(start_permits.c.run_id == _RUN, start_permits.c.state == RunStartAdmissionState.PREPARED.value)
    .exists()
)
_not_executing = (
    select(start_permits.c.run_id)
    .where(start_permits.c.run_id == _RUN, start_permits.c.state != RunStartAdmissionState.EXECUTING.value)
    .exists()
)
_item_claim = (
    (_wi.run_id == _RUN)
    & (_wi.work_item_id == bindparam("item_id"))
    & (_wi.attempt == bindparam("item_attempt"))
    & (_wi.row_id == bindparam("item_row"))
    & (_wi.token_id == bindparam("item_token"))
    & (_wi.lease_owner == bindparam("worker_id"))
    & (_wi.status == TokenWorkStatus.LEASED.value)
)
_leader_live = (
    select(_h.generation)
    .select_from(
        _holder_run.join(seats, _s.run_id == _r.run_id).join(workers, (_w.run_id == _r.run_id) & (_w.worker_id == _s.leader_worker_id))
    )
    .where(
        _run_live,
        _s.leader_worker_id == bindparam("worker_id"),
        _s.leader_epoch == bindparam("epoch"),
        _w.role == "leader",
        _w.status == "active",
    )
)
_member_live = (
    select(_h.generation)
    .select_from(_holder_run.join(seats, _s.run_id == _r.run_id).join(workers, _w.run_id == _r.run_id))
    .where(
        _run_live,
        ~_not_executing,
        _s.leader_epoch == bindparam("epoch"),
        _w.worker_id == bindparam("worker_id"),
        _w.status == "active",
        (_w.role == "follower") | ((_w.role == "leader") & (_s.leader_worker_id == _w.worker_id)),
    )
)
_item_live = _member_live.where(select(_wi.work_item_id).where(_item_claim).exists())

_member_holder = holders.join(workers, _w.run_id == _h.holder_id)
_member_locked = select(_h.generation).where(
    _h.namespace == _NS,
    _h.kind == _run_kind,
    _h.holder_id == _RUN,
    _h.generation == _GENERATION,
    _h.reservation_id == bindparam("reservation_id"),
    _w.worker_id == bindparam("worker_id"),
    _w.status == "active",
)
# One statement takes each scope's row locks in the two-phase order: seat, worker, RUN, holder for a
# leader, and worker, claimed item, holder for a member. PostgreSQL locks in the order of the OF list.
_LOCK_LEADER = _leader_live.with_for_update(of=[seats, workers, runs, holders])
_LOCK_MEMBER = _member_locked.select_from(_member_holder).with_for_update(of=[workers, holders])
_LOCK_ITEM = _member_locked.select_from(_member_holder.join(work_items, _item_claim)).with_for_update(of=[workers, work_items, holders])


def _locks(kind: str) -> Executable:
    """The lock statement of one scope. Each is a named read, so that what a site executes can be read from here."""
    if kind == "leader":
        return _LOCK_LEADER
    if kind == "member":
        return _LOCK_MEMBER
    if kind == "item":
        return _LOCK_ITEM
    raise PayloadAuthorityError("Unexpected payload authority scope")


# Read after the locks above: a member cannot lock the seat, so it reads the epoch behind the holder lock.
_namespace = (
    select(
        namespaces.c.store_id,
        namespaces.c.root_id,
        namespaces.c.state,
        namespaces.c.schema_epoch,
        identity.c.singleton_id,
        identity.c.store_id.label("identity"),
    )
    .select_from(namespaces.outerjoin(identity, literal(True)))
    .where(namespaces.c.namespace == _NS)
    .with_for_update(of=namespaces)
)
_NAMESPACE_LEADER = _namespace.add_columns((~_prepared).label("current"))
_NAMESPACE_MEMBER = _namespace.add_columns(_member_live.exists().label("current"))
_NAMESPACE_ITEM = _namespace.add_columns(_item_live.exists().label("current"))


def _namespaces(kind: str) -> Executable:
    if kind == "leader":
        return _NAMESPACE_LEADER
    if kind == "member":
        return _NAMESPACE_MEMBER
    if kind == "item":
        return _NAMESPACE_ITEM
    raise PayloadAuthorityError("Unexpected payload authority scope")


_frozen_states = tuple(literal(state.value, literal_execute=True) for state in FROZEN_MEMBER_STATES)
# Each names one digest that refuses, or none, so that the refusal can name its record.
_frozen = select(members.c.sha256).where(members.c.namespace == _NS, members.c.state.in_(_frozen_states), members.c.sha256.in_(_KEYS))
_issuing = select(permits.c.sha256).where(
    permits.c.namespace == _NS, permits.c.state == PayloadPermitState.ISSUING.value, permits.c.sha256.in_(_KEYS)
)
_quarantined = select(quarantine.c.sha256).where(
    quarantine.c.namespace == _NS, quarantine.c.sha256.in_(_KEYS), quarantine.c.clearance_event_id.is_(None)
)
_p = publications.c
_prior = (
    select(func.count())
    .select_from(publications)
    .where(
        ((_p.kind == _run_kind) & (_p.holder_id == _RUN) & (_p.generation == _GENERATION) & _p.operation_id.in_(_OPERATIONS))
        | _p.publication_id.in_(_PUBLICATIONS)
    )
    .scalar_subquery()
)
_one = select(literal(1).label("one")).subquery("one")
_open_claim = (
    (_c.namespace == _d.namespace)
    & (_c.sha256 == _d.sha256)
    & (_c.incarnation == _d.incarnation)
    & _c.attempt_id.in_(_HELD)
    & (_c.kind == _run_kind)
    & (_c.holder_id == _RUN)
    & (_c.generation == _GENERATION)
    & (_c.state == PayloadClaimState.SEALED.value)
    & _c.retirement_id.is_(None)
    & _c.protection_ended_by.is_(None)
)


# Digest rows for the keys, with this RUN's open claims under the held attempts and the retention flags.
# Always at least one row. Every statement that decides anything about a digest is this one read.
_view = select(
    _d.sha256,
    _d.state,
    _d.incarnation,
    _d.byte_receipt,
    _d.protection_hint,
    _c.attempt_id.label("held"),
    _frozen.limit(1).scalar_subquery().label("frozen"),
    _issuing.limit(1).scalar_subquery().label("issuing"),
    _quarantined.limit(1).scalar_subquery().label("quarantined"),
).select_from(_one.outerjoin(digests, (_d.namespace == _NS) & _d.sha256.in_(_KEYS)).outerjoin(claims, _open_claim))
# Whether any open registered claim of this RUN protects the digest, also one this process no longer remembers.
_own = claims.alias("own")
_covered = (
    select(_own.c.attempt_id)
    .where(
        _own.c.namespace == _d.namespace,
        _own.c.sha256 == _d.sha256,
        _own.c.kind == _run_kind,
        _own.c.holder_id == _RUN,
        _own.c.generation == _GENERATION,
        _own.c.incarnation == _d.incarnation,
        _own.c.state == PayloadClaimState.SEALED.value,
        _own.c.retirement_id.is_(None),
        _own.c.protection_ended_by.is_(None),
    )
    .correlate(digests)
    .exists()
)
_outside_columns = _view.add_columns(_covered.label("covered"))
_OUTSIDE_LEADER = _outside_columns.add_columns((_leader_live.exists() & ~_prepared).label("current"))
_OUTSIDE_MEMBER = _outside_columns.add_columns(_member_live.exists().label("current"))
_OUTSIDE_ITEM = _outside_columns.add_columns(_item_live.exists().label("current"))
# Inside the owner's transaction the same read also samples the clock behind the locks, counts a prior
# publication of this operation and, on PostgreSQL, reads the commit route without another round trip.
# It stays a statement of its own that starts after the namespace lock was granted. As a part of the locking
# statement it would keep that statement's snapshot: PostgreSQL reads only the locked row again after a wait.
_ALSO_POSTGRES = (func.clock_timestamp().label("now"), _prior.label("prior"), *POSTGRES_DURABILITY_COLUMNS)
_ALSO_SQLITE = (func.strftime("%Y-%m-%d %H:%M:%f", "now", type_=DateTime()).label("now"), _prior.label("prior"))
_INSIDE_POSTGRES = _view.add_columns(*_ALSO_POSTGRES)
_INSIDE_SQLITE = _view.add_columns(*_ALSO_SQLITE)
# For publications without a payload. The clock, the prior publication and the commit route are still asked.
_no_payload = select(*(null().label(column.name) for column in _view.selected_columns))
_EMPTY_POSTGRES = _no_payload.add_columns(*_ALSO_POSTGRES)
_EMPTY_SQLITE = _no_payload.add_columns(*_ALSO_SQLITE)


def _outside_view(kind: str) -> Executable:
    """Unlocked, for staging and holds. The lock and namespace statements are the authority."""
    if kind == "leader":
        return _OUTSIDE_LEADER
    if kind == "member":
        return _OUTSIDE_MEMBER
    if kind == "item":
        return _OUTSIDE_ITEM
    raise PayloadAuthorityError("Unexpected payload authority scope")


def _inside_view(dialect: str, *, payloads: bool = True) -> Executable:
    if dialect == "postgresql":
        if payloads:
            return _INSIDE_POSTGRES
        return _EMPTY_POSTGRES
    if dialect == "sqlite":
        if payloads:
            return _INSIDE_SQLITE
        return _EMPTY_SQLITE
    raise PayloadAuthorityError("Unexpected Landscape backend for payload registration")


def _kind(authority: PayloadAuthority) -> str:
    if authority.token is not None:
        return "leader"
    if authority.member_token is None:
        raise PayloadAuthorityError("Expected an executing RUN's leader or member")
    return "member" if authority.item is None else "item"


class _Binds(TypedDict, total=False):
    """The bound values of this module's statements. A statement names only those it uses."""

    ns: str
    run_id: str
    generation: int
    reservation_id: str
    worker_id: str
    epoch: int | None
    item_id: str
    item_attempt: int
    item_row: str
    item_token: str
    keys: list[str]
    held: list[str]
    operation_ids: list[str]
    publication_ids: list[str]


class _DigestRow(TypedDict):
    namespace: str
    sha256: str
    state: str
    incarnation: int
    byte_receipt: str
    protection_hint: int
    purge_epoch: None


class _DecisionRow(TypedDict):
    event_id: str
    namespace: str
    sha256: str
    event_kind: str
    operation_id: str
    actor_id: str
    recorded_at: datetime
    evidence_json: str


def _values(binding: PayloadBinding, authority: PayloadAuthority) -> _Binds:
    holder = authority.holder
    values: _Binds = {
        "ns": binding.namespace,
        "run_id": holder.holder_id,
        "generation": holder.generation,
        "reservation_id": authority.reservation_id,
        "worker_id": authority.worker_id,
        "epoch": authority.seat_epoch,
    }
    item = authority.item
    if item is not None:
        values |= {"item_id": item.work_item_id, "item_attempt": item.attempt, "item_row": item.row_id, "item_token": item.token_id}
    return values


@dataclass(slots=True, eq=False)
class _View:
    """What one read showed. ``pairs`` are this RUN's open sealed claims on a current incarnation."""

    rows: dict[str, Row[Any]]
    pairs: frozenset[tuple[str, str]]
    first: Row[Any]

    @classmethod
    def of(cls, fetched: Sequence[Row[Any]]) -> _View:
        if not fetched:
            raise PayloadAttemptError("Expected one payload digest view")
        rows = {row.sha256: row for row in fetched if row.sha256 is not None}
        pairs = frozenset((row.held, row.sha256) for row in fetched if row.held is not None)
        return cls(rows, pairs, fetched[0])

    def row(self, key: str) -> Row[Any] | None:
        return self.rows[key] if key in self.rows else None

    def claims(self, entry: Staged) -> int:
        attempt_id = entry.sealed.attempt_id
        return sum((attempt_id, member.sha256) in self.pairs for member in entry.members)

    def holds(self, entry: Staged) -> bool | None:
        """For a read of all the entry's digests: True when every member has its claim, False when none, None when some."""
        found = self.claims(entry)
        return True if found == len(entry.members) else False if found == 0 else None

    def backs(self, proven: VerifiedMember) -> bool:
        """The member is the ACTIVE, receipted, protected incarnation its seal names."""
        row = self.row(proven.sha256)
        return (
            row is not None
            and row.state == PayloadDigestState.ACTIVE
            and row.incarnation == proven.incarnation
            and row.byte_receipt == proven.byte_receipt
            and row.protection_hint == 1
        )

    def joins(self, proven: VerifiedMember) -> bool:
        """The row is the first install this seal names, which no writer has sealed yet or which lost its last claim.

        The two-phase protocol leaves such a row between its claim and its seal, and after an abort.
        Both routes give a first install the digest as its receipt, so completing the row here
        writes what that protocol's own seal would write.
        """
        row = self.row(proven.sha256)
        return (
            row is not None
            and row.state == PayloadDigestState.ACTIVE
            and row.incarnation == 1
            and proven.byte_receipt == _first_receipt(proven.sha256)
            and (row.byte_receipt is None or row.byte_receipt == proven.byte_receipt)
        )

    def open_installs(self) -> frozenset[str]:
        """The digests whose first install has a row without a receipt or without protection."""
        return frozenset(
            key
            for key, row in self.rows.items()
            if row.state == PayloadDigestState.ACTIVE and row.incarnation == 1 and (row.byte_receipt is None or row.protection_hint != 1)
        )

    @property
    def removing(self) -> bool:
        """Retention or the payload cleanup is deciding or removing one of these digests."""
        states = {row.state for row in self.rows.values()}
        return bool(self.first.frozen or self.first.issuing or PayloadDigestState.DELETING in states)

    def refuse_changed(self, store: LedgerStore, entry: Staged, *, deadline: float, receipts: Sequence[PublicationReceipt] = ()) -> None:
        """The digest rows are what staging saw or the same first install, and the names still hold the verified bytes.

        A refusal names the first of ``receipts`` that publishes the payload. It is looked for only then.
        """
        named = {member.sha256 for member in entry.members}
        if self.first.frozen in named or self.first.issuing in named:
            raise PayloadRegistrationRace(f"Payload was frozen for retention after staging{_record(receipts, entry.sealed)}")
        if self.first.quarantined in named:
            raise PayloadRegistrationRace(f"Payload was quarantined after staging{_record(receipts, entry.sealed)}")
        for member, proven in zip(entry.members, entry.sealed.members, strict=True):
            if member.fresh and member.sha256 not in self.rows:
                continue
            # A row that appeared after staging is accepted only as the same first install this seal names.
            if not (self.backs(proven) or (member.fresh and self.joins(proven))):
                raise PayloadRegistrationRace(f"Payload digest changed after staging{_record(receipts, entry.sealed)}")
        if not _current(store, entry, deadline=deadline):
            raise PayloadRegistrationRace(f"Payload file changed after staging{_record(receipts, entry.sealed)}")


def _read_outside(db: LandscapeDB, kind: str, values: _Binds) -> Sequence[Row[Any]]:
    with db.read_only_connection() as conn:
        return conn.execute(_outside_view(kind), values).all()


def _outside(store: LedgerStore, keys: list[str], held: list[str]) -> _View:
    """One autocommit read. It holds no lock, so it only routes and refuses early."""
    values = _values(store.binding, store.authority) | {"keys": keys, "held": held}
    return _View.of(_read_outside(store.db, _kind(store.authority), values))


def current_outside(store: LedgerStore) -> bool:
    """Whether the executing worker still holds its place, by one read without a lock."""
    return bool(_outside(store, [], []).first.current)


def _decide(entry: Staged, view: _View) -> None:
    """Replace a remembered outcome with what the claims say."""
    held = view.holds(entry)
    if held is None or (entry.registered and not held):
        raise PayloadAttemptError("No complete current payload attempt")
    entry.registered = held
    entry.pending = None


# ---------------------------------------------------------------- staging, outside any transaction


def _first_receipt(key: str) -> str:
    """The receipt of a digest's first install by this module.

    Every writer computes the same value. Writers that stage the same new
    bytes therefore seal the same member, and each one after the first adds
    its claim to the row the first one inserted. A two-phase install writes
    its own temp id here, which never equals a digest.
    """
    return key


def _identity(info: os.stat_result) -> _FileIdentity:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _existing(root_fd: int, key: str, *, durable: bool, refresh: bool = False) -> _FileIdentity | None:
    """Verify the canonical file in place. None means no file has that name.

    ``refresh`` is for a file that no digest row names yet: an old one gets a
    new modification time before it is verified, so that its age counts from
    this use and not from the writer that left it.
    """
    try:
        try:
            shard_fd = files._open_entry(root_fd, key[:2], directory=True)
        except FileNotFoundError:
            return None
        with _owned_fd(shard_fd):
            files._check_directory(shard_fd)
            try:
                fd = files._open_entry(shard_fd, key)
            except FileNotFoundError:
                return None
            with _owned_fd(fd):
                if refresh and time() - files._regular_file(fd, canonical=True).st_mtime > STAGING_REFRESH_SECONDS:
                    os.utime(fd)
                info = files._regular_file(fd, canonical=True)
                files._verify_bytes(fd, key)
                if durable:
                    # Whoever renamed this file may have died before its name was durable.
                    os.fsync(fd)
                    os.fsync(shard_fd)
                    os.fsync(root_fd)
                files._check_shard(root_fd, key, shard_fd)
                if not files._still_verified(shard_fd, key, info):
                    raise _Replaced
                return _identity(info)
    except (IntegrityError, FileNotFoundError) as exc:
        raise _Unrecognised from exc
    except OSError as exc:
        if exc.errno != errno.ESTALE:
            raise
        # A shared folder's handle for a name that another host has replaced. Look the name up again.
        raise _Replaced from exc


def _verified(root_fd: int, key: str, *, durable: bool, deadline: float, refresh: bool = False) -> _FileIdentity | None:
    """``_existing``, repeated while identical installs replace the name under it.

    Each writer installs a name at most once, so this ends. The budget bounds it anyway.
    """
    delay = 0.01
    while True:
        try:
            with own_work(deadline):
                return _existing(root_fd, key, durable=durable, refresh=refresh)
        except _Replaced:
            delay = _pause(deadline, delay)
            if not delay:
                raise


def _install(
    root_fd: int, key: str, content: bytes, temp_id: str, shards: set[str], unsynced: dict[str, tuple[int, int]] | None = None
) -> _FileIdentity:
    """Write, sync and rename one new file. The same four syncs as the two-phase install, less a repeated root sync.

    With ``unsynced`` the caller syncs the shard and root directories of all
    its files together, by ``_sync_shards``, before anything may refer to one.
    """
    with suppress(FileExistsError):
        os.mkdir(key[:2], 0o700, dir_fd=root_fd)
    shard_fd = files._open_entry(root_fd, key[:2], directory=True)
    with _owned_fd(shard_fd):
        files._check_directory(shard_fd)
        temp_name = f".{key}.{temp_id}.tmp"
        # An existing name is another writer's file. The exclusive open refuses it before anything here could remove it.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        created = os.open(temp_name, flags, 0o600, dir_fd=shard_fd)
        try:
            with _owned_fd(created):
                view = memoryview(content)
                while view:
                    count = os.write(created, view)
                    if count == 0:
                        raise files.PayloadUnavailableError("Payload write made no progress")
                    view = view[count:]
                os.fsync(created)
                written = files._regular_file(created)
            temp_fd = files._open_entry(shard_fd, temp_name)
            with _owned_fd(temp_fd):
                if not os.path.samestat(written, files._regular_file(temp_fd)):
                    raise IntegrityError("Payload temp changed after writing")
                files._verify_bytes(temp_fd, key)
            files._check_shard(root_fd, key, shard_fd)
            if not files._still_verified(shard_fd, temp_name, written):
                raise IntegrityError("Payload temp changed after verification")
            os.replace(temp_name, key, src_dir_fd=shard_fd, dst_dir_fd=shard_fd)
        except BaseException:
            # No ledger row names this temp, so nothing else would ever remove it.
            with suppress(OSError):
                os.unlink(temp_name, dir_fd=shard_fd)
            raise
        if unsynced is not None:
            shard = os.fstat(shard_fd)
            if unsynced.setdefault(key[:2], (shard.st_dev, shard.st_ino)) != (shard.st_dev, shard.st_ino):
                raise IntegrityError("Payload shard changed between two installs")
            files._check_shard(root_fd, key, shard_fd)
            return _identity(written)
        os.fsync(shard_fd)
        if key[:2] not in shards:
            # Another process may have created the shard and not yet synced its name.
            os.fsync(root_fd)
            shards.add(key[:2])
        files._check_shard(root_fd, key, shard_fd)
        return _identity(written)


def _sync_shards(store: LedgerStore, unsynced: dict[str, tuple[int, int]], *, deadline: float) -> None:
    """Make the names of installed files durable: each shard directory once, then the root for a new shard's own name."""
    if not unsynced:
        return
    shards = store.staging.shards
    with files._bound_root(store.binding, store._reopen(deadline)) as root_fd:
        for shard, identity in sorted(unsynced.items()):
            shard_fd = files._open_entry(root_fd, shard, directory=True)
            with _owned_fd(shard_fd):
                files._check_directory(shard_fd)
                info = os.fstat(shard_fd)
                if (info.st_dev, info.st_ino) != identity:
                    raise IntegrityError("Payload shard changed after an install")
                os.fsync(shard_fd)
                files._check_shard(root_fd, shard, shard_fd)
        if not unsynced.keys() <= shards:
            # Another process may have created a shard and not yet synced its name.
            os.fsync(root_fd)
            shards.update(unsynced)


def _current(store: LedgerStore, entry: Staged, *, deadline: float) -> bool:
    """Whether every staged name still holds the verified bytes of its digest.

    A writer that found no file installs the same bytes under the same name,
    and its rename replaces the file this entry verified. A name whose file
    changed is therefore verified and synced again in place, and the entry
    keeps the new file. Only a missing file or other bytes is a change.
    The usual cost is one ``stat`` per member.
    """
    root = str(store.binding.root)
    moved: list[int] = []
    for index, member in enumerate(entry.members):
        try:
            info = os.stat(f"{root}/{member.sha256[:2]}/{member.sha256}", follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno != errno.ESTALE:
                raise
            # A shared folder's cached name went stale. Opening the name again decides.
            moved.append(index)
            continue
        if _identity(info) != member.file:
            moved.append(index)
    if not moved:
        return True
    members = list(entry.members)
    with files._bound_root(store.binding, store._reopen(deadline)) as root_fd:
        for index in moved:
            try:
                found = _verified(root_fd, members[index].sha256, durable=True, deadline=deadline)
            except _Unrecognised:
                return False
            if found is None:
                return False
            members[index] = replace(members[index], file=found)
    entry.members = tuple(members)
    return True


def _pause(deadline: float, delay: float) -> float:
    remaining = deadline_end(deadline) - monotonic()
    if remaining <= 0:
        return 0.0
    sleep(min(remaining, delay * uniform(0.5, 1.0)))
    return min(delay * 2, 1.0)


def stage(store: LedgerStore, contents: dict[str, bytes | None], *, deadline: float, deferred: bool) -> SealedAttempt | None:
    """Verify or install every member and return an exact seal, which the owner's transaction registers.

    None sends the acquisition to the two-phase protocol, which either
    completes it or raises the refusal that protocol has always raised.

    Until this RUN has a claim, retention can remove a digest that only other
    holders protect, and the payload cleanup can remove a file that no digest
    row names. An attempt on either is registered here, before its owner
    relies on it. If the removal was faster, the acquisition starts again,
    because the caller's bytes are still at hand.
    """
    delay = 0.05
    while True:
        found = _stage(store, contents, deadline=deadline, deferred=deferred)
        if found is None:
            return None
        entry, removable = found
        if not removable:
            break
        try:
            if not settle(store, entry, deadline=deadline):
                # Its authority has ended. The two-phase protocol names the refusal.
                return None
            break
        except PayloadRegistrationRace as race:
            delay = _pause(deadline, delay)
            if monotonic() >= deadline_end(deadline):
                view = _outside(store, sorted(contents), [])
                if view.removing or any(row.state == PayloadDigestState.DELETED for row in view.rows.values()):
                    # A removal got in between. The store waits for as long as it works, and starts again with a new budget.
                    raise PayloadUnderRemovalError("Payload is under removal") from race
                raise
    _make_room(store, deadline=deadline)
    return entry.sealed


def _stage(store: LedgerStore, contents: dict[str, bytes | None], *, deadline: float, deferred: bool) -> tuple[Staged, bool] | None:
    """One pass of ``stage``: the new entry, and whether a removal could still take one of its files."""
    staging = store.staging
    keys = sorted(contents)
    if not deferred or not _can_stage(store):
        # The two-phase install replaces the file, which would change it under another writer's staged attempt.
        settle_naming(store, keys, deadline=deadline)
        return None
    # Looked up before the rows are read: a removal is recorded before its unlink, so the read shows why a name is absent.
    present = _present(store, keys)
    while True:
        earlier = staging.naming(keys)
        view = _outside(store, keys, [entry.sealed.attempt_id for entry in earlier])
        unsettled = False
        for entry in earlier:
            if entry.undecided and view.claims(entry):
                # This read may name only some of its digests. One claim shows the whole attempt committed.
                entry.registered = True
                entry.pending = None
            if not entry.registered:
                # Two unregistered attempts on one digest would refuse each other. Register the earlier one first.
                try:
                    settle(store, entry, deadline=deadline)
                except PayloadRegistrationRace:
                    # Its bytes are gone or changed. Only a caller that brings the bytes again can go on.
                    if any(contents[member.sha256] is None for member in entry.members if member.sha256 in contents):
                        raise
                unsettled = True
        if unsettled:
            continue
        if not view.first.current or view.first.quarantined:
            return None
        if view.removing:
            # Retention is deciding one of these digests. The store waits for it and stages again.
            raise PayloadUnderRemovalError("Payload is under removal")
        break
    placed = _place(store, contents, view, present, deadline=deadline)
    if placed is not None:
        staging.add(placed[0])
    return placed


def _place(
    store: LedgerStore,
    contents: dict[str, bytes | None],
    view: _View,
    present: set[str],
    *,
    deadline: float,
    unsynced: dict[str, tuple[int, int]] | None = None,
) -> tuple[Staged, bool] | None:
    """Verify or install the files of one attempt whose digests ``view`` read, for the caller to remember as staged.

    ``present`` names the files that had a name before that read. With
    ``unsynced`` the caller syncs the names it collects there first.
    """
    staging, keys = store.staging, sorted(contents)
    for key in keys:
        row = view.row(key)
        if row is None:
            if contents[key] is None:
                return None
        elif row.state != PayloadDigestState.ACTIVE or row.byte_receipt is None or row.protection_hint != 1:
            return None
        elif contents[key] is None and not any(key == claimed for _, claimed in view.pairs):
            # Without bytes, only a digest this RUN already protects with a registered claim is taken here.
            return None
    attempt_id = uuid4().hex
    staged: list[_Member] = []
    verified: list[VerifiedMember] = []
    unrecorded = False
    try:
        with files._bound_root(store.binding, store._reopen(deadline)) as root_fd:
            for key in keys:
                row = view.row(key)
                content = contents[key]
                temp_id = None if content is None else uuid4().hex
                if row is not None:
                    found = _verified(root_fd, key, durable=False, deadline=deadline)
                    if found is None:
                        return None
                    staged.append(_Member(key, content is not None, temp_id, False, found))
                    verified.append(VerifiedMember(key, row.incarnation, row.byte_receipt, attempt_id=attempt_id, quarantine_ids=()))
                    continue
                if content is None or temp_id is None:
                    return None
                found = _verified(root_fd, key, durable=True, deadline=deadline, refresh=True)
                unrecorded = unrecorded or found is not None or key in present
                if found is None:
                    with own_work(deadline):
                        found = _install(root_fd, key, content, temp_id, staging.shards, unsynced)
                staged.append(_Member(key, True, temp_id, True, found))
                verified.append(VerifiedMember(key, 1, _first_receipt(key), attempt_id=attempt_id, quarantine_ids=()))
    except _Unrecognised:
        return None
    entry = Staged(SealedAttempt(store.authority, attempt_id, tuple(verified)), tuple(staged))
    # Nothing removes a digest that this RUN holds a registered claim on. Without one, retention can take a digest that
    # has a row, and the cleanup a file that it saw before this RUN did. It leaves a file that is written from here on.
    return entry, unrecorded or not all(row.covered for key in keys if (row := view.row(key)) is not None)


def _present(store: LedgerStore, keys: Sequence[str]) -> set[str]:
    return {key for key in keys if os.path.lexists(f"{store.binding.root}/{key[:2]}/{key}")}


def _can_stage(store: LedgerStore) -> bool:
    """Whether an acquisition of this writer can be staged at all, or belongs to the two-phase protocol."""
    return store.authority.active_run and store.prepared_permit is None and store.open_operation_id is None


def stage_each(store: LedgerStore, pages: Iterable[Mapping[str, bytes]], *, deadline: Callable[[], float]) -> dict[str, SealedAttempt]:
    """Stage each payload as an attempt of its own, with one read for a page and one sync for a directory.

    Every file is written, synced and renamed first. Then each shard directory
    that got a name is synced once, however many files it got. Only after that
    is an attempt remembered, so nothing in this process can register a
    payload whose name is not durable yet. A process that ends in between
    leaves files that no row names, as it does between the steps of ``stage``.

    An attempt is what ``stage`` gives for that payload alone. A payload this
    leaves out is for ``stage`` to decide, which waits, registers an earlier
    attempt first or names the refusal: one that retention is deciding, one
    whose earlier attempt has no claim yet, and one whose file is not in the
    usual shape. Each payload has a deadline of its own.
    """
    if not _can_stage(store):
        return {}
    unsynced: dict[str, tuple[int, int]] = {}
    placed: list[tuple[Staged, bool]] = []
    for contents in pages:
        for page in batched(sorted(contents), _READ_PAGE, strict=False):
            placed.extend(_place_page(store, {key: contents[key] for key in page}, unsynced, deadline=deadline))
    _sync_shards(store, unsynced, deadline=deadline())
    staging = store.staging
    seals: dict[str, SealedAttempt] = {}
    for group in batched(placed, _READ_PAGE, strict=False):
        # Another writer of this process may have staged the same bytes meanwhile. ``stage`` registers that attempt first.
        added = [(entry, exposed) for entry, exposed in group if staging.add_first(entry)]
        seals.update({entry.sealed.members[0].sha256: entry.sealed for entry, _ in added})
        removable = [entry for entry, exposed in added if exposed]
        if removable and not _register_page(store, removable, deadline=deadline()):
            # One of them was refused. Each starts again on its own, with its bytes at hand.
            for entry in removable:
                staging.discard(entry)
                del seals[entry.sealed.members[0].sha256]
        _make_room(store, deadline=deadline())
    return seals


def _place_page(
    store: LedgerStore, contents: dict[str, bytes], unsynced: dict[str, tuple[int, int]], *, deadline: Callable[[], float]
) -> list[tuple[Staged, bool]]:
    """Read the ledger once for these payloads and put their files at their names. The names are not durable yet."""
    keys = list(contents)
    # Looked up before the rows are read, for the reason given in ``_stage``.
    present = _present(store, keys)
    earlier = store.staging.naming(keys)
    view = _outside(store, keys, [entry.sealed.attempt_id for entry in earlier])
    if not view.first.current or view.first.quarantined or view.removing:
        return []
    waiting: set[str] = set()
    for entry in earlier:
        if entry.undecided and view.claims(entry):
            entry.registered, entry.pending = True, None
        if not entry.registered:
            waiting.update(member.sha256 for member in entry.members)
    found = [
        _place(store, {key: contents[key]}, view, present, deadline=deadline(), unsynced=unsynced) for key in keys if key not in waiting
    ]
    return [placed for placed in found if placed is not None]


def _make_room(store: LedgerStore, *, deadline: float) -> None:
    """Bring the map back to its bound.

    The owner's commit is not remembered, so nearly every old entry is
    undecided. One read decides a page of them, and every registered one is
    dropped at once: a full map then has room for about a page of payloads,
    and each payload costs a small part of that read. An entry whose
    transaction is still open stays, and a later page decides it.

    An entry that was never committed may still be used, so it is registered
    before it is dropped. A sink stages all its rows before it records the
    first one, so there can be many: they are registered a page at a time too.
    """
    staging = store.staging
    while staging.surplus():
        page = staging.oldest_ended()
        _decide_page(store, page, deadline=deadline)
        done = [entry for entry in page if entry.registered]
        if not done:
            break
        for entry in done:
            staging.discard(entry)
    while staging.surplus():
        page = staging.oldest_unregistered()
        if not page or not _register_page(store, page, deadline=deadline):
            break
        for entry in page:
            staging.discard(entry)
    # What a page could not register is decided one by one, and only as far as the bound asks.
    for entry in staging.surplus():
        if not entry.registered:
            with suppress(PayloadRegistrationRace):
                settle(store, entry, deadline=deadline)
        staging.discard(entry)


def _register_page(store: LedgerStore, page: list[Staged], *, deadline: float) -> bool:
    """Register several attempts of one authority in one transaction, or none of them when one is refused."""
    try:
        _settle_together(store, page, deadline=deadline)
    except (
        PayloadRegistrationRace,
        PayloadAttemptError,
        PayloadAuthorityError,
        RunLeadershipLostError,
        RunMembershipLostError,
        SchedulerLeaseLostError,
    ):
        return False
    return True


def settle(store: LedgerStore, entry: Staged, *, deadline: float) -> bool:
    """Register one staged attempt in a transaction of its own, under the authority that staged it.

    False means the attempt can no longer register and was forgotten: its seal then matches nothing.
    Lost authority is the owner's own refusal to meet. Changed bytes are raised to this caller.
    A wait for the database that comes before the commit is sent repeats the registration within the deadline.
    """
    try:
        _settle_together(store, [entry], deadline=deadline)
    except PayloadRegistrationRace:
        store.staging.discard(entry)
        raise
    except (PayloadAuthorityError, RunLeadershipLostError, RunMembershipLostError, SchedulerLeaseLostError):
        # The worker, the seat, the claimed item or the RUN is no longer the current one.
        store.staging.discard(entry)
        return False
    return True


def _settle_together(store: LedgerStore, entries: list[Staged], *, deadline: float) -> None:
    owner = replace(store, authority=entries[0].sealed.authority, open_operation_id=None, prepared_permit=None)
    # The journal is delivered after the phase has ended, so that a repeat runs the transaction alone again.
    with defer_journal_delivery(store.db.engine):
        _settle(store, owner, entries, deadline)
    for entry in entries:
        entry.registered, entry.pending = True, None


def _settle(store: LedgerStore, owner: LedgerStore, entries: list[Staged], deadline: float) -> None:
    def register(conn: Connection) -> None:
        named = {
            "keys": [member.sha256 for entry in entries for member in entry.members],
            "held": [entry.sealed.attempt_id for entry in entries],
            "operation_ids": [],
            "publication_ids": [],
        }
        owner._authorize(conn)
        view = _View.of(conn.execute(_inside_view(conn.dialect.name), _values(owner.binding, owner.authority) | named).all())
        # Each attempt reads the claims again under the lock, so a repeat never rests on what an earlier attempt saw.
        for entry in entries:
            _decide(entry, view)
        # Every entry is checked before the first one is written.
        missing = [entry for entry in entries if not entry.registered]
        for entry in missing:
            view.refuse_changed(owner, entry, deadline=deadline)
        if missing and (view.first.frozen or view.first.issuing or view.first.quarantined):
            # The read names one such payload, here one of an attempt that has its rows. Another may be behind it.
            raise PayloadRegistrationRace("Payload was frozen or quarantined after staging")
        if missing:
            _register_on(conn, owner.binding, missing, _clock(view), frozenset(view.rows), view.open_installs())

    def confirmed(conn: Connection, _: None) -> bool:
        # The attempt ids are these entries' alone, so their sealed claims exist only if this registration committed.
        keys = [member.sha256 for entry in entries for member in entry.members]
        found = conn.scalar(
            select(func.count())
            .select_from(claims)
            .where(
                claims.c.namespace == owner.binding.namespace,
                claims.c.attempt_id.in_([entry.sealed.attempt_id for entry in entries]),
                claims.c.sha256.in_(keys),
                claims.c.state == PayloadClaimState.SEALED.value,
            )
        )
        return found == len(keys)

    durable_phase(
        store.db,
        deadline,
        "settle",
        transaction=partial(_transaction, store.db, store.limits, deadline),
        body=register,
        confirm=confirmed,
    )


def settle_naming(store: LedgerStore, keys: Iterable[str], *, deadline: float) -> None:
    """Before anything reads these digests' rows as the whole truth, register what this process has staged for them."""
    for entry in store.staging.naming(list(keys)):
        if not entry.registered:
            settle(store, entry, deadline=deadline)


def _decide_page(store: LedgerStore, page: Sequence[Staged], *, deadline: float) -> None:
    """Mark as registered each undecided attempt that a claim backs, with one read for each RUN the page names.

    The read takes no lock. A claim it shows was committed. An attempt without one stays undecided here:
    its transaction was rolled back, or its RUN has given up the claim. A wait for the database
    repeats the read within the deadline.
    """
    undecided = [entry for entry in page if entry.undecided]
    for holder in dict.fromkeys(entry.sealed.authority.holder for entry in undecided):
        entries = [entry for entry in undecided if entry.sealed.authority.holder == holder]
        # The claims of a RUN are the same for each of its writers and claimed items.
        owner = replace(store, authority=entries[0].sealed.authority, open_operation_id=None, prepared_permit=None)
        keys = sorted({member.sha256 for entry in entries for member in entry.members})
        with PhaseWaits(store.db, deadline, "settle") as waits:
            while True:
                try:
                    view = _outside(owner, keys, [entry.sealed.attempt_id for entry in entries])
                    break
                except DBAPIError as exc:
                    waits.absorb(exc)
        for entry in entries:
            # An attempt is inserted whole, so one claim shows that all of it was committed.
            if entry.undecided and view.claims(entry):
                entry.registered, entry.pending = True, None


def settle_held(store: LedgerStore, *, deadline: Callable[[], float]) -> tuple[int, int]:
    """At an orderly end, register what this process installed for the store's RUN and has not registered.

    Only an attempt that installed a payload can have left a file that no row names. An unregistered
    attempt on payloads that were registered already is a seal nobody used, and stays out.
    Each attempt gets a deadline of its own. Returns how many registered and how many were
    forgotten because their authority had ended or their file had changed. Such a file stays a
    file that no row names, which the payload cleanup removes.
    """
    registered = forgotten = 0
    entries = store.staging.unregistered_installs(store.authority.holder)
    # An attempt whose transaction has ended without its outcome being read is usually registered.
    # One read for a page of them says so, and saves each a transaction of its own.
    page: list[Staged] = []
    named = 0
    for entry in (*entries, None):
        full = entry is None or named + len(entry.members) > _READ_PAGE
        if full and page:
            _decide_page(store, page, deadline=deadline())
            page, named = [], 0
        if entry is not None and entry.undecided:
            page.append(entry)
            named += len(entry.members)
    for entry in entries:
        if entry.registered:
            continue
        try:
            done = settle(store, entry, deadline=deadline())
        except PayloadRegistrationRace:
            done = False
        registered, forgotten = registered + done, forgotten + (not done)
    return registered, forgotten


def _budget(store: LedgerStore) -> OperationDeadline:
    """The deadline for file work that a hold or a registration may need and that its caller did not bound."""
    return OperationDeadline(monotonic() + store.limits.statement_timeout_ms / 1000)


def _lost(sealed: SealedAttempt) -> PayloadAttemptError:
    names = ", ".join(member.sha256 for member in sealed.members)
    return PayloadAttemptError(
        f"No matching live payload seal. A file or its record was removed or changed after this run stored it (payload {names}). "
        "Resume the run, or start it again if it cannot be resumed; it then stores the content again"
    )


def check_hold(store: LedgerStore, sealed: SealedAttempt, *, staged_file_only: bool = False) -> bool:
    """Prove an inline seal outside a transaction with one read. False leaves a two-phase seal to its own check.

    With ``staged_file_only`` a seal that no row backs yet is asked for its file alone, which needs no statement.
    That is enough before a publication only: the owner's transaction asks for the writer, the digest rows and the
    file again, under its locks. After a read of the bytes nothing asks again, so that check is the whole one.
    """
    entry = store.staging.find(sealed.attempt_id)
    if entry is None:
        return False
    if entry.sealed != sealed or sealed.authority != store.authority:
        raise PayloadAttemptError("No matching live payload seal")
    if staged_file_only and not entry.registered and entry.pending is None:
        if not _current(store, entry, deadline=_budget(store)):
            raise _lost(sealed)
        return True
    # Only a read that began after the registering transaction ended can say how it ended.
    decidable = entry.registered or entry.undecided
    view = _outside(store, [member.sha256 for member in sealed.members], [sealed.attempt_id])
    if decidable:
        _decide(entry, view)
    backed = all(map(view.backs, sealed.members)) if entry.registered else _current(store, entry, deadline=_budget(store))
    if not view.first.current:
        raise PayloadAttemptError("No matching live payload seal")
    if not backed:
        raise _lost(sealed)
    return True


def protect(store: LedgerStore, sealed: SealedAttempt) -> bool:
    """Before a read, after its hold check. False means no ledger row backs the seal, so a miss has nothing to record against.

    Retention cannot remove a file with no digest row, nor one this RUN already
    protects with a registered claim. Staging registers every other attempt
    at once, so the bytes of an unregistered one can be read without a claim of its own.
    """
    entry = store.staging.find(sealed.attempt_id)
    return entry is None or entry.registered


# ---------------------------------------------------------------- the owner's transaction


def _clock(view: _View) -> datetime:
    stamped = view.first.now
    if type(stamped) is not datetime:
        raise PayloadAuthorityError("Expected a decision clock")
    return stamped.astimezone(UTC) if stamped.tzinfo is not None else stamped.replace(tzinfo=UTC)


def prove_on(conn: Connection, store: LedgerStore) -> None:
    """Lock and check the scope's rows and the namespace, once for a fenced transaction.

    The proof is kept only in the fenced context's own scope, which forgets it
    when the transaction writes any row the proof read.
    """
    authority, binding = store.authority, store.binding
    transaction = conn.get_transaction()
    options = conn.get_execution_options()
    if (
        conn.engine is not store.db.engine
        or transaction is None
        or not transaction.is_active
        or WRITE_INTENT_OPTION not in options
        or options[WRITE_INTENT_OPTION] is not True
    ):
        raise PayloadAuthorityError("Expected the active RUN's Landscape connection")
    if not authority.active_run or store.prepared_permit is not None:
        raise PayloadAuthorityError("Expected an executing RUN")
    proofs = proofs_on(conn)
    if proofs is None and authority.token is not None and has_issued_deadline(conn, key=_leader_deadline_key(authority.token)):
        # The leader fence renewed this deadline in this transaction, so the transaction is fenced.
        proofs = open_fenced_proofs(conn)
    key = ("payload", binding.namespace, binding.store_id, binding.root_id, authority)
    if proofs is not None and key in proofs:
        return
    kind = _kind(authority)
    values = _values(binding, authority)
    locked = conn.execute(_locks(kind), values).scalar_one_or_none()
    bound = conn.execute(_namespaces(kind), values).all()
    if (
        locked != authority.holder.generation
        or len(bound) != 1
        or bound[0].current is not True
        or bound[0].state != PayloadProvisioningState.READY
        or bound[0].schema_epoch != SQLITE_SCHEMA_EPOCH
        or bound[0].store_id != binding.store_id
        or bound[0].root_id != binding.root_id
        or bound[0].singleton_id != 1
        or bound[0].identity != binding.store_id
    ):
        # The two-phase check takes the same locks in the same order and names the exact refusal.
        _refuse_on(conn, store)
    if conn.dialect.name == "sqlite":
        _require_local(conn)
    if proofs is not None:
        proofs[key] = True


def _refuse_on(conn: Connection, store: LedgerStore) -> None:
    from elspeth.core.payload_ledger.admission import resolve_run_authority_on
    from elspeth.core.payload_ledger.authority import require_authority_on

    authority = store.authority
    if authority.token is None:
        require_authority_on(conn, store.binding, authority)
    elif resolve_run_authority_on(conn, store.binding, token=authority.token, prepared_permit=None) != authority:
        raise PayloadAuthorityError("Unexpected RUN authority for publication")
    raise PayloadAuthorityError("Payload authority is no longer current for this RUN generation")


@dataclass(slots=True)
class Decision:
    """The checked outcome of a page's seals: what to insert, and at what time."""

    binding: PayloadBinding
    now: datetime
    # Some publication of the page has a record already. The exact comparison decides each of them.
    prior: bool
    staged: list[Staged]
    # The digests that had a row when the decision was read. Registration inserts only the others.
    present: frozenset[str]
    # Those of them whose first install is not sealed or not protected. Registration completes each once.
    open_installs: frozenset[str]


def _record(receipts: Sequence[PublicationReceipt], sealed: SealedAttempt) -> str:
    """The first record of the page that publishes a payload of this attempt, as the end of a refusal's text."""
    named = {member.sha256 for member in sealed.members}
    for receipt in receipts:
        if any(association.sha256 in named for association in receipt.associations):
            return f": {receipt.owner_table} {receipt.owner_key}"
    return ""


def decide_on(
    conn: Connection, store: LedgerStore, seals: Iterable[SealedAttempt], receipts: Sequence[PublicationReceipt]
) -> tuple[Decision, list[SealedAttempt]]:
    """Prove authority once, then check every inline seal of a page of publications with one read. Nothing is written.

    Also returns the seals this module does not know, for the two-phase seal check.
    """
    operations = [receipt.operation_id for receipt in receipts]
    publication_ids = [receipt.publication_id for receipt in receipts]
    if (
        not 1 <= len(receipts) <= PUBLICATION_RECEIPT_PAGE_SIZE
        or len(set(operations)) != len(receipts)
        or len(set(publication_ids)) != len(receipts)
    ):
        raise PayloadPublicationError("Expected a bounded page of distinct publications")
    prove_on(conn, store)
    transaction = conn.get_transaction()
    binding, authority = store.binding, store.authority
    unknown: list[SealedAttempt] = []
    written: list[Staged] = []
    reading: list[Staged] = []
    for seal in seals:
        entry = store.staging.find(seal.attempt_id)
        if entry is None:
            unknown.append(seal)
        elif seal.authority != authority:
            raise PayloadAuthorityError("Payload seal belongs to another writer")
        elif entry.sealed != seal:
            raise PayloadAttemptError("Payload seal does not match acquisition")
        elif entry.written_in(transaction):
            written.append(entry)
        else:
            reading.append(entry)
    keys = sorted({member.sha256 for entry in (*reading, *written) for member in entry.members})
    # Every seal's claims are read here, also those of an attempt remembered as only staged: this read
    # waits behind any commit of its rows, so it alone can say that such a commit happened after all.
    held = [entry.sealed.attempt_id for entry in (*reading, *written)]
    values = _values(binding, authority) | {
        "keys": keys,
        "held": held,
        "operation_ids": operations,
        "publication_ids": publication_ids,
    }
    view = _View.of(conn.execute(_inside_view(conn.dialect.name, payloads=bool(held)), values).all())
    if conn.dialect.name == "postgresql":
        first = view.first
        require_postgres_route(first.fsync, first.pages, first.sync, first.standbys, first.recovery, first.aurora)
    staged: list[Staged] = []
    for entry in written:
        kept = view.holds(entry)
        if kept is None:
            raise PayloadAttemptError("No complete current payload attempt")
        if not kept:
            # A savepoint of this transaction rolled the rows back. Insert them again.
            entry.pending = None
            staged.append(entry)
    for entry in reading:
        _decide(entry, view)
        if not entry.registered:
            staged.append(entry)
        elif not all(map(view.backs, entry.sealed.members)):
            raise PayloadAttemptError("No complete current payload attempt")
    for entry in staged:
        # The budget starts for each entry, so a long page has as much time for a file as a single publication.
        view.refuse_changed(store, entry, deadline=_budget(store), receipts=receipts)
    # With nothing staged these are the two-phase seal check's own refusals.
    if view.first.frozen or view.first.issuing:
        raise PayloadProtectionError("Payload is frozen for retention")
    if view.first.quarantined:
        raise PayloadAttemptError("No complete current payload attempt")
    return Decision(binding, _clock(view), int(view.first.prior) > 0, staged, frozenset(view.rows), view.open_installs()), unknown


def _record_on(conn: Connection, decision: Decision, receipts: Sequence[PublicationReceipt]) -> None:
    if decision.staged:
        _register_on(conn, decision.binding, decision.staged, decision.now, decision.present, decision.open_installs)
    if receipts:
        write_publications_on(conn, receipts, decision.now)


def record_on(conn: Connection, decision: Decision, receipts: Sequence[PublicationReceipt]) -> None:
    """Insert the decided attempts and the given publications of their page, as one group.

    PostgreSQL aborts the transaction at the first failed statement. SQLite
    does not, so there a caller that handled the failure could commit a part.
    """
    if conn.dialect.name == "postgresql":
        _record_on(conn, decision, receipts)
        return
    with conn.begin_nested():
        _record_on(conn, decision, receipts)


def _register_on(
    conn: Connection,
    binding: PayloadBinding,
    entries: Sequence[Staged],
    now: datetime,
    present: frozenset[str],
    open_installs: frozenset[str],
) -> None:
    """Insert attempts already sealed, with one set of statements for all of them.

    The caller compared the digest rows and files under the namespace lock.
    ``present`` names the digests that already had a row in that comparison: another writer
    registered or claimed the same first install, and an attempt adds its claim to that row.
    ``open_installs`` names those of them that still lack the receipt or the protection mark;
    each is completed here. Staging registers an earlier attempt on a digest before it stages
    another, so one transaction completes a digest once.
    """
    created: list[_DigestRow] = []
    decisions: list[_DecisionRow] = []
    placed = [(entry, member, proven) for entry in entries for member, proven in zip(entry.members, entry.sealed.members, strict=True)]
    for entry, member, proven in placed:
        sealed = entry.sealed
        if member.fresh and member.sha256 in open_installs:
            transition_digest(
                conn,
                binding,
                sha256=member.sha256,
                expected=DigestVersion(PayloadDigestState.ACTIVE, 1),
                state=PayloadDigestState.ACTIVE,
                byte_receipt=proven.byte_receipt,
                protection_hint=1,
                operation_id=sealed.attempt_id,
                actor_id=sealed.authority.worker_id,
            )
        if not member.fresh or member.sha256 in present:
            continue
        created.append(
            {
                "namespace": binding.namespace,
                "sha256": member.sha256,
                "state": PayloadDigestState.ACTIVE.value,
                "incarnation": 1,
                "byte_receipt": proven.byte_receipt,
                "protection_hint": 1,
                "purge_epoch": None,
            }
        )
        decisions.append(
            {
                "event_id": uuid4().hex,
                "namespace": binding.namespace,
                "sha256": member.sha256,
                "event_kind": PayloadAuditEventKind.DECISION.value,
                "operation_id": sealed.attempt_id,
                "actor_id": sealed.authority.worker_id,
                "recorded_at": now,
                "evidence_json": json.dumps(
                    {
                        "prior_state": None,
                        "prior_incarnation": None,
                        "state": PayloadDigestState.ACTIVE.value,
                        "incarnation": 1,
                        "byte_receipt": proven.byte_receipt,
                        "protection_hint": 1,
                    },
                    sort_keys=True,
                ),
            }
        )
    if created:
        inserted = conn.execute(
            digests.insert().returning(digests.c.sha256), created, execution_options={"insertmanyvalues_page_size": _INSERT_ROWS}
        ).all()
        recorded = conn.execute(
            events.insert().returning(events.c.event_id), decisions, execution_options={"insertmanyvalues_page_size": _INSERT_ROWS}
        ).all()
        if len(inserted) != len(created):
            raise PayloadAttemptError("Payload digest insert did not preserve exact coverage")
        if len(recorded) != len(decisions):
            raise PayloadAttemptError("Payload decision insert did not preserve exact coverage")
    conn.execute(
        attempts.insert(),
        [
            {
                "namespace": binding.namespace,
                "kind": entry.sealed.authority.holder.kind.value,
                "holder_id": entry.sealed.authority.holder.holder_id,
                "generation": entry.sealed.authority.holder.generation,
                "attempt_id": entry.sealed.attempt_id,
                "worker_id": entry.sealed.authority.worker_id,
                "seat_epoch": entry.sealed.authority.seat_epoch,
                "state": PayloadAttemptState.SEALED.value,
                "member_count": len(entry.members),
                "manifest_hash": stable_hash([(m.sha256, m.supplied) for m in entry.members]),
                "admitted_at": now,
                "sealed_at": now,
                "invalidated_at": None,
                "disposition_id": None,
            }
            for entry in entries
        ],
    )
    conn.execute(manifest.insert(), [{"attempt_id": e.sealed.attempt_id, "sha256": m.sha256, "supplied": m.supplied} for e, m, _ in placed])
    conn.execute(
        acquisitions.insert(),
        [
            {
                "attempt_id": e.sealed.attempt_id,
                "sha256": m.sha256,
                "namespace": binding.namespace,
                "incarnation": v.incarnation,
                "temp_id": m.temp_id,
                "byte_receipt": v.byte_receipt,
                "supplied": m.supplied,
                "protection_ended_by": None,
            }
            for e, m, v in placed
        ],
    )
    protected = conn.execute(
        claims.insert().returning(claims.c.sha256),
        [
            {
                "namespace": binding.namespace,
                "sha256": v.sha256,
                "kind": e.sealed.authority.holder.kind.value,
                "holder_id": e.sealed.authority.holder.holder_id,
                "generation": e.sealed.authority.holder.generation,
                "attempt_id": e.sealed.attempt_id,
                "incarnation": v.incarnation,
                "state": PayloadClaimState.SEALED.value,
                "retirement_id": None,
                "protection_ended_by": None,
            }
            for e, _, v in placed
        ],
        execution_options={"insertmanyvalues_page_size": _INSERT_ROWS},
    ).all()
    if len(protected) != len(placed):
        raise PayloadAttemptError("Payload claim insert did not preserve exact coverage")
    transaction = conn.get_transaction()
    for entry in entries:
        entry.pending = None if transaction is None else ref(transaction)
