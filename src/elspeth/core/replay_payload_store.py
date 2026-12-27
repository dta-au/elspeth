"""Content-addressed payload access bound to source-run audit evidence.

The caller derives ``source_refs`` from retained source-run row and node
payloads, not from incoming row values. This prevents a replay row from using
an arbitrary hash as authority to read an unrelated payload in the store.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any

from sqlalchemy import Connection, and_, select

from elspeth.contracts.audit import NodeStateCompleted, NodeStateFailed
from elspeth.contracts.enums import CallStatus, CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyKind, DependencyManifest, PublishedRef
from elspeth.contracts.payload_identity import HolderKey, PayloadHolderKind, PayloadRunMode
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError, PayloadStore
from elspeth.contracts.pdf_render import PDF_RENDER_FORMAT, PDF_RENDER_RETIRED_FORMATS
from elspeth.contracts.row_data import CallDataState, RowDataState
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.checkpoint.serialization import checkpoint_loads
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import rows_table, tokens_table
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.rejections import RefusedReference, refusal_for_step_on, refused_references_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore

if TYPE_CHECKING:
    from elspeth.contracts.audit import Call
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.landscape.factory import LandscapeReadRepositories, RecorderFactory

_HASH = re.compile(r"[0-9a-f]{64}\Z")

# One read of the source run's publications names at most this many owners.
SOURCE_PAGE = 100


@dataclass(frozen=True, slots=True)
class SourcePayloadRefs:
    """Refs proven by retained source-run row, token and call evidence."""

    input_refs: frozenset[str]
    output_refs: frozenset[str]
    existence_refs: frozenset[str]


def _audited_ref(value: object, *, location: str) -> str:
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise AuditIntegrityError(f"{location}: expected a SHA-256 payload reference")
    return value


def _publications(source_run_id: str, owner_table: str, owner_key: str) -> dict[str, str]:
    """The publications that can name this owner's payloads, each with its operation."""
    if owner_table == "calls":
        return {stable_hash(("calls", phase, owner_key)): f"call:{phase}:{owner_key}" for phase in ("insert", "attach", "pdf")}
    if owner_table == "operations":
        return {stable_hash(("operations", owner_key, "begin")): f"begin:{owner_key}"}
    publication_id = stable_hash((source_run_id, owner_table, owner_key))
    return {publication_id: f"{owner_table}:{publication_id}"}


def _source_fields(
    store: RunPayloadStore, source_run_id: str, owner_table: str, owner_keys: Collection[str], *, connection: Connection | None = None
) -> dict[str, frozenset[tuple[str, str]]]:
    """Read each original owner's exact immutable roles, never a digest-wide allowlist. The owners are one bounded page."""
    r, p, o, a = runs.c, publications.c, obligations.c, associations.c
    expected = {
        publication_id: (owner_key, operation_id)
        for owner_key in owner_keys
        for publication_id, operation_id in _publications(source_run_id, owner_table, owner_key).items()
    }
    evidence = (
        select(p.publication_id, p.owner_key, a.field_name, a.sha256, p.operation_id)
        .join_from(runs, publications, and_(p.kind == r.payload_holder_kind, p.holder_id == r.run_id, p.generation == r.payload_generation))
        .join(obligations, o.publication_id == p.publication_id)
        .join(associations, and_(a.publication_id == o.publication_id, a.sha256 == o.sha256, a.incarnation == o.incarnation))
        .where(
            r.run_id == source_run_id,
            r.payload_mode == PayloadRunMode.RUNNABLE,
            p.namespace == store.binding.namespace,
            p.kind == PayloadHolderKind.RUN,
            p.owner_table == owner_table,
            p.publication_id.in_(sorted(expected)),
            a.namespace == p.namespace,
            o.namespace == p.namespace,
        )
    )
    # After promotion the target's own live publication protects the copy.
    # Original coordinates remain evidence even after source retirement.
    if store.authority.token is None:
        evidence = evidence.where(r.payloads_purged_at.is_(None), o.retirement_id.is_(None), a.retirement_id.is_(None))
    fields: dict[str, dict[str, str]] = {owner_key: {} for owner_key in owner_keys}
    with (
        store.db.read_only_connection() if connection is None else nullcontext(connection) as conn,
        conn.execute(evidence.execution_options(yield_per=100)) as rows,
    ):
        for row in rows:
            if expected[row.publication_id] != (row.owner_key, row.operation_id):
                continue
            named = fields[row.owner_key]
            if row.field_name in named:
                raise AuditIntegrityError(f"Duplicate {owner_table}.{row.field_name} publication for {row.owner_key}")
            if owner_table == "calls":
                # An archive field is introduced exactly once, at insert or attach.
                # PDF page entries are published independently with the response.
                direct = row.field_name in ("request_ref", "response_ref")
                direct_writer = row.operation_id != f"call:pdf:{row.owner_key}"
                if direct != direct_writer:
                    raise AuditIntegrityError(f"Unexpected calls publication phase for {row.owner_key}")
            named[row.field_name] = row.sha256
    return {owner_key: frozenset(named.items()) for owner_key, named in fields.items()}


