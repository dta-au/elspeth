"""Run-local payload access, staged before preflight and fenced after admission.

An in-memory reference locates an exact seal. Every use checks the durable
holder and attempt again. The business writer publishes the frozen receipt
on its own connection and can match that same receipt after a lost reply.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from itertools import batched
from pathlib import Path
from threading import RLock, local
from time import monotonic
from uuid import uuid4

from sqlalchemy import Connection, select
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.payload_admission import PayloadAdmissionError, RunPayloadAdmission, SealedAttempt
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyManifest
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAttemptError,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadPublicationError,
    PayloadRunMode,
    PayloadUnregisteredError,
    PinMember,
    UsePin,
    _check_digest,
    _check_version,
    _validate_id,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.journal_payloads import JournalHold
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadDigestState, PayloadHolderState, PayloadProvisioningState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import run_attributions_table as attributions
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files, inline
from elspeth.core.payload_ledger.admission import (
    _check_manifest,
    matches_admission_on,
    resolve_run_authority_on,
    run_header_publication_keys,
)
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError, PhaseWaits, _transaction
from elspeth.core.payload_ledger.attempts import require_holder_attempt_dispositions_on, require_seal_on, require_seals_on
from elspeth.core.payload_ledger.authority import require_authority_on, reserve_holder_on, retire_staging_on
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.inherited_roles import inherited_members_on, source_roles_on
from elspeth.core.payload_ledger.liveness import _verify_identity
from elspeth.core.payload_ledger.pins import lock_source_and_target_on, require_source_pin_page_on
from elspeth.core.payload_ledger.protection import has_live_sources_on
from elspeth.core.payload_ledger.provisioning import _open_root, _owned_fd, _read_registration_on, provision_payload_root
from elspeth.core.payload_ledger.publication import (
    PUBLICATION_RECEIPT_PAGE_SIZE,
    PublicationReceipt,
    SourceLoadDeclaration,
    matches_publication_on,
    prepare_receipt,
    publish_on,
    publish_receipt_page_on,
    require_derived_receipt,
    require_prior_publication_on,
    require_prior_publication_page_on,
)
from elspeth.core.payload_ledger.store import LedgerStore

# One statement or transaction names at most this many payloads.
_ROLE_PAGE = 100
# Payloads of one write whose contents are held in memory and staged together.
_ACQUIRE_PAGE = 100


def _policy(db: LandscapeDB, policy: RunPayloadPolicy | None) -> RunPayloadPolicy:
    if not isinstance(db, LandscapeDB) or (policy is not None and not isinstance(policy, RunPayloadPolicy)):
        raise PayloadLedgerError("Expected a Landscape database and payload runtime policy")
    require_no_active_transaction(db.engine)
    return RunPayloadPolicy() if policy is None else policy


@dataclass(frozen=True, slots=True)
class RunPayloadRequest:
    """Retain before attempting admission to retry the same reservation."""

    run_id: str
    owner_id: str
    request_id: str
    expires_at: datetime

    def __post_init__(self) -> None:
        _validate_id(self.run_id, 64)
        _validate_id(self.owner_id, 128)
        _validate_id(self.request_id, 128)
        if type(self.expires_at) is not datetime or self.expires_at.utcoffset() != timedelta(0):
            raise PayloadAuthorityError("Expected a UTC staging deadline")

    @classmethod
    def create(cls, db: LandscapeDB, *, run_id: str, policy: RunPayloadPolicy | None = None) -> RunPayloadRequest:
        limits = _policy(db, policy)
        with _transaction(db, limits.limits, limits.deadline(), read_only=True) as conn:
            expires_at = read_landscape_decision_time(conn) + limits.staging_duration
        return cls(run_id, uuid4().hex, uuid4().hex, expires_at)

    def matches_on(self, conn: Connection, ledger: LedgerStore) -> bool:
        h = holders.c
        reservation = conn.scalar(
            select(h.reservation_id).where(
                h.namespace == ledger.binding.namespace,
                h.kind == PayloadHolderKind.RUN,
                h.holder_id == self.run_id,
                h.generation == ledger.authority.holder.generation,
                h.owner_id == self.owner_id,
                h.request_id == self.request_id,
                h.state == PayloadHolderState.STAGING,
                h.reserved_until == self.expires_at,
                h.expires_at >= self.expires_at,
                h.expire_unadmitted.is_(ledger.authority.expire_unadmitted),
            )
        )
        return reservation == ledger.authority.reservation_id and _registered_on(conn, ledger.binding) and ledger._current_on(conn)


def _ledger(
    db: LandscapeDB,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    policy: RunPayloadPolicy,
    prepared_permit: RunStartPermitBinding | None = None,
) -> LedgerStore:
    return LedgerStore(
        db,
        binding,
        authority,
        limits=policy.limits,
        reopen_policy=policy.reopen_policy,
        max_members=policy.max_members,
        adopt_members=policy.adopt_members,
        prepared_permit=prepared_permit,
        window_seconds=policy.window_seconds,
    )


def _adoption_pages(digests: Sequence[str], binding: PayloadBinding, policy: RunPayloadPolicy) -> Iterator[slice]:
    """Cut payloads that are stored already into operations, in their order.

    The caller takes over each page before it asks for the next one. A page
    that took long is followed by a smaller one, so that a slow disk or
    database means more pages and not a page that runs out of time.
    """
    most, start = max(policy.max_members, policy.adopt_members), 0
    count = min(policy.max_members, most)
    while start < len(digests):
        end, size = start, 0
        while end < min(start + count, len(digests)):
            size += files.content_bytes(binding, digests[end])
            if end > start and size > policy.adopt_bytes:
                break
            end += 1
        began = monotonic()
        yield slice(start, end)
        slow = monotonic() - began >= policy.operation_seconds / 4
        count = max(1, (end - start) // 2) if slow else min(most, count * 2)
        start = end


def _registered_on(conn: Connection, binding: PayloadBinding) -> bool:
    row = _read_registration_on(conn, binding.namespace).row
    return (
        row is not None
        and row.state is PayloadProvisioningState.READY
        and row.identity.store_id == binding.store_id
        and row.identity.namespace == binding.namespace
        and row.identity.root_id == binding.root_id
    )


def _verify_root(binding: PayloadBinding) -> None:
    if not isinstance(binding, PayloadBinding):
        raise PayloadAuthorityError("Expected an exact payload root binding")
    root_fd = _open_root(binding.root)
    with _owned_fd(root_fd):
        _verify_identity(root_fd, binding)


@dataclass(slots=True)
class _Receipts:
    """Locators only. Never consult before the transaction ownership check."""

    lock: RLock = field(default_factory=RLock)
    by_digest: dict[str, SealedAttempt] = field(default_factory=dict)
    readable: set[str] = field(default_factory=set)
    roles: dict[tuple[str, str], PayloadAssociation] = field(default_factory=dict)

    def remember(self, sealed: SealedAttempt, *, supplied: Collection[str] = ()) -> None:
        with self.lock:
            for member in sealed.members:
                self.by_digest[member.sha256] = sealed
            self.readable.update(supplied)

    def associate(self, association: PayloadAssociation) -> None:
        key = association.field_name, association.sha256
        if key not in self.roles or association.critical:
            self.roles[key] = association


class _Reads(local):
    """What the current thread has read in an open page and not yet checked."""

    page: dict[str, SealedAttempt] | None = None


def _pinned(pin: UsePin, ref: str) -> PinMember | None:
    index = bisect_left(pin.members, ref, key=lambda item: item.sha256)
    return pin.members[index] if index < len(pin.members) and pin.members[index].sha256 == ref else None


@dataclass(frozen=True, slots=True)
class RunPayloadPublication:
    """Immutable publication inputs, including exact proof for commit readback."""

    _ledger: LedgerStore
    seals: tuple[SealedAttempt, ...]
    receipt: PublicationReceipt

    def _require_active_on(self, conn: Connection) -> None:
        ledger = self._ledger
        token = ledger.authority.token
        if conn.engine is not ledger.db.engine or not ledger.authority.active_run:
            raise PayloadAuthorityError("Expected the active RUN's Landscape connection")
        if token is None:
            require_authority_on(conn, ledger.binding, ledger.authority)
            return
        actual = resolve_run_authority_on(conn, ledger.binding, token=token, prepared_permit=ledger.prepared_permit)
        if actual != ledger.authority:
            raise PayloadAuthorityError("Unexpected RUN authority for publication")

    def _inline(self, conn: Connection) -> bool:
        """An executing RUN proves its authority and seals with the inline checks, not the two-phase ones."""
        ledger = self._ledger
        return conn.engine is ledger.db.engine and ledger.authority.active_run and ledger.prepared_permit is None

    def validate_on(self, conn: Connection) -> None:
        """Validate fresh authority and proof for a caller reusing an immutable earlier publication. Writes nothing."""
        self._validated_on(conn)

    def _validated_on(self, conn: Connection) -> inline.Decision | None:
        inline_checks = self._inline(conn)
        if inline_checks:
            inline.prove_on(conn, self._ledger)
        else:
            self._require_active_on(conn)
        receipt = self.receipt
        expected = prepare_receipt(
            self._ledger.binding,
            self._ledger.authority,
            publication_id=receipt.publication_id,
            operation_id=receipt.operation_id,
            owner_table=receipt.owner_table,
            owner_key=receipt.owner_key,
            seals=self.seals,
            associations=receipt.associations,
            source_load=receipt.source_load,
        )
        if expected != receipt:
            raise PayloadPublicationError("Unexpected RUN publication proof")
        if inline_checks:
            return _decide_page_on(conn, (self,))
        for seal in self.seals:
            require_seal_on(conn, self._ledger.binding, seal)
        return None

    def publish_on(self, conn: Connection) -> PublicationReceipt:
        """Run inside the caller's fenced business transaction, without byte I/O."""
        ledger = self._ledger
        receipt = self.receipt
        if self._inline(conn):
            publish_page_on(conn, (self,))
            return receipt
        self._require_active_on(conn)
        return publish_on(
            conn,
            ledger.binding,
            ledger.authority,
            publication_id=receipt.publication_id,
            operation_id=receipt.operation_id,
            owner_table=receipt.owner_table,
            owner_key=receipt.owner_key,
            seals=self.seals,
            associations=receipt.associations,
            source_load=receipt.source_load,
            expected_receipt=receipt,
        )

    def matches_on(self, conn: Connection) -> bool:
        return conn.engine is self._ledger.db.engine and matches_publication_on(conn, self.receipt)

    def require_prior_on(self, conn: Connection) -> None:
        """Validate a cold retry without replacing the original publication."""
        decision = self._validated_on(conn)
        if decision is not None:
            # The retrying writer keeps its own registered attempt on the bytes it has just verified.
            inline.record_on(conn, decision, ())
        require_prior_publication_on(conn, self.receipt)


