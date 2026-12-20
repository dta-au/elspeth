"""Bounded, private reconciliation for an explicitly qualified payload root.

Directory entries are only hints. A process restart begins a fresh listing.
The canonical executor recovers committed work independently, even on an
empty page. Temporary names use retained attempt identities, never a digest
reservation or the age of a file.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from threading import Event
from time import monotonic
from typing import Self
from uuid import uuid4

from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, effects, executor
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discovery import PurgeCursor
from elspeth.core.payload_ledger.liveness import LockMode


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconciliationProgress:
    """One bounded step. Preserved names include live and unattributed temps."""

    ledger: executor.PurgeProgress
    preserved: tuple[effects.UnattributedName, ...]
    temps: tuple[tuple[effects.TempCleanup, effects.TempResult], ...]
    more: bool
    stopped: bool
    contention: bool


def _attribution(scope: ArbitrationScope, entry: effects.UnattributedName) -> effects.TempCleanup | None:
    match = re.fullmatch(r"\.([0-9a-f]{64})\.([0-9a-f]{32})\.tmp", entry.name)
    if match is None or entry.shard != match[1][:2]:
        return None
    key, temp_id = match.groups()
    a, t = acquisitions.c, attempts.c
    with scope.transaction() as conn:
        row = conn.execute(
            select(a.attempt_id, a.incarnation, t.disposition_id)
            .join_from(acquisitions, attempts)
            .where(
                a.namespace == scope.binding.namespace,
                a.temp_id == temp_id,
                a.supplied.is_(True),
                a.sha256 == key,
                t.disposition_id.is_not(None),
            )
        ).one_or_none()
    if row is None:
        return None
    # cleanup_temp independently verifies the complete committed disposition.
    return effects.TempCleanup(
        namespace=scope.binding.namespace,
        attempt_id=row.attempt_id,
        sha256=key,
        incarnation=row.incarnation,
        temp_id=temp_id,
        disposition_id=row.disposition_id,
    )


class ReconciliationScan:
    """Use as a context manager. Each step retains at most one page of hints.

    The directory iterator may stay open between steps. No arbitration scope,
    database transaction or dispatch authority survives the return. Inspect
    the ledger result before continuing, as pending work can need a separate
    disposition and 'more' does not imply that progress is possible.
    """

    def __init__(
        self,
        db: LandscapeDB,
        binding: PayloadBinding,
        *,
        cutoff: datetime,
        actor_id: str,
        policy: executor.PurgePolicy,
        qualification: executor.PurgeQualification | None,
        stop: Event | None = None,
    ) -> None:
        require_no_active_transaction(db.engine)
        if type(qualification) is not executor.PurgeQualification:
            raise PayloadBindingError("Missing explicit reconciliation qualification")
        qualification.require_target(db, binding)
        if type(policy) is not executor.PurgePolicy or (stop is not None and not isinstance(stop, Event)):
            raise PayloadLedgerError("Expected a bounded reconciliation policy and cooperative stop event")
        self._db = db
        self._binding = binding
        self._qualification = qualification
        self._policy = policy
        self._actor_id = actor_id
        self._cutoff = cutoff
        self._stop = stop
        self._cursor = PurgeCursor()
        self._listing = effects.nominate(binding)
        self._exhausted = False
        self._closed = False
        self._canonical: tuple[str, ...] = ()
        self._other: deque[effects.UnattributedName] = deque()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._closed = True
        self._listing.close()

    def _read_page(self) -> None:
        page = tuple(islice(self._listing, self._policy.page_size))
        self._exhausted = len(page) < self._policy.page_size
        self._canonical = tuple(sorted({entry.sha256 for entry in page if isinstance(entry, effects.CanonicalNomination)}))
        self._other.extend(entry for entry in page if isinstance(entry, effects.UnattributedName))

    def _temps(
        self,
        preserved: list[effects.UnattributedName],
        results: list[tuple[effects.TempCleanup, effects.TempResult]],
    ) -> None:
        with arbitration.arbitrate(
            self._db,
            self._binding,
            LockMode.EXCLUSIVE,
            limits=self._policy.arbitration,
            deadline=monotonic() + self._policy.batch_seconds,
            owner_id=uuid4().hex,
        ) as scope:
            local = self._qualification.qualify(scope)
            for _ in range(min(scope.batch_limit, len(self._other))):
                if self._stop is not None and self._stop.is_set():
                    raise effects.EffectStopped("Payload reconciliation stopped")
                entry = self._other[0]
                expected = _attribution(scope, entry)
                if expected is None:
                    preserved.append(entry)
                else:
                    results.append((expected, effects.cleanup_temp(scope, expected, local=local, stop=self._stop)))
                self._other.popleft()

    def step(self) -> ReconciliationProgress:
        """Run a single canonical batch and at most one bounded temp window."""
        require_no_active_transaction(self._db.engine)
        if self._closed:
            raise PayloadLedgerError("Reconciliation scan is closed")
        if not self._exhausted and not self._canonical and not self._other and (self._stop is None or not self._stop.is_set()):
            self._read_page()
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
        preserved: list[effects.UnattributedName] = []
        results: list[tuple[effects.TempCleanup, effects.TempResult]] = []
        stopped, contention = ledger.stopped, ledger.contention
        if self._other and not stopped and not contention and ledger.close in (executor.CloseState.NO_EPOCH, executor.CloseState.CLOSED):
            try:
                self._temps(preserved, results)
            except (effects.EffectStopped, PayloadDeadlineError):
                stopped = True
            except PayloadContentionError:
                contention = True
        return ReconciliationProgress(
            ledger=ledger,
            preserved=tuple(preserved),
            temps=tuple(results),
            more=ledger.more or not self._exhausted or bool(self._canonical or self._other),
            stopped=stopped,
            contention=contention,
        )
