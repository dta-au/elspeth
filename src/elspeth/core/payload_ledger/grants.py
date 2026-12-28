"""Frozen review issues and the irrevocable decision for each private import."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import structlog
from sqlalchemy import Connection, or_, select

from elspeth.contracts.payload_identity import (
    ImportAcceptance,
    PayloadBinding,
    PayloadGrantError,
    PayloadLedgerError,
    ShareGrant,
    _check_digest,
    _check_time,
    _validate_id,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_imports_table as imports
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files as storage
from elspeth.core.payload_ledger.arbitration import _transaction
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.provisioning import SHARE_NAMESPACE, require_ready_registration_on
from elspeth.core.payload_ledger.runtime import _policy, _verify_root
from elspeth.core.payload_ledger.uses import PayloadUse, membership_uses, write_uses_on

_log = structlog.get_logger()
_PAGE = 100


class ImportPending(PayloadGrantError):
    """An open, unexpired issue could still accept the private copy."""


def _report_refused_expiry(decision: str, identifier: str, error: PayloadLedgerError) -> None:
    _log.error("share_expiry_refused", decision=decision, identifier=identifier, error_type=type(error).__name__, reason=str(error))


def _utc(value: datetime) -> datetime:
    """SQLite returns stored UTC values without a timezone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _grant_on(conn: Connection, grant_id: str, *, lock: bool = False) -> tuple[ShareGrant, datetime | None]:
    _validate_id(grant_id, 64)
    query = select(grants).where(grants.c.grant_id == grant_id)
    row = conn.execute(query.with_for_update() if lock else query).one_or_none()
    if row is None:
        raise PayloadGrantError("Missing review issue")
    grant = ShareGrant(row.namespace, grant_id, row.scope, row.grant_hash, _utc(row.expires_at))
    return grant, None if row.closed_at is None else _utc(row.closed_at)


def _uses_on(conn: Connection, grant: ShareGrant, import_id: str | None = None) -> tuple[PayloadUse, ...]:
    u = uses.c
    owner, kind = (grant.grant_id, "GRANT") if import_id is None else (import_id, "IMPORT")
    query = select(uses).where(u.namespace == grant.namespace, u.owner_kind == kind, u.owner_id == owner).order_by(u.purpose, u.digest)
    with conn.execute(query.execution_options(yield_per=_PAGE)) as rows:
        return tuple(PayloadUse(*row) for row in rows)


@dataclass(frozen=True, slots=True)
class HeldShare:
    """Each read checks the signed issue and its exact membership on both sides of file I/O."""

    _service: ShareGrants
    grant: ShareGrant
    import_id: str
    file_sha256s: tuple[str, ...]
    expires_at: datetime

    @property
    def snapshot_sha256(self) -> str:
        return self.grant.grant_hash

    def require_live(self) -> None:
        with self._service._transaction() as conn:
            self._service._require_on(conn, self.grant, self.expires_at, self.file_sha256s)

    def retrieve(self, sha256: str) -> bytes:
        if sha256 != self.snapshot_sha256 and sha256 not in self.file_sha256s:
            raise PayloadGrantError("Payload outside the review")
        service = self._service
        self.require_live()
        data = storage.read(service.binding, sha256, policy=service.policy.reopen_policy)
        self.require_live()
        if data is None:
            raise PayloadGrantError("Unbounded share read returned no bytes")
        return data

    def accept_import(self, *, import_id: str, destination_id: str, manifest_hash: str) -> ImportAcceptance:
        if import_id != self.import_id:
            raise PayloadGrantError("Expected the original private copy")
        receipt = self._service._decide_import(self.grant, import_id, destination_id, manifest_hash, held=self)
        if receipt is None:
            raise PayloadGrantError("This transfer has been released")
        return receipt


