"""One action restores each stored version at most once, however many cards are open, and refuses one it cannot restore."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import null, select, update
from sqlalchemy.pool import StaticPool

import elspeth.web.sessions.pending_interpretation as pending_interpretation
from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationEventRecord, InterpretationKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState, NodeSpec, PipelineMetadata
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    model_choice_artifact_hash,
    prompt_review_draft_from_options,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import composition_states_table, interpretation_events_table
from elspeth.web.sessions.pending_interpretation import StoredDraft
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord, InterpretationPlaceholderConsumedError
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers.prompt_review import reviewed_anchor_for
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness
from tests.unit.web.sessions.test_interpretation_events_service import _compose_operation, _insert_session, _save_composition_state

MODEL = "anthropic/claude-haiku-4.5"
RESTORE_REFUSED = "Saved composition state cannot be restored"


@pytest.fixture
def service() -> SessionServiceImpl:
    engine = create_session_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    initialize_session_schema(engine)
    return FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))


@pytest.fixture
def restored(monkeypatch: pytest.MonkeyPatch) -> Counter[UUID]:
    """How often the judging of reviews restored each stored version."""
    counted: Counter[UUID] = Counter()
    restore = pending_interpretation.state_from_committed_record

    def count(record: CompositionStateRecord) -> CompositionState:
        counted[record.id] += 1
        return restore(record)

    monkeypatch.setattr(pending_interpretation, "state_from_committed_record", count)
    return counted


def _row(node_id: str, kind: InterpretationKind, draft: str, **answer: str) -> dict[str, Any]:
    empty = {"event_id": None, "accepted_value": None, "accepted_artifact_hash": None, "resolved_prompt_template_hash": None}
    status = "resolved" if answer else "pending"
    return {"id": f"{kind.value}:{node_id}", "kind": kind.value, "user_term": _term(node_id, kind), "status": status, "draft": draft} | (
        empty | answer
    )


def _term(node_id: str, kind: InterpretationKind = InterpretationKind.LLM_PROMPT_TEMPLATE) -> str:
    return f"{kind.value}:{node_id}"


def _step(index: int, *, text: str = "Rate {{ row.text }}.", accepted_model: bool = True) -> NodeSpec:
    """An LLM step with an open prompt review, beside an accepted model unless told otherwise."""
    node_id = f"step_{index:02d}"
    options: dict[str, Any] = {"provider": "openrouter", "model": MODEL, "prompt_template": f"Step {index}. {text}"}
    draft = prompt_review_draft_from_options(options)
    assert draft is not None
    rows = [_row(node_id, InterpretationKind.LLM_PROMPT_TEMPLATE, draft)]
    if accepted_model:
        accepted = {"event_id": f"m{index}", "accepted_value": MODEL, "resolved_prompt_template_hash": model_choice_artifact_hash(MODEL)}
        rows.append(_row(node_id, InterpretationKind.LLM_MODEL_CHOICE, MODEL, **accepted))
    return NodeSpec(
        id=node_id,
        node_type="transform",
        plugin="llm",
        input=f"c{index:02d}",
        on_success=f"c{index + 1:02d}",
        on_error="discard",
        options={**options, INTERPRETATION_REQUIREMENTS_KEY: rows},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _data(steps: list[NodeSpec], *, name: str = "Line", damaged: bool = False) -> CompositionStateData:
    draft = CompositionState(
        source=None, nodes=tuple(steps), edges=(), outputs=(), metadata=PipelineMetadata(name=name, description=""), version=1
    ).to_dict()
    return CompositionStateData(
        sources=draft["sources"],
        nodes=draft["nodes"],
        edges=draft["edges"],
        outputs=draft["outputs"],
        metadata_=None if damaged else draft["metadata"],
        is_valid=False,
    )


async def _save(service: SessionServiceImpl, session_id: UUID, data: CompositionStateData) -> CompositionStateRecord:
    return await _save_composition_state(service, session_id, data, provenance="session_seed")


async def _open(service: SessionServiceImpl, session_id: UUID, state: CompositionStateRecord, node_id: str) -> InterpretationEventRecord:
    node = next(node for node in state.nodes or () if node["id"] == node_id)
    draft = prompt_review_draft_from_options(deep_thaw(node["options"]))
    assert draft is not None
    async with _compose_operation(service, session_id) as context:
        created = await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id=node_id,
            tool_call_id=f"ask-{node_id}",
            user_term=_term(node_id),
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft=draft,
            model_identifier="test-model",
            model_version="1",
            provider="test-provider",
            composer_skill_hash="a" * 64,
            session_operation_context=context,
        )
    return created.event


async def _accept(service: SessionServiceImpl, session_id: UUID, card: InterpretationEventRecord, anchor: str) -> CompositionStateRecord:
    _event, state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=card.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        reviewed_anchor=anchor,
    )
    return state


async def _with_open_cards(
    service: SessionServiceImpl, steps: list[NodeSpec]
) -> tuple[UUID, CompositionStateRecord, list[InterpretationEventRecord]]:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    state = await _save(service, session_id, _data(steps))
    return session_id, state, [await _open(service, session_id, state, step.id) for step in steps]


def _damage(service: SessionServiceImpl, state: CompositionStateRecord) -> None:
    """A stored version without its metadata cannot be restored."""
    with service._engine.begin() as conn:
        conn.execute(update(composition_states_table).where(composition_states_table.c.id == str(state.id)).values(metadata_=null()))


def _stored(service: SessionServiceImpl, session_id: UUID) -> tuple[list[str], list[tuple[str, str]]]:
    """The saved versions and the state of every card."""
    versions, events = composition_states_table.c, interpretation_events_table.c
    with service._engine.connect() as conn:
        return (
            list(conn.execute(select(versions.id).where(versions.session_id == str(session_id)).order_by(versions.version)).scalars()),
            [tuple(row) for row in conn.execute(select(events.id, events.choice).where(events.session_id == str(session_id)))],
        )


@pytest.mark.parametrize("cards", [2, 12])
@pytest.mark.asyncio
async def test_saving_a_draft_restores_it_once_for_all_open_cards(service: SessionServiceImpl, restored: Counter[UUID], cards: int) -> None:
    steps = [_step(index) for index in range(cards)]
    session_id, _state, _cards = await _with_open_cards(service, steps)
    restored.clear()

    saved = await _save(service, session_id, _data(steps, name="Renamed"))

    assert restored == {saved.id: 1}
    assert {choice for _id, choice in _stored(service, session_id)[1]} == {"pending"}


@pytest.mark.parametrize("cards", [2, 12])
@pytest.mark.asyncio
async def test_accepting_a_card_restores_each_version_once(service: SessionServiceImpl, restored: Counter[UUID], cards: int) -> None:
    steps = [_step(index) for index in range(cards)]
    session_id, opened_on, events = await _with_open_cards(service, steps)
    head = await _save(service, session_id, _data(steps, name="Renamed"))
    anchor = await reviewed_anchor_for(service, session_id, events[0].id)
    restored.clear()

    accepted = await _accept(service, session_id, events[0], anchor)

    # The version of the card, the head, and the version this answer saves:
    # the last one is judged by its own draft, not by the head's.
    assert restored == {opened_on.id: 1, head.id: 1, accepted.id: 1}


@pytest.mark.parametrize("cards", [2, 12])
@pytest.mark.asyncio
async def test_opening_a_card_restores_each_version_once(service: SessionServiceImpl, restored: Counter[UUID], cards: int) -> None:
    steps = [_step(index) for index in range(cards)]
    session_id, opened_on, _events = await _with_open_cards(service, steps)
    changed = [_step(0, text="Judge {{ row.text }}."), *steps[1:]]
    head = await _save(service, session_id, _data(changed))
    restored.clear()

    card = await _open(service, session_id, head, "step_00")

    assert "Judge" in card.llm_draft
    assert restored == {opened_on.id: 1, head.id: 1}


@pytest.mark.asyncio
async def test_a_card_of_another_prompt_is_judged_by_the_version_it_was_opened_on(service: SessionServiceImpl) -> None:
    session_id, _state, [card] = await _with_open_cards(service, [_step(0)])
    anchor = await reviewed_anchor_for(service, session_id, card.id)
    await _save(service, session_id, _data([_step(0, text="Judge {{ row.text }}.")]))

    with pytest.raises(InterpretationPlaceholderConsumedError, match="no longer matches"):
        await _accept(service, session_id, card, anchor)


@pytest.mark.asyncio
async def test_saving_a_draft_that_cannot_be_restored_is_refused(service: SessionServiceImpl) -> None:
    session_id, _state, _cards = await _with_open_cards(service, [_step(0)])
    before = _stored(service, session_id)

    with pytest.raises(AuditIntegrityError, match=RESTORE_REFUSED):
        await _save(service, session_id, _data([_step(0)], damaged=True))

    assert _stored(service, session_id) == before


@pytest.mark.parametrize("accepted_model", [True, False], ids=["beside-an-accepted-review", "only-open-reviews"])
@pytest.mark.asyncio
async def test_accepting_on_a_draft_that_cannot_be_restored_is_refused(service: SessionServiceImpl, accepted_model: bool) -> None:
    session_id, state, [card] = await _with_open_cards(service, [_step(0, accepted_model=accepted_model)])
    anchor = await reviewed_anchor_for(service, session_id, card.id)
    _damage(service, state)
    before = _stored(service, session_id)

    with pytest.raises(AuditIntegrityError, match=RESTORE_REFUSED):
        await _accept(service, session_id, card, anchor)

    assert _stored(service, session_id) == before


@pytest.mark.asyncio
async def test_opening_a_card_on_a_draft_that_cannot_be_restored_is_refused(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    state = await _save(service, session_id, _data([_step(0)]))
    _damage(service, state)
    before = _stored(service, session_id)

    with pytest.raises(AuditIntegrityError, match=RESTORE_REFUSED):
        await _open(service, session_id, state, "step_00")

    assert _stored(service, session_id) == before


@pytest.mark.asyncio
async def test_a_stored_draft_belongs_to_one_record(service: SessionServiceImpl, restored: Counter[UUID]) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    first = await _save(service, session_id, _data([_step(0)], name="First"))
    second = await _save(service, session_id, _data([_step(0)], name="Second"))
    read_again = await service.get_state(first.id)
    restored.clear()

    stored = StoredDraft(first)
    assert stored.of(read_again) is stored
    assert stored.restored_draft() is stored.restored_draft()
    assert restored == {first.id: 1}

    other = stored.of(second)
    assert (stored.record, stored.restored_draft().metadata.name) == (first, "First")
    assert (other.record, other.restored_draft().metadata.name) == (second, "Second")
    # The same id with other content is another record.
    assert stored.of(replace(first, metadata_=second.metadata_)) is not stored
    with pytest.raises(TypeError, match="exact CompositionStateRecord"):
        StoredDraft(cast(Any, {"id": first.id}))
    with pytest.raises(AttributeError):
        cast(Any, stored).record = second