def _derived(page: Sequence[RunPayloadPublication]) -> LedgerStore:
    """A page proves its authority once, so all of it comes from one writer, whose seals give each receipt."""
    if not page or any(type(publication) is not RunPayloadPublication for publication in page):
        raise PayloadPublicationError("Expected a page of RUN publications")
    ledger = page[0]._ledger
    if any(publication._ledger is not ledger for publication in page):
        raise PayloadAuthorityError("Expected publications of one payload writer")
    for publication in page:
        require_derived_receipt(publication.receipt, ledger.binding, ledger.authority, publication.seals)
    return ledger


def _read_pages(page: Sequence[RunPayloadPublication]) -> Iterator[tuple[RunPayloadPublication, ...]]:
    """Split a page so that one read names a bounded number of payloads. A single publication is never split."""
    part: list[RunPayloadPublication] = []
    named = 0
    for publication in page:
        members = sum(len(seal.members) for seal in publication.seals)
        if part and named + members > PUBLICATION_RECEIPT_PAGE_SIZE:
            yield tuple(part)
            part, named = [], 0
        part.append(publication)
        named += members
    yield tuple(part)


def _decide_page_on(conn: Connection, page: Sequence[RunPayloadPublication]) -> inline.Decision:
    """Prove the writer's authority and check every seal of the page, each once. Nothing is written."""
    ledger = page[0]._ledger
    seals = {seal.attempt_id: seal for publication in page for seal in publication.seals}
    if any(seals[seal.attempt_id] != seal for publication in page for seal in publication.seals):
        raise PayloadAttemptError("Payload seal does not match acquisition")
    decision, unknown = inline.decide_on(conn, ledger, seals.values(), tuple(publication.receipt for publication in page))
    if unknown:
        require_seals_on(conn, ledger.binding, ledger.authority, unknown)
    return decision


