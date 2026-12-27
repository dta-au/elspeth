"""Publish a row whose data names a payload that no step can read.

A malformed or unregistered reference, or a file that storage has not shown by
the end of the lookup, is a fact about that row, not about the run. Record the
refusal, publish the row without the association, and let the step that reads
the reference return its own row error. The row data keeps the original value.
A row that no reader ever reaches is delivered.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping

from sqlalchemy import Connection, select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyFailure, DependencyManifest, DependencyRejection
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadUnregisteredError
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.rejections import RefusedReference, record_refused_references, refused_references_on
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
    found = refused_references_on(conn, namespace=store.binding.namespace, holder=store.authority.holder, references=missing)
    return missing == found.keys()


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
        self._refused: dict[str, RefusedReference] = {}
        self._inherited: dict[str, DependencyFailure] = {}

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
        for (row_id, digest), refusal in found.items():
            if row_id == self._row_id:
                self._refused[digest] = refusal
            else:
                self._inherited[digest] = refusal.failure
        self._known.update(wanted)

    def _decided(self, publication_id: str) -> Mapping[str, DependencyFailure]:
        """Keep a settled envelope's own associations across late files and refusals inherited from a later batch."""
        refused = {digest: refusal.failure for digest, refusal in self._refused.items()}
        if not self._settled or not any(r.batch_output or r.failure is DependencyFailure.NOT_YET_VISIBLE for r in self._refused.values()):
            return refused
        with self._store.db.read_only_connection() as conn:
            published = set(conn.scalars(select(associations.c.sha256).where(associations.c.publication_id == publication_id)))
        return {digest: failure for digest, failure in refused.items() if digest not in published}

    def _further_steps(self, manifest: DependencyManifest) -> dict[str, tuple[DependencyRejection, ...]]:
        """Readers of a late file that the first refusal did not name, because its envelope did not lead to them."""
        late = {digest: r for digest, r in self._refused.items() if r.failure is DependencyFailure.NOT_YET_VISIBLE}
        steps = {
            digest: tuple(r for r in manifest.refuse({digest: decision.failure}).rejections if r.node_id not in decision.steps)
            for digest, decision in late.items()
        }
        return {digest: refused for digest, refused in steps.items() if refused}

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

        def refuse(
            unreadable: Mapping[str, tuple[DependencyRejection, ...]],
            malformed: tuple[DependencyRejection, ...] = (),
            further_steps: Mapping[str, tuple[DependencyRejection, ...]] | None = None,
        ) -> None:
            refused_key, envelope_sha256 = refused()
            record_refused_references(
                store._ledger,
                row_id=self._row_id,
                malformed=malformed,
                unreadable=unreadable,
                further_steps=further_steps,
                owner_table=owner_table,
                owner_key=refused_key,
                envelope_sha256=envelope_sha256,
            )
            # Another worker may have decided first, for other steps.
            self._known.difference_update(unreadable)
            self.load((manifest,))

        def refuse_unregistered(accepted: DependencyManifest, digests: Collection[str]) -> bool:
            unreadable = self._row_reads(accepted, dict.fromkeys(digests, DependencyFailure.UNREGISTERED_PAYLOAD))
            if self._settled or unreadable is None:
                return False
            refuse(unreadable)
            return True

        store.require_row_reads(manifest, owner_table=owner_table, refused=refused)
        if manifest.rejections and not self._settled:
            refuse({}, manifest.rejections)
        self.load((manifest,))
        inherited = {d: failure for d, failure in self._inherited.items() if d in manifest.digests and d not in self._refused}
        if inherited and not self._settled:
            decided = self._row_reads(manifest, inherited)
            if decided is not None:
                refuse(decided)
        while True:
            if not self._settled and (further := self._further_steps(manifest)):
                refuse({}, further_steps=further)
            accepted = manifest.refuse(self._decided(publication_id))
            if not self._settled:
                row_digests = {
                    digest
                    for digest in accepted.digests
                    if all(entry.kind in ROW_READ_KINDS for entry in accepted.entries if entry.sha256 == digest)
                }
                if (disallowed := store.disallowed_user_digests(row_digests)) and refuse_unregistered(accepted, disallowed):
                    continue
            try:
                return store.prepare(
                    tuple(sorted((*fields, *dependency_roles(accepted)), key=lambda role: (role.field_name, role.sha256))),
                    owner_table=owner_table,
                    owner_key=owner_key,
                    publication_id=publication_id,
                    operation_id=operation_id,
                )
            except PayloadUnregisteredError as exc:
                if not refuse_unregistered(accepted, exc.digests):
                    raise
            except PayloadUnavailableError as exc:
                # The lookup waited as long as it may. Without an observation the storage failed, which is no fact about a row.
                if self._settled or exc.observation is None:
                    raise
                unreadable = self._row_reads(accepted, {exc.observation.sha256: DependencyFailure.NOT_YET_VISIBLE})
                if unreadable is None:
                    raise
                refuse(unreadable)

    @staticmethod
    def _row_reads(
        accepted: DependencyManifest, failures: Mapping[str, DependencyFailure]
    ) -> dict[str, tuple[DependencyRejection, ...]] | None:
        """Refuse only references that row data supplied, never the engine's or a plugin's own evidence."""
        rejections = {digest: accepted.refuse({digest: failures[digest]}).rejections for digest in sorted(failures)}
        if not rejections:
            raise AuditIntegrityError("An unregistered payload refusal names no digest")
        if any(not refused or any(r.kind not in ROW_READ_KINDS for r in refused) for refused in rejections.values()):
            return None
        return rejections