type SourceFields = Mapping[str, frozenset[tuple[str, str]]]


def require_published_refs(
    store: RunPayloadStore, *, source_run_id: str, owner_table: str, refs: Sequence[PublishedRef], owner_keys: Collection[str] = ()
) -> SourceFields:
    """Validate audited owners and the independent target holds before hydration, once for one bounded page.

    Return the published fields of each owner, also of those that only ``owner_keys`` names.
    """
    digests = [_audited_ref(item.ref, location=f"{owner_table}.{item.field_name}") for item in refs]
    owners = {*owner_keys, *(item.owner_key for item in refs)}
    fields = _source_fields(store, source_run_id, owner_table, owners) if owners else {}
    for item, digest in zip(refs, digests, strict=True):
        if {value for name, value in fields[item.owner_key] if name == item.field_name} != {digest}:
            raise AuditIntegrityError(f"Missing or inconsistent {owner_table}.{item.field_name} publication for {item.owner_key}")
    store.require_inherited_roles(
        {(digest, item.field_name) for item, digest in zip(refs, digests, strict=True)}, source_run_id=source_run_id
    )
    return fields


def require_published_ref(
    store: RunPayloadStore, *, source_run_id: str, owner_table: str, owner_key: str, field_name: str, ref: str | None
) -> None:
    """Validate the audited owner and the independent target hold before hydration."""
    require_published_refs(store, source_run_id=source_run_id, owner_table=owner_table, refs=(PublishedRef(owner_key, field_name, ref),))


@contextmanager
def source_page(
    store: PayloadStore | None, *, source_run_id: str, owner_table: str, refs: Sequence[PublishedRef], owner_keys: Collection[str] = ()
) -> Iterator[SourceFields]:
    """Validate one bounded page of references, and check the holds of what is read inside once, at the end.

    Nothing that was read inside may be acted on before the block has ended.
    An audit-only store has no publications and no holds.
    """
    if not isinstance(store, RunPayloadStore):
        yield {}
        return
    fields = require_published_refs(store, source_run_id=source_run_id, owner_table=owner_table, refs=refs, owner_keys=owner_keys)
    with store.reading_page():
        yield fields


def published_call_refs(call: Call, *, request: bool, response: bool) -> tuple[PublishedRef, ...]:
    """The archived request and response of a source call, as its own record names them."""
    archived: list[tuple[str, str | None, str | None]] = []
    if request:
        archived.append(("request_ref", call.request_ref, call.request_hash))
    if response and call.response_ref is not None:
        # A rejected call can have no response. Its recorded status and
        # hash-only cases remain subject to the call admission checks.
        archived.append(("response_ref", call.response_ref, call.response_hash))
    for field, ref, content_hash in archived:
        if ref != content_hash:
            raise AuditIntegrityError(f"Source call {call.call_id} has inconsistent {field} evidence")
    return tuple(PublishedRef(call.call_id, field, ref) for field, ref, _ in archived)


