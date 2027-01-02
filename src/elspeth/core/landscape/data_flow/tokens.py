"""Row and token lifecycle persistence (split from ``DataFlowRepository``).

Owns the ``rows``, ``tokens`` and ``token_parents`` audit aggregates: source
row creation, token creation, and the atomic fork/coalesce/expand lineage
writes. Fork and expand record the parent's TRANSIENT outcome inside the same
transaction as the child inserts — that atomicity is why those
``token_outcomes`` writes live here rather than in the outcome component.

Atomic transactions in fork/coalesce/expand use the connection provider's
explicit write-transaction boundary.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from sqlalchemy import CompoundSelect, and_, bindparam, func, select, union_all
from sqlalchemy.engine import Connection, RowMapping

from elspeth.contracts import AggregationParentDisposition, CoalesceParentCompletion, CommittedChild, CommittedCollect, Row, Token
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.engine import CollectorSuccessVerdict
from elspeth.contracts.enums import FrameKind, NodeStateStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError, RunLeadershipLostError
from elspeth.contracts.freeze import require_int
from elspeth.contracts.hashing import _normalize_frozen_and_reject_non_finite, declared_json
from elspeth.contracts.identity import LineageFrame, innermost_own_frame, pop_fork_frame, truncate_at_closer_frame
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_store import EphemeralPayloadStore, PayloadNotFoundError
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import normalize_for_canonical, stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_dumps, checkpoint_loads
from elspeth.core.ids import generate_id
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.collector_success import (
    checked_arrival_refs,
    complete_collector_on,
    open_collector_holds,
    validate_collector_on,
)
from elspeth.core.landscape.data_flow.ownership import RowTokenOwnership
from elspeth.core.landscape.data_flow.serialization import (
    canonical_or_recorded_hash,
    canonical_or_recorded_repr_payload,
)
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.lineage_frames import load_lineage_frame
from elspeth.core.landscape.payload_fencing import leader_payload_preparation
from elspeth.core.landscape.ports import LandscapeConnectionProvider
from elspeth.core.landscape.run_coordination_repository import (
    fenced_leader_transaction,
    fenced_member_transaction,
    require_leader_fence_on,
)
from elspeth.core.landscape.schema import (
    batch_members_table,
    batches_table,
    coalesce_effect_members_table,
    coalesce_effects_table,
    group_losses_table,
    group_records_table,
    node_states_table,
    rows_table,
    runs_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.rejections import prepare_source_refusals, source_row_id
from elspeth.core.payload_ledger.row_references import RowReferences, Uses, settle_on, settled_on, settled_page_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import site_prefix, site_uses, sites_on

if TYPE_CHECKING:
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.core.landscape.data_flow.outcomes import TokenOutcomeRepository
    from elspeth.core.landscape.execution.node_states import NodeStateRepository

__all__ = ["PreparedSourceRow", "RowTokenRepository"]


@dataclass(frozen=True, slots=True)
class PreparedSourceRow:
    """Exact source identity and verified payload uses ready for a fenced insert."""

    row: Row
    token_id: str
    uses: Uses
    manifest: DependencyManifest
    source_hash: str


@dataclass(frozen=True, slots=True)
class _TokenEnvelope:
    """One detached transform output, with its type-faithful bytes and digest."""

    row: PipelineRow
    content: bytes
    digest: str

    @classmethod
    def encode(cls, data: Mapping[str, object], contract: SchemaContract) -> _TokenEnvelope:
        detached = dict(data)
        content = checkpoint_dumps({"data": detached, "contract": contract.to_checkpoint_format()}).encode("utf-8")
        return cls(PipelineRow(detached, contract), content, sha256(content).hexdigest())

    @classmethod
    def decode(cls, content: bytes, *, digest: str, token_id: str) -> _TokenEnvelope:
        """Reopen the bytes that ``encode`` wrote for a committed token."""
        if sha256(content).hexdigest() != digest:
            raise AuditIntegrityError(f"Payload of token {token_id!r} does not match its content address")
        stored = checkpoint_loads(content.decode("utf-8"))
        if type(stored) is not dict or stored.keys() != {"data", "contract"}:
            raise AuditIntegrityError(f"Payload of token {token_id!r} is not a {{data, contract}} envelope")
        data, contract = stored["data"], stored["contract"]
        if type(data) is not dict or type(contract) is not dict:
            raise AuditIntegrityError(f"Payload of token {token_id!r} has an invalid data or contract field")
        return cls(PipelineRow(data, SchemaContract.from_checkpoint(contract)), content, digest)


@dataclass(frozen=True, slots=True)
class _PreparedChild:
    token_id: str
    store: RunPayloadStore | None
    uses: Uses


def _settle_children_on(conn: Connection, prepared: Sequence[_PreparedChild], *, winners: Sequence[str] | None = None) -> None:
    """Under the parent fence only durable child IDs can authorize a retry."""
    if not prepared:
        return
    store = prepared[0].store
    if any(child.store is not store for child in prepared):
        raise AuditIntegrityError("Prepared children have different writers")
    if store is None:
        return
    ids = [child.token_id for child in prepared] if winners is None else winners
    page = {}
    for child, token_id in zip(prepared, ids, strict=True):
        prefix = site_prefix(run_id=store.run_id, table="tokens", durable_key=token_id)
        if token_id == child.token_id:
            page[prefix] = child.uses
        else:
            proposed = site_prefix(run_id=store.run_id, table="tokens", durable_key=child.token_id)
            if any(use.site and not use.site.startswith(proposed) for use in child.uses):
                raise AuditIntegrityError("Prepared token sites differ from the proposed child")
            page[prefix] = tuple(use._replace(site=prefix + use.site[64:]) if use.site else use for use in child.uses)
    if len(page) != len(prepared):
        raise AuditIntegrityError("Duplicate child token identity")
    # RETURNING alone cannot see a subsequent change by an AFTER trigger.
    tokens = tokens_table.c
    stored = {
        token_id: digest
        for chunk in bind_budget_chunks(ids)
        for token_id, digest in conn.execute(
            select(tokens.token_id, tokens.token_data_ref).where(tokens.run_id == store.run_id, tokens.token_id.in_(chunk))
        )
    }
    if set(stored) != set(ids):
        raise AuditIntegrityError("Missing child token during payload publication")
    direct_role = stable_hash("token_data_ref")
    for token_id, digest in stored.items():
        prefix = site_prefix(run_id=store.run_id, table="tokens", durable_key=token_id)
        actual = [use.digest for use in page[prefix] if use.site == prefix + direct_role]
        if actual != ([] if digest is None else [digest]):
            raise AuditIntegrityError("Stored child reference differs from its prepared site")
    settle_on(conn, store, page, prior=winners is not None)


def _row_dependencies(
    store: RunPayloadStore,
    data: Mapping[str, object] | PipelineRow,
    *,
    node_id: str,
    route_label: str | None = None,
) -> DependencyManifest:
    if store.dependencies is None:
        raise AuditIntegrityError("A runnable row requires a compiled payload dependency plan")
    return store.dependencies.classify(data, node_id=node_id, route_label=route_label, after_node=route_label is None)


def _refused_envelope(identity: tuple[str | int | None, ...], digest: str) -> tuple[str, str]:
    """Name an envelope that has no committed ID yet. Its parent and position identify it across retries."""
    return stable_hash(identity), digest


def _refused_branch(node_id: str, parent_token_id: str, branch: str, row: PipelineRow) -> tuple[str, str]:
    return stable_hash(("fork_token", node_id, parent_token_id, branch)), _TokenEnvelope.encode(row.to_dict(), row.contract).digest


def _expected_child_frames(
    parent_path: tuple[LineageFrame, ...],
    *,
    kind: FrameKind,
    group_id: str,
    member_key: str,
) -> tuple[LineageFrame, ...]:
    """The child's expected persisted path: the parent's path plus one closer frame."""
    return (*parent_path, LineageFrame(kind=kind, group_id=group_id, member_key=member_key))


def _committed_release_ids(*, run_id: str, representative_token_id: str, closed_group_id: str) -> CompoundSelect[tuple[str]]:
    """The ids of the releases that this representative opened or that closed this group.

    Each condition finds its groups in an index of its own. Joined by OR,
    SQLite would visit every group of the run for each release.
    """
    groups = group_records_table.c
    in_run = select(groups.group_id).where(groups.run_id == run_id)
    return union_all(
        in_run.where(groups.opener_token_id == representative_token_id), in_run.where(groups.closes_group_id == closed_group_id)
    )


def is_release_group(conn: Connection, *, run_id: str, group_id: str) -> bool:
    """THE release-group predicate (META-38), defined once, read from the durable fact.

    A collector release group is the EXPAND group ``collect_tokens`` mints
    for the released children; its ``group_records.closes_group_id`` names
    the group it closed. A real fork/expand opener's row carries NULL. This
    is the only discriminator — a WRITTEN fact, never derived from lineage
    shape, terminal-path vocabulary, or binding config (none of which a
    durable-twin reader holds, and none of which survive nesting).

    Failure direction, pinned (META-38 amendment 2): True ONLY for a row
    whose ``closes_group_id`` IS NOT NULL; a row with NULL is a real
    opener's group — False, not skippable, so a merging closer's truncation
    RAISES on it; a MISSING row raises ``AuditIntegrityError`` — an audit
    inconsistency (every group is minted with its row in the same
    transaction as its frames), never answered False, because a False
    would let a closer silently truncate past a frame nobody minted.

    Why a WRITTEN fact beats the two derived alternatives the panel found:
    (1) deriving release-ness from ``token_outcomes`` paths is fail-OPEN —
    an absent terminal reads as "release" and becomes truncatable — and it
    depends on a four-value terminal-path vocabulary replicated in two
    implementations; (2) the node_state-at-declared-opener derivation
    (``RowProcessor._rederive_expand_binding``) is config-dependent and
    cannot run in this durable twin, which holds no bindings.
    """
    row = conn.execute(
        select(group_records_table.c.closes_group_id).where(
            group_records_table.c.run_id == run_id,
            group_records_table.c.group_id == group_id,
        )
    ).one_or_none()
    if row is None:
        raise AuditIntegrityError(
            f"is_release_group: group {group_id!r} (run {run_id!r}) has no group_records row — a lineage frame names a group the audit trail never minted."
        )
    return row.closes_group_id is not None


class RowTokenRepository:
    """Source row and token lifecycle writes: create, fork, coalesce, expand.

    Atomic transactions in fork/coalesce/expand use the connection provider's
    explicit write-transaction boundary.
    """

    def __init__(
        self,
        db: LandscapeConnectionProvider,
        ops: DatabaseOps,
        *,
        ownership: RowTokenOwnership,
        payload_store: PayloadStore | None = None,
        outcomes: TokenOutcomeRepository | None = None,
        node_states: NodeStateRepository | None = None,
    ) -> None:
        self._db = db
        self._ops = ops
        self._ownership = ownership
        self._payload_store = payload_store
        self._outcomes = outcomes
        self._node_states = node_states

    def _load_lineage_frames(self, conn: Connection, *, token_id: str, run_id: str) -> tuple[LineageFrame, ...]:
        """Verify the token's durable mint path inside the current transaction."""
        return self.load_lineage_paths(run_id, [token_id], conn=conn)[token_id]

    _LOAD_LINEAGE_PATHS_CHUNK_SIZE = 500

    def load_lineage_paths(
        self, run_id: str, token_ids: Sequence[str], *, conn: Connection | None = None
    ) -> dict[str, tuple[LineageFrame, ...]]:
        """Batch-load lineage paths from token_lineage_frames (outermost first).

        Every requested token_id is a key; tokens with no frames rows map to ().
        Depth gaps or duplicate depths are audit corruption (the frames are
        written atomically with the token INSERT — WS1a Task 6).

        ``conn``: reuse an ALREADY-OPEN transaction (e.g. a replay predicate
        running inside ``fork_token``'s write transaction) instead of opening
        a fresh one — SQLite refuses a nested BEGIN on the same connection.
        ``None`` (the default, external callers) opens its own read scope.
        """
        token_id_list = list(token_ids)
        paths: dict[str, list[tuple[int, LineageFrame]]] = {token_id: [] for token_id in token_id_list}

        def _load(active_conn: Connection) -> None:
            for offset in range(0, len(token_id_list), self._LOAD_LINEAGE_PATHS_CHUNK_SIZE):
                chunk = token_id_list[offset : offset + self._LOAD_LINEAGE_PATHS_CHUNK_SIZE]
                rows = active_conn.execute(
                    select(
                        token_lineage_frames_table.c.token_id,
                        token_lineage_frames_table.c.depth,
                        token_lineage_frames_table.c.kind,
                        token_lineage_frames_table.c.group_id,
                        token_lineage_frames_table.c.member_key,
                    )
                    .where(token_lineage_frames_table.c.run_id == run_id)
                    .where(token_lineage_frames_table.c.token_id.in_(chunk))
                    .order_by(token_lineage_frames_table.c.token_id, token_lineage_frames_table.c.depth)
                ).fetchall()
                for row in rows:
                    paths[row.token_id].append(load_lineage_frame(row, run_id=run_id))

        if token_id_list:
            if conn is not None:
                _load(conn)
            else:
                with self._db.connection() as scoped_conn:
                    _load(scoped_conn)
        result: dict[str, tuple[LineageFrame, ...]] = {}
        for token_id, entries in paths.items():
            depths = [depth for depth, _frame in entries]
            if depths != list(range(len(depths))):
                raise AuditIntegrityError(
                    f"token_lineage_frames for token {token_id!r} (run {run_id!r}) has non-dense depths {depths} — audit corruption"
                )
            result[token_id] = tuple(frame for _depth, frame in entries)
        return result

    @staticmethod
    def _insert_lineage_frames(conn: Connection, *, token_id: str, run_id: str, frames: Sequence[LineageFrame]) -> None:
        RowTokenRepository._insert_lineage_frames_many(conn, run_id=run_id, paths={token_id: frames})

    @staticmethod
    def _insert_lineage_frames_many(conn: Connection, *, run_id: str, paths: Mapping[str, Sequence[LineageFrame]]) -> None:
        values = [
            {
                "token_id": token_id,
                "run_id": run_id,
                "depth": depth,
                "kind": frame.kind.value,
                "group_id": frame.group_id,
                "member_key": frame.member_key,
            }
            for token_id, frames in paths.items()
            for depth, frame in enumerate(frames)
        ]
        if values:
            result = conn.execute(token_lineage_frames_table.insert().returning(token_lineage_frames_table.c.token_id), values)
            if len(result.fetchall()) != len(values):
                raise AuditIntegrityError("lineage frame INSERT affected zero rows or an incomplete batch")

    @staticmethod
    def _insert_child_tokens_on(conn: Connection, *, run_id: str, children: Sequence[Token], parent_token_id: str, verb: str) -> None:
        """Persist one opener's children, parent links and frames as three batches."""
        if not children:
            return
        result = conn.execute(
            tokens_table.insert().returning(tokens_table.c.token_id),
            [
                {
                    "token_id": child.token_id,
                    "row_id": child.row_id,
                    "run_id": run_id,
                    "step_in_pipeline": child.step_in_pipeline,
                    "created_at": child.created_at,
                    "token_data_ref": child.token_data_ref,
                }
                for child in children
            ],
        )
        if len(result.fetchall()) != len(children):
            raise AuditIntegrityError(f"{verb}: child token INSERT affected zero rows or an incomplete batch")
        result = conn.execute(
            token_parents_table.insert().returning(token_parents_table.c.token_id),
            [
                {"token_id": child.token_id, "parent_token_id": parent_token_id, "run_id": run_id, "ordinal": ordinal}
                for ordinal, child in enumerate(children)
            ],
        )
        if len(result.fetchall()) != len(children):
            raise AuditIntegrityError(f"{verb}: token_parent INSERT affected zero rows or an incomplete batch")
        RowTokenRepository._insert_lineage_frames_many(
            conn, run_id=run_id, paths={child.token_id: child.lineage_path for child in children}
        )

    def _assert_parent_lineage(self, conn: Connection, *, parent_ref: TokenRef, supplied: tuple[LineageFrame, ...]) -> None:
        """Cross-check a parent's supplied current path against its durable mint frames.

        Exact equality, with ONE sanctioned divergence (ruling 27): a row_union
        release pops the parent's FORK frame via contracts.identity.pop_fork_frame
        — from wherever it sits in the mint path, not necessarily innermost (a
        row-multiplying transform inside the branch, e.g. an expand, stacks an
        EXPAND frame on top of the branch's FORK frame before the token reaches
        the union) — so a released token's current path is its mint frames minus
        that ONE FORK frame, symmetric with the pop itself. The release is
        journal-first, so the durable witness is the token's own row_union
        work-item row having left BLOCKED.
        """
        mint = self._load_lineage_frames(conn, token_id=parent_ref.token_id, run_id=parent_ref.run_id)
        if supplied == mint:
            return
        if mint and self._row_union_release_witness(conn, token_id=parent_ref.token_id, run_id=parent_ref.run_id):
            for frame in mint:
                if frame.kind is FrameKind.FORK and supplied == pop_fork_frame(mint, group_id=frame.group_id):
                    return
        raise AuditIntegrityError(
            f"parent lineage divergence for token {parent_ref.token_id!r} (run {parent_ref.run_id!r}): "
            f"supplied={supplied!r} mint={mint!r} and no completed row_union release explains the difference"
        )

    @staticmethod
    def _row_union_release_witness(conn: Connection, *, token_id: str, run_id: str) -> bool:
        """Durable evidence a row_union closer released this token (ruling 27)."""
        count = conn.execute(
            select(func.count())
            .select_from(token_work_items_table)
            .where(token_work_items_table.c.run_id == run_id)
            .where(token_work_items_table.c.token_id == token_id)
            .where(token_work_items_table.c.row_union_name.is_not(None))
            .where(token_work_items_table.c.status != TokenWorkStatus.BLOCKED.value)
        ).scalar()
        return bool(count)

    def _run_store(self, run_id: str, *, leader: CoordinationToken | None = None) -> RunPayloadStore | None:
        store = self._payload_store
        if not isinstance(store, RunPayloadStore):
            header = self._ops.execute_fetchone(select(runs_table.c.payload_mode).where(runs_table.c.run_id == run_id))
            if header is None:
                raise AuditIntegrityError(f"No run header for row payload in run {run_id!r}")
            if header.payload_mode == PayloadRunMode.RUNNABLE:
                raise AuditIntegrityError("A RUNNABLE row requires a bound payload store")
            if header.payload_mode is None and store is None:
                return None
            if header.payload_mode != PayloadRunMode.AUDIT_ONLY or (store is not None and not isinstance(store, EphemeralPayloadStore)):
                raise AuditIntegrityError("Row payload store does not match the authorized run mode")
            return None
        if store.run_id != run_id or store.db.engine is not self._db.engine:
            raise AuditIntegrityError("Row payload store belongs to a different run or database")
        if leader is not None and store.authority.token != leader:
            raise AuditIntegrityError("Row payload store belongs to a different leader")
        return store

    def _prepare_outputs(
        self,
        store: RunPayloadStore | None,
        *,
        row_id: str,
        parent_key: str,
        node_id: str | None,
        verb: str,
        envelopes: Sequence[_TokenEnvelope],
        replay: bool,
        winners: Sequence[str],
    ) -> list[_PreparedChild]:
        """Verify each output before the fence. A prior claim forbids rewriting its bytes."""
        if not envelopes:
            return []
        assert self._payload_store is not None
        payload_store = self._payload_store if store is None else store
        manifests = []
        if store is not None:
            if node_id is None:
                raise AuditIntegrityError(f"{verb}: a RUNNABLE output requires the current node")
            # Classify the entire batch before acquiring even its first member.
            for envelope in envelopes:
                manifest = _row_dependencies(store, envelope.row, node_id=node_id)
                manifest.require_row_reads()
                manifests.append(manifest)
            references = RowReferences(store, row_id=row_id, settled=replay)
            references.load(manifests)
        supplied = {} if replay else {item.digest: item.content for item in envelopes}
        prepared = []
        for ordinal, envelope in enumerate(envelopes):
            token_id = winners[ordinal] if winners else generate_id()
            if not replay and store is None:
                stored_ref = payload_store.store(envelope.content)
                if stored_ref != envelope.digest:
                    if verb == "coalesce_tokens":
                        raise AuditIntegrityError(
                            f"coalesce_tokens payload store violated its content-addressed contract: expected {envelope.digest}, got {stored_ref}"
                        )
                    raise AuditIntegrityError(f"{verb}: payload store returned an identity other than the required SHA-256 content address")
            uses: Uses = ()
            if store is not None:
                uses = references.prepare(
                    manifests[ordinal],
                    direct=(("token_data_ref", envelope.digest),),
                    content=supplied,
                    prefix=site_prefix(run_id=store.run_id, table="tokens", durable_key=token_id),
                    owner_table="tokens",
                    refused=partial(_refused_envelope, (verb, node_id, parent_key, ordinal), envelope.digest),
                )
            prepared.append(_PreparedChild(token_id, store, uses))
        return prepared

    def _prior_outputs(self, parent: TokenRef, refs: Sequence[str | None]) -> list[str]:
        """Do not try to adopt uncommitted bytes from a divergent replay request."""
        rows = self._ops.execute_fetchall(
            select(tokens_table.c.token_id, tokens_table.c.token_data_ref)
            .join_from(
                token_parents_table,
                tokens_table,
                and_(tokens_table.c.token_id == token_parents_table.c.token_id, tokens_table.c.run_id == token_parents_table.c.run_id),
            )
            .where(token_parents_table.c.parent_token_id == parent.token_id, token_parents_table.c.run_id == parent.run_id)
            .order_by(token_parents_table.c.ordinal)
            .limit(len(refs) + 1)
        )
        return [row.token_id for row in rows] if [row.token_data_ref for row in rows] == list(refs) else []

    def prepare_source_row(
        self,
        coordination_token: CoordinationToken,
        source_node_id: str,
        row_index: int,
        data: Mapping[str, object],
        *,
        source_read_ordinal: int,
        source_row_index: int | None,
        ingest_sequence: int | None,
        row_id: str | None,
        token_id: str | None,
        quarantined: bool,
        source_contract_json: str | None,
    ) -> PreparedSourceRow:
        """Resolve source bytes and any cold references before taking the leader fence."""
        if not isinstance(coordination_token, CoordinationToken):
            raise TypeError("prepare_source_row requires a CoordinationToken")
        run_id = coordination_token.run_id
        missing_identity_fields = []
        if source_row_index is None:
            missing_identity_fields.append("source_row_index")
        if ingest_sequence is None:
            missing_identity_fields.append("ingest_sequence")
        if missing_identity_fields:
            raise AuditIntegrityError(
                f"create_row requires explicit source-scoped identity for run_id={run_id!r} row_id={row_id!r} "
                f"source_node_id={source_node_id!r}; missing {', '.join(missing_identity_fields)}. "
                "Do not fabricate source_row_index or ingest_sequence from row_index."
            )
        assert source_row_index is not None
        assert ingest_sequence is not None
        # Saved refusals are found again by this ID. The engine never hands in another one.
        row_id = row_id or source_row_id(run_id, source_node_id, source_row_index)

        # Quarantined rows are Tier-3 external data that may contain non-canonical
        # values (NaN, Infinity). The coerce-and-record helper returns the canonical
        # hash or an explicit repr-based fallback per canonical.py docs. Non-quarantined
        # rows are trusted to be canonical — let stable_hash crash on any anomaly.
        if quarantined:
            data_hash = canonical_or_recorded_hash(data)
        else:
            data_hash = stable_hash(data)

        timestamp = now()
        store = self._run_store(run_id, leader=coordination_token)
        facts: Uses = ()
        dependencies = DependencyManifest()

        # Landscape owns payload persistence - serialize and store if configured
        final_payload_ref: str | None = None
        if self._payload_store is not None:
            # Both encodings use the same domain normalization as the semantic hash.
            if quarantined:
                payload_bytes = canonical_or_recorded_repr_payload(data).encode("utf-8")
            else:
                normalized = _normalize_frozen_and_reject_non_finite(normalize_for_canonical(data))
                payload_bytes = declared_json(normalized).encode("utf-8")
            if store is not None:
                dependencies = DependencyManifest() if quarantined else _row_dependencies(store, data, node_id=source_node_id)
                refused = partial(_refused_envelope, (source_node_id, source_row_index, ingest_sequence), data_hash)
                dependencies.require_row_reads()
                if store.source_run_id is not None or dependencies.rejections:
                    prepare_source_refusals(store._ledger, row_id, source_node_id, source_row_index, *refused(), store.source_run_id)
                final_payload_ref = sha256(payload_bytes).hexdigest()
                facts = RowReferences(store, row_id=row_id).prepare(
                    dependencies,
                    direct=(("source_data_ref", final_payload_ref),),
                    content={final_payload_ref: payload_bytes},
                    owner_table="rows",
                    prefix=site_prefix(run_id=run_id, table="rows", durable_key=row_id),
                    refused=refused,
                )
            else:
                final_payload_ref = self._payload_store.store(payload_bytes)

        row = Row(
            row_id=row_id,
            run_id=run_id,
            source_node_id=source_node_id,
            row_index=row_index,
            source_read_ordinal=source_read_ordinal,
            source_row_index=source_row_index,
            ingest_sequence=ingest_sequence,
            source_data_hash=data_hash,
            source_data_ref=final_payload_ref,
            source_contract_json=source_contract_json,
            created_at=timestamp,
        )
        return PreparedSourceRow(row, token_id or generate_id(), facts, dependencies, data_hash)

    @staticmethod
    def _row_insert_values(row: Row) -> dict[str, object]:
        assert row.source_row_index is not None
        assert row.ingest_sequence is not None
        return {
            "row_id": row.row_id,
            "run_id": row.run_id,
            "source_node_id": row.source_node_id,
            "row_index": row.row_index,
            "source_read_ordinal": row.source_read_ordinal,
            "source_row_index": row.source_row_index,
            "ingest_sequence": row.ingest_sequence,
            "source_data_hash": row.source_data_hash,
            "source_data_ref": row.source_data_ref,
            "source_contract_json": row.source_contract_json,
            "created_at": row.created_at,
        }

    def create_row_with_token(
        self,
        source_node_id: str,
        row_index: int,
        data: Mapping[str, object],
        *,
        source_read_ordinal: int,
        source_row_index: int | None = None,
        ingest_sequence: int | None = None,
        row_id: str | None = None,
        token_id: str | None = None,
        quarantined: bool = False,
        source_contract_json: str | None = None,
        coordination_token: CoordinationToken,
    ) -> tuple[Row, Token]:
        """Create a source row and its initial token in one audit transaction.

        The leader epoch fence and both inserts share one transaction.
        """
        with leader_payload_preparation(self._db.engine, coordination_token=coordination_token, verb="create_row_with_token"):
            prepared = self.prepare_source_row(
                coordination_token,
                source_node_id,
                row_index,
                data,
                source_read_ordinal=source_read_ordinal,
                source_row_index=source_row_index,
                ingest_sequence=ingest_sequence,
                row_id=row_id,
                token_id=token_id,
                quarantined=quarantined,
                source_contract_json=source_contract_json,
            )
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="create_row_with_token",
        ) as conn:
            return self.insert_row_with_token_on(conn, coordination_token=coordination_token, prepared=prepared)

    def insert_row_with_token_on(
        self,
        conn: Connection,
        *,
        coordination_token: CoordinationToken,
        prepared: PreparedSourceRow,
    ) -> tuple[Row, Token]:
        """Connection-accepting rows+tokens insert: composes into the caller's transaction.

        Extracted from :meth:`create_row_with_token` so the fenced leader
        ingest (``TokenSchedulerRepository.ingest_row_with_initial_claim``,
        ADR-030 §C.4 row 9) can compose the rows insert, the tokens insert
        and the initial enqueue on ONE connection.
        """
        if not isinstance(coordination_token, CoordinationToken):
            raise TypeError("insert_row_with_token_on requires a CoordinationToken")
        require_leader_fence_on(
            conn, token=coordination_token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="insert_row_with_token_on"
        )
        run_id = coordination_token.run_id
        if type(prepared) is not PreparedSourceRow:
            raise TypeError("insert_row_with_token_on requires a PreparedSourceRow")
        row = prepared.row
        if row.run_id != run_id:
            raise AuditIntegrityError("Prepared source row belongs to a different run")
        store = self._payload_store
        if isinstance(store, RunPayloadStore):
            if (
                store.authority.token != coordination_token
                or store.db.engine is not conn.engine
                or row.source_data_ref is None
                or prepared.source_hash != row.source_data_hash
            ):
                raise AuditIntegrityError("Prepared source payload does not match the row")
            prefix = site_prefix(run_id=run_id, table="rows", durable_key=row.row_id)
            settled_on(
                conn,
                store,
                row_id=row.row_id,
                prefix=prefix,
                direct=(("source_data_ref", row.source_data_ref),),
                manifest=prepared.manifest,
                recorded=prepared.uses,
            )
        else:
            mode = conn.execute(select(runs_table.c.payload_mode).where(runs_table.c.run_id == run_id)).scalar_one()
            if prepared.uses or mode == PayloadRunMode.RUNNABLE:
                raise AuditIntegrityError("A prepared source publication requires a bound payload store")
        token = Token(
            token_id=prepared.token_id,
            row_id=row.row_id,
            run_id=run_id,
            created_at=row.created_at,
        )

        result = conn.execute(rows_table.insert().values(**self._row_insert_values(row)))
        if result.rowcount == 0:
            raise AuditIntegrityError(f"create_row_with_token: row INSERT affected zero rows (row_id={row.row_id})")
        result = conn.execute(
            tokens_table.insert().values(
                token_id=token.token_id,
                row_id=token.row_id,
                run_id=token.run_id,
                join_group_id=token.join_group_id,
                created_at=token.created_at,
            )
        )
        if result.rowcount == 0:
            raise AuditIntegrityError(f"create_row_with_token: token INSERT affected zero rows (token_id={token.token_id})")
        if isinstance(store, RunPayloadStore):
            source = rows_table.c
            if (
                conn.scalar(
                    select(source.row_id).where(
                        source.run_id == run_id,
                        source.row_id == row.row_id,
                        source.source_node_id == row.source_node_id,
                        source.source_read_ordinal == row.source_read_ordinal,
                        source.source_data_ref == row.source_data_ref,
                        source.source_data_hash == prepared.source_hash,
                    )
                )
                is None
            ):
                raise AuditIntegrityError("Stored source differs from its prepared identity")
            settle_on(conn, store, {prefix: prepared.uses}, prior=False, abort_owner=True)
        # Root tokens have an empty lineage_path — no frames rows needed
        # (_insert_lineage_frames no-ops on an empty frame sequence).

        return row, token

    def create_token(
        self,
        row_id: str,
        *,
        coordination_token: CoordinationToken,
        token_id: str | None = None,
        lineage_path: tuple[LineageFrame, ...] = (),
        join_group_id: str | None = None,
    ) -> Token:
        """Create a token (row instance in DAG path).

        lineage_path frames are written to token_lineage_frames in the SAME
        transaction as the token INSERT (the sole lineage write path).
        join_group_id is the merge-event column and is set only by coalesce
        writers (kept column, anchors the coalesce_effects composite FK).

        Args:
            row_id: Source row this token represents
            token_id: Optional token ID (generated if not provided)
            lineage_path: Typed lineage-frame stack (crafted-token seam for
                tests and recovery tooling — production forks/expands write
                frames via their own transactions: fork_token / expand_token /
                coalesce_tokens).
            join_group_id: Optional join group (links merged tokens)

        Returns:
            Token model

        Raises:
            AuditIntegrityError: If row_id does not exist (Tier 1 corruption)
        """
        token_id = token_id or generate_id()
        timestamp = now()
        run_id = coordination_token.run_id
        if self._ownership.resolve_run_id_for_row(row_id) != run_id:
            raise AuditIntegrityError("create_token: row does not belong to the authority's run")

        if join_group_id is not None and not join_group_id.strip():
            raise AuditIntegrityError(f"create_token: join_group_id must be None or non-empty, got {join_group_id!r}")

        token = Token(
            token_id=token_id,
            row_id=row_id,
            join_group_id=join_group_id,
            lineage_path=lineage_path,
            created_at=timestamp,
            run_id=coordination_token.run_id,
        )
        with fenced_leader_transaction(
            self._db.engine, token=coordination_token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="create_token"
        ) as conn:
            result = conn.execute(
                tokens_table.insert().values(
                    token_id=token.token_id,
                    row_id=token.row_id,
                    run_id=coordination_token.run_id,
                    join_group_id=token.join_group_id,
                    created_at=token.created_at,
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(f"create_token: token INSERT affected zero rows (token_id={token.token_id})")
            self._insert_lineage_frames(conn, token_id=token.token_id, run_id=coordination_token.run_id, frames=lineage_path)
        return token

    def fork_token(
        self,
        parent_ref: TokenRef,
        row_id: str,
        branches: list[str],
        *,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        node_id: str | None = None,
        row_data: PipelineRow | None = None,
        step_in_pipeline: int | None = None,
        parent_lineage_path: tuple[LineageFrame, ...] | None = None,
    ) -> tuple[list[Token], str]:
        """Fork a token to multiple branches.

        ATOMIC: Creates children AND records parent FORKED outcome in single transaction.

        Validates that parent token belongs to the specified row_id and run_id
        before any writes. Cross-run/cross-row contamination crashes immediately
        per Tier 1 trust model.

        Args:
            parent_ref: TokenRef bundling parent token_id and run_id
            row_id: Row ID (same for all children)
            branches: List of branch names (must have at least one)
            step_in_pipeline: Step in the DAG where the fork occurs
            parent_lineage_path: The caller's (TokenManager's) in-memory
                current path for the parent, post-any-pop (decision D8). When
                supplied, cross-checked against the durable mint frames via
                ``_assert_parent_lineage`` and used — not the mint frames — to
                stack the child frame (ruling 27: a row_union-released parent's
                current path is its mint frames minus the popped FORK frame).
                ``None`` (direct/low-level callers) falls back to the durable
                mint frames with no cross-check.

        Returns:
            Tuple of (child Token models, fork_group_id)

        Raises:
            ValueError: If branches is empty (defense-in-depth for audit integrity)
            AuditIntegrityError: If parent token does not belong to specified run/row
        """
        # Defense-in-depth: validate even though RoutingAction.fork_to_paths()
        # already validates. Per docs/release/guarantees.md §1.2 No Silent
        # Drops, every row that enters the system has a recorded outcome —
        # empty forks would cause tokens to disappear without audit trail.
        if not branches:
            raise ValueError("fork_token requires at least one branch")

        # Validate parent token ownership before any writes (Tier 1 invariant)
        self._ownership.validate_token_run_ownership(parent_ref)
        self._ownership.validate_token_row_ownership(parent_ref.token_id, row_id)

        if self._outcomes is None:
            raise RuntimeError("fork_token requires the token-outcome repository capability")

        if parent_ref.run_id != member_token.run_id or parent_ref.token_id != work_item.token_id:
            raise AuditIntegrityError("fork_token: parent does not belong to the claimed work item")
        store = self._run_store(member_token.run_id)
        winners = self._prior_outputs(parent_ref, [None] * len(branches)) if store is not None else []
        prepared: list[_PreparedChild] = []
        manifests = []
        if store is not None:
            from elspeth.core.payload_ledger.member import for_claim

            if node_id is None or not isinstance(row_data, PipelineRow):
                raise AuditIntegrityError("A RUNNABLE fork requires the current node and row")
            store = for_claim(store, member_token=member_token, work_item=work_item)
            for branch in branches:
                manifest = _row_dependencies(store, row_data, node_id=node_id, route_label=branch)
                refused = partial(_refused_branch, node_id, parent_ref.token_id, branch, row_data)
                manifest.require_row_reads()
                manifests.append((manifest, refused))
            references = RowReferences(store, row_id=row_id, settled=bool(winners))
            references.load(manifest for manifest, _ in manifests)
        for ordinal in range(len(branches)):
            token_id = winners[ordinal] if winners else generate_id()
            uses: Uses = ()
            if store is not None:
                manifest, refused = manifests[ordinal]
                uses = references.prepare(
                    manifest,
                    owner_table="tokens",
                    prefix=site_prefix(run_id=store.run_id, table="tokens", durable_key=token_id),
                    refused=refused,
                )
            prepared.append(_PreparedChild(token_id, store, uses))
        with fenced_item_transaction(self._db.engine, member_token=member_token, work_item=work_item, verb="fork_token") as conn:
            self._outcomes.lock_token_outcome_dependencies((parent_ref,), conn=conn)
            existing_terminal = (
                conn.execute(
                    select(
                        token_outcomes_table.c.outcome,
                        token_outcomes_table.c.path,
                    )
                    .where(token_outcomes_table.c.token_id == parent_ref.token_id)
                    .where(token_outcomes_table.c.run_id == parent_ref.run_id)
                    .where(token_outcomes_table.c.completed == 1)
                )
                .mappings()
                .one_or_none()
            )
            if existing_terminal is not None:
                prior_children, prior_group = self._reconcile_fork_replay(
                    conn,
                    parent_ref=parent_ref,
                    row_id=row_id,
                    branches=branches,
                    step_in_pipeline=step_in_pipeline,
                    outcome=existing_terminal,
                )
                _settle_children_on(conn, prepared, winners=[child.token_id for child in prior_children])
                return prior_children, prior_group

            if winners:
                raise AuditIntegrityError("Committed fork disappeared before the fence")
            fork_group_id = generate_id()
            if parent_lineage_path is None:
                parent_frames = self._load_lineage_frames(conn, token_id=parent_ref.token_id, run_id=member_token.run_id)
            else:
                self._assert_parent_lineage(conn, parent_ref=parent_ref, supplied=parent_lineage_path)
                parent_frames = parent_lineage_path
            children = []
            # 1. Create child tokens
            for branch_name, proposed in zip(branches, prepared, strict=True):
                child_id = proposed.token_id
                child_path = (*parent_frames, LineageFrame(kind=FrameKind.FORK, group_id=fork_group_id, member_key=branch_name))
                children.append(
                    Token(
                        token_id=child_id,
                        row_id=row_id,
                        lineage_path=child_path,
                        step_in_pipeline=step_in_pipeline,
                        created_at=now(),
                        run_id=member_token.run_id,
                    )
                )
            self._insert_child_tokens_on(
                conn, run_id=member_token.run_id, children=children, parent_token_id=parent_ref.token_id, verb="fork_token"
            )
            _settle_children_on(conn, prepared)

            # Mint the durable group record for the fork opener (spec §4.3
            # canon: group_records mints for BOTH FORK and EXPAND openers).
            result = conn.execute(
                group_records_table.insert().values(
                    run_id=member_token.run_id,
                    group_id=fork_group_id,
                    kind=FrameKind.FORK.value,
                    opener_token_id=parent_ref.token_id,
                    member_count=len(branches),
                    created_at=now(),
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(f"fork_token: group_records INSERT affected zero rows (group_id={fork_group_id})")

            # 2. Record parent FORKED outcome in SAME transaction (atomic)
            outcome_id = f"out_{generate_id()[:12]}"
            result = conn.execute(
                token_outcomes_table.insert().values(
                    outcome_id=outcome_id,
                    run_id=member_token.run_id,
                    token_id=parent_ref.token_id,
                    outcome=TerminalOutcome.TRANSIENT.value,
                    path=TerminalPath.FORK_PARENT.value,
                    completed=1,
                    recorded_at=now(),
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(
                    f"fork_token: FORKED outcome INSERT affected zero rows (parent={parent_ref.token_id}, outcome_id={outcome_id})"
                )

        return children, fork_group_id

    def _reconcile_fork_replay(
        self,
        conn: Connection,
        *,
        parent_ref: TokenRef,
        row_id: str,
        branches: Sequence[str],
        step_in_pipeline: int | None,
        outcome: RowMapping,
    ) -> tuple[list[Token], str]:
        """Return a previously committed exact fork or refuse divergent replay.

        The recorded roster is DERIVED from the children's persisted FORK
        frames (written atomically with the FORKED outcome — decision D2
        retired expected_branches_json): child i's innermost frame must be
        (FORK, fork_group_id, branches[i]) appended to the parent's own path.
        """
        children = self._load_children_for_parent(conn, parent_ref=parent_ref)
        parent_path = self.load_lineage_paths(parent_ref.run_id, [parent_ref.token_id], conn=conn)[parent_ref.token_id]
        child_paths = self.load_lineage_paths(parent_ref.run_id, [child.token_id for child, _ordinal in children], conn=conn)
        fork_group_ids = {
            child_paths[child.token_id][-1].group_id
            for child, _ordinal in children
            if child_paths[child.token_id] and child_paths[child.token_id][-1].kind is FrameKind.FORK
        }
        fork_group_id = next(iter(fork_group_ids)) if len(fork_group_ids) == 1 else None
        exact = (
            outcome["outcome"] == TerminalOutcome.TRANSIENT.value
            and outcome["path"] == TerminalPath.FORK_PARENT.value
            and fork_group_id is not None
            and len(children) == len(branches)
            and all(
                child.row_id == row_id
                and child.run_id == parent_ref.run_id
                and child.join_group_id is None
                and child.token_data_ref is None
                and child.step_in_pipeline == step_in_pipeline
                and ordinal == expected_ordinal
                and child_paths[child.token_id]
                == _expected_child_frames(parent_path, kind=FrameKind.FORK, group_id=fork_group_id, member_key=branch)
                for expected_ordinal, ((child, ordinal), branch) in enumerate(zip(children, branches, strict=True))
            )
        )
        if not exact:
            raise AuditIntegrityError(
                f"fork_token: divergent fork replay for parent token {parent_ref.token_id!r}; "
                "the requested branches or persisted lineage frames do not match the committed fork"
            )
        if fork_group_id is None:
            # Unreachable: `exact` already required `fork_group_id is not None` above.
            # Narrowing guard only — mypy cannot follow that through `exact`.
            raise AuditIntegrityError(f"fork_token: exact replay for parent token {parent_ref.token_id!r} lost its fork_group_id")
        return [child for child, _ordinal in children], fork_group_id

    def read_committed_expansion(
        self, parent_ref: TokenRef, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem
    ) -> tuple[list[PipelineRow], int]:
        """The rows a lost claim's expansion committed, in order, and the step that expanded.

        The claim passes them back to ``expand_token``, which checks them
        against the committed children, so the transform is not called again.
        """
        if parent_ref.run_id != member_token.run_id or parent_ref.token_id != work_item.token_id:
            raise AuditIntegrityError("read_committed_expansion: parent does not belong to the claimed work item")
        if self._payload_store is None:
            raise AuditIntegrityError("read_committed_expansion requires a payload store")
        with self._db.read_only_connection() as conn:
            loaded = self._load_children_for_parent(conn, parent_ref=parent_ref)
            if any(ordinal != index or child.row_id != work_item.row_id for index, (child, ordinal) in enumerate(loaded)):
                raise AuditIntegrityError("Expansion has divergent child order or source row")
            children = [child for child, _ in loaded]
            parent_path = self._load_lineage_frames(conn, run_id=parent_ref.run_id, token_id=parent_ref.token_id)
            groups = {child.lineage_path[-1].group_id for child in children if child.lineage_path}
            if len(groups) != 1:
                raise AuditIntegrityError("Expansion lacks a single child lineage group")
            group_id = groups.pop()
            if any(
                child.join_group_id is not None
                or child.lineage_path
                != _expected_child_frames(parent_path, kind=FrameKind.EXPAND, group_id=group_id, member_key=child.token_id)
                for child in children
            ):
                raise AuditIntegrityError("Expansion child has divergent lineage")
        steps = {child.step_in_pipeline for child in children}
        step = steps.pop() if len(steps) == 1 else None
        if step is None:
            raise AuditIntegrityError(f"Expansion of token {parent_ref.token_id!r} does not name one step for its children")
        store = self._run_store(parent_ref.run_id)
        reader: PayloadStore = self._payload_store
        if store is not None:
            from elspeth.core.payload_ledger.member import for_claim

            reader = store = for_claim(store, member_token=member_token, work_item=work_item)
        direct = {}
        for child in children:
            if child.token_data_ref is None:
                raise AuditIntegrityError(f"Expanded token {child.token_id!r} has no payload reference")
            prefix = site_prefix(run_id=parent_ref.run_id, table="tokens", durable_key=child.token_id)
            direct[prefix] = (child.token_id, child.token_data_ref)
        if len(direct) != len(children):
            raise AuditIntegrityError("Repeated expansion child")
        if store is not None:
            if store.dependencies is None:
                raise AuditIntegrityError("Expansion recovery requires a payload dependency plan")
            producer = store.dependencies.producer_at(step)
            with self._db.read_only_connection() as conn:
                store.require_read_authority_on(conn)
                recorded = sites_on(conn, namespace=store.binding.namespace, run_id=store.run_id, prefixes=direct.keys())
            for prefix, (_, ref) in direct.items():
                required = site_uses(
                    namespace=store.binding.namespace,
                    run_id=store.run_id,
                    prefix=prefix,
                    direct=(("token_data_ref", ref),),
                    manifest=DependencyManifest(),
                )
                if not recorded.issuperset(required):
                    raise AuditIntegrityError("Missing or changed expansion child payload site")
        rows = []
        declarations = {}
        for prefix, (token_id, ref) in direct.items():
            try:
                content = reader.retrieve(ref)
            except PayloadNotFoundError as exc:
                raise AuditIntegrityError(f"Payload {ref!r} of expanded token {token_id!r} is unavailable") from exc
            row = _TokenEnvelope.decode(content, digest=ref, token_id=token_id).row
            if store is not None:
                manifest = _row_dependencies(store, row, node_id=producer)
                declarations[prefix] = (work_item.row_id, (("token_data_ref", ref),), manifest)
            rows.append(row)
        if store is not None:
            with self._db.read_only_connection() as conn:
                accepted = settled_page_on(conn, store, declarations, recorded=tuple(recorded))
            store.verify({digest for manifest in accepted.values() for digest in manifest.digests})
        return rows, step

    def _load_children_for_parent(self, conn: Connection, *, parent_ref: TokenRef) -> list[tuple[Token, int]]:
        rows = (
            conn.execute(
                select(
                    tokens_table.c.token_id,
                    tokens_table.c.row_id,
                    tokens_table.c.run_id,
                    tokens_table.c.join_group_id,
                    tokens_table.c.step_in_pipeline,
                    tokens_table.c.token_data_ref,
                    tokens_table.c.created_at,
                    token_parents_table.c.ordinal,
                )
                .select_from(
                    token_parents_table.join(
                        tokens_table,
                        and_(
                            tokens_table.c.token_id == token_parents_table.c.token_id,
                            tokens_table.c.run_id == token_parents_table.c.run_id,
                        ),
                    )
                )
                .where(token_parents_table.c.parent_token_id == parent_ref.token_id)
                .where(token_parents_table.c.run_id == parent_ref.run_id)
                .order_by(token_parents_table.c.ordinal)
            )
            .mappings()
            .all()
        )
        lineage_paths = self.load_lineage_paths(parent_ref.run_id, [str(row["token_id"]) for row in rows], conn=conn)
        return [
            (
                Token(
                    token_id=str(row["token_id"]),
                    row_id=str(row["row_id"]),
                    run_id=str(row["run_id"]),
                    join_group_id=row["join_group_id"],
                    lineage_path=lineage_paths[str(row["token_id"])],
                    step_in_pipeline=row["step_in_pipeline"],
                    token_data_ref=row["token_data_ref"],
                    created_at=row["created_at"],
                ),
                int(row["ordinal"]),
            )
            for row in rows
        ]

    def coalesce_tokens(
        self,
        parent_refs: list[TokenRef],
        row_id: str,
        merged_payload: Mapping[str, object],
        *,
        coordination_token: CoordinationToken,
        coalesce_node_id: str,
        parent_state_ids: Sequence[str] | None = None,
        merged_contract: SchemaContract,
        step_in_pipeline: int,
        parent_lineage_paths: Mapping[str, tuple[LineageFrame, ...]] | None = None,
    ) -> Token:
        """Coalesce multiple tokens into one (join operation).

        ``parent_lineage_paths`` (decision D8, keyed by token_id): the
        caller's (TokenManager's) in-memory current path per parent,
        post-any-pop. When supplied, each parent is cross-checked against its
        durable mint frames via ``_assert_parent_lineage`` and the supplied
        path is popped — not the mint frames (ruling 27). ``None`` falls back
        to the durable mint frames with no cross-check.

        Creates a new token representing the merged result.
        Records all parent relationships.
        Persists a {data, contract} envelope to the payload store so the merged token
        is reconstructable on resume without re-executing the merge strategy and without
        any nodes-table lookup: the envelope is self-contained. (``nodes.output_contract_json``
        is populated for transform nodes too — it is the node's declared output contract,
        ADR-050 — but a token's own contract is the per-row truth resume restores.)

        Validates that all parent tokens belong to the specified row_id and
        that they all share the same run_id. Cross-run/cross-row contamination
        crashes immediately per Tier 1 trust model.

        Args:
            parent_refs: TokenRefs for tokens being merged (bundled token_id + run_id)
            row_id: Row ID for the merged token
            merged_payload: The merged row data dict to persist (Tier-1 audit write).
            merged_contract: The SchemaContract under which the merged token was produced.
                Serialised into the envelope via to_checkpoint_format() so recovery can
                restore a faithful PipelineRow without any nodes-table lookup.
                Uses checkpoint_dumps (type-faithful: preserves datetime via type-tagged
                envelopes) — NOT canonical_json, which would stringify datetime.
            step_in_pipeline: Step in the DAG where the coalesce occurs
            coalesce_node_id: Node that merges the parents.

        Returns:
            Merged Token model

        Raises:
            AuditIntegrityError: If parent tokens do not belong to specified row,
                if parent tokens span multiple runs, or if no payload store is configured
        """
        require_int(step_in_pipeline, "step_in_pipeline", min_value=0)
        if not isinstance(coalesce_node_id, str) or not coalesce_node_id:
            raise AuditIntegrityError("coalesce_tokens requires a non-empty coalesce_node_id")
        if self._payload_store is None:
            raise AuditIntegrityError(
                "coalesce_tokens requires a configured payload store — the merged token's "
                "payload must be persisted for resume correctness. "
                "Pass payload_store= to DataFlowRepository or RecorderFactory."
            )
        if not parent_refs:
            raise AuditIntegrityError(
                "coalesce_tokens requires at least one parent token — a coalesce with zero parents creates an unexplainable audit state"
            )
        ordered_parent_ids = tuple(ref.token_id for ref in parent_refs)
        duplicate_parent_ids = sorted(token_id for token_id, count in Counter(ordered_parent_ids).items() if count > 1)
        if duplicate_parent_ids:
            raise AuditIntegrityError(
                "coalesce_tokens received duplicate parent tokens; normalized effect membership requires distinct parents: "
                f"{duplicate_parent_ids!r}"
            )
        normalized_state_ids = None if parent_state_ids is None else tuple(parent_state_ids)
        if normalized_state_ids is not None:
            if len(normalized_state_ids) != len(parent_refs):
                raise AuditIntegrityError("coalesce_tokens parent_state_ids must align one-for-one with parent_refs")
            if any(not state_id for state_id in normalized_state_ids) or len(set(normalized_state_ids)) != len(normalized_state_ids):
                raise AuditIntegrityError("coalesce_tokens parent_state_ids must be distinct non-empty identities")

        # Validate all parent tokens belong to the same row and run (Tier 1 invariant)
        run_id: str | None = None
        for ref in parent_refs:
            self._ownership.validate_token_row_ownership(ref.token_id, row_id)
            self._ownership.validate_token_run_ownership(ref)
            if run_id is None:
                run_id = ref.run_id
            elif ref.run_id != run_id:
                raise AuditIntegrityError(
                    f"Cross-run contamination prevented in coalesce: parent token {ref.token_id!r} "
                    f"belongs to run {ref.run_id!r}, but other parents belong to run {run_id!r}. "
                    f"All parent tokens in a coalesce must belong to the same run."
                )

        # Derive run_id from row if no parents (edge case: shouldn't happen in practice)
        if run_id is None:
            run_id = self._ownership.resolve_run_id_for_row(row_id)

        # Prepare the self-contained {data, contract} envelope and its identity
        # before the DB write. Only a new effect stores the bytes: a committed
        # receipt must be validated without rewriting payload evidence on retry.
        # The envelope carries both the row data and its SchemaContract so recovery can
        # reconstruct a faithful PipelineRow without any nodes-table lookup: the token's
        # own contract is the per-row truth, whatever the node's recorded output contract
        # (populated for transform nodes as well — ADR-050) says.
        # checkpoint_dumps is type-faithful (datetime survives as datetime, not a
        # string) — canonical_json would stringify datetime and destroy Tier-1 fidelity.
        # Crash on store failure: a merged token with no persisted payload is
        # unreconstructable on resume (Tier-1 audit invariant).
        envelope = _TokenEnvelope.encode(merged_payload, merged_contract)
        expected_token_data_ref = envelope.digest
        canonical_parent_ids = tuple(sorted(ordered_parent_ids))
        parent_set_hash = stable_hash(canonical_parent_ids)
        effect_hash = stable_hash(
            {
                "ordered_parent_ids": ordered_parent_ids,
                "step_in_pipeline": step_in_pipeline,
                "token_data_ref": expected_token_data_ref,
            }
        )
        scope = (
            coalesce_effects_table.c.run_id == run_id,
            coalesce_effects_table.c.coalesce_node_id == coalesce_node_id,
            coalesce_effects_table.c.row_id == row_id,
            coalesce_effects_table.c.parent_set_hash == parent_set_hash,
        )

        if run_id != coordination_token.run_id:
            raise AuditIntegrityError("coalesce_tokens: parents do not belong to the authority's run")
        store = self._run_store(run_id, leader=coordination_token)
        effect_query = select(coalesce_effects_table).where(*scope)
        prior = self._ops.execute_fetchone(effect_query)
        proposed = None
        effect_id = generate_id()
        if prior is None or prior.expected_token_data_ref == expected_token_data_ref:
            with leader_payload_preparation(self._db.engine, coordination_token=coordination_token, verb="coalesce_tokens"):
                (proposed,) = self._prepare_outputs(
                    store,
                    row_id=row_id,
                    parent_key=parent_set_hash,
                    node_id=coalesce_node_id,
                    verb="coalesce_tokens",
                    envelopes=(envelope,),
                    replay=prior is not None,
                    winners=() if prior is None else (prior.result_token_id,),
                )
        with fenced_leader_transaction(
            self._db.engine, token=coordination_token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="coalesce_tokens"
        ) as conn:
            # Global PostgreSQL order: parent tokens, parent node states, then
            # the effect scope row. Every writer for the same parent set must
            # overlap on these token locks, so the loser re-reads the winner's
            # committed effect below. A natural-key IntegrityError here is not
            # an idempotency signal; it indicates a violated lock invariant or
            # an unrelated structural constraint and must surface unchanged.
            self._lock_coalesce_dependencies(
                conn,
                parent_refs=parent_refs,
                parent_state_ids=normalized_state_ids,
                coalesce_node_id=coalesce_node_id,
            )
            existing = conn.execute(effect_query.with_for_update()).mappings().one_or_none()
            if existing is not None:
                committed = self._validate_and_load_coalesce_effect(
                    conn,
                    existing,
                    ordered_parent_ids=ordered_parent_ids,
                    parent_state_ids=normalized_state_ids,
                    step_in_pipeline=step_in_pipeline,
                    effect_hash=effect_hash,
                    expected_token_data_ref=expected_token_data_ref,
                )
                if proposed is None:
                    raise AuditIntegrityError("coalesce_tokens: committed output changed before the fence")
                _settle_children_on(conn, (proposed,), winners=(committed.token_id,))
                return committed
            if prior is not None or proposed is None:
                raise AuditIntegrityError("coalesce_tokens: committed effect disappeared before the fence")

            if parent_lineage_paths is None:
                parent_paths = [
                    self._load_lineage_frames(conn, token_id=ref.token_id, run_id=coordination_token.run_id) for ref in parent_refs
                ]
            else:
                for ref in parent_refs:
                    self._assert_parent_lineage(conn, parent_ref=ref, supplied=parent_lineage_paths[ref.token_id])
                parent_paths = [parent_lineage_paths[ref.token_id] for ref in parent_refs]
            # Anchor (META-38 amendment 1 B): the first parent's OWN frame via
            # the guarded walk, reading the written fact in THIS transaction.
            own = innermost_own_frame(
                parent_paths[0], is_release_group=lambda gid: is_release_group(conn, run_id=coordination_token.run_id, group_id=gid)
            )
            if own is None or own[1].kind is not FrameKind.FORK:
                raise AuditIntegrityError(
                    f"coalesce_tokens: parent token {parent_refs[0].token_id!r} has no innermost FORK lineage frame "
                    f"to close (searched below collector release-group frames; frames={parent_paths[0]!r}); a closer "
                    "closes exactly its own frame (spec rulings 24/28)"
                )
            shared_group_id = own[1].group_id
            remaining_paths: set[tuple[LineageFrame, ...]] = set()
            for ref, path in zip(parent_refs, parent_paths, strict=True):
                try:
                    # META-38 guarded truncation, PER PARENT before the
                    # equality check: only collector release-group frames
                    # (the written closes_group_id fact, read in THIS
                    # transaction) may sit above the FORK frame.
                    remaining_paths.add(
                        truncate_at_closer_frame(
                            path,
                            kind=FrameKind.FORK,
                            group_id=shared_group_id,
                            is_release_group=lambda gid: is_release_group(conn, run_id=coordination_token.run_id, group_id=gid),
                        )
                    )
                except OrchestrationInvariantError as exc:
                    # truncate_at_closer_frame refuses empty paths, a missing
                    # FORK frame, cross-group parents and a non-release frame
                    # above the closer's frame in one place; this layer
                    # re-raises as the Tier-1 audit error it owes.
                    raise AuditIntegrityError(
                        f"coalesce_tokens: durable strict pop refused for parent token {ref.token_id!r}: {exc}"
                    ) from exc
            if len(remaining_paths) != 1:
                raise AuditIntegrityError(
                    "coalesce_tokens: parents do not share their remaining lineage path after the pop; "
                    f"distinct remaining paths={len(remaining_paths)}"
                )
            merged_frames = remaining_paths.pop()

            join_group_id = generate_id()
            token_id = proposed.token_id
            token_data_ref = expected_token_data_ref
            timestamp = now()
            result = conn.execute(
                tokens_table.insert().values(
                    token_id=token_id,
                    row_id=row_id,
                    run_id=coordination_token.run_id,
                    join_group_id=join_group_id,
                    step_in_pipeline=step_in_pipeline,
                    created_at=timestamp,
                    token_data_ref=token_data_ref,
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(f"coalesce_tokens: merged token INSERT affected zero rows (token_id={token_id})")
            self._insert_lineage_frames(conn, token_id=token_id, run_id=coordination_token.run_id, frames=merged_frames)

            # Record the whole ordered parent roster on the same connection.
            result = conn.execute(
                token_parents_table.insert()
                .values(run_id=coordination_token.run_id, token_id=token_id)
                .returning(token_parents_table.c.parent_token_id),
                [{"parent_token_id": ref.token_id, "ordinal": ordinal} for ordinal, ref in enumerate(parent_refs)],
            )
            if len(result.fetchall()) != len(parent_refs):
                raise AuditIntegrityError(
                    f"coalesce_tokens: token_parent INSERT affected zero rows or an incomplete batch (child={token_id})"
                )

            result = conn.execute(
                coalesce_effects_table.insert().values(
                    effect_id=effect_id,
                    run_id=coordination_token.run_id,
                    coalesce_node_id=coalesce_node_id,
                    row_id=row_id,
                    # elspeth-8655045f98: the closing FORK group, captured
                    # pre-pop above (shared_group_id) — NOT re-derived from
                    # merged_frames, which no longer carries this frame once
                    # the closer pops it (that re-derivation is the known
                    # trap: it silently returns the enclosing group or None).
                    group_id=shared_group_id,
                    parent_set_hash=parent_set_hash,
                    effect_hash=effect_hash,
                    expected_token_data_ref=expected_token_data_ref,
                    step_in_pipeline=step_in_pipeline,
                    status="materialized",
                    result_token_id=token_id,
                    result_join_group_id=join_group_id,
                    created_at=timestamp,
                    completed_at=None,
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(f"coalesce_tokens: effect INSERT affected zero rows (effect_id={effect_id})")
            result = conn.execute(
                coalesce_effect_members_table.insert()
                .values(effect_id=effect_id, run_id=coordination_token.run_id)
                .returning(coalesce_effect_members_table.c.parent_token_id),
                [
                    {
                        "ordinal": ordinal,
                        "parent_token_id": ref.token_id,
                        "parent_state_id": None if normalized_state_ids is None else normalized_state_ids[ordinal],
                    }
                    for ordinal, ref in enumerate(parent_refs)
                ],
            )
            if len(result.fetchall()) != len(parent_refs):
                raise AuditIntegrityError(
                    f"coalesce_tokens: normalized effect member INSERT affected zero rows or an incomplete batch (effect_id={effect_id})"
                )
            _settle_children_on(conn, (proposed,))

            return Token(
                token_id=token_id,
                row_id=row_id,
                join_group_id=join_group_id,
                lineage_path=merged_frames,
                step_in_pipeline=step_in_pipeline,
                created_at=timestamp,
                run_id=coordination_token.run_id,
                token_data_ref=token_data_ref,
            )

    def finalize_coalesce_effect(
        self,
        *,
        coordination_token: CoordinationToken,
        merged: Token,
        parent_completions: Sequence[CoalesceParentCompletion],
    ) -> None:
        """Atomically terminalize every parent and CAS the materialized effect."""
        if self._outcomes is None or self._node_states is None:
            raise RuntimeError("coalesce finalization is unavailable on this repository capability")
        if merged.join_group_id is None:
            raise AuditIntegrityError("coalesce finalization requires a merged token with join_group_id")
        completions = tuple(parent_completions)
        if not completions:
            raise AuditIntegrityError("coalesce finalization requires at least one parent completion")
        refs = tuple(item.parent_ref for item in completions)
        state_ids = tuple(item.state_id for item in completions)
        if len({ref.token_id for ref in refs}) != len(refs) or len(set(state_ids)) != len(state_ids):
            raise AuditIntegrityError("coalesce finalization requires distinct parent token and state identities")

        if merged.run_id != coordination_token.run_id:
            raise AuditIntegrityError("finalize_coalesce_effect: merged token does not belong to the authority's run")
        try:
            with fenced_leader_transaction(
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="finalize_coalesce_effect",
            ) as conn:
                self._lock_coalesce_dependencies(
                    conn,
                    parent_refs=refs,
                    parent_state_ids=state_ids,
                    coalesce_node_id=None,
                )
                effect = (
                    conn.execute(
                        select(coalesce_effects_table)
                        .where(coalesce_effects_table.c.result_token_id == merged.token_id)
                        .where(coalesce_effects_table.c.run_id == merged.run_id)
                        .where(coalesce_effects_table.c.result_join_group_id == merged.join_group_id)
                        .with_for_update()
                    )
                    .mappings()
                    .one_or_none()
                )
                if effect is None:
                    raise AuditIntegrityError("coalesce finalization could not find the materialized effect receipt")
                members = self._load_coalesce_members(conn, str(effect["effect_id"]))
                observed = tuple((str(member["parent_token_id"]), member["parent_state_id"]) for member in members)
                expected = tuple((item.parent_ref.token_id, item.state_id) for item in completions)
                if tuple(token_id for token_id, _state_id in observed) != tuple(token_id for token_id, _state_id in expected):
                    raise AuditIntegrityError("coalesce finalization parent/state membership has a divergent ordered parent sequence")
                missing_states: list[dict[str, object]] = []
                for member, (_token_id, expected_state_id) in zip(members, expected, strict=True):
                    observed_state_id = member["parent_state_id"]
                    if observed_state_id is None:
                        missing_states.append({"expected_ordinal": member["ordinal"], "new_state_id": expected_state_id})
                    elif str(observed_state_id) != expected_state_id:
                        raise AuditIntegrityError("coalesce finalization parent/state membership is divergent")
                if missing_states:
                    result = conn.execute(
                        coalesce_effect_members_table.update()
                        .where(coalesce_effect_members_table.c.effect_id == effect["effect_id"])
                        .where(coalesce_effect_members_table.c.run_id == coordination_token.run_id)
                        .where(coalesce_effect_members_table.c.ordinal == bindparam("expected_ordinal"))
                        .where(coalesce_effect_members_table.c.parent_state_id.is_(None))
                        .values(parent_state_id=bindparam("new_state_id")),
                        missing_states,
                    )
                    if result.rowcount != len(missing_states):
                        raise AuditIntegrityError("coalesce finalization parent/state membership CAS lost")

                if effect["status"] == "completed":
                    self._verify_completed_coalesce_effect(
                        conn,
                        merged=merged,
                        parent_completions=completions,
                    )
                    return
                if effect["status"] != "materialized":
                    raise AuditIntegrityError(f"coalesce effect has unknown status {effect['status']!r}")

                self._node_states.complete_coalesce_node_states_on(
                    conn,
                    run_id=coordination_token.run_id,
                    merged_token_id=merged.token_id,
                    parent_completions=completions,
                )
                self._outcomes.record_parent_outcomes_on(
                    conn,
                    run_id=coordination_token.run_id,
                    dispositions=tuple(
                        AggregationParentDisposition(
                            parent_ref=item.parent_ref,
                            outcome=TerminalOutcome.SUCCESS,
                            path=TerminalPath.COALESCED,
                        )
                        for item in completions
                    ),
                )

                completed_at = now()
                result = conn.execute(
                    coalesce_effects_table.update()
                    .where(coalesce_effects_table.c.effect_id == effect["effect_id"])
                    .where(coalesce_effects_table.c.status == "materialized")
                    .where(coalesce_effects_table.c.completed_at.is_(None))
                    .values(status="completed", completed_at=completed_at)
                )
                if result.rowcount != 1:
                    raise AuditIntegrityError("coalesce effect completion CAS lost")
        except (AuditIntegrityError, RunLeadershipLostError):
            raise
        except Exception as exc:
            raise AuditIntegrityError(f"coalesce effect finalization failure: {type(exc).__name__}") from exc

    def _lock_coalesce_dependencies(
        self,
        conn: Connection,
        *,
        parent_refs: Sequence[TokenRef],
        parent_state_ids: Sequence[str] | None,
        coalesce_node_id: str | None,
    ) -> None:
        if self._outcomes is None:
            raise RuntimeError("coalesce writes require the token-outcome repository capability")
        self._outcomes.lock_token_outcome_dependencies(parent_refs, conn=conn)
        if parent_state_ids is None:
            return
        state_rows = (
            conn.execute(
                select(
                    node_states_table.c.state_id,
                    node_states_table.c.token_id,
                    node_states_table.c.run_id,
                    node_states_table.c.node_id,
                )
                .where(node_states_table.c.state_id.in_(sorted(parent_state_ids)))
                .order_by(node_states_table.c.state_id)
                .with_for_update(of=node_states_table)
            )
            .mappings()
            .all()
        )
        if len(state_rows) != len(parent_state_ids):
            raise AuditIntegrityError("coalesce parent/state membership references a missing node state")
        expected_by_state = dict(zip(parent_state_ids, parent_refs, strict=True))
        for row in state_rows:
            expected_ref = expected_by_state[str(row["state_id"])]
            if row["token_id"] != expected_ref.token_id or row["run_id"] != expected_ref.run_id:
                raise AuditIntegrityError("coalesce parent/state membership crosses token or run identity")
            if coalesce_node_id is not None and row["node_id"] != coalesce_node_id:
                raise AuditIntegrityError("coalesce parent/state membership belongs to a different coalesce node")

    @staticmethod
    def _load_coalesce_members(conn: Connection, effect_id: str) -> list[RowMapping]:
        return list(
            conn.execute(
                select(coalesce_effect_members_table)
                .where(coalesce_effect_members_table.c.effect_id == effect_id)
                .order_by(coalesce_effect_members_table.c.ordinal)
            )
            .mappings()
            .all()
        )

    def _validate_and_load_coalesce_effect(
        self,
        conn: Connection,
        effect: RowMapping,
        *,
        ordered_parent_ids: Sequence[str],
        parent_state_ids: Sequence[str] | None,
        step_in_pipeline: int,
        effect_hash: str,
        expected_token_data_ref: str,
    ) -> Token:
        members = self._load_coalesce_members(conn, str(effect["effect_id"]))
        observed_parent_ids = tuple(str(member["parent_token_id"]) for member in members)
        if observed_parent_ids != tuple(ordered_parent_ids):
            raise AuditIntegrityError(
                "coalesce_tokens divergent collision: ordered parent sequence differs; "
                f"recorded={observed_parent_ids!r}, requested={tuple(ordered_parent_ids)!r}"
            )
        if parent_state_ids is not None:
            observed_state_ids = tuple(member["parent_state_id"] for member in members)
            if any(value is not None for value in observed_state_ids) and observed_state_ids != tuple(parent_state_ids):
                raise AuditIntegrityError("coalesce_tokens divergent collision: parent/state membership differs")
        if effect["step_in_pipeline"] != step_in_pipeline:
            raise AuditIntegrityError("coalesce_tokens divergent collision: step_in_pipeline differs")
        if effect["effect_hash"] != effect_hash or effect["expected_token_data_ref"] != expected_token_data_ref:
            raise AuditIntegrityError("coalesce_tokens divergent collision: merged payload/contract effect differs")

        token_row = (
            conn.execute(
                select(tokens_table)
                .where(tokens_table.c.token_id == effect["result_token_id"])
                .where(tokens_table.c.run_id == effect["run_id"])
                .where(tokens_table.c.join_group_id == effect["result_join_group_id"])
            )
            .mappings()
            .one_or_none()
        )
        if token_row is None:
            raise AuditIntegrityError("coalesce effect result tuple no longer resolves to its merged token")
        if (
            token_row["row_id"] != effect["row_id"]
            or token_row["step_in_pipeline"] != effect["step_in_pipeline"]
            or token_row["token_data_ref"] != expected_token_data_ref
        ):
            raise AuditIntegrityError("coalesce effect result token has divergent row, step or payload identity")
        parent_links = tuple(
            conn.execute(
                select(token_parents_table.c.parent_token_id)
                .where(token_parents_table.c.token_id == token_row["token_id"])
                .where(token_parents_table.c.run_id == token_row["run_id"])
                .order_by(token_parents_table.c.ordinal)
            )
            .scalars()
            .all()
        )
        if parent_links != tuple(ordered_parent_ids):
            raise AuditIntegrityError("coalesce effect result token has divergent ordered parent links")
        merged_path = self.load_lineage_paths(str(token_row["run_id"]), [str(token_row["token_id"])], conn=conn)[str(token_row["token_id"])]
        return Token(
            token_id=str(token_row["token_id"]),
            row_id=str(token_row["row_id"]),
            run_id=str(token_row["run_id"]),
            join_group_id=token_row["join_group_id"],
            lineage_path=merged_path,
            step_in_pipeline=token_row["step_in_pipeline"],
            token_data_ref=token_row["token_data_ref"],
            created_at=token_row["created_at"],
        )

    @staticmethod
    def _verify_completed_coalesce_effect(
        conn: Connection,
        *,
        merged: Token,
        parent_completions: Sequence[CoalesceParentCompletion],
    ) -> None:
        state_ids = [item.state_id for item in parent_completions]
        states = conn.execute(
            select(node_states_table.c.state_id, node_states_table.c.status).where(node_states_table.c.state_id.in_(state_ids))
        ).all()
        if len(states) != len(state_ids) or any(row.status != NodeStateStatus.COMPLETED.value for row in states):
            raise AuditIntegrityError("completed coalesce effect has incomplete parent node-state evidence")
        # join_group_id retired from token_outcomes (D2): the merge-event
        # identity now lives solely on the result token's tokens.join_group_id
        # column (kept — the composite FK is the durable anchor for THIS
        # merge). This check verifies each parent has a terminal (SUCCESS,
        # COALESCED) outcome recorded; it can no longer cross-check that
        # outcome against a specific merge's join_group_id.
        token_ids = [item.parent_ref.token_id for item in parent_completions]
        outcomes = conn.execute(
            select(
                token_outcomes_table.c.token_id,
                token_outcomes_table.c.outcome,
                token_outcomes_table.c.path,
            )
            .where(token_outcomes_table.c.token_id.in_(token_ids))
            .where(token_outcomes_table.c.completed == 1)
        ).all()
        expected = {(token_id, TerminalOutcome.SUCCESS.value, TerminalPath.COALESCED.value) for token_id in token_ids}
        observed = {(row.token_id, row.outcome, row.path) for row in outcomes}
        if observed != expected:
            raise AuditIntegrityError("completed coalesce effect has divergent parent outcome evidence")

    def expand_token(
        self,
        parent_ref: TokenRef,
        row_id: str,
        child_payloads: Sequence[Mapping[str, object]],
        *,
        member_token: WorkerMembershipToken,
        output_contract: SchemaContract,
        work_item: TokenWorkItem | None = None,
        node_id: str | None = None,
        step_in_pipeline: int | None = None,
        parent_path: TerminalPath = TerminalPath.EXPAND_PARENT,
        parent_batch_id: str | None = None,
        aggregation_parent_dispositions: Sequence[AggregationParentDisposition] = (),
        parent_lineage_path: tuple[LineageFrame, ...] | None = None,
    ) -> tuple[list[Token], str]:
        """Expand a token into multiple child tokens (deaggregation).

        ``parent_lineage_path`` (decision D8): the caller's (TokenManager's)
        in-memory current path for the parent, post-any-pop. When supplied,
        cross-checked against the durable mint frames via
        ``_assert_parent_lineage`` and used — not the mint frames — to stack
        each child's EXPAND frame (ruling 27: a row_union-released parent's
        current path is its mint frames minus the popped FORK frame). ``None``
        falls back to the durable mint frames with no cross-check.

        ATOMIC: Creates children and records the parent's explicit terminal
        disposition in one transaction.

        Validates that parent token belongs to the specified row_id and run_id
        before any writes. Cross-run/cross-row contamination crashes immediately
        per Tier 1 trust model.

        Creates N child tokens from a single parent for 1->N expansion.
        All children share the same row_id (same source row) and are
        linked to the parent via token_parents table.

        Unlike fork_token (parallel DAG paths with branch names), expand_token
        creates sequential children for deaggregation transforms.

        Each child's {data, contract} envelope is persisted to the payload store before
        the DB write so token_data_ref is written atomically at INSERT time. This
        makes each expanded child self-contained and reconstructable on resume without
        re-executing the deaggregation transform and without any nodes-table lookup: the
        child's own contract is the per-row truth, whatever the node's recorded output
        contract (populated for transform nodes as well — ADR-050) says.

        Args:
            parent_ref: TokenRef bundling parent token_id and run_id
            row_id: Row ID (same for all children)
            child_payloads: Per-child row data dicts (one per expanded child).
                Must have at least 1 element. Uses checkpoint_dumps (type-faithful:
                preserves datetime via type-tagged envelopes) — NOT canonical_json.
            work_item: Exact claim for ordinary scheduled expansion. Batch flushes
                and direct expansion of unscheduled tokens use membership alone.
            output_contract: The SchemaContract shared by all expanded children (from
                TransformResult.contract, locked before expansion). Serialised into each
                child's envelope so recovery can restore a faithful PipelineRow.
            step_in_pipeline: Step where expansion occurs (optional)
            parent_path: Parent terminal path. Normal deaggregation uses
                EXPAND_PARENT; batch aggregation uses BATCH_CONSUMED.
            parent_batch_id: Required when parent_path is BATCH_CONSUMED and
                forbidden for EXPAND_PARENT.

        Returns:
            Tuple of (child Token list, expand_group_id)

        Raises:
            ValueError: If child_payloads is empty
            AuditIntegrityError: If parent token does not belong to specified run/row,
                or if no payload store is configured
        """
        count = len(child_payloads)
        if count < 1:
            raise ValueError("expand_token requires at least 1 child payload")

        if parent_path == TerminalPath.EXPAND_PARENT:
            if parent_batch_id is not None:
                raise ValueError("expand_token EXPAND_PARENT forbids parent_batch_id")
            if work_item is not None and (work_item.token_id != parent_ref.token_id or work_item.row_id != row_id):
                raise AuditIntegrityError("expand_token: parent does not belong to the claimed work item")
        elif parent_path == TerminalPath.BATCH_CONSUMED:
            if work_item is not None:
                raise ValueError("expand_token BATCH_CONSUMED forbids a single parent claim")
            if parent_batch_id is None:
                raise ValueError("expand_token BATCH_CONSUMED requires parent_batch_id")
        else:
            raise ValueError(f"expand_token parent_path must be EXPAND_PARENT or BATCH_CONSUMED, got {parent_path.value!r}")

        dispositions = tuple(aggregation_parent_dispositions)
        if parent_path == TerminalPath.EXPAND_PARENT and dispositions:
            raise ValueError("expand_token EXPAND_PARENT forbids aggregation_parent_dispositions")
        if parent_path == TerminalPath.BATCH_CONSUMED:
            if not dispositions:
                assert parent_batch_id is not None  # validated above
                member_rows = self._ops.execute_fetchall(
                    select(batch_members_table.c.token_id)
                    .where(batch_members_table.c.batch_id == parent_batch_id)
                    .where(batch_members_table.c.run_id == parent_ref.run_id)
                    .order_by(batch_members_table.c.ordinal)
                )
                dispositions = tuple(
                    AggregationParentDisposition(
                        parent_ref=TokenRef(token_id=str(row.token_id), run_id=member_token.run_id),
                        outcome=TerminalOutcome.TRANSIENT,
                        path=TerminalPath.BATCH_CONSUMED,
                    )
                    for row in member_rows
                )
                if not dispositions:
                    raise AuditIntegrityError(
                        f"expand_token: parent token {parent_ref.token_id!r} is not a member of an existing non-empty batch"
                    )
            disposition_refs = tuple(item.parent_ref for item in dispositions)
            if len({ref.token_id for ref in disposition_refs}) != len(disposition_refs):
                raise AuditIntegrityError("batch expansion parent dispositions contain duplicate tokens")
            if parent_ref.token_id not in {ref.token_id for ref in disposition_refs}:
                raise AuditIntegrityError("batch expansion parent dispositions omit the expansion parent")
            for item in dispositions:
                if item.parent_ref.run_id != parent_ref.run_id:
                    raise AuditIntegrityError("batch expansion parent dispositions cross run identity")
                consumed = (
                    item.outcome is TerminalOutcome.TRANSIENT and item.path is TerminalPath.BATCH_CONSUMED and item.error_hash is None
                )
                quarantined = (
                    item.outcome is TerminalOutcome.FAILURE
                    and item.path is TerminalPath.QUARANTINED_AT_SOURCE
                    and type(item.error_hash) is str
                    and bool(item.error_hash)
                )
                if not (consumed or quarantined):
                    raise AuditIntegrityError("batch expansion parent disposition is not BATCH_CONSUMED or quarantined")

        if self._payload_store is None:
            raise AuditIntegrityError(
                "expand_token requires a configured payload store — each expanded child's "
                "payload must be persisted for resume correctness (epoch 11 invariant). "
                "Pass payload_store= to DataFlowRepository or RecorderFactory."
            )

        # Validate parent token ownership before any writes (Tier 1 invariant)
        self._ownership.validate_token_run_ownership(parent_ref)
        self._ownership.validate_token_row_ownership(parent_ref.token_id, row_id)

        expand_group_id = generate_id()
        children = []

        # Prepare each child's self-contained {data, contract} envelope and its
        # protocol-defined content address before taking the expansion claim.
        # A preliminary read avoids rewrites on retry. The locked check below
        # remains authoritative if two contenders prepare the same expansion.
        # checkpoint_dumps is type-faithful (datetime preserved as datetime, not
        # stringified) — canonical_json would destroy Tier-1 fidelity.
        # Crash on store failure: a child token with no persisted payload is
        # unreconstructable on resume (epoch 11 invariant).
        envelopes = [_TokenEnvelope.encode(payload, output_contract) for payload in child_payloads]
        child_data_refs = [envelope.digest for envelope in envelopes]

        if self._outcomes is None:
            raise RuntimeError("expand_token requires the token-outcome repository capability")

        if parent_ref.run_id != member_token.run_id:
            raise AuditIntegrityError("expand_token: parent does not belong to the authority's run")
        terminal = select(token_outcomes_table.c.outcome, token_outcomes_table.c.path, token_outcomes_table.c.batch_id).where(
            token_outcomes_table.c.token_id == parent_ref.token_id,
            token_outcomes_table.c.run_id == parent_ref.run_id,
            token_outcomes_table.c.completed == 1,
        )
        replay = self._ops.execute_fetchone(terminal) is not None
        store = self._run_store(member_token.run_id)
        if store is not None:
            from elspeth.core.payload_ledger.member import for_claim, for_member

            store = (
                for_claim(store, member_token=member_token, work_item=work_item)
                if work_item is not None
                else for_member(store, member_token=member_token)
            )
        prepared = []
        winners = self._prior_outputs(parent_ref, child_data_refs) if replay and store is not None else []
        if not replay or store is None or winners:
            prepared = self._prepare_outputs(
                store,
                row_id=row_id,
                parent_key=parent_ref.token_id,
                node_id=node_id,
                verb="expand_token",
                envelopes=envelopes,
                replay=replay,
                winners=winners,
            )
        with (
            fenced_item_transaction(self._db.engine, member_token=member_token, work_item=work_item, verb="expand_token")
            if work_item is not None
            else fenced_member_transaction(self._db.engine, member_token=member_token, verb="expand_token")
        ) as conn:
            # Serialize expansion contenders on PostgreSQL before child inserts;
            # SQLite's write_connection() already holds BEGIN IMMEDIATE.  The
            # completed-outcome check is the durable claim shared by normal and
            # batch expansion paths.
            locked_refs = tuple(item.parent_ref for item in dispositions) if dispositions else (parent_ref,)
            self._outcomes.lock_token_outcome_dependencies(locked_refs, conn=conn)
            if work_item is None and parent_path == TerminalPath.EXPAND_PARENT:
                # A completed row-union hold can witness a popped frame.
                # Any scheduled continuation of its own still needs a claim.
                work = token_work_items_table.c
                scheduled = select(work.work_item_id).where(
                    work.run_id == parent_ref.run_id,
                    work.token_id == parent_ref.token_id,
                    (work.status != TokenWorkStatus.TERMINAL.value) | work.row_union_name.is_(None),
                )
                if conn.execute(scheduled.limit(1)).first() is not None:
                    raise AuditIntegrityError("expand_token: scheduled parent requires its claimed work item")
            existing_terminal = conn.execute(terminal).mappings().one_or_none()
            if existing_terminal is not None:
                if parent_path == TerminalPath.EXPAND_PARENT and existing_terminal["path"] == TerminalPath.EXPAND_PARENT.value:
                    return self._reconcile_expansion_replay(
                        conn,
                        parent_ref=parent_ref,
                        row_id=row_id,
                        child_data_refs=child_data_refs,
                        step_in_pipeline=step_in_pipeline,
                        outcome=existing_terminal,
                        expand_group_id=None,
                        expected_path=TerminalPath.EXPAND_PARENT,
                        prepared=prepared,
                    )
                if parent_path == TerminalPath.BATCH_CONSUMED and existing_terminal["path"] == TerminalPath.BATCH_CONSUMED.value:
                    assert parent_batch_id is not None  # validated above
                    batch_claim = conn.execute(
                        select(batches_table.c.run_id, batches_table.c.expansion_group_id).where(
                            batches_table.c.batch_id == parent_batch_id
                        )
                    ).one_or_none()
                    if existing_terminal["batch_id"] != parent_batch_id or batch_claim is None or batch_claim.run_id != parent_ref.run_id:
                        raise AuditIntegrityError(
                            f"expand_token: divergent expansion replay for parent token {parent_ref.token_id!r}; "
                            "the committed batch claim does not match the requested batch"
                        )
                    self._verify_aggregation_parent_dispositions(
                        conn,
                        batch_id=parent_batch_id,
                        dispositions=dispositions,
                    )
                    return self._reconcile_expansion_replay(
                        conn,
                        parent_ref=parent_ref,
                        row_id=row_id,
                        child_data_refs=child_data_refs,
                        step_in_pipeline=step_in_pipeline,
                        outcome=existing_terminal,
                        expand_group_id=batch_claim.expansion_group_id,
                        expected_path=TerminalPath.BATCH_CONSUMED,
                        prepared=prepared,
                    )
                raise AuditIntegrityError(
                    f"expand_token: parent token {parent_ref.token_id!r} already has a terminal outcome ({existing_terminal.path!r})"
                )

            if parent_lineage_path is None:
                parent_frames = self._load_lineage_frames(conn, token_id=parent_ref.token_id, run_id=member_token.run_id)
            else:
                self._assert_parent_lineage(conn, parent_ref=parent_ref, supplied=parent_lineage_path)
                parent_frames = parent_lineage_path

            if replay:
                raise AuditIntegrityError("expand_token: committed parent outcome disappeared before the fence")

            if parent_path == TerminalPath.BATCH_CONSUMED:
                assert parent_batch_id is not None  # validated above
                membership = conn.execute(
                    select(batch_members_table.c.token_id, batch_members_table.c.ordinal)
                    .where(batch_members_table.c.batch_id == parent_batch_id)
                    .where(batch_members_table.c.run_id == parent_ref.run_id)
                    .order_by(batch_members_table.c.ordinal)
                ).all()
                member_ids = tuple(str(row.token_id) for row in membership)
                if member_ids != tuple(item.parent_ref.token_id for item in dispositions):
                    raise AuditIntegrityError(
                        f"expand_token: parent dispositions do not match the exact ordered membership of batch "
                        f"{parent_batch_id!r} in run {parent_ref.run_id!r}"
                    )

                claim = conn.execute(
                    batches_table.update()
                    .where(batches_table.c.batch_id == parent_batch_id)
                    .where(batches_table.c.run_id == member_token.run_id)
                    .where(batches_table.c.expansion_group_id.is_(None))
                    .values(expansion_group_id=expand_group_id)
                )
                if claim.rowcount != 1:
                    existing_claim = conn.execute(
                        select(batches_table.c.run_id, batches_table.c.expansion_group_id).where(
                            batches_table.c.batch_id == parent_batch_id
                        )
                    ).one_or_none()
                    if existing_claim is None:
                        raise AuditIntegrityError(f"expand_token: batch {parent_batch_id!r} does not exist")
                    if existing_claim.run_id != parent_ref.run_id:
                        raise AuditIntegrityError(
                            f"expand_token: batch {parent_batch_id!r} belongs to run {existing_claim.run_id!r}, not {parent_ref.run_id!r}"
                        )
                    raise AuditIntegrityError(
                        f"expand_token: batch {parent_batch_id!r} already claimed an expansion ({existing_claim.expansion_group_id!r})"
                    )

            for payload_ref, proposed in zip(child_data_refs, prepared, strict=True):
                child_id = proposed.token_id
                child_path = (*parent_frames, LineageFrame(kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=child_id))
                children.append(
                    Token(
                        token_id=child_id,
                        row_id=row_id,
                        lineage_path=child_path,
                        step_in_pipeline=step_in_pipeline,
                        created_at=now(),
                        run_id=member_token.run_id,
                        token_data_ref=payload_ref,
                    )
                )
            self._insert_child_tokens_on(
                conn, run_id=member_token.run_id, children=children, parent_token_id=parent_ref.token_id, verb="expand_token"
            )
            _settle_children_on(conn, prepared)

            # Mint the durable group record for the expand opener (spec §4.3
            # canon: BATCH_CONSUMED flushes included — one row per aggregation
            # flush is accepted audit enrichment).
            result = conn.execute(
                group_records_table.insert().values(
                    run_id=member_token.run_id,
                    group_id=expand_group_id,
                    kind=FrameKind.EXPAND.value,
                    opener_token_id=parent_ref.token_id,
                    member_count=len(child_data_refs),
                    created_at=now(),
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(f"expand_token: group_records INSERT affected zero rows (group_id={expand_group_id})")

            # Record the explicit parent disposition in the SAME transaction.
            # No successful expansion path may leave a reprocessable parent.
            if parent_path == TerminalPath.EXPAND_PARENT:
                outcome_id = f"out_{generate_id()[:12]}"
                result = conn.execute(
                    token_outcomes_table.insert().values(
                        outcome_id=outcome_id,
                        run_id=member_token.run_id,
                        token_id=parent_ref.token_id,
                        outcome=TerminalOutcome.TRANSIENT.value,
                        path=TerminalPath.EXPAND_PARENT.value,
                        completed=1,
                        recorded_at=now(),
                    )
                )
                if result.rowcount == 0:
                    raise AuditIntegrityError(
                        f"expand_token: EXPANDED outcome INSERT affected zero rows (parent={parent_ref.token_id}, outcome_id={outcome_id})"
                    )
            else:
                self._outcomes.record_parent_outcomes_on(
                    conn,
                    run_id=member_token.run_id,
                    dispositions=dispositions,
                    batch_id=parent_batch_id,
                )

        return children, expand_group_id

    def collect_tokens(
        self,
        member_refs: Sequence[TokenRef],
        group_id: str,
        collector_node_id: str,
        output_payloads: Sequence[Mapping[str, object]],
        output_contracts: Sequence[SchemaContract],
        *,
        coordination_token: CoordinationToken,
        step_in_pipeline: int | None = None,
        member_lineage_paths: Mapping[str, tuple[LineageFrame, ...]] | None = None,
        verdict: CollectorSuccessVerdict | None = None,
    ) -> CommittedCollect:
        """Close a bound EXPAND group: strict-pop the closer's frame, mint the release.

        The durable Tier-1 twin of ``TokenManager.collect_tokens`` (spec
        §4.2/§4.4; WS1a's single-frame-write-path guard, spec §11). Every
        member must carry an ``(EXPAND, group_id, ...)`` frame — innermost,
        or below only collector release-group frames (META-38) — closed via
        the shared ``truncate_at_closer_frame`` contract and cross-checked
        for a shared remaining path exactly like ``coalesce_tokens``' FORK
        truncation above. A live collector also binds each frame's
        ``member_key`` to the opener's ordinals via its success verdict.

        ``member_lineage_paths`` (decision D8, keyed by token_id, mirroring
        ``coalesce_tokens``/``expand_token``): when supplied, each member's
        CURRENT path is cross-checked against its durable mint frames via
        ``_assert_parent_lineage`` and used — not the mint frames — to compute
        the pop. This is load-bearing, not cosmetic: a row_union-released
        member's current path can differ from its mint frames by one popped
        FORK frame (ruling 27), reachable via
        ``expand → member → fork → row_union release → collector``. Re-deriving
        the pop from mint frames alone (the pre-fix behaviour) silently
        accepts a stale path in that shape. ``None`` (no caller context) falls
        back to mint frames with no cross-check, the same fallback
        coalesce_tokens/expand_token use.

        The pop — and the replay-frame check in ``_reconcile_collect_replay``
        below — run on EVERY drive, replay included (spec §4.4 names collector
        replay explicitly): the existing-group short-circuit sits AFTER the
        pop, never before it.

        Idempotency mirrors expand_token/fork_token's opener-uniqueness
        discipline (``uq_group_records_opener``): the release group's opener
        is the REPRESENTATIVE member (``member_refs[0]``), so a re-drive is
        detected by that opener already holding a committed group_records row
        for the release. Check the closed group too, so a different proposed
        representative cannot mint a second release. A bare recorder call
        without a verdict is legal only when there are no live member holds.

        M=0 (``output_payloads`` empty) is a LEGAL close, not an arity error:
        spec §4.3/§5 requires an empty release to leave the same durable
        footprint a non-empty one does (``record_empty_expansion``'s
        already-opened-group guard shape, mirrored below) — zero footprint on
        M=0 is the rev-2 bug class ``group_records`` exists to kill. The
        arity guard below is deliberately narrower than that: it only refuses
        a caller that hands mismatched payload/contract list lengths, which is
        a programming error in the caller (like ``expand_token``'s arity
        guards), not an audit-completeness question.
        """
        if not member_refs:
            raise AuditIntegrityError("collect_tokens requires at least one member token")
        if len(output_payloads) != len(output_contracts):
            raise ValueError("collect_tokens requires output_payloads and output_contracts to align one-for-one")
        ordered_member_ids = tuple(ref.token_id for ref in member_refs)
        duplicate_member_ids = sorted(token_id for token_id, count in Counter(ordered_member_ids).items() if count > 1)
        if duplicate_member_ids:
            raise AuditIntegrityError(
                f"collect_tokens received duplicate member tokens for collector {collector_node_id!r}; "
                f"a group roster requires distinct members: {duplicate_member_ids!r}"
            )
        if output_payloads and self._payload_store is None:
            raise AuditIntegrityError(
                "collect_tokens requires a configured payload store — each released child's "
                "payload must be persisted for resume correctness (epoch 11 invariant). "
                "Pass payload_store= to DataFlowRepository or RecorderFactory."
            )
        if self._outcomes is None:
            raise RuntimeError("collect_tokens requires the token-outcome repository capability")

        representative = member_refs[0]
        row_id, run_id = self._ownership.resolve_token_ownership(representative.token_id)
        arrival_refs = tuple(member_refs)
        dependencies = arrival_refs
        if verdict is not None:
            if not isinstance(verdict, CollectorSuccessVerdict):
                raise AuditIntegrityError("collect_tokens: invalid collector success verdict")
            arrival_refs = checked_arrival_refs(verdict, member_refs, node_id=collector_node_id)
            dependencies = (*arrival_refs, TokenRef(token_id=verdict.opener_token_id, run_id=run_id))
            paths = {arrival.ref.token_id: arrival.lineage_path for arrival in verdict.arrivals}
            if member_lineage_paths is None or any(member_lineage_paths[ref.token_id] != paths[ref.token_id] for ref in member_refs):
                raise AuditIntegrityError("collect_tokens: survivor lineage disagrees with collector verdict")
            member_lineage_paths = paths
        for ref in dependencies:
            self._ownership.validate_token_run_ownership(ref)
            self._ownership.validate_token_row_ownership(ref.token_id, row_id)
            if ref.run_id != run_id:
                raise AuditIntegrityError(
                    f"Cross-run contamination prevented in collect: member token {ref.token_id!r} "
                    f"belongs to run {ref.run_id!r}, but the group belongs to run {run_id!r}."
                )

        # Content-addressed envelopes, same discipline as coalesce/expand:
        # checkpoint_dumps is type-faithful (datetime survives, unlike
        # canonical_json) — Tier-1 fidelity for resume reconstruction.
        output_envelopes = [
            _TokenEnvelope.encode(payload, contract) for payload, contract in zip(output_payloads, output_contracts, strict=True)
        ]
        output_data_refs = [envelope.digest for envelope in output_envelopes]

        if run_id != coordination_token.run_id:
            raise AuditIntegrityError("collect_tokens: members do not belong to the authority's run")
        groups = group_records_table.c
        found = _committed_release_ids(run_id=run_id, representative_token_id=representative.token_id, closed_group_id=group_id)
        release = select(groups.group_id, groups.member_count, groups.opener_token_id, groups.closes_group_id, groups.kind).where(
            groups.run_id == run_id, groups.group_id.in_(found)
        )
        store = self._run_store(run_id, leader=coordination_token)
        replay = self._ops.execute_fetchone(release) is not None
        prepared = []
        winners = self._prior_outputs(representative, output_data_refs) if replay and store is not None else []
        if not replay or store is None or winners:
            with leader_payload_preparation(self._db.engine, coordination_token=coordination_token, verb="collect_tokens"):
                prepared = self._prepare_outputs(
                    store,
                    row_id=row_id,
                    parent_key=group_id,
                    node_id=collector_node_id,
                    verb="collect_tokens",
                    envelopes=output_envelopes,
                    replay=replay,
                    winners=winners,
                )
        with fenced_leader_transaction(
            self._db.engine, token=coordination_token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="collect_tokens"
        ) as conn:
            self._outcomes.lock_token_outcome_dependencies(dependencies, conn=conn)

            if member_lineage_paths is None:
                member_paths = {
                    ref.token_id: self._load_lineage_frames(conn, token_id=ref.token_id, run_id=coordination_token.run_id)
                    for ref in arrival_refs
                }
            else:
                for ref in arrival_refs:
                    self._assert_parent_lineage(conn, parent_ref=ref, supplied=member_lineage_paths[ref.token_id])
                member_paths = {ref.token_id: member_lineage_paths[ref.token_id] for ref in arrival_refs}
            base_paths: set[tuple[LineageFrame, ...]] = set()
            for ref in arrival_refs:
                try:
                    # META-38 guarded truncation, PER MEMBER before the
                    # equality check (a collector-in-collector member carries
                    # its own release-group frame above this group's frame).
                    base_paths.add(
                        truncate_at_closer_frame(
                            member_paths[ref.token_id],
                            kind=FrameKind.EXPAND,
                            group_id=group_id,
                            is_release_group=lambda gid: is_release_group(conn, run_id=coordination_token.run_id, group_id=gid),
                        )
                    )
                except OrchestrationInvariantError as exc:
                    raise AuditIntegrityError(
                        f"collect_tokens: durable strict pop refused for member token {ref.token_id!r}: {exc}"
                    ) from exc
            if len(base_paths) != 1:
                raise AuditIntegrityError(
                    "collect_tokens: members do not share their remaining lineage path after the pop; "
                    f"distinct remaining paths={len(base_paths)}"
                )
            base_path = base_paths.pop()

            releases = conn.execute(release.limit(2)).all()
            if len(releases) > 1:
                raise AuditIntegrityError("collect_tokens: conflicting committed releases for this group or representative")
            existing = releases[0] if releases else None
            prior = None
            if existing is not None:
                if (
                    existing.opener_token_id != representative.token_id
                    or existing.closes_group_id != group_id
                    or existing.kind != FrameKind.EXPAND
                ):
                    raise AuditIntegrityError("collect_tokens: prior release disagrees with representative or closed group")
                prior = self._reconcile_collect_replay(
                    conn,
                    representative=representative,
                    run_id=coordination_token.run_id,
                    base_path=base_path,
                    release_group_id=str(existing.group_id),
                    committed_member_count=int(existing.member_count),
                    output_data_refs=output_data_refs,
                )
            if verdict is None:
                if open_collector_holds(conn, run_id=run_id, node_id=collector_node_id, group_id=group_id, any_collector=True):
                    raise AuditIntegrityError("collect_tokens: live collector holds require a success verdict")
            else:
                # A replay's freshly prepared IDs are disposable. Only the
                # reconciled children identify the originally committed order.
                validate_collector_on(
                    verdict,
                    conn,
                    run_id=run_id,
                    node_id=collector_node_id,
                    step=step_in_pipeline,
                    group_id=group_id,
                    frame_depth=len(base_path),
                    prior_outputs=None
                    if prior is None
                    else [(child.token_id, ref) for child, ref in zip(prior.children, output_data_refs, strict=True)],
                )
            if prior is not None:
                if len(prepared) != len(prior.children):
                    raise AuditIntegrityError("collect_tokens: committed children changed before the fence")
                _settle_children_on(conn, prepared, winners=[child.token_id for child in prior.children])
                return prior
            if replay:
                raise AuditIntegrityError("collect_tokens: committed release disappeared before the fence")

            # M=0 still records the release and completes the verdict. The
            # child insert helper accepts an empty sequence.

            release_group_id = generate_id()
            children: list[CommittedChild] = []
            durable_children: list[Token] = []
            for payload_ref, proposed in zip(output_data_refs, prepared, strict=True):
                child_id = proposed.token_id
                child_path = (*base_path, LineageFrame(kind=FrameKind.EXPAND, group_id=release_group_id, member_key=child_id))
                durable_children.append(
                    Token(
                        token_id=child_id,
                        row_id=row_id,
                        lineage_path=child_path,
                        step_in_pipeline=step_in_pipeline,
                        created_at=now(),
                        run_id=coordination_token.run_id,
                        token_data_ref=payload_ref,
                    )
                )
                children.append(CommittedChild(token_id=child_id))
            self._insert_child_tokens_on(
                conn,
                run_id=coordination_token.run_id,
                children=durable_children,
                parent_token_id=representative.token_id,
                verb="collect_tokens",
            )
            _settle_children_on(conn, prepared)

            result = conn.execute(
                group_records_table.insert().values(
                    run_id=coordination_token.run_id,
                    group_id=release_group_id,
                    kind=FrameKind.EXPAND.value,
                    opener_token_id=representative.token_id,
                    member_count=len(output_data_refs),
                    created_at=now(),
                    # META-38: the written release fact (see is_release_group) —
                    # committed in the SAME transaction as the release frames.
                    closes_group_id=group_id,
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(f"collect_tokens: group_records INSERT affected zero rows (group_id={release_group_id})")
            if verdict is not None:
                if self._node_states is None:
                    raise RuntimeError("collect_tokens requires the node-state repository for a collector verdict")
                complete_collector_on(
                    verdict,
                    conn,
                    run_id=run_id,
                    group_id=group_id,
                    outputs=[(child.token_id, ref) for child, ref in zip(children, output_data_refs, strict=True)],
                    node_states=self._node_states,
                    outcomes=self._outcomes,
                )

        return CommittedCollect(release_group_id=release_group_id, children=tuple(children))

    def _reconcile_collect_replay(
        self,
        conn: Connection,
        *,
        representative: TokenRef,
        run_id: str,
        base_path: tuple[LineageFrame, ...],
        release_group_id: str,
        committed_member_count: int,
        output_data_refs: Sequence[str],
    ) -> CommittedCollect:
        """Return a previously committed exact collect release or refuse divergence.

        Spec §4.4 names collector replay explicitly: a replay asserts the same
        strict-pop invariant a fresh drive does (the caller already computed
        ``base_path`` before branching here) and additionally verifies each
        committed child's PERSISTED frame equals ``base_path`` plus the
        release EXPAND frame — the same discipline
        ``_reconcile_fork_replay``/``_reconcile_expansion_replay`` apply to
        their own children. A pre-fix version of this method skipped that
        frame check entirely, silently accepting a replay whose caller-derived
        base_path had drifted from what was actually minted.
        """
        if committed_member_count == 0:
            if output_data_refs:
                raise AuditIntegrityError(
                    f"collect_tokens: divergent collect replay for opener token {representative.token_id!r}; "
                    "the committed release was an empty (M=0) close but this drive requests output"
                )
            # An empty release can have neither a direct child nor a carrier
            # of its frame. Check both independently so a missing edge cannot
            # hide a frame (or vice versa).
            edges, frames = token_parents_table.c, token_lineage_frames_table.c
            has_child = select(1).where(edges.run_id == run_id, edges.parent_token_id == representative.token_id).exists()
            has_frame = select(1).where(frames.run_id == run_id, frames.group_id == release_group_id).exists()
            if conn.scalar(select(has_child | has_frame)):
                raise AuditIntegrityError(
                    f"collect_tokens: divergent collect replay for opener token {representative.token_id!r}; "
                    "the committed empty release has a child edge or lineage frame"
                )
            return CommittedCollect(release_group_id=release_group_id, children=())
        if not output_data_refs:
            raise AuditIntegrityError(
                f"collect_tokens: divergent collect replay for opener token {representative.token_id!r}; "
                "the committed release had output but this drive requests an empty (M=0) close"
            )
        children = self._load_children_for_parent(conn, parent_ref=representative)
        child_paths = self.load_lineage_paths(run_id, [child.token_id for child, _ordinal in children], conn=conn)
        exact = (
            committed_member_count == len(output_data_refs)
            and len(children) == len(output_data_refs)
            and all(
                child.run_id == run_id
                and child.token_data_ref == expected_ref
                and ordinal == expected_ordinal
                and child_paths[child.token_id]
                == _expected_child_frames(base_path, kind=FrameKind.EXPAND, group_id=release_group_id, member_key=child.token_id)
                for expected_ordinal, ((child, ordinal), expected_ref) in enumerate(zip(children, output_data_refs, strict=True))
            )
        )
        if not exact:
            raise AuditIntegrityError(
                f"collect_tokens: divergent collect replay for opener token {representative.token_id!r}; "
                "the requested outputs or persisted lineage frames do not match the committed release"
            )
        return CommittedCollect(
            release_group_id=release_group_id,
            children=tuple(CommittedChild(token_id=child.token_id) for child, _ordinal in children),
        )

    def is_release_group(self, *, run_id: str, group_id: str) -> bool:
        """Durable read of the META-38 release fact — see the module-level
        :func:`is_release_group` (the one definition; this opens the read
        connection for out-of-transaction callers, e.g. the engine's
        ``TokenManager`` memo, which is populated ONLY through this read)."""
        with self._db.connection() as conn:
            return is_release_group(conn, run_id=run_id, group_id=group_id)

    def get_group_records_for_run(self, run_id: str) -> list[RowMapping]:
        """All group_records rows for a run, ordered by group_id (export surface)."""
        with self._db.connection() as conn:
            return list(
                conn.execute(
                    select(group_records_table).where(group_records_table.c.run_id == run_id).order_by(group_records_table.c.group_id)
                )
                .mappings()
                .all()
            )

    def get_group_losses_for_run(self, run_id: str) -> list[RowMapping]:
        """All group_losses rows for a run, ordered by loss_id (export surface, WS3 writes the ledger)."""
        with self._db.connection() as conn:
            return list(
                conn.execute(select(group_losses_table).where(group_losses_table.c.run_id == run_id).order_by(group_losses_table.c.loss_id))
                .mappings()
                .all()
            )

    def record_empty_expansion(self, parent_ref: TokenRef, *, member_token: WorkerMembershipToken) -> str:
        """Mint the durable group record for a zero-row expansion (spec §4.3).

        The zero-row multi-row-transform path never calls expand_token, so a
        require_all empty group previously had no durable referent. Idempotent
        per opener (uq_group_records_opener: one token opens at most one
        group): a re-driven claim returns the committed group_id. An opener
        that already opened a NON-empty group is a divergent replay — Tier-1.
        """
        self._ownership.validate_token_run_ownership(parent_ref)
        if parent_ref.run_id != member_token.run_id:
            raise AuditIntegrityError("record_empty_expansion: parent does not belong to the authority's run")
        with fenced_member_transaction(self._db.engine, member_token=member_token, verb="record_empty_expansion") as conn:
            existing = conn.execute(
                select(group_records_table.c.group_id, group_records_table.c.member_count)
                .where(group_records_table.c.run_id == parent_ref.run_id)
                .where(group_records_table.c.opener_token_id == parent_ref.token_id)
            ).one_or_none()
            if existing is not None:
                if int(existing.member_count) != 0:
                    raise AuditIntegrityError(
                        f"record_empty_expansion: opener {parent_ref.token_id!r} already opened group "
                        f"{existing.group_id!r} with member_count={existing.member_count}; divergent empty-expansion replay"
                    )
                return str(existing.group_id)
            group_id = generate_id()
            result = conn.execute(
                group_records_table.insert().values(
                    run_id=member_token.run_id,
                    group_id=group_id,
                    kind=FrameKind.EXPAND.value,
                    opener_token_id=parent_ref.token_id,
                    member_count=0,
                    created_at=now(),
                )
            )
            if result.rowcount == 0:
                raise AuditIntegrityError(f"record_empty_expansion: INSERT affected zero rows (group_id={group_id})")
            return group_id

    def _verify_aggregation_parent_dispositions(
        self,
        conn: Connection,
        *,
        batch_id: str,
        dispositions: Sequence[AggregationParentDisposition],
    ) -> None:
        """Refuse a replay unless every batch parent terminal is exact."""
        token_ids = tuple(item.parent_ref.token_id for item in dispositions)
        rows: list[Any] = []
        for i in range(0, len(token_ids), 500):
            chunk = token_ids[i : i + 500]
            rows.extend(
                conn.execute(
                    select(
                        token_outcomes_table.c.token_id,
                        token_outcomes_table.c.outcome,
                        token_outcomes_table.c.path,
                        token_outcomes_table.c.batch_id,
                        token_outcomes_table.c.error_hash,
                    )
                    .where(token_outcomes_table.c.run_id == dispositions[0].parent_ref.run_id)
                    .where(token_outcomes_table.c.token_id.in_(chunk))
                    .where(token_outcomes_table.c.completed == 1)
                ).all()
            )
        observed = {str(row.token_id): row for row in rows}
        if len(rows) != len(dispositions) or len(observed) != len(dispositions):
            raise AuditIntegrityError("batch expansion replay lacks exact terminal parent dispositions")
        for item in dispositions:
            row = observed[item.parent_ref.token_id]
            expected_batch_id = batch_id if item.path is TerminalPath.BATCH_CONSUMED else None
            if (
                row.outcome != item.outcome.value
                or row.path != item.path.value
                or row.batch_id != expected_batch_id
                or row.error_hash != item.error_hash
            ):
                raise AuditIntegrityError("batch expansion replay has divergent terminal parent dispositions")

    def _reconcile_expansion_replay(
        self,
        conn: Connection,
        *,
        parent_ref: TokenRef,
        row_id: str,
        child_data_refs: Sequence[str],
        step_in_pipeline: int | None,
        outcome: RowMapping,
        expand_group_id: str | None,
        expected_path: TerminalPath,
        prepared: Sequence[_PreparedChild],
    ) -> tuple[list[Token], str]:
        """Return a previously committed exact expansion or refuse divergence.

        ``expand_group_id``: known-good for BATCH_CONSUMED (the batch's own
        durable claim, ``batches.expansion_group_id`` — unrelated column,
        kept); ``None`` for EXPAND_PARENT, where the group id is instead
        DERIVED from the children's persisted EXPAND frames (decision D2
        retired expected_branches_json — its count evidence is replaced by
        the group_records.member_count idempotency check below).
        """
        children = self._load_children_for_parent(conn, parent_ref=parent_ref)
        parent_path = self.load_lineage_paths(parent_ref.run_id, [parent_ref.token_id], conn=conn)[parent_ref.token_id]
        child_paths = self.load_lineage_paths(parent_ref.run_id, [child.token_id for child, _ordinal in children], conn=conn)
        if expand_group_id is None:
            expand_group_ids = {
                child_paths[child.token_id][-1].group_id
                for child, _ordinal in children
                if child_paths[child.token_id] and child_paths[child.token_id][-1].kind is FrameKind.EXPAND
            }
            expand_group_id = next(iter(expand_group_ids)) if len(expand_group_ids) == 1 else None
        exact = (
            outcome["outcome"] == TerminalOutcome.TRANSIENT.value
            and outcome["path"] == expected_path.value
            and expand_group_id is not None
            and len(children) == len(child_data_refs)
            and all(
                child.row_id == row_id
                and child.run_id == parent_ref.run_id
                and child.join_group_id is None
                and child.step_in_pipeline == step_in_pipeline
                and child.token_data_ref == expected_payload_ref
                and ordinal == expected_ordinal
                and child_paths[child.token_id]
                == _expected_child_frames(parent_path, kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=child.token_id)
                for expected_ordinal, ((child, ordinal), expected_payload_ref) in enumerate(zip(children, child_data_refs, strict=True))
            )
        )
        if not exact:
            raise AuditIntegrityError(
                f"expand_token: divergent expansion replay for parent token {parent_ref.token_id!r}; "
                "the requested payloads or persisted lineage frames do not match the committed expansion"
            )
        group_row = conn.execute(
            select(group_records_table.c.opener_token_id, group_records_table.c.member_count)
            .where(group_records_table.c.run_id == parent_ref.run_id)
            .where(group_records_table.c.group_id == expand_group_id)
        ).one_or_none()
        if group_row is None or group_row.opener_token_id != parent_ref.token_id or int(group_row.member_count) != len(children):
            raise AuditIntegrityError(
                f"expand_token: divergent expansion replay for parent token {parent_ref.token_id!r}; "
                f"group_records for group {expand_group_id!r} does not match the committed expansion "
                "(a re-drive can never mint a second group)"
            )
        if expand_group_id is None:
            # Unreachable: `exact` already required `expand_group_id is not None` above.
            # Narrowing guard only — mypy cannot follow that through `exact`.
            raise AuditIntegrityError(f"expand_token: exact replay for parent token {parent_ref.token_id!r} lost its expand_group_id")
        if len(prepared) != len(children):
            raise AuditIntegrityError("expand_token: committed children changed before the fence")
        _settle_children_on(conn, prepared, winners=[child.token_id for child, _ in children])
        return [child for child, _ordinal in children], expand_group_id
