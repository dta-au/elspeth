"""Read-only diagnostic access to one run's published payloads.

The durable claim protects the canonical name. Inspection never takes a seat
or restores a missing name. Recheck that same claim after every filesystem
lookup, including failures, so concurrent retirement is reported as purge.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Never

from sqlalchemy import and_, select

from elspeth.contracts.payload_admission import VerifiedMember
from elspeth.contracts.payload_identity import HolderKey, PayloadHolderKind, PayloadLedgerError, PayloadRunMode, _check_digest
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.schema import (
    PayloadHolderState,
    payload_acquisition_quarantines_table,
    payload_claims_table,
    payload_holders_table,
    payload_publications_table,
    runs_table,
)
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.admission import run_header_publication_keys
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.pins import published_members
from elspeth.core.payload_ledger.protection import require_unfrozen_on
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root, require_ready_registration_on

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy import Connection

    from elspeth.core.landscape.database import LandscapeDB


def run_is_marked(db: LandscapeDB, run_id: str) -> bool:
    """Advisory only. Each acquisition must recheck the mark under authority."""
    r = runs_table.c
    with db.read_only_connection() as conn:
        return conn.scalar(select(r.payloads_purged_at).where(r.run_id == run_id)) is not None


def run_requires_payload_binding(db: LandscapeDB, run_id: str) -> bool:
    """Select recovery storage from the immutable admission, never a count of pending attempts.

    The replacement leader checks the binding and displaced claims under lock.
    A follower may still submit a claim between this read and that transaction.
    """
    r = runs_table.c
    with db.read_only_connection() as conn:
        mode = conn.scalar(select(r.payload_mode).where(r.run_id == run_id))
    if mode == PayloadRunMode.RUNNABLE:
        return True
    if mode in (PayloadRunMode.AUDIT_ONLY, PayloadRunMode.CANCELLED):
        return False
    raise PayloadBindingError("Recovery requires a run with a recorded payload admission")


class DiagnosticPayloadStore:
    """A read-only adapter for the PayloadStore expected by Landscape queries."""

    def __init__(self, db: LandscapeDB, root: Path, *, run_id: str, policy: RunPayloadPolicy | None = None) -> None:
        require_no_active_transaction(db.engine)
        self._db = db
        self._binding = require_ready_payload_root(db, root)
        self._run_id = run_id
        self._policy = (policy if policy is not None else RunPayloadPolicy()).reopen_policy

    def store(self, content: bytes) -> Never:
        """The Landscape query interface accepts a full PayloadStore."""
        raise PayloadBindingError("Diagnostic access cannot store payloads")

    def _holder_on(self, conn: Connection, key: str) -> HolderKey:
        r, h, p = runs_table.c, payload_holders_table.c, payload_publications_table.c
        header = conn.execute(
            select(r.payloads_purged_at, r.payload_mode, r.payload_generation, h.reservation_id)
            .outerjoin_from(
                runs_table,
                payload_holders_table,
                and_(
                    h.kind == r.payload_holder_kind,
                    h.kind == PayloadHolderKind.RUN,
                    h.holder_id == r.run_id,
                    h.generation == r.payload_generation,
                    h.namespace == self._binding.namespace,
                    h.state == PayloadHolderState.ACTIVE,
                ),
            )
            .where(r.run_id == self._run_id)
        ).one_or_none()
        if header is not None and header.payloads_purged_at is not None:
            raise PayloadNotFoundError(key)
        if header is None or header.payload_mode != PayloadRunMode.RUNNABLE or header.reservation_id is None:
            raise IntegrityError("No active payload generation for the requested run")
        publication, operation = run_header_publication_keys(header.reservation_id)
        if (
            conn.scalar(
                select(p.publication_id).where(
                    p.publication_id == publication,
                    p.operation_id == operation,
                    p.owner_table == "runs",
                    p.owner_key == self._run_id,
                    p.kind == PayloadHolderKind.RUN,
                    p.holder_id == self._run_id,
                    p.generation == header.payload_generation,
                    p.namespace == self._binding.namespace,
                )
            )
            is None
        ):
            raise IntegrityError("Missing payload admission for the requested run")
        return HolderKey(PayloadHolderKind.RUN, self._run_id, header.payload_generation)

    def _member(self, key: str, previous: VerifiedMember | None = None) -> VerifiedMember:
        require_no_active_transaction(self._db.engine)
        _check_digest(key)
        if require_ready_payload_root(self._db, self._binding.root) != self._binding:
            raise PayloadBindingError("Diagnostic payload binding changed")
        with self._db.read_only_connection() as conn:
            require_ready_registration_on(conn, self._binding)
            holder = self._holder_on(conn, key)
            c = payload_claims_table.c
            query = published_members(self._binding, holder).where(c.sha256 == key)
            if previous is not None:
                query = query.where(c.attempt_id == previous.attempt_id)
            result = conn.execute(query.order_by(c.attempt_id).limit(1)).one_or_none()
            if result is None:
                # On PostgreSQL, a retirement can commit after the first SELECT.
                self._holder_on(conn, key)
                raise IntegrityError("No live publication for this run's payload")
            require_unfrozen_on(conn, self._binding, ((key, result.incarnation),))
            q = payload_acquisition_quarantines_table.c
            reports = select(q.original_event_id).where(
                q.namespace == self._binding.namespace, q.sha256 == key, q.attempt_id == result.attempt_id
            )
            member = VerifiedMember(
                key,
                result.incarnation,
                result.byte_receipt,
                attempt_id=result.attempt_id,
                quarantine_ids=tuple(conn.scalars(reports.order_by(q.original_event_id))),
            )
            if previous is not None and member != previous:
                raise IntegrityError("Payload evidence changed during inspection")
            return member

    def _read(self, key: str, max_bytes: int | None) -> bytes | None:
        member = self._member(key)
        try:
            data = files.read_held(self._binding, member, policy=self._policy, max_bytes=max_bytes)
        except (IntegrityError, PayloadLedgerError, OSError):
            self._member(key, member)
            raise
        self._member(key, member)
        return data

    def retrieve(self, content_hash: str) -> bytes:
        data = self._read(content_hash, None)
        assert data is not None
        return data

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        return self._read(content_hash, max_bytes)

    def exists(self, content_hash: str) -> bool:
        try:
            self.retrieve_bounded(content_hash, max_bytes=0)
        except PayloadNotFoundError:
            return False
        return True
