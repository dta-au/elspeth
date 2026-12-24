"""One private, bounded purge batch over an externally qualified authority.

Discovery nominates exact work. A qualified mount, a terminal retirement,
a closure plan and an epoch each cover different decisions. Only a joined
issuer's disposition can cross out of its original effect window. Deployment
activation, restore interlocks and D17 attestations belong outside this API.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum, auto
from functools import partial
from itertools import groupby
from threading import Event
from time import monotonic
from uuid import uuid4

from sqlalchemy import Connection, and_, func, select, text

from elspeth.contracts import errors as contract_errors
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.errors import RunLeadershipLostError, WriteLockHeldError
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import ArbitrationLimits
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.schema import (
    PayloadMemberState,
    PayloadPermitState,
    PayloadReservationState,
    PayloadWorkKind,
    PayloadWorkState,
)
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, cleanup, closure, discrepancy, effects, issuance, retirement, semantics
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discovery import PurgeCursor, discover_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, PayloadRemovalRefused, durable_transaction, require_removal_route
from elspeth.core.payload_ledger.liveness import AdvisoryFallback, LockMode
from elspeth.core.payload_ledger.supervision import LocalSupervisor


@dataclass(frozen=True, slots=True, kw_only=True)
class PurgePolicy:
    """Limits on each batch including advisory wait, and on final disposition.

    The invocation's read-only evidence check precedes the first batch.
    """

    arbitration: ArbitrationLimits
    page_size: int
    max_pages: int
    batch_seconds: float
    disposition_seconds: float
    disposition_attempts: int

    def __post_init__(self) -> None:
        if not isinstance(self.arbitration, ArbitrationLimits):
            raise PayloadLedgerError("Expected purge arbitration limits")
        for value in (self.page_size, self.max_pages, self.disposition_attempts):
            if type(value) is not int or not 1 <= value < 2**31:
                raise PayloadLedgerError("Expected a positive purge bound")
        if self.page_size > 100:
            raise PayloadLedgerError("Expected a purge page of at most 100 keys")
        for seconds in (self.batch_seconds, self.disposition_seconds):
            if type(seconds) not in (float, int) or not 0 < seconds < 2**31:
                raise PayloadLedgerError("Expected a finite positive purge interval")


@dataclass(frozen=True, slots=True, kw_only=True)
class PurgeQualification:
    """An external verifier's input. No discovery or automatic approval path."""

    db: LandscapeDB
    binding: PayloadBinding
    storage: effects.StorageProfile
    mount: effects.MountObservation
    activation_id: str
    supervisor: LocalSupervisor | None = None

    def require_target(self, db: LandscapeDB, binding: PayloadBinding) -> None:
        if self.storage is effects.StorageProfile.SHARED:
            raise PayloadBindingError("Shared purge requires a qualified request and resend verifier")
        if (
            self.storage is not effects.StorageProfile.LOCAL
            or self.db is not db
            or self.binding != binding
            or type(self.activation_id) is not str
            or not self.activation_id.strip()
            or len(self.activation_id) > 128
            or "\x00" in self.activation_id
            or (self.supervisor is not None and type(self.supervisor) is not LocalSupervisor)
        ):
            raise PayloadBindingError("Expected external activation for this purge authority")

    def qualify(self, scope: ArbitrationScope) -> effects.LocalQualification:
        """Every removal needs this result, so refuse here before any work is retired or reserved."""
        self.require_target(scope.db, scope.binding)
        effects._require_exclusive(scope)
        with scope.transaction() as conn:
            require_removal_route(conn)
        local = effects.LocalQualification(scope=scope, mount=self.mount)
        with effects._root(scope.binding) as fd:
            effects._require_local(scope, fd, local)
        # The executor is registered only after work was frozen, and a run waits for frozen content.
        effects._current_local_executor(uuid4().hex)
        return local


class CloseState(Enum):
    NO_EPOCH = auto()
    CLOSED = auto()
    FAILED = auto()
    UNKNOWN = auto()
    UNRESOLVED = auto()


@dataclass(frozen=True, slots=True)
class PurgeDisposition:
    issuance: issuance.Issuance
    disposition_id: str
    state: PayloadPermitState
    removed_bytes: int | None
    errno: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PurgeProgress:
    """Stable receipts and bounded observations, with no send authority."""

    cursor: PurgeCursor
    nominated: tuple[str, ...]
    occupied: tuple[str, ...]
    retirements: tuple[retirement.RetirementReceipt, ...]
    dispositions: tuple[PurgeDisposition, ...]
    unresolved: tuple[issuance.Issuance, ...]
    resolved: tuple[issuance.Issuance, ...]
    unconfirmed_transfers: tuple[issuance.Issuance, ...]
    superseded: tuple[issuance.Issuance, ...]
    pending_members: tuple[issuance.PurgeMember, ...]
    pending: tuple[closure.ClosurePlan, ...]
    withdrawn: tuple[str, ...]
    quarantine_ids: tuple[str, ...]
    deferred: tuple[retirement.RetirementCandidate, ...]
    epoch: issuance.PurgeEpoch | None
    close_id: str | None
    close: CloseState
    fallback: AdvisoryFallback | None
    advisory_seconds: float
    pages: int
    more: bool
    stopped: bool
    contention: bool
    expired_stages: int = 0
    expired_source_pins: int = 0
    reaped_attempts: int = 0

    @property
    def closed(self) -> bool:
        """Only this batch's epoch. Other epochs may still be blocked."""
        return self.close is CloseState.CLOSED

    @property
    def blocked(self) -> bool:
        return bool(
            self.close not in (CloseState.NO_EPOCH, CloseState.CLOSED)
            or self.stopped
            or (self.contention and self.more)
            or self.quarantine_ids
            or self.deferred
            or self.unresolved
            or self.superseded
            or self.unconfirmed_transfers
            or self.occupied
            or any(item.state in (PayloadPermitState.FAILED, PayloadPermitState.UNSENT) for item in self.dispositions)
        )

    @property
    def complete(self) -> bool:
        return not (self.more or self.blocked or self.pending or self.pending_members or self.unresolved)

    @property
    def exit_code(self) -> int:
        return 0 if self.complete else 1

    @property
    def logical_completions(self) -> int:
        return sum(item.state is PayloadPermitState.LOGICAL for item in self.dispositions)

    @property
    def absent(self) -> int:
        return sum(item.state is PayloadPermitState.ABSENT for item in self.dispositions)

    @property
    def physical_removals(self) -> int:
        return sum(item.state is PayloadPermitState.REMOVED for item in self.dispositions)

    @property
    def removed_bytes(self) -> int | None:
        total = 0
        for item in self.dispositions:
            if item.removed_bytes is None:
                return None
            total += item.removed_bytes
        return total


