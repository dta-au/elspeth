"""Content-addressed payload access bound to source-run audit evidence.

The caller derives ``source_refs`` from retained source-run row and node
payloads, not from incoming row values. This prevents a replay row from using
an arbitrary hash as authority to read an unrelated payload in the store.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, select

from elspeth.contracts.audit import NodeStateCompleted, NodeStateFailed
from elspeth.contracts.enums import CallStatus, CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyKind, DependencyManifest, PublishedRef
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError, PayloadStore
from elspeth.contracts.pdf_render import PDF_RENDER_FORMAT, PDF_RENDER_RETIRED_FORMATS
from elspeth.contracts.row_data import CallDataState, RowDataState
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.checkpoint.serialization import checkpoint_loads
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.execution.operation_payloads import _source_output_child
from elspeth.core.landscape.execution.result_payloads import require_barrier_tokens_on
from elspeth.core.landscape.schema import rows_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.rejections import RefusedReference, refusal_for_step_on, source_row_id
from elspeth.core.payload_ledger.row_references import Uses, require_direct_on, settled_page_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import site_prefix, site_uses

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
    accepted_readers: frozenset[tuple[str, str, str]]


def _audited_ref(value: object, *, location: str) -> str:
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise AuditIntegrityError(f"{location}: expected a SHA-256 payload reference")
    return value


type SourcePage = dict[str, tuple[str | None, tuple[tuple[str, str], ...], DependencyManifest]]


def require_published_ref(
    store: RunPayloadStore, *, source_run_id: str, owner_table: str, owner_key: str, field_name: str, ref: str | None
) -> None:
    """Validate the audited owner and its direct site before hydration."""
    if store.source_run_id != source_run_id:
        raise AuditIntegrityError("Unexpected replay parent")
    prefix = site_prefix(run_id=source_run_id, table=owner_table, durable_key=owner_key)
    digest = _audited_ref(ref, location=f"{owner_table}.{field_name}")
    with store.db.read_only_connection() as conn:
        require_direct_on(conn, store, prefix, field_name, digest, owner_id=source_run_id)


@contextmanager
def source_page(
    store: PayloadStore | None, *, source_run_id: str, owner_table: str, refs: Sequence[PublishedRef], owner_keys: Collection[str] = ()
) -> Iterator[Uses]:
    """Match the original owners' direct sites before hydration, then fence the result."""
    if not isinstance(store, RunPayloadStore):
        yield ()
        return
    if store.source_run_id != source_run_id:
        raise AuditIntegrityError("Unexpected replay parent")
    prefixes = {
        key: site_prefix(run_id=source_run_id, table=owner_table, durable_key=key)
        for key in {*owner_keys, *(item.owner_key for item in refs)}
    }
    with store.reading_page(prefixes=prefixes.values()) as recorded:
        for item in refs:
            digest = _audited_ref(item.ref, location=f"{owner_table}.{item.field_name}")
            required = site_uses(
                namespace=store.binding.namespace,
                run_id=source_run_id,
                prefix=prefixes[item.owner_key],
                direct=((item.field_name, digest),),
                manifest=DependencyManifest(),
            )
            if not recorded.issuperset(required):
                raise AuditIntegrityError(f"Missing or inconsistent {owner_table}.{item.field_name} site for {item.owner_key}")
        yield tuple(recorded)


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
    for ref in refs:
        require_published_ref(
            store, source_run_id=source_run_id, owner_table="calls", owner_key=ref.owner_key, field_name=ref.field_name, ref=ref.ref
        )


def _require_declaration(
    store: PayloadStore, source_run_id: str, table: str, key: str, manifest: DependencyManifest, *, direct: Sequence[PublishedRef]
) -> None:
    if isinstance(store, RunPayloadStore):
        prefix = site_prefix(run_id=source_run_id, table=table, durable_key=key)
        fields = tuple((item.field_name, _audited_ref(item.ref, location=table)) for item in direct)
        with (
            source_page(store, source_run_id=source_run_id, owner_table=table, refs=direct, owner_keys=(key,)) as recorded,
            store.db.read_only_connection() as conn,
        ):
            settled_page_on(conn, store, {prefix: (None, fields, manifest)}, recorded=recorded, source_run_id=source_run_id)


