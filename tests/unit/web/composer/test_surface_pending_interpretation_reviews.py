from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
import structlog
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.tools.sessions import _assert_affected_component
from elspeth.web.config import WebSettings
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    PROMPT_TEMPLATE_PARTS_KEY,
    RAW_HTML_CLEANUP_REVIEW_DRAFT,
    RAW_HTML_CLEANUP_USER_TERM,
    SOURCE_AUTHORING_KEY,
    SOURCE_COMPONENT_ID,
    InterpretationReviewPending,
    materialize_state_for_execution,
    prompt_review_draft_from_options,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord, InterpretationResolveError
from elspeth.web.sessions.routes._helpers import _open_decision_matters
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.unit.web.composer.test_decision_rows_stay_owed import _decided, _node, _state
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


@pytest.fixture
def engine():
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
    return eng


@pytest.fixture
def sessions_service(engine) -> SessionServiceImpl:
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.sessions"),
    )


@pytest.fixture(autouse=True)
def _force_available(monkeypatch: pytest.MonkeyPatch) -> None:
    def _available(*, model: str, **_kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=model, provider="anthropic")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", _available)


def _composer(tmp_path, sessions_service) -> ComposerServiceImpl:
    from unittest.mock import MagicMock

    from elspeth.web.catalog.protocol import CatalogService

    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = []
    catalog.list_transforms.return_value = []
    catalog.list_sinks.return_value = []
    settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        composer_model="anthropic/claude-opus-4-7",
        shareable_link_signing_key=b"\x00" * 32,
    )
    return ComposerServiceImpl.for_trained_operator(
        catalog=catalog,
        settings=settings,
        sessions_service=sessions_service,
        session_engine=sessions_service._engine,
    )


def _pt_node() -> NodeSpec:
    prompt = "Read {{ row.html }} and return JSON."
    return NodeSpec(
        id="rate_node",
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="out",
        on_error=None,
        options={
            "prompt_template": prompt,
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "prompt_template_review",
                    "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                    "user_term": "llm_prompt_template:rate_node",
                    "status": "pending",
                    "draft": prompt,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


async def _persist(sessions_service: SessionServiceImpl, state: CompositionState) -> tuple[UUID, UUID]:
    from tests.fixtures.identities import ensure_test_identity

    with sessions_service._engine.begin() as conn:
        ensure_test_identity(conn, identity_id="u")
    session = await sessions_service.create_session("u", "surfacer test", "local")
    session_id = session.id
    record = await _save_state_for_session(sessions_service, session_id, state)
    return session_id, record.id


async def _surface(
    composer: ComposerServiceImpl,
    sessions_service: SessionServiceImpl,
    state: CompositionState,
    *,
    session_id: UUID,
    state_id: UUID,
) -> None:
    context = await sessions_service._run_sync(
        lambda: sessions_service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions_service.session_operation_owner_instance_id,
            lease_seconds=sessions_service.session_operation_lease_seconds,
        )
    )
    try:
        await composer._interpretation_surfacing.surface_pending_interpretation_reviews(
            state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            session_operation_context=context,
        )
    finally:
        await sessions_service._run_sync(sessions_service.session_operation_authority.release, context)


async def _save_state_for_session(
    sessions_service: SessionServiceImpl,
    session_id: UUID,
    state: CompositionState,
) -> CompositionStateRecord:
    state_dict = state.to_dict()
    context = await sessions_service._run_sync(
        lambda: sessions_service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions_service.session_operation_owner_instance_id,
            lease_seconds=sessions_service.session_operation_lease_seconds,
        )
    )
    try:
        return await sessions_service.save_composition_state(
            session_id,
            CompositionStateData(
                nodes=state_dict["nodes"],
                sources=state_dict["sources"],
                metadata_=state_dict["metadata"],
                is_valid=True,
            ),
            provenance="tool_call",
            session_operation_context=context,
        )
    finally:
        await sessions_service._run_sync(sessions_service.session_operation_authority.release, context)


