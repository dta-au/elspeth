from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from pydantic import ValidationError

from elspeth.contracts.composer_interpretation import InterpretationEventRecord, InterpretationKind
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.csv_source_sample import FILE_READERS, source_card_summary
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.interpretation_state import source_component_id
from elspeth.web.sessions.http_group_reduction import http_route_template, route_session_operation
from elspeth.web.sessions.interpretation_rows import PublishedInterpretations
from elspeth.web.sessions.pending_interpretation import InterpretationNotLiteralError
from elspeth.web.sessions.prompt_file_approval import PromptFileApprovalStale
from elspeth.web.sessions.prompt_file_review import PromptFileReviewStale
from elspeth.web.sessions.protocol import InterpretationContentError
from elspeth.web.sessions.schemas import DecisionMatterResponse

from ._helpers import (
    UUID,
    APIRouter,
    AuditIntegrityError,
    CompositionState,
    Depends,
    HTTPException,
    InterpretationChoice,
    InterpretationDecisionValuesMissingError,
    InterpretationEventAlreadyResolvedError,
    InterpretationEventNotFoundError,
    InterpretationNodeMissingError,
    InterpretationNodePluginMutatedError,
    InterpretationOptOutResponse,
    InterpretationPlaceholderConsumedError,
    InterpretationResolveRequest,
    InterpretationResolveResponse,
    InterpretationSource,
    InterpretationSourceDataContractDriftError,
    InterpretationUnsupportedChoiceError,
    ListInterpretationEventsResponse,
    OptOutSummaryResponse,
    PromptReviewAnchorRequiredError,
    PromptReviewAnchorUnexpectedError,
    PromptReviewSnapshotMissingError,
    PromptReviewStaleError,
    Request,
    SessionServiceProtocol,
    UserIdentity,
    _extract_runtime_model_snapshot,
    _get_session_compose_lock_registry,
    _interpretation_event_response,
    _open_decision_matter,
    _open_decision_matters,
    _state_from_record,
    _state_response,
    _unavailable_graph,
    _verify_session_ownership,
    require_pipeline_user,
)


def _display_events(
    events: list[InterpretationEventRecord],
    matters: dict[UUID, DecisionMatterResponse],
    prompt_file_names: dict[UUID, tuple[str, ...] | None],
) -> ListInterpretationEventsResponse:
    assert isinstance(events, PublishedInterpretations)
    cards = []
    for event in events:
        names = prompt_file_names[event.id] if event.id in prompt_file_names else ()
        if names is None:
            events.omitted_ids.append(str(event.id))
            continue
        try:
            card = _interpretation_event_response(event, matters[event.id] if event.id in matters else None)
            cards.append(card.model_copy(update={"prompt_file_names": names}))
        except ValidationError:
            if event.choice is InterpretationChoice.PENDING:
                raise
            events.omitted_ids.append(str(event.id))
    return ListInterpretationEventsResponse(events=cards, omitted_ids=events.omitted_ids)


def _closed_prompt_cards(events: list[InterpretationEventRecord]) -> list[UUID]:
    return [
        event.id
        for event in events
        if event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
        and event.choice in (InterpretationChoice.ACCEPTED_AS_DRAFTED, InterpretationChoice.AMENDED)
    ]


