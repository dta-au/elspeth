"""Short, generation-fenced transactions for the sink-effect lifecycle."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Final, cast
from weakref import WeakValueDictionary

from sqlalchemy import ColumnElement, Row, bindparam, exists, func, literal, null, select
from sqlalchemy.engine import Connection

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audit import SinkEffect, SinkEffectAttempt, decode_call_error, validate_call_admission_outcome
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effect_timing import MemberCallTiming, are_error_answers
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptRefusal,
    SinkEffectAttemptRequest,
    SinkEffectAttemptResult,
    SinkEffectAttemptState,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspectionMode,
    SinkEffectLease,
    SinkEffectPlan,
    SinkEffectReconcileKind,
    SinkEffectReconcileResult,
    SinkEffectResponseLostCause,
    SinkEffectState,
)
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import landscape_clock_resolution, read_landscape_decision_time
from elspeth.core.landscape.errors import LandscapeRecordError, SinkEffectLeaseLiveError
from elspeth.core.landscape.execution.result_payloads import require_sink_members_on
from elspeth.core.landscape.execution.sink_effect_attempt_results import (
    decode_sink_effect_returned_result,
    encode_sink_effect_returned_result,
)
from elspeth.core.landscape.execution.sink_effect_chain import published_before
from elspeth.core.landscape.execution.sink_effect_identity import EMPTY_TARGET_JSON
from elspeth.core.landscape.lease_deadlines import DeadlineKey, DeadlineKind, record_issued_deadline
from elspeth.core.landscape.model_loaders import SinkEffectAttemptLoader, SinkEffectLoader, sink_effect_attempt_id
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import (
    calls_table,
    operations_table,
    sink_effect_attempts_table,
    sink_effect_intent_clause,
    sink_effect_members_table,
    sink_effect_streams_table,
    sink_effects_table,
)
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.landscape.unanswered import watch_engine_errors

_LOWER_HEX_64: Final = re.compile(r"[0-9a-f]{64}\Z")


def _require_hash(value: object, field_name: str) -> None:
    if type(value) is not str or _LOWER_HEX_64.fullmatch(value) is None:
        raise ValueError(f"{field_name} must be a lowercase SHA-256 digest")


def _require_positive_ttl(ttl: timedelta) -> None:
    if type(ttl) is not timedelta or ttl <= timedelta(0):
        raise ValueError("lease ttl must be a positive timedelta")


def _aligned_lease_ttl(conn: Connection, ttl: timedelta) -> timedelta:
    """Return the DURATION to add to database time so the deadline outlasts ``ttl``.

    A duration, never an instant: this reads no clock, it rounds ``ttl`` up to
    a whole multiple of the coarsest supported comparison precision. SQLite
    retains whole-second alignment for compatibility even though fresh
    decisions now sample milliseconds. Whole-second TTLs, used by every
    production caller, are unchanged on both dialects.
    """
    resolution = landscape_clock_resolution(conn)
    return -(-ttl // resolution) * resolution


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def lease_is_live(conn: Connection, effect_id: str, liveness: ColumnElement[bool]) -> bool:
    """Decide, in SQL, whether the effect's lease satisfies ``liveness`` right now.

    ADR-047: the caller builds ``liveness`` as ``lease_expires_at >= database_now``
    from the fresh database clock it read under the row lock, so the deadline
    comparison is a predicate bound to Landscape database time — neither
    dialect's datetime convention nor a process clock enters the decision. A
    deadline equal to database time is still live; a NULL deadline is not live.
    """
    return (
        conn.execute(
            select(sink_effects_table.c.effect_id).where(sink_effects_table.c.effect_id == effect_id, liveness)
        ).scalar_one_or_none()
        is not None
    )


def _descriptor_payload(plan: SinkEffectPlan) -> object:
    descriptor = plan.expected_descriptor
    if descriptor is None:
        return None
    return {
        "artifact_type": descriptor.artifact_type,
        "content_hash": descriptor.content_hash,
        "metadata": None if descriptor.metadata is None else deep_thaw(descriptor.metadata),
        "path_or_uri": descriptor.path_or_uri,
        "size_bytes": descriptor.size_bytes,
    }


def _plan_json(plan: SinkEffectPlan) -> str:
    return canonical_json(
        {
            "descriptor_mode": plan.descriptor_mode.value,
            "effect_id": plan.effect_id,
            "expected_descriptor": _descriptor_payload(plan),
            "input_kind": plan.input_kind.value,
            "inspection_mode": plan.inspection_mode.value,
            "payload_hash": plan.payload_hash,
            "plan_hash": plan.plan_hash,
            "protocol_version": plan.protocol_version,
            "safe_evidence": deep_thaw(plan.safe_evidence),
            "target": plan.target,
        }
    )


def _open_or_next_attempt_on(conn: Connection, request: SinkEffectAttemptRequest) -> tuple[int, SinkEffectAttempt | None]:
    """Read the effect tail and this request's open intent under the effect lock."""
    c = sink_effect_attempts_table.c
    effect = select(sink_effect_attempts_table).where(c.effect_id == request.effect_id)
    # The previous result can contain a partition of every member. Only its identity is needed.
    identity = (c.attempt_id, c.effect_id, c.attempt_ordinal, c.member_ordinal, c.generation, c.action, c.request_hash)
    last = effect.with_only_columns(*identity).order_by(c.attempt_ordinal.desc()).limit(1).subquery()
    pending = (
        effect.where(
            sink_effect_intent_clause,
            c.member_ordinal == request.member_ordinal,
            c.request_hash == request.request_hash,
            c.generation == request.generation,
            c.action == request.action.value,
        )
        .limit(2)
        .subquery()
    )
    tail_fields = (last.c[field.name] if field.name in last.c else null() for field in c)
    lookup = select(pending, literal(True).label("matching")).union_all(select(*tail_fields, literal(False)))
    next_ordinal = 0
    intent = None
    loader = SinkEffectAttemptLoader()
    for row in conn.execute(lookup):
        if row.matching:
            attempt = loader.load(row)
            if intent is not None:
                raise LandscapeRecordError("sink effect request has multiple open attempts")
            if attempt.call_kind != request.call_kind.value:
                raise LandscapeRecordError(f"sink effect attempt {attempt.attempt_id} is stored for another request")
            intent = attempt
        else:
            loader.require_identity(row)
            next_ordinal = row.attempt_ordinal + 1
    return next_ordinal, intent


# The exact refusal type names a RESULT_REFUSED attempt may record: the two
# refusal types the executor catches and canonical JSON's own ValueError
# subclasses (rfc8785). A closed set, never free text, because unlike the
# evidence this field is not credential-scanned.
RESULT_REFUSAL_TYPE_NAMES: Final[frozenset[str]] = frozenset(
    {"ValueError", "LandscapeRecordError", "CanonicalizationError", "IntegerDomainError", "FloatDomainError"}
)


def response_lost_evidence(
    cause: SinkEffectResponseLostCause, refusal_type: str | None, statuses: tuple[int | None, ...] = ()
) -> dict[str, str | list[int]]:
    """The evidence a ``response_lost`` attempt records, for its row and its call.

    UNRECORDED contains only the classification. RESULT_REFUSED names only the
    refusing exception's type, from ``RESULT_REFUSAL_TYPE_NAMES``: its
    message can quote plugin-supplied keys, and the refused result itself is
    not recorded. ERROR_ANSWERS holds the HTTP status of every send. NOT_SENT
    holds nothing else: there was no send.
    """
    if type(cause) is not SinkEffectResponseLostCause:
        raise TypeError("cause must be SinkEffectResponseLostCause")
    if cause is SinkEffectResponseLostCause.ERROR_ANSWERS:
        if refusal_type is not None or not are_error_answers(statuses):
            raise ValueError("error answers require one HTTP error status for every send and no refusal type")
        return {"cause": cause.value, "classification": "response_lost", "statuses": list(statuses)}
    if cause is SinkEffectResponseLostCause.NOT_SENT:
        if refusal_type is not None or statuses:
            raise ValueError("a write that was not sent has no send and no refusal type")
        return {"cause": cause.value, "classification": "response_lost"}
    if cause is SinkEffectResponseLostCause.UNRECORDED:
        if refusal_type is not None:
            raise ValueError("an unrecorded response-lost attempt has no refusal type")
        return {"classification": "response_lost"}
    if type(refusal_type) is not str or refusal_type not in RESULT_REFUSAL_TYPE_NAMES:
        raise ValueError("a refused result requires one of the closed refusal type names")
    return {"cause": cause.value, "classification": "response_lost", "refusal_type": refusal_type}


