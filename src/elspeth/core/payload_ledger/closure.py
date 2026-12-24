"""Resumable, database-only decisions for an exact payload component.

Each operation runs on the caller's write connection. Namespace arbitration
serializes the decision. A savepoint also rolls back its writes if the caller
catches a refusal. The caller commits one page before using its continuation.
A plan is a CAS input only. Even ADMITTED work requires a separate permit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Connection, FromClause, RowMapping, Select, and_, exists, func, literal, or_, select, tuple_

from elspeth.contracts import ReproducibilityGrade, RunStatus
from elspeth.contracts.payload_identity import PayloadBinding, PayloadHolderKind, PayloadLedgerError, PayloadRunMode
from elspeth.core.index_use import rows_in
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import _utc
from elspeth.core.landscape.schema import (
    FROZEN_MEMBER_STATES,
    PayloadDigestState,
    PayloadDueState,
    PayloadMemberState,
    PayloadReservationState,
    PayloadWorkKind,
    PayloadWorkState,
    runs_table,
)
from elspeth.core.landscape.schema import payload_adjacency_table as adjacency
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_edges_table as edges
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_topology_table as topology
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger.binding import PayloadBindingError, recheck_payload_binding
from elspeth.core.payload_ledger.live_holders import CLOCK_MARGIN_SECONDS, oldest_live_start_on
from elspeth.core.payload_ledger.protection import (
    PayloadProtectionError,
    ProtectionState,
    inspect_protection_on,
    quarantine_on,
    require_unfrozen_on,
)
from elspeth.core.payload_ledger.provisioning import require_ready_registration_on
from elspeth.core.payload_ledger.publication import neighbors_on, provenance_on
from elspeth.core.payload_ledger.retirement import matches_retirement_decision_on, retired_holder_predicate

if TYPE_CHECKING:
    from elspeth.core.payload_ledger.issuance import PurgeEpoch, Reservation


class PayloadClosureError(PayloadLedgerError):
    """A stale planner, invalid nomination or incomplete database write."""


class PayloadClosureOccupied(PayloadClosureError):
    """The nominated member already belongs to unfinished work."""


def _identifier(value: str, width: int = 64) -> None:
    if type(value) is not str or not 1 <= len(value) <= width or "\x00" in value:
        raise PayloadClosureError("Invalid closure identifier")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadClosureError("Invalid closure identifier") from exc


def _page(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise PayloadClosureError("Closure page size must be between 1 and 100")


def _cutoff(conn: Connection, cutoff: datetime) -> None:
    if type(cutoff) is not datetime or cutoff.tzinfo is not UTC or cutoff > read_landscape_decision_time(conn):
        raise PayloadClosureError("Expected a fixed UTC cutoff no later than database time")


@dataclass(frozen=True, slots=True)
class DueCursor:
    retired_at: datetime
    retirement_id: str


@dataclass(frozen=True, slots=True)
class ClosureSeed:
    cursor: DueCursor
    namespace: str
    sha256: str
    incarnation: int
    revision: int
    cutoff: datetime


@dataclass(frozen=True, slots=True)
class WorkCursor:
    created_at: datetime
    work_id: str


@dataclass(frozen=True, slots=True)
class ClosurePlan:
    work_id: str
    namespace: str
    kind: PayloadWorkKind
    seed_sha256: str
    seed_incarnation: int
    planner_id: str
    revision: int
    topology_revision: int
    member_count: int
    verified_count: int
    state: PayloadWorkState
    created_at: datetime
    cutoff: datetime

    @property
    def cursor(self) -> WorkCursor:
        return WorkCursor(self.created_at, self.work_id)


def _owned() -> FromClause:
    """Each retirement with its exact holder generation, and that holder's run or grant."""
    r, h, run, g = retirements.c, holders.c, runs_table.c, grants.c
    return (
        retirements.join(
            holders, and_(h.namespace == r.namespace, h.kind == r.kind, h.holder_id == r.holder_id, h.generation == r.generation)
        )
        .outerjoin(runs_table, and_(h.kind == PayloadHolderKind.RUN, run.run_id == h.holder_id, run.payload_generation == h.generation))
        .outerjoin(grants, and_(g.namespace == h.namespace, g.kind == h.kind, g.holder_id == h.holder_id, g.generation == h.generation))
    )


def _settled_before_on(conn: Connection, namespace: str) -> datetime | None:
    """Before when a holder without a retention period must have given up to be decided now, or None if none is live.

    A live run can hold content that it stored before the digest had a row and has not recorded yet.
    No row shows that. A holder that registers and gives up the same content meanwhile has no retention
    period, so its retirement alone would let purge take the file. Only a run that started before that
    holder gave up can be in that position, because a later install finds the row and registers at once.
    So the time to compare is the holder's, not that of the receipt which purge writes when it finds it.
    """
    start = oldest_live_start_on(conn, namespace, read_landscape_decision_time(conn))
    return None if start is None else start - timedelta(seconds=CLOCK_MARGIN_SECONDS)


def _held_back(conn: Connection, namespace: str, key: str, version: int) -> bool:
    """Whether a live run can still hold this content without a record. See ``_settled_before_on``."""
    r = retirements.c
    latest = conn.scalar(
        select(func.max(holders.c.retired_at))
        .select_from(_owned())
        .where(r.namespace == namespace, r.sha256 == key, r.incarnation == version, retired_holder_predicate())
    )
    if latest is None:
        return False
    before = _settled_before_on(conn, namespace)
    return before is not None and _utc(latest) >= _utc(before)


def _eligible(namespace: str, cutoff: datetime, settled_before: datetime | None = None) -> Select[Any]:
    """The cutoff applies to the completed run, even for a newly committed retirement."""
    r, run = retirements.c, runs_table.c
    terminal = and_(
        run.payload_mode == PayloadRunMode.RUNNABLE,
        run.status.in_((RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.FAILED, RunStatus.EMPTY)),
        run.completed_at < cutoff,
        run.payloads_purged_at.is_not(None),
        or_(
            run.reproducibility_grade.is_(None),
            run.reproducibility_grade.in_((ReproducibilityGrade.FULL_REPRODUCIBLE, ReproducibilityGrade.ATTRIBUTABLE_ONLY)),
            and_(r.critical.is_(False), run.reproducibility_grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE),
        ),
    )
    settled = retired_holder_predicate()
    if settled_before is not None:
        settled = and_(settled, holders.c.retired_at < settled_before)
    return select(retirements).select_from(_owned()).where(r.namespace == namespace, r.state == PayloadDueState.DUE, or_(settled, terminal))