@dataclass(frozen=True, slots=True)
class ShareGrants:
    """Issue only in the dedicated binding. Never fall back between namespaces."""

    db: LandscapeDB
    binding: PayloadBinding
    policy: RunPayloadPolicy = field(default_factory=RunPayloadPolicy, kw_only=True)

    def __post_init__(self) -> None:
        _policy(self.db, self.policy)
        if not isinstance(self.binding, PayloadBinding) or self.binding.namespace != SHARE_NAMESPACE:
            raise PayloadGrantError("Expected a registered payload namespace")
        _verify_root(self.binding)

    def _transaction(self) -> AbstractContextManager[Connection]:
        return _transaction(self.db, self.policy.limits, self.policy.deadline())

    def _decision(self, confirm: Callable[[Connection], bool]) -> AbstractContextManager[Connection]:
        return durable_transaction(self.db, confirm=confirm, transaction=self._transaction)

    def _require_on(
        self, conn: Connection, grant: ShareGrant, expires_at: datetime, files: tuple[str, ...] | None = None
    ) -> tuple[str, ...]:
        current, closed = _grant_on(conn, grant.grant_id, lock=True)
        recheck_payload_binding(conn, self.binding)
        if current != grant or grant.namespace != self.binding.namespace or closed is not None:
            raise PayloadGrantError("Expected the exact open review issue")
        facts = _uses_on(conn, grant)
        if files is None:
            files = tuple(use.digest for use in facts if use.purpose == "CONTENT")
        if facts != self._facts(grant, files) or not read_landscape_decision_time(conn) < expires_at <= grant.expires_at:
            raise PayloadGrantError("Review expired or membership differs")
        return files

    def _facts(self, grant: ShareGrant, files: tuple[str, ...]) -> tuple[PayloadUse, ...]:
        return membership_uses(
            namespace=grant.namespace,
            owner_kind="GRANT",
            owner_id=grant.grant_id,
            content=files,
            snapshot=grant.grant_hash,
        )

    def create(self, *, grant_id: str, scope: str, expires_at: datetime, snapshot: bytes, files: tuple[bytes, ...]) -> ShareGrant:
        """Commit one unique completion event's fixed grant before signing."""
        require_no_active_transaction(self.db.engine)
        if type(snapshot) is not bytes or type(files) is not tuple or any(type(content) is not bytes for content in files):
            raise PayloadGrantError("Expected immutable snapshot and file bytes")
        grant = ShareGrant(self.binding.namespace, grant_id, scope, sha256(snapshot).hexdigest(), expires_at)
        keys = tuple(sorted({sha256(data).hexdigest() for data in files}))
        facts = self._facts(grant, keys)
        with self._transaction() as conn:
            recheck_payload_binding(conn, self.binding)
            if grant.expires_at <= read_landscape_decision_time(conn):
                raise PayloadGrantError("Review expired")
        for data in dict.fromkeys((snapshot, *files)):
            storage.install(self.binding, sha256(data).hexdigest(), data, policy=self.policy.reopen_policy)

        def confirmed(conn: Connection) -> bool:
            require_ready_registration_on(conn, self.binding)
            return (
                _grant_on(conn, grant_id) == (grant, None)
                and _uses_on(conn, grant) == facts
                and conn.scalar(select(grants.c.grant_id).where(grants.c.grant_id == grant_id, grants.c.opened_at == opened)) == grant_id
            )

        with self._decision(confirmed) as conn:
            recheck_payload_binding(conn, self.binding)
            opened = read_landscape_decision_time(conn)
            if opened >= expires_at:
                raise PayloadGrantError("Review expired before issue")
            conn.execute(
                grants.insert().values(
                    grant_id=grant_id,
                    namespace=grant.namespace,
                    scope=scope,
                    grant_hash=grant.grant_hash,
                    opened_at=opened,
                    expires_at=expires_at,
                )
            )
            write_uses_on(conn, facts)
        return grant

    def remint(self, *, grant_id: str, snapshot_sha256: str, expires_at: datetime, bearer_expires_at: datetime) -> tuple[HeldShare, bytes]:
        """Check both expiry limits and return the verified snapshot for the issuer's scope check."""
        with self._transaction() as conn:
            grant, _ = _grant_on(conn, grant_id)
            if grant.grant_hash != snapshot_sha256 or grant.expires_at != expires_at:
                raise PayloadGrantError("Share no longer matches the original completion event")
        with self.hold(grant, expires_at=bearer_expires_at) as held:
            return held, held.retrieve(snapshot_sha256)

    @contextmanager
    def hold(self, grant: ShareGrant, *, expires_at: datetime) -> Iterator[HeldShare]:
        """A reminted bearer may expire before its original grant."""
        _check_time(expires_at)
        with self._transaction() as conn:
            keys = self._require_on(conn, grant, expires_at)
        yield HeldShare(self, grant, uuid4().hex, keys, expires_at)

    def close(self, grant: ShareGrant, *, expired: bool = False) -> None:
        def confirmed(conn: Connection) -> bool:
            require_ready_registration_on(conn, self.binding)
            return _grant_on(conn, grant.grant_id) == (grant, closed)

        with self._decision(confirmed) as conn:
            current, closed = _grant_on(conn, grant.grant_id, lock=True)
            recheck_payload_binding(conn, self.binding)
            if current != grant or grant.namespace != self.binding.namespace:
                raise PayloadGrantError("Review identity differs")
            if closed is None:
                closed = read_landscape_decision_time(conn)
                if expired and closed < grant.expires_at:
                    raise PayloadGrantError("Review still open")
                conn.execute(grants.update().where(grants.c.grant_id == grant.grant_id).values(closed_at=closed))

    def resolve_import(self, grant: ShareGrant, *, import_id: str, destination_id: str, manifest_hash: str) -> ImportAcceptance | None:
        return self._decide_import(grant, import_id, destination_id, manifest_hash, held=None)

    def _decide_import(
        self, grant: ShareGrant, import_id: str, destination_id: str, manifest_hash: str, *, held: HeldShare | None
    ) -> ImportAcceptance | None:
        """Serialize acceptance and irrevocable release on the issue. The manifest binds the Sessions request and exact copy."""
        if grant.scope != "import" or grant.namespace != self.binding.namespace:
            raise PayloadGrantError("Expected the original import-enabled issue")
        _validate_id(import_id, 64)
        _validate_id(destination_id, 128)
        _check_digest(manifest_hash)
        i = imports.c
        query = select(imports).where(or_(i.import_id == import_id, i.destination_id == destination_id))

        def confirmed(conn: Connection) -> bool:
            require_ready_registration_on(conn, self.binding)
            row = conn.execute(query).one_or_none()
            return (
                row is not None
                and (row.import_id, row.destination_id, row.manifest_hash, row.grant_id, row.accepted, _utc(row.decided_at))
                == (import_id, destination_id, manifest_hash, grant.grant_id, accepted, when)
                and _grant_on(conn, grant.grant_id)[0] == grant
                and _uses_on(conn, grant, import_id) == expected
            )

        with self._decision(confirmed) as conn:
            current, closed = _grant_on(conn, grant.grant_id, lock=True)
            recheck_payload_binding(conn, self.binding)
            if current != grant:
                raise PayloadGrantError("Import issue differs")
            original = _uses_on(conn, grant)
            files = held.file_sha256s if held is not None else tuple(use.digest for use in original if use.purpose == "CONTENT")
            if original != self._facts(grant, files):
                raise PayloadGrantError("Original review membership differs")
            row = conn.execute(query).one_or_none()
            if row is not None:
                accepted, when = row.accepted, _utc(row.decided_at)
                if accepted and when >= grant.expires_at:
                    raise PayloadGrantError("Invalid import time")
            else:
                accepted = held is not None
                when = read_landscape_decision_time(conn)
                if not accepted and closed is None and when < grant.expires_at:
                    raise ImportPending("Review can still accept the private copy")
                if held is not None and (closed is not None or not when < held.expires_at <= grant.expires_at):
                    raise PayloadGrantError("Review closed before acceptance")
                conn.execute(
                    imports.insert().values(
                        import_id=import_id,
                        destination_id=destination_id,
                        manifest_hash=manifest_hash,
                        grant_id=grant.grant_id,
                        accepted=accepted,
                        decided_at=when,
                    )
                )
            expected = membership_uses(
                namespace=grant.namespace,
                owner_kind="IMPORT",
                owner_id=import_id,
                content=(use.digest for use in original) if accepted else (),
            )
            if row is None:
                write_uses_on(conn, expected)
            if not confirmed(conn):
                raise PayloadGrantError("Conflicting import decision or copy")
        return ImportAcceptance(import_id, grant.grant_id, destination_id, manifest_hash, when) if accepted else None

    def cleanup(self, *, limit: int) -> int:
        """Close one bounded page of expired issues."""
        if type(limit) is not int or not 1 <= limit <= _PAGE:
            raise PayloadGrantError("Invalid share cleanup batch size")
        g = grants.c
        with self._transaction() as conn:
            cutoff = read_landscape_decision_time(conn)
            ids = conn.scalars(
                select(g.grant_id)
                .where(g.namespace == self.binding.namespace, g.closed_at.is_(None), g.expires_at <= cutoff)
                .order_by(g.expires_at, g.grant_id)
                .limit(limit)
            ).all()
        settled = 0
        for grant_id in ids:
            try:
                with self._transaction() as conn:
                    grant, _ = _grant_on(conn, grant_id)
                self.close(grant, expired=True)
            except PayloadGrantError as exc:
                _report_refused_expiry("grant", grant_id, exc)
                continue
            settled += 1
        return settled
