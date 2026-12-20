"""Exact payload ownership for aggregation outputs and recoverable sink members."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_identity import HolderKey, PayloadAssociation, PayloadHolderKind, PayloadRunMode
from elspeth.core.landscape.execution.node_payloads import node_writer
from elspeth.core.landscape.schema import (
    aggregation_result_outputs_table,
    aggregation_results_table,
    payload_obligations_table,
    runs_table,
    sink_effect_members_table,
    sink_effects_table,
)
from elspeth.core.payload_ledger.provisioning import PARENT_NAMESPACE
from elspeth.core.payload_ledger.publication import (
    PayloadObligation,
    PayloadPublicationDiscrepancy,
    PublicationReceipt,
    matches_publication_on,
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
    holds: dict[str, JournalHold]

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


def _require_sink_role(conn: Connection, holder: HolderKey, *, effect_id: str, ordinal: int, member_id: str | None, digest: str) -> int:
    """Validate the original role and incarnation without granting a new read or publication."""
    key = _sink_key(effect_id, ordinal, member_id)
    identity = stable_hash((holder.holder_id, "sink_effect_members", key))
    o = payload_obligations_table.c
    role = conn.execute(select(o.incarnation, o.attempt_id).where(o.publication_id == identity, o.sha256 == digest)).one_or_none()
    if role is None:
        raise PayloadPublicationDiscrepancy("Missing sink member payload obligation")
    receipt = PublicationReceipt(
        identity,
        PARENT_NAMESPACE,
        holder,
        f"sink_effect_members:{identity}",
        "sink_effect_members",
        key,
        (PayloadObligation(digest, role.incarnation, role.attempt_id, False),),
        (PayloadAssociation("payload_hash", digest, False),),
        None,
    )
    if not matches_publication_on(conn, receipt):
        raise PayloadPublicationDiscrepancy("Sink member does not match its prior payload publication")
    return receipt.obligations[0].incarnation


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
    with conn.execute(query.order_by(m.ordinal).execution_options(yield_per=100)) as rows:
        for member in rows:
            if ordinal is None and member.ordinal != len(digests):
                raise PayloadPublicationDiscrepancy("Non-contiguous sink payload membership")
            _require_sink_role(
                conn, holder, effect_id=effect_id, ordinal=member.ordinal, member_id=member.member_effect_id, digest=member.payload_hash
            )
            digests.append(member.payload_hash)
    if not digests:
        raise PayloadPublicationDiscrepancy("Missing sink payload membership")
    if ordinal is None:
        effect = sink_effects_table.c
        group_hash = conn.scalar(select(effect.group_payload_hash).where(effect.run_id == run_id, effect.effect_id == effect_id))
        if stable_hash({"schema": "sink-effect-group-payload-v1", "payload": digests}) != group_hash:
            raise PayloadPublicationDiscrepancy("Sink payload membership differs from the committed group")


def hold_sink_member(store: RunPayloadStore, member: SinkEffectMemberRecord) -> None:
    """A replacement worker must acquire its own hold on the exact prior member."""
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