def _seed(row: RowMapping, cutoff: datetime) -> ClosureSeed:
    return ClosureSeed(
        DueCursor(_utc(row["retired_at"]), row["retirement_id"]),
        row["namespace"],
        row["sha256"],
        row["incarnation"],
        row["revision"],
        cutoff,
    )


def _occupied(namespace: str, key: str | ColumnElement[str], version: int | ColumnElement[int]) -> ColumnElement[bool]:
    """A settlement in progress owns its old receipts, never a later incarnation."""
    m = members.c
    return exists().where(
        m.namespace == namespace,
        m.sha256 == key,
        m.incarnation == version,
        or_(m.state.in_(FROZEN_MEMBER_STATES), m.state == PayloadMemberState.SETTLED),
    )


def due_page_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    cutoff: datetime,
    after: DueCursor | None = None,
    limit: int = 100,
    snapshot: bool = False,
) -> tuple[ClosureSeed, ...]:
    """Nominate marked RUN retirements or retired staging work in stable key order."""
    return _due_page(conn, binding, PayloadHolderKind.RUN, cutoff, after, limit, snapshot=snapshot)


def due_share_page_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    cutoff: datetime,
    after: DueCursor | None = None,
    limit: int = 100,
    snapshot: bool = False,
) -> tuple[ClosureSeed, ...]:
    """Recover a closed SHARE independently of the RUN nomination budget."""
    return _due_page(conn, binding, PayloadHolderKind.SHARE, cutoff, after, limit, snapshot=snapshot)


def _due_page(
    conn: Connection,
    binding: PayloadBinding,
    kind: PayloadHolderKind,
    cutoff: datetime,
    after: DueCursor | None,
    limit: int,
    *,
    snapshot: bool,
) -> tuple[ClosureSeed, ...]:
    _page(limit)
    if snapshot is True:
        require_ready_registration_on(conn, binding)
    else:
        recheck_payload_binding(conn, binding)
    _cutoff(conn, cutoff)
    r = retirements.c
    # Whatever must wait is skipped here, so it does not keep later retirements from their turn.
    query = _eligible(binding.namespace, cutoff, _settled_before_on(conn, binding.namespace)).where(
        r.kind == kind,
        r.work_id.is_(None),
        ~_occupied(binding.namespace, r.sha256, r.incarnation),
        ~exists().where(
            work.c.namespace == r.namespace,
            work.c.seed_sha256 == r.sha256,
            work.c.seed_incarnation == r.incarnation,
            work.c.completed_at.is_(None),
        ),
    )
    if after is not None:
        if type(after) is not DueCursor:
            raise PayloadClosureError("Expected a retirement cursor")
        query = query.where(tuple_(r.retired_at, r.retirement_id) > (after.retired_at, after.retirement_id))
    return tuple(_seed(row, cutoff) for row in conn.execute(query.order_by(r.retired_at, r.retirement_id).limit(limit)).mappings())


def _plan(row: RowMapping) -> ClosurePlan:
    return ClosurePlan(
        row["work_id"],
        row["namespace"],
        PayloadWorkKind(row["kind"]),
        row["seed_sha256"],
        row["seed_incarnation"],
        row["planner_id"],
        row["revision"],
        row["topology_revision"],
        row["member_count"],
        row["verified_count"],
        PayloadWorkState(row["state"]),
        _utc(row["created_at"]),
        _utc(row["cutoff"]),
    )


def pending_closures_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    after: WorkCursor | None = None,
    limit: int = 100,
    snapshot: bool = False,
    kind: PayloadWorkKind | None = None,
) -> tuple[ClosurePlan, ...]:
    """Recovery has its own page budget, independent of new nominations."""
    _page(limit)
    if snapshot is True:
        require_ready_registration_on(conn, binding)
    else:
        recheck_payload_binding(conn, binding)
    query = select(work).where(work.c.namespace == binding.namespace, work.c.completed_at.is_(None))
    if kind is not None:
        if type(kind) is not PayloadWorkKind:
            raise PayloadClosureError("Expected an exact recovery kind")
        query = query.where(work.c.kind == kind)
    if after is not None:
        if type(after) is not WorkCursor:
            raise PayloadClosureError("Expected a closure work cursor")
        query = query.where(tuple_(work.c.created_at, work.c.work_id) > (after.created_at, after.work_id))
    return tuple(_plan(row) for row in conn.execute(query.order_by(work.c.created_at, work.c.work_id).limit(limit)).mappings())


def matches_closure_on(conn: Connection, binding: PayloadBinding, plan: ClosurePlan) -> bool:
    """Confirm just the committed revision in a fresh authority read.

    Even a matching revision grants no right to issue. Each admitting page
    must additionally confirm its exact reservations before using them.
    """
    options = conn.get_execution_options()
    if WRITE_INTENT_OPTION in options and options[WRITE_INTENT_OPTION] is True:
        return False
    if type(plan) is not ClosurePlan or plan.namespace != binding.namespace:
        return False
    try:
        require_ready_registration_on(conn, binding)
    except PayloadBindingError:
        return False
    row = conn.execute(select(work).where(work.c.namespace == binding.namespace, work.c.work_id == plan.work_id)).mappings().one_or_none()
    terminal = plan.state in (PayloadWorkState.WITHDRAWN, PayloadWorkState.COMPLETE)
    return row is not None and _plan(row) == plan and (row["completed_at"] is not None) == terminal