@pytest.mark.asyncio
async def test_surfacer_surfaces_prompt_template(tmp_path, sessions_service) -> None:
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(_pt_node(),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    kinds = {e.kind for e in events}
    assert InterpretationKind.LLM_PROMPT_TEMPLATE in kinds


def _model_choice_node(model: str = "anthropic/claude-sonnet-4.6") -> NodeSpec:
    return NodeSpec(
        id="rate_node",
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="out",
        on_error=None,
        options={
            "prompt_template": "Rate this row and return JSON.",
            "model": model,
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "prompt_template_review:rate_node",
                    "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                    "user_term": "llm_prompt_template:rate_node",
                    "status": "pending",
                    "draft": "Rate this row and return JSON.",
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                },
                {
                    "id": "model_choice_review:rate_node",
                    "kind": InterpretationKind.LLM_MODEL_CHOICE.value,
                    "user_term": "llm_model_choice:rate_node",
                    "status": "pending",
                    "draft": model,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                },
            ],
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


@pytest.mark.asyncio
async def test_surfacer_surfaces_model_choice(tmp_path, sessions_service) -> None:
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(_model_choice_node(),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    kinds = {e.kind for e in events}
    assert InterpretationKind.LLM_MODEL_CHOICE in kinds
    assert InterpretationKind.LLM_PROMPT_TEMPLATE in kinds


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_each_blocking_review_of_a_multi_query_step_has_a_card(tmp_path, sessions_service, shared: bool) -> None:
    node = _model_choice_node()
    options = deep_thaw(node.options)
    if not shared:
        del options["prompt_template"]
    options["queries"] = [
        {"name": "first", "template": "Rate {{ row.text }}", "input_fields": {"text": "text"}},
        {"name": "second", "template": "Describe {{ row.text }}", "input_fields": {"text": "text"}},
    ]
    options[INTERPRETATION_REQUIREMENTS_KEY][0]["draft"] = prompt_review_draft_from_options(options)
    state = CompositionState(
        source=None, nodes=(replace(node, options=options),), edges=(), outputs=(), metadata=PipelineMetadata(), version=1
    )
    held = materialize_state_for_execution(state)
    assert isinstance(held, InterpretationReviewPending)
    session_id, state_id = await _persist(sessions_service, state)
    await _surface(_composer(tmp_path, sessions_service), sessions_service, state, session_id=session_id, state_id=state_id)
    cards = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(cards) == len(held.sites) == 2
    assert {card.kind for card in cards} == {InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.LLM_MODEL_CHOICE}
    for card in cards:
        assert _assert_affected_component(state, node.id, card.kind, card.user_term, card.llm_draft) == card.llm_draft


@pytest.mark.asyncio
async def test_surfacer_is_idempotent(tmp_path, sessions_service) -> None:
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(_model_choice_node(),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    mc = [e for e in events if e.kind is InterpretationKind.LLM_MODEL_CHOICE]
    assert len(mc) == 1


@pytest.mark.asyncio
async def test_model_choice_changed_identity_supersedes_old_event(tmp_path, sessions_service) -> None:
    """A newly staged model authority abandons the stale pending card."""
    composer = _composer(tmp_path, sessions_service)
    old_model = "anthropic/claude-sonnet-4.5"
    new_model = "anthropic/claude-sonnet-4.6"
    old_state = CompositionState(
        source=None,
        nodes=(_model_choice_node(old_model),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, old_state_id = await _persist(sessions_service, old_state)
    await _surface(composer, sessions_service, old_state, session_id=session_id, state_id=old_state_id)

    new_state = CompositionState(
        source=None,
        nodes=(_model_choice_node(new_model),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=2,
    )
    new_record = await _save_state_for_session(sessions_service, session_id, new_state)
    await _surface(composer, sessions_service, new_state, session_id=session_id, state_id=new_record.id)
    events = await sessions_service.list_interpretation_events(session_id, status="all")
    model_events = [event for event in events if event.kind is InterpretationKind.LLM_MODEL_CHOICE]
    assert [(event.llm_draft, event.choice) for event in model_events] == [
        (old_model, InterpretationChoice.SUPERSEDED),
        (new_model, InterpretationChoice.PENDING),
    ]


def _staged_vague_term_node() -> NodeSpec:
    draft = "modern, useful, engaging, and clear for the public."
    return NodeSpec(
        id="rate_node",
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="out",
        on_error=None,
        options={
            "prompt_template": "Rate how pending interpretation this is.",
            PROMPT_TEMPLATE_PARTS_KEY: [
                {"kind": "text", "text": "Rate how "},
                {"kind": "interpretation_ref", "requirement_id": "vague_term_review:rate_node"},
                {"kind": "text", "text": " this is."},
            ],
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "vague_term_review:rate_node",
                    "kind": InterpretationKind.VAGUE_TERM.value,
                    "user_term": "cool",
                    "status": "pending",
                    "draft": draft,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


@pytest.mark.asyncio
async def test_surfacer_surfaces_staged_vague_term(tmp_path, sessions_service) -> None:
    # A staged vague-term requirement with an authored draft is surfaced.
    # This is NOT a backend word-list heuristic and NOT an invented draft.
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(_staged_vague_term_node(),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    vt = [e for e in events if e.kind is InterpretationKind.VAGUE_TERM]
    assert len(vt) == 1
    assert vt[0].user_term == "cool"
    assert vt[0].llm_draft == "modern, useful, engaging, and clear for the public."


@pytest.mark.asyncio
async def test_surfacer_skips_bare_vague_term(tmp_path, sessions_service) -> None:
    # A bare {{interpretation:cool}} token with NO staged requirement is a
    # legacy vague_term site. The surfacer must SKIP it (left fail-closed
    # at the run-time gate) and must not infer a draft from the word "cool".
    node = NodeSpec(
        id="rate_node",
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="out",
        on_error=None,
        options={"prompt_template": "Rate how {{interpretation:cool}} this is."},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(node,),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    # Must not raise: the surfacer returns None for a bare token (no staged
    # requirement) BEFORE it ever calls the writer, so the writer boundary is
    # never reached. (The writer would actually ACCEPT a bare vague_term — the
    # node has a non-empty prompt_template, so _find_llm_transform_node passes
    # and the else-branch does no VAGUE_TERM check; the skip is the designed
    # advisory polarity, not protection against a writer rejection.)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    vt = [e for e in events if e.kind is InterpretationKind.VAGUE_TERM]
    assert vt == []


def _model_only_node(model: str = "anthropic/claude-sonnet-4.6") -> NodeSpec:
    # W1: an llm node with `model` + a staged llm_model_choice requirement but
    # NO prompt_template. The model_choice SITE emitter fires on `model` alone,
    # so the surfacer's precondition would be met — but the strict writer
    # boundary's else-branch REQUIRES a non-empty prompt_template and would
    # reject the shape with InterpretationResolveError(ValueError). The surfacer
    # must SKIP (precondition guard + try/except backstop), never raise.
    return NodeSpec(
        id="rate_node",
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="out",
        on_error=None,
        options={
            "model": model,
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "model_choice_review:rate_node",
                    "kind": InterpretationKind.LLM_MODEL_CHOICE.value,
                    "user_term": "llm_model_choice:rate_node",
                    "status": "pending",
                    "draft": model,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


@pytest.mark.asyncio
async def test_surfacer_skips_model_only_node_without_prompt_template(tmp_path, sessions_service) -> None:
    # W1: the surfacer's model_choice precondition is necessary-but-not-sufficient
    # — the writer ALSO requires a non-empty prompt_template. A model-only node
    # must be SKIPPED (left fail-closed at the run-time gate), NOT raised as a 500
    # at the persist seam. Note: if interpretation_sites does not emit a
    # model_choice site for a prompt_template-less node, this assertion still holds
    # (no event surfaced) and the guard is belt-and-suspenders — correct either way.
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(_model_only_node(),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    # Must NOT raise even though the writer boundary would reject this shape.
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    mc = [e for e in events if e.kind is InterpretationKind.LLM_MODEL_CHOICE]
    assert mc == []


def _llm_authored_source() -> SourceSpec:
    # An LLM-authored source: modality must be one that requires LLM provenance
    # (CreationModality.LLM_GENERATED) so _pending_source_sites yields an
    # invented_source site, and content_hash must be a populated string for the
    # writer boundary (create_pending_interpretation_event INVENTED_SOURCE
    # branch). The staged requirement's user_term is the verbatim
    # "llm_generated_source" that _pending_source_sites emits for the site.
    content_hash = "a" * 64
    return SourceSpec(
        plugin="inline_blob",
        options={
            SOURCE_AUTHORING_KEY: {
                "modality": "llm_generated",
                "content_hash": content_hash,
            },
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "invented_source_review",
                    "kind": InterpretationKind.INVENTED_SOURCE.value,
                    "user_term": "llm_generated_source",
                    "status": "pending",
                    "draft": "rows: [{url: https://example.gov}]",
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        },
        on_success="main",
        on_validation_failure="discard",
    )


@pytest.mark.asyncio
async def test_surfacer_surfaces_every_named_invented_source(tmp_path, sessions_service) -> None:
    # Every LLM-authored named source carrying a staged invented_source
    # requirement surfaces its own resolvable pending event.
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        sources={SOURCE_COMPONENT_ID: _llm_authored_source(), "orders": _llm_authored_source()},
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    invented_source_events = [event for event in events if event.kind is InterpretationKind.INVENTED_SOURCE]
    assert {event.affected_node_id for event in invented_source_events} == {"source", "source:orders"}


def _field_mapper_pipeline_decision_node(
    draft: str = RAW_HTML_CLEANUP_REVIEW_DRAFT,
) -> NodeSpec:
    # A field_mapper node carrying a staged pipeline_decision requirement for the
    # raw-HTML cleanup decision. To satisfy validate_pipeline_decision_semantics
    # for a draft that names both the "raw html" and "fingerprint" markers, the
    # node must use plugin="field_mapper", select_only=True, a non-empty mapping,
    # and that mapping must not preserve any raw HTML/fingerprint field (rating
    # and url are plain data fields). With no web_scrape node in the pipeline the
    # web_scrape_raw_fields set is empty, so the validator only inspects the
    # mapping field names. user_term is the canonical RAW_HTML_CLEANUP_USER_TERM.
    return NodeSpec(
        id="field_mapper_cleanup",
        node_type="transform",
        plugin="field_mapper",
        input="rated",
        on_success="main",
        on_error=None,
        options={
            "select_only": True,
            "mapping": {"rating": "rating", "url": "url"},
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "pipeline_decision_review",
                    "kind": InterpretationKind.PIPELINE_DECISION.value,
                    "user_term": RAW_HTML_CLEANUP_USER_TERM,
                    "status": "pending",
                    "draft": draft,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


@pytest.mark.asyncio
async def test_surfacer_surfaces_pipeline_decision(tmp_path, sessions_service) -> None:
    # A field_mapper node carrying a staged pipeline_decision requirement
    # surfaces a resolvable pending event at the recipe-apply writer boundary.
    # The PIPELINE_DECISION branch of create_pending_interpretation_event
    # requires exactly one pending requirement plus a passing
    # validate_pipeline_decision_semantics check.
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(_field_mapper_pipeline_decision_node(),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    kinds = {e.kind for e in events}
    assert InterpretationKind.PIPELINE_DECISION in kinds
    [event] = events
    matter = (await _open_decision_matters(sessions_service, session_id, events))[event.id]
    assert matter.shown_by_value and matter.llm_gave_text
    assert [(fact.name, fact.label, fact.value) for fact in matter.facts] == [
        ("select_only", None, "Yes"),
        ("mapping", "rating", "rating"),
        ("mapping", "url", "url"),
    ]


@pytest.mark.asyncio
async def test_open_shield_cards_use_the_graph_of_each_draft(tmp_path, sessions_service: SessionServiceImpl) -> None:
    composer = _composer(tmp_path, sessions_service)

    def draft(source: str, step: str, model: str) -> CompositionState:
        state = _state(
            _node(step, "passthrough", {"schema": {"mode": "observed"}}, input_name=f"{source}_rows", output=f"{step}_out"),
            _node(model, "llm", {"prompt_template": "Summarise.", "schema": {"mode": "observed"}}, input_name=f"{step}_out"),
        )
        state = replace(state, sources={source: replace(state.sources["source"], on_success=f"{source}_rows")})
        return _decided(state, model, PROMPT_SHIELD_USER_TERM, accepted=False)

    first = draft("tickets", "prepare", "summarise")
    session_id, first_id = await _persist(sessions_service, first)
    await _surface(composer, sessions_service, first, session_id=session_id, state_id=first_id)
    added = draft("reviews", "clean", "classify")
    second = replace(first, nodes=first.nodes + added.nodes, sources={**first.sources, **added.sources}, version=first.version + 1)
    second_id = (await _save_state_for_session(sessions_service, session_id, second)).id
    await _surface(composer, sessions_service, second, session_id=session_id, state_id=second_id)

    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    by_draft = {event.composition_state_id: event for event in events if event.user_term == PROMPT_SHIELD_USER_TERM}
    assert set(by_draft) == {first_id, second_id}
    cards = [by_draft[first_id], by_draft[second_id]]
    matters = await _open_decision_matters(sessions_service, session_id, cards)
    assert [[(fact.name, fact.value, fact.label) for fact in matters[card.id].facts] for card in cards] == [
        [("llm_step", "summarise", None), ("step_before", "prepare", "passthrough"), ("source_before", "tickets", "prepare")],
        [("llm_step", "classify", None), ("step_before", "clean", "passthrough"), ("source_before", "reviews", "clean")],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("writer_error_type", "propagates"),
    [(InterpretationResolveError, False), (ValueError, True)],
)
async def test_pipeline_decision_surfacer_only_skips_expected_writer_refusal(
    tmp_path,
    sessions_service,
    monkeypatch: pytest.MonkeyPatch,
    writer_error_type: type[ValueError],
    propagates: bool,
) -> None:
    composer = _composer(tmp_path, sessions_service)
    state = CompositionState(
        source=None,
        nodes=(_field_mapper_pipeline_decision_node(),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _persist(sessions_service, state)
    writer_error = writer_error_type("writer refusal")
    calls = 0

    async def fail_writer(**_kwargs: object) -> None:
        nonlocal calls
        calls += 1
        raise writer_error

    monkeypatch.setattr(sessions_service, "create_pending_interpretation_event", fail_writer)
    if propagates:
        with pytest.raises(ValueError) as raised:
            await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
        assert raised.value is writer_error
    else:
        await _surface(composer, sessions_service, state, session_id=session_id, state_id=state_id)
    assert calls == 1
    assert await sessions_service.list_interpretation_events(session_id, status="pending") == []


@pytest.mark.asyncio
async def test_pipeline_decision_changed_identity_supersedes_old_event(tmp_path, sessions_service) -> None:
    """A newly authored decision authority abandons the stale pending card."""
    composer = _composer(tmp_path, sessions_service)
    old_draft = "Drop raw HTML fields before writing output."
    new_draft = RAW_HTML_CLEANUP_REVIEW_DRAFT
    old_state = CompositionState(
        source=None,
        nodes=(_field_mapper_pipeline_decision_node(old_draft),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, old_state_id = await _persist(sessions_service, old_state)
    await _surface(composer, sessions_service, old_state, session_id=session_id, state_id=old_state_id)

    new_state = CompositionState(
        source=None,
        nodes=(_field_mapper_pipeline_decision_node(new_draft),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=2,
    )
    new_record = await _save_state_for_session(sessions_service, session_id, new_state)
    await _surface(composer, sessions_service, new_state, session_id=session_id, state_id=new_record.id)
    events = await sessions_service.list_interpretation_events(session_id, status="all")
    decision_events = [event for event in events if event.kind is InterpretationKind.PIPELINE_DECISION]
    assert [(event.llm_draft, event.choice) for event in decision_events] == [
        (old_draft, InterpretationChoice.SUPERSEDED),
        (new_draft, InterpretationChoice.PENDING),
    ]
