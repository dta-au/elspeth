"""Staged inputs, fenced execution and independent registration of plugin reads."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from threading import RLock
from uuid import uuid4

from sqlalchemy import Connection, select
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.payload_admission import PayloadAdmissionError, RunPayloadAdmission
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadLedgerError,
    PayloadRunMode,
    PayloadUnregisteredError,
    _check_digest,
    _validate_id,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.admission import load_admission_on, matches_admission_on, permit_stage_identity
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError, PhaseWaits, _transaction
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.files import _verify_identity
from elspeth.core.payload_ledger.inheritance import _source_on, inherit_on
from elspeth.core.payload_ledger.provisioning import _open_root, _owned_fd, provision_payload_root, require_ready_registration_on
from elspeth.core.payload_ledger.rejections import refusal_for_step_on, source_is_current_on
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_ledger.uses import PayloadUse, membership_uses, recorded_on, registered_on, sites_on, web_eligible


def _policy(db: LandscapeDB, policy: RunPayloadPolicy | None) -> RunPayloadPolicy:
    if not isinstance(db, LandscapeDB) or (policy is not None and not isinstance(policy, RunPayloadPolicy)):
        raise PayloadLedgerError("Expected a Landscape database and payload runtime policy")
    require_no_active_transaction(db.engine)
    return RunPayloadPolicy() if policy is None else policy


@dataclass(frozen=True, slots=True)
class RunPayloadRequest:
    """Retain before attempting admission to retry the same start."""

    run_id: str
    owner_id: str
    request_id: str

    def __post_init__(self) -> None:
        _validate_id(self.run_id, 64)
        _validate_id(self.owner_id, 128)
        _validate_id(self.request_id, 128)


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
    supplied: set[str] = field(default_factory=set)
    hits: set[tuple[str, str, str, str]] = field(default_factory=set)
    roles: set[PayloadAssociation] = field(default_factory=set)
    accepted_before_batch: frozenset[tuple[str, str, str]] = frozenset()


@dataclass(frozen=True, slots=True, eq=False)
class RunPayloadStore:
    """A payload port bound to preflight, leader seat, membership or claimed item."""

    _ledger: LedgerStore
    _page: ContextVar[tuple[frozenset[str], frozenset[PayloadUse]]] = field(
        default_factory=lambda: ContextVar("reading_page", default=(frozenset(), frozenset())), init=False, repr=False
    )
    source_run_id: str | None = None
    dependencies: PayloadDependencyPlan | None = field(default=None, kw_only=True)
    _receipts: _Receipts = field(default_factory=_Receipts, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self._ledger, LedgerStore)
            or not isinstance(self._ledger.policy, RunPayloadPolicy)
            or (self.dependencies is not None and not isinstance(self.dependencies, PayloadDependencyPlan))
        ):
            raise PayloadAuthorityError("Expected a RUN payload store")

    @property
    def db(self) -> LandscapeDB:
        return self._ledger.db

    @property
    def policy(self) -> RunPayloadPolicy:
        return self._ledger.policy

    @property
    def authority(self) -> PayloadAuthority:
        return self._ledger.authority

    @property
    def binding(self) -> PayloadBinding:
        return self._ledger.binding

    @property
    def run_id(self) -> str:
        return self.authority.run_id

    @classmethod
    def resume(
        cls,
        db: LandscapeDB,
        *,
        binding: PayloadBinding,
        token: CoordinationToken,
        expected: RunPayloadAdmission | None = None,
        prepared_permit: RunStartPermitBinding | None = None,
        policy: RunPayloadPolicy | None = None,
        dependencies: PayloadDependencyPlan | None = None,
    ) -> RunPayloadStore:
        """Verify the original inputs and permit under the current leader."""
        effective = _policy(db, policy)
        _verify_root(binding)
        authority = PayloadAuthority(token.run_id, token.worker_id, token.leader_epoch, token=token)
        ledger = LedgerStore(db, binding, authority, effective, prepared_permit)
        with fenced_leader_transaction(db.engine, token=token, window_seconds=effective.window_seconds, verb="payload_resume") as conn:
            if not ledger._current_on(conn):
                raise PayloadAdmissionError("Expected the current RUN and permit")
            admission = load_admission_on(conn, binding, token.run_id)
            if expected is not None and admission != expected:
                raise PayloadAdmissionError("Header does not match the staged RUN")
            if admission.source_run_id is not None:
                inherit_on(conn, binding, token.run_id, admission.source_run_id, existing=True)
        store = cls(ledger, admission.source_run_id, dependencies=dependencies)
        store.verify({role.sha256 for role in admission.inputs})
        store._check()
        return store

    def _facts(self, content: Collection[str], supplied: Collection[str]) -> tuple[PayloadUse, ...]:
        return membership_uses(
            namespace=self.binding.namespace,
            owner_kind="RUN",
            owner_id=self.run_id,
            content=content,
            supplied=supplied,
            web_run=self.policy.read_user_id is not None,
        )

    def _check(
        self,
        keys: Collection[str] = (),
        *,
        owned: bool = False,
        preparing: bool = False,
        source: tuple[str, str, str] | None = None,
        row_ids: tuple[str, ...] = (),
        step: str | None = None,
        declared: bool | None = None,
    ) -> tuple[frozenset[str], bool]:
        """Return denied digests and whether a plugin read already has durable membership."""
        require_no_active_transaction(self.db.engine)
        requested = frozenset(keys)
        for key in requested:
            _check_digest(key)
        policy = self.policy
        hits: set[tuple[str, str, str, str]] = set()
        with self._receipts.lock:
            # A preflight can use its own bytes. Deferred active writes are
            # settlement work only, never authority for another operation.
            supplied = set() if self.authority.active_run else self._receipts.supplied.intersection(requested)
            if policy.read_user_id is not None and policy.read_auth_provider_type is not None:
                scope = self.binding.namespace, policy.read_user_id, policy.read_auth_provider_type
                hits = {(*scope, d) for d in requested if (*scope, d) in self._receipts.hits}
        borrowed = requested if owned and self.source_run_id is not None else requested - supplied

        def check_on(conn: Connection) -> tuple[frozenset[str], bool] | None:
            if declared is not None:
                (digest,) = requested
                if row_ids:
                    refusal = refusal_for_step_on(
                        conn,
                        namespace=self.binding.namespace,
                        run_id=self.run_id,
                        row_ids=row_ids,
                        sha256=digest,
                        step=step,
                        accepted_before_batch=self._receipts.accepted_before_batch,
                    )
                    if refusal is not None:
                        raise refusal.error()
                visible, member = self._ledger.plugin_registration_on(conn, digest, declared=declared)
                if visible and policy.read_user_id is not None and not (member and policy.continuation_run_id == self.run_id):
                    visible = digest in web_eligible(conn, self.binding.namespace, policy, requested, hits)
                return (frozenset() if visible else requested), member
            if self.authority.active_run:
                current = self._ledger._current_on(conn) if source is None else source_is_current_on(conn, self._ledger, *source)
                if not current:
                    if preparing:
                        return None
                    raise self._ledger.lost_run_on(conn)
                owner = self.run_id if owned else None
            else:
                require_ready_registration_on(conn, self.binding)
                if conn.scalar(select(runs.c.run_id).where(runs.c.run_id == self.run_id)) is not None:
                    raise PayloadAdmissionError("An admitted start cannot acquire new preflight inputs")
                owner = self.source_run_id
            if borrowed and not self.authority.active_run:
                if owner is None:
                    return borrowed, False
                _source_on(conn, self.binding, owner)
            registered = registered_on(conn, self.binding.namespace, borrowed, run_id=owner)
            if registered and policy.read_user_id is not None and not (owned and policy.continuation_run_id == self.run_id):
                registered = registered.intersection(supplied) | web_eligible(
                    conn, self.binding.namespace, policy, registered.difference(supplied), hits
                )
            return borrowed - registered, False

        deadline = self.policy.deadline(members=len(requested))
        with PhaseWaits(self.db, deadline, "check") as waits:
            while True:
                try:
                    # Deferred preparation grants no write rights. Renew and fence at the
                    # owner commit. On a miss take the locks to diagnose the exact lost seat or claim.
                    with _transaction(self.db, self.policy.limits, deadline, read_only=True) as conn:
                        result = check_on(conn)
                    if result is not None:
                        if hits:
                            with self._receipts.lock:
                                self._receipts.hits.update(hits)
                        return result
                    with _transaction(self.db, self.policy.limits, deadline) as conn:
                        self._ledger._authorize(conn)
                except (PayloadDeadlineError, PayloadContentionError, DBAPIError) as exc:
                    waits.absorb(exc)

    def store(self, content: bytes) -> str:
        """Register standalone content before returning its name."""
        if not self.authority.active_run:
            return self.store_as(content, field_name="preflight", critical=True)
        require_no_active_transaction(self.db.engine)
        if type(content) is not bytes:
            raise TypeError("Expected bytes for payload storage")
        key = sha256(content).hexdigest()
        if self.policy.read_user_id is not None:
            self._ledger.register(self._facts((), (key,)))
        else:
            self._check()
        files.install(self.binding, key, content, policy=self.policy.reopen_policy)
        self._ledger.register(self._facts((key,), ()))
        return key

    def store_as(self, content: bytes, *, field_name: str, critical: bool) -> str:
        """Name an input before admission. Active writers supply bytes with their owner evidence."""
        if self.authority.active_run:
            raise PayloadAdmissionError("Expected input roles only during preflight")
        if type(content) is not bytes:
            raise TypeError("Expected bytes for payload storage")
        key = sha256(content).hexdigest()
        association = PayloadAssociation(field_name, key, critical)
        self._check()
        files.install(self.binding, key, content, policy=self.policy.reopen_policy)
        with self._receipts.lock:
            self._receipts.roles.add(association)
            self._receipts.supplied.add(key)
        return key

    def verify(
        self, keys: Collection[str], *, content: Mapping[str, bytes] | None = None, source: tuple[str, str, str] | None = None
    ) -> tuple[PayloadUse, ...]:
        """Check a page's authority once, then verify every supplied or borrowed file."""
        self._active_only()
        requested = frozenset(keys)
        fresh = {} if content is None else content
        if not requested.issuperset(fresh):
            raise IntegrityError("Supplied bytes must belong to the prepared payloads")
        missing, _ = self._check(requested.difference(fresh), preparing=True, source=source)
        if missing:
            raise PayloadUnregisteredError(tuple(sorted(missing)))
        for key in sorted(requested):
            if key in fresh:
                files.install(self.binding, key, fresh[key], policy=self.policy.reopen_policy)
                with self._receipts.lock:
                    self._receipts.supplied.add(key)
            else:
                self._read_file(key, None, collect=False)
        return self._facts((), fresh.keys())

    def settle_staged(self) -> tuple[int, int]:
        """Settle verified, still local supply at an orderly end under live authority."""
        require_no_active_transaction(self.db.engine)
        self._active_only()
        with self._receipts.lock:
            keys = self._receipts.supplied.copy()
        if not keys:
            return 0, 0
        with self.db.read_only_connection() as conn:
            self.require_read_authority_on(conn)
            missing = keys - registered_on(conn, self.binding.namespace, keys, run_id=self.run_id)
            supply = self._facts((), keys)
            unsaved = {use.digest for use in set(supply) - recorded_on(conn, supply)}
        outstanding = missing | unsaved
        if outstanding:
            self._check(preparing=True)
            for key in sorted(outstanding):
                self._read_file(key, None, collect=False)
            self._ledger.register(self._facts(missing, unsaved))
        with self._receipts.lock:
            self._receipts.supplied.difference_update(keys)
        return len(outstanding), len(keys - outstanding)

    @contextmanager
    def reading_page(self, keys: Collection[str] = (), *, prefixes: Collection[str] = ()) -> Iterator[frozenset[PayloadUse]]:
        """Verify a bounded source page before I/O and fence its result before use."""
        require_no_active_transaction(self.db.engine)
        sites: frozenset[PayloadUse] = frozenset()
        if prefixes:
            parent = self.source_run_id
            if parent is None:
                raise PayloadAdmissionError("Expected a replay parent")
            with self.db.read_only_connection() as conn:
                if (
                    self.authority.active_run
                    and conn.scalar(select(runs.c.replay_from_run_id).where(runs.c.run_id == self.run_id)) != parent
                ):
                    raise PayloadAdmissionError("Unexpected replay lineage")
                sites = frozenset(sites_on(conn, namespace=self.binding.namespace, run_id=parent, prefixes=prefixes))
        requested = frozenset(keys).union(use.digest for use in sites)
        if self._check(requested, owned=True)[0]:
            raise IntegrityError("Source page contains inaccessible payloads")
        token = self._page.set((requested, sites))
        try:
            yield sites
            self._check()
        finally:
            self._page.reset(token)

    def _read_file(self, key: str, max_bytes: int | None, *, collect: bool = True, step: str | None = None) -> bytes | None:
        try:
            return files.read(self.binding, key, policy=self.policy.reopen_policy, max_bytes=max_bytes, collect=collect)
        except (IntegrityError, files.PayloadUnavailableError) as error:
            if self.authority.active_run and error.file_failure is not None:
                try:
                    # Borrowed or staged content may not yet belong to this run.
                    if not self._check((key,), owned=True, preparing=True)[0]:
                        self._ledger.record_file_failure(key, error.file_failure, step)
                except Exception as failure:
                    raise failure from error
            raise

    def _read(self, key: str, max_bytes: int | None, *, collect: bool = True) -> bytes | None:
        if key in self._page.get()[0]:
            require_no_active_transaction(self.db.engine)
            return self._read_file(key, max_bytes, collect=collect)
        missing, _ = self._check((key,), owned=True)
        if missing:
            raise PayloadNotFoundError(key)
        data = self._read_file(key, max_bytes, collect=collect)
        self._check()
        return data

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
            self._read(content_hash, None, collect=False)
        except PayloadNotFoundError:
            return False
        return True

    def _active_only(self) -> None:
        if not self.authority.active_run:
            raise PayloadAuthorityError("Only an active RUN can acquire independent dependencies")

    def require_read_authority_on(self, conn: Connection) -> None:
        """Check the current RUN for a read-only snapshot, including zero-member declarations."""
        self._active_only()
        if conn.engine is not self.db.engine:
            raise PayloadAuthorityError("Expected the current RUN authority for payload readback")
        if not self._ledger._current_on(conn):
            raise self._ledger.lost_run_on(conn)

    def for_operation(self, operation_id: str) -> RunPayloadStore:
        """Require an open operation on the same worker."""
        require_no_active_transaction(self.db.engine)
        self._active_only()
        _validate_id(operation_id, 64)
        if self._ledger.open_operation_id is not None and self._ledger.open_operation_id != operation_id:
            raise PayloadAuthorityError("Cannot change the RUN operation for a scoped writer")
        if self._ledger.open_operation_id == operation_id:
            return self
        return replace(
            self,
            _ledger=replace(self._ledger, open_operation_id=operation_id),
            _receipts=_Receipts(accepted_before_batch=self._receipts.accepted_before_batch),
        )

    def disallowed_user_digests(self, content_hashes: Collection[str]) -> frozenset[str]:
        """Check policy and registration before any file access, including cache hits."""
        self._active_only()
        return self._check(content_hashes)[0]

    def read_registered(
        self,
        key: str,
        *,
        declared: bool,
        row_ids: tuple[str, ...] = (),
        step: str | None = None,
        max_bytes: int | None = None,
        collect: bool = True,
    ) -> bytes | None:
        """A successful undeclared read becomes this consumer's CONTENT before bytes escape."""
        self._active_only()
        try:
            missing, registered = self._check((key,), declared=declared, row_ids=row_ids, step=step)
            if missing:
                raise PayloadNotFoundError(key)
        except PayloadNotFoundError as exc:
            if self.policy.continuation_run_id is None:
                raise
            # Some transforms route a missing file without preserving its message.
            detail = "Continue through the web interface to use new session files."
            logging.getLogger(__name__).warning("Payload unavailable during command-line continuation. %s", detail)
            raise PayloadNotFoundError(key, detail=detail) from exc
        data = self._read_file(key, max_bytes, collect=collect, step=step)
        if collect and data is None:
            return None
        if registered:
            self._check()
        else:
            self._ledger.register(self._facts((key,), ()))
        return data


