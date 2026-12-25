"""Atomic reservation of durable sink effects and replacing-target streams."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Column, Row, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.audit import SinkEffect
from elspeth.contracts.audit_export import C, H, final_manifest_identity_payload, hash_final_manifest_identity_payload
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.enums import NodeStateStatus, RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    AuditExportSignedManifestInput,
    AuditExportSigningMode,
    SinkEffectInputKind,
    SinkEffectMember,
    SinkEffectReservationRequest,
    SinkEffectState,
)
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.execution.result_payloads import SinkMemberPayload, SinkPayloads
from elspeth.core.landscape.execution.sink_effect_identity import EMPTY_TARGET_JSON
from elspeth.core.landscape.model_loaders import SinkEffectLoader
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import (
    audit_export_snapshots_table,
    node_states_table,
    operations_table,
    rows_table,
    runs_table,
    sink_effect_export_snapshots_table,
    sink_effect_members_table,
    sink_effect_streams_table,
    sink_effects_table,
    tokens_table,
)

if TYPE_CHECKING:
    from elspeth.contracts.payload_store import PayloadStore


_LOWER_HEX_64: Final = re.compile(r"[0-9a-f]{64}\Z")

# IN-clause chunk size for token-id reads — stays under SQLite's default
# 999 bound-parameter ceiling with headroom for the fixed predicates
# (same convention as node_states.py and data_flow/outcomes.py).
_TOKEN_ID_CHUNK_SIZE = 500


@dataclass(frozen=True, slots=True)
class SinkEffectReservationResult:
    """Partition of requested work after one atomic reservation attempt."""

    finalized_effect_ids: Sequence[str]
    open_effect_ids: Sequence[str]
    new_effect: SinkEffect | None

    def __post_init__(self) -> None:
        finalized = tuple(self.finalized_effect_ids)
        opened = tuple(self.open_effect_ids)
        if any(_LOWER_HEX_64.fullmatch(effect_id) is None for effect_id in (*finalized, *opened)):
            raise ValueError("reservation result effect IDs must be lowercase SHA-256 digests")
        if set(finalized) & set(opened):
            raise ValueError("reservation result cannot classify one effect as both finalized and open")
        object.__setattr__(self, "finalized_effect_ids", finalized)
        object.__setattr__(self, "open_effect_ids", opened)
        freeze_fields(self, "finalized_effect_ids", "open_effect_ids")


@dataclass(frozen=True, slots=True)
class _EffectIdentity:
    effect_id: str
    artifact_id: str
    artifact_idempotency_key: str
    stream_id: str
    membership_or_manifest_hash: str
    group_payload_hash: str
    members: tuple[SinkEffectMember, ...]


@dataclass(frozen=True, slots=True)
class _PipelineWitness:
    state_ids_by_token: Mapping[str, str]

    def __post_init__(self) -> None:
        freeze_fields(self, "state_ids_by_token")


def _member_payloads(bindings: Iterable[Row[Any]]) -> list[SinkMemberPayload]:
    return [SinkMemberPayload(row.effect_id, row.ordinal, row.member_effect_id, row.payload_hash) for row in bindings]


def _labeled_hash(tag: str, payload: object) -> str:
    return sha256(canonical_json({"payload": payload, "schema": tag}).encode("utf-8")).hexdigest()


def _derived_ids(effect_id: str, member_count: int) -> tuple[str, str, tuple[str, ...]]:
    artifact_id = _labeled_hash("sink-effect-artifact-v1", {"effect_id": effect_id})
    idempotency_key = _labeled_hash("sink-effect-artifact-idempotency-v1", {"effect_id": effect_id})
    member_ids = tuple(
        _labeled_hash("sink-effect-member-v1", {"effect_id": effect_id, "ordinal": ordinal}) for ordinal in range(member_count)
    )
    return artifact_id, idempotency_key, member_ids


def _pipeline_identity(request: SinkEffectReservationRequest, members: Sequence[SinkEffectMember]) -> _EffectIdentity:
    dense = tuple(replace(member, ordinal=ordinal, member_effect_id=None) for ordinal, member in enumerate(members))
    membership = [
        {
            "ingest_sequence": member.ingest_sequence,
            "lineage_hash": member.lineage_hash,
            "ordinal": member.ordinal,
            "payload_hash": member.payload_hash,
            "pending_identity_hash": member.pending_identity_hash,
            "primary_effect_id": member.primary_effect_id,
            "row_id": member.row_id,
            "token_id": member.token_id,
        }
        for member in dense
    ]
    limits = {"depth": 256, "evidence_bytes": 64 * 1024, "nodes_per_member": 4_096, "parents": 1_024}
    membership_hash = _labeled_hash("sink-effect-membership-v1", membership)
    group_payload_hash = _labeled_hash("sink-effect-group-payload-v1", [member.payload_hash for member in dense])
    effect_id = _labeled_hash(
        "sink-effect-pipeline-v1",
        {
            "config_hash": request.config_hash,
            "input_kind": request.input_kind.value,
            "limits": limits,
            "membership": membership,
            "protocol_version": SINK_EFFECT_PROTOCOL_VERSION,
            "requested_target_hash": request.requested_target_hash,
            "role": request.role.value,
            "run_id": request.run_id,
            "sink_node_id": request.sink_node_id,
        },
    )
    stream_id = _labeled_hash(
        "sink-effect-stream-v1",
        {
            "requested_target_hash": request.requested_target_hash,
            "run_id": request.run_id,
            "sink_node_id": request.sink_node_id,
        },
    )
    artifact_id, idempotency_key, member_ids = _derived_ids(effect_id, len(dense))
    bound = tuple(replace(member, member_effect_id=member_ids[member.ordinal]) for member in dense)
    return _EffectIdentity(
        effect_id=effect_id,
        artifact_id=artifact_id,
        artifact_idempotency_key=idempotency_key,
        stream_id=stream_id,
        membership_or_manifest_hash=membership_hash,
        group_payload_hash=group_payload_hash,
        members=bound,
    )


def _export_identity(request: SinkEffectReservationRequest, snapshot: Row[Any]) -> _EffectIdentity:
    descriptor = AuditExportSignedManifestInput(
        content_ref=snapshot.signed_manifest_ref,
        content_hash=snapshot.signed_manifest_hash,
        size_bytes=snapshot.signed_manifest_size_bytes,
        manifest_schema=snapshot.signed_manifest_schema,
        derivation_version=snapshot.derivation_version,
        signature_algorithm=AuditExportSigningMode(snapshot.signing_mode),
        signature_key_id=snapshot.signer_key_id,
        record_chain_algorithm=snapshot.record_chain_algorithm,
        final_hash=snapshot.final_hash,
        signature=snapshot.signature_hex,
    )
    final_manifest_hash = hash_final_manifest_identity_payload(final_manifest_identity_payload(descriptor))
    effect_payload = {
        "export_format": snapshot.export_format,
        "final_manifest_identity_hash": final_manifest_hash,
        "input_kind": request.input_kind.value,
        "manifest_hash": snapshot.manifest_hash,
        "protocol_version": SINK_EFFECT_PROTOCOL_VERSION,
        "registry_key_hash": snapshot.registry_key_hash,
        "role": request.role.value,
        "serialization_version": snapshot.serialization_version,
        "signer_key_id": snapshot.signer_key_id,
        "signing_mode": snapshot.signing_mode,
        "sink_node_id": request.sink_node_id,
        "snapshot_hash": snapshot.snapshot_hash,
        "snapshot_id": snapshot.snapshot_id,
        "source_run_id": snapshot.source_run_id,
        "target_config_hash": request.config_hash,
    }
    effect_id = H(C("sink-effect-audit-export-effect-v1", effect_payload))
    stream_id = _labeled_hash(
        "sink-effect-stream-v1",
        {
            "requested_target_hash": request.requested_target_hash,
            "run_id": request.run_id,
            "sink_node_id": request.sink_node_id,
        },
    )
    artifact_id, idempotency_key, _member_ids = _derived_ids(effect_id, 0)
    return _EffectIdentity(
        effect_id=effect_id,
        artifact_id=artifact_id,
        artifact_idempotency_key=idempotency_key,
        stream_id=stream_id,
        membership_or_manifest_hash=snapshot.manifest_hash,
        group_payload_hash=snapshot.snapshot_hash,
        members=(),
    )


def _effect_row_values(
    conn: Connection,
    request: SinkEffectReservationRequest,
    identity: _EffectIdentity,
    *,
    stream_id: str | None,
    stream_sequence: int | None,
    predecessor_effect_id: str | None,
) -> dict[str, object]:
    """Build the reserved effect's row, stamped from Landscape database time.

    The clock read lives here rather than beside the INSERT: ADR-047 keeps
    the authority decision at the boundary that makes it, and leaves the
    writer with no clock of its own to get wrong.
    """
    timestamp = read_landscape_transaction_time(conn)
    primary_effect_ids = {member.primary_effect_id for member in identity.members if member.primary_effect_id is not None}
    common_primary_effect_id = next(iter(primary_effect_ids)) if len(primary_effect_ids) == 1 else None
    return {
        "effect_id": identity.effect_id,
        "run_id": request.run_id,
        "sink_node_id": request.sink_node_id,
        "role": request.role.value,
        "state": SinkEffectState.RESERVED.value,
        "protocol_version": SINK_EFFECT_PROTOCOL_VERSION,
        "input_kind": request.input_kind.value,
        "required_member_ordinal": 0 if request.input_kind is SinkEffectInputKind.PIPELINE_MEMBERS else None,
        "required_snapshot_slot": 0 if request.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT else None,
        "config_hash": request.config_hash,
        "membership_or_manifest_hash": identity.membership_or_manifest_hash,
        "group_payload_hash": identity.group_payload_hash,
        "artifact_id": identity.artifact_id,
        "artifact_idempotency_key": identity.artifact_idempotency_key,
        "target_json": EMPTY_TARGET_JSON,
        "inspection_mode": None,
        "inspection_attempt_id": None,
        "plan_json": None,
        "plan_hash": None,
        "descriptor_mode": None,
        "expected_descriptor_hash": None,
        "precondition_hash": None,
        "prepared_at": None,
        "lease_owner": None,
        "generation": 0,
        "lease_expires_at": None,
        "lease_heartbeat_at": None,
        "reconcile_kind": None,
        "reconcile_evidence_hash": None,
        "result_descriptor_hash": None,
        "publication_performed": None,
        "publication_evidence_kind": None,
        "primary_effect_id": common_primary_effect_id,
        "stream_id": stream_id,
        "stream_sequence": stream_sequence,
        "predecessor_effect_id": predecessor_effect_id,
        "created_at": timestamp,
        "updated_at": timestamp,
        "finalized_at": None,
    }


def _unsupported_backend(conn: Connection) -> RuntimeError:
    return RuntimeError(f"unsupported Landscape backend {conn.dialect.name!r}")


class SinkEffectReservation:
    """Token-first transaction coordinator for sink-effect reservation."""

    def __init__(self, db: LandscapeDB, *, effect_loader: SinkEffectLoader, payload_store: PayloadStore | None = None) -> None:
        self._db = db
        self._effect_loader = effect_loader
        self._payload_store = payload_store

    def reserve(
        self,
        request: SinkEffectReservationRequest,
        *,
        coordination_token: CoordinationToken,
    ) -> SinkEffectReservationResult:
        """Reserve under the run's current leader token (ADR-048).

        The request names the run its members belong to and the token proves
        leadership of exactly one run; they must agree, and the fence is the
        first statement of the reservation transaction so a deposed leader
        reserves nothing.
        """
        if type(request) is not SinkEffectReservationRequest:
            raise TypeError("request must be exact SinkEffectReservationRequest")
        if request.run_id != coordination_token.run_id:
            raise ValueError("sink effect reservation request names a different run than the coordination token")
        if request.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            return self._reserve_export(request, coordination_token=coordination_token)

        witness = self._resolve_pipeline_witness(request)
        with self._db.read_only_connection() as conn:
            prior = self._member_bindings(conn, request, tuple(witness.state_ids_by_token))
            self._validate_existing_members(request, prior)
        payloads = SinkPayloads.acquire(
            self._db,
            self._payload_store,
            coordination_token,
            request,
            existing=frozenset(row.payload_hash for row in prior.values()),
        )
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="reserve",
        ) as conn:
            self._lock_and_validate_pipeline_witness(conn, request, witness)
            return self._reserve_pipeline_locked(conn, request, coordination_token=coordination_token, payloads=payloads)

    def _resolve_pipeline_witness(self, request: SinkEffectReservationRequest) -> _PipelineWitness:
        token_ids = tuple(member.token_id for member in request.members)
        with self._db.read_only_connection() as conn:
            token_rows = self._token_rows_with_ingest_sequence(conn, token_ids)
            self._validate_token_rows(request, token_rows)
            state_ids = self._current_state_ids(conn, request, token_ids)
        return _PipelineWitness(state_ids_by_token=state_ids)

    def _lock_and_validate_pipeline_witness(
        self,
        conn: Connection,
        request: SinkEffectReservationRequest,
        witness: _PipelineWitness,
    ) -> None:
        # Run-first ordering matches fenced finalization (run row, then token
        # rows). A shared row lock keeps independent reservations concurrent
        # while conflicting with finalization's status UPDATE. If reservation
        # wins, finalization subsequently observes and fails its open
        # operation. If finalization wins, this fresh locked read sees the
        # terminal status and refuses before any effect mutation.
        # The audit-export reservation arm is intentionally separate: exports
        # may be reserved for terminal source runs and have no pipeline token
        # custody to close.
        run_status = conn.execute(
            select(runs_table.c.status).where(runs_table.c.run_id == request.run_id).with_for_update(read=True, of=runs_table)
        ).scalar_one_or_none()
        if run_status is None:
            raise ValueError("sink effect run does not exist")
        if run_status != RunStatus.RUNNING.value:
            raise ValueError(f"cannot reserve a pipeline sink effect for terminal run status {run_status!r}")

        pid = self._backend_pid(conn)
        token_ids = tuple(sorted(member.token_id for member in request.members))
        self._lock_in_order(conn, tokens_table.c.token_id, token_ids, what="member token")
        for locked_count, token_id in enumerate(token_ids, start=1):
            self._after_token_lock(pid, locked_count, token_id)

        token_rows = self._token_rows_with_ingest_sequence(conn, token_ids)
        self._validate_token_rows(request, token_rows)

        state_ids = tuple(sorted(set(witness.state_ids_by_token.values())))
        states = node_states_table.c
        locked_states = self._lock_in_order(
            conn, states.state_id, state_ids, states.token_id, states.run_id, states.node_id, states.input_hash, what="current state"
        )
        for locked_count, state_id in enumerate(state_ids, start=1):
            self._after_state_lock(pid, locked_count, state_id)

        current = self._current_state_ids(conn, request, token_ids)
        if current != witness.state_ids_by_token:
            raise ValueError("sink effect current-state witness changed during reservation")
        member_by_token = {member.token_id: member for member in request.members}
        for row in locked_states:
            if row.token_id not in member_by_token:
                raise ValueError("sink effect current-state witness is divergent")
            member = member_by_token[row.token_id]
            if row.run_id != request.run_id or row.node_id != request.sink_node_id or row.input_hash != member.payload_hash:
                raise ValueError("sink effect current-state witness is divergent")
        self._after_witness_locks(pid, token_ids, state_ids)

    @staticmethod
    def _lock_in_order(conn: Connection, key: Column[str], ids: Sequence[str], *facts: Column[str], what: str) -> list[Row[Any]]:
        """Lock the rows of these ascending ids in that order, a page at a time, and read the facts of each locked row.

        PostgreSQL locks the rows of one statement in the order it returns
        them, so the order is that of a statement for each row. The outcome
        and finalization owners lock their token pages with the same ORDER BY.
        """
        locked: list[Row[Any]] = []
        for offset in range(0, len(ids), _TOKEN_ID_CHUNK_SIZE):
            page = tuple(ids[offset : offset + _TOKEN_ID_CHUNK_SIZE])
            rows = conn.execute(select(key, *facts).where(key.in_(page)).order_by(key).with_for_update()).all()
            missing = sorted(set(page) - {row[0] for row in rows})
            if missing:
                raise ValueError(f"sink effect {what} {missing[0]!r} disappeared")
            locked.extend(rows)
        return locked

    @staticmethod
    def _token_rows_with_ingest_sequence(conn: Connection, token_ids: Sequence[str]) -> list[Row[Any]]:
        """Read token/row identity in ascending-offset chunks so a large
        flush cannot exceed a dialect bound-parameter ceiling."""
        token_rows: list[Row[Any]] = []
        for offset in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = tuple(token_ids[offset : offset + _TOKEN_ID_CHUNK_SIZE])
            token_rows.extend(
                conn.execute(
                    select(
                        tokens_table.c.token_id,
                        tokens_table.c.row_id,
                        tokens_table.c.run_id,
                        rows_table.c.ingest_sequence,
                    )
                    .join(rows_table, rows_table.c.row_id == tokens_table.c.row_id)
                    .where(tokens_table.c.token_id.in_(chunk))
                ).fetchall()
            )
        return token_rows

    def _current_state_ids(
        self,
        conn: Connection,
        request: SinkEffectReservationRequest,
        token_ids: Sequence[str],
    ) -> dict[str, str]:
        ids = tuple(token_ids)
        rows: list[Row[Any]] = []
        for offset in range(0, len(ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = ids[offset : offset + _TOKEN_ID_CHUNK_SIZE]
            rows.extend(
                conn.execute(
                    select(
                        node_states_table.c.state_id,
                        node_states_table.c.token_id,
                        node_states_table.c.input_hash,
                        node_states_table.c.status,
                    )
                    .where(
                        checked_only(node_states_table.c.run_id == request.run_id),
                        node_states_table.c.node_id == request.sink_node_id,
                        node_states_table.c.token_id.in_(chunk),
                    )
                    .order_by(
                        node_states_table.c.token_id,
                        node_states_table.c.attempt.desc(),
                        node_states_table.c.started_at.desc(),
                        node_states_table.c.state_id.desc(),
                    )
                ).fetchall()
            )
        current: dict[str, str] = {}
        member_by_token = {member.token_id: member for member in request.members}
        for row in rows:
            if row.token_id in current:
                continue
            if row.status != NodeStateStatus.OPEN.value and not self._has_finalized_binding(conn, request, row.token_id):
                raise ValueError(f"sink effect member {row.token_id!r} latest sink-node state must be open")
            member = member_by_token[row.token_id]
            if row.input_hash != member.payload_hash:
                raise ValueError(f"sink effect member {row.token_id!r} payload is divergent from its current state")
            current[row.token_id] = row.state_id
        missing = sorted(set(token_ids) - set(current))
        if missing:
            raise ValueError(f"sink effect members have no current sink-node state: {missing!r}")
        return current

    @staticmethod
    def _has_finalized_binding(conn: Connection, request: SinkEffectReservationRequest, token_id: str) -> bool:
        state = conn.scalar(
            select(sink_effects_table.c.state)
            .join(sink_effect_members_table, sink_effect_members_table.c.effect_id == sink_effects_table.c.effect_id)
            .where(
                sink_effect_members_table.c.run_id == request.run_id,
                sink_effect_members_table.c.sink_node_id == request.sink_node_id,
                sink_effect_members_table.c.role == request.role.value,
                sink_effect_members_table.c.token_id == token_id,
            )
        )
        return state == SinkEffectState.FINALIZED.value

    @staticmethod
    def _validate_token_rows(request: SinkEffectReservationRequest, rows: Sequence[Row[Any]]) -> None:
        by_token = {row.token_id: row for row in rows}
        missing = sorted({member.token_id for member in request.members} - set(by_token))
        if missing:
            raise ValueError(f"sink effect member tokens are missing: {missing!r}")
        for member in request.members:
            row = by_token[member.token_id]
            if row.run_id != request.run_id or row.row_id != member.row_id or row.ingest_sequence != member.ingest_sequence:
                raise ValueError(f"sink effect member {member.token_id!r} row/run identity is divergent")

    def _reserve_pipeline_locked(
        self,
        conn: Connection,
        request: SinkEffectReservationRequest,
        *,
        coordination_token: CoordinationToken,
        payloads: SinkPayloads | None,
    ) -> SinkEffectReservationResult:
        token_ids = tuple(member.token_id for member in request.members)
        bindings = self._member_bindings(conn, request, token_ids)
        unbound = tuple(member for member in request.members if member.token_id not in bindings)
        existing_effect_ids = tuple(sorted({row.effect_id for row in bindings.values()}))

        expected_stream_id = _pipeline_identity(request, request.members[:1]).stream_id
        optimistic_effects = self._effect_rows(conn, existing_effect_ids, lock=False)
        self._validate_existing_stream_shape(request, optimistic_effects, expected_stream_id)
        stream = self._lock_stream(
            conn,
            request,
            expected_stream_id,
            create=bool(unbound) and request.replacing_target,
        )
        effects = self._effect_rows(conn, existing_effect_ids, lock=True)
        self._validate_existing_stream_shape(request, effects, expected_stream_id)

        # Re-read after the complete mutable lock set and exact-compare every
        # durable member field. Membership is never rewritten to fit rebatching.
        bindings = self._member_bindings(conn, request, token_ids)
        self._validate_existing_members(request, bindings)
        if payloads is not None:
            payloads.publish_on(conn, _member_payloads(bindings.values()), prior=True)
        unbound = tuple(member for member in request.members if member.token_id not in bindings)
        finalized, opened = self._partition_effects(effects)
        if not unbound:
            return SinkEffectReservationResult(finalized, opened, None)

        identity = _pipeline_identity(request, unbound)
        sequence: int | None = None
        predecessor: str | None = None
        if request.replacing_target:
            if stream is None:
                raise ValueError("replacing sink effect stream disappeared")
            sequence = stream.next_sequence
            predecessor = stream.tail_effect_id

        inserted, effect = self._insert_or_compare_effect(
            conn,
            request,
            identity,
            stream_id=expected_stream_id if request.replacing_target else None,
            stream_sequence=sequence,
            predecessor_effect_id=predecessor,
            coordination_token=coordination_token,
        )
        if not inserted:
            # Token locks make this reachable only after an independently
            # committed exact winner. Treat it as existing open/final work.
            if payloads is not None:
                winners = self._member_bindings(conn, request, tuple(member.token_id for member in unbound))
                self._validate_existing_members(request, winners)
                if len(winners) != len(unbound) or any(row.effect_id != effect.effect_id for row in winners.values()):
                    raise AuditIntegrityError("Missing sink payload membership for a committed winner")
                payloads.publish_on(conn, _member_payloads(winners.values()), prior=True)
            category = (effect.effect_id,)
            if effect.state is SinkEffectState.FINALIZED:
                return SinkEffectReservationResult(tuple(sorted(set(finalized) | set(category))), opened, None)
            return SinkEffectReservationResult(finalized, tuple(sorted(set(opened) | set(category))), None)

        self._insert_members(conn, request, identity)
        self._insert_or_compare_operation(conn, request, effect)
        if payloads is not None:
            payloads.publish_on(
                conn,
                [
                    SinkMemberPayload(effect.effect_id, member.ordinal, member.member_effect_id, member.payload_hash)
                    for member in identity.members
                ],
                prior=False,
            )
        if stream is not None:
            assert sequence is not None
            result = conn.execute(
                sink_effect_streams_table.update()
                .where(
                    sink_effect_streams_table.c.stream_id == stream.stream_id,
                    sink_effect_streams_table.c.next_sequence == sequence,
                    sink_effect_streams_table.c.tail_effect_id.is_(predecessor)
                    if predecessor is None
                    else sink_effect_streams_table.c.tail_effect_id == predecessor,
                )
                .values(next_sequence=sequence + 1, tail_effect_id=effect.effect_id)
            )
            if result.rowcount != 1:
                raise ValueError("sink effect stream tail changed during reservation")
        return SinkEffectReservationResult(finalized, opened, effect)

    def _optimistic_export_snapshot(self, request: SinkEffectReservationRequest) -> Row[Any]:
        """Read and validate the snapshot registry winner before the fenced transaction opens."""
        with self._db.read_only_connection() as conn:
            optimistic = conn.execute(
                select(audit_export_snapshots_table).where(audit_export_snapshots_table.c.snapshot_id == request.audit_export_snapshot_id)
            ).fetchone()
        if optimistic is None:
            raise ValueError("audit export snapshot does not exist")
        self._validate_export_snapshot(request, optimistic)
        return optimistic

    def _reserve_export(
        self,
        request: SinkEffectReservationRequest,
        *,
        coordination_token: CoordinationToken,
    ) -> SinkEffectReservationResult:
        assert request.audit_export_snapshot_id is not None
        optimistic_values = dict(self._optimistic_export_snapshot(request)._mapping)

        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="reserve",
        ) as conn:
            locked_run = conn.execute(
                select(runs_table.c.run_id).where(runs_table.c.run_id == request.run_id).with_for_update(of=runs_table)
            ).fetchone()
            if locked_run is None:
                raise ValueError("audit export source run does not exist")
            snapshot = conn.execute(
                select(audit_export_snapshots_table).where(audit_export_snapshots_table.c.snapshot_id == request.audit_export_snapshot_id)
            ).fetchone()
            if snapshot is None or dict(snapshot._mapping) != optimistic_values:
                raise ValueError("audit export snapshot registry winner is divergent")
            self._validate_export_snapshot(request, snapshot)
            identity = _export_identity(request, snapshot)
            existing_effects = conn.execute(
                select(sink_effects_table).where(
                    sink_effects_table.c.run_id == request.run_id,
                    sink_effects_table.c.input_kind == SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT.value,
                )
            ).fetchall()
            if any(effect.effect_id != identity.effect_id for effect in existing_effects):
                raise ValueError("audit export target identity differs from the existing durable effect for this run")
            self._validate_existing_stream_shape(request, existing_effects, identity.stream_id)
            stream = self._lock_stream(
                conn,
                request,
                identity.stream_id,
                create=request.replacing_target and not existing_effects,
            )
            sequence = stream.next_sequence if stream is not None else None
            predecessor = stream.tail_effect_id if stream is not None else None
            if existing_effects:
                # A retry compares against the position allocated to the
                # immutable winner, not the stream's next vacant position.
                # The source-run lock serializes export reservation and the
                # exact identity/stream checks above protect this reuse.
                sequence = existing_effects[0].stream_sequence
                predecessor = existing_effects[0].predecessor_effect_id
                if stream is not None:
                    assert sequence is not None
                    if stream.next_sequence != sequence + 1 or stream.tail_effect_id != identity.effect_id:
                        raise ValueError("audit export stream position disagrees with its durable effect winner")
                    if sequence > 0:
                        predecessor_sequence = conn.execute(
                            select(sink_effects_table.c.stream_sequence).where(
                                sink_effects_table.c.effect_id == predecessor,
                                sink_effects_table.c.stream_id == stream.stream_id,
                            )
                        ).scalar_one_or_none()
                        if predecessor_sequence != sequence - 1:
                            raise ValueError("audit export stream predecessor disagrees with its durable effect winner")
            inserted, effect = self._insert_or_compare_effect(
                conn,
                request,
                identity,
                stream_id=identity.stream_id if request.replacing_target else None,
                stream_sequence=sequence,
                predecessor_effect_id=predecessor,
                coordination_token=coordination_token,
            )
            self._insert_or_compare_export_association(conn, effect.effect_id, request.audit_export_snapshot_id)
            self._insert_or_compare_operation(conn, request, effect)
            if inserted and stream is not None:
                assert sequence is not None
                result = conn.execute(
                    sink_effect_streams_table.update()
                    .where(
                        sink_effect_streams_table.c.stream_id == stream.stream_id,
                        sink_effect_streams_table.c.next_sequence == sequence,
                        sink_effect_streams_table.c.tail_effect_id.is_(predecessor)
                        if predecessor is None
                        else sink_effect_streams_table.c.tail_effect_id == predecessor,
                    )
                    .values(next_sequence=sequence + 1, tail_effect_id=effect.effect_id)
                )
                if result.rowcount != 1:
                    raise ValueError("audit export stream tail changed during reservation")
            if inserted:
                return SinkEffectReservationResult((), (), effect)
            if effect.state is SinkEffectState.FINALIZED:
                return SinkEffectReservationResult((effect.effect_id,), (), None)
            return SinkEffectReservationResult((), (effect.effect_id,), None)

    @staticmethod
    def _validate_export_snapshot(request: SinkEffectReservationRequest, snapshot: Row[Any]) -> None:
        if snapshot.source_run_id != request.run_id:
            raise ValueError("audit export snapshot belongs to a different run")
        if snapshot.snapshot_id != request.audit_export_snapshot_id:
            raise ValueError("audit export snapshot registry winner identity is divergent")
        # Constructing the descriptor validates the immutable manifest/signing
        # cross-map before any stream/effect mutation.
        _export_identity(request, snapshot)

    def _lock_stream(
        self,
        conn: Connection,
        request: SinkEffectReservationRequest,
        stream_id: str,
        *,
        create: bool,
    ) -> Row[Any] | None:
        """Lock the one stream of this output in this run.

        The stream orders every effect that replaces the output's target,
        whatever role its rows have. An output that is both a normal target
        and another output's fallback has one file, so each effect must
        build on the last one of either role; the role is recorded on the
        effect and on its members.
        """
        if not request.replacing_target:
            return None
        if create:
            # Conflict-safe on the stream's natural key: a concurrent creator
            # of the same target stream wins by identity, and the locked read
            # below binds this reservation to whichever row won. Each table's
            # insert is written out per dialect so the statement names its
            # table (the fencing gate classifies DML by the table it binds).
            values = {
                "stream_id": stream_id,
                "run_id": request.run_id,
                "sink_node_id": request.sink_node_id,
                "requested_target_hash": request.requested_target_hash,
                "resolved_target": None,
                "next_sequence": 0,
                "tail_effect_id": None,
                "head_effect_id": None,
                "head_descriptor_hash": None,
            }
            natural_key = ["run_id", "sink_node_id", "requested_target_hash"]
            if conn.dialect.name == "sqlite":
                conn.execute(sqlite_insert(sink_effect_streams_table).values(**values).on_conflict_do_nothing(index_elements=natural_key))
            elif conn.dialect.name == "postgresql":
                conn.execute(
                    postgresql_insert(sink_effect_streams_table).values(**values).on_conflict_do_nothing(index_elements=natural_key)
                )
            else:  # pragma: no cover - dialect gate
                raise _unsupported_backend(conn)
        row = conn.execute(
            select(sink_effect_streams_table)
            .where(
                sink_effect_streams_table.c.run_id == request.run_id,
                sink_effect_streams_table.c.sink_node_id == request.sink_node_id,
                sink_effect_streams_table.c.requested_target_hash == request.requested_target_hash,
            )
            .with_for_update()
        ).fetchone()
        if row is None:
            raise ValueError("replacing sink effect stream is missing")
        if row.stream_id != stream_id:
            raise ValueError("replacing sink effect stream winner is divergent")
        return row

    @staticmethod
    def _member_bindings(
        conn: Connection,
        request: SinkEffectReservationRequest,
        token_ids: Sequence[str],
    ) -> dict[str, Row[Any]]:
        ids = tuple(token_ids)
        rows: list[Row[Any]] = []
        for offset in range(0, len(ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = ids[offset : offset + _TOKEN_ID_CHUNK_SIZE]
            rows.extend(
                conn.execute(
                    select(sink_effect_members_table).where(
                        sink_effect_members_table.c.run_id == request.run_id,
                        sink_effect_members_table.c.sink_node_id == request.sink_node_id,
                        sink_effect_members_table.c.role == request.role.value,
                        sink_effect_members_table.c.token_id.in_(chunk),
                    )
                ).fetchall()
            )
        return {row.token_id: row for row in rows}

    @staticmethod
    def _validate_existing_members(request: SinkEffectReservationRequest, bindings: Mapping[str, Row[Any]]) -> None:
        for member in request.members:
            if member.token_id not in bindings:
                continue
            row = bindings[member.token_id]
            membership_fields = (
                (row.run_id, request.run_id),
                (row.sink_node_id, request.sink_node_id),
                (row.role, request.role.value),
                (row.input_kind, SinkEffectInputKind.PIPELINE_MEMBERS.value),
                (row.token_id, member.token_id),
                (row.row_id, member.row_id),
                (row.ingest_sequence, member.ingest_sequence),
                (row.lineage_json, member.lineage_json),
                (row.lineage_hash, member.lineage_hash),
                (row.payload_hash, member.payload_hash),
                (row.primary_effect_id, member.primary_effect_id),
            )
            if any(observed != expected for observed, expected in membership_fields):
                raise ValueError(f"sink effect member {member.token_id!r} has divergent immutable membership")

    @staticmethod
    def _effect_rows(conn: Connection, effect_ids: Sequence[str], *, lock: bool) -> tuple[Row[Any], ...]:
        if not effect_ids:
            return ()
        # The requested tokens may carry bindings to any number of earlier
        # effects, so the read runs in ascending chunks of the shared bind
        # budget; ascending order keeps the effect_id lock order when locking.
        statement = select(sink_effects_table).order_by(sink_effects_table.c.effect_id)
        if lock:
            statement = statement.with_for_update()
        rows = tuple(
            row
            for chunk in bind_budget_chunks(sorted(effect_ids))
            for row in conn.execute(statement.where(sink_effects_table.c.effect_id.in_(chunk))).fetchall()
        )
        if len(rows) != len(effect_ids):
            raise ValueError("sink effect membership references a missing effect")
        return rows

    @staticmethod
    def _validate_existing_stream_shape(
        request: SinkEffectReservationRequest,
        effects: Sequence[Row[Any]],
        expected_stream_id: str,
    ) -> None:
        for effect in effects:
            if request.replacing_target:
                if effect.stream_id != expected_stream_id:
                    raise ValueError("existing sink effect has divergent replacing-target stream membership")
            elif effect.stream_id is not None:
                raise ValueError("existing sink effect is stream-bound but request is not replacing")

    @staticmethod
    def _partition_effects(effects: Sequence[Row[Any]]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        finalized = tuple(sorted(row.effect_id for row in effects if row.state == SinkEffectState.FINALIZED.value))
        opened = tuple(sorted(row.effect_id for row in effects if row.state != SinkEffectState.FINALIZED.value))
        return finalized, opened

    def _insert_or_compare_effect(
        self,
        conn: Connection,
        request: SinkEffectReservationRequest,
        identity: _EffectIdentity,
        *,
        stream_id: str | None,
        stream_sequence: int | None,
        predecessor_effect_id: str | None,
        coordination_token: CoordinationToken,
    ) -> tuple[bool, SinkEffect]:
        if request.run_id != coordination_token.run_id:
            # ADR-048 §2: the token proves leadership of ONE run; reserving an
            # effect for another run is a cross-run write, refused before the
            # INSERT rather than after it.
            raise ValueError(f"sink effect reservation names run {request.run_id!r}, not the coordination token's run")
        values = _effect_row_values(
            conn,
            request,
            identity,
            stream_id=stream_id,
            stream_sequence=stream_sequence,
            predecessor_effect_id=predecessor_effect_id,
        )
        if conn.dialect.name == "sqlite":
            inserted = (
                conn.execute(
                    sqlite_insert(sink_effects_table)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=["effect_id"])
                    .returning(sink_effects_table.c.effect_id)
                ).fetchone()
                is not None
            )
        elif conn.dialect.name == "postgresql":
            inserted = (
                conn.execute(
                    postgresql_insert(sink_effects_table)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=["effect_id"])
                    .returning(sink_effects_table.c.effect_id)
                ).fetchone()
                is not None
            )
        else:  # pragma: no cover - dialect gate
            raise _unsupported_backend(conn)
        row = conn.execute(
            select(sink_effects_table).where(sink_effects_table.c.effect_id == identity.effect_id).with_for_update()
        ).fetchone()
        if row is None:
            raise ValueError("sink effect winner disappeared")
        immutable_fields = (
            (row.run_id, request.run_id),
            (row.sink_node_id, request.sink_node_id),
            (row.role, request.role.value),
            (row.protocol_version, SINK_EFFECT_PROTOCOL_VERSION),
            (row.input_kind, request.input_kind.value),
            (row.required_member_ordinal, values["required_member_ordinal"]),
            (row.required_snapshot_slot, values["required_snapshot_slot"]),
            (row.config_hash, request.config_hash),
            (row.membership_or_manifest_hash, identity.membership_or_manifest_hash),
            (row.group_payload_hash, identity.group_payload_hash),
            (row.artifact_id, identity.artifact_id),
            (row.artifact_idempotency_key, identity.artifact_idempotency_key),
            (row.primary_effect_id, values["primary_effect_id"]),
            (row.stream_id, values["stream_id"]),
            (row.stream_sequence, values["stream_sequence"]),
            (row.predecessor_effect_id, values["predecessor_effect_id"]),
        )
        if any(observed != expected for observed, expected in immutable_fields):
            raise ValueError("sink effect identity winner is divergent")
        if inserted and row.target_json != EMPTY_TARGET_JSON:
            raise ValueError("new sink effect did not preserve its empty target sentinel")
        return inserted, self._effect_loader.load(row)

    @staticmethod
    def _insert_members(conn: Connection, request: SinkEffectReservationRequest, identity: _EffectIdentity) -> None:
        """Insert every member of a NEW effect in one statement.

        The effect row was inserted by this same transaction under the token
        and stream locks, so no member row can exist yet; a uniqueness
        collision is the same integrity failure the per-member conflict-safe
        insert used to report, not a rival to defer to.
        """
        if not identity.members:
            return
        rows = [
            {
                "effect_id": identity.effect_id,
                "input_kind": request.input_kind.value,
                "ordinal": member.ordinal,
                "run_id": request.run_id,
                "sink_node_id": request.sink_node_id,
                "role": request.role.value,
                "token_id": member.token_id,
                "row_id": member.row_id,
                "ingest_sequence": member.ingest_sequence,
                "lineage_json": member.lineage_json,
                "lineage_hash": member.lineage_hash,
                "payload_hash": member.payload_hash,
                "primary_effect_id": member.primary_effect_id,
                "prepared_disposition": None,
                "reason_hash": None,
                "member_effect_id": member.member_effect_id,
                "member_state": None,
                "descriptor_hash": None,
                "evidence_hash": None,
            }
            for member in identity.members
        ]
        try:
            returned = conn.execute(sink_effect_members_table.insert().returning(sink_effect_members_table), rows).mappings().all()
        except IntegrityError as exc:
            raise ValueError("sink effect member winner already exists during new reservation") from exc
        recorded = (
            conn.execute(
                select(sink_effect_members_table)
                .where(sink_effect_members_table.c.effect_id == identity.effect_id)
                .order_by(sink_effect_members_table.c.ordinal)
                .limit(len(rows) + 1)
            )
            .mappings()
            .all()
        )
        if sorted((dict(row) for row in returned), key=lambda row: row["ordinal"]) != rows or [dict(row) for row in recorded] != rows:
            raise AuditIntegrityError("Stored sink member payload or identity differs from its intended role")

    @staticmethod
    def _insert_or_compare_export_association(conn: Connection, effect_id: str, snapshot_id: str) -> None:
        values = {
            "effect_id": effect_id,
            "input_kind": SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT.value,
            "slot": 0,
            "snapshot_id": snapshot_id,
        }
        if conn.dialect.name == "sqlite":
            conn.execute(
                sqlite_insert(sink_effect_export_snapshots_table)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["effect_id", "slot"])
            )
        elif conn.dialect.name == "postgresql":
            conn.execute(
                postgresql_insert(sink_effect_export_snapshots_table)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["effect_id", "slot"])
            )
        else:  # pragma: no cover - dialect gate
            raise _unsupported_backend(conn)
        row = conn.execute(
            select(sink_effect_export_snapshots_table).where(
                sink_effect_export_snapshots_table.c.effect_id == effect_id,
                sink_effect_export_snapshots_table.c.slot == 0,
            )
        ).fetchone()
        if row is None or row.input_kind != SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT.value or row.snapshot_id != snapshot_id:
            raise ValueError("audit export effect snapshot association winner is divergent")

    @staticmethod
    def _insert_or_compare_operation(conn: Connection, request: SinkEffectReservationRequest, effect: SinkEffect) -> None:
        operation_id = _labeled_hash("sink-effect-operation-v1", {"effect_id": effect.effect_id})
        values = {
            "operation_id": operation_id,
            "run_id": request.run_id,
            "node_id": request.sink_node_id,
            "operation_type": "sink_write",
            "sink_effect_id": effect.effect_id,
            "started_at": effect.created_at,
            "completed_at": None,
            "status": "open",
            "input_data_ref": None,
            "input_data_hash": None,
            "output_data_ref": None,
            "output_data_hash": None,
            "error_message": None,
            "duration_ms": None,
        }
        if conn.dialect.name == "sqlite":
            conn.execute(sqlite_insert(operations_table).values(**values).on_conflict_do_nothing(index_elements=["sink_effect_id"]))
        elif conn.dialect.name == "postgresql":
            conn.execute(postgresql_insert(operations_table).values(**values).on_conflict_do_nothing(index_elements=["sink_effect_id"]))
        else:  # pragma: no cover - dialect gate
            raise _unsupported_backend(conn)
        row = conn.execute(select(operations_table).where(operations_table.c.sink_effect_id == effect.effect_id)).fetchone()
        if (
            row is None
            or row.operation_id != operation_id
            or row.run_id != request.run_id
            or row.node_id != request.sink_node_id
            or row.operation_type != "sink_write"
        ):
            raise ValueError("sink effect operation winner is divergent")

    @staticmethod
    def _backend_pid(conn: Connection) -> int:
        if conn.dialect.name == "postgresql":
            return int(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
        return 0

    def _after_token_lock(self, _pid: int, _locked_count: int, _token_id: str) -> None:
        """Deterministic contention seam; production implementation is inert."""

    def _after_state_lock(self, _pid: int, _locked_count: int, _state_id: str) -> None:
        """Deterministic contention seam; production implementation is inert."""

    def _after_witness_locks(self, _pid: int, _token_ids: tuple[str, ...], _state_ids: tuple[str, ...]) -> None:
        """Proof seam reached only after the complete ordered witness set."""


__all__ = [
    "SinkEffectReservation",
    "SinkEffectReservationRequest",
    "SinkEffectReservationResult",
]