def _ordered(keys: set[issuance.PurgeMember]) -> tuple[issuance.PurgeMember, ...]:
    return tuple(sorted(keys, key=lambda member: (member.work_id, member.sha256, member.incarnation)))


@dataclass(frozen=True, slots=True)
class PurgePass:
    """One bounded cursor traversal. Preserve earlier debts across clean later epochs."""

    batches: tuple[PurgeProgress, ...]

    @property
    def unresolved(self) -> tuple[issuance.Issuance, ...]:
        outstanding: dict[str, issuance.Issuance] = {}
        for batch in self.batches:
            for request in batch.unresolved:
                outstanding[request.issuance_id] = request
            for request in batch.resolved:
                if request.issuance_id in outstanding and outstanding[request.issuance_id] == request:
                    del outstanding[request.issuance_id]
        return tuple(outstanding.values())

    @property
    def pending_members(self) -> tuple[issuance.PurgeMember, ...]:
        held: set[issuance.PurgeMember] = set()
        for batch in self.batches:
            held.update(batch.pending_members)
            for outcome in batch.dispositions:
                if outcome.state in _SETTLED:
                    held.discard(outcome.issuance.reservation.member)
        return _ordered(held)

    @property
    def complete(self) -> bool:
        return bool(
            self.batches
            and self.batches[-1].complete
            and not any(batch.blocked for batch in self.batches)
            and not self.unresolved
            and not self.pending_members
        )

    @property
    def exit_code(self) -> int:
        return 0 if self.complete else 1

    @property
    def physical_removals(self) -> int:
        return sum(batch.physical_removals for batch in self.batches)

    @property
    def absent(self) -> int:
        return sum(batch.absent for batch in self.batches)

    @property
    def logical_completions(self) -> int:
        return sum(batch.logical_completions for batch in self.batches)

    @property
    def removed_bytes(self) -> int | None:
        total = 0
        for batch in self.batches:
            size = batch.removed_bytes
            if size is None:
                return None
            total += size
        return total


_SETTLED = (PayloadPermitState.REMOVED, PayloadPermitState.ABSENT, PayloadPermitState.LOGICAL)


class _Consumed(Exception):
    """An earlier component already owns this key."""


class _TransferUnknown(Exception):
    """The proof decision could not be confirmed. Stop before issuing."""