def require_call_payload(store: RunPayloadStore, source_run_id: str, call: Call, *, response: bool) -> None:
    """Check the exact archived request or response before the data repository reads it."""
    refs = published_call_refs(call, request=not response, response=response)
    if refs:
        require_published_refs(store, source_run_id=source_run_id, owner_table="calls", refs=refs)


def require_published_calls(store: RunPayloadStore, source_run_id: str, call_ids: Collection[str]) -> None:
    """Require that each call whose payloads the source run published is still recorded.

    The run writes a call and its publication together, and never removes a publication.
    """
    p = publications.c
    owners = (
        select(p.owner_key)
        .where(
            p.namespace == store.binding.namespace, p.kind == PayloadHolderKind.RUN, p.holder_id == source_run_id, p.owner_table == "calls"
        )
        .distinct()
    )
    with store.db.read_only_connection() as conn, conn.execute(owners.execution_options(yield_per=1000)) as rows:
        missing = sum(1 for owner in rows.scalars() if owner not in call_ids)
    if missing:
        raise AuditIntegrityError(f"The source run published payloads for {missing} calls which it does not record")


def _refused_by_source(
    store: RunPayloadStore,
    source_run_id: str,
    table: str,
    key: str,
    manifest: DependencyManifest,
    *,
    direct: frozenset[str],
    row_id: str | None,
    published: SourceFields,
) -> frozenset[str]:
    """Match every semantic coordinate and digest to this specific original publication.

    Return the digests that the source run refused for this row. Only a row or
    token envelope, which names its ``row_id``, can have refused references.
    """
    recorded = {(name, digest) for name, digest in published[key] if name not in direct}
    expected = {(entry.location, entry.sha256) for entry in manifest.entries}
    refused = frozenset(digest for _, digest in expected - recorded)
    if row_id is None:
        consistent = not manifest.rejections and not refused
    else:
        manifest.require_row_reads()
        consistent = not refused or _source_refusals(store, source_run_id, (row_id,), refused) == refused
    if not consistent or not recorded <= expected:
        raise AuditIntegrityError(f"Source payload dependencies disagree with {table} publication {key}")
    return refused


def _require_declaration(
    store: PayloadStore, source_run_id: str, table: str, key: str, manifest: DependencyManifest, *, direct: frozenset[str]
) -> None:
    """Match one owner's declaration and check that this run holds everything that it names."""
    if isinstance(store, RunPayloadStore):
        published = _source_fields(store, source_run_id, table, (key,))
        _refused_by_source(store, source_run_id, table, key, manifest, direct=direct, row_id=None, published=published)
        store.require_inherited_roles({(entry.sha256, entry.location) for entry in manifest.entries}, source_run_id=source_run_id)


class _Declarations:
    """Match the declarations of one page of owners, then check in one step that this run holds everything they name."""

    def __init__(self, store: PayloadStore, source_run_id: str, table: str, published: SourceFields) -> None:
        self._store = store
        self._source_run_id = source_run_id
        self._table = table
        self._published = published
        self._roles: set[tuple[str, str]] = set()

    def match(
        self, key: str, manifest: DependencyManifest, *, direct: frozenset[str] = frozenset(), row_id: str | None = None
    ) -> frozenset[str]:
        """Return the digests that the source run refused for this row."""
        if not isinstance(self._store, RunPayloadStore):
            return frozenset()
        refused = _refused_by_source(
            self._store, self._source_run_id, self._table, key, manifest, direct=direct, row_id=row_id, published=self._published
        )
        self._roles.update((entry.sha256, entry.location) for entry in manifest.entries if entry.sha256 not in refused)
        return refused

    def require_held(self) -> None:
        if isinstance(self._store, RunPayloadStore):
            self._store.require_inherited_roles(self._roles, source_run_id=self._source_run_id)


