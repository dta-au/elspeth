"""Read models over scheduler work items: counts, summaries, quiescence.

Read-only aggregation queries plus the shared quiescence/unresolved
predicates the engine's invariant checks are built on. No writes, no
events. Extracted from ``TokenSchedulerRepository``
(archived issue elspeth-ef9c36d767).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from itertools import groupby
from operator import itemgetter
from types import MappingProxyType

from sqlalchemy import ColumnElement, and_, case, func, or_, select, true
from sqlalchemy.engine import RowMapping
from sqlalchemy.sql import FromClause

from elspeth.contracts.enums import TerminalOutcome
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.scheduler import (
    CHILDREN_OWED_PAIRS,
    FINISHED_IN_CLAIM_PAIRS,
    FOLLOWER_RESULT_PAIRS,
    FollowerResultFact,
    RemainingWork,
    SchedulerEventType,
    TokenWorkStatus,
)
from elspeth.contracts.sink_effects import SinkEffectState
from elspeth.core.canonical import canonical_json
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.database import Tier1Engine, _maybe_serialize_shared_connection
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.scheduler.ended_leases import failing_worker_of_item, has_left_the_run
from elspeth.core.landscape.scheduler.work_items import work_item_id
from elspeth.core.landscape.schema import (
    pending_sink_bundle_clause,
    run_workers_table,
    scheduler_events_table,
    sink_effect_members_table,
    sink_effects_table,
    token_outcomes_table,
    token_work_items_table,
    undecided_failed_work_clause,
)

# Only exact canonical encodings written by a follower are admissible.
# The vocabulary is fixed. Build it once for all runs and retry snapshots.
_FOLLOWER_FACTS = tuple(FollowerResultFact(outcome, path) for outcome, path in FOLLOWER_RESULT_PAIRS)
_FOLLOWER_BY_CONTEXT = MappingProxyType({canonical_json(fact.event_context()): fact for fact in _FOLLOWER_FACTS})
_FINISHED_BY_PAIR = MappingProxyType(
    {(fact.outcome, fact.path): fact for fact in _FOLLOWER_FACTS if (fact.outcome, fact.path) in FINISHED_IN_CLAIM_PAIRS}
)


def _recorded_by_the_item(disposition: FromClause, claimed_by: FromClause) -> ColumnElement[bool]:
    """Whether the claim ``claimed_by`` of ``disposition``, or a lost claim of the same item, recorded the token's outcome.

    An outcome does not name its claim, and only a claim's holder can record
    a finished row's outcome. A hold at a barrier and a return to the queue on
    resume both prove that the token was undecided at that point. Every claim
    after the last such event, or after the token's start, could have recorded
    the outcome. A token has one open item at a time, so no claim of it stays
    open across such an event; this check does not detect a history in which
    one does. For the same reason an outcome of the token that was written
    before a barrier hold is counted as well: nothing places an outcome before
    or after that hold.

    The re-claim of a lost item closes it with the outcome the lost claim
    recorded, and that close is the item's one result. An error in place of the
    close leaves the same evidence. Each other claim must therefore lead to the
    next claim of the item through its own ``recover_expired_lease`` event, which
    ended its right to write, and each such event must belong to one of them.
    """
    undecided = scheduler_events_table.alias("follower_undecided")
    other = scheduler_events_table.alias("follower_other_claim")
    recovery = scheduler_events_table.alias("follower_recovery")
    following = scheduler_events_table.alias("follower_next_claim")
    recoverer = run_workers_table.alias("follower_recoverer")
    e, claim, o, x, n = disposition.c, claimed_by.c, other.c, recovery.c, following.c
    claimed, recovered = SchedulerEventType.CLAIM_READY.value, SchedulerEventType.RECOVER_EXPIRED_LEASE.value
    last_undecided = (
        select(func.coalesce(func.max(undecided.c.seq), 0))
        .where(
            undecided.c.run_id == e.run_id,
            undecided.c.token_id == e.token_id,
            undecided.c.seq < claim.seq,
            undecided.c.event_type.in_((SchedulerEventType.MARK_BLOCKED.value, SchedulerEventType.RESUME_REQUEUE_FAILED.value)),
        )
        # Used inside other subqueries, where SQLAlchemy does not correlate it
        # by itself: it would read every token's events instead.
        .correlate(disposition, claimed_by)
        .scalar_subquery()
    )

    def count_since_undecided(event_type: str) -> ColumnElement[int]:
        found = scheduler_events_table.alias(f"follower_{event_type}")
        return (
            select(func.count())
            .select_from(found)
            .where(
                found.c.run_id == e.run_id,
                found.c.token_id == e.token_id,
                found.c.event_type == event_type,
                found.c.seq > last_undecided,
            )
            .correlate(disposition, claimed_by)
            .scalar_subquery()
        )

    leads_to_the_next_claim = (
        select(x.seq)
        .select_from(
            recovery.join(following, and_(n.run_id == x.run_id, n.work_item_id == x.work_item_id)).join(
                recoverer, and_(recoverer.c.run_id == x.run_id, recoverer.c.worker_id == x.caller_owner)
            )
        )
        .where(
            x.run_id == o.run_id,
            x.token_id == o.token_id,
            x.node_id.is_not_distinct_from(o.node_id),
            x.event_type == recovered,
            x.seq > o.seq,
            x.context_json == '{"previous_work_item_id":"' + o.work_item_id + '"}',
            x.from_status == TokenWorkStatus.LEASED.value,
            x.to_status == TokenWorkStatus.READY.value,
            x.from_lease_owner == o.to_lease_owner,
            x.to_lease_owner.is_(None),
            x.to_lease_expires_at.is_(None),
            x.from_attempt == o.to_attempt,
            x.to_attempt == o.to_attempt + 1,
            recoverer.c.role == "leader",
            n.token_id == x.token_id,
            n.node_id.is_not_distinct_from(x.node_id),
            n.event_type == claimed,
            n.seq > x.seq,
            n.from_attempt == x.to_attempt,
            n.to_attempt == x.to_attempt,
        )
        .correlate(other)
        .exists()
    )
    return and_(
        count_since_undecided(claimed) == count_since_undecided(recovered) + 1,
        ~select(o.seq)
        .where(
            o.run_id == e.run_id,
            o.token_id == e.token_id,
            o.event_type == claimed,
            o.seq != claim.seq,
            o.seq > last_undecided,
            ~leads_to_the_next_claim,
        )
        .correlate(disposition, claimed_by)
        .exists(),
    )


def _sink_handoff(park: RowMapping, suffix: Sequence[RowMapping]) -> bool:
    """Follow a parked item through optional leader claim and durable sink completion.

    A leader may deliver its own park directly. A follower's park first
    changes hands through CLAIM_PENDING_SINK. Each new owner must have its
    own registration in this run, including a replacement leader.
    """
    owner = park["to_lease_owner"]
    if (
        park["to_status"] != TokenWorkStatus.PENDING_SINK
        or not owner
        or owner != park["registered_worker"]
        or park["registered_role"] not in ("leader", "follower")
        or park["to_lease_expires_at"] is not None
        or not park["complete_bundle"]
    ):
        return False
    if not suffix:
        return park["status"] == TokenWorkStatus.PENDING_SINK and park["lease_owner"] == owner and park["lease_expires_at"] is None

    delivery = park
    if suffix[0]["event_type"] == SchedulerEventType.CLAIM_PENDING_SINK:
        delivery = suffix[0]
        if (
            delivery["from_status"] != TokenWorkStatus.PENDING_SINK
            or delivery["from_lease_owner"] != owner
            or delivery["from_lease_expires_at"] is not None
            or delivery["to_status"] != TokenWorkStatus.LEASED
            or not delivery["to_lease_owner"]
            or delivery["to_lease_owner"] != delivery["registered_worker"]
            or delivery["caller_owner"] != delivery["to_lease_owner"]
            or delivery["registered_role"] != "leader"
            or delivery["to_lease_expires_at"] is None
        ):
            return False
        owner = delivery["to_lease_owner"]
        suffix = suffix[1:]
        if not suffix:
            return (
                delivery["status"] == TokenWorkStatus.LEASED
                and delivery["lease_owner"] == owner
                and delivery["lease_expires_at"] is not None
            )

    if len(suffix) != 1 or delivery["registered_role"] != "leader":
        return False
    terminal = suffix[0]
    return (
        terminal["event_type"] == SchedulerEventType.MARK_PENDING_SINK_TERMINAL
        and terminal["from_status"] == delivery["to_status"]
        and terminal["from_lease_owner"] == terminal["caller_owner"] == owner
        and (terminal["from_lease_expires_at"] is None) == (delivery["to_lease_expires_at"] is None)
        and terminal["to_status"] == terminal["status"] == TokenWorkStatus.TERMINAL
        and terminal["to_lease_owner"] is None
        and terminal["lease_owner"] is None
        and terminal["to_lease_expires_at"] is None
        and terminal["lease_expires_at"] is None
        and bool(terminal["decided_sink"])
    )


def _peer_handoff(history: Sequence[RowMapping], caller_owner: str, expected: tuple[str, str, str | None]) -> bool:
    """Follow the peer's original claim through any leader-fenced retry to its current disposition."""
    initial = history[0]
    if initial["to_lease_owner"] == caller_owner or (initial["token_id"], initial["row_id"], initial["node_id"]) != expected:
        return False
    current_id = initial["pending_id"]
    attempt = initial["to_attempt"]
    if current_id != work_item_id(initial["run_id"], expected[0], expected[2], attempt):
        return False
    offset = 0
    while True:
        claim = history[offset]
        peer = claim["to_lease_owner"]
        if (
            not peer
            or peer != claim["registered_worker"]
            or claim["event_work"] != current_id
            or claim["event_type"] != SchedulerEventType.CLAIM_READY
            or claim["from_status"] != TokenWorkStatus.READY
            or claim["to_status"] != TokenWorkStatus.LEASED
            or claim["from_lease_owner"] is not None
            or claim["caller_owner"] != peer
            or claim["from_attempt"] != attempt
            or claim["to_attempt"] != attempt
        ):
            return False
        if current_id == claim["work_item_id"]:
            break
        # The original producer can still hold the old ID when the leader has
        # returned the row to READY and even finished processing it itself:
        # after it reaped the peer, or after the peer failed the row and left.
        returned = offset + 1
        returned_as = (SchedulerEventType.RECOVER_EXPIRED_LEASE, TokenWorkStatus.LEASED, peer)
        if returned < len(history) and history[returned]["event_type"] == SchedulerEventType.MARK_FAILED:
            if not _failed_by(history[returned], peer, current_id, attempt):
                return False
            returned += 1
            returned_as = (SchedulerEventType.RESUME_REQUEUE_FAILED, TokenWorkStatus.FAILED, None)
        if returned + 1 >= len(history):
            return False
        recovery = history[returned]
        successor = work_item_id(claim["run_id"], expected[0], expected[2], attempt + 1)
        if (
            (recovery["event_type"], recovery["from_status"], recovery["from_lease_owner"]) != returned_as
            or recovery["event_work"] != successor
            or recovery["context_json"] != canonical_json({"previous_work_item_id": current_id})
            or recovery["to_status"] != TokenWorkStatus.READY
            or recovery["to_lease_owner"] is not None
            or recovery["to_lease_expires_at"] is not None
            or recovery["caller_owner"] == peer
            or recovery["registered_role"] != "leader"
            or recovery["from_attempt"] != attempt
            or recovery["to_attempt"] != attempt + 1
        ):
            return False
        current_id = successor
        attempt += 1
        offset = returned + 1
    return _claim_disposition(history[offset:], caller_owner)


