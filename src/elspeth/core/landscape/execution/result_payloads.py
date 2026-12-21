"""Exact payload ownership for aggregation outputs and recoverable sink members."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_identity import HolderKey, PayloadAssociation, PayloadHolderKind, PayloadRunMode
from elspeth.core.landscape.execution.node_payloads import node_writer
from elspeth.core.landscape.reproducibility import _REPLAY_ONLY_DETERMINISM, _validate_node_determinism_values
from elspeth.core.landscape.schema import (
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
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore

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


def prepare_aggregation(
    db: LandscapeDB,
    store: PayloadStore | None,
    token: CoordinationToken,
    *,
    batch_id: str,
    node_id: str,
    rows: tuple[PipelineRow, ...],
    payloads: tuple[bytes, ...],
    refs: tuple[str, ...],
) -> tuple[RunPayloadPublication, ...]:
    """Acquire before the owner fence. A retry may adopt but never replace its original bytes."""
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

    prepared = []
    for ordinal, (row, content, ref) in enumerate(zip(rows, payloads, refs, strict=True)):
        key = canonical_json((batch_id, ordinal))
        identity = stable_hash((token.run_id, "aggregation_result_outputs", key))
        manifest = writer.require_runnable(
            writer.dependencies.classify(row, node_id=node_id, after_node=True),
            owner_table="aggregation_result_outputs",
            owner_key=key,
            envelope_sha256=ref,
        )
        if not replay and writer.store(content) != ref:
            raise AuditIntegrityError("aggregation result payload store violated its SHA-256 content-address contract")
        roles = (
            PayloadAssociation("token_data_ref", ref, False),
            *(PayloadAssociation(m.location, m.sha256, True) for m in manifest.entries),
        )
        prepared.append(
            writer.prepare(
                roles,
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
        holds: dict[str, JournalHold] = {}
        for member in request.members:
            digest = member.payload_hash
            if digest not in holds:
                supplied = () if digest in existing else (canonical_json(deep_thaw(member.row)).encode("utf-8"),)
                holds[digest] = writer.journal_hold(refs=(digest,), supplied=supplied)
        return cls(writer, holds)

    def publish_on(self, conn: Connection, *, effect_id: str, ordinal: int, member_id: str | None, digest: str, prior: bool) -> None:
        key = _sink_key(effect_id, ordinal, member_id)
        identity = stable_hash((self.store.run_id, "sink_effect_members", key))
        evidence = self.store.prepare(
            (PayloadAssociation("payload_hash", digest, False),),
            hold=self.holds[digest],
            owner_table="sink_effect_members",
            owner_key=key,
            publication_id=identity,
            operation_id=f"sink_effect_members:{identity}",
        )
        if prior:
            evidence.require_prior_on(conn)
        else:
            evidence.publish_on(conn)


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
    node_id: str
    fields: tuple[PayloadAssociation, ...]
    dependencies: tuple[PayloadObligation, ...]

    def require_dependencies(self, row: PipelineRow) -> None:
        plan = self.store.dependencies
        if plan is None:
            raise AuditIntegrityError("Barrier recovery requires a compiled payload dependency plan")
        manifest = plan.classify(row, node_id=self.node_id, after_node=True).require_runnable()
        expected = {PayloadAssociation(entry.location, entry.sha256, True) for entry in manifest.entries}
        if set(self.fields) != expected:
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
            critical = _barrier_token_on(
                conn, store, node_id=node_id, token_id=token_id, digest=digest, coalesce_effect_id=coalesce_effect_id
            )
        elif aggregation_slot is not None and token_id is None and coalesce_effect_id is None:
            batch_id, ordinal = aggregation_slot
            output, batch = aggregation_result_outputs_table.c, batches_table.c
            actual = conn.scalar(
                select(output.token_data_ref)
                .join_from(
                    aggregation_result_outputs_table, batches_table, (output.batch_id == batch.batch_id) & (output.run_id == batch.run_id)
                )
                .where(
                    output.batch_id == batch_id,
                    output.ordinal == ordinal,
                    output.run_id == store.run_id,
                    batch.aggregation_node_id == node_id,
                )
            )
            if actual != digest:
                raise PayloadPublicationDiscrepancy("Aggregation output differs from its committed slot")
            table, key = "aggregation_result_outputs", canonical_json(aggregation_slot)
            critical = False
        else:
            raise PayloadPublicationDiscrepancy("Expected one exact barrier result owner")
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
    return BarrierRead(store, node_id, fields, tuple(member for member in members if member.sha256 != digest))
