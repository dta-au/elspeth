"""Publish a row whose data names a payload that no step can read.

A malformed or unregistered reference, or a file that storage has not shown by
the end of the lookup, is a fact about that row, not about the run. Record the
refusal, publish the row without the association, and let the step that reads
the reference return its own row error. The row data keeps the original value.
A row that no reader ever reaches is delivered.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import nullcontext

from sqlalchemy import Connection, select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyFailure, DependencyManifest, DependencyRejection
from elspeth.contracts.payload_identity import PayloadUnregisteredError
from elspeth.core.landscape.fenced_proofs import PROVEN_TABLES, proofs_on
from elspeth.core.landscape.schema import operations_table, run_attributions_table, runs_table, token_work_items_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.durability import _require_local
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_ledger.rejections import RefusedReference, record_refused_references, refused_references_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import (
    PayloadUse,
    reader_refusal,
    recorded_on,
    settled_dependencies,
    site_uses,
    sites_on,
    write_uses_on,
)

type Uses = tuple[PayloadUse, ...]


def prepare_uses(
    store: RunPayloadStore,
    prefix: str,
    *,
    direct: tuple[tuple[str, str], ...] = (),
    manifest: DependencyManifest,
    content: Mapping[str, bytes] | None = None,
    source: tuple[str, str, str] | None = None,
) -> Uses:
    facts = site_uses(namespace=store.binding.namespace, run_id=store.run_id, prefix=prefix, direct=direct, manifest=manifest)
    return facts + store.verify({fact.digest for fact in facts}, content=content, source=source) if facts or content else ()


def require_sites_on(conn: Connection, *, namespace: str, run_id: str, prefixes: Collection[str], facts: Iterable[PayloadUse]) -> None:
    expected = {fact for fact in facts if fact.site}
    if sites_on(conn, namespace=namespace, run_id=run_id, prefixes=prefixes) != expected:
        raise AuditIntegrityError("Missing, changed or unexpected payload sites")


def settle_on(conn: Connection, store: RunPayloadStore, page: Mapping[str, Uses], *, prior: bool, abort_owner: bool = False) -> None:
    """Compare the complete set, including empty owners. Never repair a prior image."""
    facts = {fact for uses in page.values() for fact in uses}
    content = {use.digest for use in facts if use.site}
    if conn.engine is not store.db.engine or any(
        use.namespace != store.binding.namespace
        or use.owner_kind != "RUN"
        or use.owner_id != store.run_id
        or (use.site and (use.purpose != "CONTENT" or use.site[:64] != prefix))
        or (not use.site and (use.purpose != "SUPPLIED" or use.digest not in content or store.policy.read_user_id is None))
        for prefix, uses in page.items()
        for use in uses
    ):
        raise AuditIntegrityError("Payload uses differ from the prepared run or owner")
    if not prior:
        proofs = proofs_on(conn)
        if proofs is None or store not in proofs:
            _require_local(conn)
            store.require_read_authority_on(conn)
            if proofs is not None and store.authority.token is not None:
                proofs[store] = (PROVEN_TABLES - {token_work_items_table}) | {run_attributions_table, operations_table}
    # SQLite can retain earlier executemany rows after a failed insert.
    # New source and queue owners must roll back with their evidence anyway.
    sqlite_write = not prior and bool(facts) and conn.dialect.name == "sqlite"
    rollback_owner = sqlite_write and abort_owner and not conn.in_nested_transaction()
    try:
        with conn.begin_nested() if sqlite_write and not rollback_owner else nullcontext():
            if not prior:
                write_uses_on(conn, facts)
                supplied = {fact for fact in facts if not fact.site}
                if supplied and recorded_on(conn, supplied) != supplied:
                    raise AuditIntegrityError("Missing Web supply evidence")
            require_sites_on(conn, namespace=store.binding.namespace, run_id=store.run_id, prefixes=page.keys(), facts=facts)
    except BaseException:
        if rollback_owner:
            conn.rollback()
        raise


def require_direct_on(
    conn: Connection, store: RunPayloadStore | DiagnosticPayloadStore, prefix: str, field: str, digest: str, *, owner_id: str | None = None
) -> None:
    """Check the envelope's own location before hydration, including an inherited source."""
    run_id = store.run_id if owner_id is None else owner_id
    required = site_uses(
        namespace=store.binding.namespace, run_id=run_id, prefix=prefix, direct=((field, digest),), manifest=DependencyManifest()
    )
    if isinstance(store, RunPayloadStore):
        if conn.engine is store.db.engine and run_id == store.source_run_id and store._page.get()[1].issuperset(required):
            return
        if not store.authority.active_run:
            if store.source_run_id != run_id or conn.engine is not store.db.engine:
                raise AuditIntegrityError("Unrelated preflight source")
        elif (
            run_id != store.run_id
            and conn.scalar(select(runs_table.c.replay_from_run_id).where(runs_table.c.run_id == store.run_id)) != run_id
        ):
            raise AuditIntegrityError("Payload field belongs to an unrelated run")
        if store.authority.active_run:
            store.require_read_authority_on(conn)
    elif run_id != store.run_id or conn.engine is not store.db.engine:
        raise AuditIntegrityError("Diagnostic payload field belongs to a different run")
    if not set(required) <= recorded_on(conn, required):
        raise AuditIntegrityError("Missing or changed direct payload site")