def _failed_by(event: RowMapping, peer: str, item_id: str, attempt: int) -> bool:
    """Whether this ``mark_failed`` event ends the claim of the peer on this work item."""
    return (
        event["event_work"] == item_id
        and event["from_status"] == TokenWorkStatus.LEASED
        and event["to_status"] == TokenWorkStatus.FAILED
        and event["from_lease_owner"] == event["caller_owner"] == peer
        and event["to_lease_owner"] is None
        and event["from_attempt"] == event["to_attempt"] == attempt
    )


def _claim_disposition(history: Sequence[RowMapping], caller_owner: str) -> bool:
    """Check the final claim against its live lease or the disposition it committed."""
    claim = history[0]
    if any(
        event["event_work"] != claim["work_item_id"] or event["from_attempt"] != claim["attempt"] or event["to_attempt"] != claim["attempt"]
        for event in history
    ):
        return False
    peer = claim["to_lease_owner"]
    status = claim["status"]
    owner = claim["lease_owner"]
    if len(history) == 1:
        return status == TokenWorkStatus.LEASED and owner == peer and owner != caller_owner and claim["pending_sink_name"] is None
    disposition = history[1]
    if (
        disposition["from_status"] != TokenWorkStatus.LEASED
        or disposition["from_lease_owner"] != peer
        or disposition["caller_owner"] != peer
    ):
        return False
    if disposition["event_type"] == SchedulerEventType.MARK_PENDING_SINK:
        return disposition["to_lease_owner"] == peer and _sink_handoff(disposition, history[2:])
    if len(history) >= 3:
        release = history[2]
        if (
            disposition["event_type"] != SchedulerEventType.MARK_BLOCKED
            or disposition["to_status"] != TokenWorkStatus.BLOCKED
            or disposition["to_lease_owner"] is not None
            or release["from_status"] != TokenWorkStatus.BLOCKED
            or release["from_lease_owner"] is not None
            or release["caller_owner"] is not None
            or disposition["to_lease_expires_at"] is not None
            or release["from_lease_expires_at"] is not None
        ):
            return False
        if release["event_type"] == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL:
            return (
                len(history) == 3
                and release["to_status"] == status == TokenWorkStatus.TERMINAL
                and release["to_lease_owner"] is None
                and owner is None
            )
        # A passthrough flush parks this same work item under the leader.
        # Its original producer may itself be a follower awaiting handoff.
        return (
            release["event_type"] == SchedulerEventType.MARK_PENDING_SINK
            and release["registered_role"] == "leader"
            and bool(claim["barrier_key"])
            and _sink_handoff(release, history[3:])
        )
    if len(history) != 2 or disposition["to_status"] != status or disposition["to_lease_owner"] != owner:
        return False
    kind = disposition["event_type"]
    if owner is not None:
        return False
    if status == TokenWorkStatus.BLOCKED:
        return kind == SchedulerEventType.MARK_BLOCKED and (claim["queue_key"] is not None or claim["barrier_key"] is not None)
    if status == TokenWorkStatus.FAILED:
        # A row that another worker failed is finished, or it still owes work.
        # Then it stays FAILED in the journal until the leader takes it back
        # once that worker has left (``requeue_undecided_failed_work``); a run
        # cannot complete over it. A failure of the caller's own is an error
        # that must end the caller.
        return kind == SchedulerEventType.MARK_FAILED and (peer != caller_owner or bool(claim["decided_failure"]))
    return (status, kind) == (TokenWorkStatus.TERMINAL, SchedulerEventType.MARK_TERMINAL)


