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

from sqlalchemy import Connection, and_, select

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.errors import RunLeadershipLostError, WriteLockHeldError
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import ArbitrationLimits
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.schema import PayloadPermitState, PayloadWorkKind, PayloadWorkState
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, closure, effects, issuance, retirement, semantics
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discovery import PurgeCursor, discover_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.liveness import AdvisoryFallback, LockMode


@dataclass(frozen=True, slots=True, kw_only=True)
class PurgePolicy:
    """Explicit limits for one batch, including its advisory wait, and final disposition."""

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

    def qualify(self, scope: ArbitrationScope) -> effects.LocalQualification:
        if self.storage is effects.StorageProfile.SHARED:
            raise PayloadBindingError("Shared purge requires a qualified request and resend verifier")
        if (
            self.storage is not effects.StorageProfile.LOCAL
            or self.db is not scope.db
            or self.binding != scope.binding
            or type(self.activation_id) is not str
            or not 1 <= len(self.activation_id) <= 128
            or "\x00" in self.activation_id
        ):
            raise PayloadBindingError("Expected external activation for this purge authority")
        local = effects.LocalQualification(scope=scope, mount=self.mount)
        with effects._root(scope.binding) as fd:
            effects._require_local(scope, fd, local)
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
    retirements: tuple[retirement.RetirementReceipt, ...]
    dispositions: tuple[PurgeDisposition, ...]
    unresolved: tuple[issuance.Issuance, ...]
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

    @property
    def closed(self) -> bool:
        return self.close is CloseState.CLOSED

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


class _Consumed(Exception):
    """An earlier component already owns this key."""