def settled_on(
    conn: Connection,
    store: RunPayloadStore,
    *,
    row_id: str,
    prefix: str,
    manifest: DependencyManifest,
    direct: tuple[tuple[str, str], ...] = (),
    recorded: Uses | None = None,
) -> DependencyManifest:
    return settled_page_on(conn, store, {prefix: (row_id, direct, manifest)}, recorded=recorded)[prefix]


def settled_page_on(
    conn: Connection,
    store: RunPayloadStore,
    page: Mapping[str, tuple[str | None, tuple[tuple[str, str], ...], DependencyManifest]],
    *,
    recorded: Uses | None = None,
    source_run_id: str | None = None,
) -> dict[str, DependencyManifest]:
    """Load the full saved sites and applicable row and step decisions in bounded queries."""
    namespace, run_id = store.binding.namespace, source_run_id if source_run_id is not None else store.run_id
    sites = (
        sites_on(conn, namespace=namespace, run_id=run_id, prefixes=page.keys())
        if recorded is None
        else {use for use in recorded if use.site}
    )
    grouped: dict[str, list[PayloadUse]] = {prefix: [] for prefix in page}
    for use in sites:
        if use.site[:64] not in grouped:
            raise AuditIntegrityError("Payload site belongs to another envelope")
        grouped[use.site[:64]].append(use)
    references: set[tuple[str, ...]] = set()
    for prefix, (row_id, _, manifest) in page.items():
        if row_id is None:
            continue
        expected = site_uses(namespace=namespace, run_id=run_id, prefix=prefix, direct=(), manifest=manifest)
        if sites.issuperset(expected):
            continue
        for entry in manifest.entries:
            references.update(((row_id, entry.sha256), (row_id, entry.sha256, entry.node_id)))
    decisions = refused_references_on(conn, namespace=namespace, run_id=run_id, references=references)
    return {
        prefix: settled_dependencies(
            namespace=namespace,
            run_id=run_id,
            prefix=prefix,
            direct=direct,
            manifest=manifest,
            row_id=row_id,
            recorded=grouped[prefix],
            decisions=decisions,
        )
        for prefix, (row_id, direct, manifest) in page.items()
    }