def _locked(conn: Connection, binding: PayloadBinding, plan: ClosurePlan) -> None:
    recheck_payload_binding(conn, binding)
    if (
        type(plan) is not ClosurePlan
        or type(plan.state) is not PayloadWorkState
        or type(plan.kind) is not PayloadWorkKind
        or any(
            type(v) is not int
            for v in (plan.revision, plan.topology_revision, plan.seed_incarnation, plan.member_count, plan.verified_count)
        )
    ):
        raise PayloadClosureError("Expected an exact closure plan")
    row = (
        conn.execute(
            select(work)
            .where(work.c.namespace == binding.namespace, work.c.work_id == plan.work_id, work.c.completed_at.is_(None))
            .with_for_update()
        )
        .mappings()
        .one_or_none()
    )
    if row is None or _plan(row) != plan:
        raise PayloadClosureError("Closure planner, revision or phase is stale")


def _save(conn: Connection, previous: ClosurePlan, updated: ClosurePlan) -> ClosurePlan:
    """Fence every page, even if only a member cursor changed."""
    terminal = updated.state in (PayloadWorkState.COMPLETE, PayloadWorkState.WITHDRAWN)
    result = conn.execute(
        work.update()
        .where(
            work.c.namespace == previous.namespace,
            work.c.work_id == previous.work_id,
            work.c.state == previous.state,
            work.c.planner_id == previous.planner_id,
            work.c.revision == previous.revision,
            work.c.completed_at.is_(None),
        )
        .values(
            revision=previous.revision + 1,
            planner_id=updated.planner_id,
            state=updated.state,
            member_count=updated.member_count,
            verified_count=updated.verified_count,
            completed_at=read_landscape_decision_time(conn) if terminal else None,
        )
    )
    if result.rowcount != 1:
        raise PayloadClosureError("Closure page lost its revision")
    return replace(updated, revision=previous.revision + 1)


def recover_closure_on(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, *, planner_id: str) -> ClosurePlan:
    """Take over exactly one version, without transferring any executor permit."""
    _identifier(planner_id, 128)
    _locked(conn, binding, plan)
    with conn.begin_nested():
        return _save(conn, plan, replace(plan, planner_id=planner_id))


def _topology(conn: Connection, namespace: str) -> int:
    revision = conn.scalar(select(topology.c.revision).where(topology.c.namespace == namespace))
    return 0 if revision is None else revision


def _add_member(conn: Connection, plan: ClosurePlan, sha256: str, incarnation: int, *, parent: str | None, ordinal: int) -> None:
    row = (
        conn.execute(
            members.insert()
            .values(
                work_id=plan.work_id,
                namespace=plan.namespace,
                sha256=sha256,
                incarnation=incarnation,
                state=PayloadMemberState.QUEUED,
                parent_sha256=parent,
                discovery_ordinal=ordinal,
            )
            .returning(members)
        )
        .mappings()
        .one_or_none()
    )
    if (
        row is None
        or row["work_id"] != plan.work_id
        or row["namespace"] != plan.namespace
        or row["sha256"] != sha256
        or row["incarnation"] != incarnation
        or row["parent_sha256"] != parent
        or row["discovery_ordinal"] != ordinal
        or row["state"] != PayloadMemberState.QUEUED
        or row["cursor_sha256"] is not None
        or row["cursor_publication_id"] is not None
    ):
        raise PayloadClosureError("Incomplete closure member insert")


def _begin(
    conn: Connection,
    binding: PayloadBinding,
    *,
    work_id: str,
    planner_id: str,
    kind: PayloadWorkKind,
    sha256: str,
    incarnation: int,
    cutoff: datetime,
) -> ClosurePlan:
    _identifier(work_id)
    _identifier(planner_id, 128)
    namespace = binding.namespace
    if conn.scalar(select(work.c.work_id).where(work.c.work_id == work_id)) is not None:
        raise PayloadClosureError("Closure work or seed is already assigned")
    if conn.scalar(select(_occupied(namespace, sha256, incarnation))) or conn.scalar(
        select(
            exists().where(
                work.c.namespace == namespace,
                work.c.seed_sha256 == sha256,
                work.c.seed_incarnation == incarnation,
                work.c.completed_at.is_(None),
            )
        )
    ):
        raise PayloadClosureOccupied("Closure work or seed is already assigned")
    now = read_landscape_decision_time(conn)
    plan = ClosurePlan(
        work_id,
        namespace,
        kind,
        sha256,
        incarnation,
        planner_id,
        1,
        _topology(conn, namespace),
        1,
        0,
        PayloadWorkState.DISCOVERING,
        now,
        cutoff,
    )
    row = (
        conn.execute(
            work.insert()
            .values(
                work_id=work_id,
                namespace=namespace,
                kind=kind,
                seed_sha256=sha256,
                seed_incarnation=incarnation,
                revision=1,
                topology_revision=plan.topology_revision,
                state=plan.state,
                planner_id=planner_id,
                created_at=now,
                cutoff=cutoff,
                member_count=1,
                verified_count=0,
            )
            .returning(work)
        )
        .mappings()
        .one_or_none()
    )
    if row is None or _plan(row) != plan:
        raise PayloadClosureError("Incomplete closure work insert")
    _add_member(conn, plan, sha256, incarnation, parent=None, ordinal=0)
    return plan


def begin_closure_on(conn: Connection, binding: PayloadBinding, *, seed: ClosureSeed, work_id: str, planner_id: str) -> ClosurePlan:
    """Bind the nominated version only. Other receipts stay independently due."""
    recheck_payload_binding(conn, binding)
    if (
        type(seed) is not ClosureSeed
        or type(seed.cursor) is not DueCursor
        or type(seed.revision) is not int
        or type(seed.incarnation) is not int
    ):
        raise PayloadClosureError("Expected a versioned retirement")
    _cutoff(conn, seed.cutoff)
    r = retirements.c
    row = (
        conn.execute(_eligible(binding.namespace, seed.cutoff).where(r.retirement_id == seed.cursor.retirement_id, r.work_id.is_(None)))
        .mappings()
        .one_or_none()
    )
    if row is None or _seed(row, seed.cutoff) != seed:
        raise PayloadClosureError("Retirement changed or is no longer eligible")
    with conn.begin_nested():
        plan = _begin(
            conn,
            binding,
            work_id=work_id,
            planner_id=planner_id,
            kind=PayloadWorkKind.PURGE,
            sha256=seed.sha256,
            incarnation=seed.incarnation,
            cutoff=seed.cutoff,
        )
        if (
            conn.execute(
                retirements.update()
                .where(
                    r.namespace == binding.namespace,
                    r.retirement_id == seed.cursor.retirement_id,
                    r.state == PayloadDueState.DUE,
                    r.revision == seed.revision,
                    r.work_id.is_(None),
                )
                .values(work_id=work_id, revision=seed.revision + 1)
            ).rowcount
            != 1
        ):
            raise PayloadClosureError("Closure could not bind its exact retirement")
        return plan


