"""Retire pending reviews when a new draft is published or a turn is discarded.

The locked session owns supersession. Retirement commits with the head
advance, either in the writer's transaction or when a turn saves its reply.
If the turn fails, only its private cards are retired, including during
worker recovery. A new child session cannot yet have any pending reviews.

The module holds no logging: ``web/coordination/repository.py`` is
deliberately log-free and the durable ``interpretation_events`` row is the
audit record. Retirements are RETURNED so a caller that does carry a logger
can emit its telemetry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, final

from sqlalchemy import select, update

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind, InterpretationSource
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.sessions.interpretation_rows import interpretation_event_record_from_row
from elspeth.web.sessions.models import composition_states_table, interpretation_events_table
from elspeth.web.sessions.protocol import CompositionStateRecord, InterpretationResolveError

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from sqlalchemy import ColumnElement, Connection


def review_anchor_fence() -> ColumnElement[str]:
    """The operation that wrote the draft this review was raised on."""
    return (
        select(composition_states_table.c.creator_operation_id)
        .where(
            composition_states_table.c.id == interpretation_events_table.c.composition_state_id,
            composition_states_table.c.session_id == interpretation_events_table.c.session_id,
        )
        .scalar_subquery()
    )


@final
@dataclass(frozen=True, slots=True)
class RetiredDeadSiteReview:
    """One pending review terminally retired because its site is gone."""

    event_id: str
    kind: str
    affected_node_id: str
    reason: str


def supersede_dead_site_pending_interpretation_events(
    connection: Connection,
    *,
    session_id: str,
    build_state_record: Callable[[], CompositionStateRecord] | None,
    now: datetime,
    publishing_fence: str | None = None,
    failed_fence: str | None = None,
) -> tuple[RetiredDeadSiteReview, ...]:
    """Terminally retire pending reviews whose site the new head extinguished.

    ``build_state_record`` derives the head this transaction is publishing, and
    is called ONLY once a pending user-approved review is found. The derivation
    is deferred rather than taken as a value because the common case is that
    nothing is pending: a writer on the hot composition-state path must not pay
    a row re-read and record parse per append to discover there is no work.
    ``connection`` must be the same connection that publishes the head, so the
    advance and the retirement commit together.

    A failed turn only retires the cards it staged against its own revisions.
    A successful turn also applies deferred replacements. The surfacer has
    already determined when a replacement is needed and inserted that card.
    Otherwise the predicate is "identity derivation raises". A differing
    identity means the site still exists and the surfacing path owns reconciliation,
    while a raising derivation means no future surfacing can occur — the tool
    boundary refuses review requests for a site the live state no longer
    carries, so nothing downstream would ever retire the row. Left pending,
    such a row is a zombie card: resolve raises drift forever and the Run gate
    blocks on it (elspeth-d73139155a). ``SUPERSEDED`` records the retirement
    honestly; ``ABANDONED`` is adjudicated wrong for supersession — the
    session continues (elspeth-dbc39dd367).

    A pending pipeline_decision review whose user term this release does not
    register is neither retired nor kept: no derivation can judge its site,
    and retiring it would settle a review the user never decided. Meeting one
    raises :class:`UnregisteredStoredDecisionReviewError`, which rolls back the
    head advance in the same transaction.
    """
    from elspeth.web.interpretation_state import _pending_source_data_contract_sites, refuse_unregistered_stored_decision_review
    from elspeth.web.sessions.converters import state_from_committed_record
    from elspeth.web.sessions.pending_interpretation import StoredDraft, _reviewed_content_identity

    if (build_state_record is None) != (failed_fence is not None) or (failed_fence is not None and publishing_fence is not None):
        raise ValueError("Review retirement requires either a published head or a failed turn")
    anchor_fence = review_anchor_fence()
    query = (
        select(interpretation_events_table, anchor_fence.label("anchor_fence"))
        .where(interpretation_events_table.c.session_id == session_id)
        .where(interpretation_events_table.c.choice == InterpretationChoice.PENDING.value)
        .where(interpretation_events_table.c.interpretation_source == InterpretationSource.USER_APPROVED.value)
    )
    if failed_fence is not None:
        query = query.where(anchor_fence == failed_fence)
    pending_rows = connection.execute(query).all()
    if not pending_rows:
        return ()
    replacements = {
        (row.kind, row.affected_node_id, row.user_term.strip())
        for row in pending_rows
        if publishing_fence is not None and row.anchor_fence == publishing_fence and type(row.user_term) is str
    }
    head = None
    pending_contracts: set[str] | None = None
    if build_state_record is not None:
        state_record = build_state_record()
        if type(state_record) is not CompositionStateRecord:
            raise TypeError("dead-site supersession requires an exact CompositionStateRecord head")
        head = StoredDraft(state_record)
        if publishing_fence is not None and any(row.kind == InterpretationKind.SOURCE_DATA_CONTRACT.value for row in pending_rows):
            # A source can still demand the same fields after the turn
            # acknowledged them. Its identity alone cannot tell us whether
            # the user still owes a decision.
            pending_contracts = {
                site.component_id for site in _pending_source_data_contract_sites(state_from_committed_record(state_record))
            }

    def _extinguished_site_error(kind: InterpretationKind, affected_node_id: str, user_term: str) -> str | None:
        """Return the derivation error when the new head extinguished the site, else None."""
        if head is None:
            return "Turn ended without publishing this draft"
        if kind is InterpretationKind.SOURCE_DATA_CONTRACT and pending_contracts is not None:
            return None if affected_node_id in pending_contracts else "Published draft no longer needs a source contract decision"
        try:
            _reviewed_content_identity(
                head,
                kind=kind,
                affected_node_id=affected_node_id,
                user_term=user_term,
                context="supersede_dead_site_pending_interpretation_events",
            )
        except InterpretationResolveError as exc:
            return str(exc)
        return None

    retired: list[RetiredDeadSiteReview] = []
    for pending_row in pending_rows:
        event = interpretation_event_record_from_row(pending_row)
        kind = event.kind
        user_term = event.user_term
        affected_node_id = event.affected_node_id
        if type(pending_row.kind) is not str or kind is None or type(user_term) is not str or type(affected_node_id) is not str:
            raise AuditIntegrityError(
                "supersede_dead_site_pending_interpretation_events: pending user_approved row "
                f"{pending_row.id!r} violates the row-shape contract"
            )
        refuse_unregistered_stored_decision_review(kind=kind, user_term=user_term, component_id=affected_node_id)
        extinguished_reason = _extinguished_site_error(kind, affected_node_id, user_term)
        if pending_row.anchor_fence != publishing_fence and (kind.value, affected_node_id, user_term.strip()) in replacements:
            extinguished_reason = "Published turn replaced this review"
        if extinguished_reason is None:
            continue
        retired.append(
            RetiredDeadSiteReview(
                event_id=pending_row.id,
                kind=kind.value,
                affected_node_id=affected_node_id,
                reason=extinguished_reason,
            )
        )
    if not retired:
        return ()
    connection.execute(
        update(interpretation_events_table)
        .where(interpretation_events_table.c.id.in_([entry.event_id for entry in retired]))
        .where(interpretation_events_table.c.session_id == session_id)
        .where(interpretation_events_table.c.choice == InterpretationChoice.PENDING.value)
        .values(
            choice=InterpretationChoice.SUPERSEDED.value,
            resolved_at=now,
        )
    )
    return tuple(retired)