def _source_holder_on(conn: Connection, source_run_id: str) -> HolderKey:
    generation = conn.scalar(select(runs.c.payload_generation).where(runs.c.run_id == source_run_id))
    if generation is None:
        raise AuditIntegrityError(f"Source run {source_run_id} has no payload generation")
    return HolderKey(PayloadHolderKind.RUN, source_run_id, generation)


def _source_refusals(store: RunPayloadStore, source_run_id: str, row_ids: Collection[str], refs: Collection[str]) -> frozenset[str]:
    """Return the digests that the source RUN refused for any of its own rows."""
    with store.db.read_only_connection() as conn:
        found = refused_references_on(
            conn,
            namespace=store.binding.namespace,
            holder=_source_holder_on(conn, source_run_id),
            references=[(row_id, ref) for row_id in row_ids for ref in sorted(refs)],
        )
    return frozenset(ref for _, ref in found)


class SourceRefusals:
    """Look up the source run's decision for the row that a replayed row repeats.

    The two runs give one source row different IDs. Its source node and its
    position in that source are the same in both.
    """

    def __init__(self, store: RunPayloadStore, source_run_id: str) -> None:
        self._store = store
        self._source_run_id = source_run_id

    def _accepted(self, conn: Connection, row_id: str, step: str, digest: str) -> bool:
        """Check the same immutable coordinates admitted by collect_source_payload_refs."""

        def accepted(table: str, owners: Collection[str]) -> bool:
            fields = _source_fields(self._store, self._source_run_id, table, owners, connection=conn)
            for roles in fields.values():
                for name, ref in roles:
                    if ref != digest or name in {"source_data_ref", "token_data_ref"}:
                        continue
                    kind, node, _, _ = json.loads(name)
                    if node == step and kind in ROW_READ_KINDS:
                        return True
            return False

        if accepted("rows", (row_id,)):
            return True
        tokens = tokens_table.c
        query = select(tokens.token_id).where(
            tokens.run_id == self._source_run_id, tokens.row_id == row_id, tokens.token_data_ref.is_not(None)
        )
        return any(accepted("tokens", page) for page in batched(conn.scalars(query), SOURCE_PAGE, strict=False))

    def refused(self, row_ids: tuple[str, ...], content_hash: str, *, node_id: str | None) -> RefusedReference | None:
        """The refusal that this step got in the source run. A node has the same ID in both runs."""
        if not row_ids:
            return None
        plan = self._store.dependencies
        current, source = rows_table.alias("current_rows"), rows_table.alias("source_rows")
        same_row = and_(
            source.c.run_id == self._source_run_id,
            source.c.source_node_id == current.c.source_node_id,
            source.c.source_row_index == current.c.source_row_index,
        )
        with self._store.db.read_only_connection() as conn:
            source_rows = [
                row_id
                for chunk in bind_budget_chunks(row_ids)
                for row_id in conn.scalars(
                    select(source.c.row_id)
                    .join_from(current, source, same_row)
                    .where(current.c.run_id == self._store.run_id, current.c.row_id.in_(chunk))
                )
            ]
            if len(source_rows) != len(row_ids):
                raise AuditIntegrityError("A replayed row has no matching row in the source run")
            return refusal_for_step_on(
                conn,
                namespace=self._store.binding.namespace,
                holder=_source_holder_on(conn, self._source_run_id),
                row_ids=tuple(source_rows),
                sha256=content_hash,
                step=None if plan is None else plan.reading_step(node_id),
                accepted_before_batch=lambda row_id, step: self._accepted(conn, row_id, step, content_hash),
            )


