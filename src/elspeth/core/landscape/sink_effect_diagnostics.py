"""Credential-safe read model for sink-effect recovery diagnostics."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from sqlalchemy import select

from elspeth.contracts.audit import SinkEffect, SinkEffectAttempt, SinkEffectMemberRecord
from elspeth.contracts.export_records import (
    SinkEffectAttemptExportRecord,
    SinkEffectExportRecord,
    SinkEffectMemberExportRecord,
)
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectPlan,
    SinkEffectReconcileKind,
    SinkEffectReconcileResult,
    SinkEffectState,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.sink_effect_attempt_results import decode_sink_effect_returned_result
from elspeth.core.landscape.execution.sink_effect_chain import decode_sink_effect_plan
from elspeth.core.landscape.export_mappers import (
    sink_effect_attempt_to_export_record,
    sink_effect_member_to_export_record,
    sink_effect_to_export_record,
)
from elspeth.core.landscape.model_loaders import SinkEffectAttemptLoader, SinkEffectLoader, SinkEffectMemberLoader
from elspeth.core.landscape.schema import sink_effect_attempts_table, sink_effect_members_table, sink_effects_table


@dataclass(frozen=True, slots=True)
class SinkEffectRecoveryHistory:
    """Complete safe history for one effect and its external calls."""

    effect: SinkEffectExportRecord
    members: tuple[SinkEffectMemberExportRecord, ...]
    attempts: tuple[SinkEffectAttemptExportRecord, ...]
    member_progress: Mapping[str, int]
    response_lost_attempts: int
    operator_guidance: str

    def __post_init__(self) -> None:
        freeze_fields(self, "member_progress")


def load_sink_effect_recovery_history(db: LandscapeDB, effect_id: str) -> SinkEffectRecoveryHistory | None:
    """Load one effect without returning target, plan, or provider evidence bodies."""
    with db.read_only_connection() as conn:
        effect_row = conn.execute(select(sink_effects_table).where(sink_effects_table.c.effect_id == effect_id)).fetchone()
        if effect_row is None:
            return None
        member_rows = conn.execute(
            select(sink_effect_members_table)
            .where(sink_effect_members_table.c.effect_id == effect_id)
            .order_by(sink_effect_members_table.c.ordinal)
        ).fetchall()
        attempt_rows = conn.execute(
            select(sink_effect_attempts_table)
            .where(sink_effect_attempts_table.c.effect_id == effect_id)
            .order_by(sink_effect_attempts_table.c.started_at, sink_effect_attempts_table.c.attempt_id)
        ).fetchall()

    effect = SinkEffectLoader().load(effect_row)
    members = tuple(SinkEffectMemberLoader().load(row) for row in member_rows)
    attempts = tuple(SinkEffectAttemptLoader().load(row) for row in attempt_rows)
    member_progress: dict[str, int] = {}
    for member in members:
        state = "unprepared" if member.member_state is None else member.member_state.value
        if state not in member_progress:
            member_progress[state] = 0
        member_progress[state] += 1
    response_lost_attempts = sum(attempt.state.value == "response_lost" for attempt in attempts)

    if effect.state is SinkEffectState.IN_FLIGHT and any(reconcile_verdict(a) is SinkEffectReconcileKind.UNKNOWN for a in attempts):
        guidance = (
            "Do not retry publication speculatively. A person must check the uncertain rows at the target. "
            "A resume checks the target again and keeps confirmed writes."
        )
    elif response_lost_attempts or effect.state.value == "in_flight":
        guidance = (
            "Do not retry publication speculatively. Acquire recovery authority and reconcile the durable plan against the target first."
        )
    elif effect.state.value == "finalized":
        guidance = "The effect is finalized; use the exact artifact and publication evidence recorded here."
    else:
        guidance = "Continue the reserved effect through inspection, immutable planning, and fenced commit."

    return SinkEffectRecoveryHistory(
        effect=sink_effect_to_export_record(effect),
        members=tuple(sink_effect_member_to_export_record(member) for member in members),
        attempts=tuple(
            sink_effect_attempt_to_export_record(effect.run_id, attempt, attempt_index=index) for index, attempt in enumerate(attempts)
        ),
        member_progress=MappingProxyType(member_progress),
        response_lost_attempts=response_lost_attempts,
        operator_guidance=guidance,
    )


def reconcile_verdict(attempt: SinkEffectAttempt) -> SinkEffectReconcileKind | None:
    """What a reconciliation answered, or None for any other attempt."""
    if attempt.action is not SinkEffectAttemptAction.RECONCILE or attempt.state is not SinkEffectAttemptState.RETURNED:
        return None
    assert attempt.evidence_json is not None
    result = decode_sink_effect_returned_result(attempt.action, attempt.evidence_json)
    return result.kind if type(result) is SinkEffectReconcileResult else None


def reconcile_request_hash(plan: SinkEffectPlan) -> str:
    return stable_hash({"effect_id": plan.effect_id, "plan_hash": plan.plan_hash, "schema": "sink-effect-reconcile-request-v1"})


@dataclass(frozen=True, slots=True)
class UncertainWrite:
    """A reference to an open effect, without the rows themselves or provider evidence."""

    effect_id: str
    output: str
    target: str
    rows: str

    def describe(self, *, web: bool) -> str:
        target = self.target
        if web and target.startswith("file:"):
            target = target.rsplit("/", 1)[-1]
        return f"Output {self.output!r}, target {target!r}, {self.rows} (effect {self.effect_id})."


def uncertain_write(plan: SinkEffectPlan, name: str, members: Iterable[SinkEffectMemberRecord], *, whole: bool) -> UncertainWrite:
    sequences = (
        member.ingest_sequence
        for member in members
        if member.prepared_disposition != "diverted" and (whole or member.member_state is SinkEffectState.IN_FLIGHT)
    )
    target = plan.target
    if target.startswith("database-target:sha256:"):
        # A database reference identifies the connection by digest. The
        # plan also names the two tables the operator needs to check.
        target = f"{plan.safe_evidence['target_table']} (ledger {plan.safe_evidence['ledger_table']}, {target})"
    return UncertainWrite(plan.effect_id, name, target, _uncertain_rows(sequences, whole=whole))


def _uncertain_rows(sequences: Iterable[int], *, whole: bool) -> str:
    """Number rows from one across sources. Keep even a sparse report bounded.

    The effect's durable members are the complete list, including the identities
    of individual children of a split row.
    """
    ranges: list[tuple[int, int]] = []
    for sequence in sequences:
        number = sequence + 1
        if ranges and number == ranges[-1][1]:
            continue
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], number)
        elif len(ranges) == 64:
            which = "all non-diverted" if whole else "all in-flight"
            return f"{which} rows in get_sink_effect_history for this effect (starting at row {ranges[0][0]})"
        else:
            ranges.append((number, number))
    if not ranges:
        return "audit export"
    label = "row" if len(ranges) == 1 and ranges[0][0] == ranges[0][1] else "rows"
    return label + " " + ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


def uncertainty_message(writes: Iterable[UncertainWrite], *, web: bool) -> str:
    return "Output reconciliation is UNKNOWN. A person must check these writes at the target. " + " ".join(
        write.describe(web=web) for write in writes
    )


def recover_uncertain_writes(db: LandscapeDB, effects: Iterable[SinkEffect]) -> str | None:
    """Rebuild a lost Web failure message without asking any target again.

    Only open pipeline effects under the run's reconciliation seat are
    supplied here. Stream the attempts and members of each separately.
    """
    writes: list[UncertainWrite] = []
    attempts = sink_effect_attempts_table.c
    members = sink_effect_members_table.c
    with db.read_only_connection() as conn:
        for effect in effects:
            if effect.state is not SinkEffectState.IN_FLIGHT:
                continue
            plan = decode_sink_effect_plan(effect.plan_json)
            still_open = select(members.ordinal).where(
                members.effect_id == effect.effect_id, members.member_state == SinkEffectState.IN_FLIGHT.value
            )
            query = select(sink_effect_attempts_table).where(
                attempts.effect_id == effect.effect_id,
                attempts.action == SinkEffectAttemptAction.RECONCILE.value,
                attempts.state == SinkEffectAttemptState.RETURNED.value,
                (attempts.request_hash == reconcile_request_hash(plan)) | attempts.member_ordinal.in_(still_open),
            )
            with conn.execute(query.execution_options(yield_per=64)) as result:
                for row in result:
                    if reconcile_verdict(SinkEffectAttemptLoader().load(row)) is SinkEffectReconcileKind.UNKNOWN:
                        whole = row.member_ordinal is None
                        break
                else:
                    continue
            rows = select(sink_effect_members_table).where(members.effect_id == effect.effect_id).order_by(members.ordinal)
            with conn.execute(rows.execution_options(yield_per=64)) as result:
                records = (SinkEffectMemberLoader().load(row) for row in result)
                writes.append(uncertain_write(plan, effect.sink_node_id, records, whole=whole))
    return uncertainty_message(writes, web=True) if writes else None


__all__ = [
    "SinkEffectRecoveryHistory",
    "UncertainWrite",
    "load_sink_effect_recovery_history",
    "reconcile_request_hash",
    "reconcile_verdict",
    "recover_uncertain_writes",
    "uncertain_write",
    "uncertainty_message",
]
