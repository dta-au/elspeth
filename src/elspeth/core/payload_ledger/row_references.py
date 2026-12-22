"""Publish a row whose data names a payload that no step can read.

A malformed or unregistered reference is a fact about that row, not about the
run. Record the refusal, publish the row without the association, and let the
step that reads the reference return its own row error. The row data keeps the
original value. A row that no reader ever reaches is delivered.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping

from sqlalchemy import Connection

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyManifest, DependencyRejection
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadUnregisteredError
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.rejections import record_refused_references, refused_references_on
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore


def dependency_roles(manifest: DependencyManifest) -> tuple[PayloadAssociation, ...]:
    return tuple(PayloadAssociation(entry.location, entry.sha256, True) for entry in manifest.entries)


def require_dependency_roles_on(
    conn: Connection, store: RunPayloadStore, *, row_id: str, manifest: DependencyManifest, published: Collection[PayloadAssociation]
) -> bool:
    """Whether a publication carries each reference of its row, apart from the recorded refusals."""
    manifest.require_row_reads()
    expected = set(dependency_roles(manifest))
    actual = set(published)
    if not actual <= expected:
        return False
    missing = {(row_id, role.sha256) for role in expected - actual}
    if not missing:
        return True
    return missing == refused_references_on(conn, namespace=store.binding.namespace, holder=store.authority.holder, references=missing)


class RowReferences:
    """Prepare the envelopes of one row under one set of refusals.

    ``settled`` marks an envelope that was published before. Its references
    were decided then, so an unregistered one now is damage, not a new refusal.
    ``batch_rows`` names the rows that a batch output was made from. The output
    continues their refusals, so a retry of the batch cannot decide otherwise.
    """

    __slots__ = ("_batch_rows", "_inherited", "_known", "_refused", "_row_id", "_settled", "_store")

    def __init__(self, store: RunPayloadStore, *, row_id: str, settled: bool = False, batch_rows: Collection[str] = ()) -> None:
        self._store = store
        self._row_id = row_id
        self._settled = settled
        self._batch_rows = tuple(sorted(set(batch_rows) - {row_id}))
        self._known: set[str] = set()
        self._refused: set[str] = set()
        self._inherited: set[str] = set()

    def load(self, manifests: Iterable[DependencyManifest]) -> None:
        """Read the earlier refusals for all of these references at once."""
        store = self._store
        wanted = {digest for manifest in manifests for digest in manifest.digests} - self._known
        if not wanted:
            return
        require_no_active_transaction(store.db.engine)
        with store.db.read_only_connection() as conn:
            found = refused_references_on(
                conn,
                namespace=store.binding.namespace,
                holder=store.authority.holder,
                references=[(row_id, digest) for row_id in (self._row_id, *self._batch_rows) for digest in sorted(wanted)],
            )
        self._refused.update(digest for row_id, digest in found if row_id == self._row_id)
        self._inherited.update(digest for row_id, digest in found if row_id != self._row_id)
        self._known.update(wanted)

    def prepare(
        self,
        manifest: DependencyManifest,
        *,
        fields: tuple[PayloadAssociation, ...] = (),
        owner_table: str,
        owner_key: str,
        publication_id: str,
        operation_id: str,
        refused: Callable[[], tuple[str, str]],
    ) -> RunPayloadPublication:
        """Bind every readable reference. ``refused`` gives the key and digest of an envelope that may have no ID yet."""
        store = self._store

        def refuse(unregistered: Mapping[str, tuple[DependencyRejection, ...]], malformed: tuple[DependencyRejection, ...] = ()) -> None:
            refused_key, envelope_sha256 = refused()
            record_refused_references(
                store._ledger,
                row_id=self._row_id,
                malformed=malformed,
                unregistered=unregistered,
                owner_table=owner_table,
                owner_key=refused_key,
                envelope_sha256=envelope_sha256,
            )
            self._refused.update(unregistered)

        store.require_row_reads(manifest, owner_table=owner_table, refused=refused)
        if manifest.rejections and not self._settled:
            refuse({}, manifest.rejections)
        self.load((manifest,))
        inherited = manifest.digests & self._inherited - self._refused
        if inherited and not self._settled:
            decided = self._unregistered(manifest, inherited)
            if decided is not None:
                refuse(decided)
        while True:
            accepted = manifest.refuse_unregistered(frozenset(self._refused))
            try:
                return store.prepare(
                    tuple(sorted((*fields, *dependency_roles(accepted)), key=lambda role: (role.field_name, role.sha256))),
                    owner_table=owner_table,
                    owner_key=owner_key,
                    publication_id=publication_id,
                    operation_id=operation_id,
                )
            except PayloadUnregisteredError as exc:
                unregistered = self._unregistered(accepted, exc.digests)
                if self._settled or unregistered is None:
                    raise
                refuse(unregistered)

    @staticmethod
    def _unregistered(accepted: DependencyManifest, digests: frozenset[str]) -> dict[str, tuple[DependencyRejection, ...]] | None:
        """Refuse only references that row data supplied, never the engine's or a plugin's own evidence."""
        rejections = {digest: accepted.refuse_unregistered(frozenset({digest})).rejections for digest in sorted(digests)}
        if not rejections:
            raise AuditIntegrityError("An unregistered payload refusal names no digest")
        if any(not refused or any(r.kind not in ROW_READ_KINDS for r in refused) for refused in rejections.values()):
            return None
        return rejections
