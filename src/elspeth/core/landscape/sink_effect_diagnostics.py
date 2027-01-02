"""Credential-safe read model for sink-effect recovery diagnostics."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Generator, Iterable
from itertools import chain
from types import MappingProxyType

from sqlalchemy import and_, select
from sqlalchemy.engine import Connection

from elspeth.contracts.audit import SinkEffect, SinkEffectAttempt, SinkEffectMemberRecord
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectPlan,
    SinkEffectReconcileKind,
    SinkEffectReconcileResult,
    SinkEffectRecoveryHistory,
    SinkEffectState,
    UncertainWrite,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import decode_sink_effect_returned_result
from elspeth.core.landscape.execution.sink_effect_chain import decode_sink_effect_plan
from elspeth.core.landscape.export_mappers import (
    sink_effect_attempt_to_export_record,
    sink_effect_member_to_export_record,
    sink_effect_to_export_record,
)
from elspeth.core.landscape.model_loaders import SinkEffectAttemptLoader, SinkEffectLoader, SinkEffectMemberLoader
from elspeth.core.landscape.schema import sink_effect_attempts_table, sink_effect_members_table, sink_effects_table

_REPAIR = "For a separate repair run, include only the rows you verified are missing."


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
            .order_by(sink_effect_attempts_table.c.attempt_ordinal)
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

    uncertain_ordinals: tuple[int, ...] = ()
    if effect.state is SinkEffectState.IN_FLIGHT:
        plan_hash = reconcile_request_hash(decode_sink_effect_plan(effect.plan_json))
        contradictions = {
            a.member_ordinal
            for a in attempts
            if (a.member_ordinal is not None or a.request_hash == plan_hash) and reconcile_verdict(a) is SinkEffectReconcileKind.UNKNOWN
        }
        uncertain_ordinals = tuple(
            m.ordinal
            for m in members
            if m.prepared_disposition != "diverted"
            and (None in contradictions or (m.member_state is SinkEffectState.IN_FLIGHT and m.ordinal in contradictions))
        )
    if effect.state is SinkEffectState.FINALIZED:
        guidance = "The effect is finalized; use the exact artifact and publication evidence recorded here."
    elif uncertain_ordinals:
        guidance = (
            "Do not retry publication speculatively. A person must check the uncertain rows at the target. "
            f"A resume checks the target again and keeps confirmed writes. Without proof, resuming cannot finish this write. {_REPAIR}"
        )
    elif response_lost_attempts or effect.state is SinkEffectState.IN_FLIGHT:
        guidance = (
            "Do not retry publication speculatively. Acquire recovery authority and reconcile the durable plan against the target first."
        )
    else:
        guidance = "Continue the reserved effect through inspection, immutable planning, and fenced commit."

    return SinkEffectRecoveryHistory(
        effect=sink_effect_to_export_record(effect),
        members=tuple(sink_effect_member_to_export_record(member) for member in members),
        uncertain_member_ordinals=uncertain_ordinals,
        attempts=tuple(sink_effect_attempt_to_export_record(effect.run_id, attempt) for attempt in attempts),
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


def attempt_reference(history: Iterable[SinkEffectAttempt], check_id: str) -> str:
    """Name the last lost write, or else the first uncertain check.

    A write is only tried again after a check found the earlier one absent,
    so the last lost write is the one still in doubt.
    """
    lost = first = None
    for attempt in history:
        if attempt.action is SinkEffectAttemptAction.COMMIT and attempt.state is SinkEffectAttemptState.RESPONSE_LOST:
            lost = attempt.attempt_id
        elif first is None and reconcile_verdict(attempt) is SinkEffectReconcileKind.UNKNOWN:
            first = attempt.attempt_id
    return f"affected write attempt {lost}" if lost else f"first check {first or check_id}"


def uncertain_write(plan: SinkEffectPlan, name: str, members: Iterable[SinkEffectMemberRecord], *, reference: str) -> UncertainWrite:
    """Describe a write whose target can only confirm the entire batch."""
    sequences = (member.ingest_sequence for member in members if member.prepared_disposition != "diverted")
    target = plan.target
    if target.startswith("database-target:sha256:"):
        # A database reference identifies the connection by digest. The
        # plan also names the two tables the operator needs to check.
        target = f"{plan.safe_evidence['target_table']} (ledger {plan.safe_evidence['ledger_table']}, {target})"
    return UncertainWrite(plan.effect_id, name, target, _uncertain_rows(sequences, whole=True), reference)


class OutputRowRanges:
    """Collect the display ranges during a pass. The audit trail retains the complete membership."""

    def __init__(self) -> None:
        self._ranges: list[tuple[int, int]] = []
        self._overflow = False
        self.count = 0
        self.first_reference: str | None = None

    def __bool__(self) -> bool:
        return bool(self._ranges)

    def add(self, sequence: int, *, reference: str | None = None) -> None:
        if not self.count:
            self.first_reference = reference
        self.count += 1
        ranges = self._ranges
        number = sequence + 1
        if self._overflow:
            return
        # Groups and primary outputs can arrive out of ingestion order.
        index = bisect_right(ranges, number, key=lambda pair: pair[0])
        if index and number <= ranges[index - 1][1]:
            return
        right = index < len(ranges) and number + 1 == ranges[index][0]
        if index and number == ranges[index - 1][1] + 1:
            end = ranges.pop(index)[1] if right else number
            ranges[index - 1] = (ranges[index - 1][0], end)
        elif right:
            ranges[index] = (number, ranges[index][1])
        elif len(ranges) == 64:
            self._overflow = True
        else:
            ranges.insert(index, (number, number))

    def describe(self, *, whole: bool) -> str:
        ranges = self._ranges
        if not ranges:
            return "audit export"
        if self._overflow:
            subject = "whole write" if whole else "individual rows"
            return f"starting at row {ranges[0][0]} ({subject}, more than 64 ranges)"
        label = "row" if len(ranges) == 1 and ranges[0][0] == ranges[0][1] else "rows"
        return label + " " + ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


def _uncertain_rows(sequences: Iterable[int], *, whole: bool) -> str:
    rows = OutputRowRanges()
    for sequence in sequences:
        rows.add(sequence)
    return rows.describe(whole=whole)


def uncertainty_message(writes: Iterable[UncertainWrite], *, web: bool, finished: bool = False, waiting: str = "") -> str:
    writes = tuple(writes)
    parts = ["It is uncertain whether these rows were written."]
    parts.extend(write.describe(web=web) for write in writes)
    parts.append("A person must check these rows at the target.")
    if finished:
        parts.append("Independent writes finished. Later writes to the same output wait.")
    if waiting:
        parts.append(waiting)
    if any(write.target.startswith("dataverse:") for write in writes):
        parts.append("In Dataverse, verify the changes with the record owner and leave exactly one record with the planned key and values.")
    parts.append(f"Without proof, resuming cannot finish this write. {_REPAIR}")
    return " ".join(parts)


def _output_name(node_id: str) -> str:
    # DAG builder's sink_<configured name>_<12 hex digits>. Names can contain underscores.
    prefix, _, rest = node_id.partition("_")
    name, _, digest = rest.rpartition("_")
    if prefix != "sink" or not name or len(digest) != 12 or any(c not in "0123456789abcdef" for c in digest):
        raise LandscapeRecordError("Invalid pipeline output identity")
    return name


def _contradicted_members(conn: Connection, effect_id: str) -> Generator[tuple[int, int, str]]:
    """Only an actual returned contradiction counts. Stream in row order, even after repeated checks."""
    attempts = sink_effect_attempts_table.c
    members = sink_effect_members_table.c
    query = (
        select(sink_effect_attempts_table, members.ingest_sequence)
        .join(sink_effect_members_table, and_(attempts.effect_id == members.effect_id, attempts.member_ordinal == members.ordinal))
        .where(
            attempts.effect_id == effect_id,
            attempts.action == SinkEffectAttemptAction.RECONCILE.value,
            attempts.state == SinkEffectAttemptState.RETURNED.value,
            members.member_state == SinkEffectState.IN_FLIGHT.value,
            members.prepared_disposition.is_distinct_from("diverted"),
        )
        .order_by(members.ordinal, attempts.attempt_ordinal)
    )
    with conn.execute(query.execution_options(yield_per=64)) as result:
        for row in result:
            if reconcile_verdict(SinkEffectAttemptLoader().load(row)) is SinkEffectReconcileKind.UNKNOWN:
                yield row.ingest_sequence, row.member_ordinal, row.attempt_id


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

            def reference(ordinal: int | None, check_id: str, effect_id: str = effect.effect_id) -> str:
                history = (
                    select(sink_effect_attempts_table)
                    .where(attempts.effect_id == effect_id, attempts.member_ordinal == ordinal)
                    .order_by(attempts.attempt_ordinal)
                )
                with conn.execute(history.execution_options(yield_per=64)) as result_rows:
                    return attempt_reference((SinkEffectAttemptLoader().load(row) for row in result_rows), check_id)

            query = (
                select(sink_effect_attempts_table)
                .where(
                    attempts.effect_id == effect.effect_id,
                    attempts.action == SinkEffectAttemptAction.RECONCILE.value,
                    attempts.state == SinkEffectAttemptState.RETURNED.value,
                    attempts.request_hash == reconcile_request_hash(plan),
                    attempts.member_ordinal.is_(None),
                )
                .order_by(attempts.attempt_ordinal)
            )
            with conn.execute(query.execution_options(yield_per=64)) as result:
                whole = next(
                    (
                        row.attempt_id
                        for row in result
                        if reconcile_verdict(SinkEffectAttemptLoader().load(row)) is SinkEffectReconcileKind.UNKNOWN
                    ),
                    None,
                )
            if whole is None:
                sequences = _contradicted_members(conn, effect.effect_id)
                try:
                    first = next(sequences, None)
                    if first is not None:
                        summary = _uncertain_rows((number for number, _, _ in chain((first,), sequences)), whole=False)
                        ref = reference(first[1], first[2])
                        writes.append(UncertainWrite(plan.effect_id, _output_name(effect.sink_node_id), plan.target, summary, ref))
                finally:
                    sequences.close()
                continue
            ref = reference(None, whole)
            rows = select(sink_effect_members_table).where(members.effect_id == effect.effect_id).order_by(members.ordinal)
            with conn.execute(rows.execution_options(yield_per=64)) as result:
                records = (SinkEffectMemberLoader().load(row) for row in result)
                writes.append(uncertain_write(plan, _output_name(effect.sink_node_id), records, reference=ref))
    return uncertainty_message(writes, web=True) if writes else None


__all__ = [
    "OutputRowRanges",
    "UncertainWrite",
    "attempt_reference",
    "load_sink_effect_recovery_history",
    "reconcile_request_hash",
    "reconcile_verdict",
    "recover_uncertain_writes",
    "uncertain_write",
    "uncertainty_message",
]
