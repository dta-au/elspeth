"""Private, holder-bound payload acquisition. A digest alone never grants a read."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import batched
from time import monotonic
from uuid import uuid4

from sqlalchemy import Connection, select

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_admission import ClaimRequest, PendingAttempt, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    PayloadAttemptError,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadRunMode,
    PayloadUnderRemovalError,
    _validate_id,
)
from elspeth.contracts.payload_policy import ArbitrationLimits, OperationDeadline, ReopenPolicy, deadline_end, own_work
from elspeth.contracts.payload_store import IntegrityError
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.journal import defer_journal_delivery
from elspeth.core.landscape.run_coordination_repository import verify_and_extend_leader_fence, verify_membership_fence
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, PayloadAttemptState, PayloadHolderState, PayloadProvisioningState
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import discrepancy, files, inline, liveness, removals
from elspeth.core.payload_ledger.admission import resolve_run_authority_on
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadContentionError, PayloadDeadlineError, _transaction, arbitrate
from elspeth.core.payload_ledger.attempts import abort_on, claim_on, matches_attempt_on, matches_attempts_on, matches_reads_on, seal_on
from elspeth.core.payload_ledger.authority import (
    PREPARATION_RELEASED,
    member_current_on,
    preparation_released_on,
    renew_staging_on,
    require_authority_on,
)
from elspeth.core.payload_ledger.durability import durable_phase
from elspeth.core.payload_ledger.liveness import LockMode, NestedAcquisitionError
from elspeth.core.payload_ledger.protection import PayloadFrozenError

_HOLD_PAGE = 100


@dataclass(frozen=True, slots=True)
class LedgerStore:
    """One staging reservation or active RUN. Never a bearer token or digest cache."""

    db: LandscapeDB
    binding: PayloadBinding
    authority: PayloadAuthority
    limits: ArbitrationLimits = field(kw_only=True)
    reopen_policy: ReopenPolicy = field(kw_only=True)
    max_members: int = field(kw_only=True)
    # An acquisition that brings no bytes may name more members.
    adopt_members: int = field(default=1, kw_only=True)
    prepared_permit: RunStartPermitBinding | None = field(default=None, kw_only=True)
    window_seconds: float = field(default=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, kw_only=True)
    open_operation_id: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.db, LandscapeDB)
            or not isinstance(self.binding, PayloadBinding)
            or not isinstance(self.authority, PayloadAuthority)
            or not isinstance(self.limits, ArbitrationLimits)
            or not isinstance(self.reopen_policy, ReopenPolicy)
            or type(self.max_members) is not int
            or self.max_members < 1
            or type(self.adopt_members) is not int
            or self.adopt_members < 1
        ):
            raise PayloadLedgerError("Expected a bound payload writer and explicit acquisition limits")
        if type(self.window_seconds) not in (int, float) or not 0 < self.window_seconds < math.inf:
            raise PayloadLedgerError("Expected a finite positive leader window")
        if self.prepared_permit is not None and (
            self.authority.token is None
            or type(self.prepared_permit) is not RunStartPermitBinding
            or self.prepared_permit.run_id != self.authority.token.run_id
        ):
            raise PayloadAuthorityError("Prepared payload access requires the matching RUN")

        if self.open_operation_id is not None:
            _validate_id(self.open_operation_id, 64)
            if self.authority.token is None:
                raise PayloadAuthorityError("Operation outputs require an active RUN")

    @property
    def staging(self) -> inline.StagedMap:
        """This process's deferred attempts on this database and root, shared by every writer bound to them."""
        return inline.staging_of(self.db, self.binding)

    def _authorize(self, conn: Connection, *, admitting: bool = False) -> None:
        """The first deciding DML on an active RUN fences its own worker scope."""
        if self.authority.member_token is not None:
            verify_membership_fence(conn, member_token=self.authority.member_token, verb="payload_acquisition")
            require_authority_on(conn, self.binding, self.authority)
            return
        token = self.authority.token
        if token is not None:
            verify_and_extend_leader_fence(conn, token=token, window_seconds=self.window_seconds, verb="payload_acquisition")
            if admitting and self.open_operation_id is not None:
                # Lock the operation after the seat and before the namespace.
                # Receipt verification happens later. The owning transaction
                # still compares and completes the open operation atomically.
                op = operations.c
                current = conn.scalar(
                    select(op.operation_id)
                    .where(op.operation_id == self.open_operation_id, op.run_id == token.run_id, op.status == "open")
                    .with_for_update()
                )
                if current != self.open_operation_id:
                    raise PayloadAuthorityError("Output acquisition requires the RUN's open operation")
            actual = resolve_run_authority_on(conn, self.binding, token=token, prepared_permit=self.prepared_permit)
            if actual != self.authority:
                raise PayloadAuthorityError("RUN authority changed before payload acquisition")
        else:
            renew_staging_on(conn, self.binding, self.authority)
            if not self._current_on(conn):
                raise PayloadAuthorityError("Payload acquisition requires a live staging reservation")

    def _current_on(self, conn: Connection) -> bool:
        """Sample current authority on readback, without taking a new seat."""
        if self.authority.member_token is not None:
            return member_current_on(conn, self.binding, self.authority)
        h = holders.c
        key = self.authority.holder
        identity = select(h.generation).where(
            h.namespace == self.binding.namespace,
            h.kind == key.kind,
            h.holder_id == key.holder_id,
            h.generation == key.generation,
            h.reservation_id == self.authority.reservation_id,
        )
        token = self.authority.token
        if token is None:
            live = identity.where(
                h.state == PayloadHolderState.STAGING,
                h.owner_id == self.authority.worker_id,
                h.expire_unadmitted.is_(self.authority.expire_unadmitted),
            )
            if key.kind is PayloadHolderKind.RUN:
                # A staged RUN is held until it is retired. Its end only says when a purge may do that.
                live = live.where(~select(runs.c.run_id).where(runs.c.run_id == key.holder_id).exists())
            else:
                live = live.where(h.expires_at > read_landscape_decision_time(conn))
        else:
            r, seat, worker, permit = runs.c, seats.c, workers.c, permits.c
            live = (
                identity.join(runs, (r.run_id == h.holder_id) & (r.payload_holder_kind == h.kind) & (r.payload_generation == h.generation))
                .join(seats, seat.run_id == r.run_id)
                .join(workers, (worker.run_id == r.run_id) & (worker.worker_id == seat.leader_worker_id))
                .where(
                    h.state == PayloadHolderState.ACTIVE,
                    h.expires_at.is_(None),
                    r.payload_mode == PayloadRunMode.RUNNABLE,
                    r.status == RunStatus.RUNNING,
                    r.completed_at.is_(None),
                    r.payloads_purged_at.is_(None),
                    seat.leader_epoch == token.leader_epoch,
                    seat.leader_worker_id == token.worker_id,
                    worker.role == "leader",
                    worker.status == "active",
                )
            )
            prepared = select(permit.run_id).where(permit.run_id == token.run_id, permit.state == RunStartAdmissionState.PREPARED)
            if self.prepared_permit is None:
                live = live.where(~prepared.exists())
            else:
                expected = self.prepared_permit
                live = live.where(
                    prepared.where(
                        permit.permit_id == expected.permit_id,
                        permit.permit_epoch == expected.permit_epoch,
                        permit.subject_hash == expected.subject_hash,
                    ).exists()
                )
        return conn.scalar(live) == key.generation

    def _matches(self, conn: Connection, attempt: PendingAttempt | SealedAttempt) -> bool:
        return attempt.authority == self.authority and matches_attempt_on(conn, self.binding, attempt) and self._current_on(conn)

    @property
    def _most_members(self) -> int:
        return max(self.max_members, self.adopt_members)

    def acquire(self, content: bytes, *, deadline: float, deferred: bool = False) -> SealedAttempt:
        return self.acquire_many(supplied=(content,), adopt=(), deadline=deadline, deferred=deferred)

    def adopt(self, sha256: str, *, deadline: float, deferred: bool = False) -> SealedAttempt:
        return self.acquire_many(supplied=(), adopt=(sha256,), deadline=deadline, deferred=deferred)

    def acquire_many(
        self, *, supplied: tuple[bytes, ...], adopt: tuple[str, ...], deadline: float, deferred: bool = False
    ) -> SealedAttempt:
        """Claim the complete bounded manifest once before verifying any member.

        ``deferred`` lets an executing RUN return a verified seal that its
        owner's transaction registers beside the publication. The caller must
        publish, hold or read through this writer for the seal to gain a claim.

        Content that retention is removing is waited for, however long the
        removal works. The time until ``deadline`` then starts again.
        """
        require_no_active_transaction(self.db.engine)
        if type(supplied) is not tuple or type(adopt) is not tuple:
            raise PayloadAttemptError("Expected a nonempty bounded payload acquisition")
        if not 1 <= len(supplied) + len(adopt) <= (self.max_members if supplied else self._most_members):
            raise PayloadAttemptError("Expected a nonempty bounded payload acquisition")
        contents: dict[str, bytes | None] = {}
        for key in adopt:
            contents[ClaimRequest(key, False).sha256] = None
        for payload in supplied:
            if type(payload) is not bytes:
                raise PayloadAttemptError("Expected immutable payload bytes")
            key = hashlib.sha256(payload).hexdigest()
            if key in contents and contents[key] != payload:
                raise PayloadAttemptError("Conflicting payload supply declarations")
            contents[key] = payload
        budget = max(0.0, deadline_end(deadline) - monotonic())
        while True:
            try:
                return self._acquire(contents, deadline=deadline, deferred=deferred)
            except (PayloadUnderRemovalError, PayloadFrozenError):
                # The refusal came before the claim, so nothing is held while waiting.
                removals.wait_for_removal(self, tuple(contents), period=budget)
            deadline = OperationDeadline(monotonic() + budget)

    def acquire_each(self, pages: Iterable[Mapping[str, bytes]], *, deadline: Callable[[], float]) -> dict[str, SealedAttempt]:
        """Acquire each payload as a deferred attempt of its own, with the ledger read and the directories synced for many at once.

        The caller acquires a payload that the answer leaves out with ``acquire``.
        """
        require_no_active_transaction(self.db.engine)
        return inline.stage_each(self, map(self._own_digests, pages), deadline=deadline)

    @staticmethod
    def _own_digests(contents: Mapping[str, bytes]) -> Mapping[str, bytes]:
        if any(type(payload) is not bytes or hashlib.sha256(payload).hexdigest() != key for key, payload in contents.items()):
            raise PayloadAttemptError("Expected immutable payload bytes under their own digests")
        return contents

    def _acquire(self, contents: dict[str, bytes | None], *, deadline: float, deferred: bool) -> SealedAttempt:
        requests = tuple(ClaimRequest(key, content is not None) for key, content in contents.items())
        # Whatever staging cannot prove takes the protocol below, which also names every refusal.
        staged = inline.stage(self, contents, deadline=deadline, deferred=deferred)
        if staged is not None:
            return staged
        with arbitrate(self.db, self.binding, LockMode.SHARED, limits=self.limits, deadline=deadline) as scope:
            observations: dict[str, files.PayloadObservation] = {}
            # Each phase is one durable transaction keyed by its attempt. A
            # lock wait, time limit or lost connection before its COMMIT
            # repeats only that phase. A failure at COMMIT is decided by the
            # confirmation read inside the phase and is never repeated.
            while True:
                pending = self._claim(scope, requests, deadline)
                # The claim is committed. Only its seal or abort can settle
                # it, so these do not inherit what the claim left of the budget.
                completing = scope.completion_deadline()
                verified: list[VerifiedMember] = []
                repairs: list[files.VerifiedRepair] = []
                misses: dict[str, files.PayloadObservation] = {}
                first_miss: files.MissingPayloadError | files.PayloadUnavailableError | None = None
                try:
                    with own_work(completing, deadline):
                        for member in pending.members:
                            key = member.sha256
                            data = contents[key]
                            policy = self._reopen(completing)
                            if key in observations:
                                if data is None:
                                    raise PayloadAttemptError("Cannot repair a borrowed payload")
                                observation = observations[key]
                                if observation.kind is files.MissKind.VISIBILITY:
                                    verified.append(
                                        files.install_again(
                                            self.binding, pending, member, content=data, observation=observation, policy=policy
                                        )
                                    )
                                    continue
                                repair = files.repair_member(
                                    self.binding,
                                    pending,
                                    member,
                                    content=data,
                                    observation=observation,
                                    event_id=observation.event_id,
                                    policy=policy,
                                )
                                repairs.append(repair)
                                verified.append(repair.verified)
                                continue
                            try:
                                verified.append(files.verify_member(self.binding, pending, member, content=data, policy=policy))
                            except (files.MissingPayloadError, files.PayloadUnavailableError) as exc:
                                if exc.observation is None:
                                    raise
                                misses[key] = exc.observation
                                if first_miss is None:
                                    first_miss = exc
                except (PayloadLedgerError, IntegrityError) as failure:
                    try:
                        self._abort(scope, pending, tuple(misses.values()), completing)
                    except (PayloadDeadlineError, PayloadContentionError) as late:
                        # The failure that ended the acquisition is the one to report.
                        failure.add_note(
                            f"The pending attempt could not be invalidated in time ({type(late).__name__}). "
                            "It stays pending and a later acquisition claims anew."
                        )
                        raise failure from late
                    raise
                if first_miss is None:
                    return self._seal(scope, pending, tuple(verified), observations, repairs, completing)
                # The abort has the budget of the completion, not of the next claim.
                with own_work(deadline):
                    self._abort(scope, pending, tuple(misses.values()), completing)
                # At most one fresh attempt. A second miss or an unsupplied
                # member cannot authorize a further installation.
                if observations or any(contents[key] is None for key in misses):
                    raise first_miss
                observations = misses

    def _reopen(self, deadline: float) -> ReopenPolicy:
        remaining = deadline_end(deadline) - monotonic()
        if remaining <= 0:
            raise PayloadDeadlineError("Payload acquisition budget exhausted before verification")
        return replace(self.reopen_policy, budget_seconds=min(remaining, self.reopen_policy.budget_seconds))

    def _claim(self, scope: ArbitrationScope, requests: tuple[ClaimRequest, ...], deadline: float) -> PendingAttempt:
        def claim(conn: Connection) -> PendingAttempt:
            return claim_on(conn, self.binding, self.authority, attempt_id=uuid4().hex, members=requests)

        return durable_phase(
            self.db,
            deadline,
            "claim",
            transaction=partial(scope.transaction, before_binding=partial(self._authorize, admitting=True)),
            body=claim,
            confirm=self._matches,
        )

    def _seal(
        self,
        scope: ArbitrationScope,
        pending: PendingAttempt,
        verified: tuple[VerifiedMember, ...],
        observations: dict[str, files.PayloadObservation],
        repairs: list[files.VerifiedRepair],
        completing: float,
    ) -> SealedAttempt:
        def seal(conn: Connection) -> SealedAttempt:
            sealed = seal_on(conn, self.binding, pending, verified=verified)
            for proof in repairs:
                discrepancy.record_repair_on(conn, self.binding, observations[proof.verified.sha256], sealed, proof=proof)
            return sealed

        def committed(conn: Connection, sealed: SealedAttempt) -> bool:
            return self._matches(conn, sealed) and all(
                discrepancy.matches_repair_on(conn, self.binding, observations[proof.verified.sha256], sealed, proof=proof)
                for proof in repairs
            )

        return durable_phase(
            self.db,
            completing,
            "seal",
            transaction=partial(scope.transaction, before_binding=self._authorize, completing=completing),
            body=seal,
            confirm=committed,
        )

    def _abort(
        self, scope: ArbitrationScope, pending: PendingAttempt, observations: tuple[files.PayloadObservation, ...], completing: float
    ) -> None:
        def abort(conn: Connection) -> str:
            # Each attempt at the abort is named anew, so a confirmation can match only its own.
            disposition = uuid4().hex
            for item in observations:
                discrepancy.observe_on(conn, self.binding, pending, item)
            abort_on(conn, self.binding, pending, disposition_id=disposition)
            return disposition

        def committed(conn: Connection, disposition: str) -> bool:
            a, h, n = attempts.c, holders.c, namespaces.c
            key = self.authority.holder
            aborted = conn.scalar(
                select(a.disposition_id)
                .join_from(attempts, holders, (a.kind == h.kind) & (a.holder_id == h.holder_id) & (a.generation == h.generation))
                .join(namespaces, h.namespace == n.namespace)
                .where(
                    n.schema_epoch == SQLITE_SCHEMA_EPOCH,
                    n.state == PayloadProvisioningState.READY,
                    n.store_id == self.binding.store_id,
                    n.root_id == self.binding.root_id,
                    h.namespace == a.namespace,
                    h.reservation_id == self.authority.reservation_id,
                    a.namespace == self.binding.namespace,
                    a.attempt_id == pending.attempt_id,
                    a.kind == key.kind,
                    a.holder_id == key.holder_id,
                    a.generation == key.generation,
                    a.worker_id == self.authority.worker_id,
                    a.seat_epoch == self.authority.seat_epoch,
                    a.state == PayloadAttemptState.INVALIDATED,
                    a.disposition_id == disposition,
                )
            )
            return aborted == disposition and all(discrepancy.matches_observation_on(conn, self.binding, item) for item in observations)

        durable_phase(
            self.db,
            completing,
            "abort",
            transaction=partial(scope.transaction, before_binding=self._authorize, completing=completing),
            body=abort,
            confirm=committed,
        )

    def _check_hold(self, sealed: SealedAttempt, *, staged_file_only: bool = False) -> None:
        self.check_holds((sealed,), staged_file_only=staged_file_only)

    def check_holds(self, seals: Collection[SealedAttempt], *, staged_file_only: bool = False) -> None:
        """Prove that every one of these seals is live now with all its members, with one read for a page of them."""
        recorded = self._recorded(seals, staged_file_only=staged_file_only)
        for page in batched(recorded.values(), _HOLD_PAGE, strict=False):
            with self.db.read_only_connection() as conn:
                self._require_live_on(conn, matches_attempts_on(conn, self.binding, page))

    def check_reads(self, reads: Mapping[str, SealedAttempt]) -> None:
        """Prove that payloads that were read are held now, each named with its seal, with one read for a page of them."""
        recorded = self._recorded(reads.values())
        for page in batched(((key, sealed) for key, sealed in reads.items() if sealed.attempt_id in recorded), _HOLD_PAGE, strict=False):
            with self.db.read_only_connection() as conn:
                self._require_live_on(conn, matches_reads_on(conn, self.binding, dict(page)))

    def _recorded(self, seals: Collection[SealedAttempt], *, staged_file_only: bool = False) -> dict[str, SealedAttempt]:
        """The distinct seals that only their records can prove. A staged one proves itself here."""
        distinct = {sealed.attempt_id: sealed for sealed in seals}
        if any(distinct[sealed.attempt_id] != sealed or sealed.authority != self.authority for sealed in seals):
            raise PayloadAttemptError("No matching live payload seal")
        return {
            attempt_id: sealed
            for attempt_id, sealed in distinct.items()
            if not inline.check_hold(self, sealed, staged_file_only=staged_file_only)
        }

    def _require_live_on(self, conn: Connection, matched: bool) -> None:
        if not matched or not self._current_on(conn):
            released = preparation_released_on(conn, self.authority)
            raise PayloadAttemptError(PREPARATION_RELEASED if released else "No matching live payload seal")

    def read_held(self, sealed: SealedAttempt, sha256: str, *, max_bytes: int | None = None, checked_later: bool = False) -> bytes | None:
        """Read under an independently confirmed hold. Never acquire a file lock here.

        One check after the read is enough. A hold that has ended never comes
        back, so a hold that is live after the read was live throughout it,
        and no removal can have touched the file. The bytes are also compared
        with the digest and the sealed receipt. A read that fails is judged
        only after the same check, so content that was given up between two
        steps ends with that reason and never as a miss. The check looks at
        the records of the member that was read, not at those of the others.

        ``checked_later`` leaves the check of a read that succeeded to the
        caller, which makes it once for a page of reads with ``check_reads``.
        """
        require_no_active_transaction(self.db.engine)
        if liveness._active.get():
            raise NestedAcquisitionError("held read inside a payload acquisition")
        if not isinstance(sealed, SealedAttempt) or len(sealed.members) > self._most_members or type(sha256) is not str:
            raise PayloadAttemptError("Expected a bounded sealed payload attempt")
        member = next((item for item in sealed.members if item.sha256 == sha256), None)
        if member is None:
            raise PayloadAttemptError("Digest is not a member of the supplied payload seal")
        try:
            content = files.read_held(self.binding, member, policy=self.reopen_policy, max_bytes=max_bytes)
        except (files.MissingPayloadError, files.PayloadUnavailableError) as exc:
            self.check_reads({sha256: sealed})
            if exc.observation is not None and inline.protect(self, sealed):
                self._record_miss(sealed, exc.observation)
            raise
        except IntegrityError:
            self.check_reads({sha256: sealed})
            raise
        if not checked_later:
            self.check_reads({sha256: sealed})
        return content

    def _record_miss(self, sealed: SealedAttempt, observation: files.PayloadObservation) -> None:
        deadline = OperationDeadline(monotonic() + self.limits.statement_timeout_ms / 1000)
        with defer_journal_delivery(self.db.engine):
            self._save_miss(sealed, observation, deadline)

    def _save_miss(self, sealed: SealedAttempt, observation: files.PayloadObservation, deadline: OperationDeadline) -> None:
        def record(conn: Connection) -> None:
            self._authorize(conn)
            discrepancy.observe_on(conn, self.binding, sealed, observation)

        def recorded(conn: Connection, _done: None) -> bool:
            return discrepancy.matches_observation_on(conn, self.binding, observation)

        durable_phase(
            self.db,
            deadline,
            "settle",
            transaction=partial(_transaction, self.db, self.limits, deadline),
            body=record,
            confirm=recorded,
        )