class RowReferences:
    """Prepare the envelopes of one row under one set of refusals.

    ``settled`` marks an envelope that was published before. Its references
    were decided then, so an unregistered one now is damage, not a new refusal.
    ``batch_rows`` names the rows that a batch output was made from. The output
    continues their refusals, so a retry of the batch cannot decide otherwise.
    """

    __slots__ = (
        "_batch_rows",
        "_batch_steps",
        "_inherited",
        "_known",
        "_known_steps",
        "_named",
        "_refused",
        "_row_id",
        "_settled",
        "_store",
    )

    def __init__(self, store: RunPayloadStore, *, row_id: str, settled: bool = False, batch_rows: Collection[str] = ()) -> None:
        self._store = store
        self._row_id = row_id
        self._settled = settled
        self._batch_rows = tuple(sorted(set(batch_rows) - {row_id}))
        self._batch_steps: set[tuple[str, str]] = set()
        self._known: set[str] = set()
        self._known_steps: set[tuple[str, str]] = set()
        self._named: set[tuple[str, str]] = set()
        self._refused: dict[str, RefusedReference] = {}
        self._inherited: dict[str, DependencyFailure] = {}

    def load(self, manifests: Iterable[DependencyManifest]) -> None:
        """Read the earlier refusals for all of these references at once."""
        store = self._store
        if self._settled:
            return
        readers = {(entry.sha256, entry.node_id) for manifest in manifests for entry in manifest.entries if entry.kind in ROW_READ_KINDS}
        wanted = {digest for digest, _ in readers} - self._known
        steps = readers - self._known_steps
        if not wanted and not steps:
            return
        references: list[tuple[str, ...]] = [(row_id, digest) for row_id in (self._row_id, *self._batch_rows) for digest in sorted(wanted)]
        references.extend((row_id, digest, step) for row_id in (self._row_id, *self._batch_rows) for digest, step in sorted(steps))
        require_no_active_transaction(store.db.engine)
        with store.db.read_only_connection() as conn:
            found = refused_references_on(
                conn,
                namespace=store.binding.namespace,
                run_id=store.run_id,
                references=references,
            )
        self._known_steps.update(steps)
        for reference, refusal in sorted(found.items()):
            row_id, digest = reference[:2]
            if len(reference) == 3:
                named = self._named if row_id == self._row_id else self._batch_steps
                named.add((digest, reference[2]))
            elif row_id == self._row_id:
                self._refused[digest] = refusal
            else:
                self._inherited[digest] = refusal.failure
        self._known.update(wanted)

    def _further_steps(self, manifest: DependencyManifest) -> dict[str, tuple[DependencyRejection, ...]]:
        """Readers of a late file that the first refusal did not name, because its envelope did not lead to them."""
        late = {digest: r for digest, r in self._refused.items() if r.failure is DependencyFailure.NOT_YET_VISIBLE}
        steps = {
            digest: tuple(
                r
                for r in manifest.refuse({digest: decision.failure}).rejections
                if r.node_id not in decision.steps and (digest, r.node_id) not in self._named
            )
            for digest, decision in late.items()
        }
        return {digest: refused for digest, refused in steps.items() if refused}

    def prepare(
        self,
        manifest: DependencyManifest,
        *,
        direct: tuple[tuple[str, str], ...] = (),
        content: Mapping[str, bytes] | None = None,
        owner_table: str,
        prefix: str,
        refused: Callable[[], tuple[str, str]],
    ) -> Uses:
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
            if further_steps:
                self._known_steps.difference_update((digest, r.node_id) for digest, readers in further_steps.items() for r in readers)
            self.load((manifest,))

        def refuse_unregistered(accepted: DependencyManifest, digests: Collection[str]) -> bool:
            unreadable = self._row_reads(accepted, dict.fromkeys(digests, DependencyFailure.UNREGISTERED_PAYLOAD))
            if unreadable is None:
                return False
            refuse(unreadable)
            return True

        manifest.require_row_reads()
        if self._settled:
            with store.db.read_only_connection() as conn:
                accepted = settled_on(conn, store, row_id=self._row_id, prefix=prefix, direct=direct, manifest=manifest)
            return prepare_uses(store, prefix, direct=direct, manifest=accepted)
        if manifest.rejections:
            refuse({}, manifest.rejections)
        self.load((manifest,))
        # Inherit a member's explicit late read only for the same reader.
        inherited_steps: dict[str, list[DependencyRejection]] = {}
        for entry in manifest.entries:
            key = entry.sha256, entry.node_id
            if entry.kind in ROW_READ_KINDS and key in self._batch_steps and key not in self._named:
                inherited_steps.setdefault(entry.sha256, []).append(
                    DependencyRejection(entry.node_id, entry.field, entry.kind, DependencyFailure.NOT_YET_VISIBLE, entry.index)
                )
        if inherited_steps:
            refuse({}, further_steps={digest: tuple(readers) for digest, readers in inherited_steps.items()})
        # A late read at one step cannot remove another reader of the same file.
        manifest = DependencyManifest(
            tuple(e for e in manifest.entries if e.kind not in ROW_READ_KINDS or (e.sha256, e.node_id) not in self._named)
        )
        inherited = {d: failure for d, failure in self._inherited.items() if d in manifest.digests and d not in self._refused}
        if inherited:
            decided = self._row_reads(manifest, inherited)
            if decided is None:
                raise AuditIntegrityError("Cannot refuse a producer's payload as a row input")
            refuse(decided)
        while True:
            if store.source_run_id is None:
                if further := self._further_steps(manifest):
                    refuse({}, further_steps=further)
                accepted = manifest.refuse({d: r.failure for d, r in self._refused.items()}).require_row_reads()
            else:
                # Reapply inherited decisions per reader. A later batch or late
                # file decision cannot erase an earlier step's accepted site.
                decisions: dict[tuple[str, ...], RefusedReference] = {(self._row_id, d): r for d, r in self._refused.items()}
                accepted = DependencyManifest(
                    tuple(
                        entry
                        for entry in manifest.entries
                        if entry.kind not in ROW_READ_KINDS
                        or reader_refusal(
                            row_ids=(self._row_id,),
                            digest=entry.sha256,
                            step=entry.node_id,
                            decisions=decisions,
                            accepted_before_batch=store._receipts.accepted_before_batch,
                        )
                        is None
                    )
                )
            try:
                # A sibling output may supply a nested input in either order.
                # Only bytes supplied by this preparation can be installed here.
                fresh = None
                if content is not None:
                    wanted = accepted.digests.union(d for _, d in direct)
                    fresh = {d: content[d] for d in wanted if d in content}
                source = (self._row_id, *refused()) if owner_table == "rows" and store.source_run_id is None else None
                return prepare_uses(store, prefix, direct=direct, manifest=accepted, content=fresh, source=source)
            except PayloadUnregisteredError as exc:
                if (
                    self._refused.keys() & exc.digests
                    or any(d in exc.digests for _, d in direct)
                    or not refuse_unregistered(accepted, exc.digests)
                ):
                    raise
            except PayloadUnavailableError as exc:
                # The lookup waited as long as it may. Without an observation the storage failed, which is no fact about a row.
                if exc.unseen_digest is None or exc.unseen_digest in self._refused or any(d == exc.unseen_digest for _, d in direct):
                    raise
                unreadable = self._row_reads(accepted, {exc.unseen_digest: DependencyFailure.NOT_YET_VISIBLE})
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