def begin_reconcile_on(conn: Connection, binding: PayloadBinding, *, sha256: str, work_id: str, planner_id: str) -> ClosurePlan:
    """A canonical listing nominates a digest, never a particular old version."""
    if type(sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise PayloadClosureError("Invalid reconciliation digest")
    recheck_payload_binding(conn, binding)
    digest = conn.execute(
        select(digests.c.state, digests.c.incarnation)
        .where(digests.c.namespace == binding.namespace, digests.c.sha256 == sha256)
        .with_for_update()
    ).one_or_none()
    if digest is not None and digest.state == PayloadDigestState.DELETING:
        raise PayloadClosureOccupied("Digest already has a reservation")
    with conn.begin_nested():
        return _begin(
            conn,
            binding,
            work_id=work_id,
            planner_id=planner_id,
            kind=PayloadWorkKind.RECONCILE,
            sha256=sha256,
            incarnation=1 if digest is None else digest.incarnation,
            cutoff=read_landscape_decision_time(conn),
        )


def _member_page(conn: Connection, plan: ClosurePlan, state: PayloadMemberState, limit: int) -> list[RowMapping]:
    return list(
        conn.execute(
            select(members)
            .where(members.c.work_id == plan.work_id, members.c.state == state)
            .order_by(members.c.discovery_ordinal)
            .limit(limit)
        ).mappings()
    )


def _member(conn: Connection, plan: ClosurePlan, key: str) -> RowMapping | None:
    return (
        conn.execute(
            select(members).where(
                members.c.work_id == plan.work_id,
                members.c.namespace == plan.namespace,
                members.c.sha256 == key,
            )
        )
        .mappings()
        .one_or_none()
    )


def _move(
    conn: Connection, row: RowMapping, state: PayloadMemberState, *, cursor: str | None = None, publication: str | None = None
) -> None:
    m = members.c
    result = conn.execute(
        members.update()
        .where(
            m.work_id == row["work_id"],
            m.namespace == row["namespace"],
            m.sha256 == row["sha256"],
            m.incarnation == row["incarnation"],
            m.state == row["state"],
            m.discovery_ordinal == row["discovery_ordinal"],
            m.cursor_sha256 == row["cursor_sha256"],
            m.cursor_publication_id == row["cursor_publication_id"],
        )
        .values(state=state, cursor_sha256=cursor, cursor_publication_id=publication)
    )
    if result.rowcount != 1:
        raise PayloadClosureError("Closure member changed before its decision")


def _withdraw(plan: ClosurePlan) -> ClosurePlan:
    return replace(plan, state=PayloadWorkState.WITHDRAWING)


def _discrepancy(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, reason: str, row: RowMapping | None = None) -> ClosurePlan:
    quarantine_on(
        conn,
        binding,
        sha256=plan.seed_sha256 if row is None else row["sha256"],
        incarnation=plan.seed_incarnation if row is None else row["incarnation"],
        work_id=plan.work_id,
        reason=reason,
        actor_id=plan.planner_id,
    )
    return _withdraw(plan)


def withdraw_closure_on(conn: Connection, binding: PayloadBinding, plan: ClosurePlan) -> ClosurePlan:
    """Stop a closure before full admission. Its reservations are given back page by page."""
    _locked(conn, binding, plan)
    if plan.state not in (PayloadWorkState.DISCOVERING, PayloadWorkState.FROZEN, PayloadWorkState.APPROVED):
        raise PayloadClosureError("Expected a closure before full admission")
    with conn.begin_nested():
        return _save(conn, plan, _withdraw(plan))


def _release_page(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, limit: int) -> ClosurePlan:
    from elspeth.core.payload_ledger.issuance import return_page_on

    remaining = limit
    for state in (PayloadMemberState.FROZEN, PayloadMemberState.VERIFIED, PayloadMemberState.DISCOVERED, PayloadMemberState.QUEUED):
        page = _member_page(conn, plan, state, remaining + 1)
        for row in page[:remaining]:
            _move(conn, row, PayloadMemberState.RELEASED)
        if len(page) > remaining:
            return plan
        remaining -= len(page)
    if remaining:
        return_page_on(conn, binding, work_id=plan.work_id, verified=frozenset(), limit=remaining)
    if _member_page(conn, plan, PayloadMemberState.RESERVED, 1):
        return plan
    _unassign_seed(conn, plan)
    return replace(plan, state=PayloadWorkState.WITHDRAWN)


def returning_on(conn: Connection, plan: ClosurePlan) -> bool:
    """A released member of an admitted closure shows an interrupted return. It can only continue."""
    return plan.state is PayloadWorkState.ADMITTED and bool(_member_page(conn, plan, PayloadMemberState.RELEASED, 1))


def return_closure_on(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, *, verified: frozenset[str], limit: int) -> ClosurePlan:
    """Give back one page of a fully admitted closure which removed nothing.

    An admitted singleton ends WITHDRAWN. The work table allows an admitted
    group to end only as COMPLETE: its released members, returned reservations
    and return decisions record that no content was removed.
    """
    from elspeth.core.payload_ledger.issuance import return_page_on

    _page(limit)
    _locked(conn, binding, plan)
    if plan.state is not PayloadWorkState.ADMITTED:
        raise PayloadClosureError("Expected a fully admitted closure")
    with conn.begin_nested():
        return_page_on(conn, binding, work_id=plan.work_id, verified=verified, limit=limit)
        updated = plan
        if not _member_page(conn, plan, PayloadMemberState.RESERVED, 1):
            _unassign_seed(conn, plan)
            updated = replace(plan, state=PayloadWorkState.WITHDRAWN if plan.member_count == 1 else PayloadWorkState.COMPLETE)
        return _save(conn, plan, updated)


def _unassign_seed(conn: Connection, plan: ClosurePlan) -> None:
    """Make the nominated retirement due again for a later purge."""
    if plan.kind is PayloadWorkKind.PURGE:
        r = retirements.c
        assigned = (
            r.namespace == plan.namespace,
            r.sha256 == plan.seed_sha256,
            r.incarnation == plan.seed_incarnation,
            r.work_id == plan.work_id,
            r.state == PayloadDueState.DUE,
        )
        receipt = conn.execute(select(r.retirement_id, r.revision).where(*assigned).limit(2)).one_or_none()
        if (
            receipt is None
            or conn.execute(
                retirements.update()
                .where(*assigned, r.retirement_id == receipt.retirement_id, r.revision == receipt.revision)
                .values(work_id=None, revision=receipt.revision + 1)
            ).rowcount
            != 1
        ):
            raise PayloadClosureError("Missing closure retirement during withdrawal")


def _reachable(conn: Connection, plan: ClosurePlan, row: RowMapping) -> bool:
    """Each nonseed needs a live link to an earlier, already verified member."""
    parent_key = row["parent_sha256"]
    if row["discovery_ordinal"] == 0:
        return parent_key is None and row["sha256"] == plan.seed_sha256 and row["incarnation"] == plan.seed_incarnation
    parent = _member(conn, plan, parent_key)
    if parent is None or parent["discovery_ordinal"] >= row["discovery_ordinal"] or parent["state"] != PayloadMemberState.FROZEN:
        return False
    left, right = sorted((row, parent), key=lambda item: item["sha256"])
    a = adjacency.c
    return (
        conn.scalar(
            select(a.revision).where(
                a.namespace == plan.namespace,
                a.left_sha256 == left["sha256"],
                a.left_incarnation == left["incarnation"],
                a.right_sha256 == right["sha256"],
                a.right_incarnation == right["incarnation"],
                a.revision <= plan.topology_revision,
                a.retired_by.is_(None),
            )
        )
        is not None
    )


def _gate(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, row: RowMapping) -> ClosurePlan | None:
    """A competing freeze is temporary. A contradicted exact member is evidence."""
    key, version = row["sha256"], row["incarnation"]
    try:
        require_unfrozen_on(conn, binding, ((key, version),))
    except PayloadProtectionError:
        return _withdraw(plan)
    if (
        conn.scalar(
            select(work.c.work_id).where(
                work.c.namespace == plan.namespace,
                work.c.seed_sha256 == key,
                work.c.seed_incarnation == version,
                work.c.completed_at.is_(None),
                work.c.work_id != plan.work_id,
            )
        )
        is not None
    ):
        return _withdraw(plan)
    current = conn.execute(
        select(digests.c.state, digests.c.incarnation)
        .where(digests.c.namespace == plan.namespace, digests.c.sha256 == key)
        .with_for_update()
    ).one_or_none()
    if current is not None and current.state == PayloadDigestState.DELETING:
        return _withdraw(plan)
    if plan.kind is PayloadWorkKind.RECONCILE and plan.member_count == 1:
        if version != (1 if current is None else current.incarnation):
            return _withdraw(plan)
    elif current is None or current.incarnation != version or current.state != PayloadDigestState.ACTIVE:
        return _discrepancy(conn, binding, plan, "closure_member_incarnation", row)
    elif _held_back(conn, plan.namespace, key, version):
        return _withdraw(plan)
    return _inspect(conn, binding, plan, row)


def _inspect(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, row: RowMapping) -> ClosurePlan | None:
    state = inspect_protection_on(conn, binding, sha256=row["sha256"], incarnation=row["incarnation"])
    if state is ProtectionState.INCONSISTENT:
        return _discrepancy(conn, binding, plan, "closure_protection_inconsistent", row)
    if state is not ProtectionState.CLEAR:
        return _withdraw(plan)
    return None


def _discover(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, limit: int) -> ClosurePlan:
    """Expand one frontier page, then make an independent pass before freezing.

    The second walk compares every edge against persisted membership, including
    the seed's links. Monotone parent ordinals rule out disconnected islands.
    """
    if _topology(conn, plan.namespace) != plan.topology_revision:
        return _withdraw(plan)
    frontier = _member_page(conn, plan, PayloadMemberState.QUEUED, 1)
    expanding = bool(frontier)
    if not expanding:
        frontier = _member_page(conn, plan, PayloadMemberState.DISCOVERED, 1)
    if not frontier:
        return _discrepancy(conn, binding, plan, "closure_frontier_missing")
    row = frontier[0]
    if expanding and plan.verified_count:
        return _discrepancy(conn, binding, plan, "closure_frontier_reopened", row)
    if not expanding and (row["discovery_ordinal"] != plan.verified_count or not _reachable(conn, plan, row)):
        return _discrepancy(conn, binding, plan, "closure_unreachable_member", row)
    page = neighbors_on(
        conn,
        binding,
        sha256=row["sha256"],
        incarnation=row["incarnation"],
        after_sha256=row["cursor_sha256"],
        limit=limit,
    )
    if page.revision != plan.topology_revision:
        return _withdraw(plan)
    if page.discrepancy:
        return _discrepancy(conn, binding, plan, "closure_edge_disagreement", row)
    additions = []
    for neighbor in page.neighbors:
        found = _member(conn, plan, neighbor.sha256)
        if found is None and expanding:
            additions.append(neighbor)
        elif found is None or found["incarnation"] != neighbor.incarnation:
            return _discrepancy(conn, binding, plan, "closure_missing_neighbor", row)
    for neighbor in additions:
        _add_member(conn, plan, neighbor.sha256, neighbor.incarnation, parent=row["sha256"], ordinal=plan.member_count)
        plan = replace(plan, member_count=plan.member_count + 1)
    if page.next_sha256 is not None:
        _move(conn, row, PayloadMemberState(row["state"]), cursor=page.next_sha256)
        return plan
    if expanding:
        _move(conn, row, PayloadMemberState.DISCOVERED)
        return plan
    blocked = _gate(conn, binding, plan, row)
    if blocked is not None:
        return blocked
    _move(conn, row, PayloadMemberState.FROZEN)
    plan = replace(plan, verified_count=plan.verified_count + 1)
    remaining = _member_page(conn, plan, PayloadMemberState.DISCOVERED, 1)
    if bool(remaining) != (plan.verified_count < plan.member_count):
        return _discrepancy(conn, binding, plan, "closure_cardinality", row)
    return plan if remaining else replace(plan, state=PayloadWorkState.FROZEN)


def _next_ordinal(conn: Connection, plan: ClosurePlan, state: PayloadMemberState) -> int:
    m = members.c
    last = conn.scalar(
        select(m.discovery_ordinal).where(m.work_id == plan.work_id, m.state == state).order_by(m.discovery_ordinal.desc()).limit(1)
    )
    return 0 if last is None else last + 1


def _check_receipts(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, row: RowMapping, limit: int) -> tuple[bool, str | None]:
    """Check each exact DUE witness, including nonseed and reconcile retirements."""
    r = retirements.c
    query = select(r.retirement_id).where(
        r.namespace == plan.namespace,
        r.sha256 == row["sha256"],
        r.incarnation == row["incarnation"],
        r.state == PayloadDueState.DUE,
    )
    if row["cursor_publication_id"] is not None:
        query = query.where(r.retirement_id > row["cursor_publication_id"])
    identifiers = conn.scalars(query.order_by(r.retirement_id).limit(limit + 1)).all()
    if not identifiers:
        return True, None
    page = identifiers[:limit]
    # A nonseed receipt may have committed after nomination. Its own sticky
    # mark and grade still apply, independently of the invocation's RUN cutoff.
    valid = (
        _eligible(plan.namespace, read_landscape_decision_time(conn))
        .with_only_columns(r.retirement_id)
        .where(
            r.retirement_id.in_(page),
            or_(r.work_id.is_(None), r.work_id == plan.work_id),
        )
    )
    checked = set(conn.scalars(valid)) == set(page) and all(
        matches_retirement_decision_on(conn, binding, retirement_id=rid) for rid in page
    )
    return checked, page[-1] if len(identifiers) > limit else None


def _frontier(conn: Connection, publication: str | None, retirement: str | None) -> str | None:
    """Seek both streams after their common verified prefix, using database collation."""
    if retirement is None:
        return publication
    if publication is None:
        return retirement
    return publication if conn.scalar(select(literal(publication) < retirement)) else retirement


def _transition_page(
    conn: Connection, plan: ClosurePlan, source: PayloadMemberState, target: PayloadMemberState, limit: int
) -> list[RowMapping]:
    """Require one contiguous prefix and an intact tail, using indexed state seeks."""
    m = members.c
    disallowed = tuple(state for state in PayloadMemberState if state not in (source, target))
    unexpected = select(m.sha256).where(m.work_id == plan.work_id, m.state.in_(disallowed)).limit(1)
    if plan.verified_count != plan.member_count or conn.scalar(unexpected) is not None:
        return []
    start = _next_ordinal(conn, plan, target)
    page = _member_page(conn, plan, source, limit)
    if len(page) != min(limit, plan.member_count - start) or any(row["discovery_ordinal"] != start + i for i, row in enumerate(page)):
        return []
    return page


def _verify(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, limit: int) -> ClosurePlan:
    page = _transition_page(conn, plan, PayloadMemberState.FROZEN, PayloadMemberState.VERIFIED, 2)
    if not page:
        return _discrepancy(conn, binding, plan, "closure_frozen_coverage")
    row = page[0]
    provenance = provenance_on(
        conn, binding, sha256=row["sha256"], incarnation=row["incarnation"], after_publication_id=row["cursor_publication_id"], limit=limit
    )
    if provenance.discrepancy:
        return _discrepancy(conn, binding, plan, "closure_provenance", row)
    if provenance.neighbors:
        # A traversal cursor is not proof that it visited every endpoint.
        # Check the declaration page against independently frozen membership.
        m = members.c
        expected = {(peer.sha256, peer.incarnation) for peer in provenance.neighbors}
        covered = select(m.sha256, m.incarnation).where(
            m.namespace == plan.namespace,
            m.work_id == plan.work_id,
            m.state.in_((PayloadMemberState.FROZEN, PayloadMemberState.VERIFIED)),
            rows_in((m.sha256, m.incarnation), expected),
        )
        if set(conn.execute(covered)) != expected:
            return _discrepancy(conn, binding, plan, "closure_missing_endpoint", row)
    clear, retirement = _check_receipts(conn, binding, plan, row, limit)
    if not clear:
        return _discrepancy(conn, binding, plan, "closure_retirement_authority", row)
    cursor = _frontier(conn, provenance.next_publication_id, retirement)
    if cursor is not None:
        _move(conn, row, PayloadMemberState.FROZEN, publication=cursor)
        return plan
    blocked = _inspect(conn, binding, plan, row)
    if blocked is not None:
        return blocked
    _move(conn, row, PayloadMemberState.VERIFIED)
    if len(page) > 1:
        return plan
    if plan.kind is PayloadWorkKind.RECONCILE and plan.member_count != 1:
        # Directory enumeration cannot retire another member's dependencies.
        return _withdraw(plan)
    return replace(plan, state=PayloadWorkState.APPROVED)


def advance_closure_on(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, *, limit: int = 100) -> ClosurePlan:
    """Advance one bounded frontier, provenance or release page."""
    _page(limit)
    _locked(conn, binding, plan)
    with conn.begin_nested():
        if plan.state is PayloadWorkState.DISCOVERING:
            updated = _discover(conn, binding, plan, limit)
        elif plan.state is PayloadWorkState.FROZEN:
            updated = _verify(conn, binding, plan, limit)
        elif plan.state is PayloadWorkState.WITHDRAWING:
            updated = _release_page(conn, binding, plan, limit)
        else:
            raise PayloadClosureError("Expected a closure in preparation or withdrawal")
        return _save(conn, plan, updated)


def require_seed_on(conn: Connection, binding: PayloadBinding, *, work_id: str, sha256: str, incarnation: int, cutoff: datetime) -> None:
    """Recheck the exact assigned PURGE retirement under current namespace arbitration."""
    recheck_payload_binding(conn, binding)
    r = retirements.c
    assigned = _eligible(binding.namespace, cutoff).where(
        r.sha256 == sha256,
        r.incarnation == incarnation,
        r.work_id == work_id,
    )
    receipts = conn.scalars(assigned.with_only_columns(r.retirement_id).limit(2)).all()
    if len(receipts) != 1 or not matches_retirement_decision_on(conn, binding, retirement_id=receipts[0]):
        raise PayloadClosureError("Expected one eligible retirement for this purge seed")


def _authorized(conn: Connection, binding: PayloadBinding, plan: ClosurePlan) -> bool:
    if plan.kind is PayloadWorkKind.RECONCILE:
        return plan.member_count == 1
    try:
        require_seed_on(conn, binding, work_id=plan.work_id, sha256=plan.seed_sha256, incarnation=plan.seed_incarnation, cutoff=plan.cutoff)
    except PayloadClosureError:
        return False
    return True


def admit_closure_on(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, *, epoch: PurgeEpoch, limit: int = 100) -> ClosurePlan:
    """Reserve a contiguous prefix. No permit can issue during partial admission."""
    updated, _ = admit_page_on(conn, binding, plan, epoch=epoch, limit=limit)
    return updated


def admit_page_on(
    conn: Connection, binding: PayloadBinding, plan: ClosurePlan, *, epoch: PurgeEpoch, limit: int
) -> tuple[ClosurePlan, tuple[Reservation, ...]]:
    """Return the exact newly reserved keys for independent commit readback."""
    from elspeth.core.payload_ledger.issuance import PurgeMember, reserve_on

    _page(limit)
    _locked(conn, binding, plan)
    if plan.state is not PayloadWorkState.APPROVED:
        raise PayloadClosureError("Expected approved work before admission")
    with conn.begin_nested():
        page = _transition_page(conn, plan, PayloadMemberState.VERIFIED, PayloadMemberState.RESERVED, limit + 1)
        blocked = None
        if not page:
            blocked = _discrepancy(conn, binding, plan, "closure_admission_coverage")
        elif not _authorized(conn, binding, plan):
            blocked = _discrepancy(conn, binding, plan, "closure_retirement_authority")
        else:
            for row in page[:limit]:
                blocked = _inspect(conn, binding, plan, row)
                if blocked is not None:
                    break
        if blocked is not None:
            # A committed group reservation remains held pending scoped repair.
            return _save(conn, plan, plan if _member_page(conn, plan, PayloadMemberState.RESERVED, 1) else blocked), ()
        reserved = tuple(
            reserve_on(
                conn,
                binding,
                epoch,
                PurgeMember(plan.work_id, row["sha256"], row["incarnation"]),
                planner_id=plan.planner_id,
                revision=plan.revision,
            )
            for row in sorted(page[:limit], key=lambda item: item["sha256"])
        )
        updated = plan if len(page) > limit else replace(plan, state=PayloadWorkState.ADMITTED)
        return _save(conn, plan, updated), reserved


class _SettlementMismatch(Exception):
    """Roll back this page, then record the discrepancy on the outer transaction."""


def _require_disposition(rowcount: int) -> None:
    if rowcount != 1:
        raise _SettlementMismatch("closure_disposition_conflict")


def _terminal(conn: Connection, plan: ClosurePlan, key: str, version: int) -> None:
    m, r = members.c, reservations.c
    receipt = (
        select(m.terminal_id)
        .join(reservations, and_(r.namespace == m.namespace, r.work_id == m.work_id, r.sha256 == m.sha256, r.incarnation == m.incarnation))
        .where(
            m.namespace == plan.namespace,
            m.work_id == plan.work_id,
            m.sha256 == key,
            m.incarnation == version,
            m.state == PayloadMemberState.SETTLED,
            r.state == PayloadReservationState.SETTLED,
            m.terminal_id == r.disposition_id,
            m.settled_at == r.disposed_at,
        )
    )
    if conn.scalar(receipt) is None:
        raise _SettlementMismatch("closure_terminal_mismatch")


def _settle_edge(conn: Connection, plan: ClosurePlan, edge: RowMapping) -> bool:
    """Drop compact adjacency only after its last exact old witness, in either direction."""
    left = (edge["left_sha256"], edge["left_incarnation"])
    right = (edge["right_sha256"], edge["right_incarnation"])
    _terminal(conn, plan, *left)
    _terminal(conn, plan, *right)
    e, a, o = edges.c, adjacency.c, obligations.c
    retire = conn.scalar(
        select(o.retirement_id).where(
            o.publication_id == edge["publication_id"],
            o.namespace == plan.namespace,
            o.sha256 == left[0],
            o.incarnation == left[1],
            o.settled_by.is_(None),
        )
    )
    if retire is None or retire != edge["retirement_id"]:
        raise _SettlementMismatch("closure_edge_retirement")
    changed = conn.execute(
        edges.update()
        .where(
            e.publication_id == edge["publication_id"],
            e.role == edge["role"],
            e.namespace == plan.namespace,
            e.left_sha256 == left[0],
            e.left_incarnation == left[1],
            e.right_sha256 == right[0],
            e.right_incarnation == right[1],
            e.retirement_id == retire,
            e.settled_by.is_(None),
        )
        .values(settled_by=plan.work_id),
    )
    _require_disposition(changed.rowcount)
    if left == right:
        return False
    for origin, target in ((left, right), (right, left)):
        remaining = (
            select(e.publication_id)
            .where(
                e.namespace == plan.namespace,
                e.left_sha256 == origin[0],
                e.left_incarnation == origin[1],
                e.right_sha256 == target[0],
                e.right_incarnation == target[1],
                e.settled_by.is_(None),
            )
            .limit(1)
        )
        if conn.scalar(remaining) is not None:
            return False
    left, right = sorted((left, right))
    changed = conn.execute(
        adjacency.update()
        .where(
            a.namespace == plan.namespace,
            a.left_sha256 == left[0],
            a.left_incarnation == left[1],
            a.right_sha256 == right[0],
            a.right_incarnation == right[1],
            a.revision <= plan.topology_revision,
            a.retired_by.is_(None),
        )
        .values(retired_by=plan.work_id),
    )
    _require_disposition(changed.rowcount)
    return True


def _settle_edges(conn: Connection, plan: ClosurePlan, row: RowMapping, limit: int) -> bool:
    """The unsettled partial indices are the durable queues, including repeated witnesses."""
    e, a = edges.c, adjacency.c
    key, version = row["sha256"], row["incarnation"]
    changed = False
    for k, v in ((e.left_sha256, e.left_incarnation), (e.right_sha256, e.right_incarnation)):
        page = (
            conn.execute(
                select(edges)
                .where(
                    e.namespace == plan.namespace,
                    k == key,
                    v == version,
                    e.settled_by.is_(None),
                )
                .limit(limit + 1)
            )
            .mappings()
            .all()
        )
        for edge in page[:limit]:
            if _settle_edge(conn, plan, edge):
                changed = True
        limit -= len(page)
        if limit < 0:
            break
    if changed:
        current = _topology(conn, plan.namespace)
        bumped = conn.execute(
            topology.update().where(topology.c.namespace == plan.namespace, topology.c.revision == current).values(revision=current + 1),
        )
        _require_disposition(bumped.rowcount)
    if limit < 0:
        return False
    for k, v in ((a.left_sha256, a.left_incarnation), (a.right_sha256, a.right_incarnation)):
        if (
            conn.scalar(select(a.revision).where(a.namespace == plan.namespace, k == key, v == version, a.retired_by.is_(None)).limit(1))
            is not None
        ):
            raise _SettlementMismatch("closure_remaining_adjacency")
    return True


def _settle_obligations(conn: Connection, plan: ClosurePlan, row: RowMapping, limit: int) -> bool:
    o, r = obligations.c, retirements.c
    current = (o.namespace == plan.namespace, o.sha256 == row["sha256"], o.incarnation == row["incarnation"], o.settled_by.is_(None))
    page = conn.execute(select(o.publication_id, o.retirement_id).where(*current).order_by(o.publication_id).limit(limit + 1)).all()
    for item in page[:limit]:
        assigned = exists().where(
            r.retirement_id == item.retirement_id,
            r.namespace == plan.namespace,
            r.sha256 == row["sha256"],
            r.incarnation == row["incarnation"],
            r.state == PayloadDueState.DUE,
            or_(r.work_id.is_(None), r.work_id == plan.work_id),
        )
        changed = conn.execute(
            obligations.update()
            .where(
                *current,
                o.publication_id == item.publication_id,
                o.retirement_id == item.retirement_id,
                assigned,
            )
            .values(settled_by=plan.work_id),
        )
        _require_disposition(changed.rowcount)
    return len(page) <= limit


def _settle_receipts(conn: Connection, plan: ClosurePlan, row: RowMapping, limit: int) -> bool:
    r = retirements.c
    current = (
        r.namespace == plan.namespace,
        r.sha256 == row["sha256"],
        r.incarnation == row["incarnation"],
        r.state == PayloadDueState.DUE,
    )
    page = conn.execute(select(r.retirement_id, r.revision, r.work_id).where(*current).order_by(r.retirement_id).limit(limit + 1)).all()
    for item in page[:limit]:
        exact = (*current, r.retirement_id == item.retirement_id)
        revision = item.revision
        if item.work_id is None:
            assigned = conn.execute(
                retirements.update()
                .where(*exact, r.work_id.is_(None), r.revision == revision)
                .values(work_id=plan.work_id, revision=revision + 1),
            )
            _require_disposition(assigned.rowcount)
            revision += 1
        done = conn.execute(
            retirements.update()
            .where(*exact, r.work_id == plan.work_id, r.revision == revision)
            .values(state=PayloadDueState.DONE, revision=revision + 1),
        )
        _require_disposition(done.rowcount)
    return len(page) <= limit


def finish_closure_on(conn: Connection, binding: PayloadBinding, plan: ClosurePlan, *, limit: int = 100) -> ClosurePlan:
    """Dispose one old member in bounded pages after the last effect settles.

    Never read a current digest to decide the fate of an old incarnation. A
    supplied writer may already have revived it while its sibling was pending.
    """
    _page(limit)
    _locked(conn, binding, plan)
    if plan.state is not PayloadWorkState.ADMITTED or _member_page(conn, plan, PayloadMemberState.RESERVED, 1):
        raise PayloadClosureError("Closure still awaits admitted terminal receipts")
    page = _transition_page(conn, plan, PayloadMemberState.SETTLED, PayloadMemberState.DISPOSED, 2)
    updated = plan
    try:
        with conn.begin_nested():
            if not page:
                raise _SettlementMismatch("closure_settlement_coverage")
            row = page[0]
            _terminal(conn, plan, row["sha256"], row["incarnation"])
            if (
                _settle_edges(conn, plan, row, limit)
                and _settle_obligations(conn, plan, row, limit)
                and _settle_receipts(conn, plan, row, limit)
            ):
                _move(conn, row, PayloadMemberState.DISPOSED)
                if len(page) == 1:
                    updated = replace(plan, state=PayloadWorkState.COMPLETE)
            return _save(conn, plan, updated)
    except _SettlementMismatch as exc:
        with conn.begin_nested():
            _discrepancy(conn, binding, plan, str(exc), page[0] if page else None)
            return _save(conn, plan, plan)