@dataclass(slots=True)
class _Batch:
    db: LandscapeDB
    binding: PayloadBinding
    qualification: PurgeQualification
    policy: PurgePolicy
    actor_id: str
    cutoff: datetime
    cursor: PurgeCursor
    stop: Event | None
    candidates: tuple[str, ...] | None
    nominated: list[str] = field(default_factory=list)
    occupied: list[str] = field(default_factory=list)
    planner_id: str = field(default_factory=lambda: uuid4().hex)
    retired: list[retirement.RetirementReceipt] = field(default_factory=list)
    expired_stages: int = 0
    expired_source_pins: int = 0
    reaped_attempts: int = 0
    settled: list[PurgeDisposition] = field(default_factory=list)
    unresolved: list[issuance.Issuance] = field(default_factory=list)
    resolved: list[issuance.Issuance] = field(default_factory=list)
    unconfirmed_transfers: list[issuance.Issuance] = field(default_factory=list)
    superseded: list[issuance.Issuance] = field(default_factory=list)
    held: set[issuance.PurgeMember] = field(default_factory=set)
    failed: set[issuance.PurgeMember] = field(default_factory=set)
    pending: list[closure.ClosurePlan] = field(default_factory=list)
    withdrawn: list[str] = field(default_factory=list)
    quarantined: set[str] = field(default_factory=set)
    deferred: list[retirement.RetirementCandidate] = field(default_factory=list)
    scope: ArbitrationScope = field(init=False)
    local: effects.LocalQualification = field(init=False)
    coordinator: RunCoordinationRepository | None = None
    seat: CoordinationToken | None = None
    issuer: effects.PayloadIssuer | None = None
    joined: effects.JoinedIssuer | None = None
    request_id: str | None = None
    disposition_id: str = ""
    close_id: str | None = None
    close: CloseState = CloseState.NO_EPOCH
    more: bool = False
    stopped: bool = False
    contention: bool = False
    remaining: int = 0
    attempts: int = 0
    pages: int = 0

    def _admitting(self) -> None:
        if self.stop is not None and self.stop.is_set():
            raise effects.EffectStopped("Payload admission stopped")
        arbitration._remaining_ms(self.scope.deadline)

    def _executor(self) -> effects.PayloadIssuer:
        if self.issuer is None:
            self._admitting()
            self.issuer = effects.PayloadIssuer(
                self.scope, storage=self.qualification.storage, epoch_id=uuid4().hex, local=self.local, stop=self.stop
            )
            self.close_id = uuid4().hex
        return self.issuer

    def _release(self, scope: ArbitrationScope) -> None:
        if self.seat is not None:
            if self.coordinator is None:
                raise PayloadLedgerError("Missing terminal coordination authority")
            self.coordinator.release_seat(token=self.seat, arbitration=scope)
            self.seat = None

    def _retire(self) -> None:
        scope = self.scope
        limit = min(self.policy.page_size, scope.batch_limit)
        with scope.transaction() as conn:
            closure._cutoff(conn, self.cutoff)
        self._admitting()
        self.expired_source_pins = cleanup.expire_source_pins(scope, limit=limit)
        self._admitting()
        self.expired_stages = cleanup.expire_staging(scope, limit=limit)
        self._admitting()
        self.reaped_attempts = cleanup.reap_invalidated(scope, limit=limit)
        self._admitting()
        if self.expired_stages:
            # Newly retired stages can sort before the previous page.
            self.cursor = replace(self.cursor, retirement=None)
        with scope.transaction() as conn:
            if self.expired_source_pins == limit:
                self.more |= cleanup.source_pins_due_on(conn, self.binding) > 0
            if self.expired_stages == limit:
                self.more |= cleanup.staging_due_on(conn, self.binding)
            if self.reaped_attempts == limit:
                self.more |= cleanup.invalidations_due_on(conn, self.binding)
            page = retirement.retirement_page_on(conn, self.binding, cutoff=self.cutoff, after=self.cursor.retirement, limit=limit)
            if len(page) == limit:
                self.more |= bool(retirement.retirement_page_on(conn, self.binding, cutoff=self.cutoff, after=page[-1].cursor, limit=1))
        for _, items in groupby(page, key=lambda item: item.holder):
            group = tuple(items)
            first = group[0]
            self._admitting()
            if first.status is not None:
                run_id = first.holder.holder_id
                if self.coordinator is None:
                    self.coordinator = RunCoordinationRepository(self.db.engine)
                try:
                    self.seat = self.coordinator.acquire_reconciliation_leadership(
                        run_id=run_id,
                        worker_id=mint_worker_id(run_id),
                        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                        expected_status=first.status,
                        payload_binding=self.binding,
                        arbitration=scope,
                    )
                except (NonResumableRunError, WriteLockHeldError):
                    self.deferred.extend(group)
                    self.cursor = replace(self.cursor, retirement=group[-1].cursor)
                    continue
            for candidate in group:
                self._admitting()
                try:
                    self._retire_member(candidate)
                except RunLeadershipLostError:
                    self.deferred.append(candidate)
                except retirement.PayloadRetirementQuarantined:
                    # The original discrepancy may have arrived since discovery.
                    q = quarantine.c
                    with scope.transaction() as conn:
                        events = conn.scalars(
                            select(q.original_event_id)
                            .where(q.namespace == self.binding.namespace, q.sha256 == candidate.sha256, q.clearance_event_id.is_(None))
                            .limit(self.policy.page_size)
                        ).all()
                    if not events:
                        raise
                    self.quarantined.update(events)
                    self.deferred.append(candidate)
                self.cursor = replace(self.cursor, retirement=candidate.cursor)
            self._release(scope)

    def _retire_member(self, candidate: retirement.RetirementCandidate) -> None:
        token = self.seat

        if token is None:
            lock_holder = partial(retirement.lock_retirement_on, binding=self.binding, candidate=candidate)
            opener = partial(self.scope.transaction, before_binding=lock_holder)
        else:
            opener = partial(
                fenced_leader_transaction,
                self.db.engine,
                token=token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="retire_payload",
                arbitration=self.scope,
            )
        try:
            with durable_transaction(
                self.db,
                transaction=opener,
                confirm=lambda conn: retirement.matches_retirement_on(conn, receipt),
            ) as conn:
                receipt = retirement.retire_on(
                    conn, self.binding, candidate, token=token, retirement_id=uuid4().hex, actor_id=self.actor_id
                )
        except retirement.PayloadRetirementContradiction as refusal:
            # The retirement rolled back. Reacquire its exact owner before
            # recording a still-current contradiction on a fresh transaction.
            diagnostic = refusal.diagnostic

            def confirmed(conn: Connection) -> bool:
                return discrepancy.matches_discrepancy_on(
                    conn,
                    self.binding,
                    original_event_id=event_id,
                    sha256=diagnostic.sha256,
                    incarnation=diagnostic.incarnation,
                    operation_id=diagnostic.operation_id,
                    reason=diagnostic.reason,
                    actor_id=self.actor_id,
                    diagnostic=diagnostic,
                )

            with durable_transaction(self.db, transaction=opener, confirm=confirmed) as conn:
                retirement.lock_retirement_on(conn, self.binding, candidate, token=token)
                current = retirement.confirm_contradiction_on(conn, self.binding, refusal)
                event_id = discrepancy.record_discrepancy_on(
                    conn,
                    self.binding,
                    sha256=current.sha256,
                    incarnation=current.incarnation,
                    operation_id=current.operation_id,
                    reason=current.reason,
                    actor_id=self.actor_id,
                    diagnostic=current,
                )
            raise
        self.retired.append(receipt)

    def _nominated(self, seed: closure.ClosureSeed, *, share: bool) -> closure.ClosurePlan:
        # A previous component may already have consumed this nomination
        # or frozen it as a sibling. Recheck the next eligible key under
        # the namespace lock before assigning any work.
        fetch = closure.due_share_page_on if share else closure.due_page_on
        after = self.cursor.share if share else self.cursor.run
        with durable_transaction(
            self.db, transaction=self.scope.transaction, confirm=lambda c: closure.matches_closure_on(c, self.binding, plan)
        ) as conn:
            if fetch(conn, self.binding, cutoff=self.cutoff, after=after, limit=1) != (seed,):
                raise _Consumed
            plan = closure.begin_closure_on(conn, self.binding, seed=seed, work_id=uuid4().hex, planner_id=self.planner_id)
        return plan

    def _recover(self, plan: closure.ClosurePlan) -> closure.ClosurePlan:
        with durable_transaction(
            self.db, transaction=self.scope.transaction, confirm=lambda c: closure.matches_closure_on(c, self.binding, updated)
        ) as conn:
            updated = closure.recover_closure_on(conn, self.binding, plan, planner_id=self.planner_id)
        return updated

    def _quarantine(self, plan: closure.ClosurePlan) -> bool:
        with self.scope.transaction() as conn:
            return self._quarantine_on(conn, plan.work_id)

    def _quarantine_on(self, conn: Connection, work_id: str) -> bool:
        q, m = quarantine.c, members.c
        ids = conn.scalars(
            select(q.original_event_id)
            .join(members, and_(m.namespace == q.namespace, m.sha256 == q.sha256))
            .where(m.namespace == self.binding.namespace, m.work_id == work_id, q.clearance_event_id.is_(None))
            .limit(self.policy.page_size)
        ).all()
        self.quarantined.update(ids)
        return bool(ids)

    def _page(self, plan: closure.ClosurePlan) -> tuple[closure.ClosurePlan, tuple[issuance.Reservation, ...]]:
        state = plan.state
        reserved: tuple[issuance.Reservation, ...] = ()
        owner = self._executor() if state is PayloadWorkState.APPROVED else None
        limit = self.policy.page_size

        def confirm(conn: Connection) -> bool:
            return closure.matches_closure_on(conn, self.binding, updated) and all(
                issuance.confirm_reservation_on(conn, item) for item in reserved
            )

        with durable_transaction(self.db, transaction=self.scope.transaction, confirm=confirm) as conn:
            if owner is not None:
                updated, reserved = closure.admit_page_on(conn, self.binding, plan, epoch=owner.epoch, limit=min(self.remaining, limit))
            elif state is PayloadWorkState.ADMITTED:
                updated = closure.finish_closure_on(conn, self.binding, plan, limit=limit)
            else:
                updated = closure.advance_closure_on(conn, self.binding, plan, limit=limit)
        self.remaining -= len(reserved)
        self.held.update(item.member for item in reserved)
        self.pages += 1
        return updated, reserved

    def _transfer(self, previous: issuance.Reservation) -> issuance.Reservation | None:
        """Transfer unissued work directly. Confirm any old permit before verification."""
        issuer = self._executor()

        def confirm(conn: Connection) -> bool:
            if pending is not None:
                return issuance.confirm_pending_on(conn, pending)
            return current is not None and issuance.confirm_reservation_on(conn, current)

        with durable_transaction(self.db, transaction=self.scope.transaction, confirm=confirm) as conn:
            pending = issuance.pending_issuance_on(conn, self.binding, previous)
            current = None if pending is not None else issuance.transfer_on(conn, self.binding, previous, issuer.epoch)
        if pending is not None:
            self.unresolved.append(pending)
            current = self._takeover(issuer, pending)
            if current is None:
                return None
            self.unresolved.remove(pending)
            self.resolved.append(pending)
        self.remaining -= 1
        return current

    def _takeover(self, issuer: effects.PayloadIssuer, pending: issuance.Issuance) -> issuance.Reservation | None:
        """Only the bound supervisor can attest death and a separate drain."""
        supervisor = self.qualification.supervisor
        if supervisor is None or not supervisor.matches(
            binding=self.binding, activation_id=self.qualification.activation_id, mount=self.qualification.mount
        ):
            return None
        self._admitting()
        require_no_active_transaction(self.db.engine)
        proof = supervisor.proof_for(pending)
        previous = pending.reservation
        if (
            type(proof) is not issuance.D17Proof
            or type(proof.exit) is not issuance.VerifiedExecutorExit
            or type(proof.drain) is not issuance.VerifiedRequestDrain
            or proof.exit.epoch != previous.epoch
            or proof.drain.issuance != pending
            or proof.drain.exit_receipt_id != proof.exit.receipt_id
            or proof.drain.receipt_id == proof.exit.receipt_id
        ):
            return None
        self._admitting()
        self.qualification.qualify(self.scope)
        successor = replace(previous, epoch=issuer.epoch)
        try:
            with durable_transaction(
                self.db,
                transaction=self.scope.transaction,
                confirm=lambda conn: issuance.confirm_transfer_on(conn, successor, proof=proof),
            ) as conn:
                # Never transfer an observation that changed while verification
                # ran without DB locks. transfer_on repeats the ownership CAS.
                state = conn.scalar(select(permits.c.state).where(issuance._permit_key(pending)))
                if state is None:
                    raise PayloadLedgerError("Missing observed payload issuance")
                if state != PayloadPermitState.ISSUING:
                    self.unresolved.remove(pending)
                    self.superseded.append(pending)
                    raise _Consumed
                if (
                    self._quarantine_on(conn, previous.member.work_id)
                    or issuance.pending_issuance_on(conn, self.binding, previous) != pending
                ):
                    raise _Consumed
                self._admitting()
                moved = issuance.transfer_on(conn, self.binding, previous, issuer.epoch, proof=proof)
                if moved != successor:
                    raise PayloadLedgerError("Unexpected successor payload reservation")
        except _Consumed:
            return None
        except PayloadCommitUnknown:
            if not self._confirm_transfer(successor, proof):
                self.unconfirmed_transfers.append(pending)
                raise _TransferUnknown from None
        return successor

    def _confirm_transfer(self, successor: issuance.Reservation, proof: issuance.D17Proof) -> bool:
        """A lost transfer reply permits only an exact, independently bounded readback."""
        for _ in range(self.policy.disposition_attempts):
            try:
                with durable_transaction(
                    self.db,
                    transaction=self.scope.transaction,
                    confirm=lambda conn: issuance.confirm_transfer_on(conn, successor, proof=proof),
                ):
                    pass
                return True
            except PayloadCommitUnknown:
                continue
            except PayloadContentionError:
                self.contention = True
            except PayloadDeadlineError:
                self.stopped = True
                break
        return False

    def _dispatch(self, reservation: issuance.Reservation) -> None:
        self._admitting()
        issuer = self._executor()
        self.disposition_id = uuid4().hex
        self.request_id = uuid4().hex
        permit = issuer.issue(reservation, issuance_id=self.request_id)
        self._admitting()
        outcome = issuer.dispatch(permit)
        self._settle(self.scope, permit, outcome=outcome)

    def _held(self, plan: closure.ClosurePlan) -> tuple[bool, bool]:
        """Return whether any reservations remain and whether any siblings are unvisited."""
        after = self.cursor.after_sha256 if self.cursor.work_id == plan.work_id else None
        with self.scope.transaction() as conn:
            rows = issuance.held_reservations_on(conn, self.binding, work_id=plan.work_id, limit=self.policy.page_size, after_sha256=after)
        self.held.update(row.member for row in rows)
        for row in rows:
            self._admitting()
            if row.member in self.failed:
                # A fresh command may retry. This pass already tried once.
                self.cursor = replace(self.cursor, work_id=plan.work_id, after_sha256=row.member.sha256)
                continue
            if not self.remaining:
                self.more = True
                return True, True
            if self._quarantine(plan):
                # Quarantine bars a send, but cannot hide an issued member.
                with self.scope.transaction() as conn:
                    pending = issuance.pending_issuance_on(conn, self.binding, row)
                if pending is not None:
                    self.unresolved.append(pending)
            else:
                current = self._transfer(row)
                if current is not None:
                    self._dispatch(current)
            self.cursor = replace(self.cursor, work_id=plan.work_id, after_sha256=row.member.sha256)
        with self.scope.transaction() as conn:
            remains = issuance.held_reservations_on(conn, self.binding, work_id=plan.work_id, limit=1)
            if self.cursor.work_id == plan.work_id:
                tail = issuance.held_reservations_on(
                    conn, self.binding, work_id=plan.work_id, limit=1, after_sha256=self.cursor.after_sha256
                )
                if tail:
                    self.more = True
                    return True, True
                self.cursor = replace(self.cursor, work_id=None, after_sha256=None)
        return bool(remains), False

    def _drive(self, plan: closure.ClosurePlan) -> bool:
        """Advance the recovery cursor only after visiting all actionable siblings."""
        owned: list[issuance.Reservation] = []
        while self.pages < self.policy.max_pages or (plan.state is PayloadWorkState.ADMITTED and owned):
            self._admitting()
            previous = plan.state
            if previous is PayloadWorkState.APPROVED and not self.remaining:
                break
            if previous is PayloadWorkState.ADMITTED:
                with self.scope.transaction() as conn:
                    returning = closure.returning_on(conn, plan)
                if returning:
                    # A refused purge began to give this group back. No permit can follow.
                    if self._quarantine(plan) or not self._return_admitted(plan):
                        self.pending.append(plan)
                    else:
                        self.withdrawn.append(plan.work_id)
                    return True
                for reservation in owned:
                    if self._quarantine(plan):
                        break
                    self._dispatch(reservation)
                owned.clear()
                remains, unvisited = self._held(plan)
                if remains:
                    self.pending.append(plan)
                    return not unvisited
                if self.pages >= self.policy.max_pages:
                    break
            plan, reserved = self._page(plan)
            owned.extend(reserved)
            if plan.state is PayloadWorkState.COMPLETE:
                return True
            if plan.state is PayloadWorkState.WITHDRAWN:
                self._quarantine(plan)
                self.withdrawn.append(plan.work_id)
                return True
            if previous is PayloadWorkState.APPROVED and plan.state is previous and not reserved:
                self._quarantine(plan)
                self.pending.append(plan)
                return True
            if previous is PayloadWorkState.ADMITTED and self._quarantine(plan):
                self.pending.append(plan)
                return True
        self.pending.append(plan)
        self.more = True
        return False

    def _resume(self, plans: tuple[closure.ClosurePlan, ...], kind: PayloadWorkKind) -> bool:
        for prior in plans:
            if not self.remaining or self.pages >= self.policy.max_pages:
                self.more = True
                return False
            self._admitting()
            if prior.kind is kind and not self._drive(self._recover(prior)):
                return False
            self.cursor = replace(self.cursor, recovery=prior.cursor)
        return True

    def _work(self) -> None:
        limit = min(self.policy.page_size, self.scope.batch_limit)
        with self.scope.transaction() as conn:
            page = discover_on(conn, self.binding, cutoff=self.cutoff, cursor=self.cursor, limit=limit)
        self.more |= page.has_more
        if not self._resume(page.recovery, PayloadWorkKind.PURGE):
            return
        for share, seeds in ((False, page.due_run), (True, page.due_share)):
            for seed in seeds:
                if not self.remaining or self.pages >= self.policy.max_pages:
                    self.more = True
                    return
                self._admitting()
                try:
                    plan = self._nominated(seed, share=share)
                except _Consumed:
                    pass
                else:
                    self._drive(plan)
                self.cursor = replace(self.cursor, share=seed.cursor) if share else replace(self.cursor, run=seed.cursor)

    def _reconcile(self, candidates: tuple[str, ...]) -> None:
        """Recount singletons only. A directory observation cannot retire an owner."""
        limit = min(self.policy.page_size, self.scope.batch_limit)
        with self.scope.transaction() as conn:
            closure._cutoff(conn, self.cutoff)
            recovery = closure.pending_closures_on(
                conn, self.binding, after=self.cursor.recovery, limit=limit, kind=PayloadWorkKind.RECONCILE
            )
            self.more = len(recovery) == limit and bool(
                closure.pending_closures_on(conn, self.binding, after=recovery[-1].cursor, limit=1, kind=PayloadWorkKind.RECONCILE)
            )
        if not self._resume(recovery, PayloadWorkKind.RECONCILE):
            return
        recovered = {prior.seed_sha256 for prior in recovery}
        for key in candidates:
            if key in recovered:
                # This listing predates our own recovery. It cannot nominate
                # the very same key a second time in this batch.
                self.nominated.append(key)
                continue
            if not self.remaining or self.pages >= self.policy.max_pages or len(self.nominated) >= limit:
                self.more = True
                return
            self._admitting()
            try:
                plan = self._nominate_orphan(key)
            except closure.PayloadClosureOccupied:
                self.occupied.append(key)
            else:
                self._drive(plan)
            self.nominated.append(key)

    def _nominate_orphan(self, key: str) -> closure.ClosurePlan:
        with durable_transaction(
            self.db, transaction=self.scope.transaction, confirm=lambda c: closure.matches_closure_on(c, self.binding, plan)
        ) as conn:
            plan = closure.begin_reconcile_on(conn, self.binding, sha256=key, work_id=uuid4().hex, planner_id=self.planner_id)
        return plan

    def _settle(
        self,
        scope: ArbitrationScope,
        permit: issuance.Issuance,
        *,
        outcome: effects.DefinitiveOutcome | None,
        unsent: effects.CertifiedUnsent | None = None,
    ) -> None:
        state = PayloadPermitState.UNSENT if outcome is None else outcome.state
        with durable_transaction(
            self.db,
            transaction=scope.transaction,
            confirm=lambda c: issuance.confirm_disposition_on(c, permit, state=state, disposition_id=self.disposition_id),
        ) as conn:
            if outcome is not None:
                issuance.settle_on(conn, self.binding, outcome, disposition_id=self.disposition_id)
            elif unsent is not None:
                issuance.certify_unsent_on(conn, self.binding, unsent, disposition_id=self.disposition_id)
            else:
                raise PayloadLedgerError("No definitive disposition for the current request")
        self._record(permit, outcome)

    def _record(self, permit: issuance.Issuance, outcome: effects.DefinitiveOutcome | None) -> None:
        if not self.settled or self.settled[-1].disposition_id != self.disposition_id:
            state = PayloadPermitState.UNSENT if outcome is None else outcome.state
            if state in _SETTLED:
                self.held.discard(permit.reservation.member)
            elif state is PayloadPermitState.FAILED:
                self.failed.add(permit.reservation.member)
            self.settled.append(
                PurgeDisposition(
                    permit,
                    self.disposition_id,
                    state,
                    0 if outcome is None else outcome.removed_bytes,
                    None if outcome is None else outcome.errno,
                )
            )
        self.request_id = None

    def _finish_request(self, scope: ArbitrationScope, issuer: effects.PayloadIssuer, request: effects.JoinedRequest) -> None:
        """Resolve an interrupted return or lost reply by exact identity only."""
        permit, outcome = request.issuance, request.outcome
        state = PayloadPermitState.UNSENT if outcome is None else outcome.state
        recorded = absent = False

        def resolve(conn: Connection) -> bool:
            nonlocal recorded, absent
            recorded = issuance.confirm_disposition_on(conn, permit, state=state, disposition_id=self.disposition_id)
            if recorded or issuance.confirm_pending_on(conn, permit):
                return True
            # The interrupted transaction may instead have rolled back.
            absent = (
                issuer.unconfirmed is permit
                and issuance.confirm_epoch_on(conn, issuer.epoch)
                and conn.scalar(select(permits.c.issuance_id).where(permits.c.issuance_id == permit.issuance_id)) is None
            )
            return absent

        with durable_transaction(self.db, transaction=scope.transaction, confirm=resolve):
            pass
        if absent:
            self.request_id = None
        elif recorded:
            self._record(permit, outcome)
        elif outcome is not None:
            self._settle(scope, permit, outcome=outcome)
        else:
            proof = issuer.certify_unsent(permit, disposition_scope=scope)
            self._settle(scope, permit, outcome=None, unsent=proof)

    def _close(self, scope: ArbitrationScope, joined: effects.JoinedIssuer, close_id: str) -> None:
        returned: set[issuance.PurgeMember] = set()

        def confirmed(conn: Connection) -> bool:
            if not issuance.confirm_close_on(conn, joined.epoch, close_id=close_id):
                return False
            if self.held:
                r = reservations.c
                rows = conn.execute(
                    select(r.work_id, r.sha256, r.incarnation)
                    .where(
                        r.namespace == self.binding.namespace,
                        r.epoch_id == joined.epoch.epoch_id,
                        r.state == PayloadReservationState.RETURNED,
                        r.disposition_id == close_id,
                    )
                    .limit(joined.batch_limit + 1)
                )
                returned.update(issuance.PurgeMember(*row) for row in rows)
                if len(returned) > joined.batch_limit:
                    return False
            return True

        if self.close is CloseState.UNKNOWN:
            closed = False

            def recheck(conn: Connection) -> bool:
                nonlocal closed
                closed = confirmed(conn)
                return closed or issuance.confirm_epoch_on(conn, joined.epoch)

            with durable_transaction(self.db, transaction=scope.transaction, confirm=recheck):
                pass
            if closed:
                self.held.difference_update(returned)
                self.close = CloseState.CLOSED
                return
        self.close = CloseState.FAILED
        with durable_transaction(self.db, transaction=scope.transaction, confirm=confirmed) as conn:
            issuance.close_epoch_on(conn, self.binding, joined, close_id=close_id)
            # A pre-commit rollback is a known failed close. Once the
            # decision has returned, resolve an interrupted commit by ID.
            self.close = CloseState.UNKNOWN
        self.held.difference_update(returned)
        self.close = CloseState.CLOSED

    def _finish(self, scope: ArbitrationScope) -> None:
        self._release(scope)
        if self.issuer is None or self.joined is None or self.close_id is None or self.close is CloseState.UNRESOLVED:
            return
        if self.request_id is not None:
            request = self.joined.request(self.request_id)
            if request is not None:
                self._finish_request(scope, self.issuer, request)
        self._close(scope, self.joined, self.close_id)

    def _join(self) -> None:
        if self.issuer is not None and self.joined is None:
            self.joined = self.issuer.join()
            if self.request_id is not None:
                # An uncertain send already has a durable ISSUING. Reporting
                # it must not require another lock, or imply permission to retry.
                request = self.joined.request(self.request_id)
                if request is not None and request.sent and request.outcome is None:
                    self.unresolved.append(request.issuance)
                    self.close = CloseState.UNRESOLVED

    def _finish_after_yield(self) -> None:
        self._join()
        if self.seat is None and (self.issuer is None or self.close in (CloseState.CLOSED, CloseState.UNRESOLVED)):
            return
        deadline = monotonic() + self.policy.disposition_seconds
        for _ in range(self.attempts, self.policy.disposition_attempts):
            try:
                with arbitration.arbitrate(
                    self.db, self.binding, LockMode.EXCLUSIVE, owner_id=self.planner_id, limits=self.policy.arbitration, deadline=deadline
                ) as fresh:
                    self._finish(fresh)
                return
            except PayloadCommitUnknown:
                self.close = CloseState.UNKNOWN
            except PayloadContentionError:
                self.contention = True
            except PayloadDeadlineError:
                break
        if self.seat is not None:
            raise PayloadContentionError("Could not release the terminal seat within the disposition budget")
        if self.request_id is not None and self.joined is not None:
            request = self.joined.request(self.request_id)
            if request is not None:
                # Even a known syscall outcome is unresolved until the
                # authority acknowledges its exact terminal disposition.
                self.unresolved.append(request.issuance)
                self.close = CloseState.UNRESOLVED
                return
        if self.close is CloseState.NO_EPOCH:
            self.close = CloseState.FAILED

    def _still_held(self, plan: closure.ClosurePlan) -> int:
        m = members.c
        with self.scope.transaction() as conn:
            count = conn.scalar(
                select(func.count()).select_from(members).where(m.work_id == plan.work_id, m.state == PayloadMemberState.RESERVED)
            )
        return 0 if count is None else count

    def _start_withdrawal(self, plan: closure.ClosurePlan) -> closure.ClosurePlan:
        with durable_transaction(
            self.db, transaction=self.scope.transaction, confirm=lambda conn: closure.matches_closure_on(conn, self.binding, updated)
        ) as conn:
            updated = closure.withdraw_closure_on(conn, self.binding, plan)
        return updated

    def _return_page(self, plan: closure.ClosurePlan, verified: frozenset[str]) -> closure.ClosurePlan:
        with durable_transaction(
            self.db, transaction=self.scope.transaction, confirm=lambda conn: closure.matches_closure_on(conn, self.binding, updated)
        ) as conn:
            updated = closure.return_closure_on(conn, self.binding, plan, verified=verified, limit=self.policy.page_size)
        return updated

    def _withdraw(self, plan: closure.ClosurePlan) -> int:
        """Give one unfinished closure back. Return how many members must stay held."""
        held = self._still_held(plan)
        if held and self._quarantine(plan):
            return held
        if plan.state is PayloadWorkState.ADMITTED:
            return held if held and not self._return_admitted(plan) else 0
        if plan.state is not PayloadWorkState.WITHDRAWING:
            plan = self._start_withdrawal(plan)
        while plan.state is not PayloadWorkState.WITHDRAWN:
            self._admitting()
            plan, _ = self._page(plan)
        return 0

    def _return_admitted(self, plan: closure.ClosurePlan) -> bool:
        """Return a whole admitted group, or nothing of it if any part was or may yet be removed."""
        with self.scope.transaction() as conn:
            unproven = issuance.returnable_on(conn, self.binding, work_id=plan.work_id)
        if unproven is None:
            return False
        # No database lock is held here. Exclusive arbitration keeps each answer true.
        for key in unproven:
            self._admitting()
            if not effects.file_verified(self.scope, key):
                return False
        verified = frozenset(unproven)
        while plan.state is PayloadWorkState.ADMITTED:
            self._admitting()
            plan = self._return_page(plan, verified)
        return True

    def _give_back(self) -> str:
        """Release the content of unfinished removals while no removal may start.

        A run that writes reserved or frozen content waits, and stops when nothing
        works on the removal, so a refused purge must not leave its earlier work
        behind. A group stays held if one of its permits is outstanding, a
        member was already removed, a file with an earlier permit could not be
        verified, or it is quarantined.
        """
        held, after, complete = 0, None, False
        try:
            with arbitration.arbitrate(
                self.db,
                self.binding,
                LockMode.EXCLUSIVE,
                owner_id=self.planner_id,
                limits=self.policy.arbitration,
                deadline=monotonic() + self.policy.batch_seconds,
            ) as self.scope:
                while True:
                    with self.scope.transaction() as conn:
                        page = closure.pending_closures_on(conn, self.binding, after=after, limit=self.policy.page_size)
                    for plan in page:
                        self._admitting()
                        held += self._withdraw(plan)
                        after = plan.cursor
                    if len(page) < self.policy.page_size:
                        complete = True
                        break
        except (effects.EffectStopped, PayloadDeadlineError, PayloadContentionError, PayloadCommitUnknown):
            # Every page is a decision of its own. The next command reads what was stored.
            complete = False
        notes = []
        if not complete:
            # A group is verified as a whole within one batch, so a very large one may never fit.
            notes.append(
                "Unfinished removals were not all given back. Repeat this command. If it says so again, "
                "empty synchronous_standby_names, finish the purge, then set the names again."
            )
        if held:
            notes.append(
                f"{held} payload(s) stay held by an unfinished removal, and a run that writes the same content stops after a wait. "
                "Empty synchronous_standby_names, finish the purge, then set the names again."
            )
        return " ".join(notes) if notes else "No unfinished removal holds content that a run needs."

    def run(self, scope: ArbitrationScope) -> None:
        self.scope = scope
        self.remaining = scope.batch_limit
        self.local = self.qualification.qualify(scope)
        try:
            self._admitting()
            if self.candidates is None:
                self._retire()
                self._admitting()
                self._work()
            else:
                self._reconcile(self.candidates)
        finally:
            self._join()
        if self.joined is not None:
            self.attempts += 1
            try:
                self._finish(scope)
            except PayloadCommitUnknown:
                self.close = CloseState.UNKNOWN
            except PayloadContentionError:
                self.close = CloseState.FAILED
                self.contention = True

    def execute_window(self) -> PurgeProgress:
        fallback = None
        waited = 0.0
        try:
            if self.stop is not None and self.stop.is_set():
                raise effects.EffectStopped("Payload admission stopped")
            deadline = monotonic() + self.policy.batch_seconds
            with arbitration.arbitrate(
                self.db, self.binding, LockMode.EXCLUSIVE, limits=self.policy.arbitration, deadline=deadline, owner_id=self.planner_id
            ) as scope:
                fallback, waited = scope.lock_report.fallback, scope.advisory_seconds
                self.run(scope)
        except (effects.EffectStopped, PayloadDeadlineError):
            self.stopped = self.more = True
        except PayloadContentionError:
            self.contention = self.more = True
        except effects.EffectUnresolved:
            self.more = True
        except _TransferUnknown:
            self.more = False
        except BaseException as primary:
            interrupted = self.request_id
            try:
                self._finish_after_yield()
            except Exception as cleanup_error:
                # Arbitrate the two failures together. A process interruption
                # takes precedence, then the first integrity error, then the
                # original operation. Keep existing causes on the chosen error.
                if (
                    isinstance(cleanup_error, contract_errors.TIER_1_ERRORS)
                    and isinstance(primary, Exception)
                    and not isinstance(primary, contract_errors.TIER_1_ERRORS)
                ):
                    raise cleanup_error from primary if cleanup_error.__cause__ is None else cleanup_error.__cause__
                primary.add_note(f"Purge disposition needs verification after {type(cleanup_error).__name__}")
                # Retain the cleanup exception as context without replacing
                # the original cause of the failed operation.
                raise primary from cleanup_error if primary.__cause__ is None else primary.__cause__
            else:
                # A deadline can expire between COMMIT and confirmation. Only
                # the joined issuer's fresh, exact receipt can resolve that gap.
                if (
                    isinstance(primary, PayloadCommitUnknown)
                    and isinstance(primary.__cause__, PayloadDeadlineError)
                    and interrupted is not None
                    and self.close is CloseState.CLOSED
                    and self.settled
                    and self.settled[-1].issuance.issuance_id == interrupted
                    and self.settled[-1].disposition_id == self.disposition_id
                ):
                    self.stopped = self.more = True
                    return self._progress(fallback, waited)
                refusal = primary.__cause__ if isinstance(primary, PayloadCommitUnknown) else primary
                if isinstance(refusal, PayloadRemovalRefused):
                    raise PayloadRemovalRefused(f"{refusal} {self._give_back()}") from primary
            raise
        self._finish_after_yield()
        return self._progress(fallback, waited)

    def _progress(self, fallback: AdvisoryFallback | None, waited: float) -> PurgeProgress:
        return PurgeProgress(
            cursor=self.cursor,
            nominated=tuple(self.nominated),
            occupied=tuple(self.occupied),
            retirements=tuple(self.retired),
            expired_stages=self.expired_stages,
            expired_source_pins=self.expired_source_pins,
            reaped_attempts=self.reaped_attempts,
            dispositions=tuple(self.settled),
            unresolved=tuple(self.unresolved),
            resolved=tuple(self.resolved),
            unconfirmed_transfers=tuple(self.unconfirmed_transfers),
            superseded=tuple(self.superseded),
            pending_members=_ordered(self.held),
            pending=tuple(self.pending),
            withdrawn=tuple(self.withdrawn),
            quarantine_ids=tuple(sorted(self.quarantined)),
            deferred=tuple(self.deferred),
            epoch=None if self.issuer is None else self.issuer.epoch,
            close_id=self.close_id,
            close=self.close,
            fallback=fallback,
            advisory_seconds=waited,
            pages=self.pages,
            more=self.more,
            stopped=self.stopped,
            contention=self.contention,
        )