def error_answers(attempt: SinkEffectAttempt) -> tuple[int, ...] | None:
    """The HTTP status of every send of a closed member write, or None where the record does not hold them all.

    An empty tuple means that nothing was sent. Lost-response evidence in any
    shape that ``response_lost_evidence`` does not write is refused.
    """
    if attempt.state is SinkEffectAttemptState.ERROR:
        # The attempt record validated this evidence when it was loaded: the last send was stopped locally.
        data = decode_call_error(attempt.evidence_json)
        assert data is not None
        return tuple(cast("list[int]", data["prior_statuses"])) if data["request_sent"] is True else ()
    if attempt.state is not SinkEffectAttemptState.RESPONSE_LOST:
        return None
    data = decode_call_error(attempt.evidence_json)
    if data is None:
        raise LandscapeRecordError("a response-lost sink effect attempt has no evidence")
    statuses: tuple[int, ...] | None = None
    if data == {"classification": "response_lost"}:
        expected = response_lost_evidence(SinkEffectResponseLostCause.UNRECORDED, None)
    elif data == {"cause": "not_sent", "classification": "response_lost"}:
        statuses = ()
        expected = response_lost_evidence(SinkEffectResponseLostCause.NOT_SENT, None)
    elif set(data) == {"cause", "classification", "refusal_type"} and (
        type(data["refusal_type"]) is str and data["refusal_type"] in RESULT_REFUSAL_TYPE_NAMES
    ):
        expected = response_lost_evidence(SinkEffectResponseLostCause.RESULT_REFUSED, data["refusal_type"])
    elif set(data) == {"cause", "classification", "statuses"} and type(data["statuses"]) is list and are_error_answers(data["statuses"]):
        statuses = tuple(data["statuses"])
        expected = response_lost_evidence(SinkEffectResponseLostCause.ERROR_ANSWERS, None, statuses)
    else:
        raise LandscapeRecordError("the evidence of a response-lost sink effect attempt is malformed")
    if attempt.evidence_json != canonical_json(expected) or attempt.evidence_hash != stable_hash(expected):
        raise LandscapeRecordError("the evidence of a response-lost sink effect attempt is malformed")
    return statuses


class SinkDeliveryAlreadyBegun(LandscapeRecordError):
    """A fresh observation only permits a first publication, and one was already attempted."""


def _commit_attempt_exists(effect_id: str | ColumnElement[str], member_ordinal: int | ColumnElement[int] | None) -> ColumnElement[bool]:
    """A whole write covers every member. A whole-effect inquiry includes every write."""
    attempts = sink_effect_attempts_table.c
    condition = exists().where(attempts.effect_id == effect_id, attempts.action == SinkEffectAttemptAction.COMMIT.value)
    if member_ordinal is not None:
        condition = condition.where(attempts.member_ordinal.is_(None) | (attempts.member_ordinal == member_ordinal))
    return condition


def _delivery_begun(conn: Connection, effect_id: str, member_ordinal: int | None) -> bool:
    """Ask under the leader fence and effect lock of the transition this authorizes."""
    return conn.execute(select(_commit_attempt_exists(effect_id, member_ordinal))).scalar_one()


