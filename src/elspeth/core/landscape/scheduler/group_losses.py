"""Group-loss ledger (spec §6.2): the unified replacement for the retired
``coalesce_branch_losses`` table.

The append-only ``group_losses`` table: in-transaction recording (riding the
caller's disposition transaction), the intake/takeover reads, the fenced
replay-cursor adoption mark, and the adoption-context frame guard. Migrated
1:1 from ``branch_losses.py`` (archived issue elspeth-ef9c36d767) onto the
group-scoped natural key (run_id, closer_name, group_id, member_key).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn

from sqlalchemy import String, and_, bindparam, case, false, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Row, RowMapping
from sqlalchemy.sql import ColumnElement, FromClause, Select
from sqlalchemy.sql.selectable import Exists

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.group_binding_view import GroupBindingView
from elspeth.contracts.scheduler import GroupLossSpec, TokenWorkStatus
from elspeth.core.ids import generate_id
from elspeth.core.index_use import rows_in
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.database import Tier1Engine, _maybe_serialize_shared_connection
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.lineage_frames import require_member_key
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import group_losses_table, group_records_table, token_lineage_frames_table, token_work_items_table

logger = logging.getLogger(__name__)

# The reason column is a bounded category token ("quarantined",
# "error_routed", "max_retries_exceeded", ...). Derive the bound from the
# schema so the two cannot drift.
_reason_column_type = group_losses_table.c.reason.type
if not isinstance(_reason_column_type, String) or _reason_column_type.length is None:
    raise TypeError("group_losses.reason must be a bounded String column")
_REASON_MAX_LENGTH: int = _reason_column_type.length


@dataclass(frozen=True)
class GroupLoss:
    """One ``group_losses`` row (spec §6.2 durable hand-off ledger)."""

    loss_id: str
    run_id: str
    closer_name: str
    group_id: str
    member_key: str
    token_id: str
    reason: str
    recorded_by: str
    recorded_at: datetime
    adopted_epoch: int | None


def group_loss_has_frame(losses: FromClause = group_losses_table, *, kind: FrameKind | Mapping[str, FrameKind]) -> Exists:
    """Match a loss to the frame carried by the token it actually names."""
    frames = token_lineage_frames_table
    # Only the token and run may drive the lookup. The group index spans
    # every descendant carrying the member's frame, not just this token.
    member_kind = case(
        (and_(frames.c.group_id == losses.c.group_id, frames.c.member_key == losses.c.member_key), frames.c.kind),
    )
    query = select(1).where(frames.c.token_id == losses.c.token_id, frames.c.run_id == losses.c.run_id)
    if isinstance(kind, FrameKind):
        query = query.where(member_kind == kind.value)
    elif kind:
        kind_by_closer = case({name: frame_kind.value for name, frame_kind in kind.items()}, value=losses.c.closer_name)
        query = query.where(member_kind == kind_by_closer)
    else:
        query = query.where(false())
    return query.correlate(losses).exists()


def is_own_group_frame(member: FromClause) -> ColumnElement[bool]:
    """Only proven collector release frames may follow this frame on the same token."""
    deeper = token_lineage_frames_table.alias("deeper_frame")
    record = group_records_table.alias("suffix_record")
    # A bounded scalar probe keeps the suffix lookup local to this carrier
    # even before PostgreSQL has statistics on the newly populated frames.
    unclosed = (
        select(1)
        .select_from(deeper.outerjoin(record, and_(record.c.run_id == deeper.c.run_id, record.c.group_id == deeper.c.group_id)))
        .where(
            deeper.c.token_id == member.c.token_id,
            deeper.c.run_id == member.c.run_id,
            deeper.c.depth > member.c.depth,
            or_(deeper.c.kind != FrameKind.EXPAND.value, record.c.kind != FrameKind.EXPAND.value, record.c.closes_group_id.is_(None)),
        )
        .correlate(member)
        .limit(1)
        .scalar_subquery()
    )
    return unclosed.is_(None)


def group_member_candidates(
    *, run_id: str, kind: FrameKind, group_id: str | ColumnElement[str], member_key: str | ColumnElement[str]
) -> Select[tuple[str]]:
    """Tokens at this member, allowing only collector release provenance below it.

    A further fork or real expansion still owns its descendants. A missing
    group record cannot certify a release. The caller must resolve ancestry
    if a closer minted a successor to a previous carrier.
    """
    member = token_lineage_frames_table.alias("member_frame")
    return (
        select(member.c.token_id)
        .where(
            member.c.run_id == run_id,
            member.c.kind == kind.value,
            member.c.group_id == group_id,
            member.c.member_key == member_key,
            is_own_group_frame(member),
        )
        .correlate_except(member)
    )


def group_member_witness_query(*, run_id: str, group_id: str | ColumnElement[str]) -> Select[Any]:
    """Select one minted member token as an independent lineage witness for escalation."""
    frames = token_lineage_frames_table
    return (
        select(frames.c.token_id)
        .where(frames.c.run_id == run_id, frames.c.group_id == group_id)
        .order_by(frames.c.member_key, frames.c.token_id)
        .limit(1)
    )


def group_member_loss_scope(*, run_id: str, closer_name: str, group_id: str) -> ColumnElement[bool]:
    """Scope a loss read to one bound group, including adopted losses."""
    return and_(
        group_losses_table.c.run_id == run_id,
        group_losses_table.c.closer_name == closer_name,
        group_losses_table.c.group_id == group_id,
    )


def group_member_loss_query(*, run_id: str, closer_name: str, group_id: str, kind: FrameKind) -> Select[Any]:
    """Read all member losses of a group with their lineage witness in one query."""
    return select(group_losses_table, group_loss_has_frame(kind=kind).label("has_frame")).where(
        group_member_loss_scope(run_id=run_id, closer_name=closer_name, group_id=group_id)
    )


def assert_group_loss_has_frame(row: RowMapping) -> None:
    if not row["has_frame"]:
        raise_unmatched_group_loss(row)


def raise_unmatched_group_loss(row: RowMapping) -> NoReturn:
    raise AuditIntegrityError(
        f"Group loss for run {row['run_id']!r}, closer {row['closer_name']!r}, group {row['group_id']!r}, "
        f"member {row['member_key']!r}: token {row['token_id']!r} carries no matching minted lineage frame."
    )


def raise_misplaced_group_loss(*, run_id: str, group_id: str, closer_name: str, owner: str | None) -> NoReturn:
    raise AuditIntegrityError(
        f"Group loss for run {run_id!r}, group {group_id!r} is recorded at closer {closer_name!r}, but the group's bound closer is {owner!r}."
    )


def require_fork_loss_closer(row: RowMapping, *, fork_branch_closers: Mapping[str, str]) -> None:
    """A fork loss names its branch, and the graph binds each branch to one closer.

    An expansion's member keys are token ids, so its closer comes from the
    durable opener instead (``CollectorExecutor.require_group_owner``).
    """
    branch = row["member_key"]
    owner = fork_branch_closers[branch] if branch in fork_branch_closers else None
    if owner != row["closer_name"]:
        raise_misplaced_group_loss(run_id=row["run_id"], group_id=row["group_id"], closer_name=row["closer_name"], owner=owner)


def validated_member_loss_reasons(rows: Iterable[Row[Any]]) -> dict[str, str]:
    reasons: dict[str, str] = {}
    for row in rows:
        assert_group_loss_has_frame(row._mapping)
        reasons[require_member_key(row.member_key, context=f"group_losses for group {row.group_id!r} (run {row.run_id!r})")] = str(
            row.reason
        )
    return reasons


def record_group_loss(
    conn: Connection,
    *,
    run_id: str,
    spec: GroupLossSpec,
    recorded_by: str,
    now: datetime,
) -> bool:
    """Append one group-loss row in the CALLER's transaction (§E.5 carried).

    Idempotent on ``(run_id, closer_name, group_id, member_key)``: a member's
    loss may be observed more than once. A
    natural-key hit with a DIFFERENT token_id is token lineage corruption
    (two distinct tokens claiming one member of one group) and raises
    Tier-1; a different reason is tolerated and logged — first durable
    record wins.

    Returns ``True`` if this call inserted the row, ``False`` if the row
    pre-existed.
    """
    return record_group_losses(conn, run_id=run_id, specs=(spec,), recorded_by=recorded_by, now=now) == 1


def _adopt_committed_losses(conn: Connection, *, run_id: str, specs: Sequence[GroupLossSpec]) -> None:
    """Record that no replay is owed for the losses whose closer this claim told. An earlier adoption stands."""
    told = [spec for spec in specs if spec.committed_with_outcome and spec.applied_in_memory_epoch is not None]
    if not told:
        return
    ledger = group_losses_table.c
    adopted = conn.execute(
        update(group_losses_table)
        .where(
            ledger.run_id == run_id,
            ledger.closer_name == bindparam("b_closer_name"),
            ledger.group_id == bindparam("b_group_id"),
            ledger.member_key == bindparam("b_member_key"),
            ledger.token_id == bindparam("b_token_id"),
        )
        .values(adopted_epoch=func.coalesce(ledger.adopted_epoch, bindparam("b_epoch", type_=ledger.adopted_epoch.type))),
        [
            {
                "b_closer_name": spec.closer_name,
                "b_group_id": spec.group_id,
                "b_member_key": spec.member_key,
                "b_token_id": spec.token_id,
                "b_epoch": spec.applied_in_memory_epoch,
            }
            for spec in told
        ],
    ).rowcount
    # uq_group_losses_natural (run, closer, group, member) lets one parameter set
    # match at most one row, so the summed count is short exactly when one is missing.
    if adopted != len(told):
        named = [(spec.closer_name, spec.group_id, spec.member_key, spec.token_id) for spec in told]
        raise AuditIntegrityError(
            f"Run {run_id!r} closes a claim whose group losses committed with an outcome, but the ledger does not hold it "
            f"for every (closer, group, member, token) of {named!r}: {adopted} of {len(told)} found."
        )


def record_group_losses(
    conn: Connection,
    *,
    run_id: str,
    specs: Sequence[GroupLossSpec],
    recorded_by: str,
    now: datetime,
) -> int:
    """Append a batch, checking natural-key conflicts before and after insertion.

    A loss that committed with its token's outcome is not written again. Only
    its adoption is, when this claim told the closer of it in memory.
    """
    _adopt_committed_losses(conn, run_id=run_id, specs=specs)
    specs = tuple(spec for spec in specs if not spec.committed_with_outcome)
    if not specs:
        return 0
    by_key: dict[tuple[str, str, str], GroupLossSpec] = {}
    for spec in specs:
        if len(spec.reason) > _REASON_MAX_LENGTH:
            raise AuditIntegrityError(
                f"Group-loss reason is {len(spec.reason)} chars but the reason column holds a category token of at most {_REASON_MAX_LENGTH}"
            )
        key = (spec.closer_name, spec.group_id, spec.member_key)
        if key in by_key:
            if by_key[key].token_id != spec.token_id:
                raise AuditIntegrityError("Two distinct tokens cannot lose the same member of one group — token lineage corruption")
        else:
            by_key[key] = spec
    values = [
        {
            "loss_id": f"loss_{generate_id()[:12]}",
            "run_id": run_id,
            "closer_name": spec.closer_name,
            "group_id": spec.group_id,
            "member_key": spec.member_key,
            "token_id": spec.token_id,
            "reason": spec.reason,
            "recorded_by": recorded_by,
            "recorded_at": now,
            "adopted_epoch": spec.applied_in_memory_epoch,
        }
        for spec in by_key.values()
    ]
    if conn.dialect.name == "sqlite":
        inserted = (
            conn.execute(
                sqlite_insert(group_losses_table)
                .on_conflict_do_nothing(index_elements=["run_id", "closer_name", "group_id", "member_key"])
                .returning(group_losses_table.c.loss_id),
                values,
            )
            .scalars()
            .all()
        )
    elif conn.dialect.name == "postgresql":
        inserted = (
            conn.execute(
                postgresql_insert(group_losses_table)
                .on_conflict_do_nothing(index_elements=["run_id", "closer_name", "group_id", "member_key"])
                .returning(group_losses_table.c.loss_id),
                values,
            )
            .scalars()
            .all()
        )
    else:
        raise NotImplementedError(f"group-loss recording unsupported database dialect {conn.dialect.name!r}")
    expected_ids = {value["loss_id"] for value in values}
    if not set(inserted).issubset(expected_ids) or len(inserted) != len(set(inserted)):
        raise AuditIntegrityError("Group-loss insert returned unexpected loss_id")
    # One batch may name any number of members (a whole expansion's lost
    # children), so the read-back runs in chunks of the shared bind budget,
    # three binds per natural key, on this one connection.
    existing_rows = [
        row
        for chunk in bind_budget_chunks(tuple(by_key), binds_per_item=3)
        for row in conn.execute(
            select(group_losses_table).where(
                group_losses_table.c.run_id == run_id,
                rows_in((group_losses_table.c.closer_name, group_losses_table.c.group_id, group_losses_table.c.member_key), chunk),
            )
        )
        .mappings()
        .all()
    ]
    existing_by_key = {(row["closer_name"], row["group_id"], row["member_key"]): row for row in existing_rows}
    if len(existing_by_key) != len(by_key):
        raise AuditIntegrityError("Group-loss batch insertion left a missing natural key")
    for spec in specs:
        existing = existing_by_key[(spec.closer_name, spec.group_id, spec.member_key)]
        if existing["token_id"] != spec.token_id:
            raise AuditIntegrityError(
                f"Group-loss record for run_id={run_id!r} closer_name={spec.closer_name!r} "
                f"group_id={spec.group_id!r} member_key={spec.member_key!r} already exists with "
                f"token_id={existing['token_id']!r}, but this call claims token_id={spec.token_id!r}; "
                "two distinct tokens cannot lose the same member of one group — token lineage corruption."
            )
        if existing["reason"] != spec.reason:
            logger.warning(
                "group-loss re-record for run %r closer %r group %r member %r tolerated a reason change (durable %r, offered %r); the first durable record wins",
                run_id,
                spec.closer_name,
                spec.group_id,
                spec.member_key,
                existing["reason"],
                spec.reason,
            )
    return len(inserted)


def authenticate_adoption_loss(
    conn: Connection,
    *,
    run_id: str,
    spec: GroupLossSpec,
    frame_kind: FrameKind,
    declared_roster: tuple[str, ...] | None,
) -> None:
    """Adoption-context frame guard (spec §6.2): no claimed token exists, so the
    spec authenticates against the durable roster authority instead —
    declared branches (FORK) or a token_lineage_frames row at the group
    (EXPAND). Same self-authentication property, different witness."""
    if frame_kind is FrameKind.FORK:
        if declared_roster is None:
            raise AuditIntegrityError(
                f"FORK adoption-context loss for group {spec.group_id!r} supplied no declared roster; "
                "the fork's declared branch list is the roster authority."
            )
        if spec.member_key in declared_roster:
            return
    else:
        witnessed = conn.execute(
            select(token_lineage_frames_table.c.token_id)
            .where(token_lineage_frames_table.c.run_id == run_id)
            .where(token_lineage_frames_table.c.group_id == spec.group_id)
            .where(token_lineage_frames_table.c.member_key == spec.member_key)
            .limit(1)
        ).scalar_one_or_none()
        if witnessed is not None:
            return
    raise AuditIntegrityError(
        f"Adoption-context group loss for closer {spec.closer_name!r} group {spec.group_id!r} "
        f"member {spec.member_key!r} has no durable roster authority witness "
        f"({frame_kind.name}); losses are staged only for members the group actually minted."
    )


def _loss_from_mapping(row: RowMapping) -> GroupLoss:
    recorded_at = row["recorded_at"]
    if type(recorded_at) is datetime and recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(tzinfo=UTC)
    return GroupLoss(
        loss_id=row["loss_id"],
        run_id=row["run_id"],
        closer_name=row["closer_name"],
        group_id=row["group_id"],
        member_key=row["member_key"],
        token_id=row["token_id"],
        reason=row["reason"],
        recorded_by=row["recorded_by"],
        recorded_at=recorded_at,
        adopted_epoch=row["adopted_epoch"],
    )


def _load_losses(rows: Sequence[RowMapping], *, verify_lineage: bool, bindings: GroupBindingView | None = None) -> list[GroupLoss]:
    if verify_lineage:
        for row in rows:
            assert_group_loss_has_frame(row)
            if bindings is not None and bindings.closer_frame_kinds[row["closer_name"]] is FrameKind.FORK:
                require_fork_loss_closer(row, fork_branch_closers=bindings.fork_branch_closers)
    return [_loss_from_mapping(row) for row in rows]


class GroupLossRepository:
    """Read/adopt surface over the append-only group-loss ledger."""

    def __init__(self, engine: Tier1Engine) -> None:
        self._engine = engine

    def has_pending_coalesce_sibling(self, loss: GroupLoss, *, node_id: str) -> bool:
        """Whether another member is already scheduled at this closer or parked awaiting intake."""
        work = token_work_items_table.c
        frame = token_lineage_frames_table.c
        # Read the group's frames before probing work by token so SQLite
        # can stop at the first pending sibling without scanning the journal.
        pending = (
            select(1)
            .select_from(token_lineage_frames_table)
            .where(
                frame.run_id == loss.run_id,
                frame.group_id == loss.group_id,
                frame.member_key != loss.member_key,
                select(work.work_item_id)
                .where(
                    work.run_id == frame.run_id,
                    work.token_id == frame.token_id,
                    or_(
                        and_(
                            or_(work.node_id == node_id, work.coalesce_node_id == node_id),
                            work.status.in_((TokenWorkStatus.READY, TokenWorkStatus.LEASED)),
                            work.pending_sink_name.is_(None),
                        ),
                        and_(
                            work.barrier_key == loss.closer_name,
                            work.status == TokenWorkStatus.BLOCKED,
                            work.barrier_adopted_epoch.is_(None),
                        ),
                    ),
                )
                .correlate(token_lineage_frames_table)
                .exists(),
            )
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            return conn.execute(select(pending.exists())).scalar_one()

    def list_unadopted_group_losses(
        self, *, run_id: str, verify_lineage: bool = False, bindings: GroupBindingView | None = None
    ) -> list[GroupLoss]:
        """Group-loss rows not yet replayed into leader memory (§E.5 intake read).

        The leader replays these through ``notify_branch_lost`` BEFORE each
        drain iteration's trigger evaluation, then marks them via
        :meth:`adopt_group_losses` (journal-first: mark durably FIRST, then
        replay — a crash between mark and replay loses nothing because
        takeover restore derives from the FULL table). Read-only; no event
        is recorded.
        """
        if verify_lineage:
            return self.list_group_losses(run_id=run_id, verify_lineage=True, bindings=bindings, unadopted_only=True)
        with self._engine.connect() as conn:
            rows = (
                conn.execute(
                    select(group_losses_table)
                    .where(group_losses_table.c.run_id == run_id)
                    .where(group_losses_table.c.adopted_epoch.is_(None))
                    .order_by(group_losses_table.c.recorded_at, group_losses_table.c.loss_id)
                )
                .mappings()
                .all()
            )
        return [_loss_from_mapping(row) for row in rows]

    def list_group_losses(
        self,
        *,
        run_id: str,
        closer_names: frozenset[str] | None = None,
        group_id: str | None = None,
        verify_lineage: bool = False,
        frame_kind: FrameKind | Mapping[str, FrameKind] | None = None,
        bindings: GroupBindingView | None = None,
        unadopted_only: bool = False,
    ) -> list[GroupLoss]:
        """ALL group-loss rows, adopted or not (§E.4 takeover restore read).

        The new leader rebuilds ``lost_branches`` for still-pending closer
        groups from the full table (the D3 checkpoint scalar is retained as a
        cross-check only) and seeds executor memory directly; unadopted rows
        are then re-marked under its own epoch. Append-only ledger: rows are
        never deleted or consumed destructively. ``closer_names`` scopes a
        mixed-topology restore so unrelated row-union history is not
        materialized; ``group_id`` narrows the read to one group, so a
        per-group settlement check does not scan the closer's whole ledger.
        Read-only; no event.

        A checked read takes the frame kind of the closers it names, or the
        run's ``bindings``. The bindings also prove that each fork loss is
        filed under the closer its branch is bound to.
        """
        if closer_names == frozenset():
            return []
        lineage_columns: tuple[ColumnElement[bool], ...] = ()
        if verify_lineage:
            kind = bindings.closer_frame_kinds if bindings is not None else frame_kind
            if kind is None:
                raise ValueError("Checked group loss reads require a frame kind for each closer.")
            lineage_columns = (group_loss_has_frame(kind=kind).label("has_frame"),)
        query = select(group_losses_table, *lineage_columns).where(group_losses_table.c.run_id == run_id)
        if closer_names is not None:
            query = query.where(group_losses_table.c.closer_name.in_(closer_names))
        if group_id is not None:
            query = query.where(group_losses_table.c.group_id == group_id)
        if unadopted_only:
            query = query.where(group_losses_table.c.adopted_epoch.is_(None))
        query = query.order_by(group_losses_table.c.recorded_at, group_losses_table.c.loss_id)
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return _load_losses(rows, verify_lineage=verify_lineage, bindings=bindings)

    def adopt_group_losses(
        self,
        *,
        loss_ids: Sequence[str],
        coordination_token: CoordinationToken,
    ) -> int:
        """Fenced replay-cursor mark: ``adopted_epoch NULL → epoch`` (§E.5).

        Same CAS-marker pattern as row adoption; ``coordination_token`` is
        REQUIRED (new-verb doctrine). Returns the number of rows marked —
        fewer than ``len(loss_ids)`` is FINE (already-adopted rows are the
        idempotent skip; in-memory replay dedup is structural because
        ``notify_branch_lost`` is keyed-dict assignment). A stale leader gets
        :class:`RunLeadershipLostError` before any mark.
        """
        if not loss_ids:
            return 0
        with fenced_leader_transaction(
            self._engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="adopt_group_losses",
        ) as conn:
            # A resume adopts every recorded loss of the run, so the mark is one
            # executemany of a fixed-size statement (core/landscape/bind_budget.py);
            # both dialects report the summed rowcount.
            result = conn.execute(
                update(group_losses_table)
                .where(group_losses_table.c.run_id == coordination_token.run_id)
                .where(group_losses_table.c.loss_id == bindparam("b_loss_id"))
                .where(group_losses_table.c.adopted_epoch.is_(None))
                .values(adopted_epoch=coordination_token.leader_epoch),
                [{"b_loss_id": loss_id} for loss_id in loss_ids],
            )
            marked = result.rowcount
        return 0 if marked is None else int(marked)

    def stage_escalation_loss(
        self,
        *,
        spec: GroupLossSpec,
        frame_kind: FrameKind,
        declared_roster: tuple[str, ...] | None,
        recorded_by: str,
        coordination_token: CoordinationToken,
    ) -> bool:
        """Escalation staging (spec §6.3, Task 8): authenticate the spec
        against the durable roster authority, then append the loss row —
        inside ONE fenced leader transaction, the same fencing
        ``adopt_group_losses`` uses. There is no claimed token at intake
        time (this runs out-of-claim, from the barrier-intake pass), so the
        adoption-context guard (``authenticate_adoption_loss``) substitutes
        for the in-claim guard ``_stage_group_loss`` uses. Returns whatever
        ``record_group_loss`` returns: ``True`` if this call inserted the
        row, ``False`` if an identical row already existed (idempotent
        re-derivation at takeover, spec §6.3 item 3).
        """
        with fenced_leader_transaction(
            self._engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="stage_escalation_loss",
        ) as conn:
            authenticate_adoption_loss(
                conn, run_id=coordination_token.run_id, spec=spec, frame_kind=frame_kind, declared_roster=declared_roster
            )
            # The loss is recorded at Landscape database time (ADR-047), the
            # same clock the fence that admitted this transaction used.
            return record_group_loss(
                conn, run_id=coordination_token.run_id, spec=spec, recorded_by=recorded_by, now=read_landscape_transaction_time(conn)
            )
