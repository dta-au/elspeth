"""Interpretation review evidence, draft preparation, and durable publication.

Layer: L3 (application). The owner receives session authority and fixed composer
provenance at construction; state and operation fences remain per call.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

import structlog

from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSource, InterpretationSurfaceOrigin
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.web.composer.held_draft import HeldDraft
from elspeth.web.composer.invariants import InvariantError
from elspeth.web.composer.source_demand import (
    build_source_data_contract_draft,
    parse_source_data_contract_accepted_fields,
    sample_header_for_source,
)
from elspeth.web.composer.state import CompositionState, llm_prompt_missing
from elspeth.web.composer.tools.sessions import interpretation_rate_cap_hit, rate_capped_reviews
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.interpretation_state import (
    BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX,
    INTERPRETATION_REQUIREMENTS_KEY,
    SOURCE_AUTHORING_KEY,
    InterpretationReviewSite,
    current_source_data_contract_demand,
    interpretation_sites,
    llm_prompt_review_refusal,
    prompt_review_draft_from_options,
    refuse_unregistered_stored_decision_reviews,
    source_name_from_component_id,
    vague_term_wiring_count,
    validate_pipeline_decision_node_semantics,
    with_unfit_reviews_open,
)

if TYPE_CHECKING:
    from elspeth.web.sessions.protocol import InterpretationResolveError, PreparedInterpretationEventDraft, SessionServiceProtocol

slog = structlog.get_logger()


def _has_pending_prompt_template_requirement(options: Mapping[str, Any], *, user_term: str) -> bool:
    """Return True iff ``options`` carries a pending PT requirement for ``user_term``.

    Mirrors the precondition ``create_pending_interpretation_event`` enforces
    for ``llm_prompt_template`` (a single pending requirement matching the
    user_term). Reading the requirements directly keeps the backend-surface
    helper aligned with that writer-boundary gate.
    """

    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return False
    raw = options[INTERPRETATION_REQUIREMENTS_KEY]
    # NodeSpec freezes nested lists into tuples; pre-freeze test fixtures may
    # still exercise the list form. Any other present shape is internal drift.
    if type(raw) not in (list, tuple):
        raise InvariantError("_has_pending_prompt_template_requirement: interpretation requirements must be a list or tuple")
    matches = 0
    for requirement in raw:
        if type(requirement) not in (dict, MappingProxyType):
            raise InvariantError("_has_pending_prompt_template_requirement: interpretation requirement entries must be dict-shaped")
        requirement_map = cast(Mapping[str, Any], requirement)
        requirement_kind = requirement_map["kind"] if "kind" in requirement_map else InterpretationKind.VAGUE_TERM.value
        if requirement_kind != InterpretationKind.LLM_PROMPT_TEMPLATE.value:
            continue
        if requirement_map["status"] != "pending":
            continue
        requirement_term = requirement_map["user_term"]
        if type(requirement_term) is not str:
            raise InvariantError("_has_pending_prompt_template_requirement: prompt-template requirement user_term must be a string")
        if requirement_term.strip() == user_term.strip():
            matches += 1
    # (Task 7 LOW-a) Mirror _matching_pending_requirement_index's EXACTLY-ONE
    # multiplicity: create_pending raises on 0 or >1 matching pending PT
    # requirements. Return True only on exactly one so a duplicate-requirement
    # node is skipped to the fail-closed orphan gate, never crashed into an
    # opaque 500 at the writer boundary.
    return matches == 1


@observation_boundary(
    tier=3,
    source="web-authored node/source options mapping (untrusted interpretation requirements)",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "returns the draft only when exactly one pending requirement matches "
        "(kind, user_term); any missing, mistyped, or ambiguous requirement data "
        "yields None and never raises"
    ),
)
def _matching_requirement_draft(
    options: Mapping[str, Any],
    *,
    kind: InterpretationKind,
    user_term: str,
) -> str | None:
    """Return the ``draft`` of the single pending requirement matching
    ``(kind, user_term)``, or ``None`` when there is not exactly one."""

    raw = options.get(INTERPRETATION_REQUIREMENTS_KEY)
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return None
    matches: list[str] = []
    for requirement in raw:
        if not isinstance(requirement, Mapping):
            continue
        requirement_kind = requirement.get("kind", InterpretationKind.VAGUE_TERM.value)
        if requirement_kind != kind.value:
            continue
        if requirement.get("status") != "pending":
            continue
        requirement_term = requirement.get("user_term")
        if not isinstance(requirement_term, str) or requirement_term.strip() != user_term.strip():
            continue
        draft = requirement.get("draft")
        if isinstance(draft, str) and draft:
            matches.append(draft)
    return matches[0] if len(matches) == 1 else None


def _resolvable_vague_term_count(
    state: CompositionState,
    *,
    node_id: str,
    term: str,
) -> int:
    """Count *resolvable* vague_term wirings for ``term`` on LLM node ``node_id``.

    Delegates to :func:`vague_term_wiring_count` so the repair loop's
    resolvability test cannot drift from the tool-boundary gate or the resolver
    contract. A pending requirement counts only when its substitution wiring (a
    ``prompt_template_parts`` ``interpretation_ref`` or a legacy
    ``{{interpretation:<term>}}`` placeholder) is present — which is what lets
    the loop catch a requirement whose wiring was stripped by a later mutation
    *after* its review event already existed (drift the tool boundary cannot
    re-check once the event is persisted).
    """
    for node in state.nodes:
        if node.id != node_id or node.plugin != "llm":
            continue
        return vague_term_wiring_count(node.options, user_term=term)
    return 0


def _log_surface_skipped(
    *,
    session_id: str,
    current_state_id: str,
    affected_node_id: str,
    kind: InterpretationKind,
    repair_mode: bool,
    exc: InterpretationResolveError,
) -> None:
    """One warning line for a review card the writer refused and the surfacer skipped.

    Diagnostic of a skipped write, not an audit record. The skip writes no
    interpretation event and no Landscape row; the durable record of the
    outcome is the state itself (its review debt stays owed) and the run-time
    gate, which still refuses the site. Neither says WHY the card is missing,
    and nothing else does: without this line a refused create (for example a
    runtime-preflight refusal after a data directory moved) leaves a pending
    review with no card and no trace. It has no probative value for any run
    (no run exists at this seam), so under the primacy test it is not audit;
    there is no telemetry stream for surfacing, so logging is the last resort.

    Fields are identifiers and the exception class only. The exception
    message is deliberately omitted: writer refusals embed the user term
    (for example "... requirement for 'cheap'"), which must not reach a log.
    """
    slog.warning(
        "composer_interpretation.surface_skipped",
        session_id=session_id,
        composition_state_id=current_state_id,
        affected_node_id=affected_node_id,
        kind=kind.value,
        repair_mode=repair_mode,
        error_class=type(exc).__name__,
    )


async def _surfaced_evidence_keys(
    sessions_service: SessionServiceProtocol,
    *,
    session_id: str,
    current_state_id: str,
) -> frozenset[tuple[str, str, InterpretationKind]]:
    """Per-site surfacing evidence on one state, in ANY resolution status.

    Current-version interpretation_events rows bound to a committed state ARE
    the durable completion record for that state's surfacing debt: resolving
    or abandoning a review updates its row, it never removes it, and the state
    the rows bind to is immutable. A pending-only check would therefore read
    an already-resolved site as still owed and recreate it against stale
    historical state — which the writer boundary rejects outright once the
    placeholder has been consumed.
    """

    events = await sessions_service.list_interpretation_events(
        UUID(session_id),
        status="all",
        composition_state_id=UUID(current_state_id),
    )
    evidence: set[tuple[str, str, InterpretationKind]] = set()
    for event in events:
        if event.affected_node_id is None or event.user_term is None or event.kind is None:
            continue
        if event.kind is InterpretationKind.SOURCE_DATA_CONTRACT:
            if event.llm_draft is None:
                raise AuditIntegrityError("surfaced source data contract evidence requires its canonical draft")
            parse_source_data_contract_accepted_fields(event.llm_draft)
        evidence.add((event.affected_node_id, event.user_term, event.kind))
    return frozenset(evidence)


async def _auto_surface_prompt_template_reviews_for_state(
    state: CompositionState,
    *,
    sessions_service: SessionServiceProtocol,
    session_id: str,
    current_state_id: str,
    surface_origin: InterpretationSurfaceOrigin,
    model_identifier: str | None,
    model_version: str | None,
    provider: str | None,
    composer_skill_hash: str | None,
    session_operation_context: SessionOperationContext,
    already_surfaced: frozenset[tuple[str, str, InterpretationKind]] = frozenset(),
    repair_mode: bool = False,
) -> HeldDraft:
    """Canonical ``llm_prompt_template`` surfacing pass (see the instance method).

    Module-level so persistence-layer callers that hold a sessions service but
    no composer instance can run the same surfacing as the chat dispatcher and
    proposal settlement, passing the provenance they actually hold.
    """

    from elspeth.web.sessions.protocol import InterpretationResolveError, PromptFileTooLargeError

    held = HeldDraft(state, current_state_id)
    for site in interpretation_sites(state):
        if site.kind is not InterpretationKind.LLM_PROMPT_TEMPLATE:
            continue
        surfaced = _backend_surface_args_for_site(held.state, site)
        if surfaced is None:
            continue
        affected_node_id, user_term, review_draft = surfaced
        if (affected_node_id, user_term, InterpretationKind.LLM_PROMPT_TEMPLATE) in already_surfaced:
            continue
        # The transactional writer owns kind-specific reviewed-content
        # identity. Calling it for every candidate preserves idempotence across
        # unrelated state versions while allowing same-text skeleton changes to
        # supersede stale cards.
        try:
            written = await sessions_service.create_pending_interpretation_event(
                session_id=UUID(session_id),
                composition_state_id=UUID(held.state_id),
                affected_node_id=affected_node_id,
                tool_call_id=f"{BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX}{uuid4()}",  # (D1)
                user_term=user_term,
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                llm_draft=review_draft,
                session_operation_context=session_operation_context,
                surface_origin=surface_origin,
                model_identifier=model_identifier,  # (D2)
                model_version=model_version,  # (D2)
                provider=provider,  # (D2)
                composer_skill_hash=composer_skill_hash,  # (D2)
            )
        except InterpretationResolveError as exc:
            # Settlement keeps the unguarded raise: a fresh state that cannot
            # accept its own surfacing IS a Tier-1 anomaly. A prompt file over
            # an inline cap is not one: it can never run, so no card is owed
            # for it in settlement or repair. That site stays fail-closed, and
            # runtime validation reports the file as blob_inline_refs
            # "oversized" with the cap, the refusal the planner and user see.
            if not repair_mode and type(exc) is not PromptFileTooLargeError:
                raise
            # Repair cannot: the evidence read above is NOT atomic with this
            # write, and the site can be superseded in between — the node
            # removed or mutated by a later state, or the placeholder consumed
            # by a concurrent resolve. The writer boundary is the authority on
            # whether the debt still exists, and it has just said no. Skipping
            # keeps the already-verified stored response intact; raising would
            # turn a valid replay into a 500 over debt that no longer exists.
            _log_surface_skipped(
                session_id=session_id,
                current_state_id=held.state_id,
                affected_node_id=affected_node_id,
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                repair_mode=repair_mode,
                exc=exc,
            )
            continue
        held = held.after(written)
    return held


def _backend_surface_args_for_site(
    state: CompositionState,
    site: InterpretationReviewSite,
) -> tuple[str, str, str] | None:
    """Return ``(affected_node_id, user_term, llm_draft)`` for a site, or
    ``None`` when the writer-boundary precondition does not hold.

    Reads the draft straight from the node/source pending requirement so
    the strict ``create_pending_interpretation_event`` writer boundary
    accepts the insert. ``None`` means "no matching pending requirement" —
    the site is left for the run-time gate (designed advisory polarity).
    """

    if site.kind is InterpretationKind.INVENTED_SOURCE:
        source_name = source_name_from_component_id(site.component_id)
        if source_name is None:
            return None
        source = state.sources[source_name] if source_name in state.sources else None
        if source is None:
            return None
        options = source.options
        if SOURCE_AUTHORING_KEY not in options:
            return None
        draft = _matching_requirement_draft(options, kind=site.kind, user_term=site.user_term)
        if draft is None:
            return None
        return (site.component_id, site.user_term, draft)

    if site.kind is InterpretationKind.SOURCE_DATA_CONTRACT:
        # The data-contract card carries no staged requirement draft — the
        # draft is SERVER-COMPUTED from the graph's demand backtrace plus the
        # source's illustrative sample header, exactly as the
        # request_interpretation_review arm computes it
        # (tools/sessions.py::_assert_affected_component). The writer boundary
        # recomputes the same facts from the persisted head under the session
        # lock and rejects any divergence, so this surfacer can never persist
        # a stale or forged field list (elspeth-da68332faf work item 2).
        source_name = source_name_from_component_id(site.component_id)
        if source_name is None:
            return None
        source = state.sources[source_name] if source_name in state.sources else None
        if source is None or SOURCE_AUTHORING_KEY in source.options:
            return None
        demand = current_source_data_contract_demand(state, source_name)
        if not demand:
            return None
        draft = build_source_data_contract_draft(demand, sample_header_for_source(source))
        return (site.component_id, site.user_term, draft)

    node = next((candidate for candidate in state.nodes if candidate.id == site.component_id), None)
    if node is None:
        return None
    node = with_unfit_reviews_open(node, state)
    options = node.options
    # Prompt/model/vague cards share the event writer's LLM-transform
    # discriminator.  Checking only the requirement draft is insufficient:
    # an aggregation carrying copied LLM options, or a transform with no
    # prompt, still enumerates a fail-closed site but the writer rejects it.
    is_llm_transform = node.node_type == "transform" and node.plugin == "llm"
    if site.kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
        if not is_llm_transform:
            return None
        if llm_prompt_review_refusal(options) is not None:
            # A missing prompt leaves nothing to approve yet: see _site_waits_for_prompt.
            return None
        review_draft = prompt_review_draft_from_options(options)
        if not review_draft:
            raise InvariantError(
                "_auto_surface_prompt_template_reviews: prompt-template interpretation site lost its non-empty prompt surface"
            )
        # The writer requires exactly one matching pending requirement. A
        # requirement-free legacy site cannot become a resolvable card.
        if not _has_pending_prompt_template_requirement(options, user_term=site.user_term):
            return None
        # The card shows what the review attests: a multi-query node's whole
        # prompt surface, any other node's prompt_template. One derivation,
        # shared with the auto-stager that drafted the requirement — returning
        # prompt_template here put the dead node-level template on every
        # multi-query card.
        return (node.id, site.user_term, review_draft)
    if site.kind is InterpretationKind.LLM_MODEL_CHOICE:
        if not is_llm_transform:
            return None
        model = options["model"] if "model" in options else None
        if type(model) is not str or not model:
            return None
        # The site arises from `model` alone, but the writer
        # (_find_llm_transform_node) also requires the step's prompts. Ask the
        # writer's own condition; without them the site stays fail-closed at
        # the run-time gate.
        if llm_prompt_review_refusal(options) is not None:
            return None
        draft = _matching_requirement_draft(options, kind=site.kind, user_term=site.user_term)
        if draft is None or draft != model:
            return None
        return (node.id, site.user_term, draft)
    if site.kind is InterpretationKind.PIPELINE_DECISION:
        draft = _matching_requirement_draft(options, kind=site.kind, user_term=site.user_term)
        if draft is None:
            return None
        try:
            validate_pipeline_decision_node_semantics(
                node=node,
                all_nodes=state.nodes,
                user_term=site.user_term,
                draft=draft,
                context="backend interpretation-review surfacer",
            )
        except ValueError:
            return None
        return (node.id, site.user_term, draft)
    if site.kind is InterpretationKind.VAGUE_TERM:
        # Only authored/staged vague-term requirements are surfaced.
        # Bare legacy placeholders carry no requirement and are left
        # fail-closed at the run-time gate; never invent a draft.
        if not is_llm_transform:
            return None
        prompt_template = options["prompt_template"] if "prompt_template" in options else None
        if type(prompt_template) is not str or not prompt_template:
            return None
        if vague_term_wiring_count(options, user_term=site.user_term) != 1:
            return None
        draft = _matching_requirement_draft(options, kind=site.kind, user_term=site.user_term)
        if draft is None:
            return None
        return (node.id, site.user_term, draft)


def _site_waits_for_prompt(state: CompositionState, site: InterpretationReviewSite) -> bool:
    """Whether a review of an LLM step waits until the step has all its prompts.

    An approval covers the step's whole prompt surface, so no card is offered
    while the step or one of its queries has nothing to send. The site stays:
    the step counts as not reviewed and cannot run, and the draft check says
    what is missing (``llm_user_prompt_missing``). The card follows with the
    version that holds the last missing prompt.
    """
    if site.kind not in (InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.LLM_MODEL_CHOICE):
        return False
    return any(
        node.id == site.component_id and node.node_type == "transform" and node.plugin == "llm" and llm_prompt_missing(node)
        for node in state.nodes
    )


def unsurfaceable_pending_interpretation_review_sites(
    state: CompositionState,
) -> tuple[InterpretationReviewSite, ...]:
    """Return execution-blocking review sites the backend cannot eventize.

    This is the pure pre-persistence view of the same site-to-writer argument
    authority used by :func:`surface_pending_interpretation_reviews_for_state`.
    Paste/import routes use it to reject atomically instead of committing a
    state whose fail-closed execution debt has no consumable review card. A
    site that only waits for a missing prompt is not one of them: its card
    follows when the prompt is there (:func:`_site_waits_for_prompt`).
    """

    return tuple(
        site
        for site in interpretation_sites(state)
        if _backend_surface_args_for_site(state, site) is None and not _site_waits_for_prompt(state, site)
    )


def prepare_pending_interpretation_event_drafts_for_state(
    state: CompositionState,
    *,
    surface_origin: InterpretationSurfaceOrigin,
    model_identifier: str | None,
    model_version: str | None,
    provider: str | None,
    composer_skill_hash: str | None,
    skip_unsurfaceable: bool = False,
) -> tuple[PreparedInterpretationEventDraft, ...]:
    """Prepare the generic surfacer's event cohort for atomic settlement.

    Prompt-template cards retain the established first-pass ordering; every
    kind still delegates to ``_backend_surface_args_for_site``, the one pure
    site-to-writer projection shared with asynchronous repair surfacing.
    Callers must reject ``unsurfaceable_pending_interpretation_review_sites``
    before invoking this function, unless they pass ``skip_unsurfaceable``:
    that leaves out exactly the sites the post-commit surfacer skips (the
    same projection returning ``None``), which stay fail-closed at the
    run-time gate.
    """
    from elspeth.web.sessions.protocol import PreparedInterpretationEventDraft

    sites = interpretation_sites(state)
    ordered_sites = (
        *(site for site in sites if site.kind is InterpretationKind.LLM_PROMPT_TEMPLATE),
        *(site for site in sites if site.kind is not InterpretationKind.LLM_PROMPT_TEMPLATE),
    )
    drafts: list[PreparedInterpretationEventDraft] = []
    for site in ordered_sites:
        surfaced = _backend_surface_args_for_site(state, site)
        if surfaced is None:
            if skip_unsurfaceable or _site_waits_for_prompt(state, site):
                continue
            raise InvariantError("atomic interpretation cohort contains an unsurfaceable pending site")
        affected_node_id, user_term, llm_draft = surfaced
        drafts.append(
            PreparedInterpretationEventDraft(
                event_id=uuid4(),
                affected_node_id=affected_node_id,
                tool_call_id=f"{BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX}{uuid4()}",
                user_term=user_term,
                kind=site.kind,
                llm_draft=llm_draft,
                surface_origin=surface_origin,
                model_identifier=model_identifier,
                model_version=model_version,
                provider=provider,
                composer_skill_hash=composer_skill_hash,
            )
        )
    return tuple(drafts)


async def surface_pending_interpretation_reviews_for_state(
    state: CompositionState,
    *,
    sessions_service: SessionServiceProtocol,
    session_id: str | None,
    current_state_id: str | None,
    surface_origin: InterpretationSurfaceOrigin,
    model_identifier: str | None,
    model_version: str | None,
    provider: str | None,
    composer_skill_hash: str | None,
    session_operation_context: SessionOperationContext,
    only_missing_evidence: bool = False,
) -> HeldDraft | None:
    """Surface the pending reviews of one persisted state (:func:`surface_reviews_on_held_draft`).

    Returns the draft to go on from, or ``None`` without a persisted state. A
    caller that goes on with the draft must take it over: a session that asks
    for no reviews may have a newer head now.
    """

    if session_id is None or current_state_id is None:
        return None
    return await surface_reviews_on_held_draft(
        HeldDraft(state, current_state_id),
        sessions_service=sessions_service,
        session_id=session_id,
        surface_origin=surface_origin,
        model_identifier=model_identifier,
        model_version=model_version,
        provider=provider,
        composer_skill_hash=composer_skill_hash,
        session_operation_context=session_operation_context,
        only_missing_evidence=only_missing_evidence,
    )


async def surface_reviews_on_held_draft(
    held: HeldDraft,
    *,
    sessions_service: SessionServiceProtocol,
    session_id: str,
    surface_origin: InterpretationSurfaceOrigin,
    model_identifier: str | None,
    model_version: str | None,
    provider: str | None,
    composer_skill_hash: str | None,
    session_operation_context: SessionOperationContext,
    only_missing_evidence: bool = False,
) -> HeldDraft:
    """Kind-general pending-review surfacer over one persisted state (B1).

    Returns the draft to go on from. It is ``held`` itself unless the session
    asks for no reviews: a review is then decided at once, and the draft
    carries that decision.

    ``only_missing_evidence`` repairs a surfacing DEBT rather than surfacing
    afresh: every site already carrying evidence on this state — in any
    resolution status — is left alone, and only genuinely missing sites are
    written. Replay can re-run this pass over
    a historical committed state that may since have been reviewed and
    superseded. Settlement-time callers leave it False: their state is new,
    nothing can have evidence yet, and the writer's own draft-aware dedup
    must stay free to supersede stale cards.

    Canonical shared implementation behind
    :meth:`InterpretationSurfacing.surface_pending_interpretation_reviews` — see
    that method's docstring for the polarity/skip contract. Module-level so
    settlement can run the same pass as the chat dispatcher without a composer
    instance; otherwise pending requirements produce no event rows and
    execution fails closed with ``UnresolvedInterpretationPlaceholderError``.
    """

    state = held.state
    current_state_id = held.state_id
    already_surfaced: frozenset[tuple[str, str, InterpretationKind]] = frozenset()
    if only_missing_evidence:
        already_surfaced = await _surfaced_evidence_keys(
            sessions_service,
            session_id=session_id,
            current_state_id=current_state_id,
        )
    if not _has_unsurfaced_site(state, already_surfaced):
        return held
    # Surfacing is a write: the interpretation writer admits only COMPOSE or
    # PROPOSAL authority. A caller holding a shareable BLOB_READ admission
    # (the validate route's repair pass) escalates to its own COMPOSE lease
    # for the write step only — the read lease stays what it is, and a
    # pass with nothing to repair (the common page load) never takes one.
    if session_operation_context.operation_kind is SessionOperationKind.BLOB_READ:
        write_lease = await SessionOperationLease.acquire(
            sessions_service.session_operation_authority,
            session_id=UUID(session_id),
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions_service.session_operation_owner_instance_id,
            lease_seconds=sessions_service.session_operation_lease_seconds,
        )
        try:
            return await _surface_pending_interpretation_reviews_under_writer(
                state,
                sessions_service=sessions_service,
                session_id=session_id,
                current_state_id=current_state_id,
                surface_origin=surface_origin,
                model_identifier=model_identifier,
                model_version=model_version,
                provider=provider,
                composer_skill_hash=composer_skill_hash,
                already_surfaced=already_surfaced,
                only_missing_evidence=only_missing_evidence,
                session_operation_context=write_lease.context,
            )
        finally:
            await write_lease.close()
    return await _surface_pending_interpretation_reviews_under_writer(
        state,
        sessions_service=sessions_service,
        session_id=session_id,
        current_state_id=current_state_id,
        surface_origin=surface_origin,
        model_identifier=model_identifier,
        model_version=model_version,
        provider=provider,
        composer_skill_hash=composer_skill_hash,
        already_surfaced=already_surfaced,
        only_missing_evidence=only_missing_evidence,
        session_operation_context=session_operation_context,
    )


def _has_unsurfaced_site(
    state: CompositionState,
    already_surfaced: frozenset[tuple[str, str, InterpretationKind]],
) -> bool:
    """Whether the surfacer would write at least once: one predicate for both arms."""
    for site in interpretation_sites(state):
        surfaced = _backend_surface_args_for_site(state, site)
        if surfaced is None:
            continue
        affected_node_id, user_term, _draft = surfaced
        if (affected_node_id, user_term, site.kind) not in already_surfaced:
            return True
    return False


async def has_pending_interpretation_review_surfacing_debt(
    state: CompositionState,
    *,
    sessions_service: SessionServiceProtocol,
    session_id: str,
    current_state_id: str,
) -> bool:
    """Read whether this committed state's surfaceable sites lack evidence.

    This is advisory, not write authority or an atomic completion guarantee:
    unresolved evidence can be removed by orphan recovery after this read.
    A caller finding debt must acquire its own writer authority and run the
    surfacer, which rereads evidence under that authority before writing.
    """
    already_surfaced = await _surfaced_evidence_keys(
        sessions_service,
        session_id=session_id,
        current_state_id=current_state_id,
    )
    return _has_unsurfaced_site(state, already_surfaced)


async def _surface_pending_interpretation_reviews_under_writer(
    state: CompositionState,
    *,
    sessions_service: SessionServiceProtocol,
    session_id: str,
    current_state_id: str,
    surface_origin: InterpretationSurfaceOrigin,
    model_identifier: str | None,
    model_version: str | None,
    provider: str | None,
    composer_skill_hash: str | None,
    already_surfaced: frozenset[tuple[str, str, InterpretationKind]],
    only_missing_evidence: bool,
    session_operation_context: SessionOperationContext,
) -> HeldDraft:
    """Both surfacing arms under one writer's authority."""
    from elspeth.web.sessions.protocol import InterpretationResolveError

    # llm_prompt_template is already handled by the existing surfacer,
    # which carries the exact draft-aware dedup the writer boundary needs.
    held = await _auto_surface_prompt_template_reviews_for_state(
        state,
        sessions_service=sessions_service,
        session_id=session_id,
        current_state_id=current_state_id,
        surface_origin=surface_origin,
        model_identifier=model_identifier,
        model_version=model_version,
        provider=provider,
        composer_skill_hash=composer_skill_hash,
        already_surfaced=already_surfaced,
        repair_mode=only_missing_evidence,
        session_operation_context=session_operation_context,
    )
    for site in interpretation_sites(state):
        if site.kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
            continue  # handled above
        surfaced = _backend_surface_args_for_site(held.state, site)
        if surfaced is None:
            continue
        affected_node_id, user_term, llm_draft = surfaced
        if (affected_node_id, user_term, site.kind) in already_surfaced:
            continue
        # Do not pre-deduplicate by draft text here. The writer compares the
        # canonical per-kind reviewed artifact under the session transaction,
        # reusing only coherent authority and abandoning superseded cards.
        # W1 backstop: the per-kind precondition above is NECESSARY but not
        # always SUFFICIENT (e.g. pipeline_decision must additionally pass
        # validate_pipeline_decision_semantics, which the surfacer does not
        # replicate). create_pending_interpretation_event raises
        # InterpretationResolveError on an expected boundary mismatch, and this runs AFTER
        # save_composition_state at a persist seam with NO outer except — so
        # an unguarded raise would 500 and wedge the session. Skip the site
        # instead; it stays fail-closed at the run-time gate (advisory
        # polarity). Not an audit or telemetry event, but the refusal is
        # logged once (see _log_surface_skipped): a silent skip left review
        # debt with no card and no trace of why.
        try:
            written = await sessions_service.create_pending_interpretation_event(
                session_id=UUID(session_id),
                composition_state_id=UUID(held.state_id),
                affected_node_id=affected_node_id,
                tool_call_id=f"{BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX}{uuid4()}",
                user_term=user_term,
                kind=site.kind,
                llm_draft=llm_draft,
                session_operation_context=session_operation_context,
                surface_origin=surface_origin,
                model_identifier=model_identifier,
                model_version=model_version,
                provider=provider,
                composer_skill_hash=composer_skill_hash,
            )
        except InterpretationResolveError as exc:
            _log_surface_skipped(
                session_id=session_id,
                current_state_id=held.state_id,
                affected_node_id=affected_node_id,
                kind=site.kind,
                repair_mode=only_missing_evidence,
                exc=exc,
            )
            continue
        held = held.after(written)
    return held