def source_refusals(store: PayloadStore, source_run_id: str) -> SourceRefusals | None:
    """An audit-only store records no refusals."""
    return SourceRefusals(store, source_run_id) if isinstance(store, RunPayloadStore) else None


def _pdf_outputs(
    factory: RecorderFactory | LandscapeReadRepositories,
    source_run_id: str,
    store: PayloadStore,
    plan: PayloadDependencyPlan,
    pdf_states: dict[str, NodeStateCompleted | NodeStateFailed],
    pdf_state_ids: set[str],
) -> set[str]:
    outputs: set[str] = set()
    observed: set[str] = set()
    for call in factory.query.get_all_calls_for_run(source_run_id):
        if call.state_id is None or call.state_id not in pdf_state_ids:
            continue
        if call.state_id not in pdf_states:
            raise AuditIntegrityError(f"Source run {source_run_id}: PDF call {call.call_id} belongs to a nonterminal node state")
        if call.call_type is not CallType.FILESYSTEM or call.status is not CallStatus.SUCCESS:
            raise AuditIntegrityError(f"Source run {source_run_id}: PDF call {call.call_id} is not a successful filesystem receipt")
        if call.state_id in observed:
            raise AuditIntegrityError(f"Source run {source_run_id}: PDF state {call.state_id} has multiple render receipts")
        observed.add(call.state_id)
        if isinstance(store, RunPayloadStore):
            require_call_payload(store, source_run_id, call, response=True)
        response = factory.execution.get_call_response_data(call.call_id)
        if response.state is not CallDataState.AVAILABLE or response.data is None:
            raise AuditIntegrityError(f"Source run {source_run_id}: PDF call {call.call_id} has no retained render receipt")
        receipt: Any = deep_thaw(response.data)
        if (
            type(receipt) is dict
            and "format" in receipt
            and type(receipt["format"]) is str
            and receipt["format"] in PDF_RENDER_RETIRED_FORMATS
        ):
            raise AuditIntegrityError(
                f"Source run {source_run_id}: PDF state {call.state_id} was recorded as {receipt['format']}, "
                f"which is no longer replayed (current {PDF_RENDER_FORMAT})"
            )
        state = pdf_states[call.state_id]
        manifest = plan.pdf_dependencies(state.node_id, receipt)
        if (type(state) is NodeStateCompleted) != (receipt["result_status"] == "success"):
            raise AuditIntegrityError(f"Source run {source_run_id}: PDF call {call.call_id} result contradicts node state")
        _require_declaration(store, source_run_id, "calls", call.call_id, manifest, direct=frozenset({"request_ref", "response_ref"}))
        outputs.update(manifest.digests)
    missing = {key for key, state in pdf_states.items() if type(state) is NodeStateCompleted and key not in observed}
    if missing:
        raise AuditIntegrityError(f"Source run {source_run_id}: completed PDF states without typed render receipts: {sorted(missing)}")
    return outputs


def _descriptor_refs(
    factory: RecorderFactory | LandscapeReadRepositories,
    source_run_id: str,
    store: PayloadStore,
    graph: ExecutionGraph,
    plan: PayloadDependencyPlan,
) -> frozenset[str]:
    """A blob_rows source checks existence of every descriptor before its first row."""
    descriptors = {node: plan.source_dependencies(node) for node in graph.get_sources()}
    if not any(manifest.entries for manifest in descriptors.values()):
        return frozenset()
    operations = factory.execution.get_operations_for_run(source_run_id)
    refs: set[str] = set()
    for node, manifest in descriptors.items():
        if not manifest.entries:
            continue
        loads = [op for op in operations if op.node_id == node and op.operation_type == "source_load"]
        if len(loads) != 1 or loads[0].status != "completed":
            raise AuditIntegrityError(f"Source run {source_run_id}: missing unique completed source load for {node}")
        _require_declaration(store, source_run_id, "operations", loads[0].operation_id, manifest, direct=frozenset({"input_data_ref"}))
        refs.update(manifest.digests)
    return frozenset(refs)