def publish_page_on(conn: Connection, page: Sequence[RunPayloadPublication]) -> None:
    """Publish a bounded page of an executing RUN inside the caller's fenced transaction.

    The checks are those of one publication. The transaction keeps the locks that prove the
    writer's authority, so one proof covers the page. What the seals still lack is registered
    with the publications, as one group for each read.
    """
    ledger = _derived(page)
    for part in _read_pages(page):
        decision = _decide_page_on(conn, part)
        receipts = tuple(publication.receipt for publication in part)
        inline.record_on(conn, decision, () if decision.prior else receipts)
        if decision.prior:
            # Each earlier publication is compared exactly, and what the part adds is written there.
            publish_receipt_page_on(
                conn, ledger.binding, ledger.authority, tuple((publication.receipt, publication.seals) for publication in part)
            )


def require_prior_page_on(conn: Connection, page: Sequence[RunPayloadPublication]) -> None:
    """Validate a cold retry of a bounded page without replacing any original publication."""
    _derived(page)
    for part in _read_pages(page):
        # The retrying writer keeps its own registered attempts on the bytes it has just verified.
        inline.record_on(conn, _decide_page_on(conn, part), ())
        require_prior_publication_page_on(conn, tuple(publication.receipt for publication in part))


@dataclass(frozen=True, slots=True, eq=False)
class RunPayloadStore:
    """A payload port bound to one reservation, leader seat, membership or claimed item."""

    _ledger: LedgerStore
    _policy: RunPayloadPolicy
    _source_pin: UsePin | None = None
    dependencies: PayloadDependencyPlan | None = field(default=None, kw_only=True)
    _receipts: _Receipts = field(default_factory=_Receipts, kw_only=True, repr=False)
    _reads: _Reads = field(default_factory=_Reads, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self._ledger, LedgerStore)
            or self.authority.holder.kind is not PayloadHolderKind.RUN
            or not isinstance(self._policy, RunPayloadPolicy)
            or (self.dependencies is not None and not isinstance(self.dependencies, PayloadDependencyPlan))
        ):
            raise PayloadAuthorityError("Expected a RUN payload store")

    @property
    def db(self) -> LandscapeDB:
        return self._ledger.db

    @property
    def policy(self) -> RunPayloadPolicy:
        return self._policy

    @property
    def authority(self) -> PayloadAuthority:
        return self._ledger.authority

    @property
    def binding(self) -> PayloadBinding:
        return self._ledger.binding

    @property
    def run_id(self) -> str:
        return self.authority.holder.holder_id

    @classmethod
    def resume(
        cls,
        db: LandscapeDB,
        *,
        binding: PayloadBinding,
        token: CoordinationToken,
        prepared_permit: RunStartPermitBinding | None = None,
        policy: RunPayloadPolicy | None = None,
        dependencies: PayloadDependencyPlan | None = None,
    ) -> RunPayloadStore:
        """Rebind an already promoted RUN, without restaging or inheriting old receipts."""
        effective = _policy(db, policy)
        _verify_root(binding)
        with fenced_leader_transaction(db.engine, token=token, window_seconds=effective.window_seconds, verb="payload_resume") as conn:
            authority = resolve_run_authority_on(conn, binding, token=token, prepared_permit=prepared_permit)
        return cls(_ledger(db, binding, authority, effective, prepared_permit), effective, dependencies=dependencies)

    def store(self, content: bytes) -> str:
        return self.store_as(content, field_name="preflight", critical=True)

    def store_as(self, content: bytes, *, field_name: str, critical: bool) -> str:
        """Seal first. Only staging associates fields with the future RUN header."""
        require_no_active_transaction(self.db.engine)
        if type(content) is not bytes:
            raise TypeError("Expected bytes for payload storage")
        key = sha256(content).hexdigest()
        association = PayloadAssociation(field_name, key, critical)
        if self.authority.active_run:
            self._receipts.remember(self._ledger.acquire(content, deadline=self._policy.deadline(), deferred=True), supplied=(key,))
            return key
        # A staged digest can occur under multiple roles. Promotion must
        # cover every staged attempt and exactly one seal per digest.
        with self._receipts.lock:
            if key in self._receipts.by_digest:
                if self.retrieve(key) != content:
                    raise IntegrityError("Staged payload differs from the supplied bytes")
            else:
                self._receipts.remember(self._ledger.acquire(content, deadline=self._policy.deadline()), supplied=(key,))
            self._receipts.associate(association)
        return key

    def settle_staged(self) -> tuple[int, int]:
        """Register what this process staged for this RUN and no transaction has registered yet.

        For an orderly end of the process's work on the RUN, while its authority still holds.
        Returns the number registered and the number forgotten.
        """
        require_no_active_transaction(self.db.engine)
        return inline.settle_held(self._ledger, deadline=self._policy.deadline)

    def _unheld(self, key: str) -> None:
        """Only an authoritative absence can become a miss on this port."""
        inline.settle_naming(self._ledger, (key,), deadline=self._policy.deadline())

        def require_present(conn: Connection) -> None:
            self._ledger._authorize(conn)
            state = conn.scalar(select(digests.c.state).where(digests.c.namespace == self.binding.namespace, digests.c.sha256 == key))
            absent = state is None or state == PayloadDigestState.DELETED
            if absent and not has_live_sources_on(conn, self.binding, (key,)):
                raise PayloadNotFoundError(key)

        self._check(self._policy.deadline(), require_present)
        raise PayloadAuthorityError("No verified payload hold for this RUN")

    def _check[T](self, deadline: float, ledger_step: Callable[[Connection], T]) -> T:
        """Take the locks of one check, and take them again in a new transaction after a wait. It writes at most a later end."""
        with PhaseWaits(self.db, deadline, "check") as waits:
            while True:
                try:
                    with _transaction(self.db, self._policy.limits, deadline) as conn:
                        return ledger_step(conn)
                except (PayloadDeadlineError, PayloadContentionError, DBAPIError) as exc:
                    waits.absorb(exc)

    def _check_pin(self, pin: UsePin, page: tuple[PinMember, ...], deadline: float) -> tuple[PayloadAssociation, ...]:
        """Require one page of the source pin, renew both holds, and return the roles that the source gave these members."""

        def require_page(conn: Connection) -> tuple[PayloadAssociation, ...]:
            lock_source_and_target_on(conn, self.binding, pin, target=self.authority.holder)
            self._ledger._authorize(conn)
            require_source_pin_page_on(conn, self.binding, pin, owner_id=self.authority.reservation_id, page=page)
            return source_roles_on(conn, pin, page)

        return self._check(deadline, require_page)

    def require_inherited(self, ref: str, *, source_run_id: str, field_name: str) -> None:
        """Validate one exact inherited role and hold it under the current caller."""
        self.require_inherited_roles({(ref, field_name)}, source_run_id=source_run_id)

    def require_inherited_roles(self, roles: Collection[tuple[str, str]], *, source_run_id: str) -> None:
        """Validate exact inherited roles, digest and field name, and hold them under the current caller."""
        require_no_active_transaction(self.db.engine)
        _validate_id(source_run_id, 64)
        for ref, field_name in roles:
            _check_digest(ref)
            _validate_id(field_name, 512)
        for page in batched(sorted(set(roles)), _ROLE_PAGE, strict=False):
            self._require_inherited_page(frozenset(page), source_run_id)

    def _require_inherited_page(self, roles: frozenset[tuple[str, str]], source_run_id: str) -> None:
        refs = sorted({ref for ref, _ in roles})
        pin = self._source_pin

        def inherited(conn: Connection) -> dict[str, tuple[int, str | None]]:
            if pin is not None:
                members = tuple(member for ref in refs if (member := _pinned(pin, ref)) is not None)
                if pin.holder.holder_id != source_run_id or len(members) != len(refs):
                    raise PayloadAuthorityError("Expected an inherited member from this source")
                lock_source_and_target_on(conn, self.binding, pin, target=self.authority.holder)
                self._ledger._authorize(conn)
                require_source_pin_page_on(conn, self.binding, pin, owner_id=self.authority.reservation_id, page=members, contiguous=False)
                if not roles <= {(role.sha256, role.field_name) for role in source_roles_on(conn, pin, members)}:
                    raise PayloadAuthorityError("Missing inherited role from this source")
                return {member.sha256: (member.incarnation, None) for member in members}
            self._active_only()
            self._ledger._authorize(conn)
            return {**inherited_members_on(conn, self.binding, self.authority, roles=roles, source_run_id=source_run_id)}

        held = self._check(self._policy.deadline(), inherited)
        with self._receipts.lock:
            if pin is not None and any((field_name, ref) not in self._receipts.roles for ref, field_name in roles):
                raise PayloadAuthorityError("Role is absent from staging")
        self._hold_incarnations(held)

    def require_current(self, ref: str, *, incarnation: int) -> None:
        """Hold the exact member of a publication independently checked by its owner."""
        require_no_active_transaction(self.db.engine)
        self._active_only()
        _check_version(ref, incarnation)
        self._hold_incarnations({ref: (incarnation, None)})

    def _hold_incarnations(self, held: Mapping[str, tuple[int, str | None]]) -> None:
        """Hold exact incarnations. An attempt is named when the caller has just read its live claim under this authority."""
        with self._receipts.lock:
            unproven: list[SealedAttempt] = []
            for ref, (incarnation, proven) in held.items():
                cold = ref not in self._receipts.by_digest
                if cold:
                    # A new leader must acquire its own fresh attempt, even for
                    # an independently protected, already published dependency.
                    self._active_only()
                    sealed = self._ledger.adopt(ref, deadline=self._policy.deadline(), deferred=True)
                else:
                    sealed = self._receipts.by_digest[ref]
                    if sealed.attempt_id != proven:
                        unproven.append(sealed)
                if not any(m.sha256 == ref and m.incarnation == incarnation for m in sealed.members):
                    raise PayloadAuthorityError("Held receipt differs from the published incarnation")
                if cold:
                    self._receipts.remember(sealed)
            self._ledger.check_holds(unproven)

    def _read(self, key: str, max_bytes: int | None) -> bytes | None:
        require_no_active_transaction(self.db.engine)
        _check_digest(key)
        with self._receipts.lock:
            if key not in self._receipts.by_digest:
                self._unheld(key)
            sealed = self._receipts.by_digest[key]
        page = self._reads.page
        try:
            content = self._ledger.read_held(sealed, key, max_bytes=max_bytes, checked_later=page is not None)
        except (PayloadLedgerError, IntegrityError):
            # As in the ledger's own read, the reason of a failure is only known once the holds are checked.
            self._check_reads({key: sealed}, held=True)
            raise
        if page is None:
            self._check_reads({key: sealed}, held=True)
        else:
            page[key] = sealed
            if len(page) == _ROLE_PAGE:
                self._check_reads(page)
                page.clear()
        return content

    def _check_reads(self, reads: Mapping[str, SealedAttempt], *, held: bool = False) -> None:
        """Prove that content which was read is still held. ``held`` says that the ledger has checked the seals."""
        if not held:
            self._ledger.check_reads(reads)
        pin = self._source_pin
        members = () if pin is None else tuple(member for key in sorted(reads) if (member := _pinned(pin, key)) is not None)
        if pin is None or not members:
            # A newly supplied staging input need not belong to the source.
            return

        def require_members(conn: Connection) -> None:
            # Preflight may read every payload of a large source. Each page keeps both the pin and the reservation.
            lock_source_and_target_on(conn, self.binding, pin, target=self.authority.holder)
            self._ledger._authorize(conn)
            require_source_pin_page_on(conn, self.binding, pin, owner_id=self.authority.reservation_id, page=members, contiguous=False)

        self._check(self._policy.deadline(), require_members)

    @contextmanager
    def reading_page(self) -> Iterator[None]:
        """Check the holds of everything that this thread reads inside once for each page, at the latest at the end.

        The caller must not act on what it read before the block has ended.
        Content that was given up meanwhile ends the block with a refusal.
        """
        if self._reads.page is not None:
            raise PayloadAuthorityError("A page of payload reads is already open")
        page = self._reads.page = {}
        try:
            yield
            if page:
                self._check_reads(page)
        finally:
            self._reads.page = None

    def retrieve(self, content_hash: str) -> bytes:
        content = self._read(content_hash, None)
        if content is None:
            raise IntegrityError("An unbounded payload read returned no content")
        return content

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError("max_bytes must be a nonnegative integer")
        return self._read(content_hash, max_bytes)

    def exists(self, content_hash: str) -> bool:
        try:
            self.retrieve(content_hash)
        except PayloadNotFoundError:
            return False
        return True

    def _active_only(self) -> None:
        if not self.authority.active_run:
            raise PayloadAuthorityError("Only an active RUN can acquire independent dependencies")

    def require_read_authority_on(self, conn: Connection) -> None:
        """Check the current RUN for a read-only snapshot, including zero-member declarations."""
        self._active_only()
        if conn.engine is not self.db.engine or not self._ledger._current_on(conn):
            raise PayloadAuthorityError("Expected the current RUN authority for payload readback")

    def require_row_reads(self, manifest: DependencyManifest, *, owner_table: str, refused: Callable[[], tuple[str, str]]) -> None:
        """Refuse damaged producer evidence after committing the typed decision. A row's own reference cannot end the run.

        ``refused`` gives the envelope's key and digest. Only a refusal needs them.
        """
        from elspeth.core.payload_ledger.rejections import record_rejection

        self._active_only()
        if type(manifest) is not DependencyManifest:
            raise TypeError("Expected an exact dependency manifest")
        if any(rejection.kind not in ROW_READ_KINDS for rejection in manifest.rejections):
            require_no_active_transaction(self.db.engine)
            owner_key, envelope_sha256 = refused()
            record_rejection(self._ledger, manifest, owner_table=owner_table, owner_key=owner_key, envelope_sha256=envelope_sha256)
        manifest.require_row_reads()

    def for_operation(self, operation_id: str) -> RunPayloadStore:
        """Require an open operation at each claim, sharing only this seat's receipts."""
        require_no_active_transaction(self.db.engine)
        self._active_only()
        _validate_id(operation_id, 64)
        if self._ledger.open_operation_id is not None and self._ledger.open_operation_id != operation_id:
            raise PayloadAuthorityError("Cannot change the RUN operation for a scoped writer")
        return replace(self, _ledger=replace(self._ledger, open_operation_id=operation_id))

    def adopt(self, content_hash: str) -> SealedAttempt:
        """Acquire a fresh verified attempt before using an externally supplied ref."""
        require_no_active_transaction(self.db.engine)
        self._active_only()
        sealed = self._ledger.adopt(content_hash, deadline=self._policy.deadline(), deferred=True)
        self._receipts.remember(sealed)
        return sealed

    def disallowed_user_digests(self, content_hashes: Collection[str]) -> frozenset[str]:
        """Return digests outside the Web user's stored or run-supplied content."""
        require_no_active_transaction(self.db.engine)
        self._active_only()
        requested = frozenset(content_hashes)
        for content_hash in requested:
            _check_digest(content_hash)
        if self._policy.read_user_id is None or not requested:
            return frozenset()
        with self._receipts.lock:
            unresolved = requested.difference(self._policy.read_content_hashes, self._receipts.readable)
            if not unresolved:
                return frozenset()
            c, a, q = claims.c, attributions.c, acquisitions.c
            with _transaction(self.db, self._policy.limits, self._policy.deadline(), read_only=True) as conn:
                readable = set(
                    conn.scalars(
                        select(c.sha256)
                        .distinct()
                        .select_from(
                            claims.join(attributions, a.run_id == c.holder_id).join(
                                acquisitions,
                                (q.namespace == c.namespace) & (q.sha256 == c.sha256) & (q.attempt_id == c.attempt_id),
                            )
                        )
                        .where(
                            c.namespace == self.binding.namespace,
                            c.sha256.in_(unresolved),
                            c.kind == PayloadHolderKind.RUN,
                            a.initiated_by_user_id == self._policy.read_user_id,
                            a.auth_provider_type == self._policy.read_auth_provider_type,
                            q.supplied.is_(True),
                        )
                    )
                )
            self._receipts.readable.update(readable)
            return frozenset(unresolved.difference(readable))

    def hold_registered(self, content_hash: str) -> None:
        """Hold a digest that row data names. An unregistered digest is a miss, not a missing hold."""
        if self.disallowed_user_digests((content_hash,)):
            raise PayloadNotFoundError(content_hash)
        with self._receipts.lock:
            if content_hash in self._receipts.by_digest:
                return
            try:
                self.adopt(content_hash)
            except PayloadUnregisteredError as exc:
                raise PayloadNotFoundError(content_hash) from exc

    def journal_hold(self, *, refs: tuple[str, ...], supplied: tuple[bytes, ...] = ()) -> JournalHold:
        """Bind a call's complete ref set to one current, verified attempt."""
        require_no_active_transaction(self.db.engine)
        self._active_only()
        if type(refs) is not tuple or type(supplied) is not tuple or any(type(payload) is not bytes for payload in supplied):
            raise PayloadLedgerError("Expected a tuple of journal refs and supplied payloads")
        for key in refs:
            _check_digest(key)
        deadline = self._policy.deadline()
        keys = set(refs)
        if keys and not supplied:
            with self._receipts.lock:
                first = refs[0]
                if first in self._receipts.by_digest:
                    existing = self._receipts.by_digest[first]
                    if keys == {member.sha256 for member in existing.members}:
                        self._ledger._check_hold(existing)
                        return JournalHold(self._ledger, existing)
        supplied_keys = frozenset(sha256(payload).hexdigest() for payload in supplied)
        adopted = tuple(sorted(keys.difference(supplied_keys)))
        sealed = self._ledger.acquire_many(supplied=supplied, adopt=adopted, deadline=deadline, deferred=True)
        self._receipts.remember(sealed, supplied=supplied_keys)
        return JournalHold(self._ledger, sealed)

    def journal_holds(self, digests: Iterable[str], content: Callable[[str], bytes]) -> dict[str, JournalHold]:
        """The hold of ``journal_hold`` for each of these supplied payloads, acquired together.

        ``content`` gives the bytes of a digest when they are needed, a page at a time.
        """
        self._active_only()
        wanted = tuple(digests)
        pages = ({key: content(key) for key in page} for page in batched(wanted, _ACQUIRE_PAGE, strict=False))
        seals = self._ledger.acquire_each(pages, deadline=self._policy.deadline)
        holds: dict[str, JournalHold] = {}
        for key in wanted:
            sealed = seals[key] if key in seals else self._ledger.acquire(content(key), deadline=self._policy.deadline(), deferred=True)
            self._receipts.remember(sealed, supplied=(key,))
            holds[key] = JournalHold(self._ledger, sealed)
        return holds

    def prepare(
        self,
        associations: tuple[PayloadAssociation, ...],
        *,
        operation_id: str,
        publication_id: str,
        owner_table: str,
        owner_key: str,
        source_load: SourceLoadDeclaration | None = None,
        hold: JournalHold | None = None,
    ) -> RunPayloadPublication:
        """Resolve exact evidence before DML. A prepared hold needs no further acquisition."""
        self._active_only()
        seals: tuple[SealedAttempt, ...]
        if hold is not None:
            if not isinstance(hold, JournalHold) or hold.store is not self._ledger:
                raise PayloadAuthorityError("Journal evidence belongs to another payload writer")
            seals = (hold.sealed,)
        else:
            require_no_active_transaction(self.db.engine)
            if type(associations) is not tuple or any(not isinstance(role, PayloadAssociation) for role in associations):
                raise PayloadPublicationError("Expected exact payload associations")
            seals = self._prepare_seals({role.sha256 for role in associations})
        receipt = prepare_receipt(
            self.binding,
            self.authority,
            publication_id=publication_id,
            operation_id=operation_id,
            owner_table=owner_table,
            owner_key=owner_key,
            seals=seals,
            associations=associations,
            source_load=source_load,
        )
        return RunPayloadPublication(self._ledger, seals, receipt)

    def _prepare_seals(self, keys: set[str]) -> tuple[SealedAttempt, ...]:
        """Recheck exact seals, acquiring fresh coverage for unmatched members."""
        chosen: list[SealedAttempt] = []
        with self._receipts.lock:
            cached = self._receipts.by_digest
            for key in sorted(keys):
                if key in keys and key in cached:
                    existing = cached[key]
                    held = {m.sha256 for m in existing.members}
                    if held <= keys:
                        self._ledger._check_hold(existing, staged_file_only=True)
                        chosen.append(existing)
                        keys.difference_update(held)
        for batch in batched(sorted(keys), self._policy.max_members, strict=False):
            # Each batch is one operation. A step may name any number of payloads.
            fresh = self._ledger.acquire_many(supplied=(), adopt=batch, deadline=self._policy.deadline(), deferred=True)
            self._receipts.remember(fresh)
            chosen.append(fresh)
        return tuple(chosen)


