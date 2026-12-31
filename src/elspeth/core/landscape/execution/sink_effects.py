"""Public repository for durable sink-effect reservation and reads."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from elspeth.contracts.audit import SinkEffect, SinkEffectAttempt, SinkEffectMemberRecord, SinkEffectStream
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import TerminalPath
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effect_timing import MemberCallTiming
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptRefusal,
    SinkEffectAttemptRequest,
    SinkEffectAttemptResult,
    SinkEffectCommitResult,
    SinkEffectFinalizationResult,
    SinkEffectFinalizeRequest,
    SinkEffectInputKind,
    SinkEffectLease,
    SinkEffectMember,
    SinkEffectPlan,
    SinkEffectReconcileResult,
    SinkEffectReservationRequest,
    SinkEffectResponseLostCause,
    SinkEffectRole,
    SinkEffectState,
)
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_chain import decode_sink_effect_plan
from elspeth.core.landscape.execution.sink_effect_finalization import (
    SinkEffectFinalization,
)
from elspeth.core.landscape.execution.sink_effect_lifecycle import (
    SinkEffectLifecycle,
)
from elspeth.core.landscape.execution.sink_effect_reservation import (
    SinkEffectReservation,
    SinkEffectReservationResult,
)
from elspeth.core.landscape.model_loaders import (
    SinkEffectAttemptLoader,
    SinkEffectLoader,
    SinkEffectMemberLoader,
    SinkEffectStreamLoader,
)
from elspeth.core.landscape.schema import (
    sink_effect_attempts_table,
    sink_effect_members_table,
    sink_effect_streams_table,
    sink_effects_table,
)

if TYPE_CHECKING:
    from elspeth.contracts.payload_store import PayloadStore


class SinkEffectRepository:
    """Typed persistence surface for the sink-effect aggregate.

    Every mutation verb takes ``*, coordination_token: CoordinationToken`` —
    the run's current leader token — and fences on it before its first
    payload statement (ADR-048). The run a verb acts on is the token's run:
    ``reserve`` refuses a request naming another run, and every effect-keyed
    verb refuses an effect that belongs to another run.
    """

    def __init__(
        self,
        db: LandscapeDB,
        ops: DatabaseOps,
        *,
        effect_loader: SinkEffectLoader,
        member_loader: SinkEffectMemberLoader,
        stream_loader: SinkEffectStreamLoader,
        payload_store: PayloadStore | None = None,
    ) -> None:
        self._ops = ops
        self._effect_loader = effect_loader
        self._member_loader = member_loader
        self._stream_loader = stream_loader
        self._attempt_loader = SinkEffectAttemptLoader()
        self._reservation = SinkEffectReservation(db, effect_loader=effect_loader, payload_store=payload_store)
        self._lifecycle = SinkEffectLifecycle(db, effect_loader=effect_loader)
        self._finalization = SinkEffectFinalization(db, ops, effect_loader=effect_loader)
        # Coordinators share only verified, uniform routes of finalized effects, never per-row data.
        self.recent_uniform_paths: deque[tuple[str, TerminalPath]] = deque(maxlen=64)

    def reserve(
        self,
        request: SinkEffectReservationRequest | None = None,
        *,
        coordination_token: CoordinationToken,
        sink_node_id: str | None = None,
        role: SinkEffectRole | None = None,
        input_kind: SinkEffectInputKind | None = None,
        requested_target_hash: str | None = None,
        members: Sequence[SinkEffectMember] = (),
        audit_export_snapshot_id: str | None = None,
        config_hash: str | None = None,
        replacing_target: bool = False,
        primary_effect_id: str | None = None,
    ) -> SinkEffectReservationResult:
        """Reserve from an exact request or the equivalent explicit fields.

        The run is ``coordination_token.run_id`` (ADR-048 §2): the explicit
        arm builds its request from it, and a request arm naming another run
        is refused by the reservation.
        """
        if request is not None:
            if (
                any(
                    value is not None
                    for value in (sink_node_id, role, input_kind, requested_target_hash, audit_export_snapshot_id, config_hash)
                )
                or members
                or replacing_target
                or primary_effect_id is not None
            ):
                raise TypeError("request cannot be combined with reservation keyword fields")
            return self._reservation.reserve(request, coordination_token=coordination_token)
        if None in (sink_node_id, role, input_kind, requested_target_hash, config_hash):
            raise TypeError("explicit reservation requires node, role, input kind, target hash, and config hash")
        assert sink_node_id is not None
        assert role is not None
        assert input_kind is not None
        assert requested_target_hash is not None
        assert config_hash is not None
        built = SinkEffectReservationRequest(
            run_id=coordination_token.run_id,
            sink_node_id=sink_node_id,
            role=role,
            input_kind=input_kind,
            requested_target_hash=requested_target_hash,
            members=tuple(members),
            audit_export_snapshot_id=audit_export_snapshot_id,
            config_hash=config_hash,
            replacing_target=replacing_target,
            primary_effect_id=primary_effect_id,
        )
        return self._reservation.reserve(built, coordination_token=coordination_token)

    def get_effect(self, effect_id: str) -> SinkEffect | None:
        row = self._ops.execute_fetchone(select(sink_effects_table).where(sink_effects_table.c.effect_id == effect_id))
        return None if row is None else self._effect_loader.load(row)

    def claim_preparation(
        self,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        return self._lifecycle.claim_preparation(effect_id, owner=owner, ttl=ttl, coordination_token=coordination_token)

    def complete_plan(
        self,
        effect_id: str,
        plan: SinkEffectPlan,
        *,
        claim: SinkEffectLease,
        coordination_token: CoordinationToken,
    ) -> SinkEffect:
        return self._lifecycle.complete_plan(effect_id, plan, claim=claim, coordination_token=coordination_token)

    def acquire_lease(
        self,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        return self._lifecycle.acquire_lease(effect_id, owner=owner, ttl=ttl, coordination_token=coordination_token)

    def heartbeat_lease(
        self,
        effect_id: str,
        *,
        owner: str,
        generation: int,
        ttl: timedelta,
        coordination_token: CoordinationToken,
        retry: bool = False,
    ) -> SinkEffectLease:
        return self._lifecycle.heartbeat_lease(
            effect_id,
            owner=owner,
            generation=generation,
            ttl=ttl,
            coordination_token=coordination_token,
            retry=retry,
        )

    def reopen_plan(self, effect_id: str, *, lease: SinkEffectLease, coordination_token: CoordinationToken) -> SinkEffect:
        return self._lifecycle.reopen_plan(effect_id, lease=lease, coordination_token=coordination_token)

    def published_before(self, effect_id: str, *, predecessor_effect_id: str | None) -> ArtifactDescriptor | None:
        """Return what the latest earlier effect that published left at the target; None if none of them did."""
        return self._lifecycle.published_before(effect_id, predecessor_effect_id=predecessor_effect_id)

    def takeover_expired(
        self,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        return self._lifecycle.takeover_expired(effect_id, owner=owner, ttl=ttl, coordination_token=coordination_token)

    def lease_validity_seconds(self, effect_id: str) -> float | None:
        return self._lifecycle.lease_validity_seconds(effect_id)

    def begin_attempt(
        self, request: SinkEffectAttemptRequest | SinkEffectAttempt, *, coordination_token: CoordinationToken
    ) -> SinkEffectAttempt:
        return self._lifecycle.begin_attempt(request, coordination_token=coordination_token)

    def get_attempts(self, effect_id: str) -> tuple[SinkEffectAttempt, ...]:
        return self._lifecycle.get_attempts(effect_id)

    def record_attempt_result(
        self,
        result: SinkEffectAttemptResult | SinkEffectAttemptRefusal,
        *,
        coordination_token: CoordinationToken,
        late_return: SinkEffectAttempt | None = None,
    ) -> SinkEffectAttempt:
        return self._lifecycle.record_attempt_result(result, coordination_token=coordination_token, late_return=late_return)

    def complete_member_result(
        self,
        attempt_id: str,
        result: SinkEffectCommitResult | SinkEffectReconcileResult,
        *,
        lease: SinkEffectLease,
        coordination_token: CoordinationToken,
    ) -> None:
        self._lifecycle.complete_member_result(attempt_id, result, lease=lease, coordination_token=coordination_token)

    def mark_response_lost(
        self,
        attempt_id: str,
        *,
        recovery_lease: SinkEffectLease | None = None,
        coordination_token: CoordinationToken,
        cause: SinkEffectResponseLostCause = SinkEffectResponseLostCause.UNRECORDED,
        refusal_type: str | None = None,
        member_timing: MemberCallTiming | None = None,
    ) -> SinkEffectAttempt:
        return self._lifecycle.mark_response_lost(
            attempt_id,
            recovery_lease=recovery_lease,
            coordination_token=coordination_token,
            cause=cause,
            refusal_type=refusal_type,
            member_timing=member_timing,
        )

    def finalize(self, request: SinkEffectFinalizeRequest, *, coordination_token: CoordinationToken) -> SinkEffectFinalizationResult:
        """Finalize one exact effect winner and all dependent audit state."""
        return self._finalization.finalize(request, coordination_token=coordination_token)

    def get_members(self, effect_id: str) -> tuple[SinkEffectMemberRecord, ...]:
        rows = self._ops.execute_fetchall(
            select(sink_effect_members_table)
            .where(sink_effect_members_table.c.effect_id == effect_id)
            .order_by(sink_effect_members_table.c.ordinal)
        )
        return tuple(self._member_loader.load(row) for row in rows)

    def get_members_for_tokens(
        self,
        *,
        run_id: str,
        sink_node_id: str,
        role: SinkEffectRole,
        token_ids: Sequence[str],
    ) -> tuple[SinkEffectMemberRecord, ...]:
        if type(role) is not SinkEffectRole:
            raise TypeError("role must be exact SinkEffectRole")
        requested = tuple(token_ids)
        if not requested:
            return ()
        # One sink write carries every pending token of that sink, so the token
        # set is data-sized: the read runs in chunks of the shared bind budget
        # through one read snapshot, then restores the (effect_id, ordinal) order.
        chunk_rows = self._ops.execute_fetchall_many(
            [
                select(sink_effect_members_table).where(
                    sink_effect_members_table.c.run_id == run_id,
                    sink_effect_members_table.c.sink_node_id == sink_node_id,
                    sink_effect_members_table.c.role == role.value,
                    sink_effect_members_table.c.token_id.in_(chunk),
                )
                for chunk in bind_budget_chunks(requested)
            ]
        )
        rows = sorted((row for chunk in chunk_rows for row in chunk), key=lambda row: (row.effect_id, row.ordinal))
        return tuple(self._member_loader.load(row) for row in rows)

    def first_publication(self, effect: SinkEffect, first: SinkEffectMember) -> SinkEffectPlan:
        """Look up the first accepted snapshot member by its unique binding.

        The snapshot already omits diverted rows. This point lookup also
        skips any number of leading effects that published nothing.
        """
        member = sink_effect_members_table.c
        published = sink_effects_table.c
        role = SinkEffectRole.PRIMARY if first.primary_effect_id is None else SinkEffectRole.FAILSINK
        row = self._ops.execute_fetchone(
            select(published.effect_id, published.plan_json, published.plan_hash, member.ordinal)
            .select_from(sink_effect_members_table.join(sink_effects_table, member.effect_id == published.effect_id))
            .where(
                member.run_id == effect.run_id,
                member.sink_node_id == effect.sink_node_id,
                member.role == role.value,
                member.token_id == first.token_id,
                member.prepared_disposition == "accepted",
                published.stream_id == effect.stream_id,
                published.run_id == effect.run_id,
                published.sink_node_id == effect.sink_node_id,
                published.role == role.value,
                published.state == SinkEffectState.FINALIZED.value,
                published.publication_performed.is_(True),
            )
        )
        if row is None:
            raise LandscapeRecordError("first accepted sink member has no finalized publication in its stream")
        plan = decode_sink_effect_plan(row.plan_json)
        if plan.effect_id != row.effect_id or plan.plan_hash != row.plan_hash or plan.input_kind is not effect.input_kind:
            raise LandscapeRecordError("first publication plan does not match its effect")
        return plan

    def get_stream(self, stream_id: str | None) -> SinkEffectStream | None:
        if stream_id is None:
            return None
        row = self._ops.execute_fetchone(select(sink_effect_streams_table).where(sink_effect_streams_table.c.stream_id == stream_id))
        return None if row is None else self._stream_loader.load(row)

    def get_streams_for_run(self, run_id: str) -> tuple[SinkEffectStream, ...]:
        """Return target streams in stable stream-ID order."""
        rows = self._ops.execute_fetchall(
            select(sink_effect_streams_table)
            .where(sink_effect_streams_table.c.run_id == run_id)
            .order_by(sink_effect_streams_table.c.stream_id)
        )
        return tuple(self._stream_loader.load(row) for row in rows)

    def get_effects_for_run(self, run_id: str) -> tuple[SinkEffect, ...]:
        """Return effects in stable stream/sequence/effect-ID order."""
        rows = self._ops.execute_fetchall(
            select(sink_effects_table)
            .where(sink_effects_table.c.run_id == run_id)
            .order_by(
                sink_effects_table.c.stream_id,
                sink_effects_table.c.stream_sequence,
                sink_effects_table.c.effect_id,
            )
        )
        return tuple(self._effect_loader.load(row) for row in rows)

    def get_open_pipeline_effects(self, run_id: str) -> tuple[SinkEffect, ...]:
        """Return the run's pipeline effects that are not finalized, in stream/sequence order."""
        rows = self._ops.execute_fetchall(
            select(sink_effects_table)
            .where(
                sink_effects_table.c.run_id == run_id,
                sink_effects_table.c.state.in_([state.value for state in SinkEffectState if state is not SinkEffectState.FINALIZED]),
                sink_effects_table.c.input_kind == SinkEffectInputKind.PIPELINE_MEMBERS.value,
            )
            .order_by(
                sink_effects_table.c.stream_id,
                sink_effects_table.c.stream_sequence,
                sink_effects_table.c.effect_id,
            )
        )
        return tuple(self._effect_loader.load(row) for row in rows)

    def get_members_for_run(self, run_id: str) -> tuple[SinkEffectMemberRecord, ...]:
        """Return all pipeline members in stable effect/ordinal order."""
        rows = self._ops.execute_fetchall(
            select(sink_effect_members_table)
            .where(sink_effect_members_table.c.run_id == run_id)
            .order_by(sink_effect_members_table.c.effect_id, sink_effect_members_table.c.ordinal)
        )
        return tuple(self._member_loader.load(row) for row in rows)

    def get_attempts_for_run(self, run_id: str) -> tuple[SinkEffectAttempt, ...]:
        """Return every call witness in stable per-effect call order."""
        rows = self._ops.execute_fetchall(
            select(sink_effect_attempts_table)
            .join(sink_effects_table, sink_effect_attempts_table.c.effect_id == sink_effects_table.c.effect_id)
            .where(sink_effects_table.c.run_id == run_id)
            .order_by(
                sink_effect_attempts_table.c.effect_id,
                sink_effect_attempts_table.c.started_at,
                sink_effect_attempts_table.c.attempt_id,
            )
        )
        return tuple(self._attempt_loader.load(row) for row in rows)


__all__ = ["SinkEffectRepository"]