@dataclass(frozen=True, slots=True, eq=False)
class RunPayloadContext:
    """Preflight capability and the exact evidence for its future header."""

    store: RunPayloadStore
    _request_id: str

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
        return RunPayloadAdmission(
            self.store.binding, self.store.authority, self._request_id, self.associations, PayloadRunMode.RUNNABLE, self.store.source_run_id
        )

    @property
    def associations(self) -> tuple[PayloadAssociation, ...]:
        require_no_active_transaction(self.db.engine)
        receipts = self.store._receipts
        with receipts.lock:
            return tuple(sorted(receipts.roles, key=lambda role: (role.field_name, role.sha256, role.critical)))

    @classmethod
    def stage(
        cls,
        db: LandscapeDB,
        *,
        root: Path,
        run_id: str,
        request: RunPayloadRequest | None = None,
        policy: RunPayloadPolicy | None = None,
        source_run_id: str | None = None,
        permit: RunStartPermitBinding | None = None,
    ) -> RunPayloadContext:
        effective = _policy(db, policy)
        if request is None:
            request_id, owner_id = (uuid4().hex, uuid4().hex) if permit is None else permit_stage_identity(permit)
            request = RunPayloadRequest(run_id, owner_id, request_id)
        if not isinstance(request, RunPayloadRequest) or request.run_id != run_id:
            raise PayloadAuthorityError("Payload request belongs to a different RUN")
        binding = provision_payload_root(db, root)
        authority = PayloadAuthority(run_id, request.owner_id, None, staging_permit=permit)
        store = RunPayloadStore(LedgerStore(db, binding, authority, effective), source_run_id)
        store._check()
        return cls(store, request.request_id)

    @classmethod
    def from_admission(
        cls,
        db: LandscapeDB,
        *,
        admission: RunPayloadAdmission,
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
        with db.read_only_connection() as conn:
            if not matches_admission_on(conn, run_id=admission.staging.run_id, admission=admission, permit=permit):
                raise PayloadAdmissionError("Expected a committed admission")
        store = RunPayloadStore(LedgerStore(db, admission.binding, admission.staging, effective), admission.source_run_id)
        store._receipts.roles.update(admission.inputs)
        return cls(store, admission.request_id)

    def activate(
        self,
        *,
        token: CoordinationToken,
        prepared_permit: RunStartPermitBinding | None = None,
        dependencies: PayloadDependencyPlan | None = None,
    ) -> RunPayloadStore:
        """Mint a fresh seat-bound handle only after the exact header has committed."""
        db, admission = self.db, self.admission
        if type(token) is not CoordinationToken or token.run_id != self.run_id:
            raise PayloadAdmissionError("Leader token belongs to another RUN")
        return RunPayloadStore.resume(
            db,
            binding=admission.binding,
            token=token,
            expected=admission,
            prepared_permit=prepared_permit,
            policy=self.store.policy,
            dependencies=dependencies,
        )
