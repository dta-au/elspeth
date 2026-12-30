"""A review opt-out never stands in for a person reading a prompt file.

Opting out is a session preference that lets inline interpretations
auto-resolve. A file-backed prompt has no inline text the planner authored
for the user to have seen, so its card stays pending and must be approved
before a run admits it; other kinds keep following the opt-out.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import Response
from sqlalchemy import Engine, select

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationKind,
    InterpretationSource,
    InterpretationSurfaceOrigin,
)
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.implicit_decisions import build_implicit_decisions_report
from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import (
    _composition_canonical_interpretation_requirement_error,
    _options_with_default_model_choice_review,
    _options_with_default_prompt_template_review,
)
from elspeth.web.coordination.contracts import SessionOperationContext
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_TEMPLATE_PARTS_KEY,
    InterpretationReviewPending,
    materialize_state_for_execution,
    prompt_review_draft_from_options,
)
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import (
    composition_states_table,
    interpretation_events_table,
    prompt_file_approvals_table,
    prompt_review_snapshots_table,
    sessions_table,
)
from elspeth.web.sessions.prompt_file_approval import _blob_record, _read_custody_bytes
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord
from elspeth.web.sessions.schemas import InterpretationEventResponse, ListInterpretationEventsResponse
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.blobs.test_prompt_editor import _admit
from tests.unit.web.blobs.test_routes import _create_session, _make_app, _upload_blob
from tests.unit.web.composer import test_blob_inline_tools as blob_tools

_RENDERED = "Rate pending interpretation this is."


def _prompt_session(
    tmp_path: Path, *, vague_term: bool, opt_out: bool = True, inline: bool = False, mixed: bool = False, prefix: str = ""
) -> tuple[SyncASGITestClient, SessionServiceImpl, BlobServiceImpl, str, CompositionStateRecord, str]:
    app, service, blob_service = _make_app(tmp_path)
    client = SyncASGITestClient(app)
    session_id = _create_session(client)
    if opt_out:
        opted = client.post(f"/api/sessions/{session_id}/interpretations/opt_out")
        assert opted.status_code == 200, opted.text
    blob = _upload_blob(client, session_id, b"Classify each row.", "prompt.txt", "text/plain")
    engine = blob_service._engine

    def read_blob(context: SessionOperationContext, blob_id: UUID) -> tuple[BlobRecord, bytes]:
        with engine.connect() as conn:
            record = _blob_record(conn, UUID(context.fence.session_id), blob_id)
        return record, _read_custody_bytes(record)

    service._inline_blob_read = read_blob
    state = blob_tools._inline_ref_state().to_dict()
    node = state["nodes"][0]
    node["id"] = "first"
    options = dict(node["options"])
    marker = {"blob_ref": blob["id"], "mode": "inline_content", "sha256": blob["content_hash"]}
    if vague_term:
        if not inline:
            options["system_prompt"] = marker
        options["prompt_template"] = prefix + _RENDERED
        options[PROMPT_TEMPLATE_PARTS_KEY] = [
            {"kind": "text", "text": prefix + "Rate "},
            {"kind": "interpretation_ref", "requirement_id": "cool"},
            {"kind": "text", "text": " this is."},
        ]
        options[INTERPRETATION_REQUIREMENTS_KEY] = [
            {
                "id": "cool",
                "kind": "vague_term",
                "display_title": "Temperature",
                "user_term": "cool",
                "status": "pending",
                "draft": "A draft of cool",
                "event_id": None,
                "accepted_value": None,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": None,
            }
        ]
        if mixed:
            options["queries"] = {"first": {}, "second": {}}
            options["prompt_template"] += " Compare pending interpretation and pending interpretation."
            options[PROMPT_TEMPLATE_PARTS_KEY].extend(
                [
                    {"kind": "text", "text": " Compare "},
                    {"kind": "interpretation_ref", "requirement_id": "cool"},
                    {"kind": "text", "text": " and "},
                    {"kind": "interpretation_ref", "requirement_id": "warm"},
                    {"kind": "text", "text": "."},
                ]
            )
            options[INTERPRETATION_REQUIREMENTS_KEY].append(
                {
                    **options[INTERPRETATION_REQUIREMENTS_KEY][0],
                    "id": "warm",
                    "user_term": "warm",
                    "draft": "A draft of warm",
                    "display_title": "Warmth",
                }
            )
    else:
        del options["system_prompt"]
        options["prompt_template"] = marker
    options = _options_with_default_model_choice_review(node_id="first", plugin="llm", options=options)
    node["options"] = _options_with_default_prompt_template_review(node_id="first", plugin="llm", options=options)
    with fenced_operation_context(engine, session_id) as operation:
        saved = asyncio.run(
            service.save_composition_state(
                UUID(session_id),
                CompositionStateData(
                    sources=state["sources"],
                    nodes=state["nodes"],
                    edges=state["edges"],
                    outputs=state["outputs"],
                    metadata_=state["metadata"],
                    composer_meta={"implicit_decisions": build_implicit_decisions_report(CompositionState.from_dict(state))},
                    is_valid=True,
                ),
                provenance="tool_call",
                session_operation_context=operation,
            )
        )
    return client, service, blob_service, session_id, saved, blob["id"]


def _create(service: Any, engine: Any, session_id: str, state_id: UUID, *, kind: InterpretationKind, user_term: str, draft: str) -> Any:
    with fenced_operation_context(engine, session_id) as operation:
        return asyncio.run(
            service.create_pending_interpretation_event(
                session_id=UUID(session_id),
                composition_state_id=state_id,
                affected_node_id="first",
                tool_call_id=f"opt-out-{user_term}",
                user_term=user_term,
                kind=kind,
                llm_draft=draft,
                model_identifier="test-model",
                model_version="1",
                provider="test-provider",
                composer_skill_hash="a" * 64,
                session_operation_context=operation,
            )
        ).event


def _current(service: Any, session_id: str) -> Any:
    record = asyncio.run(service.get_current_state(UUID(session_id)))
    assert record is not None
    return record


def _settle_model_choice(service: Any, engine: Any, session_id: str) -> None:
    """The model-choice card follows the opt-out: it auto-resolves."""
    record = _current(service, session_id)
    node = next(n for n in record.nodes if n["id"] == "first")
    event = _create(
        service,
        engine,
        session_id,
        record.id,
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:first",
        draft=node["options"]["model"],
    )
    assert event.choice is InterpretationChoice.OPTED_OUT


def _file_card(service: Any, engine: Any, session_id: str) -> Any:
    record = _current(service, session_id)
    node = next(n for n in record.nodes if n["id"] == "first")
    draft = prompt_review_draft_from_options(node["options"])
    assert draft is not None
    return _create(
        service,
        engine,
        session_id,
        record.id,
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        user_term="llm_prompt_template:first",
        draft=draft,
    )


def _approve_and_admit(client: Any, service: Any, blob_service: Any, session_id: str, event_id: UUID) -> dict[str, Any]:
    shown = client.get(f"/api/sessions/{session_id}/interpretations/{event_id}/prompt")
    assert shown.status_code == 200, shown.text
    review = shown.json()
    resolved = client.post(
        f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
        json={"choice": "accepted_as_drafted", "reviewed_anchor": review["anchor"]},
    )
    assert resolved.status_code == 200, resolved.text
    assert [snapshot.node_id for snapshot in _admit(service, blob_service, session_id)] == (["first"] if review["bindings"] else [])
    surface: dict[str, Any] = review["authored_surface"]
    return surface


def test_opted_out_session_still_gets_an_approvable_file_prompt_card(tmp_path: Path) -> None:
    client, service, blob_service, session_id, _saved, _blob_id = _prompt_session(tmp_path, vague_term=False)
    engine = blob_service._engine
    _settle_model_choice(service, engine, session_id)

    card = _file_card(service, engine, session_id)

    assert card.choice is InterpretationChoice.PENDING
    assert card.interpretation_source is InterpretationSource.USER_APPROVED
    _approve_and_admit(client, service, blob_service, session_id, card.id)


def test_vague_term_follows_the_opt_out_while_the_file_card_stays_pending(tmp_path: Path) -> None:
    client, service, blob_service, session_id, saved, blob_id = _prompt_session(tmp_path, vague_term=True)
    engine = blob_service._engine

    vague = _create(service, engine, session_id, saved.id, kind=InterpretationKind.VAGUE_TERM, user_term="cool", draft="A draft of cool")

    assert vague.choice is InterpretationChoice.OPTED_OUT
    assert vague.interpretation_source is InterpretationSource.AUTO_INTERPRETED_OPT_OUT
    requirements = next(n for n in _current(service, session_id).nodes if n["id"] == "first")["options"][INTERPRETATION_REQUIREMENTS_KEY]
    assert next(r for r in requirements if r["id"] == "cool")["status"] == "resolved"
    _settle_model_choice(service, engine, session_id)
    card = _file_card(service, engine, session_id)
    assert card.choice is InterpretationChoice.PENDING
    surface = _approve_and_admit(client, service, blob_service, session_id, card.id)
    assert surface[PROMPT_TEMPLATE_PARTS_KEY][1] == {"kind": "interpretation_ref", "requirement_id": "cool"}
    assert surface[INTERPRETATION_REQUIREMENTS_KEY] == [{"id": "cool", "user_term": "cool", "event_id": str(vague.id)}]
    assert vague.accepted_value == "A draft of cool"
    assert surface["prompt_template"] == f"Rate {vague.accepted_value} this is."
    assert state_from_record(_current(service, session_id)).nodes[0].options["system_prompt"]["blob_ref"] == blob_id


def _surface(service: SessionServiceImpl, engine: Engine, session_id: str) -> None:
    record = _current(service, session_id)
    with fenced_operation_context(engine, session_id) as operation:
        asyncio.run(
            surface_pending_interpretation_reviews_for_state(
                state_from_record(record),
                sessions_service=service,
                session_id=session_id,
                current_state_id=str(record.id),
                surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
                model_identifier="test-model",
                model_version="1",
                provider="test-provider",
                composer_skill_hash="a" * 64,
                session_operation_context=operation,
            )
        )


def _pending(client: SyncASGITestClient, session_id: str) -> list[InterpretationEventResponse]:
    response = client.get(f"/api/sessions/{session_id}/interpretations?status=pending")
    assert response.status_code == 200, response.text
    return ListInterpretationEventsResponse.model_validate_json(response.content).events


def _answer(client: SyncASGITestClient, event: InterpretationEventResponse, *, amend: bool = False) -> None:
    answer = {"choice": "amended", "amended_value": "Below ten degrees"} if amend else {"choice": "accepted_as_drafted"}
    response = client.post(f"/api/sessions/{event.session_id}/interpretations/{event.id}/resolve", json=answer)
    assert response.status_code == 200, response.text


def _post_fork(client: SyncASGITestClient, service: SessionServiceImpl, engine: Engine, parent: str) -> Response:
    record = _current(service, parent)
    with fenced_operation_context(engine, parent) as operation:
        message = asyncio.run(
            service.add_message(
                UUID(parent),
                "user",
                "Rate each row",
                composition_state_id=record.id,
                writer_principal="route_user_message",
                session_operation_context=operation,
            )
        )
    return client.post(
        f"/api/sessions/{parent}/fork",
        json={"operation_id": str(uuid4()), "from_message_id": str(message.id), "new_message_content": "Rate again"},
    )


def _fork(client: SyncASGITestClient, service: SessionServiceImpl, engine: Engine, parent: str) -> str:
    response = _post_fork(client, service, engine, parent)
    assert response.status_code == 201, response.text
    child: str = response.json()["session_id"]
    return child


def _parent_reviews(engine: Engine, parent: str) -> tuple[object, ...]:
    with engine.connect() as conn:
        return (
            conn.execute(select(sessions_table.c.interpretation_review_disabled).where(sessions_table.c.id == parent)).scalar_one(),
            *(
                conn.execute(select(table).where(table.c.session_id == parent).order_by(*table.primary_key)).all()
                for table in (
                    composition_states_table,
                    interpretation_events_table,
                    prompt_review_snapshots_table,
                    prompt_file_approvals_table,
                )
            ),
        )


def test_session_fork_copies_an_existing_long_prompt(tmp_path: Path) -> None:
    """Applying import limits to a copy would prevent the user opening this fork."""
    client, service, blobs, parent, _, _ = _prompt_session(tmp_path, vague_term=True, inline=True, opt_out=False, prefix="word " * 101)
    child = _fork(client, service, blobs._engine, parent)
    assert state_from_record(_current(service, child)).nodes[0].options["prompt_template"] == "word " * 101 + _RENDERED


@pytest.mark.parametrize("case", ["opt_out", "accepted", "amended", "mixed"])
@pytest.mark.parametrize("inline", [False, True])
def test_forked_session_reviews_its_prompt_and_terms(tmp_path: Path, case: str, inline: bool) -> None:
    client, service, blobs, parent, initial, blob_id = _prompt_session(
        tmp_path, vague_term=True, opt_out=case == "opt_out", mixed=case == "mixed", inline=inline
    )
    engine = blobs._engine
    _surface(service, engine, parent)
    for event in _pending(client, parent):
        if case == "opt_out":
            assert event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
        if event.kind is InterpretationKind.LLM_MODEL_CHOICE or event.user_term == "cool":
            _answer(client, event, amend=case == "amended" and event.user_term == "cool")
    _surface(service, engine, parent)
    if case == "amended":
        (card,) = _pending(client, parent)
        _approve_and_admit(client, service, blobs, parent, card.id)
    previous = state_from_record(_current(service, parent))
    old = {row["id"]: row for row in previous.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY]}
    assert old["cool"]["accepted_value"] == ("Below ten degrees" if case == "amended" else "A draft of cool")
    if case == "mixed":
        assert old["warm"]["status"] == "pending"
    before = _parent_reviews(engine, parent)

    child = _fork(client, service, engine, parent)
    record = _current(service, child)
    state = state_from_record(record)
    options = state.nodes[0].options
    rows = {row["id"]: row for row in options[INTERPRETATION_REQUIREMENTS_KEY]}
    initial_options = state_from_record(initial).nodes[0].options
    terms = {row["id"]: row for row in initial_options[INTERPRETATION_REQUIREMENTS_KEY] if row["kind"] == "vague_term"}
    assert {key: rows[key] for key in terms} == terms
    assert rows.keys() == old.keys()
    assert rows["model_choice_review:first"] == old["model_choice_review:first"]
    prompt = rows["prompt_template_review:first"]
    assert prompt["status"] == "pending" and prompt["event_id"] is None
    if inline:
        assert options["system_prompt"] == initial_options["system_prompt"]
    else:
        assert options["system_prompt"]["blob_ref"] != blob_id
    assert options[PROMPT_TEMPLATE_PARTS_KEY] == initial_options[PROMPT_TEMPLATE_PARTS_KEY]
    assert options["prompt_template"] == initial_options["prompt_template"]
    assert "approved_prompt_artifact_hash" not in options
    assert prompt["draft"] == prompt_review_draft_from_options(options)
    assert _composition_canonical_interpretation_requirement_error(state, tool_name="fork") is None
    assert composition_content_hash(state) != composition_content_hash(previous)
    assert record.composer_meta is not None
    assert record.composer_meta["validation_lane"] == "authoring_only"
    assert deep_thaw(record.composer_meta["implicit_decisions"]) == build_implicit_decisions_report(state)
    opened = {event.id for event in _pending(client, child)}
    assert opened

    # The copy already shows every open decision. Another look adds none.
    _surface(service, engine, child)
    assert {event.id for event in _pending(client, child)} == opened
    events = [event for event in _pending(client, child) if event.kind is InterpretationKind.VAGUE_TERM]
    child_record = asyncio.run(service.get_session(UUID(child)))
    assert asyncio.run(service.fork_term_answers(replace(child_record, user_id="another-owner"))) == {}
    assert asyncio.run(service.fork_term_answers(replace(child_record, forked_from_session_id=None, forked_from_message_id=None))) == {}
    assert len(events) == len(terms)
    assert {event.user_term for event in events} == terms.keys()
    for event in events:
        assert event.session_id == UUID(child) and event.user_term is not None
        assert event.llm_draft == terms[event.user_term]["draft"]
        # Replacing the draft loses attribution. Omitting the prior answer loses the user's amendment.
        expected_answer = old[event.user_term]["accepted_value"] if case != "opt_out" else None
        assert event.earlier_answer == expected_answer
        _answer(client, event, amend=case == "amended")
    _surface(service, engine, child)
    (card,) = _pending(client, child)
    assert card.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
    surface = _approve_and_admit(client, service, blobs, child, card.id)
    assert surface[PROMPT_TEMPLATE_PARTS_KEY] == deep_thaw(options[PROMPT_TEMPLATE_PARTS_KEY])
    event_ids = {event.user_term: str(event.id) for event in events}
    assert surface[INTERPRETATION_REQUIREMENTS_KEY] == [{"id": term, "user_term": term, "event_id": event_ids[term]} for term in terms]
    expected = "Rate Below ten degrees this is." if case == "amended" else "Rate A draft of cool this is."
    if case == "mixed":
        expected += " Compare A draft of cool and A draft of warm."
    assert surface["prompt_template"] == expected
    assert _parent_reviews(engine, parent) == before


def test_forked_session_waits_for_its_term_after_prompt_approval(tmp_path: Path) -> None:
    client, service, blobs, parent, _, _ = _prompt_session(tmp_path, vague_term=True)
    _surface(service, blobs._engine, parent)
    child = _fork(client, service, blobs._engine, parent)
    _surface(service, blobs._engine, child)
    (card,) = [event for event in _pending(client, child) if event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    url = f"/api/sessions/{child}/interpretations/{card.id}"
    snapshot = client.get(f"{url}/prompt")
    assert snapshot.status_code == 200
    response = client.post(f"{url}/resolve", json={"choice": "accepted_as_drafted", "reviewed_anchor": snapshot.json()["anchor"]})
    assert response.status_code == 200, response.text
    admission = materialize_state_for_execution(state_from_record(_current(service, child)))
    assert isinstance(admission, InterpretationReviewPending)
    assert [(site.kind, site.user_term) for site in admission.sites] == [(InterpretationKind.VAGUE_TERM, "cool")]


def test_forked_session_keeps_pending_inline_terms(tmp_path: Path) -> None:
    client, service, blobs, parent, _, _ = _prompt_session(tmp_path, vague_term=True, inline=True, opt_out=False)
    _surface(service, blobs._engine, parent)
    original = state_from_record(_current(service, parent)).nodes[0].options
    assert all(row["status"] == "pending" for row in original[INTERPRETATION_REQUIREMENTS_KEY])
    child = _fork(client, service, blobs._engine, parent)
    assert state_from_record(_current(service, child)).nodes[0].options == original


@pytest.mark.parametrize("template", ["file", "text"])
def test_fork_requires_a_structured_prompt_for_term_reviews(tmp_path: Path, template: str) -> None:
    client, service, blobs, parent, _, _ = _prompt_session(tmp_path, vague_term=True)
    engine = blobs._engine
    _surface(service, engine, parent)
    record = _current(service, parent)
    nodes = deep_thaw(record.nodes)
    options = nodes[0]["options"]
    assert options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "resolved"
    if template == "file":
        options["prompt_template"] = options["system_prompt"]
    else:
        del options[PROMPT_TEMPLATE_PARTS_KEY]
    with fenced_operation_context(engine, parent) as operation:
        asyncio.run(
            service.save_composition_state(
                UUID(parent),
                CompositionStateData(
                    sources=record.sources, nodes=nodes, edges=record.edges, outputs=record.outputs, metadata_=record.metadata_
                ),
                provenance="tool_call",
                session_operation_context=operation,
            )
        )
    before = _parent_reviews(engine, parent)
    response = _post_fork(client, service, engine, parent)
    assert response.status_code == 500
    assert response.json()["detail"]["failure_code"] == "integrity_error"
    assert _parent_reviews(engine, parent) == before
