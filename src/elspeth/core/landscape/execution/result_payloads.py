"""Exact payload ownership for aggregation outputs and recoverable sink members."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import func, select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_identity import HolderKey, PayloadAssociation, PayloadHolderKind, PayloadRunMode
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.execution.node_payloads import node_writer
from elspeth.core.landscape.reproducibility import _REPLAY_ONLY_DETERMINISM, _validate_node_determinism_values
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_result_outputs_table,
    aggregation_results_table,
    batches_table,
    coalesce_effects_table,
    nodes_table,
    payload_associations_table,
    payload_obligations_table,
    rows_table,
    runs_table,
    sink_effect_members_table,
    sink_effects_table,
    tokens_table,
)
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.provisioning import PARENT_NAMESPACE
from elspeth.core.payload_ledger.publication import (
    PUBLICATION_RECEIPT_PAGE_SIZE,
    PayloadObligation,
    PayloadPublicationDiscrepancy,
    PublicationReceipt,
    matches_publication_page_on,
)
from elspeth.core.payload_ledger.row_references import RowReferences, require_dependency_roles_on
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore, publish_page_on, require_prior_page_on

if TYPE_CHECKING:
    from sqlalchemy import Connection

    from elspeth.contracts.audit import SinkEffectMemberRecord
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.schema_contract import PipelineRow
    from elspeth.contracts.sink_effects import SinkEffectReservationRequest
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.journal_payloads import JournalHold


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
) -> tuple[RunPayloadPublication, ...]:
    """Acquire before the owner fence. A retry may adopt but never replace its original bytes.

    ``token_ids`` names the member that each output continues or expands. The
    output's later tokens carry that member's row ID. ``batch_token_ids`` names
    every member when the outputs are made from the whole batch.
    """
    if not rows:
        return ()
    if store is None:
        raise AuditIntegrityError("aggregation result rows require a payload store")
    writer = _writer(db, store, token)
    if writer is None:
        if tuple(store.store(content) for content in payloads) != refs:
            raise AuditIntegrityError("aggregation result payload store violated its SHA-256 content-address contract")
        return ()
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
    prepared = []
    for ordinal, (row_id, row, content, ref) in enumerate(zip(row_ids, rows, payloads, refs, strict=True)):
        key = canonical_json((batch_id, ordinal))
        identity = stable_hash((token.run_id, "aggregation_result_outputs", key))
        manifest = writer.dependencies.classify(row, node_id=node_id, after_node=True)
        refused = partial(_refused_output, key, ref)
        writer.require_row_reads(manifest, owner_table="aggregation_result_outputs", refused=refused)
        if not replay and writer.store(content) != ref:
            raise AuditIntegrityError("aggregation result payload store violated its SHA-256 content-address contract")
        prepared.append(
            references[row_id].prepare(
                manifest,
                fields=(PayloadAssociation("token_data_ref", ref, False),),
                refused=refused,
                owner_table="aggregation_result_outputs",
                owner_key=key,
                publication_id=identity,
                operation_id=f"aggregation_result_outputs:{identity}",
            )
        )
    return tuple(prepared)


def _sink_key(effect_id: str, ordinal: int, member_id: str | None) -> str:
    expected = stable_hash({"schema": "sink-effect-member-v1", "payload": {"effect_id": effect_id, "ordinal": ordinal}})
    if member_id != expected:
        raise PayloadPublicationDiscrepancy("Sink payload lacks its exact member identity")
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
    holds: Mapping[str, JournalHold]

    def __post_init__(self) -> None:
        freeze_fields(self, "holds")

    @classmethod
    def acquire(
        cls,
        db: LandscapeDB,
        store: PayloadStore | None,
        token: CoordinationToken,
        request: SinkEffectReservationRequest,
        *,
        existing: frozenset[str],
    ) -> SinkPayloads | None:
        writer = _writer(db, store, token)
        if writer is None:
            return None
        rows = {member.payload_hash: member.row for member in request.members}
        holds = {digest: writer.journal_hold(refs=(digest,)) for digest in rows if digest in existing}
        # The bytes of one page at a time: an output write can hold every row of the run.
        for page in batched((digest for digest in rows if digest not in existing), PUBLICATION_RECEIPT_PAGE_SIZE, strict=False):
            holds.update(writer.journal_holds({digest: canonical_json(deep_thaw(rows[digest])).encode("utf-8") for digest in page}))
        return cls(writer, holds)

    def publish_on(self, conn: Connection, members: Sequence[SinkMemberPayload], *, prior: bool) -> None:
        """Publish every member of one reservation, or confirm the earlier publication of each when ``prior``."""
        for page in batched(members, PUBLICATION_RECEIPT_PAGE_SIZE, strict=False):
            evidence = tuple(self._prepare(member) for member in page)
            if prior:
                require_prior_page_on(conn, evidence)
            else:
                publish_page_on(conn, evidence)

    def _prepare(self, member: SinkMemberPayload) -> RunPayloadPublication:
        key = _sink_key(member.effect_id, member.ordinal, member.member_id)
        identity = stable_hash((self.store.run_id, "sink_effect_members", key))
        return self.store.prepare(
            (PayloadAssociation("payload_hash", member.digest, False),),
            hold=self.holds[member.digest],
            owner_table="sink_effect_members",
            owner_key=key,
            publication_id=identity,
            operation_id=f"sink_effect_members:{identity}",
        )


def _confirmed_members(
    conn: Connection, holder: HolderKey, table: str, key: str, fields: tuple[PayloadAssociation, ...]
) -> tuple[PayloadObligation, ...]:
    return _confirm_result_page(conn, holder, table, ((key, fields),))[0].obligations


def _confirm_result_page(
    conn: Connection, holder: HolderKey, table: str, page: tuple[tuple[str, tuple[PayloadAssociation, ...]], ...]
) -> tuple[PublicationReceipt, ...]:
    """Recover the original seals by publication, then verify every field against the durable owner."""
    identities = tuple(stable_hash((holder.holder_id, table, key)) for key, _ in page)
    critical = {
        identity: {field.sha256 for field in fields if field.critical} for identity, (_, fields) in zip(identities, page, strict=True)
    }
    originals: dict[str, list[PayloadObligation]] = {identity: [] for identity in identities}
    o = payload_obligations_table.c
    rows = conn.execute(
        select(o.publication_id, o.sha256, o.incarnation, o.attempt_id)
        .where(o.publication_id.in_(identities))
        .order_by(o.publication_id, o.sha256)
        .limit(sum(len(fields) for _, fields in page) + 1)
    )
    for row in rows:
        originals[row.publication_id].append(
            PayloadObligation(row.sha256, row.incarnation, row.attempt_id, row.sha256 in critical[row.publication_id])
        )
    receipts = []
    for identity, (key, fields) in zip(identities, page, strict=True):
        members = tuple(originals[identity])
        if {member.sha256 for member in members} != {field.sha256 for field in fields}:
            raise PayloadPublicationDiscrepancy("Missing or unexpected result payload obligation")
        receipts.append(
            PublicationReceipt(
                identity,
                PARENT_NAMESPACE,
                holder,
                f"{table}:{identity}",
                table,
                key,
                members,
                tuple(sorted(fields, key=lambda field: (field.field_name, field.sha256))),
                None,
            )
        )
    confirmed = tuple(receipts)
    if not matches_publication_page_on(conn, confirmed):
        raise PayloadPublicationDiscrepancy("Result does not match its prior payload publication")
    return confirmed


def _require_sink_role(conn: Connection, holder: HolderKey, *, effect_id: str, ordinal: int, member_id: str | None, digest: str) -> int:
    key = _sink_key(effect_id, ordinal, member_id)
    roles = (PayloadAssociation("payload_hash", digest, False),)
    return _confirmed_members(conn, holder, "sink_effect_members", key, roles)[0].incarnation


def require_sink_members_on(conn: Connection, *, run_id: str, effect_id: str, ordinal: int | None = None) -> None:
    """Member state updates and idempotent retries must retain their confirmed payloads."""
    r, m = runs_table.c, sink_effect_members_table.c
    run = conn.execute(select(r.payload_mode, r.payload_generation).where(r.run_id == run_id)).one()
    if run.payload_mode == PayloadRunMode.AUDIT_ONLY:
        return
    if run.payload_mode != PayloadRunMode.RUNNABLE:
        raise AuditIntegrityError("Sink effect requires a runnable payload generation")
    holder = HolderKey(PayloadHolderKind.RUN, run_id, run.payload_generation)
    query = select(m.ordinal, m.member_effect_id, m.payload_hash).where(m.effect_id == effect_id, m.run_id == run_id)
    if ordinal is not None:
        query = query.where(m.ordinal == ordinal)
    digests: list[str] = []
    with conn.execute(query.order_by(m.ordinal).execution_options(yield_per=PUBLICATION_RECEIPT_PAGE_SIZE)) as rows:
        for members in rows.partitions(PUBLICATION_RECEIPT_PAGE_SIZE):
            page = []
            for member in members:
                if ordinal is None and member.ordinal != len(digests):
                    raise PayloadPublicationDiscrepancy("Non-contiguous sink payload membership")
                key = _sink_key(effect_id, member.ordinal, member.member_effect_id)
                page.append((key, (PayloadAssociation("payload_hash", member.payload_hash, False),)))
                digests.append(member.payload_hash)
            _confirm_result_page(conn, holder, "sink_effect_members", tuple(page))
    if not digests:
        raise PayloadPublicationDiscrepancy("Missing sink payload membership")
    if ordinal is None:
        effect = sink_effects_table.c
        group_hash = conn.scalar(select(effect.group_payload_hash).where(effect.run_id == run_id, effect.effect_id == effect_id))
        if stable_hash({"schema": "sink-effect-group-payload-v1", "payload": digests}) != group_hash:
            raise PayloadPublicationDiscrepancy("Sink payload membership differs from the committed group")


def hold_sink_member(store: RunPayloadStore, member: SinkEffectMemberRecord) -> None:
    """A replacement worker must acquire its own hold on the exact prior member."""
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
            raise PayloadPublicationDiscrepancy("Sink payload no longer matches the original member")
        incarnation = _require_sink_role(
            conn,
            store.authority.holder,
            effect_id=member.effect_id,
            ordinal=member.ordinal,
            member_id=member.member_effect_id,
            digest=member.payload_hash,
        )
    store.require_current(member.payload_hash, incarnation=incarnation)


@dataclass(frozen=True, slots=True)
class BarrierRead:
    """Re-derive downstream dependencies from the decoded envelope before any continuation."""

    store: RunPayloadStore
    row_id: str
    node_id: str
    fields: tuple[PayloadAssociation, ...]
    dependencies: tuple[PayloadObligation, ...]

    def require_dependencies(self, row: PipelineRow) -> None:
        plan = self.store.dependencies
        if plan is None:
            raise AuditIntegrityError("Barrier recovery requires a compiled payload dependency plan")
        manifest = plan.classify(row, node_id=self.node_id, after_node=True)
        with self.store.db.read_only_connection() as conn:
            matches = require_dependency_roles_on(conn, self.store, row_id=self.row_id, manifest=manifest, published=self.fields)
        if not matches:
            raise PayloadPublicationDiscrepancy("Recovered barrier dependencies differ from their original publication")
        for member in self.dependencies:
            self.store.require_current(member.sha256, incarnation=member.incarnation)


def _barrier_token_on(
    conn: Connection, store: RunPayloadStore, *, node_id: str, token_id: str, digest: str, coalesce_effect_id: str | None
) -> bool:
    """Check the actual token, its source determinism and any independent coalesce receipt."""
    t, r, n = tokens_table.c, rows_table.c, nodes_table.c
    token = conn.execute(
        select(t.row_id, t.join_group_id, n.determinism)
        .join_from(tokens_table, rows_table, (t.row_id == r.row_id) & (t.run_id == r.run_id))
        .join(nodes_table, (r.source_node_id == n.node_id) & (r.run_id == n.run_id))
        .where(t.run_id == store.run_id, t.token_id == token_id, t.token_data_ref == digest)
    ).one_or_none()
    if token is None or (token.join_group_id is None) != (coalesce_effect_id is None):
        raise PayloadPublicationDiscrepancy("Barrier token differs from the recorded result")
    if coalesce_effect_id is not None:
        e = coalesce_effects_table.c
        effect = conn.scalar(
            select(e.effect_id).where(
                e.run_id == store.run_id,
                e.effect_id == coalesce_effect_id,
                e.coalesce_node_id == node_id,
                e.result_token_id == token_id,
                e.row_id == token.row_id,
                e.result_join_group_id == token.join_group_id,
                e.expected_token_data_ref == digest,
            )
        )
        if effect is None:
            raise PayloadPublicationDiscrepancy("Coalesce receipt differs from its result token")
        _confirmed_members(
            conn,
            store.authority.holder,
            "coalesce_effects",
            coalesce_effect_id,
            (PayloadAssociation("expected_token_data_ref", digest, False),),
        )
    return _validate_node_determinism_values((token.determinism,), run_id=store.run_id)[0] in _REPLAY_ONLY_DETERMINISM


def hold_barrier_output(
    store: RunPayloadStore,
    *,
    node_id: str,
    digest: str,
    aggregation_slot: tuple[str, int] | None = None,
    token_id: str | None = None,
    coalesce_effect_id: str | None = None,
) -> BarrierRead:
    """Reopen one aggregation output or child under the replacement leader's own verified hold."""
    require_no_active_transaction(store.db.engine)
    with store.db.read_only_connection() as conn:
        if token_id is not None and aggregation_slot is None:
            table, key = "tokens", token_id
            member_token_id = token_id
            critical = _barrier_token_on(
                conn, store, node_id=node_id, token_id=token_id, digest=digest, coalesce_effect_id=coalesce_effect_id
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
                raise PayloadPublicationDiscrepancy("Aggregation output differs from its committed slot")
            member_token_id = actual.token_id
            table, key = "aggregation_result_outputs", canonical_json(aggregation_slot)
            critical = False
        else:
            raise PayloadPublicationDiscrepancy("Expected one exact barrier result owner")
        (row_id,) = _token_rows_on(conn, store.run_id, (member_token_id,))
        identity = stable_hash((store.run_id, table, key))
        a = payload_associations_table.c
        routed = select(a.field_name, a.sha256).where(a.publication_id == identity, a.field_name != "token_data_ref")
        with conn.execute(routed.execution_options(yield_per=100)) as rows:
            fields = tuple(PayloadAssociation(name, ref, True) for name, ref in rows)
        members = _confirmed_members(
            conn, store.authority.holder, table, key, (PayloadAssociation("token_data_ref", digest, critical), *fields)
        )
    envelope = next(member for member in members if member.sha256 == digest)
    store.require_current(digest, incarnation=envelope.incarnation)
    return BarrierRead(store, row_id, node_id, fields, tuple(member for member in members if member.sha256 != digest))
