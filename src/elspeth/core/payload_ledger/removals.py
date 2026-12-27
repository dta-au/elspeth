"""The wait of a run that stores content which retention is removing.

`purge` and `reconcile-payloads` work in processes of their own, and only
they can finish a removal they have begun. A run that needs the same content
therefore waits, for as long as something shows that the removal goes on:
its records change, its process lives, or its removal window is held. When
nothing has shown that for a whole period, nobody is working on it, and an
operator must run the command again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from random import uniform
from time import monotonic, sleep
from typing import TYPE_CHECKING

from sqlalchemy import Connection, select
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.payload_identity import (
    PAYLOAD_REMOVAL_STOPPED,
    PAYLOAD_REMOVAL_UNRESOLVED,
    PayloadAttemptError,
    PayloadBinding,
)
from elspeth.contracts.payload_policy import OperationDeadline
from elspeth.core.landscape.held_locks import HeldLockWait
from elspeth.core.landscape.schema import FROZEN_MEMBER_STATES, PayloadDigestState, PayloadPermitState, PayloadWorkKind
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import arbitration, inline, liveness
from elspeth.core.payload_ledger.effects import local_executor_lives
from elspeth.core.payload_ledger.liveness import AdvisoryFallback, LockMode

if TYPE_CHECKING:
    from elspeth.core.payload_ledger.store import LedgerStore

logger = logging.getLogger(__name__)

# These waits are counted with a claim's other waits.
_WAIT_LABELS = {"phase": "claim", "reason": "removal"}
_COMMANDS = {
    PayloadWorkKind.PURGE: "elspeth --managed purge",
    PayloadWorkKind.RECONCILE: "elspeth --managed reconcile-payloads --delete",
}


@dataclass(frozen=True, slots=True)
class _Removal:
    """What one read of the ledger shows of the removals that stand on some digests."""

    # Any change of these records is progress.
    records: frozenset[tuple[object, ...]]
    executors: frozenset[str]
    kinds: frozenset[PayloadWorkKind]
    # A removal was requested and its result is not recorded.
    requested: bool
    # Another command has begun to remove after the one that holds these digests, so a held window is not that one's.
    passed: bool


def _removal_on(conn: Connection, binding: PayloadBinding, keys: tuple[str, ...]) -> _Removal | None:
    d, e, p, m, w = digests.c, epochs.c, permits.c, members.c, work.c
    later = epochs.alias("later")
    passed = select(later.c.epoch_id).where(later.c.namespace == e.namespace, later.c.opened_at > e.opened_at).exists().label("passed")
    deleting = conn.execute(
        select(d.sha256, d.incarnation, d.purge_epoch, e.executor_id, passed)
        .join(epochs, (e.namespace == d.namespace) & (e.epoch_id == d.purge_epoch))
        .where(d.namespace == binding.namespace, d.sha256.in_(keys), d.state == PayloadDigestState.DELETING)
    ).all()
    requested = conn.execute(
        select(p.issuance_id, p.executor_id, passed)
        .join(epochs, (e.namespace == p.namespace) & (e.epoch_id == p.epoch_id))
        .where(p.namespace == binding.namespace, p.sha256.in_(keys), p.state == PayloadPermitState.ISSUING)
    ).all()
    frozen = conn.execute(
        select(m.work_id, m.sha256, m.state, w.kind, w.state.label("work_state"), w.revision, w.topology_revision, w.verified_count)
        .join(work, (w.namespace == m.namespace) & (w.work_id == m.work_id))
        .where(m.namespace == binding.namespace, m.sha256.in_(keys), m.state.in_(FROZEN_MEMBER_STATES))
    ).all()
    if not (deleting or requested or frozen):
        return None
    return _Removal(
        records=frozenset(
            [("digest", row.sha256, row.incarnation, row.purge_epoch) for row in deleting]
            + [("request", row.issuance_id) for row in requested]
            + [("member", *row) for row in frozen]
        ),
        executors=frozenset([row.executor_id for row in deleting] + [row.executor_id for row in requested]),
        kinds=frozenset(PayloadWorkKind(row.kind) for row in frozen),
        requested=bool(requested),
        passed=any(row.passed for row in [*deleting, *requested]),
    )


def _authority_ended(store: LedgerStore) -> bool:
    """Whether the executing RUN's worker lost its place. A start that is still being prepared has no other worker to lose it to."""
    if not store.authority.active_run or store.prepared_permit is not None:
        return False
    return not inline.current_outside(store)


def _look(store: LedgerStore, keys: tuple[str, ...], deadline: float) -> _Removal | None:
    """Read the removals. A long wait meets short database outages, so a read that failed on one is repeated until the deadline."""
    with arbitration.PhaseWaits(store.db, deadline, "claim") as waits:
        while True:
            try:
                # Whoever lost the authority has nothing to wait for. The next acquisition names the refusal.
                if _authority_ended(store):
                    return None
                with store.db.read_only_connection() as conn:
                    return _removal_on(conn, store.binding, keys)
            except DBAPIError as exc:
                waits.absorb(exc)


def _window_held(binding: PayloadBinding) -> bool:
    """Whether a removal holds the payload folder's advisory lock now. The kernel frees it when its process ends."""
    with liveness.liveness_lock(binding, LockMode.SHARED, budget_seconds=0) as report:
        return report.fallback is AdvisoryFallback.TIMEOUT


def _goes_on(binding: PayloadBinding, removal: _Removal) -> bool:
    return any(map(local_executor_lives, removal.executors)) or (not removal.passed and _window_held(binding))


def _stopped(removal: _Removal) -> PayloadAttemptError:
    commands = " or ".join(f"`{command}`" for kind, command in _COMMANDS.items() if kind in removal.kinds or not removal.kinds)
    text = PAYLOAD_REMOVAL_UNRESOLVED if removal.requested else PAYLOAD_REMOVAL_STOPPED
    return PayloadAttemptError(text.format(command=commands))


def wait_for_removal(store: LedgerStore, keys: tuple[str, ...], *, period: float) -> None:
    """Return when no removal stands on these digests, or when this store lost the authority to use them.

    Raises after a whole ``period`` in which nothing showed that the removal goes on.
    """
    delay = 0.05
    seen: _Removal | None = None
    sign = monotonic()
    with HeldLockWait(store.db.engine, "the removal of content that this run stores") as wait:
        while True:
            # Nothing is held here, so a stop request ends the wait as it ends one for a lock.
            wait.may_repeat()
            found = _look(store, keys, OperationDeadline(monotonic() + period))
            if found is None:
                return
            if seen is None:
                arbitration._PHASE_WAITS.add(1, _WAIT_LABELS)
                # Once for this wait. It names no run, operation or payload.
                logger.warning(
                    "Content that this run stores is being removed by `purge` or `reconcile-payloads`. The run waits for the removal and then "
                    "stores the content again. It goes on waiting while that command works."
                )
            if (seen is not None and found.records != seen.records) or _goes_on(store.binding, found):
                sign = monotonic()
            seen = found
            remaining = sign + period - monotonic()
            if remaining <= 0:
                arbitration._PHASE_EXHAUSTED.add(1, _WAIT_LABELS)
                raise _stopped(found) from None
            sleep(min(remaining, delay * uniform(0.5, 1.0)))
            delay = min(delay * 2, 1.0)