class _Stop(Exception):
    """Cooperative admission cutoff."""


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
    planner_id: str = field(default_factory=lambda: uuid4().hex)
    retired: list[retirement.RetirementReceipt] = field(default_factory=list)
    settled: list[PurgeDisposition] = field(default_factory=list)
    unresolved: list[issuance.Issuance] = field(default_factory=list)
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
            raise _Stop
        arbitration._remaining_ms(self.scope.deadline)

    def _executor(self) -> effects.PayloadIssuer:
        if self.issuer is None:
            self._admitting()
            self.issuer = effects.PayloadIssuer(self.scope, storage=self.qualification.storage, epoch_id=uuid4().hex, local=self.local)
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
            semantics.require_complete_on(conn, self.binding)
            page = retirement.retirement_page_on(conn, self.binding, cutoff=self.cutoff, after=self.cursor.retirement, limit=limit)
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
                except retirement.PayloadRetirementError:
                    # Quarantine may have arrived after discovery. Distinguish
                    # that durable refusal from any other retirement error.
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
        if len(page) == limit:
            self.more = True
        else:
            self.cursor = replace(self.cursor, retirement=None)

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
        with durable_transaction(
            self.db,
            transaction=opener,
            confirm=lambda conn: retirement.matches_retirement_on(conn, receipt),
        ) as conn:
            receipt = retirement.retire_on(conn, self.binding, candidate, token=token, retirement_id=uuid4().hex, actor_id=self.actor_id)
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
        q, m = quarantine.c, members.c
        with self.scope.transaction() as conn:
            ids = conn.scalars(
                select(q.original_event_id)
                .join(members, and_(m.namespace == q.namespace, m.sha256 == q.sha256))
                .where(m.namespace == self.binding.namespace, m.work_id == plan.work_id, q.clearance_event_id.is_(None))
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
        self.pages += 1
        return updated, reserved

    def _transfer(self, previous: issuance.Reservation) -> issuance.Reservation | None:
        """A committed pending permit needs authenticated D17 proof elsewhere."""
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
        else:
            self.remaining -= 1
        return current

    def _dispatch(self, reservation: issuance.Reservation) -> bool:
        self._admitting()
        issuer = self._executor()
        self.disposition_id = uuid4().hex
        self.request_id = uuid4().hex
        permit = issuer.issue(reservation, issuance_id=self.request_id)
        self._admitting()
        outcome = issuer.dispatch(permit)
        self._settle(self.scope, permit, outcome=outcome)
        # A definite failure is retained. No implicit resend under this epoch.
        return outcome.state is not PayloadPermitState.FAILED

    def _held(self, plan: closure.ClosurePlan) -> bool:
        """Visit at most one page of reservations, including blocked siblings."""
        after = self.cursor.after_sha256 if self.cursor.work_id == plan.work_id else None
        with self.scope.transaction() as conn:
            rows = issuance.held_reservations_on(conn, self.binding, work_id=plan.work_id, limit=self.policy.page_size, after_sha256=after)
        for row in rows:
            if not self.remaining:
                break
            self._admitting()
            if self._quarantine(plan):
                return True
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
                if not tail:
                    self.cursor = replace(self.cursor, work_id=None, after_sha256=None)
        return bool(remains)

    def _drive(self, plan: closure.ClosurePlan) -> None:
        owned: list[issuance.Reservation] = []
        while self.pages < self.policy.max_pages or (plan.state is PayloadWorkState.ADMITTED and owned):
            self._admitting()
            previous = plan.state
            if previous is PayloadWorkState.APPROVED and not self.remaining:
                break
            if previous is PayloadWorkState.ADMITTED:
                blocked = False
                for reservation in owned:
                    if self._quarantine(plan):
                        blocked = True
                        break
                    if not self._dispatch(reservation):
                        blocked = True
                owned.clear()
                if blocked or self._held(plan) or self.pages >= self.policy.max_pages:
                    break
            plan, reserved = self._page(plan)
            owned.extend(reserved)
            if plan.state is PayloadWorkState.COMPLETE:
                return
            if plan.state is PayloadWorkState.WITHDRAWN:
                self._quarantine(plan)
                self.withdrawn.append(plan.work_id)
                return
            if previous is PayloadWorkState.APPROVED and plan.state is previous and not reserved:
                self._quarantine(plan)
                break
            if previous is PayloadWorkState.ADMITTED and self._quarantine(plan):
                break
        self.pending.append(plan)
        self.more = True

    def _work(self) -> None:
        limit = min(self.policy.page_size, self.scope.batch_limit)
        with self.scope.transaction() as conn:
            page = discover_on(conn, self.binding, cutoff=self.cutoff, cursor=self.cursor, limit=limit)
        self.more |= page.has_more
        for prior in page.recovery:
            if not self.remaining or self.pages >= self.policy.max_pages:
                self.more = True
                return
            self._admitting()
            if prior.kind is PayloadWorkKind.PURGE:
                self._drive(self._recover(prior))
                # The next recovery seek must include this work until all
                # later siblings have been visited, even if its first request
                # is waiting for D17 evidence.
                if self.cursor.work_id == prior.work_id:
                    return
            self.cursor = replace(self.cursor, recovery=prior.cursor)
        if len(page.recovery) < limit:
            self.cursor = replace(self.cursor, recovery=None)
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
        if request.sent and outcome is None:
            self.unresolved.append(permit)
            self.close = CloseState.UNRESOLVED
            return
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
        def confirmed(conn: Connection) -> bool:
            return issuance.confirm_close_on(conn, joined.epoch, close_id=close_id)

        if self.close is CloseState.UNKNOWN:
            closed = False

            def recheck(conn: Connection) -> bool:
                nonlocal closed
                closed = confirmed(conn)
                return closed or issuance.confirm_epoch_on(conn, joined.epoch)

            with durable_transaction(self.db, transaction=scope.transaction, confirm=recheck):
                pass
            if closed:
                self.close = CloseState.CLOSED
                return
        self.close = CloseState.FAILED
        with durable_transaction(self.db, transaction=scope.transaction, confirm=confirmed) as conn:
            issuance.close_epoch_on(conn, self.binding, joined, close_id=close_id)
            # A pre-commit rollback is a known failed close. Once the
            # decision has returned, resolve an interrupted commit by ID.
            self.close = CloseState.UNKNOWN
        self.close = CloseState.CLOSED

    def _finish(self, scope: ArbitrationScope) -> None:
        self._release(scope)
        if self.issuer is None or self.joined is None or self.close_id is None:
            return
        if self.request_id is not None:
            request = self.joined.request(self.request_id)
            if request is not None:
                self._finish_request(scope, self.issuer, request)
                if self.close is CloseState.UNRESOLVED:
                    return
        self._close(scope, self.joined, self.close_id)

    def _join(self) -> None:
        if self.issuer is not None and self.joined is None:
            self.joined = self.issuer.join()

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
        if self.close is CloseState.NO_EPOCH:
            self.close = CloseState.FAILED

    def run(self, scope: ArbitrationScope) -> None:
        self.scope = scope
        self.remaining = scope.batch_limit
        self.local = self.qualification.qualify(scope)
        try:
            self._admitting()
            self._retire()
            self._admitting()
            self._work()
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

    def execute(self) -> PurgeProgress:
        deadline = monotonic() + self.policy.batch_seconds
        fallback = None
        waited = 0.0
        try:
            with arbitration.arbitrate(
                self.db, self.binding, LockMode.EXCLUSIVE, limits=self.policy.arbitration, deadline=deadline, owner_id=self.planner_id
            ) as scope:
                fallback, waited = scope.lock_report.fallback, scope.advisory_seconds
                self.run(scope)
        except (_Stop, PayloadDeadlineError):
            self.stopped = self.more = True
        except PayloadContentionError:
            self.contention = self.more = True
        except effects.EffectUnresolved:
            self.more = True
        except BaseException as primary:
            try:
                self._finish_after_yield()
            except Exception as cleanup:
                primary.add_note(f"Purge disposition needs verification after {type(cleanup).__name__}")
            raise
        self._finish_after_yield()
        return PurgeProgress(
            cursor=self.cursor,
            retirements=tuple(self.retired),
            dispositions=tuple(self.settled),
            unresolved=tuple(self.unresolved),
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
    require_no_active_transaction(db.engine)
    if type(qualification) is not PurgeQualification:
        raise PayloadBindingError("Missing explicit purge qualification")
    if type(policy) is not PurgePolicy or (cursor is not None and type(cursor) is not PurgeCursor):
        raise PayloadLedgerError("Expected bounded purge policy and continuation")
    if type(cutoff) is not datetime or cutoff.tzinfo is not UTC:
        raise PayloadLedgerError("Expected an immutable UTC purge cutoff")
    if type(actor_id) is not str or not 1 <= len(actor_id) <= 128 or "\x00" in actor_id:
        raise PayloadLedgerError("Expected a purge actor")
    if stop is not None and not isinstance(stop, Event):
        raise PayloadLedgerError("Expected a cooperative stop event")
    return _Batch(db, binding, qualification, policy, actor_id, cutoff, PurgeCursor() if cursor is None else cursor, stop).execute()