def execute_purge_pass(
    db: LandscapeDB,
    binding: PayloadBinding,
    *,
    max_batches: int,
    cutoff: datetime,
    actor_id: str,
    policy: PurgePolicy,
    qualification: PurgeQualification | None,
    stop: Event | None = None,
) -> PurgePass:
    """Walk one bounded pass without repeatedly retrying a blocked request."""
    if type(max_batches) is not int or not 1 <= max_batches < 2**31:
        raise PayloadLedgerError("Expected a positive purge pass bound")
    first = _batch(db, binding, cutoff, actor_id, policy, qualification, None, stop, None)
    return _execute_pass(first, max_batches)


def _execute_pass(first: _Batch, max_batches: int) -> PurgePass:
    """Check all retained evidence once per call, outside the exclusive windows.

    The snapshot detects incomplete history. It grants no authority. New
    publications commit with their claims, and each decision still rechecks
    current ownership and protection under its own locks. A continuation on
    a later call must take a new snapshot, even on the same deployment.
    """
    if first.stop is not None and first.stop.is_set():
        first.stopped = first.more = True
        return PurgePass((first._progress(None, 0.0),))
    with first.db.read_only_connection() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        semantics.require_complete_on(conn, first.binding)

    batches: list[PurgeProgress] = []
    work = first
    for _ in range(max_batches):
        batch = work.execute_window()
        batches.append(batch)
        if (
            len(batches) == max_batches
            or not batch.more
            or batch.stopped
            or batch.contention
            or batch.close not in (CloseState.NO_EPOCH, CloseState.CLOSED)
        ):
            break
        work = _batch(
            first.db, first.binding, first.cutoff, first.actor_id, first.policy, first.qualification, batch.cursor, first.stop, None
        )
        work.failed = first.failed
    return PurgePass(tuple(batches))