class InterpretationSurfacing:
    """Owns interpretation review reads, draft admission, and publication."""

    def __init__(
        self,
        *,
        sessions_service: SessionServiceProtocol | None,
        per_term_cap: int,
        per_session_day_cap: int,
        model_identifier: str,
        provider: str,
        composer_skill_hash: str,
    ) -> None:
        self._sessions_service = sessions_service
        self._per_term_cap = per_term_cap
        self._per_session_day_cap = per_session_day_cap
        self._model_identifier = model_identifier
        self._provider = provider
        self._composer_skill_hash = composer_skill_hash

    def _sessions_service_required(self) -> SessionServiceProtocol:
        if self._sessions_service is None:
            raise RuntimeError("sessions_service not wired")
        return self._sessions_service

    async def _rate_capped_vague_term_sites(
        self,
        sites: tuple[tuple[str, str, InterpretationKind], ...],
        *,
        session_id: str | None,
        current_state_id: str | None,
    ) -> frozenset[tuple[str, str, InterpretationKind]]:
        """Return the vague_term sites whose review request a rate cap refuses now.

        Answers in the handler's order for a request on the current persisted
        state: a site with a user-approved event for its exact
        ``(kind, user_term, affected_node_id)`` on this branch is answered by
        the dedup gate (idempotent or duplicate), never by a cap; every other
        site is checked with :func:`interpretation_rate_cap_hit`, the counting
        rule the handler refuses with. The ``AUTO_INTERPRETED_NO_SURFACES`` row
        a refusal writes carries no node or term, so the refusal itself cannot
        be matched to a site; recomputing the cap can.
        """
        candidates = tuple(site for site in sites if site[2] is InterpretationKind.VAGUE_TERM)
        if session_id is None or current_state_id is None or not candidates:
            return frozenset()
        sessions_service = self._sessions_service_required()
        composition_state_id = UUID(current_state_id)
        now = datetime.now(UTC)
        events = await rate_capped_reviews(
            sessions_service.list_interpretation_events, UUID(session_id), composition_state_id=composition_state_id, now=now
        )
        capped: set[tuple[str, str, InterpretationKind]] = set()
        for site in candidates:
            component_id, user_term, kind = site
            if any(
                event.interpretation_source is InterpretationSource.USER_APPROVED
                and event.composition_state_id == composition_state_id
                and event.kind is kind
                and event.user_term == user_term
                and event.affected_node_id == component_id
                for event in events
            ):
                continue
            cap_hit = interpretation_rate_cap_hit(
                events,
                user_term=user_term,
                composition_state_id=composition_state_id,
                per_term_cap=self._per_term_cap,
                per_session_day_cap=self._per_session_day_cap,
                now=now,
            )
            if cap_hit is not None:
                capped.add(site)
        return frozenset(capped)

    async def _missing_pending_interpretation_review_sites(
        self,
        state: CompositionState,
        *,
        session_id: str | None,
    ) -> tuple[tuple[str, str, InterpretationKind], ...]:
        """Return pending interpretation handoffs that cannot be resolved."""

        sites = interpretation_sites(state)
        if session_id is None:
            return ()
        sessions_service = self._sessions_service_required()
        events = await sessions_service.list_interpretation_events(UUID(session_id), status="pending")
        pending_sites = {
            (event.affected_node_id, event.user_term.strip(), event.kind)
            for event in events
            if event.affected_node_id is not None and event.user_term is not None and event.kind is not None
        }
        missing_or_unresolvable: dict[tuple[str, str, InterpretationKind], None] = {}
        for site in sites:
            site_key = (site.component_id, site.user_term, site.kind)
            if site_key not in pending_sites:
                missing_or_unresolvable[site_key] = None
        for event in events:
            if event.kind is not InterpretationKind.VAGUE_TERM or event.affected_node_id is None or event.user_term is None:
                continue
            event_site_key = (event.affected_node_id, event.user_term.strip(), event.kind)
            wiring_count = _resolvable_vague_term_count(
                state,
                node_id=event_site_key[0],
                term=event_site_key[1],
            )
            if wiring_count != 1:
                missing_or_unresolvable[event_site_key] = None
        return tuple(missing_or_unresolvable)

    async def _auto_surface_prompt_template_reviews(
        self,
        state: CompositionState,
        *,
        session_id: str | None,
        current_state_id: str | None,
        session_operation_context: SessionOperationContext | None = None,
    ) -> HeldDraft | None:
        """Surface a pending ``llm_prompt_template`` review EVENT, backend-derived.

        For every LLM node that carries a pending auto-staged
        ``llm_prompt_template`` requirement and does not yet have a pending event
        for it, create the pending event against the FINAL frozen skeleton at
        turn finalization. Because the skeleton can no longer mutate this turn
        once we reach the orphan gate, a review surfaced here can never go stale
        against a later skeleton mutation (elspeth-e51216d305 Case B). Idempotent
        (skips nodes that already have a pending PT event) and a no-op when there
        is no session or no persisted state id. See (D1)-(D5) in the plan.

        The honest provenance sentinel ``tool_call_id="backend_auto_surface:..."``
        (D1) records that no LLM tool call produced this event; the user still
        reviews it, so ``interpretation_source`` stays ``user_approved``.
        """

        if session_id is None or current_state_id is None:
            return None
        # (D2 / Task 7 LOW-b) model_version == model_identifier == self._model_identifier
        # is INTENTIONAL here: a backend-derived surface has no LLM response
        # object to resolve a provider-reported model from, so we cannot use
        # the LLM-surfaced path's safe_response_model(response). This deliberate
        # divergence is the most audit-honest value available at this surface.
        if session_operation_context is None:
            raise RuntimeError("pending interpretation surfacing requires the compose operation context")
        return await _auto_surface_prompt_template_reviews_for_state(
            state,
            sessions_service=self._sessions_service_required(),
            session_id=session_id,
            current_state_id=current_state_id,
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier=self._model_identifier,  # (D2)
            model_version=self._model_identifier,  # (D2)
            provider=self._provider,  # (D2)
            composer_skill_hash=self._composer_skill_hash,  # (D2)
            session_operation_context=session_operation_context,
        )

    def prepare_pending_interpretation_reviews(self, state: CompositionState) -> tuple[PreparedInterpretationEventDraft, ...]:
        """Freeze the planner candidate's review cohort before its atomic write.

        The state is a planner candidate or, on replay, a committed head the
        caller has already checked as stored data.
        """
        if unsurfaceable_pending_interpretation_review_sites(state):
            raise InvariantError("pipeline candidate has an unsurfaceable pending interpretation site")
        return prepare_pending_interpretation_event_drafts_for_state(
            state,
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier=self._model_identifier,
            model_version=self._model_identifier,
            provider=self._provider,
            composer_skill_hash=self._composer_skill_hash,
        )

    def prepare_surfaceable_pending_interpretation_reviews(self, state: CompositionState) -> tuple[PreparedInterpretationEventDraft, ...]:
        """Freeze the review cohort an accepted ordinary proposal commits with its head.

        The cohort is what :meth:`surface_pending_interpretation_reviews` would
        write for this state after an auto-commit: one draft per site the
        backend can eventize, with the same provenance. A site it cannot
        eventize is left out rather than refused, as that surfacer leaves it
        out. The accepted state may carry such a site from before the
        proposal, and refusing here would make every later accept fail on it.
        A decision review whose term this release does not register is not
        such a site: it refuses the session as recorded by an earlier release.
        """
        refuse_unregistered_stored_decision_reviews(state)
        return prepare_pending_interpretation_event_drafts_for_state(
            state,
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier=self._model_identifier,
            model_version=self._model_identifier,
            provider=self._provider,
            composer_skill_hash=self._composer_skill_hash,
            skip_unsurfaceable=True,
        )

    async def settle_automatic_decisions(
        self,
        held: HeldDraft,
        *,
        session_id: str,
        session_operation_context: SessionOperationContext,
    ) -> HeldDraft:
        """Decide what is open in a session that asks for no reviews.

        A running turn calls this before anything judges its draft, so that
        preflight, the advisor and the reply all read the decided draft. It
        writes nothing where reviews are on: a card belongs to the draft the
        turn ends with (:meth:`surface_pending_interpretation_reviews`).
        """
        if not interpretation_sites(held.state):
            return held
        sessions_service = self._sessions_service_required()
        preferences = await sessions_service.get_composer_preferences(UUID(session_id))
        if not preferences.interpretation_review_disabled:
            return held
        refuse_unregistered_stored_decision_reviews(held.state)
        return await surface_reviews_on_held_draft(
            held,
            sessions_service=sessions_service,
            session_id=session_id,
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier=self._model_identifier,
            model_version=self._model_identifier,
            provider=self._provider,
            composer_skill_hash=self._composer_skill_hash,
            session_operation_context=session_operation_context,
        )

    async def surface_pending_interpretation_reviews(
        self,
        state: CompositionState,
        *,
        session_id: str | None,
        current_state_id: str | None,
        only_missing_evidence: bool = False,
        session_operation_context: SessionOperationContext,
    ) -> HeldDraft | None:
        """Kind-general backend surfacer for persisted composition state.

        Returns the draft to go on from (``None`` without a persisted state);
        see :func:`surface_pending_interpretation_reviews_for_state`.

        This pass runs after site-creating commits and surfaces a resolvable pending EVENT for every site
        whose writer-boundary precondition holds — covering every
        ``InterpretationKind`` member, not just ``llm_prompt_template``.

        Each branch reads the site's ``draft``/``user_term`` from the node or
        source requirement so the strict per-kind writer boundary
        (``create_pending_interpretation_event``) accepts the insert; a site
        with no matching pending requirement (e.g. a bare legacy vague-term
        token) is SKIPPED and left fail-closed at the run-time gate, the
        designed advisory polarity (spec §5 B1). No backend word-list heuristic
        and no synthesized "cool"/"legacy" draft are permitted.

        Honest provenance: the sentinel ``tool_call_id="backend_auto_surface:..."``
        records that no LLM tool call produced the event; the user still
        reviews it, so ``interpretation_source`` stays ``user_approved``.
        Idempotent and a no-op when there is no session/persisted state.

        ``only_missing_evidence=True`` is the /validate backstop mode
        (elspeth-03f5728c33): a compose that dies after persisting its mutating
        turn (deferred cancellation, convergence timeout, plugin crash) never
        reaches the finalize surfacer, stranding pending requirements with no
        event rows. Repair mode surfaces only the genuinely missing sites and
        leaves every site already carrying evidence — in any resolution
        status — untouched, so re-running it over a partially reviewed state
        neither duplicates live cards nor resurrects resolved ones.

        The state is persisted, so a decision review in it whose term this
        release does not register refuses the session as recorded by an
        earlier release instead of being skipped as unsurfaceable.
        """

        if session_id is None or current_state_id is None:
            return None
        refuse_unregistered_stored_decision_reviews(state)
        return await surface_pending_interpretation_reviews_for_state(
            state,
            sessions_service=self._sessions_service_required(),
            session_id=session_id,
            current_state_id=current_state_id,
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier=self._model_identifier,
            model_version=self._model_identifier,
            provider=self._provider,
            composer_skill_hash=self._composer_skill_hash,
            only_missing_evidence=only_missing_evidence,
            session_operation_context=session_operation_context,
        )
