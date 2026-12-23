"""Durable SHARE publication, bounded reader pins and import handoff.

The Web caller authenticates a ShareGrant and supplies already inspected
snapshot and file bytes. No session row or token owns the underlying claims.
Every decision uses a new Landscape transaction. No checked-out connection,
lock, or thread-local capability spans application work or byte access.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from itertools import batched
from uuid import uuid4

import structlog
from sqlalchemy import Connection, or_, select

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    HolderKey,
    ImportAcceptance,
    PayloadAssociation,
    PayloadAttemptError,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadPinError,
    PinMember,
    ShareGrant,
    UsePin,
    _check_digest,
    _validate_id,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_imports_table as imports
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pin_rows
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import discrepancy, files, liveness, pins
from elspeth.core.payload_ledger.arbitration import _transaction
from elspeth.core.payload_ledger.attempts import require_holder_attempt_dispositions_on, require_seal_on
from elspeth.core.payload_ledger.authority import _lock_holder, _utc, reserve_holder_on, retire_staging_on
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.provisioning import PARENT_NAMESPACE, SHARE_NAMESPACE
from elspeth.core.payload_ledger.publication import PayloadObligation, PublicationReceipt, matches_publication_on
from elspeth.core.payload_ledger.runtime import _ledger, _policy, _verify_root

_log = structlog.get_logger()

_PAGE = 100
_PIN_DURATION = timedelta(minutes=5)


class ImportPending(PayloadPinError):
    """The original pin remains unreleased and no acceptance has committed."""


# What the evidence of one pin, grant or stage raises when it is damaged.
# Contention, deadline, binding and commit faults are not among these.
_DAMAGED_DECISION = (PayloadPinError, PayloadAuthorityError, PayloadAttemptError)


def _report_refused_expiry(decision: str, identifier: str, error: PayloadLedgerError) -> None:
    _log.error("share_expiry_refused", decision=decision, identifier=identifier, error_type=type(error).__name__, reason=str(error))


def _publication_id(holder: HolderKey) -> str:
    return stable_hash(("share", holder.holder_id, str(holder.generation)))


def _roles(snapshot: str, file_keys: tuple[str, ...]) -> tuple[PayloadAssociation, ...]:
    # A file and the snapshot can share bytes. Preserve both purposes even
    # when the payload is sealed and protected only once.
    return (*(PayloadAssociation("file", key, True) for key in file_keys), PayloadAssociation("snapshot", snapshot, True))


def _check_publication(conn: Connection, grant: ShareGrant, pin: UsePin) -> tuple[str, ...]:
    publication_id = _publication_id(grant.holder)
    f = associations.c
    query = (
        select(f.sha256)
        .where(f.publication_id == publication_id, f.namespace == grant.namespace, f.field_name == "file", f.retirement_id.is_(None))
        .order_by(f.sha256)
    )
    with conn.execute(query.execution_options(yield_per=_PAGE)) as rows:
        file_keys = tuple(rows.scalars())
    if {grant.grant_hash, *file_keys} != {m.sha256 for m in pin.members}:
        raise PayloadPinError("Snapshot and file roles disagree with held membership")
    receipt = PublicationReceipt(
        publication_id,
        grant.namespace,
        grant.holder,
        grant.holder.holder_id,
        "payload_grants",
        grant.holder.holder_id,
        tuple(PayloadObligation(m.sha256, m.incarnation, m.attempt_id, True) for m in pin.members),
        _roles(grant.grant_hash, file_keys),
        None,
    )
    if not matches_publication_on(conn, receipt):
        raise PayloadPinError("SHARE roles or published membership changed")
    return file_keys


def _grant_on(conn: Connection, grant_id: str, *, generation: int | None = None) -> ShareGrant:
    """An event alone must be unambiguous. Historical decisions name an exact generation."""
    _validate_id(grant_id, 64)
    query = select(grants).where(grants.c.holder_id == grant_id)
    if generation is not None:
        query = query.where(grants.c.generation == generation)
    rows = conn.execute(query.limit(2)).all()
    if len(rows) != 1:
        raise PayloadPinError("Missing or ambiguous share grant")
    row = rows[0]
    return ShareGrant(
        row.namespace, HolderKey(PayloadHolderKind(row.kind), grant_id, row.generation), row.scope, row.grant_hash, _utc(row.expires_at)
    )


def _load_pin_on(conn: Connection, binding: PayloadBinding, pin_id: str) -> UsePin:
    p, m = pin_rows.c, pin_members.c
    head = conn.execute(
        select(pin_rows).where(p.pin_id == pin_id, p.namespace == binding.namespace, p.kind == PayloadHolderKind.SHARE)
    ).one_or_none()
    if head is None:
        raise PayloadPinError("Expected the original share pin")
    query = select(m.sha256, m.incarnation, m.attempt_id).where(m.pin_id == pin_id, m.namespace == binding.namespace).order_by(m.sha256)
    with conn.execute(query.execution_options(yield_per=_PAGE)) as rows:
        members = tuple(PinMember(*row) for row in rows)
    pin = UsePin(
        pin_id,
        binding.namespace,
        HolderKey(PayloadHolderKind.SHARE, head.holder_id, head.generation),
        head.owner_id,
        _utc(head.issued_at),
        _utc(head.expires_at),
        members,
    )
    if len(members) != head.member_count or pin.manifest_hash != head.manifest_hash:
        raise PayloadPinError("Share pin manifest differs from its decision")
    return pin


def _require_read_seal_on(conn: Connection, binding: PayloadBinding, sealed: SealedAttempt) -> None:
    """A later discrepancy makes this grant unavailable. Preserve other integrity failures."""
    try:
        require_seal_on(conn, binding, sealed)
    except PayloadAttemptError as exc:
        missing = discrepancy.recorded_missing_on(conn, binding, sealed)
        if missing is None:
            raise
        raise PayloadNotFoundError(missing) from exc


def _seal_for_read_on(conn: Connection, binding: PayloadBinding, pin: UsePin, key: str) -> tuple[SealedAttempt, VerifiedMember]:
    """Recover the exact supplying seal, including prior discrepancy versions."""
    member = next((item for item in pin.members if item.sha256 == key), None)
    if member is None:
        raise PayloadPinError("Payload is outside the held share")
    h, a, q = holders.c, acquisitions.c, links.c
    owner, reservation = conn.execute(
        select(h.owner_id, h.reservation_id).where(
            h.namespace == pin.namespace,
            h.kind == pin.holder.kind,
            h.holder_id == pin.holder.holder_id,
            h.generation == pin.holder.generation,
        )
    ).one()
    authority = PayloadAuthority(pin.holder, owner, None, reservation_id=reservation)
    reports: dict[str, list[str]] = {}
    linked = select(q.sha256, q.original_event_id).where(q.attempt_id == member.attempt_id, q.namespace == binding.namespace)
    with conn.execute(linked.execution_options(yield_per=_PAGE)) as rows:
        for digest, event_id in rows:
            reports.setdefault(digest, []).append(event_id)
    query = (
        select(a.sha256, a.incarnation, a.byte_receipt)
        .where(a.attempt_id == member.attempt_id, a.namespace == binding.namespace)
        .order_by(a.sha256)
    )
    with conn.execute(query.execution_options(yield_per=_PAGE)) as rows:
        verified = tuple(
            VerifiedMember(
                digest,
                incarnation,
                receipt,
                attempt_id=member.attempt_id,
                quarantine_ids=tuple(sorted(reports[digest])) if digest in reports else (),
            )
            for digest, incarnation, receipt in rows
        )
    sealed = SealedAttempt(authority, member.attempt_id, verified)
    _require_read_seal_on(conn, binding, sealed)
    exact = next((item for item in verified if item.sha256 == key and item.incarnation == member.incarnation), None)
    if exact is None:
        raise PayloadPinError("Held payload has no exact supplying seal")
    return sealed, exact


@dataclass(frozen=True, slots=True)
class HeldShare:
    """One committed pin. Recheck it on every use, including after a worker switch."""

    _service: ShareGrants
    grant: ShareGrant
    _pin: UsePin
    file_sha256s: tuple[str, ...]

    @property
    def pin_id(self) -> str:
        return self._pin.pin_id

    @property
    def snapshot_sha256(self) -> str:
        return self.grant.grant_hash

    def _require_on(self, conn: Connection) -> None:
        pins.require_share_pin_on(conn, self._service.binding, self.grant, self._pin, owner_id=self._pin.owner_id)

    def retrieve(self, sha256: str) -> bytes:
        binding = self._service.binding
        with self._service._transaction() as conn:
            self._require_on(conn)
            sealed, member = _seal_for_read_on(conn, binding, self._pin, sha256)
        try:
            data = files.read_held(binding, member, policy=self._service.policy.reopen_policy)
        except (files.MissingPayloadError, files.PayloadUnavailableError) as exc:
            if exc.observation is not None:
                confirm = partial(discrepancy.matches_observation_on, binding=binding, observation=exc.observation)
                with self._service._decision(confirm) as conn:
                    self._require_on(conn)
                    discrepancy.observe_on(conn, binding, sealed, exc.observation)
            raise
        with self._service._transaction() as conn:
            self._require_on(conn)
            _require_read_seal_on(conn, binding, sealed)
        if data is None:
            raise PayloadPinError("Unbounded share read returned no bytes")
        return data

    def accept_import(self, *, import_id: str, destination_id: str, manifest_hash: str) -> ImportAcceptance:
        """Commit only after the destination verifies its independently durable private copy."""
        if self.grant.scope != "import" or import_id != self.pin_id:
            raise PayloadPinError("Import needs its original import-enabled pin")

        def confirmed(conn: Connection) -> bool:
            return pins.matches_import_on(conn, receipt)

        with self._service._decision(confirmed) as conn:
            receipt = pins.accept_import_on(
                conn,
                self._service.binding,
                self.grant,
                self._pin,
                import_id=import_id,
                destination_id=destination_id,
                manifest_hash=manifest_hash,
            )
        return receipt


@dataclass(frozen=True, slots=True)
class ShareGrants:
    """Issue only in the dedicated binding. Never fall back between namespaces."""

    db: LandscapeDB
    binding: PayloadBinding
    policy: RunPayloadPolicy = field(default_factory=RunPayloadPolicy, kw_only=True)

    def __post_init__(self) -> None:
        _policy(self.db, self.policy)
        if not isinstance(self.binding, PayloadBinding) or self.binding.namespace not in (SHARE_NAMESPACE, PARENT_NAMESPACE):
            raise PayloadPinError("Expected a registered payload namespace")
        _verify_root(self.binding)

    def _transaction(self) -> AbstractContextManager[Connection]:
        if liveness._active.get():
            raise liveness.NestedAcquisitionError("Share transaction inside a payload acquisition")
        return _transaction(self.db, self.policy.limits, self.policy.deadline())

    def _decision(self, confirm: Callable[[Connection], bool]) -> AbstractContextManager[Connection]:
        return durable_transaction(self.db, confirm=confirm, transaction=self._transaction)

    def _require_identity(self, grant: ShareGrant) -> None:
        if not isinstance(grant, ShareGrant) or grant.namespace != self.binding.namespace or grant.scope not in ("inspect", "import"):
            raise PayloadPinError("Expected this namespace's authenticated share grant")

    def create(self, *, grant_id: str, scope: str, expires_at: datetime, snapshot: bytes, files: tuple[bytes, ...]) -> ShareGrant:
        """Commit one unique completion event's fixed grant before signing."""
        require_no_active_transaction(self.db.engine)
        if self.binding.namespace != SHARE_NAMESPACE or scope not in ("inspect", "import"):
            raise PayloadPinError("New share grants require a dedicated root and an explicit scope")
        if type(snapshot) is not bytes or type(files) is not tuple or any(type(content) is not bytes for content in files):
            raise PayloadPinError("Expected immutable snapshot and file bytes")
        _validate_id(grant_id, 64)
        owner = uuid4().hex
        h = holders.c

        def reserved(conn: Connection) -> bool:
            return (
                conn.scalar(
                    select(h.reservation_id).where(
                        h.namespace == self.binding.namespace,
                        h.kind == PayloadHolderKind.SHARE,
                        h.holder_id == grant_id,
                        h.generation == stage.holder.generation,
                        h.owner_id == owner,
                        h.request_id == grant_id,
                        h.reserved_until == expires_at,
                        h.expires_at == expires_at,
                        h.state == PayloadHolderState.STAGING,
                    )
                )
                == stage.reservation_id
            )

        with self._decision(reserved) as conn:
            if conn.scalar(select(h.generation).where(h.kind == PayloadHolderKind.SHARE, h.holder_id == grant_id).limit(1)) is not None:
                raise PayloadPinError("A completion event cannot issue a second share grant")
            stage = reserve_holder_on(
                conn,
                self.binding,
                kind=PayloadHolderKind.SHARE,
                holder_id=grant_id,
                owner_id=owner,
                request_id=grant_id,
                expires_at=expires_at,
            )
            if stage.holder.generation != 1:
                raise PayloadPinError("Share generation already issued")

        def activated(conn: Connection) -> bool:
            return pins.matches_activation_on(conn, activation)

        try:
            ledger = _ledger(self.db, self.binding, stage, self.policy)
            contents = tuple(dict.fromkeys((snapshot, *files)))
            seals = tuple(
                ledger.acquire_many(supplied=batch, adopt=(), deadline=self.policy.deadline())
                for batch in batched(contents, self.policy.max_members, strict=False)
            )
            file_keys = tuple(sorted({sha256(content).hexdigest() for content in files}))
            digest = sha256(snapshot).hexdigest()
            with self._decision(activated) as conn:
                activation = pins.activate_share_on(
                    conn,
                    self.binding,
                    stage,
                    scope=scope,
                    grant_hash=digest,
                    expires_at=expires_at,
                    publication_id=_publication_id(stage.holder),
                    operation_id=grant_id,
                    owner_table="payload_grants",
                    owner_key=grant_id,
                    seals=seals,
                    associations=_roles(digest, file_keys),
                )
        except PayloadCommitUnknown:
            # An ACTIVE grant may already exist. Never guess at a lost commit.
            raise
        except Exception:
            self._retire(stage, expired=False)
            raise
        return activation.grant

    def remint(self, *, grant_id: str, snapshot_sha256: str, expires_at: datetime) -> ShareGrant:
        """Check the original event, then verify its snapshot under a new committed pin."""
        with self._transaction() as conn:
            grant = _grant_on(conn, grant_id)
            self._require_identity(grant)
            if grant.grant_hash != snapshot_sha256 or grant.expires_at != expires_at:
                raise PayloadPinError("Share no longer matches the original completion event")
        with self.hold(grant, owner_id=uuid4().hex) as held:
            try:
                held.retrieve(snapshot_sha256)
            except PayloadNotFoundError as exc:
                raise PayloadPinError("Share payload was quarantined after its grant was sealed") from exc
        with self._transaction() as conn:
            pins.require_grant_on(conn, self.binding, grant)
        return grant

    @contextmanager
    def hold(self, grant: ShareGrant, *, owner_id: str) -> Iterator[HeldShare]:
        self._require_identity(grant)

        def confirmed(conn: Connection) -> bool:
            return pins.matches_pin_on(conn, pin)

        with self._decision(confirmed) as conn:
            pin = pins.issue_share_pin_on(conn, self.binding, grant, pin_id=uuid4().hex, owner_id=owner_id, duration=_PIN_DURATION)
            file_keys = _check_publication(conn, grant, pin)
        try:
            yield HeldShare(self, grant, pin, file_keys)
        finally:
            self._release(pin, expired=False)

    def _release(self, pin: UsePin, *, expired: bool) -> None:
        with self._decision(partial(pins.matches_release_on, pin=pin)) as conn:
            if expired:
                pins.expire_pin_on(conn, self.binding, pin)
            else:
                pins.release_pin_on(conn, self.binding, pin)

    def close(self, grant: ShareGrant, *, expired: bool = False) -> None:
        """Stop new use. Existing pins and D19 retirement remain separate decisions."""
        self._require_identity(grant)
        disposition = stable_hash(("share-close", grant.namespace, grant.holder.holder_id, str(grant.holder.generation)))
        with self._decision(partial(pins.matches_close_on, grant=grant, retirement_id=disposition)) as conn:
            if expired:
                pins.expire_grant_on(conn, self.binding, grant, retirement_id=disposition)
            else:
                pins.close_grant_on(conn, self.binding, grant, retirement_id=disposition)

    def resolve_import(self, grant: ShareGrant, *, import_id: str, destination_id: str, manifest_hash: str) -> ImportAcceptance | None:
        """Resolve an exact handoff, or prove that the original pin has settled without one.

        None permits cleanup only for the private destination tagged by this import.
        A live, unknown, or contradictory pin never permits cleanup.
        """
        self._require_identity(grant)
        if grant.scope != "import":
            raise PayloadPinError("Share is inspection only")
        _validate_id(import_id, 64)
        _validate_id(destination_id, 128)
        _check_digest(manifest_hash)
        i = imports.c
        with self._transaction() as conn:
            pins.lock_pin_holder_on(conn, self.binding, grant.holder)
            recheck_payload_binding(conn, self.binding)
            if _grant_on(conn, grant.holder.holder_id, generation=grant.holder.generation) != grant:
                raise PayloadPinError("Share grant does not match the import")
            pin = _load_pin_on(conn, self.binding, import_id)
            if pin.holder != grant.holder:
                raise PayloadPinError("Import is outside this share")
            rows = conn.execute(select(imports).where(or_(i.import_id == import_id, i.destination_id == destination_id)).limit(2)).all()
            if not rows:
                if pins.matches_release_on(conn, pin):
                    return None
                if pins.matches_pin_on(conn, pin):
                    # Elapsed time alone cannot settle the original pin.
                    raise ImportPending("Shared import awaits acceptance or pin release")
            if len(rows) != 1:
                raise PayloadPinError("Expected one exact acceptance or a committed release")
            receipt = ImportAcceptance(import_id, import_id, destination_id, manifest_hash, _utc(rows[0].accepted_at))
            if not pins.matches_import_on(conn, receipt) or not (pins.matches_release_on(conn, pin) or pins.matches_pin_on(conn, pin)):
                raise PayloadPinError("Unknown import acceptance")
            return receipt

    def _retire(self, stage: PayloadAuthority, *, expired: bool) -> None:
        disposition = stable_hash(("share-stage", stage.reservation_id))

        def confirmed(conn: Connection) -> bool:
            h = holders.c
            retired = conn.scalar(
                select(h.retirement_id).where(
                    h.namespace == self.binding.namespace,
                    h.kind == stage.holder.kind,
                    h.holder_id == stage.holder.holder_id,
                    h.generation == stage.holder.generation,
                    h.reservation_id == stage.reservation_id,
                    h.owner_id == stage.worker_id,
                    h.state == PayloadHolderState.RETIRED,
                )
            )
            if retired != disposition:
                return False
            require_holder_attempt_dispositions_on(conn, self.binding, holder=stage.holder)
            return True

        with self._decision(confirmed) as conn:
            if expired:
                row = _lock_holder(conn, self.binding, stage)
                if row.expires_at is None or _utc(row.expires_at) > read_landscape_decision_time(conn):
                    raise PayloadPinError("Share stage has not expired")
            retire_staging_on(conn, self.binding, stage, retirement_id=disposition)

    def cleanup(self, *, limit: int) -> int:
        """Settle at most one bounded page of expired SHARE decisions. Never remove payload bytes.

        A decision whose own evidence is damaged is reported and stays
        unsettled. A fault of the store or the transaction ends the pass.
        """
        if type(limit) is not int or not 1 <= limit <= _PAGE:
            raise PayloadPinError("Invalid share cleanup batch size")
        p, g, h = pin_rows.c, grants.c, holders.c
        namespace = self.binding.namespace
        with self._transaction() as conn:
            cutoff = read_landscape_decision_time(conn)
            pin_ids = conn.scalars(
                select(p.pin_id)
                .where(
                    p.namespace == namespace,
                    p.kind == PayloadHolderKind.SHARE,
                    p.released_at.is_(None),
                    p.expires_at <= cutoff,
                )
                .order_by(p.expires_at, p.pin_id)
                .limit(limit)
            ).all()
            grant_ids = conn.execute(
                select(g.holder_id, g.generation)
                .where(
                    g.namespace == namespace,
                    g.closed_at.is_(None),
                    g.expires_at <= cutoff,
                )
                .order_by(g.expires_at, g.holder_id, g.generation)
                .limit(limit - len(pin_ids))
            ).all()
            stages = conn.execute(
                select(h.holder_id, h.generation, h.owner_id, h.reservation_id)
                .where(
                    h.namespace == namespace,
                    h.kind == PayloadHolderKind.SHARE,
                    h.state == PayloadHolderState.STAGING,
                    h.expires_at <= cutoff,
                )
                .order_by(h.expires_at, h.holder_id, h.generation)
                .limit(limit - len(pin_ids) - len(grant_ids))
            ).all()
        settled = 0
        for pin_id in pin_ids:
            try:
                with self._transaction() as conn:
                    pin = _load_pin_on(conn, self.binding, pin_id)
                self._release(pin, expired=True)
            except _DAMAGED_DECISION as exc:
                _report_refused_expiry("pin", pin_id, exc)
                continue
            settled += 1
        for grant_id, generation in grant_ids:
            try:
                with self._transaction() as conn:
                    grant = _grant_on(conn, grant_id, generation=generation)
                self.close(grant, expired=True)
            except _DAMAGED_DECISION as exc:
                _report_refused_expiry("grant", grant_id, exc)
                continue
            settled += 1
        for holder_id, generation, owner_id, reservation in stages:
            try:
                key = HolderKey(PayloadHolderKind.SHARE, holder_id, generation)
                self._retire(PayloadAuthority(key, owner_id, None, reservation_id=reservation), expired=True)
            except _DAMAGED_DECISION as exc:
                _report_refused_expiry("stage", holder_id, exc)
                continue
            settled += 1
        return settled