def collect_source_payload_refs(
    factory: RecorderFactory | LandscapeReadRepositories,
    source_run_id: str,
    *,
    source_store: PayloadStore,
    graph: ExecutionGraph,
    quarantined_rows: frozenset[tuple[str, int]] = frozenset(),
) -> SourcePayloadRefs:
    """Reclassify each source envelope at its recorded position in the admitted graph."""
    plan = PayloadDependencyPlan.from_graph(graph)
    existence_refs = _descriptor_refs(factory, source_run_id, source_store, graph, plan)
    inputs: set[str] = set()
    multipart: set[str] = set()
    outputs: set[str] = set()

    def record_inputs(declared: _Declarations, key: str, direct: str, row_id: str, manifest: DependencyManifest) -> None:
        absent = declared.match(key, manifest, direct=frozenset({direct}), row_id=row_id)
        for entry in manifest.entries:
            if entry.sha256 in absent:
                continue
            # Multipart content is read lazily under the request byte bound.
            if entry.kind is DependencyKind.MULTIPART:
                multipart.add(entry.sha256)
            elif entry.kind in (DependencyKind.SCALAR, DependencyKind.IMAGE):
                inputs.add(entry.sha256)

    for batch in (page for rows in factory.query.iter_rows_for_run(source_run_id) for page in batched(rows, SOURCE_PAGE, strict=False)):
        row_refs = [PublishedRef(row.row_id, "source_data_ref", row.source_data_ref) for row in batch]
        with source_page(source_store, source_run_id=source_run_id, owner_table="rows", refs=row_refs) as published:
            declared = _Declarations(source_store, source_run_id, "rows", published)
            for row in batch:
                data = factory.query.get_row_data(row.row_id)
                if data.state is not RowDataState.AVAILABLE or data.data is None:
                    raise AuditIntegrityError(f"Source run {source_run_id}: row {row.row_id} payload unavailable")
                manifest = (
                    DependencyManifest()
                    if (row.source_node_id, row.source_row_index) in quarantined_rows
                    else plan.classify(data.data, node_id=row.source_node_id, after_node=True)
                )
                record_inputs(declared, row.row_id, "source_data_ref", row.row_id, manifest)
            declared.require_held()

    steps: dict[int, list[str]] = {}
    for node_id, step in graph.get_node_step_map().items():
        steps.setdefault(step, []).append(node_id)
    tokens = [token for token in factory.query.get_all_tokens_for_run(source_run_id) if token.token_data_ref is not None]
    producers: dict[str, str] = {}
    for token in tokens:
        step_index = token.step_in_pipeline
        if type(step_index) is not int or step_index < 1 or step_index not in steps or len(steps[step_index]) != 1:
            raise AuditIntegrityError(f"Source run {source_run_id}: token {token.token_id} lacks an unambiguous producer step")
        producers[token.token_id] = steps[step_index][0]
    for token_page in batched(tokens, SOURCE_PAGE, strict=False):
        token_refs = [PublishedRef(token.token_id, "token_data_ref", token.token_data_ref) for token in token_page]
        with source_page(source_store, source_run_id=source_run_id, owner_table="tokens", refs=token_refs) as published:
            declared = _Declarations(source_store, source_run_id, "tokens", published)
            for token in token_page:
                token_data = source_store.retrieve(_audited_ref(token.token_data_ref, location="tokens.token_data_ref"))
                if hashlib.sha256(token_data).hexdigest() != token.token_data_ref:
                    raise AuditIntegrityError(f"Source run {source_run_id}: token {token.token_id} payload hash mismatch")
                try:
                    decoded = checkpoint_loads(token_data.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise AuditIntegrityError(
                        f"Source run {source_run_id}: token {token.token_id} payload is invalid checkpoint JSON"
                    ) from exc
                if (
                    type(decoded) is not dict
                    or set(decoded) != {"data", "contract"}
                    or type(decoded["contract"]) is not dict
                    or type(decoded["data"]) is not dict
                ):
                    raise AuditIntegrityError(f"Source run {source_run_id}: token {token.token_id} has no data/contract envelope")
                envelope = PipelineRow(decoded["data"], SchemaContract.from_checkpoint(decoded["contract"]))
                manifest = plan.classify(envelope, node_id=producers[token.token_id], after_node=True)
                record_inputs(declared, token.token_id, "token_data_ref", token.row_id, manifest)
            declared.require_held()

    pdf_nodes = {node.node_id for node in factory.data_flow.get_nodes(source_run_id) if node.plugin_name == "pdf_rasterize"}
    pdf_states: dict[str, NodeStateCompleted | NodeStateFailed] = {}
    pdf_state_ids: set[str] = set()
    completed: list[NodeStateCompleted] = []
    for state in factory.query.get_all_node_states_for_run(source_run_id):
        if state.node_id in pdf_nodes:
            if not plan.is_pdf(state.node_id):
                raise AuditIntegrityError(f"Source run {source_run_id}: PDF renderer disagrees with graph")
            pdf_state_ids.add(state.state_id)
            if type(state) is NodeStateCompleted or type(state) is NodeStateFailed:
                pdf_states[state.state_id] = state
        if type(state) is NodeStateCompleted:
            completed.append(state)
    for state_page in batched(completed, SOURCE_PAGE, strict=False):
        state_keys = [state.state_id for state in state_page]
        with source_page(source_store, source_run_id=source_run_id, owner_table="node_states", refs=(), owner_keys=state_keys) as published:
            declared = _Declarations(source_store, source_run_id, "node_states", published)
            for state in state_page:
                manifest = plan.fetch_dependencies_from_json(state.node_id, state.success_reason_json)
                declared.match(state.state_id, manifest)
                for entry in manifest.entries:
                    outputs.add(entry.sha256)
                    if entry.kind is DependencyKind.FETCH:
                        inputs.add(entry.sha256)
            declared.require_held()

    outputs.update(_pdf_outputs(factory, source_run_id, source_store, plan, pdf_states, pdf_state_ids))
    with source_store.reading_page() if isinstance(source_store, RunPayloadStore) else nullcontext():
        for ref in inputs | outputs:
            content = source_store.retrieve(ref)
            if hashlib.sha256(content).hexdigest() != ref:
                raise AuditIntegrityError(f"Source run {source_run_id}: blob {ref} failed integrity check")
    return SourcePayloadRefs(
        input_refs=frozenset(inputs | multipart),
        output_refs=frozenset(outputs),
        existence_refs=existence_refs,
    )


class SourceBoundPayloadStore:
    """Read only audited source blobs and write only new-run audit payloads."""

    def __init__(
        self,
        *,
        mode: RunMode,
        source_store: PayloadStore,
        current_store: PayloadStore,
        source_refs: Collection[str],
        output_refs: Collection[str] = (),
        existence_refs: Collection[str] = (),
        refusals: SourceRefusals | None = None,
    ) -> None:
        if mode not in (RunMode.REPLAY, RunMode.VERIFY):
            raise ValueError("SourceBoundPayloadStore requires replay or verify mode")
        for ref in (*source_refs, *output_refs, *existence_refs):
            if type(ref) is not str or _HASH.fullmatch(ref) is None:
                raise ValueError("Source-run payload reference is not a SHA-256 hash")
        self._mode = mode
        self._source_store = source_store
        self._current_store = current_store
        self._source_refs = frozenset(source_refs)
        self._output_refs = frozenset(output_refs)
        self._existence_refs = frozenset(existence_refs)
        self._refusals = refusals
        self._node_id: str | None = None
        self._row_ids: tuple[str, ...] = ()

    @contextmanager
    def reading_rows(self, row_ids: tuple[str, ...], *, node_id: str | None) -> Iterator[None]:
        """Scope reads to the step and the rows of one plugin call. A plugin's own threads share the scope."""
        previous = self._row_ids, self._node_id
        self._row_ids, self._node_id = row_ids, node_id
        try:
            yield
        finally:
            self._row_ids, self._node_id = previous

    def _refused(self, content_hash: str) -> RefusedReference | None:
        return None if self._refusals is None else self._refusals.refused(self._row_ids, content_hash, node_id=self._node_id)

    def _require_source_ref(self, content_hash: str) -> None:
        """A reference that the source run refused for this row and step gives the same error again, not foreign evidence."""
        if _HASH.fullmatch(content_hash) is None:
            raise PayloadNotFoundError(content_hash or "(empty reference)")
        refused = self._refused(content_hash)
        if refused is not None:
            raise refused.error()
        if content_hash not in self._source_refs:
            raise IntegrityError("Payload reference is absent from source-run audit evidence")

    def retrieve(self, content_hash: str) -> bytes:
        self._require_source_ref(content_hash)
        original = self._source_store.retrieve(content_hash)
        self._check_hash(content_hash, original)
        if self._mode is RunMode.REPLAY:
            return original
        current = self._current_store.retrieve(content_hash)
        self._check_hash(content_hash, current)
        if current != original:
            raise IntegrityError("Current payload bytes differ from source-run evidence")
        return current

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        self._require_source_ref(content_hash)
        original = self._source_store.retrieve_bounded(content_hash, max_bytes=max_bytes)
        if original is None:
            return None
        self._check_hash(content_hash, original)
        if self._mode is RunMode.REPLAY:
            return original
        current = self._current_store.retrieve_bounded(content_hash, max_bytes=max_bytes)
        if current is None:
            raise IntegrityError("Current payload exceeds source-run payload size bound")
        self._check_hash(content_hash, current)
        if current != original:
            raise IntegrityError("Current payload bytes differ from source-run evidence")
        return current

    def restore_output(self, content_hash: str) -> str:
        """Copy an archived output to the new run's audit store after checking it."""
        if self._mode is not RunMode.REPLAY:
            raise ValueError("restore_output is replay-only")
        original = self.read_output(content_hash)
        stored_ref = self._current_store.store(original)
        if stored_ref != content_hash:
            raise IntegrityError("New-run audit store returned a different output hash")
        return stored_ref

    def read_output(self, content_hash: str) -> bytes:
        """Read a retained source output only when the audit allowlist names it."""
        if content_hash not in self._output_refs:
            raise IntegrityError("Output reference is absent from source-run audit evidence")
        original = self._source_store.retrieve(content_hash)
        self._check_hash(content_hash, original)
        return original

    def store(self, content: bytes) -> str:
        if self._mode is RunMode.REPLAY:
            content_hash = hashlib.sha256(content).hexdigest()
            if content_hash not in self._output_refs:
                raise IntegrityError("Replay output has no source-run payload evidence")
            if self.read_output(content_hash) != content:
                raise IntegrityError("Replay output bytes differ from source-run evidence")
            stored_ref = self._current_store.store(content)
            if stored_ref != content_hash:
                raise IntegrityError("New-run audit store returned a different output hash")
            return stored_ref
        return self._current_store.store(content)

    def exists(self, content_hash: str) -> bool:
        known = content_hash in self._source_refs or content_hash in self._existence_refs
        return known and not self._refused(content_hash) and self._source_store.exists(content_hash)

    def delete(self, content_hash: str) -> bool:
        raise IntegrityError("A replay/verify run cannot delete payload evidence")

    @staticmethod
    def _check_hash(content_hash: str, content: bytes) -> None:
        if hashlib.sha256(content).hexdigest() != content_hash:
            raise IntegrityError("Payload content does not match source-run hash")