class SinkEffectLifecycle:
    """Own lifecycle mutations without holding locks across external I/O.

    Every effect mutation takes the run's current leader ``CoordinationToken`` and
    opens :func:`fenced_leader_transaction` as its FIRST database effect
    (ADR-048): a deposed leader's write is refused by the seat CAS before any
    payload statement runs, and the effect it names must belong to the
    token's run. Sink effects are leader-only work (ADR-030 §B.1 / §C.3), so
    there is no follower arm. A late answer may settle only the matching
    call held by the original dispatcher. The effect and intent remain fenced.
    """

    def __init__(self, db: LandscapeDB, *, effect_loader: SinkEffectLoader) -> None:
        self._db = db
        self._effect_loader = effect_loader
        self._attempt_loader = SinkEffectAttemptLoader()
        # Track identity only while a caller holds the intent returned by
        # begin_attempt. Loading an equal record grants no dispatch rights.
        self._dispatches: WeakValueDictionary[str, SinkEffectAttempt] = WeakValueDictionary()
        self._pending_http: WeakValueDictionary[str, SinkEffectAttempt] = WeakValueDictionary()

    def claim_preparation(
        self,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        """Durably claim exclusive preparation ownership of a reserved effect.

        Preparation runs side-effecting adapter code (it may replace or bind
        the deterministic staging path), so it must be fenced exactly like
        commit/reconcile: one live owner, generation-bumping takeover only
        after expiry.
        """
        self._validate_owner(owner)
        _require_positive_ttl(ttl)
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="claim_preparation",
        ) as conn:
            row = self._lock_effect(conn, effect_id, include_stream=True, coordination_token=coordination_token)
            if row.state != SinkEffectState.RESERVED.value:
                raise LandscapeRecordError("sink effect preparation claim requires a reserved effect")
            # ADR-047: the claim decides liveness and stamps its deadline from
            # Landscape database time read under the row lock, never from the
            # process clock — a drifted worker cannot claim early or long.
            database_now = read_landscape_decision_time(conn)
            lease_live = lease_is_live(conn, effect_id, sink_effects_table.c.lease_expires_at >= database_now)
            if row.lease_owner is not None and row.lease_owner != owner and lease_live:
                raise SinkEffectLeaseLiveError("sink effect preparation has a live claim owned by another worker")
            self._require_predecessor_finalized(conn, row)
            generation = int(row.generation) + 1
            # Bind eligibility and issuance to this one post-lock sample.
            expires_at = database_now + _aligned_lease_ttl(conn, ttl)
            claimed = conn.execute(
                sink_effects_table.update()
                .where(
                    sink_effects_table.c.effect_id == effect_id,
                    sink_effects_table.c.state == SinkEffectState.RESERVED.value,
                    sink_effects_table.c.generation == row.generation,
                )
                .values(
                    lease_owner=owner,
                    generation=generation,
                    lease_heartbeat_at=database_now,
                    lease_expires_at=expires_at,
                    updated_at=database_now,
                )
            )
            if claimed.rowcount != 1:
                raise LandscapeRecordError("sink effect preparation claim CAS lost unexpectedly")
            record_issued_deadline(
                conn,
                key=DeadlineKey(DeadlineKind.SINK_EFFECT, (effect_id,)),
                expires_at=expires_at,
                window_seconds=_aligned_lease_ttl(conn, ttl).total_seconds(),
            )
            return SinkEffectLease(effect_id, owner, generation, expires_at)

    def complete_plan(
        self,
        effect_id: str,
        plan: SinkEffectPlan,
        *,
        claim: SinkEffectLease,
        coordination_token: CoordinationToken,
    ) -> SinkEffect:
        _require_hash(effect_id, "effect_id")
        if type(plan) is not SinkEffectPlan:
            raise TypeError("plan must be exact SinkEffectPlan")
        if plan.effect_id != effect_id:
            raise ValueError("plan effect_id does not match the requested effect")
        if type(claim) is not SinkEffectLease:
            raise TypeError("claim must be exact SinkEffectLease")
        if claim.effect_id != effect_id:
            raise ValueError("claim effect_id does not match the requested effect")
        encoded_plan = _plan_json(plan)
        expected_descriptor_hash = None if plan.expected_descriptor is None else stable_hash(_descriptor_payload(plan))

        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="complete_plan",
        ) as conn:
            row = self._lock_effect(conn, effect_id, include_stream=True, coordination_token=coordination_token)
            if row.input_kind != plan.input_kind.value:
                raise LandscapeRecordError("sink effect plan input kind is divergent")
            if row.state != SinkEffectState.RESERVED.value:
                if row.plan_json == encoded_plan and row.plan_hash == plan.plan_hash:
                    if row.input_kind == SinkEffectInputKind.PIPELINE_MEMBERS.value:
                        require_sink_members_on(conn, run_id=row.run_id, effect_id=effect_id)
                    return self._effect_loader.load(row)
                raise LandscapeRecordError("sink effect has a divergent plan")
            # The bind fence is ownership identity, not expiry: any rival
            # takeover bumps the generation, so an expired-but-unstolen claim
            # is still the unique preparer and may bind its plan safely.
            if row.lease_owner != claim.owner or int(row.generation) != claim.generation:
                raise LandscapeRecordError("sink effect plan bind requires the owning preparation claim")
            self._require_predecessor_finalized(conn, row)

            inspection_attempt_id: str
            if plan.inspection_mode is SinkEffectInspectionMode.NO_INSPECTION_REQUIRED:
                inspection_attempt_id = stable_hash(
                    {"effect_id": effect_id, "reference": "no-inspection-required:v1", "schema": "sink-effect-inspection-sentinel-v1"}
                )
            else:
                attempt = conn.execute(
                    select(sink_effect_attempts_table)
                    .where(
                        sink_effect_attempts_table.c.effect_id == effect_id,
                        sink_effect_attempts_table.c.action == SinkEffectAttemptAction.INSPECT.value,
                        sink_effect_attempts_table.c.state == SinkEffectAttemptState.RETURNED.value,
                    )
                    .order_by(
                        sink_effect_attempts_table.c.generation.desc(),
                        sink_effect_attempts_table.c.attempt_ordinal.desc(),
                    )
                    .limit(1)
                ).fetchone()
                if attempt is None:
                    raise LandscapeRecordError("inspected sink effect plan requires a returned inspect attempt")
                inspection_attempt_id = self._attempt_loader.load(attempt).attempt_id

            timestamp = now()
            updated = conn.execute(
                sink_effects_table.update()
                .where(
                    sink_effects_table.c.effect_id == effect_id,
                    sink_effects_table.c.state == SinkEffectState.RESERVED.value,
                    sink_effects_table.c.plan_hash.is_(None),
                    sink_effects_table.c.lease_owner == claim.owner,
                    sink_effects_table.c.generation == claim.generation,
                )
                .values(
                    state=SinkEffectState.PREPARED.value,
                    target_json=canonical_json({"resolved_target": plan.target}),
                    inspection_mode=plan.inspection_mode.value,
                    inspection_attempt_id=inspection_attempt_id,
                    plan_json=encoded_plan,
                    plan_hash=plan.plan_hash,
                    descriptor_mode=plan.descriptor_mode.value,
                    expected_descriptor_hash=expected_descriptor_hash,
                    precondition_hash=stable_hash(
                        {"inspection_attempt_id": inspection_attempt_id, "safe_evidence": deep_thaw(plan.safe_evidence)}
                    ),
                    prepared_at=timestamp,
                    lease_owner=None,
                    lease_expires_at=None,
                    lease_heartbeat_at=None,
                    updated_at=timestamp,
                )
            )
            if updated.rowcount != 1:
                raise LandscapeRecordError("sink effect plan CAS lost unexpectedly")
            if row.input_kind == SinkEffectInputKind.PIPELINE_MEMBERS.value:
                member_rows = list(
                    conn.execute(
                        select(sink_effect_members_table.c.ordinal)
                        .where(sink_effect_members_table.c.effect_id == effect_id)
                        .order_by(sink_effect_members_table.c.ordinal)
                    ).fetchall()
                )
                durable_ordinals_list: list[int] = []
                for member in member_rows:
                    ordinal = member.ordinal
                    if type(ordinal) is not int:
                        raise LandscapeRecordError("durable sink effect member ordinal must be an integer")
                    durable_ordinals_list.append(ordinal)
                durable_ordinals = tuple(durable_ordinals_list)
                accepted, diverted, reason_hashes = self._planned_member_partition(plan, durable_ordinals)
                # One executemany UPDATE binds every member's planned
                # disposition (the fencing gate forbids DML inside a loop);
                # durable_ordinals is dense and non-empty for pipeline members.
                member_dispositions: list[dict[str, int | str | None]] = []
                for ordinal in accepted:
                    member_dispositions.append({"member_ordinal": ordinal, "disposition": "accepted", "member_reason_hash": None})
                for ordinal in diverted:
                    member_dispositions.append(
                        {"member_ordinal": ordinal, "disposition": "diverted", "member_reason_hash": reason_hashes[ordinal]}
                    )
                if member_dispositions:
                    conn.execute(
                        sink_effect_members_table.update()
                        .where(
                            sink_effect_members_table.c.effect_id == effect_id,
                            sink_effect_members_table.c.ordinal == bindparam("member_ordinal"),
                        )
                        .values(
                            prepared_disposition=bindparam("disposition"),
                            reason_hash=bindparam("member_reason_hash"),
                            member_state=SinkEffectState.PREPARED.value,
                        ),
                        member_dispositions,
                    )
                require_sink_members_on(conn, run_id=row.run_id, effect_id=effect_id)
            winner = conn.execute(select(sink_effects_table).where(sink_effects_table.c.effect_id == effect_id)).fetchone()
            if winner is None:  # pragma: no cover - same transaction
                raise LandscapeRecordError("prepared sink effect disappeared")
            return self._effect_loader.load(winner)

    def reopen_plan(self, effect_id: str, *, lease: SinkEffectLease, coordination_token: CoordinationToken) -> SinkEffect:
        """Return an unpublished first write of a chain to RESERVED, so that it is inspected and planned again.

        It is the first while no earlier effect published: refused rows leave
        the target as it was.

        The attempts stay: the inspection the old plan was built on and the
        reconciliation that found another target than that one. The caller
        keeps its lease and claims the preparation under the next generation.
        """
        if type(lease) is not SinkEffectLease:
            raise TypeError("lease must be exact SinkEffectLease")
        if lease.effect_id != effect_id:
            raise ValueError("lease effect_id does not match the requested effect")
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="reopen_plan",
        ) as conn:
            row = self._lock_effect(conn, effect_id, include_stream=True, coordination_token=coordination_token)
            if (
                row.input_kind != SinkEffectInputKind.PIPELINE_MEMBERS.value
                or published_before(conn, effect_id=effect_id, predecessor_effect_id=row.predecessor_effect_id) is not None
            ):
                raise LandscapeRecordError("only the first pipeline write of a chain can be planned again")
            if row.state != SinkEffectState.IN_FLIGHT.value or row.lease_owner != lease.owner or int(row.generation) != lease.generation:
                raise LandscapeRecordError("sink effect plan reopening requires the owning execution lease")
            c = sink_effect_attempts_table.c
            history = select(
                c.attempt_id, c.effect_id, c.attempt_ordinal, c.member_ordinal, c.generation, c.action, c.request_hash, c.state
            ).where(c.effect_id == effect_id)
            reconciled = False
            with conn.execute(history.execution_options(yield_per=64)) as attempts:
                for attempt in attempts:
                    if attempt.state == SinkEffectAttemptState.INTENT.value or (
                        attempt.action == SinkEffectAttemptAction.COMMIT.value and attempt.state == SinkEffectAttemptState.RETURNED.value
                    ):
                        raise LandscapeRecordError("sink effect with an open or returned commit cannot be planned again")
                    if (attempt.action, attempt.state, attempt.generation) == (
                        SinkEffectAttemptAction.RECONCILE.value,
                        SinkEffectAttemptState.RETURNED.value,
                        lease.generation,
                    ):
                        self._attempt_loader.require_identity(attempt)
                        reconciled = True
            if not reconciled:
                raise LandscapeRecordError("sink effect plan reopening requires a reconciliation under the same lease")
            conn.execute(
                sink_effects_table.update()
                .where(sink_effects_table.c.effect_id == effect_id)
                .values(
                    state=SinkEffectState.RESERVED.value,
                    target_json=EMPTY_TARGET_JSON,
                    inspection_mode=None,
                    inspection_attempt_id=None,
                    plan_json=None,
                    plan_hash=None,
                    descriptor_mode=None,
                    expected_descriptor_hash=None,
                    precondition_hash=None,
                    prepared_at=None,
                    updated_at=now(),
                )
            )
            conn.execute(
                sink_effect_members_table.update()
                .where(sink_effect_members_table.c.effect_id == effect_id)
                .values(prepared_disposition=None, reason_hash=None, member_state=None)
            )
            reopened = conn.execute(select(sink_effects_table).where(sink_effects_table.c.effect_id == effect_id)).fetchone()
            if reopened is None:  # pragma: no cover - same transaction
                raise LandscapeRecordError("reopened sink effect disappeared")
            return self._effect_loader.load(reopened)

    @staticmethod
    def _planned_member_partition(
        plan: SinkEffectPlan,
        durable_ordinals: tuple[int, ...],
    ) -> tuple[tuple[int, ...], tuple[int, ...], dict[int, str]]:
        evidence = deep_thaw(plan.safe_evidence)
        if type(evidence) is not dict:
            raise LandscapeRecordError("sink effect plan evidence must be an object")
        has_accepted = "accepted_ordinals" in evidence
        has_diverted = "diverted_ordinals" in evidence
        if not has_accepted and not has_diverted:
            return durable_ordinals, (), {}
        if has_accepted != has_diverted:
            raise LandscapeRecordError("planned accepted/diverted ordinals must both be present")
        raw_accepted = evidence["accepted_ordinals"]
        raw_diverted = evidence["diverted_ordinals"]
        if type(raw_accepted) is not list or type(raw_diverted) is not list:
            raise LandscapeRecordError("planned accepted/diverted ordinals must both be lists")
        accepted = tuple(raw_accepted)
        diverted = tuple(raw_diverted)
        for label, values in (("accepted", accepted), ("diverted", diverted)):
            if any(type(value) is not int or value < 0 for value in values) or values != tuple(sorted(set(values))):
                raise LandscapeRecordError(f"planned {label} ordinals must be unique ascending non-negative integers")
        if tuple(sorted((*accepted, *diverted))) != durable_ordinals:
            raise LandscapeRecordError("planned accepted/diverted ordinals must exactly partition durable members")
        reason_hashes: dict[int, str] = {}
        diverted_members = frozenset(diverted)
        if "diversion_attribution" in evidence:
            raw_attribution = evidence["diversion_attribution"]
        else:
            raw_attribution = []
        if type(raw_attribution) is not list:
            raise LandscapeRecordError("planned diversion attribution must be a list")
        for item in raw_attribution:
            if type(item) is not dict or set(item) != {"error_hash", "ordinal", "reason_hash"}:
                raise LandscapeRecordError("planned diversion attribution has a divergent field set")
            ordinal = item["ordinal"]
            reason_hash = item["reason_hash"]
            error_hash = item["error_hash"]
            if (
                type(ordinal) is not int
                or ordinal not in diverted_members
                or ordinal in reason_hashes
                or type(reason_hash) is not str
                or _LOWER_HEX_64.fullmatch(reason_hash) is None
                or type(error_hash) is not str
                or re.fullmatch(r"[0-9a-f]{16}", error_hash) is None
            ):
                raise LandscapeRecordError("planned diversion attribution is invalid")
            reason_hashes[ordinal] = reason_hash
        if set(reason_hashes) != set(diverted):
            raise LandscapeRecordError("planned diversion attribution must cover every diverted member")
        return accepted, diverted, reason_hashes

    def acquire_lease(
        self,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        self._validate_owner(owner)
        _require_positive_ttl(ttl)
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="acquire_lease",
        ) as conn:
            row = self._lock_effect(conn, effect_id, include_stream=True, coordination_token=coordination_token)
            if row.state == SinkEffectState.RESERVED.value:
                raise LandscapeRecordError("sink effect must be prepared before lease acquisition")
            database_now = read_landscape_decision_time(conn)
            lease_live = lease_is_live(conn, effect_id, sink_effects_table.c.lease_expires_at >= database_now)
            if row.state != SinkEffectState.PREPARED.value:
                if row.state == SinkEffectState.IN_FLIGHT.value and row.lease_owner == owner and lease_live:
                    return SinkEffectLease(row.effect_id, row.lease_owner, row.generation, _utc(row.lease_expires_at))
                raise LandscapeRecordError(f"sink effect cannot acquire lease from state {row.state!r}")
            self._require_predecessor_finalized(conn, row)
            # Bind eligibility and issuance to this one post-lock sample.
            expires_at = database_now + _aligned_lease_ttl(conn, ttl)
            generation = int(row.generation) + 1
            conn.execute(
                sink_effects_table.update()
                .where(sink_effects_table.c.effect_id == effect_id, sink_effects_table.c.state == SinkEffectState.PREPARED.value)
                .values(
                    state=SinkEffectState.IN_FLIGHT.value,
                    lease_owner=owner,
                    generation=generation,
                    lease_heartbeat_at=database_now,
                    lease_expires_at=expires_at,
                    updated_at=database_now,
                )
            )
            record_issued_deadline(
                conn,
                key=DeadlineKey(DeadlineKind.SINK_EFFECT, (effect_id,)),
                expires_at=expires_at,
                window_seconds=_aligned_lease_ttl(conn, ttl).total_seconds(),
            )
            return SinkEffectLease(effect_id, owner, generation, expires_at)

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
        self._validate_owner(owner)
        _require_positive_ttl(ttl)
        # CLI runs also need to distinguish this store's unanswered writes.
        watch_engine_errors(self._db.engine)
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="heartbeat_lease",
        ) as conn:
            row = self._lock_effect(conn, effect_id, include_stream=False, coordination_token=coordination_token)
            database_now = read_landscape_decision_time(conn)
            lease_live = lease_is_live(conn, effect_id, sink_effects_table.c.lease_expires_at >= database_now)
            # Expiry alone does not depose a RESERVED preparation holder. A
            # competing claim wins by changing owner/generation under this
            # same row lock; an otherwise unchanged claim may revive, matching
            # complete_plan(). A retry of an unanswered renewal, like every
            # IN_FLIGHT heartbeat, must still be live after taking the lock.
            if (
                row.state not in {SinkEffectState.RESERVED.value, SinkEffectState.IN_FLIGHT.value}
                or row.lease_owner != owner
                or row.generation != generation
                or ((retry or row.state == SinkEffectState.IN_FLIGHT.value) and not lease_live)
            ):
                raise LandscapeRecordError("sink effect lease heartbeat has stale owner or generation")
            # Bind eligibility and issuance to this one post-lock sample.
            expires_at = database_now + _aligned_lease_ttl(conn, ttl)
            conn.execute(
                sink_effects_table.update()
                .where(sink_effects_table.c.effect_id == effect_id)
                .values(lease_heartbeat_at=database_now, lease_expires_at=expires_at, updated_at=database_now)
            )
            record_issued_deadline(
                conn,
                key=DeadlineKey(DeadlineKind.SINK_EFFECT, (effect_id,)),
                expires_at=expires_at,
                window_seconds=_aligned_lease_ttl(conn, ttl).total_seconds(),
            )
            return SinkEffectLease(effect_id, owner, generation, expires_at)

    def takeover_expired(
        self,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        self._validate_owner(owner)
        _require_positive_ttl(ttl)
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="takeover_expired",
        ) as conn:
            row = self._lock_effect(conn, effect_id, include_stream=False, coordination_token=coordination_token)
            database_now = read_landscape_decision_time(conn)
            lease_live = lease_is_live(conn, effect_id, sink_effects_table.c.lease_expires_at >= database_now)
            if row.state == SinkEffectState.FINALIZED.value:
                raise LandscapeRecordError("finalized sink effect cannot be taken over")
            if row.state != SinkEffectState.IN_FLIGHT.value:
                raise LandscapeRecordError("sink effect lease has not expired")
            if lease_live:
                raise SinkEffectLeaseLiveError("sink effect lease has not expired")
            generation = int(row.generation) + 1
            # Bind eligibility and issuance to this one post-lock sample.
            expires_at = database_now + _aligned_lease_ttl(conn, ttl)
            conn.execute(
                sink_effects_table.update()
                .where(
                    sink_effects_table.c.effect_id == effect_id,
                    sink_effects_table.c.state == SinkEffectState.IN_FLIGHT.value,
                    sink_effects_table.c.generation == row.generation,
                )
                .values(
                    lease_owner=owner,
                    generation=generation,
                    lease_heartbeat_at=database_now,
                    lease_expires_at=expires_at,
                    updated_at=database_now,
                )
            )
            record_issued_deadline(
                conn,
                key=DeadlineKey(DeadlineKind.SINK_EFFECT, (effect_id,)),
                expires_at=expires_at,
                window_seconds=_aligned_lease_ttl(conn, ttl).total_seconds(),
            )
            return SinkEffectLease(effect_id, owner, generation, expires_at)

    def lease_validity_seconds(self, effect_id: str) -> float | None:
        """Seconds the effect's lease stays live at Landscape database time; ``None`` once it has lapsed or never existed.

        Both operands come from the database: the stored deadline and a fresh
        Landscape sample (ADR-047). This unlocked estimate is advisory; a
        subsequent mutation rechecks eligibility under its locks. A caller
        pacing a wait for a foreign lease uses this instead of subtracting the deadline from its
        own process clock, so its budget and the repository's takeover
        decision are measured on the same clock.
        """
        _require_hash(effect_id, "effect_id")
        with self._db.read_only_connection() as conn:
            deadline = conn.execute(
                select(sink_effects_table.c.lease_expires_at).where(sink_effects_table.c.effect_id == effect_id)
            ).scalar_one_or_none()
            if deadline is None:
                return None
            database_now = read_landscape_decision_time(conn)
        remaining = (_utc(deadline) - database_now).total_seconds()
        return None if remaining < 0.0 else remaining

    def published_before(self, effect_id: str, *, predecessor_effect_id: str | None) -> ArtifactDescriptor | None:
        """Return what the latest earlier effect that published left at the target; None if none of them did."""
        if predecessor_effect_id is None:
            return None
        with self._db.read_only_connection() as conn:
            return published_before(conn, effect_id=effect_id, predecessor_effect_id=predecessor_effect_id)

    def begin_attempt(
        self, request: SinkEffectAttemptRequest | SinkEffectAttempt, *, coordination_token: CoordinationToken
    ) -> SinkEffectAttempt:
        """Persist an intent, or admit a member's first direct HTTP send under its own intent."""
        if type(request) not in (SinkEffectAttemptRequest, SinkEffectAttempt):
            raise TypeError("request must be exact SinkEffectAttemptRequest or SinkEffectAttempt")
        require_no_active_transaction(self._db.engine)
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="begin_attempt",
        ) as conn:
            effect = self._lock_effect(conn, request.effect_id, include_stream=True, coordination_token=coordination_token)
            self._validate_attempt_authority(effect, request)
            if isinstance(request, SinkEffectAttempt):
                operation = self._lock_operation(conn, request.effect_id)
                locked = self._lock_attempt(conn, request.attempt_id)
                if (
                    self._pending_http.get(request.attempt_id) is not request
                    or request.member_ordinal is None
                    or request.call_kind != CallType.HTTP.value
                    or request.state is not SinkEffectAttemptState.INTENT
                    or self._attempt_loader.load(locked) != request
                    or not lease_is_live(
                        conn, request.effect_id, sink_effects_table.c.lease_expires_at >= read_landscape_decision_time(conn)
                    )
                ):
                    raise LandscapeRecordError("member send requires its own active HTTP intent")
                attempt = request
                timestamp = now()
                deferred = False
            else:
                if request.member_ordinal is not None:
                    member = conn.execute(
                        select(sink_effect_members_table)
                        .where(
                            sink_effect_members_table.c.effect_id == request.effect_id,
                            sink_effect_members_table.c.ordinal == request.member_ordinal,
                        )
                        .with_for_update()
                    ).fetchone()
                    if member is None:
                        raise LandscapeRecordError("sink effect attempt references a missing member")
                operation = self._lock_operation(conn, request.effect_id)
                if request.require_first_commit and _delivery_begun(conn, request.effect_id, request.member_ordinal):
                    raise SinkDeliveryAlreadyBegun("sink delivery already has a commit attempt")
                ordinal, existing_intent = _open_or_next_attempt_on(conn, request)
                if existing_intent is not None:
                    if effect.input_kind == SinkEffectInputKind.PIPELINE_MEMBERS.value:
                        require_sink_members_on(conn, run_id=effect.run_id, effect_id=request.effect_id, ordinal=request.member_ordinal)
                    return existing_intent
                attempt_id = sink_effect_attempt_id(
                    effect_id=request.effect_id,
                    member_ordinal=request.member_ordinal,
                    generation=request.generation,
                    action=request.action.value,
                    request_hash=request.request_hash,
                    ordinal=ordinal,
                )
                timestamp = now()
                conn.execute(
                    sink_effect_attempts_table.insert().values(
                        attempt_id=attempt_id,
                        attempt_ordinal=ordinal,
                        effect_id=request.effect_id,
                        member_ordinal=request.member_ordinal,
                        generation=request.generation,
                        action=request.action.value,
                        call_kind=request.call_kind.value,
                        request_hash=request.request_hash,
                        state=SinkEffectAttemptState.INTENT.value,
                        evidence_json=None,
                        evidence_hash=None,
                        started_at=timestamp,
                        completed_at=None,
                        latency_ms=None,
                    )
                )
                if request.member_ordinal is not None and request.action in {
                    SinkEffectAttemptAction.COMMIT,
                    SinkEffectAttemptAction.RECONCILE,
                }:
                    conn.execute(
                        sink_effect_members_table.update()
                        .where(
                            sink_effect_members_table.c.effect_id == request.effect_id,
                            sink_effect_members_table.c.ordinal == request.member_ordinal,
                            sink_effect_members_table.c.member_state != SinkEffectState.FINALIZED.value,
                        )
                        .values(member_state=SinkEffectState.IN_FLIGHT.value)
                    )
                if effect.input_kind == SinkEffectInputKind.PIPELINE_MEMBERS.value:
                    require_sink_members_on(conn, run_id=effect.run_id, effect_id=request.effect_id, ordinal=request.member_ordinal)
                row = conn.execute(select(sink_effect_attempts_table).where(sink_effect_attempts_table.c.attempt_id == attempt_id)).one()
                attempt = self._attempt_loader.load(row)
                deferred = request.local_inspection or (request.member_ordinal is not None and request.call_kind is CallType.HTTP)
            if not deferred:
                self._insert_call(conn, operation_id=operation.operation_id, attempt=attempt, timestamp=timestamp)
        # Only a committed dispatch consumes the original member intent.
        if deferred:
            self._pending_http[attempt.attempt_id] = attempt
        else:
            self._dispatches[attempt.attempt_id] = attempt
            if isinstance(request, SinkEffectAttempt):
                del self._pending_http[attempt.attempt_id]
        return attempt

    def get_attempts(self, effect_id: str) -> tuple[SinkEffectAttempt, ...]:
        _require_hash(effect_id, "effect_id")
        with self._db.read_only_connection() as conn:
            rows = conn.execute(
                select(sink_effect_attempts_table)
                .where(sink_effect_attempts_table.c.effect_id == effect_id)
                .order_by(sink_effect_attempts_table.c.attempt_ordinal)
            ).fetchall()
        return tuple(self._attempt_loader.load(row) for row in rows)

    def record_attempt_result(
        self,
        result: SinkEffectAttemptResult | SinkEffectAttemptRefusal,
        *,
        coordination_token: CoordinationToken,
        late_return: SinkEffectAttempt | None = None,
    ) -> SinkEffectAttempt:
        if type(result) not in (SinkEffectAttemptResult, SinkEffectAttemptRefusal):
            raise TypeError("result must be exact SinkEffectAttemptResult or SinkEffectAttemptRefusal")
        refused = type(result) is SinkEffectAttemptRefusal
        state = SinkEffectAttemptState.ERROR if refused else SinkEffectAttemptState.RETURNED
        evidence_json = canonical_json(deep_thaw(result.evidence))
        evidence_hash = sha256(evidence_json.encode("utf-8")).hexdigest()
        if late_return is not None:
            if self._pending_http.get(result.attempt_id) is late_return:
                # A local inspection or nested send has no open summary.
                return late_return
            # Only the original dispatch object can spend this authority. A
            # read of the intent, even on this repository, has no such right.
            if (
                type(late_return) is not SinkEffectAttempt
                or self._dispatches.get(result.attempt_id) is not late_return
                or result.member_scoped != (late_return.member_ordinal is not None)
            ):
                raise LandscapeRecordError("late evidence requires its own dispatched sink attempt")
            with self._db.write_connection() as conn:
                operation = self._lock_operation(conn, late_return.effect_id)
                if operation.run_id != coordination_token.run_id:
                    raise LandscapeRecordError("late evidence belongs to another run")
                error_json = self._validate_result(conn, late_return, result, evidence_json)
                self._settle_call(
                    conn,
                    operation_id=operation.operation_id,
                    attempt=late_return,
                    timestamp=now(),
                    status=CallStatus.ERROR if error_json is not None else CallStatus.SUCCESS,
                    response_hash=None if error_json is not None else evidence_hash,
                    error_json=error_json,
                    latency_ms=result.latency_ms if result.member_timing is None else result.member_timing.latency_ms,
                    limiter_wait_ms=None if result.member_timing is None else result.member_timing.limiter_wait_ms,
                    late=True,
                )
            return late_return
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="record_attempt_result",
        ) as conn:
            optimistic = conn.execute(
                select(sink_effect_attempts_table).where(sink_effect_attempts_table.c.attempt_id == result.attempt_id)
            ).fetchone()
            if optimistic is None:
                raise LandscapeRecordError(f"sink effect attempt {result.attempt_id!r} does not exist")
            effect = self._lock_effect(conn, optimistic.effect_id, include_stream=True, coordination_token=coordination_token)
            operation = self._lock_operation(conn, optimistic.effect_id)
            attempt = self._lock_attempt(conn, result.attempt_id)
            if result.member_scoped != (attempt.member_ordinal is not None):
                raise LandscapeRecordError("attempt result scope disagrees with locked attempt")
            if attempt.state == state.value:
                if (
                    attempt.evidence_json == evidence_json
                    and attempt.evidence_hash == evidence_hash
                    and attempt.latency_ms == result.latency_ms
                ):
                    return self._attempt_loader.load(attempt)
                raise LandscapeRecordError("attempt result is divergent from the durable winner")
            if attempt.state != SinkEffectAttemptState.INTENT.value:
                raise LandscapeRecordError(f"attempt cannot return from state {attempt.state!r}")
            if effect.generation != attempt.generation:
                raise LandscapeRecordError("attempt result has stale generation")
            if effect.state == SinkEffectState.IN_FLIGHT.value and not lease_is_live(
                conn, effect.effect_id, sink_effects_table.c.lease_expires_at >= read_landscape_decision_time(conn)
            ):
                raise LandscapeRecordError("attempt result has stale lease authority")
            intent = self._attempt_loader.load(attempt)
            error_json = self._validate_result(conn, intent, result, evidence_json)
            timestamp = now()
            conn.execute(
                sink_effect_attempts_table.update()
                .where(
                    sink_effect_attempts_table.c.attempt_id == result.attempt_id,
                    sink_effect_attempts_table.c.state == SinkEffectAttemptState.INTENT.value,
                )
                .values(
                    state=state.value,
                    evidence_json=evidence_json,
                    evidence_hash=evidence_hash,
                    completed_at=timestamp,
                    latency_ms=result.latency_ms,
                )
            )
            self._settle_call(
                conn,
                operation_id=operation.operation_id,
                attempt=intent,
                timestamp=timestamp,
                status=CallStatus.ERROR if error_json is not None else CallStatus.SUCCESS,
                response_hash=None if error_json is not None else evidence_hash,
                error_json=error_json,
                latency_ms=result.latency_ms if result.member_timing is None else result.member_timing.latency_ms,
                limiter_wait_ms=None if result.member_timing is None else result.member_timing.limiter_wait_ms,
            )
            winner = conn.execute(
                select(sink_effect_attempts_table).where(sink_effect_attempts_table.c.attempt_id == result.attempt_id)
            ).one()
            return self._attempt_loader.load(winner)

    @classmethod
    def _validate_result(
        cls, conn: Connection, attempt: SinkEffectAttempt, result: SinkEffectAttemptResult | SinkEffectAttemptRefusal, evidence_json: str
    ) -> str | None:
        """Validate the answer and return any error that belongs on the call."""
        if type(result) is SinkEffectAttemptRefusal:
            if attempt.action is SinkEffectAttemptAction.INSPECT:
                raise LandscapeRecordError("A limiter refusal requires a member commit or reconciliation")
            return evidence_json
        returned = decode_sink_effect_returned_result(attempt.action, evidence_json)
        if type(returned) is SinkEffectCommitResult and attempt.member_ordinal is not None:
            # A diversion can be a valid sink result despite an unsent provider request.
            failure = returned.member_limiter_refusal(attempt.member_ordinal)
            if failure is not None:
                if result.member_timing is None:
                    raise LandscapeRecordError("A limiter diversion requires member transport measurements")
                return canonical_json(result.member_timing.admission_failure(failure))
        if attempt.member_ordinal is None and (type(returned) is SinkEffectCommitResult or type(returned) is SinkEffectReconcileResult):
            cls._require_partition_within_members(conn, attempt.effect_id, returned)
        return None

    @staticmethod
    def _require_partition_within_members(
        conn: Connection,
        effect_id: str,
        returned: SinkEffectCommitResult | SinkEffectReconcileResult,
    ) -> None:
        """Refuse an effect-level partition naming anything but distinct durable members.

        The attempt constructor already refused it against the coordinator's
        members; reaching here means the coordinator stated the wrong members.
        """
        if returned.accepted_ordinals is None or returned.diverted_ordinals is None:
            return
        claimed = (*returned.accepted_ordinals, *returned.diverted_ordinals)
        durable = set(
            conn.execute(select(sink_effect_members_table.c.ordinal).where(sink_effect_members_table.c.effect_id == effect_id)).scalars()
        )
        if len(set(claimed)) != len(claimed) or not durable.issuperset(claimed):
            raise LandscapeRecordError("effect-level attempt result partition names ordinals outside the effect's durable members")

    def complete_member_result(
        self,
        attempt_id: str,
        result: SinkEffectCommitResult | SinkEffectReconcileResult,
        *,
        lease: SinkEffectLease,
        coordination_token: CoordinationToken,
    ) -> None:
        """Persist one returned member result under its effect generation fence."""
        _require_hash(attempt_id, "attempt_id")
        if type(result) not in {SinkEffectCommitResult, SinkEffectReconcileResult}:
            raise TypeError("member result must be an exact commit or reconcile result")
        if type(lease) is not SinkEffectLease:
            raise TypeError("lease must be an exact SinkEffectLease")
        encoded_result = canonical_json(deep_thaw(encode_sink_effect_returned_result(result)))
        evidence_hash = sha256(canonical_json(deep_thaw(result.evidence)).encode("utf-8")).hexdigest()
        descriptor = result.descriptor
        descriptor_hash = (
            None
            if descriptor is None
            else sha256(
                canonical_json(
                    {
                        "artifact_type": descriptor.artifact_type,
                        "content_hash": descriptor.content_hash,
                        "metadata": None if descriptor.metadata is None else deep_thaw(descriptor.metadata),
                        "path_or_uri": descriptor.path_or_uri,
                        "size_bytes": descriptor.size_bytes,
                    }
                ).encode("utf-8")
            ).hexdigest()
        )
        if isinstance(result, SinkEffectCommitResult) or result.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR:
            next_state = SinkEffectState.FINALIZED
        elif result.kind is SinkEffectReconcileKind.NOT_APPLIED:
            next_state = SinkEffectState.PREPARED
        else:
            next_state = SinkEffectState.IN_FLIGHT

        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="complete_member_result",
        ) as conn:
            optimistic = conn.execute(
                select(sink_effect_attempts_table).where(sink_effect_attempts_table.c.attempt_id == attempt_id)
            ).fetchone()
            if optimistic is None:
                raise LandscapeRecordError(f"sink effect attempt {attempt_id!r} does not exist")
            effect = self._lock_effect(conn, optimistic.effect_id, include_stream=True, coordination_token=coordination_token)
            attempt = self._lock_attempt(conn, attempt_id)
            database_now = read_landscape_decision_time(conn)
            lease_live = lease_is_live(conn, str(effect.effect_id), sink_effects_table.c.lease_expires_at >= database_now)
            if (
                lease.effect_id != effect.effect_id
                or effect.state != SinkEffectState.IN_FLIGHT.value
                or effect.lease_owner != lease.owner
                or effect.generation != lease.generation
                or not lease_live
            ):
                raise LandscapeRecordError("member result has stale lease authority")
            if attempt.member_ordinal is None:
                raise LandscapeRecordError("member result requires a member-scoped attempt")
            expected_action = (
                SinkEffectAttemptAction.COMMIT.value if type(result) is SinkEffectCommitResult else SinkEffectAttemptAction.RECONCILE.value
            )
            if attempt.action != expected_action or attempt.state != SinkEffectAttemptState.RETURNED.value:
                raise LandscapeRecordError("member result does not match a returned member attempt")
            if attempt.generation > lease.generation:
                raise LandscapeRecordError("member result has impossible future generation")
            self._attempt_loader.require_identity(attempt)
            if attempt.evidence_json != encoded_result:
                raise LandscapeRecordError("member result differs from the durable returned attempt")
            member = conn.execute(
                select(sink_effect_members_table)
                .where(
                    sink_effect_members_table.c.effect_id == effect.effect_id,
                    sink_effect_members_table.c.ordinal == attempt.member_ordinal,
                )
                .with_for_update()
            ).fetchone()
            if member is None:
                raise LandscapeRecordError("member result references a missing member")
            if member.member_state == SinkEffectState.FINALIZED.value:
                if descriptor_hash is None:
                    raise LandscapeRecordError("finalized member result is missing the winning descriptor")
                if member.descriptor_hash != descriptor_hash:
                    raise LandscapeRecordError("finalized member result descriptor is divergent")
                if member.evidence_hash != evidence_hash:
                    raise LandscapeRecordError("finalized member result evidence is divergent")
                require_sink_members_on(conn, run_id=effect.run_id, effect_id=effect.effect_id, ordinal=attempt.member_ordinal)
                return
            disposition, reason_hash = self._member_result_disposition(result, member_ordinal=int(attempt.member_ordinal))
            values: dict[str, object] = {
                "prepared_disposition": disposition,
                "member_state": next_state.value,
                "descriptor_hash": descriptor_hash,
                "evidence_hash": evidence_hash,
            }
            if reason_hash is not None:
                values["reason_hash"] = reason_hash
            updated = conn.execute(
                sink_effect_members_table.update()
                .where(
                    sink_effect_members_table.c.effect_id == effect.effect_id,
                    sink_effect_members_table.c.ordinal == attempt.member_ordinal,
                    sink_effect_members_table.c.member_state != SinkEffectState.FINALIZED.value,
                )
                .values(**values)
            )
            if updated.rowcount != 1:
                raise LandscapeRecordError("sink effect member result was not recorded")
            require_sink_members_on(conn, run_id=effect.run_id, effect_id=effect.effect_id, ordinal=attempt.member_ordinal)

    @staticmethod
    def _member_result_disposition(
        result: SinkEffectCommitResult | SinkEffectReconcileResult,
        *,
        member_ordinal: int,
    ) -> tuple[str, str | None]:
        """Classify one member result as accepted or diverted-with-attribution.

        A member commit that diverted its own ordinal must carry exact durable
        attribution in its result evidence; anything else fails closed rather
        than recording an unattributed diversion.
        """
        if not isinstance(result, SinkEffectCommitResult) or member_ordinal not in set(result.diverted_ordinals):
            return "accepted", None
        evidence = deep_thaw(result.evidence)
        if type(evidence) is not dict:
            raise LandscapeRecordError("diverted member result evidence must be an object")
        raw_attribution = None
        if "diversion_attribution" in evidence:
            raw_attribution = evidence["diversion_attribution"]
        if type(raw_attribution) is not list:
            raise LandscapeRecordError("diverted member result requires diversion attribution evidence")
        for item in raw_attribution:
            if (
                type(item) is not dict
                or set(item) != {"error_hash", "ordinal", "reason_hash"}
                or type(item["ordinal"]) is not int
                or item["ordinal"] < 0
                or type(item["reason_hash"]) is not str
                or _LOWER_HEX_64.fullmatch(item["reason_hash"]) is None
                or type(item["error_hash"]) is not str
                or re.fullmatch(r"[0-9a-f]{16}", item["error_hash"]) is None
            ):
                raise LandscapeRecordError("diverted member result attribution is invalid")
            if item["ordinal"] == member_ordinal:
                return "diverted", item["reason_hash"]
        raise LandscapeRecordError("diverted member result attribution does not cover the member ordinal")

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
        _require_hash(attempt_id, "attempt_id")
        if recovery_lease is not None and type(recovery_lease) is not SinkEffectLease:
            raise TypeError("recovery_lease must be exact SinkEffectLease or None")
        if member_timing is not None and type(member_timing) is not MemberCallTiming:
            raise TypeError("member_timing must be exact MemberCallTiming or None")
        if cause is SinkEffectResponseLostCause.NOT_SENT and (member_timing is None or not member_timing.nothing_was_sent):
            raise ValueError("a write is recorded as not sent only when its client reported it")
        evidence = response_lost_evidence(cause, refusal_type, () if member_timing is None else member_timing.statuses)
        evidence_json = canonical_json(evidence)
        evidence_hash = sha256(evidence_json.encode("utf-8")).hexdigest()
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="mark_response_lost",
        ) as conn:
            optimistic = conn.execute(
                select(sink_effect_attempts_table).where(sink_effect_attempts_table.c.attempt_id == attempt_id)
            ).fetchone()
            if optimistic is None:
                raise LandscapeRecordError(f"sink effect attempt {attempt_id!r} does not exist")
            effect = self._lock_effect(conn, optimistic.effect_id, include_stream=True, coordination_token=coordination_token)
            operation = self._lock_operation(conn, optimistic.effect_id)
            attempt = self._lock_attempt(conn, attempt_id)
            timestamp = now()
            database_now = read_landscape_decision_time(conn)
            lease_live = lease_is_live(conn, str(effect.effect_id), sink_effects_table.c.lease_expires_at >= database_now)
            if recovery_lease is None:
                if effect.generation != attempt.generation:
                    raise LandscapeRecordError("response-lost classification has stale generation")
                if effect.state == SinkEffectState.IN_FLIGHT.value and not lease_live:
                    raise LandscapeRecordError("response-lost classification has stale lease authority")
            elif (
                recovery_lease.effect_id != effect.effect_id
                or effect.state != SinkEffectState.IN_FLIGHT.value
                or effect.lease_owner != recovery_lease.owner
                or effect.generation != recovery_lease.generation
                or not lease_live
                or attempt.generation > recovery_lease.generation
            ):
                raise LandscapeRecordError("response-lost recovery has stale lease authority")
            if attempt.state == SinkEffectAttemptState.RESPONSE_LOST.value:
                return self._attempt_loader.load(attempt)
            if attempt.state != SinkEffectAttemptState.INTENT.value:
                raise LandscapeRecordError(f"attempt cannot become response-lost from state {attempt.state!r}")
            if member_timing is not None and (attempt.member_ordinal is None or recovery_lease is not None):
                raise LandscapeRecordError("Transport measurements require a current member attempt")
            limiter_wait_ms = None if member_timing is None else member_timing.limiter_wait_ms
            duration_ms = (timestamp - _utc(attempt.started_at)).total_seconds() * 1_000
            latency_ms = max(0.0, duration_ms - (limiter_wait_ms if limiter_wait_ms is not None else 0.0))
            call_latency_ms: float | None = latency_ms
            if member_timing is not None:
                call_latency_ms = member_timing.latency_ms
            elif attempt.member_ordinal is not None and attempt.call_kind == CallType.HTTP.value:
                # A recovered intent spans downtime. Only the lost worker could measure the send.
                call_latency_ms = None
            conn.execute(
                sink_effect_attempts_table.update()
                .where(
                    sink_effect_attempts_table.c.attempt_id == attempt_id,
                    sink_effect_attempts_table.c.state == SinkEffectAttemptState.INTENT.value,
                )
                .values(
                    state=SinkEffectAttemptState.RESPONSE_LOST.value,
                    evidence_json=evidence_json,
                    evidence_hash=evidence_hash,
                    completed_at=timestamp,
                    latency_ms=latency_ms,
                )
            )
            self._settle_call(
                conn,
                operation_id=operation.operation_id,
                attempt=self._attempt_loader.load(attempt),
                timestamp=timestamp,
                status=CallStatus.ERROR,
                response_hash=None,
                error_json=evidence_json,
                latency_ms=call_latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                recovery=recovery_lease is not None,
            )
            winner = conn.execute(select(sink_effect_attempts_table).where(sink_effect_attempts_table.c.attempt_id == attempt_id)).one()
            return self._attempt_loader.load(winner)

    def _lock_effect(
        self,
        conn: Connection,
        effect_id: str,
        *,
        include_stream: bool,
        coordination_token: CoordinationToken,
    ) -> Row[Any]:
        _require_hash(effect_id, "effect_id")
        optimistic = conn.execute(select(sink_effects_table).where(sink_effects_table.c.effect_id == effect_id)).fetchone()
        if optimistic is None:
            raise LandscapeRecordError(f"sink effect {effect_id!r} does not exist")
        if optimistic.run_id != coordination_token.run_id:
            # ADR-048 §2: the token proves leadership of ONE run; an effect of
            # another run is a cross-run write, refused before any lock.
            raise LandscapeRecordError(f"sink effect {effect_id!r} belongs to run {optimistic.run_id!r}, not the coordination token's run")
        if include_stream and optimistic.stream_id is not None:
            stream = conn.execute(
                select(sink_effect_streams_table).where(sink_effect_streams_table.c.stream_id == optimistic.stream_id).with_for_update()
            ).fetchone()
            if stream is None:
                raise LandscapeRecordError("sink effect stream disappeared")
        effect_ids = sorted({effect_id, optimistic.predecessor_effect_id} - {None})
        rows = conn.execute(
            select(sink_effects_table)
            .where(sink_effects_table.c.effect_id.in_(effect_ids))
            .order_by(sink_effects_table.c.effect_id)
            .with_for_update()
        ).fetchall()
        by_id = {row.effect_id: row for row in rows}
        if effect_id not in by_id:
            raise LandscapeRecordError("sink effect disappeared while locking")
        row = by_id[effect_id]
        self._after_effect_lock(self._backend_pid(conn), effect_id)
        return row

    @staticmethod
    def _require_predecessor_finalized(conn: Connection, effect: Row[Any]) -> None:
        if effect.predecessor_effect_id is None:
            return
        predecessor = conn.execute(
            select(sink_effects_table.c.state).where(sink_effects_table.c.effect_id == effect.predecessor_effect_id)
        ).fetchone()
        if predecessor is None or predecessor.state != SinkEffectState.FINALIZED.value:
            raise LandscapeRecordError("sink effect predecessor must be finalized")

    @staticmethod
    def _lock_operation(conn: Connection, effect_id: str) -> Row[Any]:
        row = conn.execute(select(operations_table).where(operations_table.c.sink_effect_id == effect_id).with_for_update()).fetchone()
        if row is None:
            raise LandscapeRecordError("sink effect operation is missing")
        return row

    @staticmethod
    def _lock_attempt(conn: Connection, attempt_id: str) -> Row[Any]:
        row = conn.execute(
            select(sink_effect_attempts_table).where(sink_effect_attempts_table.c.attempt_id == attempt_id).with_for_update()
        ).fetchone()
        if row is None:
            raise LandscapeRecordError(f"sink effect attempt {attempt_id!r} does not exist")
        return row

    @staticmethod
    def _validate_attempt_authority(effect: Row[Any], request: SinkEffectAttemptRequest | SinkEffectAttempt) -> None:
        if effect.generation != request.generation:
            raise LandscapeRecordError("sink effect attempt has stale generation")
        if request.action is SinkEffectAttemptAction.INSPECT:
            if effect.state not in {SinkEffectState.RESERVED.value, SinkEffectState.PREPARED.value}:
                raise LandscapeRecordError("inspect attempt requires reserved or prepared effect")
        elif effect.state != SinkEffectState.IN_FLIGHT.value:
            raise LandscapeRecordError("commit/reconcile attempt requires an in-flight effect")
        if effect.descriptor_mode == SinkEffectDescriptorMode.NO_PUBLICATION.value and request.action is SinkEffectAttemptAction.COMMIT:
            raise LandscapeRecordError("no-publication effect cannot begin a commit attempt")

    def _settle_call(
        self,
        conn: Connection,
        *,
        operation_id: str,
        attempt: SinkEffectAttempt,
        timestamp: datetime,
        status: CallStatus,
        response_hash: str | None,
        error_json: str | None,
        latency_ms: float | None,
        limiter_wait_ms: float | None,
        late: bool = False,
        recovery: bool = False,
    ) -> None:
        validate_call_admission_outcome(
            call_type=self._call_type(attempt.call_kind),
            status=status,
            error_data=decode_call_error(error_json),
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            has_response=response_hash is not None,
            has_provider_usage=False,
        )
        # A local inspection, a nested send's summary and a direct member
        # refused before dispatch have only a finished call. A dispatch whose
        # commit was not confirmed may have left its row.
        if (
            not late
            and attempt.attempt_id not in self._dispatches
            and attempt.call_kind == CallType.HTTP.value
            and (attempt.member_ordinal is not None or attempt.action is SinkEffectAttemptAction.INSPECT)
            and (
                (attempt.member_ordinal is None and attempt.attempt_id in self._pending_http)
                or conn.scalar(select(calls_table.c.call_id).where(calls_table.c.call_id == attempt.attempt_id)) is None
            )
        ):
            self._insert_call(
                conn,
                operation_id=operation_id,
                attempt=attempt,
                timestamp=timestamp,
                status=status,
                response_hash=response_hash,
                error_json=error_json,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
            )
            return
        result = conn.execute(
            calls_table.update()
            .where(
                calls_table.c.call_id == attempt.attempt_id,
                calls_table.c.operation_id == operation_id,
                calls_table.c.call_type == attempt.call_kind,
                calls_table.c.request_hash == attempt.request_hash,
                calls_table.c.effect_class == self._effect_class(attempt).value,
                calls_table.c.status == CallStatus.SENT.value,
                calls_table.c.settled_at.is_(None),
            )
            .values(
                status=status.value,
                response_hash=response_hash,
                error_json=error_json,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                settled_at=timestamp,
            )
        )
        if result.rowcount != 1:
            if late or recovery:
                # Recovery still owns the intent. Whichever process first
                # settled the call owns its immutable outcome.
                dispatched = conn.execute(
                    select(calls_table.c.status).where(
                        calls_table.c.call_id == attempt.attempt_id,
                        calls_table.c.operation_id == operation_id,
                        calls_table.c.call_type == attempt.call_kind,
                        calls_table.c.request_hash == attempt.request_hash,
                        calls_table.c.effect_class == self._effect_class(attempt).value,
                        calls_table.c.settled_at.is_not(None),
                    )
                ).scalar_one_or_none()
                if dispatched in (CallStatus.SUCCESS.value, CallStatus.ERROR.value):
                    return
            raise LandscapeRecordError("sink effect settlement requires its matching sent call")

    @staticmethod
    def _effect_class(attempt: SinkEffectAttempt) -> CallEffect:
        return CallEffect.CHANGES if attempt.action is SinkEffectAttemptAction.COMMIT else CallEffect.READS

    @classmethod
    def _insert_call(
        cls,
        conn: Connection,
        *,
        operation_id: str,
        attempt: SinkEffectAttempt,
        timestamp: datetime,
        status: CallStatus = CallStatus.SENT,
        response_hash: str | None = None,
        error_json: str | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
    ) -> None:
        current = conn.scalar(select(func.max(calls_table.c.call_index)).where(calls_table.c.operation_id == operation_id))
        call_index = 0 if current is None else int(current) + 1
        conn.execute(
            calls_table.insert().values(
                call_id=attempt.attempt_id,
                state_id=None,
                operation_id=operation_id,
                call_index=call_index,
                call_type=attempt.call_kind,
                status=status.value,
                effect_class=cls._effect_class(attempt).value,
                settled_at=None if status is CallStatus.SENT else timestamp,
                request_hash=attempt.request_hash,
                request_ref=None,
                response_hash=response_hash,
                response_ref=None,
                approved_prompt_artifact_hash=None,
                error_json=error_json,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                created_at=timestamp,
            )
        )

    @staticmethod
    def _call_type(call_kind: str) -> CallType:
        try:
            return CallType(call_kind)
        except ValueError as exc:
            raise LandscapeRecordError(f"sink effect attempt has unknown call kind {call_kind!r}") from exc

    @staticmethod
    def _validate_owner(owner: str) -> None:
        if not owner.strip():
            raise ValueError("lease owner must be non-empty")
        if len(owner) > 128:
            raise ValueError("lease owner exceeds 128 characters")

    @staticmethod
    def _backend_pid(conn: Connection) -> int:
        if conn.dialect.name == "postgresql":
            return int(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
        return id(conn.connection)

    def _after_effect_lock(self, _backend_pid: int, _effect_id: str) -> None:
        """Deterministic contention seam used only by real-backend tests."""


__all__ = [
    "RESULT_REFUSAL_TYPE_NAMES",
    "SinkEffectAttemptRequest",
    "SinkEffectAttemptResult",
    "SinkEffectLease",
    "SinkEffectLifecycle",
    "error_answers",
    "response_lost_evidence",
]
