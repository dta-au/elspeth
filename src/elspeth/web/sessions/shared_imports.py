"""Durable recipient custody of a shared import, independent of its source.

No Landscape operation runs while a Sessions connection is checked out.
The immutable grant hash identifies the canonical snapshot which names
every file digest, length, name, MIME type and binding in order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, timedelta
from enum import StrEnum
from hashlib import sha256
from itertools import batched
from typing import TYPE_CHECKING, get_args
from uuid import UUID

import structlog
from sqlalchemy import ColumnElement, Connection, Engine, RowMapping, func, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from elspeth.contracts.auth import AuthProviderType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.payload_identity import (
    HolderKey,
    ImportAcceptance,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadPinError,
    ShareGrant,
)
from elspeth.core.payload_ledger.grants import ImportPending, ShareGrants
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.resource_identity import canonical_resource_uuid
from elspeth.web.sessions.models import (
    blobs_table,
    composition_states_table,
    identities_table,
    session_operation_fences_table,
    sessions_table,
)
from elspeth.web.sessions.models import shared_import_attempts_table as attempts
from elspeth.web.sessions.models import shared_import_files_table as files
from elspeth.web.sessions.models import shared_imports_table as imports
from elspeth.web.sessions.state_envelope import unwrap_state_column
from elspeth.web.sessions.time_normalization import restore_utc

if TYPE_CHECKING:
    from elspeth.web.sessions.routes.composer.state import SharedImportFacts

_METADATA = tuple(column for column in imports.c if column.name != "snapshot")
_FILE_PAGE = 100
_OPEN_LIMIT = 10

_log = structlog.get_logger()


class ImportConflict(Exception):
    """An operation key has already been used for another import."""


class ImportGone(Exception):
    """A settled destination must never be recreated by retrying its transfer."""


class ImportCapacityExceeded(Exception):
    """The recipient must settle an outstanding import before preparing another."""


class ImportStatus(StrEnum):
    PREPARED = "PREPARED"
    ACCEPTED = "ACCEPTED"
    PUBLISHED = "PUBLISHED"
    DISCARDED = "DISCARDED"


def _is_provider(value: str) -> bool:
    """Validate the Sessions String column before admitting its browser provider."""
    return type(value) is str and value in get_args(AuthProviderType)


@dataclass(frozen=True, slots=True)
class ImportRequest:
    user_id: str
    auth_provider_type: AuthProviderType
    request_id: UUID
    token_hash: str
    keyed: bool

    def __post_init__(self) -> None:
        if (
            type(self.user_id) is not str
            or not self.user_id.strip()
            or not _is_provider(self.auth_provider_type)
            or type(self.request_id) is not UUID
            or type(self.token_hash) is not str
            or not is_lower_sha256_hex(self.token_hash)
            or type(self.keyed) is not bool
        ):
            raise AuditIntegrityError("Invalid shared import recipient or request identity")


@dataclass(frozen=True, slots=True)
class CopyManifest:
    request: ImportRequest
    import_id: str
    destination_id: UUID
    grant: ShareGrant
    source_session_id: UUID
    source_state_id: UUID
    file_count: int
    size_bytes: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.request, ImportRequest)
            or type(self.import_id) is not str
            or not 1 <= len(self.import_id) <= 64
            or "\x00" in self.import_id
            or type(self.destination_id) is not UUID
            or not isinstance(self.grant, ShareGrant)
            or self.grant.scope != "import"
            or type(self.source_session_id) is not UUID
            or type(self.source_state_id) is not UUID
            or type(self.file_count) is not int
            or not 0 <= self.file_count < 2**31
            or type(self.size_bytes) is not int
            or not 0 < self.size_bytes < 2**63
        ):
            raise AuditIntegrityError("Invalid shared import copy manifest")

    @property
    def manifest_hash(self) -> str:
        # The signed snapshot is itself a closed, ordered file manifest.
        # Bind its hash to the exact acquiring principal and destination.
        return stable_hash(
            (
                "shared-import",
                self.request.auth_provider_type,
                self.request.user_id,
                str(self.request.request_id),
                self.request.keyed,
                self.request.token_hash,
                self.import_id,
                str(self.destination_id),
                self.grant.namespace,
                self.grant.holder.holder_id,
                str(self.grant.holder.generation),
                self.grant.scope,
                self.grant.grant_hash,
                self.grant.expires_at.astimezone(UTC).isoformat(),
                str(self.source_session_id),
                str(self.source_state_id),
                self.file_count,
                str(self.size_bytes),
            )
        )


@dataclass(frozen=True, slots=True)
class PreparedImport:
    """The exact verified snapshot and each distinct frozen file in manifest order."""

    manifest: CopyManifest
    snapshot: bytes = field(repr=False)
    files: tuple[bytes, ...] = field(repr=False)

    def __post_init__(self) -> None:
        from elspeth.web.shareable_reviews.service import ShareableReviewService

        if (
            not isinstance(self.manifest, CopyManifest)
            or type(self.snapshot) is not bytes
            or sha256(self.snapshot).hexdigest() != self.manifest.grant.grant_hash
            or type(self.files) is not tuple
            or len(self.files) != self.manifest.file_count
        ):
            raise AuditIntegrityError("Shared import snapshot or file count differs from its manifest")
        snapshot = ShareableReviewService.parse_snapshot(self.snapshot)
        if not snapshot.import_allowed or len(snapshot.files) != len(self.files):
            raise AuditIntegrityError("Shared import requires its complete importable snapshot")
        total = len(self.snapshot)
        for entry, content in zip(snapshot.files, self.files, strict=True):
            if type(content) is not bytes or len(content) != entry["size_bytes"] or sha256(content).hexdigest() != entry["sha256"]:
                raise AuditIntegrityError("Shared import file differs from its snapshot")
            total += len(content)
        if total != self.manifest.size_bytes:
            raise AuditIntegrityError("Shared import copy has a different byte count")


@dataclass(frozen=True, slots=True)
class ImportRecord:
    manifest: CopyManifest
    status: ImportStatus
    receipt: ImportAcceptance | None
    session_id: UUID | None
    state_id: UUID | None

    def __post_init__(self) -> None:
        if not isinstance(self.manifest, CopyManifest) or not isinstance(self.status, ImportStatus):
            raise AuditIntegrityError("Invalid shared import record")
        if self.receipt is not None and (
            not isinstance(self.receipt, ImportAcceptance)
            or self.receipt.import_id != self.manifest.import_id
            or self.receipt.pin_id != self.manifest.import_id
            or self.receipt.destination_id != str(self.manifest.destination_id)
            or self.receipt.manifest_hash != self.manifest.manifest_hash
            or self.receipt.accepted_at >= self.manifest.grant.expires_at
            or self.status is ImportStatus.PREPARED
        ):
            raise AuditIntegrityError("Shared import acceptance differs from its exact destination")
        if self.status in (ImportStatus.ACCEPTED, ImportStatus.PUBLISHED) and self.receipt is None:
            raise AuditIntegrityError("Shared import is missing its acceptance")
        if self.status is ImportStatus.PUBLISHED:
            if type(self.session_id) is not UUID or type(self.state_id) is not UUID:
                raise AuditIntegrityError("Published import is missing its result")
        elif self.session_id is not None or self.state_id is not None:
            raise AuditIntegrityError("Unpublished import cannot have a result")


def _record(row: RowMapping) -> ImportRecord:
    """Read one stored record. A row that does not form one is damage, whatever column holds it."""
    try:
        return _parse_record(row)
    except PayloadLedgerError as exc:
        raise AuditIntegrityError("Stored shared import record cannot be read") from exc


def _report_damaged(import_id: str, error: AuditIntegrityError) -> None:
    """Record a damaged import that a cleanup pass leaves untouched.

    The pass runs inside another user's request, so the damage must not end
    it. The record's own reads and writes still fail closed.
    """
    _log.error("shared_import_record_damaged", import_id=import_id, reason=str(error))


def _stored_uuid(value: str) -> UUID:
    if canonical_resource_uuid(value) is None:
        raise AuditIntegrityError("Stored shared import identifier is not a UUID")
    return UUID(value)


def _parse_record(row: RowMapping) -> ImportRecord:
    manifest = CopyManifest(
        ImportRequest(row["user_id"], row["auth_provider_type"], _stored_uuid(row["request_id"]), row["token_hash"], row["keyed"]),
        row["import_id"],
        _stored_uuid(row["destination_id"]),
        ShareGrant(
            row["namespace"],
            HolderKey(PayloadHolderKind.SHARE, row["grant_id"], row["generation"]),
            "import",
            row["grant_hash"],
            restore_utc(row["grant_expires_at"]).astimezone(UTC),
        ),
        _stored_uuid(row["source_session_id"]),
        _stored_uuid(row["source_state_id"]),
        row["file_count"],
        row["size_bytes"],
    )
    if row["manifest_hash"] != manifest.manifest_hash:
        raise AuditIntegrityError("Shared import metadata differs from its manifest")
    receipt = (
        None
        if row["accepted_at"] is None
        else ImportAcceptance(
            manifest.import_id,
            manifest.import_id,
            str(manifest.destination_id),
            row["manifest_hash"],
            restore_utc(row["accepted_at"]).astimezone(UTC),
        )
    )
    return ImportRecord(
        manifest,
        ImportStatus(row["status"]),
        receipt,
        None if row["session_id"] is None else _stored_uuid(row["session_id"]),
        None if row["state_id"] is None else _stored_uuid(row["state_id"]),
    )


def _locked_record(conn: Connection, manifest: CopyManifest) -> ImportRecord:
    row = conn.execute(select(*_METADATA).where(imports.c.import_id == manifest.import_id).with_for_update()).mappings().one()
    current = _record(row)
    if current.manifest != manifest:
        raise AuditIntegrityError("Expected this exact shared import")
    return current


def visible_session() -> ColumnElement[bool]:
    """Provisional destinations become visible only in the successful seed transaction."""
    return ~select(attempts.c.session_id).where(attempts.c.session_id == sessions_table.c.id).exists()


def _require_owner_on(conn: Connection, manifest: CopyManifest, session_id: str) -> None:
    s = sessions_table.c
    if (
        conn.scalar(
            select(s.id).where(
                s.id == session_id,
                s.user_id == manifest.request.user_id,
                s.auth_provider_type == manifest.request.auth_provider_type,
                s.archived_at.is_(None),
            )
        )
        is None
    ):
        raise AuditIntegrityError("A shared import requires the exact live recipient")


def _require_draft_on(conn: Connection, record: ImportRecord, session_id: str) -> None:
    """The ordinary archive path may only receive a matching, unseeded draft."""
    _require_owner_on(conn, record.manifest, session_id)
    c = composition_states_table.c
    if (
        record.receipt is None
        or str(record.session_id) == session_id
        or conn.scalar(select(c.id).where(c.session_id == session_id).limit(1)) is not None
    ):
        raise AuditIntegrityError("Expected an unpublished shared import destination")


def attach_import_on(conn: Connection, record: ImportRecord, *, session_id: UUID) -> None:
    """Bind one provisional session in the initial CREATE-fence transaction."""
    if not isinstance(record, ImportRecord) or record.status is not ImportStatus.ACCEPTED:
        raise AuditIntegrityError("Expected an accepted shared import")
    if _locked_record(conn, record.manifest) != record:
        raise ImportConflict("This shared import has already settled")
    _require_draft_on(conn, record, str(session_id))
    identifier = record.manifest.import_id
    a = attempts.c
    if conn.scalar(select(a.session_id).where(a.import_id == identifier).offset(_OPEN_LIMIT - 1).limit(1)) is not None:
        raise ImportCapacityExceeded("Too many provisional sessions for this shared import")
    created = database_now(conn)
    linked = conn.execute(
        attempts.insert()
        .values(session_id=str(session_id), import_id=identifier, created_at=created)
        .returning(a.session_id, a.import_id, a.created_at, a.abandoned_at)
    ).one()
    if (linked.session_id, linked.import_id, restore_utc(linked.created_at), linked.abandoned_at) != (
        str(session_id),
        identifier,
        created,
        None,
    ):
        raise AuditIntegrityError("Expected exactly one import session")


def _delete_files_on(conn: Connection, manifest: CopyManifest) -> None:
    """Bound each cleanup statement, including after a lost acknowledgement."""
    removed = 0
    while removed < manifest.file_count:
        page = conn.scalars(
            select(files.c.sha256).where(files.c.import_id == manifest.import_id).order_by(files.c.sha256).limit(_FILE_PAGE)
        ).all()
        if not page:
            raise AuditIntegrityError("Incomplete shared import cleanup")
        deleted = conn.execute(files.delete().where(files.c.import_id == manifest.import_id, files.c.sha256.in_(page)))
        if deleted.rowcount != len(page):
            raise AuditIntegrityError("Incomplete shared import cleanup")
        removed += len(page)
    if (
        removed != manifest.file_count
        or conn.scalar(select(files.c.sha256).where(files.c.import_id == manifest.import_id).limit(1)) is not None
    ):
        raise AuditIntegrityError("Unexpected shared import files")


def _verify_seed_on(conn: Connection, manifest: CopyManifest, *, session_id: str, seed_id: str, result_id: str) -> None:
    from elspeth.web.shareable_reviews.service import ShareableReviewService

    _require_owner_on(conn, manifest, session_id)
    raw = conn.scalar(select(imports.c.snapshot).where(imports.c.import_id == manifest.import_id))
    if type(raw) is not bytes or sha256(raw).hexdigest() != manifest.grant.grant_hash:
        raise AuditIntegrityError("Shared import snapshot changed before publication")
    snapshot = ShareableReviewService.parse_snapshot(raw)
    c, b = composition_states_table.c, blobs_table.c
    seed = conn.execute(
        select(c.composer_meta).where(c.id == seed_id, c.session_id == session_id, c.provenance == "session_seed")
    ).scalar_one()
    if conn.scalar(select(c.id).where(c.session_id == session_id).order_by(c.version.desc()).limit(1)) != result_id:
        raise AuditIntegrityError("Expected the exact shared import result state")
    copied = conn.execute(
        select(b.content_hash, b.id, b.filename, b.mime_type, b.size_bytes, b.status)
        .where(b.session_id == session_id)
        .order_by(b.content_hash)
        .limit(manifest.file_count + 1)
    ).all()
    if len(copied) != manifest.file_count or len(snapshot.files) != manifest.file_count:
        raise AuditIntegrityError("Missing or extra shared import files")
    for row, entry in zip(copied, snapshot.files, strict=True):
        if (row.content_hash, row.filename, row.mime_type, row.size_bytes, row.status) != (
            entry["sha256"],
            entry["filename"],
            entry["mime_type"],
            entry["size_bytes"],
            "ready",
        ):
            raise AuditIntegrityError("A session file differs from the accepted manifest")
    expected: SharedImportFacts = {
        "payload_digest": "sha256:" + manifest.grant.grant_hash,
        "shared_by_user_id": snapshot.blob["created_by_user_id"],
        "shared_by_username": snapshot.blob["created_by_username"],
        "shared_from_session_id": str(manifest.source_session_id),
        "shared_from_state_id": str(manifest.source_state_id),
        "files": [{"sha256": item.content_hash, "blob_id": item.id} for item in copied],
    }
    provenance = unwrap_state_column(seed)
    if type(provenance) is not dict or provenance["shared_import"] != expected:
        raise AuditIntegrityError("Shared import provenance differs from the accepted copy")


def publish_import_on(conn: Connection, *, session_id: str, seed_id: str, result_id: str) -> None:
    """Release visibility and consume acceptance atomically with the first seed."""
    a, i = attempts.c, imports.c
    identifier = conn.scalar(select(a.import_id).where(a.session_id == session_id, a.abandoned_at.is_(None)).with_for_update())
    if identifier is None:
        raise ImportConflict("No live provisional session for this import")
    current = _record(conn.execute(select(*_METADATA).where(i.import_id == identifier).with_for_update()).mappings().one())
    if current.status is not ImportStatus.ACCEPTED:
        raise ImportConflict("Another session consumed this shared import")
    _verify_seed_on(conn, current.manifest, session_id=session_id, seed_id=seed_id, result_id=result_id)
    changed = conn.execute(
        imports.update()
        .where(i.import_id == identifier, i.status == ImportStatus.ACCEPTED)
        .values(status=ImportStatus.PUBLISHED, session_id=session_id, state_id=result_id, snapshot=None, settled_at=database_now(conn))
    )
    if changed.rowcount != 1:
        raise ImportConflict("Another session consumed this shared import")
    _delete_files_on(conn, current.manifest)
    removed = conn.execute(attempts.delete().where(a.session_id == session_id, a.import_id == identifier, a.abandoned_at.is_(None)))
    if removed.rowcount != 1 or _locked_record(conn, current.manifest) != ImportRecord(
        current.manifest, ImportStatus.PUBLISHED, current.receipt, UUID(session_id), UUID(result_id)
    ):
        raise AuditIntegrityError("Shared import publication did not retain its exact result")


@dataclass(frozen=True, slots=True)
class SessionImportRepository:
    engine: Engine
    private_file_limit: int

    def __post_init__(self) -> None:
        if type(self.private_file_limit) is not int or self.private_file_limit < 1:
            raise ValueError("Expected a positive private copy budget")
        dialect = self.engine.dialect.name
        if dialect not in {"sqlite", "postgresql"}:
            raise NotImplementedError(
                f"Shared imports require INSERT ON CONFLICT RETURNING, unsupported session database dialect {dialect!r}"
            )

    def _require_capacity_on(self, conn: Connection, copy: PreparedImport) -> None:
        """Serialize admission under the recipient row before reserving any bytes.

        Outstanding private copies together have one session's file budget.
        The count limit also bounds zero-file imports. Once published, the
        blob service's ordinary session and principal accounting applies.
        """
        request = copy.manifest.request
        owner, i = identities_table.c, imports.c
        principal = conn.scalar(
            select(owner.identity_id)
            .where(owner.identity_id == request.user_id, owner.provider == request.auth_provider_type, owner.access_state == "active")
            .with_for_update()
        )
        if principal is None:
            raise AuditIntegrityError("Expected the authenticated recipient for private import custody")
        outstanding = conn.scalars(
            select(i.size_bytes - func.length(i.snapshot))
            .where(i.user_id == principal, i.status.in_((ImportStatus.PREPARED, ImportStatus.ACCEPTED)))
            .limit(_OPEN_LIMIT)
        ).all()
        if any(type(size) is not int or size < 0 for size in outstanding):
            raise AuditIntegrityError("Invalid private import byte count")
        if len(outstanding) >= _OPEN_LIMIT or sum(outstanding) + copy.manifest.size_bytes - len(copy.snapshot) > self.private_file_limit:
            raise ImportCapacityExceeded("This recipient has outstanding private imports")

    def lookup(self, request: ImportRequest) -> ImportRecord | None:
        i = imports.c
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    select(*_METADATA).where(
                        i.user_id == request.user_id,
                        i.auth_provider_type == request.auth_provider_type,
                        i.request_id == str(request.request_id),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            record = _record(row)
            if record.manifest.request != request:
                raise ImportConflict("Shared import key already identifies a different request")
            if record.status is ImportStatus.DISCARDED:
                raise ImportGone("This shared import was discarded")
            if record.status is ImportStatus.PUBLISHED:
                s, c = sessions_table.c, composition_states_table.c
                live = conn.scalar(
                    select(c.id)
                    .join_from(composition_states_table, sessions_table, c.session_id == s.id)
                    .where(
                        s.id == str(record.session_id),
                        s.user_id == request.user_id,
                        s.auth_provider_type == request.auth_provider_type,
                        s.archived_at.is_(None),
                        c.id == str(record.state_id),
                    )
                )
                if live is None:
                    raise ImportGone("The published import is no longer available")
            return record

    def prepare(self, copy: PreparedImport) -> None:
        if not isinstance(copy, PreparedImport):
            raise AuditIntegrityError("Expected a verified shared import")
        m = copy.manifest
        with self.engine.begin() as conn:
            self._require_capacity_on(conn, copy)
            create = sqlite_insert(imports) if conn.dialect.name == "sqlite" else postgres_insert(imports)
            inserted = conn.execute(
                create.values(
                    import_id=m.import_id,
                    destination_id=str(m.destination_id),
                    user_id=m.request.user_id,
                    auth_provider_type=m.request.auth_provider_type,
                    request_id=str(m.request.request_id),
                    keyed=m.request.keyed,
                    token_hash=m.request.token_hash,
                    namespace=m.grant.namespace,
                    grant_id=m.grant.holder.holder_id,
                    generation=m.grant.holder.generation,
                    grant_hash=m.grant.grant_hash,
                    grant_expires_at=m.grant.expires_at.astimezone(UTC),
                    source_session_id=str(m.source_session_id),
                    source_state_id=str(m.source_state_id),
                    manifest_hash=m.manifest_hash,
                    file_count=m.file_count,
                    size_bytes=m.size_bytes,
                    snapshot=copy.snapshot,
                    prepared_at=database_now(conn),
                    status=ImportStatus.PREPARED,
                )
                .on_conflict_do_nothing()
                .returning(imports.c.import_id)
            ).scalar_one_or_none()
            if inserted != m.import_id:
                raise ImportConflict("Shared import identity already reserved")
            for batch in batched(copy.files, _FILE_PAGE, strict=False):
                conn.execute(
                    files.insert(),
                    [{"import_id": m.import_id, "sha256": sha256(content).hexdigest(), "content": content} for content in batch],
                )
        # Acceptance is allowed only after a second checkout verifies the
        # complete, committed copy, including any database trigger effects.
        if self.read_copy(m) != copy:
            raise AuditIntegrityError("Committed shared import differs from the prepared copy")

    def read_copy(self, manifest: CopyManifest) -> PreparedImport:
        with self.engine.connect() as conn:
            row = conn.execute(select(imports).where(imports.c.import_id == manifest.import_id).with_for_update(read=True)).mappings().one()
            record = _record(row)
            if record.manifest == manifest and record.status is ImportStatus.PUBLISHED:
                raise ImportConflict("Another attempt has published the private import")
            if record.manifest != manifest or record.status not in (ImportStatus.PREPARED, ImportStatus.ACCEPTED):
                raise AuditIntegrityError("No matching private import copy")
            saved = conn.execute(
                select(files.c.sha256, files.c.content)
                .where(files.c.import_id == manifest.import_id)
                .order_by(files.c.sha256)
                .limit(manifest.file_count + 1)
            ).all()
        if any(sha256(item.content).hexdigest() != item.sha256 for item in saved):
            raise AuditIntegrityError("Stored shared import file identity changed")
        return PreparedImport(manifest, row["snapshot"], tuple(item.content for item in saved))

    def accept(self, manifest: CopyManifest, receipt: ImportAcceptance) -> ImportRecord:
        accepted = ImportRecord(manifest, ImportStatus.ACCEPTED, receipt, None, None)
        with self.engine.begin() as conn:
            current = _locked_record(conn, manifest)
            if current.status is ImportStatus.PREPARED:
                updated = conn.execute(
                    imports.update()
                    .where(
                        imports.c.import_id == manifest.import_id,
                        imports.c.status == ImportStatus.PREPARED,
                        imports.c.manifest_hash == receipt.manifest_hash,
                    )
                    .values(status=ImportStatus.ACCEPTED, accepted_at=receipt.accepted_at.astimezone(UTC))
                )
                if updated.rowcount != 1 or _locked_record(conn, manifest) != accepted:
                    raise AuditIntegrityError("Shared import acceptance was not retained")
                return accepted
            if current.receipt != receipt or current.status not in (ImportStatus.ACCEPTED, ImportStatus.PUBLISHED):
                raise AuditIntegrityError("Conflicting shared import acceptance")
            return current

    def resolve(self, manifest: CopyManifest, grants: ShareGrants) -> ImportRecord | None:
        """The pin owner resolves uncertainty before this repository can discard anything."""
        if not isinstance(grants, ShareGrants):
            raise AuditIntegrityError("Expected the registered share grant authority")
        try:
            receipt = grants.resolve_import(
                manifest.grant,
                import_id=manifest.import_id,
                destination_id=str(manifest.destination_id),
                manifest_hash=manifest.manifest_hash,
            )
        except ImportPending:
            raise
        except PayloadPinError as exc:
            raise AuditIntegrityError("Stored shared import disagrees with its Landscape evidence") from exc
        if receipt is not None:
            return self.accept(manifest, receipt)
        # None proves an irrevocably released pin and no receipt. No subsequent
        # decision can accept this import ID or reclaim this destination UUID.
        with self.engine.begin() as conn:
            current = _locked_record(conn, manifest)
            if current.status is ImportStatus.DISCARDED:
                return None
            if current.status is not ImportStatus.PREPARED:
                raise AuditIntegrityError("An accepted import lost its Landscape receipt")
            self._discard_on(conn, current)
        return None

    @staticmethod
    def _discard_on(conn: Connection, record: ImportRecord) -> None:
        m = record.manifest
        if record.status is not ImportStatus.PREPARED and (record.status is not ImportStatus.ACCEPTED or m.request.keyed):
            raise AuditIntegrityError("Cannot discard this shared import")
        discarded = conn.execute(
            imports.update()
            .where(imports.c.import_id == m.import_id, imports.c.status == record.status)
            .values(status=ImportStatus.DISCARDED, snapshot=None, settled_at=database_now(conn))
        )
        if discarded.rowcount != 1 or _locked_record(conn, m) != ImportRecord(m, ImportStatus.DISCARDED, record.receipt, None, None):
            raise AuditIntegrityError("Shared import discard was not retained")
        _delete_files_on(conn, m)

    def discard_unclaimed(self, *, limit: int, idle_seconds: int) -> int:
        """Reclaim unkeyed acceptances with neither an attached attempt nor a retry handle.

        Lock the transfer row before checking attempts again. An attach
        already committed wins, and a later attach must observe DISCARDED.
        A keyed acceptance survives expiry until the recipient consumes it.
        """
        if type(limit) is not int or not 1 <= limit <= _FILE_PAGE or type(idle_seconds) is not int or idle_seconds < 1:
            raise ValueError("Expected a bounded cleanup page and positive idle interval")
        i, a = imports.c, attempts.c
        with self.engine.begin() as conn:
            cutoff = database_now(conn) - timedelta(seconds=idle_seconds)
            candidates = (
                conn.execute(
                    select(*_METADATA)
                    .where(
                        i.status == ImportStatus.ACCEPTED,
                        i.keyed.is_(False),
                        i.prepared_at <= cutoff,
                        ~select(a.import_id).where(a.import_id == i.import_id).exists(),
                    )
                    .order_by(i.prepared_at, i.import_id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
                .mappings()
                .all()
            )
            settled = 0
            for row in candidates:
                try:
                    current = _record(row)
                except AuditIntegrityError as exc:
                    _report_damaged(row["import_id"], exc)
                    continue
                if conn.scalar(select(a.session_id).where(a.import_id == current.manifest.import_id).limit(1)) is not None:
                    continue
                self._discard_on(conn, current)
                settled += 1
            return settled

    def reconcile(self, grants: ShareGrants, *, limit: int) -> int:
        """Resolve a bounded page of abandoned transfers and lost acceptance replies."""
        if type(limit) is not int or not 1 <= limit <= _FILE_PAGE:
            raise ValueError("Expected a bounded shared import page")
        if not isinstance(grants, ShareGrants):
            raise AuditIntegrityError("Expected the registered share grant authority")
        i = imports.c
        with self.engine.connect() as conn:
            page = (
                conn.execute(select(*_METADATA).where(i.status == ImportStatus.PREPARED).order_by(i.prepared_at, i.import_id).limit(limit))
                .mappings()
                .all()
            )
        settled = 0
        for row in page:
            try:
                manifest = _record(row).manifest
                self.resolve(manifest, grants)
            except ImportPending:
                continue
            except AuditIntegrityError as exc:
                _report_damaged(row["import_id"], exc)
                continue
            settled += 1
        return settled

    def abandon(self, record: ImportRecord, session_id: UUID) -> bool:
        """Withdraw a failed seed before archiving. Never undo a committed seed."""
        a = attempts.c
        with self.engine.begin() as conn:
            changed = conn.execute(
                attempts.update()
                .where(a.session_id == str(session_id), a.import_id == record.manifest.import_id, a.abandoned_at.is_(None))
                .values(abandoned_at=database_now(conn))
            )
            current = _locked_record(conn, record.manifest)
            if changed.rowcount == 1:
                _require_draft_on(conn, current, str(session_id))
                # Fresh POSTs cannot resume a withdrawn operation. Reclaim
                # its copy as soon as the last attempt has stood down.
                if current.status is ImportStatus.ACCEPTED and not current.manifest.request.keyed:
                    remaining = conn.scalar(
                        select(a.session_id).where(a.import_id == current.manifest.import_id, a.abandoned_at.is_(None)).limit(1)
                    )
                    if remaining is None:
                        self._discard_on(conn, current)
                return True
            if current.status is ImportStatus.PUBLISHED and current.session_id == session_id:
                return False
            raise ImportConflict("The import attempt was already withdrawn")

    def orphans(self, *, limit: int, idle_seconds: int) -> tuple[UUID, ...]:
        """Fence a bounded page of interrupted attempts before ordinary session archival.

        An attempt that is not an unpublished draft of its own import is
        reported and left as it is: it is never withdrawn or returned for deletion.
        """
        if type(limit) is not int or not 1 <= limit <= _FILE_PAGE or type(idle_seconds) is not int or idle_seconds < 1:
            raise ValueError("Expected a bounded cleanup page and positive idle interval")
        a, f = attempts.c, session_operation_fences_table.c
        with self.engine.begin() as conn:
            now = database_now(conn)
            busy = select(f.session_id).where(f.session_id == a.session_id, f.released_at.is_(None), f.lease_expires_at > now).exists()
            stale = (
                select(a.session_id, a.import_id)
                .where(a.created_at <= now - timedelta(seconds=idle_seconds), ~busy)
                .order_by(a.created_at, a.session_id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            drafts: list[str] = []
            for sid, identifier in conn.execute(stale).all():
                row = conn.execute(select(*_METADATA).where(imports.c.import_id == identifier)).mappings().one()
                try:
                    _require_draft_on(conn, _record(row), sid)
                except AuditIntegrityError as exc:
                    _log.error("shared_import_draft_unfit", session_id=sid, import_id=identifier, reason=str(exc))
                    continue
                drafts.append(sid)
            # Locking and then updating the same attempt row as publication
            # establishes a single winner. An already withdrawn draft can be retried.
            withdrawn = conn.execute(attempts.update().where(a.session_id.in_(drafts)).values(abandoned_at=now))
            if withdrawn.rowcount != len(drafts):
                raise AuditIntegrityError("Shared import withdrawal was not retained")
            return tuple(UUID(sid) for sid in drafts)