def unresolved_work_predicate() -> ColumnElement[bool]:
    """Predicate for work that has not reached a durable sink handoff.

    PENDING_SINK rows — and LEASED rows carrying a ``pending_sink_name``
    (a pending sink re-claimed during resume recovery) — are excluded:
    their producer work is durably complete and they are terminalized
    only after sink durability via ``mark_pending_sink_terminal``.
    """
    return or_(
        token_work_items_table.c.status.in_(
            (
                TokenWorkStatus.READY.value,
                TokenWorkStatus.BLOCKED.value,
            )
        ),
        and_(
            token_work_items_table.c.status == TokenWorkStatus.LEASED.value,
            token_work_items_table.c.pending_sink_name.is_(None),
        ),
    )


def unquiesced_work_predicate() -> ColumnElement[bool]:
    """Predicate for §D step-2 journal quiescence (ADR-030, slice 3).

    The EOF flush may run only when no work item can still produce a NEW
    barrier arrival: READY rows and LEASED rows are in flight. Excluded:

    - BLOCKED rows — barrier holds are exactly what the EOF flush
      resolves (and queue holds are released by the flush outputs);
    - PENDING_SINK rows and LEASED rows carrying ``pending_sink_name``
      (resume-recovered pending sinks stay LEASED through this point) —
      their producer work is durably complete; they are terminalized only
      after the LATER sink write. Counting them would wedge every resume
      with recovered pending sinks (mirror of ``_unresolved_work_predicate``
      minus BLOCKED).
    """
    return or_(
        token_work_items_table.c.status == TokenWorkStatus.READY.value,
        and_(
            token_work_items_table.c.status == TokenWorkStatus.LEASED.value,
            token_work_items_table.c.pending_sink_name.is_(None),
        ),
    )