def execute_purge_batch(
    db: LandscapeDB,
    binding: PayloadBinding,
    *,
    cutoff: datetime,
    actor_id: str,
    policy: PurgePolicy,
    qualification: PurgeQualification | None,
    cursor: PurgeCursor | None = None,
    stop: Event | None = None,
) -> PurgeProgress:
    """Use one exclusive window and one fixed database cutoff. No public dispatch."""
    first = _batch(db, binding, cutoff, actor_id, policy, qualification, cursor, stop, None)
    return _execute_pass(first, 1).batches[0]


def execute_reconcile_batch(
    db: LandscapeDB,
    binding: PayloadBinding,
    *,
    candidates: tuple[str, ...],
    cutoff: datetime,
    actor_id: str,
    policy: PurgePolicy,
    qualification: PurgeQualification | None,
    cursor: PurgeCursor | None = None,
    stop: Event | None = None,
) -> PurgeProgress:
    """Recover prior reconciliation and consider one sorted prefix of canonical nominations."""
    batch = _batch(db, binding, cutoff, actor_id, policy, qualification, cursor, stop, candidates)
    if (
        type(candidates) is not tuple
        or len(candidates) > policy.page_size
        or any(type(key) is not str or not is_lower_sha256_hex(key) for key in candidates)
        or tuple(sorted(set(candidates))) != candidates
    ):
        raise PayloadLedgerError("Expected one bounded sorted page of unique reconciliation digests")
    return _execute_pass(batch, 1).batches[0]