def _header_receipt(admission: RunPayloadAdmission, associations: tuple[PayloadAssociation, ...]) -> PublicationReceipt:
    publication_id, operation_id = run_header_publication_keys(admission.staging.reservation_id)
    return prepare_receipt(
        admission.binding,
        admission.staging,
        publication_id=publication_id,
        operation_id=operation_id,
        owner_table="runs",
        owner_key=admission.staging.holder.holder_id,
        seals=admission.sealed,
        associations=associations,
        source_load=None,
    )


@dataclass(frozen=True, slots=True, eq=False)
class RunPayloadContext:
    """Preflight capability and the exact evidence for its future header."""

    store: RunPayloadStore
    _request_id: str
    _active: _Receipts = field(default_factory=_Receipts, init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.store, RunPayloadStore) or self.store.authority.active_run:
            raise PayloadAdmissionError("Preflight requires a staged RUN")
        _validate_id(self._request_id, 128)

    @property
    def db(self) -> LandscapeDB:
        return self.store.db

    @property
    def run_id(self) -> str:
        return self.store.run_id

    @property
    def admission(self) -> RunPayloadAdmission:
        require_no_active_transaction(self.db.engine)
        receipts = self.store._receipts
        with receipts.lock:
            ordered = {seal.attempt_id: seal for seal in receipts.by_digest.values()}
            return RunPayloadAdmission(
                self.store.binding,
                self.store.authority,
                self._request_id,
                tuple(ordered[key] for key in sorted(ordered)),
                PayloadRunMode.RUNNABLE,
                source_pin=self.store._source_pin,
            )

    @property
    def associations(self) -> tuple[PayloadAssociation, ...]:
        require_no_active_transaction(self.db.engine)
        receipts = self.store._receipts
        with receipts.lock:
            return tuple(receipts.roles[key] for key in sorted(receipts.roles))

    @classmethod
    def stage(
        cls,
        db: LandscapeDB,
        *,
        root: Path,
        run_id: str,
        request: RunPayloadRequest | None = None,
        policy: RunPayloadPolicy | None = None,
        source_pin: UsePin | None = None,
        permit: RunStartPermitBinding | None = None,
    ) -> RunPayloadContext:
        """Bind a new request or recover its still-empty staging reservation."""
        effective = _policy(db, policy)
        if request is None:
            request = RunPayloadRequest.create(db, run_id=run_id, policy=effective)
        if not isinstance(request, RunPayloadRequest) or request.run_id != run_id:
            raise PayloadAuthorityError("Payload request belongs to a different RUN")
        binding = provision_payload_root(db, root)

        def confirmed(conn: Connection) -> bool:
            return reservation.matches_on(conn, ledger)

        reservation = request
        with durable_transaction(
            db, transaction=partial(_transaction, db, effective.limits, effective.deadline()), confirm=confirmed
        ) as conn:
            authority = reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.RUN,
                holder_id=run_id,
                owner_id=reservation.owner_id,
                request_id=reservation.request_id,
                expires_at=reservation.expires_at,
                permit=permit,
            )
            ledger = _ledger(db, binding, authority, effective)
            a = attempts.c
            live = select(a.attempt_id).where(
                a.namespace == binding.namespace,
                a.kind == PayloadHolderKind.RUN,
                a.holder_id == run_id,
                a.generation == authority.holder.generation,
                a.state.in_((PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)),
            )
            if conn.scalar(live.limit(1)) is not None:
                raise PayloadAdmissionError("Retry staged work with its existing admission and exact associations")
        context = cls(RunPayloadStore(ledger, effective), request.request_id)
        return context if source_pin is None else context.inherit(source_pin)

    @classmethod
    def from_admission(
        cls,
        db: LandscapeDB,
        *,
        admission: RunPayloadAdmission,
        associations: tuple[PayloadAssociation, ...],
        policy: RunPayloadPolicy | None = None,
        permit: RunStartPermitBinding | None = None,
    ) -> RunPayloadContext:
        """Recheck a caller's staged evidence before any preflight read."""
        effective = _policy(db, policy)
        if not isinstance(admission, RunPayloadAdmission) or admission.mode is not PayloadRunMode.RUNNABLE:
            raise PayloadAdmissionError("Expected a runnable staging admission")
        if admission.staging.staging_permit != permit:
            raise PayloadAdmissionError("Staging requires its original admission permit")
        _verify_root(admission.binding)
        ledger = _ledger(db, admission.binding, admission.staging, effective)
        owner = admission.staging.holder.holder_id
        header = _header_receipt(admission, associations)
        store = RunPayloadStore(ledger, effective, admission.source_pin)
        with _transaction(db, effective.limits, effective.deadline(members=len(header.obligations))) as conn:
            if conn.scalar(select(runs.c.run_id).where(runs.c.run_id == owner)) is not None:
                if not matches_admission_on(conn, run_id=owner, admission=admission, permit=permit) or not matches_publication_on(
                    conn, header
                ):
                    raise PayloadAdmissionError("Committed header does not match the supplied RUN admission and permit")
            else:
                if admission.source_pin is not None:
                    lock_source_and_target_on(conn, admission.binding, admission.source_pin, target=admission.staging.holder)
                ledger._authorize(conn)
                h = holders.c
                if not conn.scalar(
                    select(h.generation).where(
                        h.namespace == admission.binding.namespace,
                        h.kind == PayloadHolderKind.RUN,
                        h.holder_id == owner,
                        h.generation == admission.staging.holder.generation,
                        h.request_id == admission.request_id,
                        h.expire_unadmitted.is_(admission.staging.expire_unadmitted),
                    )
                ):
                    raise PayloadAdmissionError("Unexpected staging request")
                _check_manifest(conn, admission)
                if admission.source_pin is not None:
                    roles = {(a.field_name, a.sha256): a.critical for a in associations}
                    for page in batched(admission.source_pin.members, 100, strict=False):
                        for inherited in source_roles_on(conn, admission.source_pin, page):
                            key = inherited.field_name, inherited.sha256
                            if key not in roles or (inherited.critical and not roles[key]):
                                raise PayloadAdmissionError("Staged RUN omits a source role or its required criticality")
        for seal in admission.sealed:
            store._receipts.remember(seal)
        for role in associations:
            store._receipts.associate(role)
        return cls(store, admission.request_id)

    def retire_staging(self) -> None:
        """Retire a definitively abandoned preflight, never an uncertain admission.

        A caller holding a source pin settles that separately. The reservation
        identity is the stable retirement request for repeated cleanup.
        """
        require_no_active_transaction(self.db.engine)
        store = self.store
        authority, binding = store.authority, store.binding
        if not authority.expire_unadmitted:
            raise PayloadAuthorityError("Only direct staging may be abandoned without a permit cancellation")
        holder = authority.holder
        retirement_id = authority.reservation_id

        def confirmed(conn: Connection) -> bool:
            h = holders.c
            retired = conn.scalar(
                select(h.retirement_id).where(
                    h.namespace == binding.namespace,
                    h.kind == holder.kind,
                    h.holder_id == holder.holder_id,
                    h.generation == holder.generation,
                    h.owner_id == authority.worker_id,
                    h.request_id == self._request_id,
                    h.reservation_id == authority.reservation_id,
                    h.expire_unadmitted.is_(True),
                    h.state == PayloadHolderState.RETIRED,
                )
            )
            if retired != retirement_id or not _registered_on(conn, binding):
                return False
            require_holder_attempt_dispositions_on(conn, binding, holder=holder)
            return True

        with durable_transaction(
            self.db,
            transaction=partial(_transaction, self.db, store._policy.limits, store._policy.deadline(members=len(self.admission.sealed))),
            confirm=confirmed,
        ) as conn:
            h = holders.c
            request = conn.scalar(
                select(h.request_id)
                .where(
                    h.namespace == binding.namespace,
                    h.kind == holder.kind,
                    h.holder_id == holder.holder_id,
                    h.generation == holder.generation,
                    h.reservation_id == authority.reservation_id,
                    h.expire_unadmitted.is_(True),
                )
                .with_for_update()
            )
            if request != self._request_id:
                raise PayloadAuthorityError("Cannot retire a different staging request")
            retire_staging_on(conn, binding, authority, retirement_id=retirement_id)

    def activate(
        self,
        *,
        token: CoordinationToken,
        prepared_permit: RunStartPermitBinding | None = None,
        dependencies: PayloadDependencyPlan | None = None,
    ) -> RunPayloadStore:
        """Mint a fresh seat-bound handle only after the exact header has committed."""
        db, admission = self.db, self.admission
        header = _header_receipt(admission, self.associations)
        if type(token) is not CoordinationToken or token.run_id != self.run_id:
            raise PayloadAdmissionError("Leader token belongs to another RUN")
        effective = self.store._policy
        active = RunPayloadStore.resume(
            db,
            binding=admission.binding,
            token=token,
            prepared_permit=prepared_permit,
            policy=effective,
            dependencies=dependencies,
        )
        with _transaction(db, effective.limits, effective.deadline(members=len(header.obligations)), read_only=True) as conn:
            # EXECUTING must still match the immutable permit on the header.
            row = conn.execute(select(permits).where(permits.c.run_id == self.run_id)).one_or_none()
            original = None if row is None else RunStartPermitBinding(self.run_id, row.permit_id, row.permit_epoch, row.subject_hash)
            if (
                active.authority.holder != admission.staging.holder
                or active.authority.reservation_id != admission.staging.reservation_id
                or not matches_admission_on(conn, run_id=self.run_id, admission=admission, permit=original)
                or not matches_publication_on(conn, header)
                or not active._ledger._current_on(conn)
            ):
                raise PayloadAdmissionError("Header does not match the staged RUN")
        # Promotion changes the worker and seat. A stage seal cannot be
        # relabelled as the leader's. A permit transition on the exact same
        # seat can reuse current verified receipts after independent checks.
        with self._active.lock:
            cached = self._active.by_digest
            # Two attempts of one run can hold the same payload.
            staged = dict.fromkeys(member.sha256 for seal in admission.sealed for member in seal.members)
            known = {key: cached[key] for key in staged if key in cached and cached[key].authority == active.authority}
            active._ledger.check_holds(known.values())
            for current in known.values():
                active._receipts.remember(current)
            missing = tuple(key for key in staged if key not in known)
            for part in _adoption_pages(missing, admission.binding, effective):
                # A page is one operation. The run may have any number of them.
                current = active._ledger.acquire_many(
                    supplied=(), adopt=missing[part], deadline=effective.adoption_deadline(part.stop - part.start)
                )
                self._active.remember(current)
                active._receipts.remember(current)
        return active

    def inherit(self, pin: UsePin) -> RunPayloadContext:
        """Acquire all exact source incarnations before exposing any to preflight."""
        require_no_active_transaction(self.db.engine)
        if not isinstance(pin, UsePin):
            raise PayloadAdmissionError("Expected an exact source pin")
        store = self.store
        # Others that write payloads wait for each check, so each covers one
        # page. The pages are contiguous: together they prove that the stored
        # pin has exactly these members.
        if store._source_pin is not None:
            if store._source_pin != pin:
                raise PayloadAdmissionError("Staging already has a different source pin")
            for page in batched(pin.members, 100, strict=False):
                store._check_pin(pin, page, store._policy.deadline())
            return self
        with store._receipts.lock:
            if store._receipts.by_digest:
                raise PayloadAdmissionError("Inherit source evidence before staging preflight inputs")
        copied = RunPayloadStore(store._ledger, store._policy, pin)
        for part in _adoption_pages(tuple(member.sha256 for member in pin.members), store.binding, store._policy):
            page = pin.members[part]
            # A page is one operation. The source run may have any number of them.
            deadline = store._policy.adoption_deadline(len(page))
            for role in store._check_pin(pin, page, deadline):
                copied._receipts.associate(role)
            sealed = store._ledger.acquire_many(supplied=(), adopt=tuple(m.sha256 for m in page), deadline=deadline)
            if tuple((m.sha256, m.incarnation) for m in sealed.members) != tuple((m.sha256, m.incarnation) for m in page):
                raise PayloadAdmissionError("Acquired incarnation differs from the source pin")
            copied._receipts.remember(sealed)
        return RunPayloadContext(copied, self._request_id)
