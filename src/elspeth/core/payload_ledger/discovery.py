"""Bounded purge nominations and interrupted work. A nomination conveys no authority."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import Connection, text

from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError, _validate_id
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import cleanup, semantics
from elspeth.core.payload_ledger.closure import (
    ClosurePlan,
    ClosureSeed,
    DueCursor,
    WorkCursor,
    due_page_on,
    due_share_page_on,
    pending_closures_on,
)
from elspeth.core.payload_ledger.retirement import RetirementCandidate, RetirementCursor, retirement_page_on


@dataclass(frozen=True, slots=True)
class PurgeCursor:
    """Independent seek positions, plus the last sibling visited in unfinished work."""

    retirement: RetirementCursor | None = None
    run: DueCursor | None = None
    share: DueCursor | None = None
    recovery: WorkCursor | None = None
    work_id: str | None = None
    after_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.retirement is not None and type(self.retirement) is not RetirementCursor:
            raise PayloadLedgerError("Invalid retirement continuation")
        for due in (self.run, self.share):
            if due is not None:
                if type(due) is not DueCursor or type(due.retired_at) is not datetime or due.retired_at.tzinfo is not UTC:
                    raise PayloadLedgerError("Invalid DUE continuation")
                _validate_id(due.retirement_id, 64)
        if self.recovery is not None:
            work = self.recovery
            if type(work) is not WorkCursor or type(work.created_at) is not datetime or work.created_at.tzinfo is not UTC:
                raise PayloadLedgerError("Invalid recovery continuation")
            _validate_id(work.work_id, 64)
        if self.work_id is not None or self.after_sha256 is not None:
            if self.work_id is None or type(self.after_sha256) is not str or not is_lower_sha256_hex(self.after_sha256):
                raise PayloadLedgerError("Expected an exact work and member continuation")
            _validate_id(self.work_id, 64)


@dataclass(frozen=True, slots=True)
class PurgePage:
    due_run: tuple[ClosureSeed, ...]
    due_share: tuple[ClosureSeed, ...]
    recovery: tuple[ClosurePlan, ...]
    next_cursor: PurgeCursor
    has_more: bool


@dataclass(frozen=True, slots=True)
class PurgeProjection(PurgePage):
    """Eligibility and pending work in one snapshot, with no promise of physical effects."""

    retirements: tuple[RetirementCandidate, ...]
    expired_staging: bool
    invalidated_attempts: bool
    expired_source_pins: int


def _page[T, C](
    after: C | None, limit: int, fetch: Callable[[C | None, int], tuple[T, ...]], position: Callable[[T], C]
) -> tuple[tuple[T, ...], C | None, bool]:
    """Use a one-row lookahead only on a full page, even at the query cap."""
    rows = fetch(after, limit)
    if not rows:
        return (), after, False
    last = position(rows[-1])
    return rows, last, len(rows) == limit and bool(fetch(last, 1))


def discover_on(conn: Connection, binding: PayloadBinding, *, cutoff: datetime, cursor: PurgeCursor, limit: int) -> PurgePage:
    """Nominate after retirement, preserving each interrupted plan's original cutoff."""
    return _discover_on(conn, binding, cutoff=cutoff, cursor=cursor, limit=limit, snapshot=False)


def _discover_on(
    conn: Connection, binding: PayloadBinding, *, cutoff: datetime, cursor: PurgeCursor, limit: int, snapshot: bool
) -> PurgePage:
    if type(cursor) is not PurgeCursor:
        raise PayloadLedgerError("Expected a purge continuation")
    run, run_after, more_run = _page(
        cursor.run,
        limit,
        lambda after, n: due_page_on(conn, binding, cutoff=cutoff, after=after, limit=n, snapshot=snapshot),
        lambda seed: seed.cursor,
    )
    share, share_after, more_share = _page(
        cursor.share,
        limit,
        lambda after, n: due_share_page_on(conn, binding, cutoff=cutoff, after=after, limit=n, snapshot=snapshot),
        lambda seed: seed.cursor,
    )
    recovery, work_after, more_work = _page(
        cursor.recovery,
        limit,
        lambda after, n: pending_closures_on(conn, binding, after=after, limit=n, snapshot=snapshot),
        lambda plan: plan.cursor,
    )
    return PurgePage(
        run,
        share,
        recovery,
        replace(cursor, run=run_after, share=share_after, recovery=work_after),
        more_run or more_share or more_work,
    )


def dry_run_on(conn: Connection, binding: PayloadBinding, *, cutoff: datetime, cursor: PurgeCursor, limit: int) -> PurgeProjection:
    """Project one bounded page in the caller's already checked snapshot.

    A multi-page preview checks semantic coverage once before its first page.
    The read-only queries recheck the exact registration on every page.
    """
    page = _discover_on(conn, binding, cutoff=cutoff, cursor=cursor, limit=limit, snapshot=True)
    retirements, after_retirement, more = _page(
        cursor.retirement,
        limit,
        lambda after, n: retirement_page_on(conn, binding, cutoff=cutoff, after=after, limit=n, snapshot=True),
        lambda candidate: candidate.cursor,
    )
    return PurgeProjection(
        page.due_run,
        page.due_share,
        page.recovery,
        replace(page.next_cursor, retirement=after_retirement),
        more or page.has_more,
        retirements,
        cleanup.staging_due_on(conn, binding),
        cleanup.invalidations_due_on(conn, binding),
        cleanup.source_pins_due_on(conn, binding),
    )


def preview_purge(db: LandscapeDB, binding: PayloadBinding, *, cutoff: datetime, cursor: PurgeCursor, limit: int) -> PurgeProjection:
    """Perform one read-only preview invocation without resolving a path or touching payloads."""
    with db.read_only_connection() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        semantics.require_complete_on(conn, binding)
        return dry_run_on(conn, binding, cutoff=cutoff, cursor=cursor, limit=limit)