def _batch(
    db: LandscapeDB,
    binding: PayloadBinding,
    cutoff: datetime,
    actor_id: str,
    policy: PurgePolicy,
    qualification: PurgeQualification | None,
    cursor: PurgeCursor | None,
    stop: Event | None,
    candidates: tuple[str, ...] | None,
) -> _Batch:
    arbitration.require_arbitration_entry(db, binding)
    if type(qualification) is not PurgeQualification:
        raise PayloadBindingError("Missing explicit purge qualification")
    qualification.require_target(db, binding)
    if type(policy) is not PurgePolicy or (cursor is not None and type(cursor) is not PurgeCursor):
        raise PayloadLedgerError("Expected bounded purge policy and continuation")
    if type(cutoff) is not datetime or cutoff.tzinfo is not UTC:
        raise PayloadLedgerError("Expected an immutable UTC purge cutoff")
    if type(actor_id) is not str or not 1 <= len(actor_id) <= 128 or "\x00" in actor_id:
        raise PayloadLedgerError("Expected a purge actor")
    if stop is not None and not isinstance(stop, Event):
        raise PayloadLedgerError("Expected a cooperative stop event")
    return _Batch(db, binding, qualification, policy, actor_id, cutoff, PurgeCursor() if cursor is None else cursor, stop, candidates)
