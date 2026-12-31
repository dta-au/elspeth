"""Exact payload ownership for aggregation outputs and recoverable sink members."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import batched, groupby
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import func, select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.execution.node_payloads import node_writer
from elspeth.core.landscape.reproducibility import _validate_node_determinism_values
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_result_outputs_table,
    aggregation_results_table,
    batches_table,
    coalesce_effect_members_table,
    coalesce_effects_table,
    nodes_table,
    rows_table,
    runs_table,
    sink_effect_members_table,
    sink_effects_table,
    tokens_table,
)
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.row_references import RowReferences, Uses, require_direct_on, require_sites_on, settle_on, settled_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import PayloadUse, require_coalesce_hashes, site_prefix, site_uses

if TYPE_CHECKING:
    from sqlalchemy import Connection

    from elspeth.contracts.audit import SinkEffectMemberRecord
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.schema_contract import PipelineRow
    from elspeth.contracts.sink_effects import SinkEffectReservationRequest
    from elspeth.core.landscape.database import LandscapeDB


def _writer(db: LandscapeDB, store: PayloadStore | None, token: CoordinationToken) -> RunPayloadStore | None:
    with db.read_only_connection() as conn:
        mode = conn.execute(select(runs_table.c.payload_mode).where(runs_table.c.run_id == token.run_id)).scalar_one()
    return node_writer(db, store, run_id=token.run_id, mode=mode, coordination_token=token)


def _token_rows_on(conn: Connection, run_id: str, token_ids: tuple[str | None, ...]) -> tuple[str, ...]:
    """Resolve the source row of each token, in order."""
    t = tokens_table.c
    found: dict[str, str] = {}
    for chunk in bind_budget_chunks(tuple({token_id for token_id in token_ids if token_id is not None})):
        for token_id, row_id in conn.execute(select(t.token_id, t.row_id).where(t.run_id == run_id, t.token_id.in_(chunk))):
            found[token_id] = row_id
    rows = tuple(found[token_id] for token_id in token_ids if token_id in found)
    if len(rows) != len(token_ids):
        raise AuditIntegrityError("Aggregation output has no recorded member token")
    return rows


def _refused_output(key: str, digest: str) -> tuple[str, str]:
    return key, digest


def prepare_aggregation(
    db: LandscapeDB,
    store: PayloadStore | None,
    token: CoordinationToken,
    *,
    batch_id: str,
    node_id: str,
    token_ids: tuple[str | None, ...],
    batch_token_ids: tuple[str, ...],
    rows: tuple[PipelineRow, ...],
    payloads: tuple[bytes, ...],
    refs: tuple[str, ...],
) -> dict[str, Uses]:
    """Acquire before the owner fence. A retry may adopt but never replace its original bytes.

    ``token_ids`` names the member that each output continues or expands. The
    output's later tokens carry that member's row ID. ``batch_token_ids`` names
    every member when the outputs are made from the whole batch.
    """
    if not rows:
        return {}
    if store is None:
        raise AuditIntegrityError("aggregation result rows require a payload store")
    writer = _writer(db, store, token)
    if writer is None:
        if tuple(store.store(content) for content in payloads) != refs:
            raise AuditIntegrityError("aggregation result payload store violated its SHA-256 content-address contract")
        return {}
    if writer.dependencies is None:
        raise AuditIntegrityError("A runnable aggregation result requires the payload dependency plan")
    with db.read_only_connection() as conn:
        header = aggregation_results_table.c
        replay = conn.scalar(select(header.batch_id).where(header.batch_id == batch_id)) is not None
        if replay:
            output = aggregation_result_outputs_table.c
            prior = conn.execute(
                select(output.ordinal, output.token_data_ref)
                .where(output.batch_id == batch_id, output.run_id == token.run_id)
                .order_by(output.ordinal)
                .limit(len(refs) + 1)
            )
            if tuple((ordinal, ref) for ordinal, ref in prior) != tuple(enumerate(refs)):
                raise AuditIntegrityError(f"aggregation result receipt retry diverges for batch_id={batch_id}")
        row_ids = _token_rows_on(conn, token.run_id, token_ids)
        batch_rows = _token_rows_on(conn, token.run_id, batch_token_ids)

    references = {row_id: RowReferences(writer, row_id=row_id, settled=replay, batch_rows=batch_rows) for row_id in row_ids}
    supplied: dict[str, bytes] = {}
    for ref, body in zip(refs, payloads, strict=True):
        if not replay and supplied.setdefault(ref, body) != body:
            raise AuditIntegrityError("Aggregation outputs differ under one content address")
    prepared = {}
    for ordinal, (row_id, row, ref) in enumerate(zip(row_ids, rows, refs, strict=True)):
        key = canonical_json((batch_id, ordinal))
        identity = site_prefix(run_id=token.run_id, table="aggregation_result_outputs", durable_key=key)
        manifest = writer.dependencies.classify(row, node_id=node_id, after_node=True)
        refused = partial(_refused_output, key, ref)
        manifest.require_row_reads()
        prepared[identity] = references[row_id].prepare(
            manifest,
            direct=(("token_data_ref", ref),),
            content=supplied,
            refused=refused,
            owner_table="aggregation_result_outputs",
            prefix=identity,
        )
    return prepared


def _sink_key(effect_id: str, ordinal: int, member_id: str | None) -> str:
    expected = stable_hash({"schema": "sink-effect-member-v1", "payload": {"effect_id": effect_id, "ordinal": ordinal}})
    if member_id != expected:
        raise AuditIntegrityError("Sink payload lacks its exact member identity")
    return canonical_json((effect_id, ordinal))


class SinkMemberPayload(NamedTuple):
    """The payload of one member at its place in the effect."""

    effect_id: str
    ordinal: int
    member_id: str | None
    digest: str


@dataclass(frozen=True, slots=True)
class SinkPayloads:
    """Prepare by digest, then bind to the final dense ordinal assigned under the stream lock."""

    store: RunPayloadStore
    digests: frozenset[str]
    supplied: Uses

    @classmethod
    def acquire(
        cls,
        db: LandscapeDB,
        store: PayloadStore | None,
        token: CoordinationToken,
        request: SinkEffectReservationRequest,
        *,
        existing: Collection[SinkMemberPayload],
    ) -> SinkPayloads | None:
        writer = _writer(db, store, token)
        if writer is None:
            return None
        rows = {member.payload_hash: member.row for member in request.members}
        if existing:
            # A retry must first prove its own sites, even if another RUN
            # registered the same bytes. The reservation rechecks under lock.
            with db.read_only_connection() as conn:
                cls(writer, frozenset(rows), ()).publish_on(conn, tuple(existing), prior=True)
        published = {member.digest for member in existing}
        supplied: list[PayloadUse] = []
        for page in batched(rows, 100, strict=False):
            content = {digest: canonical_json(deep_thaw(rows[digest])).encode("utf-8") for digest in page if digest not in published}
            supplied.extend(writer.verify(page, content=content))
        return cls(writer, frozenset(rows), tuple(supplied))

    def publish_on(self, conn: Connection, members: Sequence[SinkMemberPayload], *, prior: bool) -> None:
        for chunk in batched(members, 100, strict=False):
            if prior:
                self.store.require_read_authority_on(conn)
            page = {}
            for member in chunk:
                if member.digest not in self.digests:
                    raise AuditIntegrityError("Unverified sink payload")
                key = _sink_key(member.effect_id, member.ordinal, member.member_id)
                prefix = site_prefix(run_id=self.store.run_id, table="sink_effect_members", durable_key=key)
                page[prefix] = site_uses(
                    namespace=self.store.binding.namespace,
                    run_id=self.store.run_id,
                    prefix=prefix,
                    direct=(("payload_hash", member.digest),),
                    manifest=DependencyManifest(),
                ) + tuple(use for use in self.supplied if use.digest == member.digest)
            settle_on(conn, self.store, page, prior=prior)


def require_sink_members_on(conn: Connection, *, run_id: str, effect_id: str, ordinal: int | None = None) -> None:
    """Member state updates and idempotent retries must retain their confirmed payloads."""
    r, m = runs_table.c, sink_effect_members_table.c
    run = conn.execute(select(r.payload_mode, r.payload_namespace).where(r.run_id == run_id)).one()
    if run.payload_mode == PayloadRunMode.AUDIT_ONLY:
        return
    if run.payload_mode != PayloadRunMode.RUNNABLE:
        raise AuditIntegrityError("Sink effect requires a runnable payload namespace")
    query = select(m.ordinal, m.member_effect_id, m.payload_hash).where(m.effect_id == effect_id, m.run_id == run_id)
    if ordinal is not None:
        query = query.where(m.ordinal == ordinal)
    digests: list[str] = []
    with conn.execute(query.order_by(m.ordinal).execution_options(yield_per=100)) as rows:
        for members in rows.partitions(100):
            prefixes = []
            facts: list[PayloadUse] = []
            for member in members:
                if ordinal is None and member.ordinal != len(digests):
                    raise AuditIntegrityError("Non-contiguous sink payload membership")
                key = _sink_key(effect_id, member.ordinal, member.member_effect_id)
                prefix = site_prefix(run_id=run_id, table="sink_effect_members", durable_key=key)
                prefixes.append(prefix)
                facts.extend(
                    site_uses(
                        namespace=run.payload_namespace,
                        run_id=run_id,
                        prefix=prefix,
                        direct=(("payload_hash", member.payload_hash),),
                        manifest=DependencyManifest(),
                    )
                )
                digests.append(member.payload_hash)
            require_sites_on(conn, namespace=run.payload_namespace, run_id=run_id, prefixes=prefixes, facts=facts)
    if not digests:
        raise AuditIntegrityError("Missing sink payload membership")
    if ordinal is None:
        effect = sink_effects_table.c
        group_hash = conn.scalar(select(effect.group_payload_hash).where(effect.run_id == run_id, effect.effect_id == effect_id))
        if stable_hash({"schema": "sink-effect-group-payload-v1", "payload": digests}) != group_hash:
            raise AuditIntegrityError("Sink payload membership differs from the committed group")


def hold_sink_member(store: RunPayloadStore, member: SinkEffectMemberRecord) -> None:
    """Check the exact member, its group and the file under the current worker."""
    require_no_active_transaction(store.db.engine)
    if store.run_id != member.run_id:
        raise AuditIntegrityError("Sink member belongs to another payload store")
    m = sink_effect_members_table.c
    with store.db.read_only_connection() as conn:
        found = conn.scalar(
            select(m.member_effect_id).where(
                m.effect_id == member.effect_id,
                m.ordinal == member.ordinal,
                m.run_id == member.run_id,
                m.token_id == member.token_id,
                m.sink_node_id == member.sink_node_id,
                m.role == member.role.value,
                m.row_id == member.row_id,
                m.payload_hash == member.payload_hash,
                m.member_effect_id == member.member_effect_id,
            )
        )
        if found is None:
            raise AuditIntegrityError("Sink payload no longer matches the original member")
        require_sink_members_on(conn, run_id=store.run_id, effect_id=member.effect_id)
    store.verify((member.payload_hash,))


@dataclass(frozen=True, slots=True)
class BarrierRead:
    """Re-derive downstream dependencies from the decoded envelope before any continuation."""

    store: RunPayloadStore
    row_id: str
    node_id: str
    prefix: str
    digest: str

    def require_dependencies(self, row: PipelineRow) -> None:
        plan = self.store.dependencies
        if plan is None:
            raise AuditIntegrityError("Barrier recovery requires a compiled payload dependency plan")
        manifest = plan.classify(row, node_id=self.node_id, after_node=True)
        with self.store.db.read_only_connection() as conn:
            accepted = settled_on(
                conn, self.store, row_id=self.row_id, manifest=manifest, prefix=self.prefix, direct=(("token_data_ref", self.digest),)
            )
        self.store.verify(accepted.digests)


def require_barrier_tokens_on(
    conn: Connection, run_id: str, expected: Mapping[str, tuple[str, str]], *, effect_id: str | None = None, merged: bool
) -> None:
    """Check one barrier result or one page of merged replay tokens and their ordered parent receipts."""
    t, r, n = tokens_table.c, rows_table.c, nodes_table.c
    tokens = {
        row.token_id: row
        for row in conn.execute(
            select(t.token_id, t.row_id, t.join_group_id, t.step_in_pipeline, t.token_data_ref, n.determinism)
            .join_from(tokens_table, rows_table, (t.row_id == r.row_id) & (t.run_id == r.run_id))
            .join(nodes_table, (r.source_node_id == n.node_id) & (r.run_id == n.run_id))
            .where(t.run_id == run_id, t.token_id.in_(tuple(expected)))
        )
    }
    if tokens.keys() != expected.keys() or any(
        (row.join_group_id is not None) != merged or row.token_data_ref != expected[key][1] for key, row in tokens.items()
    ):
        raise AuditIntegrityError("Barrier token differs from the recorded result")
    _validate_node_determinism_values(tuple(row.determinism for row in tokens.values()), run_id=run_id)
    if not merged:
        return

    e, m = coalesce_effects_table.c, coalesce_effect_members_table.c
    query = (
        select(coalesce_effects_table, m.ordinal, m.parent_token_id)
        .join_from(coalesce_effects_table, coalesce_effect_members_table, (m.run_id == e.run_id) & (m.effect_id == e.effect_id))
        .where(e.run_id == run_id, e.status == "completed", e.result_token_id.in_(tuple(expected)))
        .order_by(e.result_token_id, m.ordinal)
    )
    if effect_id is not None:
        query = query.where(e.effect_id == effect_id)
    for token_id, group in groupby(conn.execute(query), key=lambda row: row.result_token_id):
        token = tokens.pop(token_id)
        node_id, digest = expected[token_id]
        parents: list[str] = []
        for effect in group:
            if effect.ordinal != len(parents):
                raise AuditIntegrityError("Incomplete coalesce parent sequence")
            parents.append(effect.parent_token_id)
            if (
                not token.join_group_id
                or effect.coalesce_node_id != node_id
                or effect.row_id != token.row_id
                or effect.result_join_group_id != token.join_group_id
                or effect.expected_token_data_ref != digest
                or effect.step_in_pipeline != token.step_in_pipeline
            ):
                raise AuditIntegrityError("Coalesce receipt differs from its result token")
        require_coalesce_hashes(tuple(parents), token.step_in_pipeline, digest, effect.parent_set_hash, effect.effect_hash)
    if tokens:
        raise AuditIntegrityError("Missing completed coalesce receipt or members")


def hold_barrier_output(
    store: RunPayloadStore,
    *,
    node_id: str,
    digest: str,
    aggregation_slot: tuple[str, int] | None = None,
    token_id: str | None = None,
    coalesce_effect_id: str | None = None,
) -> BarrierRead:
    """Reopen one aggregation output or child under the replacement leader's authority."""
    require_no_active_transaction(store.db.engine)
    with store.db.read_only_connection() as conn:
        if token_id is not None and aggregation_slot is None:
            table, key = "tokens", token_id
            member_token_id = token_id
            require_barrier_tokens_on(
                conn, store.run_id, {token_id: (node_id, digest)}, effect_id=coalesce_effect_id, merged=coalesce_effect_id is not None
            )
        elif aggregation_slot is not None and token_id is None and coalesce_effect_id is None:
            batch_id, ordinal = aggregation_slot
            output, batch = aggregation_result_outputs_table.c, batches_table.c
            header, member = aggregation_results_table.c, aggregation_result_members_table.c
            actual = conn.execute(
                select(output.token_data_ref, func.coalesce(header.expansion_parent_token_id, member.token_id).label("token_id"))
                .join_from(
                    aggregation_result_outputs_table, batches_table, (output.batch_id == batch.batch_id) & (output.run_id == batch.run_id)
                )
                .join(aggregation_results_table, (output.batch_id == header.batch_id) & (output.run_id == header.run_id))
                .outerjoin(aggregation_result_members_table, (output.batch_id == member.batch_id) & (output.ordinal == member.ordinal))
                .where(
                    output.batch_id == batch_id,
                    output.ordinal == ordinal,
                    output.run_id == store.run_id,
                    batch.aggregation_node_id == node_id,
                )
            ).one_or_none()
            if actual is None or actual.token_data_ref != digest:
                raise AuditIntegrityError("Aggregation output differs from its committed slot")
            member_token_id = actual.token_id
            table, key = "aggregation_result_outputs", canonical_json(aggregation_slot)
        else:
            raise AuditIntegrityError("Expected one exact barrier result owner")
        (row_id,) = _token_rows_on(conn, store.run_id, (member_token_id,))
        prefix = site_prefix(run_id=store.run_id, table=table, durable_key=key)
        require_direct_on(conn, store, prefix, "token_data_ref", digest)
    return BarrierRead(store, row_id, node_id, prefix, digest)