class SchedulerReadModel:
    """Read-only counts and summaries over ``token_work_items``."""

    def __init__(self, engine: Tier1Engine) -> None:
        self._engine = engine

    def follower_results(self, *, run_id: str) -> Iterator[FollowerResultFact]:
        """Return committed sinkless follower results across all attempts.

        The disposition carries what the follower actually returned. Its
        prior claim proves ownership. A completed token outcome is independent
        evidence to check. It is the source of an increment in one case only:
        an error ended the claim after the row was finished and before its
        disposition, which then carries nothing. Leader-handled sinks and
        barrier holds use different transition types.
        """
        events = scheduler_events_table
        e = events.c
        claims = events.alias("follower_claim")
        c = claims.c
        retries = events.alias("follower_requeue")
        r = retries.c
        leaders = run_workers_table.alias("requeue_leader")
        workers = run_workers_table.c
        outcomes = token_outcomes_table.c
        query = (
            select(
                e.seq,
                e.token_id,
                e.node_id,
                e.work_item_id,
                e.to_attempt,
                e.event_type,
                e.to_status,
                e.context_json,
                workers.role,
                c.token_id.label("claim_token"),
                r.work_item_id.label("retry_id"),
                r.context_json.label("retry_context"),
                leaders.c.role.label("retry_role"),
                outcomes.outcome,
                outcomes.path,
                # Read for a failure that an outcome follows, once for each token.
                case(
                    (
                        and_(
                            e.event_type == SchedulerEventType.MARK_FAILED.value,
                            e.context_json == "{}",
                            r.work_item_id.is_(None),
                            outcomes.outcome.is_not(None),
                        ),
                        _recorded_by_the_item(events, claims),
                    ),
                    else_=False,
                ).label("own_outcome"),
            )
            .select_from(events)
            .outerjoin(run_workers_table, and_(workers.run_id == e.run_id, workers.worker_id == e.from_lease_owner))
            .outerjoin(
                claims,
                and_(
                    c.run_id == e.run_id,
                    # One work ID names exactly one attempt. Check its token
                    # below so the join cannot scan every prior token event.
                    c.work_item_id == e.work_item_id,
                    c.node_id.is_not_distinct_from(e.node_id),
                    c.seq < e.seq,
                    c.event_type == SchedulerEventType.CLAIM_READY.value,
                    c.from_status == TokenWorkStatus.READY.value,
                    c.from_lease_owner.is_(None),
                    c.to_status == TokenWorkStatus.LEASED.value,
                    c.to_lease_owner == e.from_lease_owner,
                    c.caller_owner == e.caller_owner,
                    e.caller_owner == e.from_lease_owner,
                    e.from_status == TokenWorkStatus.LEASED.value,
                    e.to_lease_owner.is_(None),
                    c.from_attempt == c.to_attempt,
                    c.to_attempt == e.from_attempt,
                    e.from_attempt == e.to_attempt,
                ),
            )
            .outerjoin(
                token_outcomes_table,
                and_(outcomes.run_id == e.run_id, outcomes.token_id == e.token_id, outcomes.completed == 1),
            )
            .outerjoin(
                retries,
                and_(
                    e.event_type == SchedulerEventType.MARK_FAILED.value,
                    e.context_json == "{}",
                    r.run_id == e.run_id,
                    r.token_id == e.token_id,
                    r.node_id.is_not_distinct_from(e.node_id),
                    r.seq > e.seq,
                    r.event_type == SchedulerEventType.RESUME_REQUEUE_FAILED.value,
                    r.from_status == TokenWorkStatus.FAILED.value,
                    r.to_status == TokenWorkStatus.READY.value,
                    r.from_attempt == e.to_attempt,
                    r.to_attempt == e.to_attempt + 1,
                    r.from_lease_owner.is_(None),
                    r.to_lease_owner.is_(None),
                    r.from_lease_expires_at.is_(None),
                    r.to_lease_expires_at.is_(None),
                ),
            )
            .outerjoin(leaders, and_(leaders.c.run_id == r.run_id, leaders.c.worker_id == r.caller_owner))
            .where(
                e.run_id == run_id,
                e.event_type.in_((SchedulerEventType.MARK_FAILED.value, SchedulerEventType.MARK_TERMINAL.value)),
                or_(workers.role == "follower", e.context_json != "{}"),
            )
            .order_by(e.token_id, e.seq)
            .execution_options(yield_per=256)
        )
        previous = None
        previous_seq = None
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn, conn.execute(query) as rows:
            for row in rows:
                if row.role != "follower" or row.claim_token != row.token_id or row.seq == previous_seq or row.token_id == previous:
                    raise AuditIntegrityError(f"Unproven follower disposition for token {row.token_id!r} in run {run_id!r}.")
                previous_seq = row.seq
                if row.context_json == "{}" and row.event_type == SchedulerEventType.MARK_FAILED:
                    # An exception decided nothing, or left a parent whose
                    # children have no work items, or came after the item had
                    # finished its row. Any other outcome belongs to a
                    # different attempt, only after a proven leader requeue.
                    if row.to_status != TokenWorkStatus.FAILED:
                        raise AuditIntegrityError(f"Inconsistent follower failure for token {row.token_id!r} in run {run_id!r}.")
                    if row.retry_id is None and (row.outcome is None or (row.outcome, row.path) in CHILDREN_OWED_PAIRS):
                        continue
                    if row.own_outcome and (row.outcome, row.path) in _FINISHED_BY_PAIR:
                        previous = row.token_id
                        yield _FINISHED_BY_PAIR[(row.outcome, row.path)]
                        continue
                    if (
                        row.retry_role != "leader"
                        or row.work_item_id != work_item_id(run_id, row.token_id, row.node_id, row.to_attempt)
                        or row.retry_context != canonical_json({"previous_work_item_id": row.work_item_id})
                        or row.retry_id != work_item_id(run_id, row.token_id, row.node_id, row.to_attempt + 1)
                    ):
                        raise AuditIntegrityError(f"Unproven follower retry for token {row.token_id!r} in run {run_id!r}.")
                    continue
                if row.context_json not in _FOLLOWER_BY_CONTEXT:
                    raise AuditIntegrityError(f"Unproven follower disposition for token {row.token_id!r} in run {run_id!r}.")
                fact = _FOLLOWER_BY_CONTEXT[row.context_json]
                expected = (
                    (SchedulerEventType.MARK_FAILED, TokenWorkStatus.FAILED)
                    if fact.outcome is TerminalOutcome.FAILURE
                    else (SchedulerEventType.MARK_TERMINAL, TokenWorkStatus.TERMINAL)
                )
                if (row.event_type, row.to_status) != expected or (row.outcome, row.path) != (fact.outcome, fact.path):
                    raise AuditIntegrityError(f"Inconsistent follower result for token {row.token_id!r} in run {run_id!r}.")
                previous = row.token_id
                yield fact

    def can_relinquish_pending(self, *, run_id: str, caller_owner: str, pending: Mapping[str, tuple[str, str, str | None]]) -> bool:
        """Prove peer custody for every work ID and its (token, row, node) identity.

        A disposition clears the lease on BLOCKED, TERMINAL and FAILED. Read
        each item's events, current state and failure evidence in one statement
        so a concurrently finishing peer cannot split the observation.
        """
        if not pending or not caller_owner:
            return False
        w = token_work_items_table.c
        e = scheduler_events_table.c
        workers = run_workers_table.c
        outcomes = token_outcomes_table.c
        start = scheduler_events_table.alias("pending_claim")
        origin = start.c
        returned = (SchedulerEventType.RECOVER_EXPIRED_LEASE.value, SchedulerEventType.RESUME_REQUEUE_FAILED.value)
        registered = case((e.event_type.in_(returned), e.caller_owner), else_=e.to_lease_owner)
        completed = select(outcomes.outcome_id).where(
            outcomes.run_id == w.run_id,
            outcomes.token_id == w.token_id,
            outcomes.completed == 1,
        )
        query = (
            select(
                origin.work_item_id.label("pending_id"),
                w.run_id,
                w.work_item_id,
                w.token_id,
                w.row_id,
                w.node_id,
                w.attempt,
                w.status,
                w.lease_owner,
                w.lease_expires_at,
                w.queue_key,
                w.barrier_key,
                w.pending_sink_name,
                e.work_item_id.label("event_work"),
                e.context_json,
                e.event_type,
                e.from_status,
                e.to_status,
                e.from_attempt,
                e.to_attempt,
                e.from_lease_owner,
                e.to_lease_owner,
                e.from_lease_expires_at,
                e.to_lease_expires_at,
                e.caller_owner,
                workers.worker_id.label("registered_worker"),
                workers.role.label("registered_role"),
                completed.where(outcomes.outcome == TerminalOutcome.FAILURE.value).exists().label("decided_failure"),
                completed.exists().label("decided_sink"),
                pending_sink_bundle_clause().label("complete_bundle"),
            )
            .select_from(start)
            .join(
                token_work_items_table,
                and_(w.run_id == origin.run_id, w.token_id == origin.token_id, w.node_id.is_not_distinct_from(origin.node_id)),
            )
            .join(
                scheduler_events_table,
                and_(
                    e.run_id == origin.run_id,
                    e.token_id == origin.token_id,
                    e.node_id.is_not_distinct_from(origin.node_id),
                    e.seq >= origin.seq,
                ),
            )
            .outerjoin(run_workers_table, and_(workers.run_id == w.run_id, workers.worker_id == registered))
            .where(
                origin.run_id == run_id,
                origin.event_type == SchedulerEventType.CLAIM_READY.value,
                # A failed heartbeat observes the work after recovery without
                # changing it. Its old owner may notice after the retry ends.
                e.event_type != SchedulerEventType.LEASE_LOST.value,
            )
            .order_by(origin.work_item_id, e.seq)
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            for chunk in bind_budget_chunks(sorted(pending)):
                rows = conn.execute(query.where(origin.work_item_id.in_(chunk))).mappings()
                seen = 0
                for item_id, history in groupby(rows, itemgetter("pending_id")):
                    if not _peer_handoff(tuple(history), caller_owner, pending[item_id]):
                        return False
                    seen += 1
                if seen != len(chunk):
                    return False
        return True

    def count_ready_in_set(self, *, run_id: str, work_item_ids: Sequence[str]) -> int:
        """Count how many of the given work item IDs are in READY status.

        Returns the number of the supplied ``work_item_ids`` whose
        ``token_work_items`` row is currently ``READY``. Scoped to ``run_id``
        like every sibling verb; an ID belonging to another run does not count.
        A non-READY (or missing) row is simply not counted — this verb proves
        only "how many are still READY", NOT why the others are not (that could
        be LEASED, PENDING_SINK, TERMINAL, FAILED, or absent). An empty input
        returns 0.
        """
        if not work_item_ids:
            return 0
        # Bound each ``.in_()`` so a large explode fan-out (>999 siblings)
        # cannot exceed SQLITE_MAX_VARIABLE_NUMBER. One extra bind slot is used
        # by the run_id parameter, so keep the chunk comfortably under the
        # historical 999 limit.
        chunk_size = 900
        ids = list(work_item_ids)
        total = 0
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            for start in range(0, len(ids), chunk_size):
                chunk = ids[start : start + chunk_size]
                result = conn.execute(
                    select(func.count())
                    .select_from(token_work_items_table)
                    .where(checked_only(token_work_items_table.c.run_id == run_id))
                    .where(token_work_items_table.c.work_item_id.in_(chunk))
                    .where(token_work_items_table.c.status == TokenWorkStatus.READY.value)
                ).scalar_one()
                total += int(result)
        return total

    def count_failed_in_set(self, *, run_id: str, work_item_ids: Sequence[str]) -> int:
        """Count how many of the given work item IDs are in FAILED status.

        This status count includes both decided row failures and failed
        claims awaiting resume. Use :meth:`can_relinquish_pending` to
        distinguish them when releasing in-memory continuations.
        """
        if not work_item_ids:
            return 0
        chunk_size = 900
        ids = list(work_item_ids)
        total = 0
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            for start in range(0, len(ids), chunk_size):
                chunk = ids[start : start + chunk_size]
                result = conn.execute(
                    select(func.count())
                    .select_from(token_work_items_table)
                    .where(checked_only(token_work_items_table.c.run_id == run_id))
                    .where(token_work_items_table.c.work_item_id.in_(chunk))
                    .where(token_work_items_table.c.status == TokenWorkStatus.FAILED.value)
                ).scalar_one()
                total += int(result)
        return total

    def has_peer_owned_work(
        self,
        *,
        run_id: str,
        caller_owner: str,
        work_item_ids: Sequence[str] | None = None,
    ) -> bool:
        """Return True if any non-terminal row is owned by a DIFFERENT worker.

        This observes current LEASED and PENDING_SINK owners only. It
        cannot establish a previous peer handoff after a disposition clears
        the owner. Use :meth:`can_relinquish_pending` for that decision.
        """
        if work_item_ids is not None and not work_item_ids:
            return False
        chunks: tuple[Sequence[str] | None, ...]
        if work_item_ids is None:
            chunks = (None,)
        else:
            ids = list(work_item_ids)
            chunks = tuple(ids[start : start + 900] for start in range(0, len(ids), 900))
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            for chunk in chunks:
                query = (
                    select(token_work_items_table.c.work_item_id)
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.status.in_((TokenWorkStatus.LEASED.value, TokenWorkStatus.PENDING_SINK.value)))
                    .where(token_work_items_table.c.lease_owner.is_not(None))
                    .where(token_work_items_table.c.lease_owner != "")
                    .where(token_work_items_table.c.lease_owner != caller_owner)
                    .limit(1)
                )
                if chunk is not None:
                    query = query.where(token_work_items_table.c.work_item_id.in_(chunk))
                if conn.execute(query).first() is not None:
                    return True
        return False

    def count_active_work(self, *, run_id: str) -> int:
        """Count non-terminal scheduler work for a run."""
        active_statuses = (
            TokenWorkStatus.READY.value,
            TokenWorkStatus.LEASED.value,
            TokenWorkStatus.BLOCKED.value,
            TokenWorkStatus.PENDING_SINK.value,
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            result = conn.execute(
                select(func.count())
                .select_from(token_work_items_table)
                .where(token_work_items_table.c.run_id == run_id)
                .where(token_work_items_table.c.status.in_(active_statuses))
            ).scalar_one()
        return int(result)

    def count_work_awaiting_resume(self, *, run_id: str) -> tuple[int, int]:
        """Count what a resume still has work for, as (work items, rows).

        That is the run's non-terminal work and its FAILED work that decided
        nothing (``undecided_failed_work_clause``): a claim that ended on an
        exception, or one handed back because the run's host stopped. Resume
        returns the latter to READY before it drives the run on.
        """
        active_statuses = (
            TokenWorkStatus.READY.value,
            TokenWorkStatus.LEASED.value,
            TokenWorkStatus.BLOCKED.value,
            TokenWorkStatus.PENDING_SINK.value,
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            items, rows = conn.execute(
                select(func.count(), func.count(token_work_items_table.c.row_id.distinct()))
                .select_from(token_work_items_table)
                .where(token_work_items_table.c.run_id == run_id)
                .where(or_(token_work_items_table.c.status.in_(active_statuses), undecided_failed_work_clause()))
            ).one()
        return int(items), int(rows)

    def remaining_work(self, *, run_id: str, caller_owner: str) -> RemainingWork:
        """Measure the work left in the journal, for a drain that checks its own progress.

        Reads every item of the run, so a drain asks once in many claims. The
        leader can queue more source rows, new or left over from before a resume,
        while a follower drains: they count as rows entered, not as lost progress.
        A sink handoff that ``caller_owner`` holds is done as far as its drain is
        concerned: it waits only for the sink write.
        """
        items = token_work_items_table.c
        claimable = unquiesced_work_predicate()
        held = and_(items.status == TokenWorkStatus.LEASED.value, items.lease_owner.is_distinct_from(caller_owner))
        handoff = or_(
            items.status == TokenWorkStatus.PENDING_SINK.value,
            and_(held, items.pending_sink_name.is_not(None)),
        )
        merged = items.join_group_id.is_not(None)
        active = (
            TokenWorkStatus.READY.value,
            TokenWorkStatus.LEASED.value,
            TokenWorkStatus.BLOCKED.value,
            TokenWorkStatus.PENDING_SINK.value,
        )

        def count(condition: ColumnElement[bool]) -> ColumnElement[int]:
            return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

        # One statement, so that a peer's commit cannot fall between the two counts.
        entered = select(func.count(items.row_id.distinct()).label("rows")).where(items.run_id == run_id).subquery()
        groups = (
            select(
                items.step_index,
                merged.label("merged"),
                count(claimable).label("claimable"),
                count(items.status == TokenWorkStatus.BLOCKED.value).label("blocked"),
                count(handoff).label("handoffs"),
                count(held).label("held"),
            )
            .where(items.run_id == run_id, items.status.in_(active))
            .group_by(items.step_index, merged)
            .subquery()
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            # A run without open work still answers with one row, whose group is empty.
            measured = conn.execute(select(entered.c.rows, groups).select_from(entered.outerjoin(groups, true()))).tuples().all()
        groups_left = [group for _, *group in measured if group[0] is not None]
        return RemainingWork(
            rows_entered=int(measured[0][0]),
            by_position={
                (int(step), bool(after)): (int(ready), int(blocked))
                for step, after, ready, blocked, _, _ in groups_left
                if ready or blocked
            },
            sink_handoffs=sum(int(group[4]) for group in groups_left),
            peer_leases=sum(int(group[5]) for group in groups_left),
        )

    def count_unquiesced_work(self, *, run_id: str) -> int:
        """Count work items still able to deposit new barrier arrivals (§D step 2)."""
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            result = conn.execute(
                select(func.count())
                .select_from(token_work_items_table)
                .where(token_work_items_table.c.run_id == run_id)
                .where(unquiesced_work_predicate())
            ).scalar_one()
        return int(result)

    def summarize_unquiesced_work(self, *, run_id: str) -> tuple[str, ...]:
        """Summarize §D step-2 unquiesced work for invariant diagnostics."""
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            rows = (
                conn.execute(
                    select(
                        token_work_items_table.c.status,
                        token_work_items_table.c.node_id,
                        token_work_items_table.c.lease_owner,
                        func.count(),
                    )
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(unquiesced_work_predicate())
                    .group_by(
                        token_work_items_table.c.status,
                        token_work_items_table.c.node_id,
                        token_work_items_table.c.lease_owner,
                    )
                    .order_by(
                        token_work_items_table.c.status,
                        token_work_items_table.c.node_id,
                        token_work_items_table.c.lease_owner,
                    )
                )
                .tuples()
                .all()
            )
        return tuple(
            f"status={status}, node={node_id}, lease_owner={lease_owner}, count={count}" for status, node_id, lease_owner, count in rows
        )

    def count_unresolved_work(self, *, run_id: str) -> int:
        """Count scheduler work not yet resolved into a durable sink handoff."""
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            result = conn.execute(
                select(func.count())
                .select_from(token_work_items_table)
                .where(token_work_items_table.c.run_id == run_id)
                .where(unresolved_work_predicate())
            ).scalar_one()
        return int(result)

    def summarize_unresolved_work(self, *, run_id: str) -> tuple[str, ...]:
        """Summarize unresolved work grouped by status and blocking keys."""
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            rows = (
                conn.execute(
                    select(
                        token_work_items_table.c.status,
                        token_work_items_table.c.queue_key,
                        token_work_items_table.c.barrier_key,
                        func.count(),
                    )
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(unresolved_work_predicate())
                    .group_by(
                        token_work_items_table.c.status,
                        token_work_items_table.c.queue_key,
                        token_work_items_table.c.barrier_key,
                    )
                    .order_by(
                        token_work_items_table.c.status,
                        token_work_items_table.c.queue_key,
                        token_work_items_table.c.barrier_key,
                    )
                )
                .tuples()
                .all()
            )
        return tuple(
            f"status={status}, queue={queue_key}, barrier={barrier_key}, count={count}" for status, queue_key, barrier_key, count in rows
        )

    def summarize_active_work(self, *, run_id: str) -> tuple[str, ...]:
        """Summarize active work grouped by status and blocking keys."""
        active_statuses = (
            TokenWorkStatus.READY.value,
            TokenWorkStatus.LEASED.value,
            TokenWorkStatus.BLOCKED.value,
            TokenWorkStatus.PENDING_SINK.value,
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            rows = (
                conn.execute(
                    select(
                        token_work_items_table.c.status,
                        token_work_items_table.c.queue_key,
                        token_work_items_table.c.barrier_key,
                        func.count(),
                    )
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.status.in_(active_statuses))
                    .group_by(
                        token_work_items_table.c.status,
                        token_work_items_table.c.queue_key,
                        token_work_items_table.c.barrier_key,
                    )
                    .order_by(
                        token_work_items_table.c.status,
                        token_work_items_table.c.queue_key,
                        token_work_items_table.c.barrier_key,
                    )
                )
                .tuples()
                .all()
            )
        return tuple(
            f"status={status}, queue={queue_key}, barrier={barrier_key}, count={count}" for status, queue_key, barrier_key, count in rows
        )

    def peer_producer_owners(self, *, run_id: str, caller_owner: str) -> tuple[str, ...]:
        """Owners still able to publish work, including expired but unreaped claims.

        A live member may revive an expired item within its stall budget.
        Maintenance decides when ownership ends. Sink claims cannot publish
        producer work and are handled separately after the leader writes.
        """
        work = token_work_items_table.c
        query = (
            select(work.lease_owner)
            .distinct()
            .where(work.run_id == run_id, work.status == TokenWorkStatus.LEASED.value)
            .where(work.pending_sink_name.is_(None), work.lease_owner != caller_owner)
            .order_by(work.lease_owner)
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            return tuple(conn.execute(query).scalars())

    def seconds_until_open_write_rows_are_free(self, *, run_id: str, caller_owner: str) -> float | None:
        """Time left on the last lease that another worker has on a row of an output write that is not finished.

        ``None`` when there is no such lease. A lease counts until maintenance
        has taken it back, also when its time is over (then the answer is 0).
        """
        work, effects, members = token_work_items_table.c, sink_effects_table.c, sink_effect_members_table.c
        open_states = [state.value for state in SinkEffectState if state is not SinkEffectState.FINALIZED]
        in_open_writes = (
            select(members.token_id)
            .join(sink_effects_table, members.effect_id == effects.effect_id)
            .where(effects.run_id == run_id, effects.state.in_(open_states))
        )
        query = (
            select(func.max(work.lease_expires_at))
            .where(work.run_id == run_id, work.status == TokenWorkStatus.LEASED.value)
            .where(work.pending_sink_name.is_not(None), work.lease_owner != caller_owner, work.token_id.in_(in_open_writes))
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            last: datetime | None = conn.execute(query).scalar_one()
            if last is None:
                return None
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            return max((last - read_landscape_decision_time(conn)).total_seconds(), 0.0)

    def peers_that_left_failed_work(self, *, run_id: str, caller_owner: str) -> dict[str, bool]:
        """Map each other worker behind a FAILED item that still owes work to whether it has left the run.

        A run that no worker has joined answers without reading its items: the
        rows a former leader failed are returned when a resume starts. In any
        other run the read starts from the FAILED items and looks up the one
        event of each, so it never visits the events of the whole run.
        """
        workers = run_workers_table.c
        others = select(workers.worker_id, workers.role, workers.status).where(workers.run_id == run_id, workers.worker_id != caller_owner)
        failed_by = (
            select(failing_worker_of_item()).distinct().where(token_work_items_table.c.run_id == run_id, undecided_failed_work_clause())
        )
        with _maybe_serialize_shared_connection(self._engine), self._engine.connect() as conn:
            peers = conn.execute(others).all()
            if not any(peer.role == "follower" for peer in peers):
                return {}
            failing = frozenset(conn.execute(failed_by).scalars())
        return {peer.worker_id: has_left_the_run(peer.status) for peer in peers if peer.worker_id in failing}