def register_interpretation_routes(router: APIRouter) -> None:

    # ------------------------------------------------------------------ #
    # Interpretation events
    # ------------------------------------------------------------------ #
    #
    # DI / telemetry note:
    #   * Routes use ``request.app.state.session_service`` directly (the
    #     project's convention; no ``Depends(get_session_service)``).
    #   * ``_verify_session_ownership`` raises 404 on cross-session access,
    #     matching the IDOR-safe response of every other session-scoped
    #     route.  Operational IDOR telemetry is not emitted at the route
    #     level — the spec calls for it but the existing routes.py pattern
    #     (24+ call sites) lets the verifier raise without a dedicated
    #     signal.  Adopting that pattern here keeps the route surface
    #     consistent; a future IDOR-signal helper added to the verifier
    #     itself would apply to all sites at once.
    #   * User-decision audit writes (resolve, opt-out) are audit-primary:
    #     the ``interpretation_events`` row IS the record (F-15).  No
    #     ephemeral telemetry signal is emitted at the route.

    @router.post(
        "/{session_id}/interpretations/{event_id}/resolve",
        response_model=InterpretationResolveResponse,
    )
    async def resolve_interpretation(
        session_id: UUID,
        event_id: UUID,
        body: InterpretationResolveRequest,
        raw_request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> InterpretationResolveResponse:
        """User-driven resolve of a pending interpretation event.

        Tier-3 boundary: request body validated by Pydantic; ``choice`` /
        ``amended_value`` consistency enforced by the model validator on
        :class:`InterpretationResolveRequest`.  Service-side semantic
        constraints (event must be pending; node must still exist;
        prompt-template patch must succeed) are enforced inside
        :meth:`SessionServiceProtocol.resolve_interpretation_event`.

        Reviewed anchor: a prompt review card sends ``reviewed_anchor``, the
        ``anchor`` of the snapshot it displayed. Missing for a prompt review
        or present for any other kind is 422; a different anchor than the
        event's stored snapshot (or no stored snapshot) is 409. All refuse
        before any write, inside the same lease as the resolve.

        F-14 business-rule split: the route passes only ``choice``,
        ``amended_value`` and ``reviewed_anchor``; the service computes ``accepted_value`` from
        the pending row's ``llm_draft`` when
        ``choice == 'accepted_as_drafted'``.  Do NOT compute
        ``accepted_value`` here — a second caller (CLI, admin route)
        would need the same branch.

        F-19 runtime-model snapshot: the route extracts
        ``runtime_model_identifier_at_resolve`` and
        ``runtime_model_version_at_resolve`` from the affected LLM
        transform's config on the current composition state, passing
        them to the service for inclusion on the UPDATE.  These columns
        are nullable; if the node has no explicit ``model`` /
        ``model_version`` config, ``None`` is recorded — the
        audit-readiness panel surfaces NULL distinctly from "drift" so
        operators see "no runtime model pinned" rather than a
        fabricated default.

        Status-code mapping is driven by typed service exceptions. Unknown
        event / cross-session remains 404 and double-resolve remains 409;
        prompt-patch failures are 422 so an existing event is never laundered
        as "not found". Tier-1 audit anomalies surface as 500.
        """
        await _verify_session_ownership(session_id, user, raw_request)  # 404 on IDOR
        service: SessionServiceProtocol = raw_request.app.state.session_service
        actor = f"user:{user.user_id}"

        # F-19 extraction.  Performed BEFORE the service call so the
        # service receives the audit values it should write on the
        # UPDATE.  Two reads (pending event + current state) outside
        # the resolve transaction — accepted because the model snapshot
        # is informational, and any race window between extraction and
        # the service's internal state-fetch only affects which "live"
        # model identifier is recorded, not transactional integrity.
        # If the pending row does not exist for this session, the
        # extraction returns ``(None, None)`` and the resolve call
        # raises ``ValueError`` (mapped to 404 below).
        interpretation_events = await service.list_interpretation_events(session_id, status="all")
        pending_event = next((e for e in interpretation_events if e.id == event_id), None)
        affected_node_id = pending_event.affected_node_id if pending_event is not None else None
        try:
            # Hydrating the snapshot can itself detect a damaged checkpoint.
            current_state = await service.get_current_state(session_id)
            if current_state is None:
                runtime_model_identifier, runtime_model_version = None, None
            else:
                runtime_model_identifier, runtime_model_version = _extract_runtime_model_snapshot(current_state, affected_node_id)

            compose_lock = await _get_session_compose_lock_registry(raw_request).get_lock(str(session_id))
            async with (
                compose_lock,
                route_session_operation(
                    await SessionOperationLease.acquire(
                        service.session_operation_authority,
                        session_id=session_id,
                        operation_kind=SessionOperationKind.COMPOSE,
                        owner_instance_id=service.session_operation_owner_instance_id,
                        lease_seconds=service.session_operation_lease_seconds,
                    ),
                    method=raw_request.method,
                    route=http_route_template(raw_request),
                ) as compose_operation_lease,
            ):
                reviewed: list[CompositionState] = []
                event, new_state = await service.resolve_interpretation_event(
                    session_id=session_id,
                    event_id=event_id,
                    choice=InterpretationChoice(body.choice),
                    amended_value=body.amended_value,
                    actor=actor,
                    runtime_model_identifier=runtime_model_identifier,
                    runtime_model_version=runtime_model_version,
                    reviewed_anchor=body.reviewed_anchor,
                    on_decision_draft=reviewed.append,
                    session_operation_context=compose_operation_lease.context,
                )
                prompt_file_names = await service.closed_prompt_file_names(session_id, _closed_prompt_cards([event]))
        except InterpretationEventAlreadyResolvedError as exc:
            closed = next((e for e in await service.list_interpretation_events(session_id, status="all") if e.id == event_id), None)
            if closed is not None and closed.choice is InterpretationChoice.SUPERSEDED:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "interpretation_superseded",
                        "message": "The pipeline changed since this card was made. A decision that is still needed has a card of its own.",
                    },
                ) from exc
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "interpretation_already_resolved",
                    "message": "Interpretation event is already resolved.",
                },
            ) from exc
        except InterpretationEventNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "interpretation_event_not_found",
                    "message": "Interpretation event not found.",
                },
            ) from exc
        except InterpretationContentError as exc:
            raise HTTPException(status_code=422, detail={"code": "interpretation_content_refused", "message": str(exc)}) from exc
        except InterpretationNodeMissingError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interpretation_node_missing",
                    "message": "The affected LLM node is no longer present in the current composition state.",
                },
            ) from exc
        except InterpretationNodePluginMutatedError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interpretation_node_mutated",
                    "message": "The affected node is no longer an LLM transform.",
                },
            ) from exc
        except InterpretationSourceDataContractDriftError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interpretation_source_data_contract_drift",
                    "message": str(exc),
                },
            ) from exc
        except InterpretationDecisionValuesMissingError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "interpretation_decision_values_missing", "message": str(exc)},
            ) from exc
        except InterpretationNotLiteralError as exc:
            raise HTTPException(status_code=422, detail={"code": "interpretation_not_literal", "message": str(exc)}) from exc
        except InterpretationPlaceholderConsumedError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interpretation_placeholder_unavailable",
                    "message": "The affected LLM prompt no longer contains the expected interpretation placeholder.",
                },
            ) from exc
        except InterpretationUnsupportedChoiceError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interpretation_resolution_unsupported",
                    "message": "This interpretation kind does not support inline amendment in this release.",
                },
            ) from exc
        except PromptReviewAnchorRequiredError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "prompt_review_anchor_required",
                    "message": "A prompt review must name the snapshot anchor it displayed.",
                },
            ) from exc
        except PromptReviewAnchorUnexpectedError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interpretation_review_anchor_unexpected",
                    "message": "Only a prompt review takes a reviewed anchor.",
                },
            ) from exc
        except PromptReviewStaleError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "prompt_review_stale",
                    "message": "This prompt review changed since it was shown. Reload to see the latest.",
                },
            ) from exc
        except PromptReviewSnapshotMissingError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "prompt_review_snapshot_missing",
                    "message": "This prompt review has no stored text to approve. Ask the composer to surface it again.",
                },
            ) from exc
        except (PromptFileApprovalStale, PromptFileReviewStale) as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": PromptFileReviewStale.error_code, "message": str(exc)},
            ) from exc
        except AuditIntegrityError as exc:
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "interpretation_audit_integrity_error",
                    "message": "Interpretation resolution hit an audit-integrity anomaly.",
                },
            ) from exc

        # ``new_state`` was persisted by resolve_interpretation_event through
        # the gated composition_states insert; integrity failures surface in
        # the AuditIntegrityError arm above as a coded 500.
        return InterpretationResolveResponse(
            event=_interpretation_event_response(event, _open_decision_matter(event, reviewed[0]) if reviewed else None).model_copy(
                update={"prompt_file_names": prompt_file_names.get(event.id) or ()}
            ),
            new_state=_state_response(new_state),
        )

    @router.get(
        "/{session_id}/interpretations/{event_id}/prompt",
    )
    async def get_interpretation_prompt_snapshot(
        session_id: UUID,
        event_id: UUID,
        raw_request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> dict[str, object]:
        """Return the complete, escaped-by-JSON historical review text."""
        await _verify_session_ownership(session_id, user, raw_request)
        service: SessionServiceProtocol = raw_request.app.state.session_service
        snapshot = await service.get_prompt_review_snapshot(session_id, event_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail={"code": "prompt_review_snapshot_not_found"})
        return dict(snapshot)

    @router.get(
        "/{session_id}/interpretations",
        response_model=ListInterpretationEventsResponse,
    )
    async def list_interpretations(
        session_id: UUID,
        raw_request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        status: Literal["pending", "all"] = "all",
    ) -> ListInterpretationEventsResponse:
        """List interpretation events for the session.

        Used by the frontend on session reload to rehydrate pending
        review affordances, and by the audit-readiness panel for counts.
        """
        session = await _verify_session_ownership(session_id, user, raw_request)  # 404 on IDOR
        service: SessionServiceProtocol = raw_request.app.state.session_service
        events = await service.list_interpretation_events(session_id, status=status, published_only=True)
        matters = await _open_decision_matters(service, session_id, events)
        display = _display_events(events, matters, await service.closed_prompt_file_names(session_id, _closed_prompt_cards(events)))
        sources = None
        for index, card in enumerate(display.events):
            if card.choice is InterpretationChoice.PENDING and card.kind is InterpretationKind.INVENTED_SOURCE:
                if sources is None:
                    graph = await service.read_current_composition_graph(session_id)
                    if graph.hydration_error is not None:
                        raise await _unavailable_graph(service, session_id, graph.head, graph.hydration_error)
                    head = graph.record
                    sources = {source_component_id(k): v for k, v in _state_from_record(head).sources.items()} if head else {}
                source = sources.get(card.affected_node_id) if card.affected_node_id is not None else None
                if source and source.plugin in FILE_READERS and "blob_ref" in source.options and card.llm_draft is not None:
                    summary = await asyncio.to_thread(source_card_summary, source, card.llm_draft)
                    display.events[index] = card.model_copy(update={"source_summary": summary})
        if session.forked_from_session_id is not None and any(
            e.choice is InterpretationChoice.PENDING and e.kind is InterpretationKind.VAGUE_TERM for e in events
        ):
            answers = await service.fork_term_answers(session)
            for index, event in enumerate(display.events):
                if (
                    event.choice is InterpretationChoice.PENDING
                    and event.kind is InterpretationKind.VAGUE_TERM
                    and event.affected_node_id is not None
                    and event.user_term is not None
                    and event.llm_draft is not None
                ):
                    key = (event.affected_node_id, event.user_term, event.llm_draft)
                    if key in answers:
                        display.events[index] = event.model_copy(update={"earlier_answer": answers[key]})
        return display

    @router.post(
        "/{session_id}/interpretations/opt_out",
        response_model=InterpretationOptOutResponse,
    )
    async def opt_out_of_interpretations(
        session_id: UUID,
        raw_request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> InterpretationOptOutResponse:
        """Record the per-session 'stop asking about interpretations' decision.

        Single transaction (enforced inside
        :meth:`SessionServiceProtocol.record_session_interpretation_opt_out`):
        flip ``sessions.interpretation_review_disabled`` to ``True`` and
        write an ``interpretation_events`` row with ``choice='opted_out'``
        and ``interpretation_source='auto_interpreted_opt_out'``.  Routes
        to ``interpretation_events_table``, NOT ``proposal_events_table``.

        F-29 idempotency: a second POST for the same session returns the
        existing opted-out row (FIRST opt-out timestamp is authoritative)
        without inserting a duplicate.
        """
        await _verify_session_ownership(session_id, user, raw_request)  # 404 on IDOR
        service: SessionServiceProtocol = raw_request.app.state.session_service
        actor = f"user:{user.user_id}"
        compose_lock = await _get_session_compose_lock_registry(raw_request).get_lock(str(session_id))
        async with (
            compose_lock,
            route_session_operation(
                await SessionOperationLease.acquire(
                    service.session_operation_authority,
                    session_id=session_id,
                    operation_kind=SessionOperationKind.COMPOSE,
                    owner_instance_id=service.session_operation_owner_instance_id,
                    lease_seconds=service.session_operation_lease_seconds,
                ),
                method=raw_request.method,
                route=http_route_template(raw_request),
            ) as compose_operation_lease,
        ):
            record = await service.record_session_interpretation_opt_out(
                session_id=session_id,
                actor=actor,
                session_operation_context=compose_operation_lease.context,
            )
        # The opt-out row's ``resolved_at`` carries the opt-out timestamp.
        # The service guarantees a non-NULL value on every opt-out row
        # (idempotent path returns the existing row; insertion path uses
        # ``now``); a NULL here would be a Tier-1 anomaly.
        if record.resolved_at is None:
            raise AuditIntegrityError(
                f"Tier 1 audit anomaly: opt-out interpretation event "
                f"{record.id!r} has NULL resolved_at; the writer guarantees "
                f"a non-NULL timestamp on every opted_out row."
            )
        return InterpretationOptOutResponse(
            session_id=record.session_id,
            interpretation_review_disabled=True,
            opted_out_at=record.resolved_at,
        )

    @router.get(
        "/{session_id}/interpretations/opt_out_summary",
        response_model=OptOutSummaryResponse,
    )
    async def opt_out_summary(
        session_id: UUID,
        raw_request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> OptOutSummaryResponse:
        """Retroactive audit of auto-baked interpretations (F-22).

        After a session opts out of interpretation review, the
        composer-LLM continues to auto-bake interpretations.  This
        surface returns every ``interpretation_events`` row whose
        ``interpretation_source`` is ``auto_interpreted_opt_out`` or
        ``auto_interpreted_no_surfaces``, ordered by ``created_at``.
        ``user_approved`` rows are excluded — the standard
        ``GET /interpretations`` route is the right surface for those.

        Closes the "click opt-out once, dozens of auto-interpretations
        accumulate invisibly" audit gap by giving the user one place to
        browse what the LLM baked during the opted-out portion of the
        session.
        """
        await _verify_session_ownership(session_id, user, raw_request)  # 404 on IDOR
        service: SessionServiceProtocol = raw_request.app.state.session_service
        events = await service.list_interpretation_events(
            session_id,
            published_only=True,
            sources=(
                InterpretationSource.AUTO_INTERPRETED_OPT_OUT,
                InterpretationSource.AUTO_INTERPRETED_NO_SURFACES,
            ),
        )
        display = _display_events(events, await _open_decision_matters(service, session_id, events), {})
        return OptOutSummaryResponse(events=display.events, omitted_ids=display.omitted_ids)