class SourceRefusals:
    """Look up the source run's decision for the row that a replayed row repeats.

    The two runs give one source row different IDs. Its source node and its
    position in that source are the same in both.
    """

    def __init__(self, store: RunPayloadStore, source_run_id: str, accepted_readers: frozenset[tuple[str, str, str]]) -> None:
        self._store = store
        self._source_run_id = source_run_id

        self._accepted_readers = accepted_readers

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
                run_id=self._source_run_id,
                row_ids=tuple(source_rows),
                sha256=content_hash,
                step=None if plan is None else plan.reading_step(node_id),
                accepted_before_batch=self._accepted_readers,
            )


def source_refusals(store: PayloadStore, source_run_id: str, accepted_readers: frozenset[tuple[str, str, str]]) -> SourceRefusals | None:
    """An audit-only store records no refusals."""
    return SourceRefusals(store, source_run_id, accepted_readers) if isinstance(store, RunPayloadStore) else None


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
        _require_declaration(
            store, source_run_id, "calls", call.call_id, manifest, direct=published_call_refs(call, request=True, response=True)
        )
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
        load = loads[0]
        direct = [
            PublishedRef(load.operation_id, name, digest)
            for name, digest in (("input_data_ref", load.input_data_ref), ("output_data_ref", load.output_data_ref))
            if digest is not None
        ]
        if isinstance(store, RunPayloadStore) and load.output_data_ref is not None:
            require_published_ref(
                store,
                source_run_id=source_run_id,
                owner_table="operations",
                owner_key=load.operation_id,
                field_name="output_data_ref",
                ref=load.output_data_ref,
            )
            metadata = store.retrieve_bounded(load.output_data_ref, max_bytes=1024)
            if metadata is None or load.output_data_ref != load.output_data_hash:
                raise AuditIntegrityError("Source load metadata exceeds its bound or differs from its hash")
            child = _source_output_child(metadata, load.output_data_hash)
            if child is not None:
                direct.append(PublishedRef(load.operation_id, "source_snapshot_ref", child))
        _require_declaration(store, source_run_id, "operations", load.operation_id, manifest, direct=direct)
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

    accepted_readers: set[tuple[str, str, str]] = set()
    replay_rows: dict[str, str] = {}

    def record_inputs(page: SourcePage, published: Uses) -> None:
        if isinstance(source_store, RunPayloadStore):
            with source_store.db.read_only_connection() as conn:
                accepted = settled_page_on(conn, source_store, page, recorded=published, source_run_id=source_run_id)
        else:
            accepted = {prefix: manifest for prefix, (_, _, manifest) in page.items()}
        for prefix, manifest in accepted.items():
            row_id = page[prefix][0]
            for entry in manifest.entries:
                if row_id is None:
                    outputs.add(entry.sha256)
                    if entry.kind is DependencyKind.FETCH:
                        inputs.add(entry.sha256)
                elif entry.kind in ROW_READ_KINDS:
                    accepted_readers.add((row_id, entry.node_id, entry.sha256))
                    # Read multipart content lazily under the request byte bound.
                    if entry.kind is DependencyKind.MULTIPART:
                        multipart.add(entry.sha256)
                    else:
                        inputs.add(entry.sha256)

    for batch in (page for rows in factory.query.iter_rows_for_run(source_run_id) for page in batched(rows, SOURCE_PAGE, strict=False)):
        row_refs = [PublishedRef(row.row_id, "source_data_ref", row.source_data_ref) for row in batch]
        with source_page(source_store, source_run_id=source_run_id, owner_table="rows", refs=row_refs) as published:
            page: SourcePage = {}
            for row in batch:
                if isinstance(source_store, RunPayloadStore):
                    replay_rows[row.row_id] = source_row_id(source_store.run_id, row.source_node_id, row.source_row_index)
                data = factory.query.get_row_data(row.row_id)
                if data.state is not RowDataState.AVAILABLE or data.data is None:
                    raise AuditIntegrityError(f"Source run {source_run_id}: row {row.row_id} payload unavailable")
                manifest = (
                    DependencyManifest()
                    if (row.source_node_id, row.source_row_index) in quarantined_rows
                    else plan.classify(data.data, node_id=row.source_node_id, after_node=True)
                )
                prefix = site_prefix(run_id=source_run_id, table="rows", durable_key=row.row_id)
                page[prefix] = (
                    row.row_id,
                    (("source_data_ref", _audited_ref(row.source_data_ref, location="rows.source_data_ref")),),
                    manifest,
                )
            record_inputs(page, published)

    steps: dict[int, list[str]] = {}
    for node_id, step in graph.get_node_step_map().items():
        steps.setdefault(step, []).append(node_id)
    all_tokens = factory.query.get_all_tokens_for_run(source_run_id)
    if any(token.join_group_id is not None and token.token_data_ref is None for token in all_tokens):
        raise AuditIntegrityError("Merged replay token lacks its payload reference")
    tokens = [token for token in all_tokens if token.token_data_ref is not None]
    producers: dict[str, str] = {}
    for token in tokens:
        step_index = token.step_in_pipeline
        if type(step_index) is not int or step_index < 1 or step_index not in steps or len(steps[step_index]) != 1:
            raise AuditIntegrityError(f"Source run {source_run_id}: token {token.token_id} lacks an unambiguous producer step")
        producers[token.token_id] = steps[step_index][0]
    for token_page in batched(tokens, SOURCE_PAGE, strict=False):
        merged = {
            token.token_id: (producers[token.token_id], _audited_ref(token.token_data_ref, location="tokens.token_data_ref"))
            for token in token_page
            if token.join_group_id is not None
        }
        if merged and isinstance(source_store, RunPayloadStore):
            with source_store.db.read_only_connection() as conn:
                require_barrier_tokens_on(conn, source_run_id, merged, merged=True)
        token_refs = [PublishedRef(token.token_id, "token_data_ref", token.token_data_ref) for token in token_page]
        with source_page(source_store, source_run_id=source_run_id, owner_table="tokens", refs=token_refs) as published:
            page = {}
            for token in token_page:
                digest = _audited_ref(token.token_data_ref, location="tokens.token_data_ref")
                token_data = source_store.retrieve(digest)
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
                prefix = site_prefix(run_id=source_run_id, table="tokens", durable_key=token.token_id)
                page[prefix] = (
                    token.row_id,
                    (("token_data_ref", _audited_ref(token.token_data_ref, location="tokens.token_data_ref")),),
                    manifest,
                )
            record_inputs(page, published)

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
            page = {}
            for state in state_page:
                manifest = plan.fetch_dependencies_from_json(state.node_id, state.success_reason_json)
                prefix = site_prefix(run_id=source_run_id, table="node_states", durable_key=state.state_id)
                page[prefix] = (None, (), manifest)
            record_inputs(page, published)

    outputs.update(_pdf_outputs(factory, source_run_id, source_store, plan, pdf_states, pdf_state_ids))
    for batch_refs in batched(sorted(inputs | outputs), SOURCE_PAGE, strict=False):
        with source_store.reading_page(batch_refs) if isinstance(source_store, RunPayloadStore) else nullcontext():
            for ref in batch_refs:
                content = source_store.retrieve(ref)
                if hashlib.sha256(content).hexdigest() != ref:
                    raise AuditIntegrityError(f"Source run {source_run_id}: blob {ref} failed integrity check")
    if isinstance(source_store, RunPayloadStore):
        # The child writer needs the same proven earlier readers as the
        # source-bound plugin, with the child's row identities.
        source_store._receipts.accepted_before_batch = frozenset(
            (replay_rows[row_id], step, digest) for row_id, step, digest in accepted_readers
        )
    return SourcePayloadRefs(
        input_refs=frozenset(inputs | multipart),
        output_refs=frozenset(outputs),
        existence_refs=existence_refs,
        accepted_readers=frozenset(accepted_readers),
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
        if self._current_store is self._source_store and isinstance(self._current_store, RunPayloadStore):
            return content_hash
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
            if self._current_store is self._source_store and isinstance(self._current_store, RunPayloadStore):
                return content_hash
            stored_ref = self._current_store.store(content)
            if stored_ref != content_hash:
                raise IntegrityError("New-run audit store returned a different output hash")
            return stored_ref
        return self._current_store.store(content)

    def exists(self, content_hash: str) -> bool:
        known = content_hash in self._source_refs or content_hash in self._existence_refs
        return known and not self._refused(content_hash) and self._source_store.exists(content_hash)

    @staticmethod
    def _check_hash(content_hash: str, content: bytes) -> None:
        if hashlib.sha256(content).hexdigest() != content_hash:
            raise IntegrityError("Payload content does not match source-run hash")
