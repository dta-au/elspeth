"""Model recovery through /messages, the page's cards, and the run gate."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import pytest
import yaml
from sqlalchemy import select, update
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    PLAIN,
    RENAME,
    VAGUE,
    _client,
    _install_advisor,
    _message,
    _session,
    _stop_asking,
)
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import (
    DECIDED_GATE,
    FILE_POLICY,
    GATE,
    LOWER,
    UPPER,
    Write,
    _only_source_and_output,
    _open_cards,
)
from tests.unit.web.sessions.routes.composer.test_decisions_stay_known_to_the_session import (
    REMOVE,
    _accept_the_card,
    _gate_session,
    _noted,
    _post,
    _waits_for,
    _write,
)
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    MODEL_SITE,
    NODE,
    PROMPT_SITE,
    SHIELD_SITE,
    _card_sites,
    _empty_harness,
    _Harness,
    _pending_cards,
    _TurnHarness,
)
from tests.unit.web.sessions.routes.composer.test_proposal_accept_secret_wiring import _rule
from tests.unit.web.sessions.routes.composer.test_secret_reference_scope_compose_turn import _secret_service
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review
from tests.unit.web.sessions.routes.composer.test_yaml_ingress import _YAML
from tests.unit.web.sessions.test_blob_proposal_accept import _save_composition_state

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationSurfaceOrigin
from elspeth.contracts.composer_messages import SystemMessage
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
from elspeth.web.composer.state import CompositionState
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.routes import create_execution_router
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    current_source_data_contract_demand,
    pending_execution_interpretation_sites,
)
from elspeth.web.sessions.converters import composition_record_from_row, state_from_record
from elspeth.web.sessions.graph_recovery import GraphRecoverySettlement, checkpoint_data
from elspeth.web.sessions.models import composition_graph_parks_table, composition_states_table
from elspeth.web.sessions.protocol import CompositionStateRecord
from elspeth.web.sessions.routes._helpers import _composer_chat_history
from elspeth.web.sessions.routes.composer import state as composer_state_routes
from elspeth.web.sessions.state_envelope import envelope_state_column

execution_fixture = execution_custody.execution_fixture
ADD: Write = ("upsert_node", DECIDED_GATE)
CHANGE_GATE: Write = ("upsert_node", {**DECIDED_GATE, "condition": LOWER})
CHANGE_PROMPT: Write = ("patch_node_options", {"node_id": NODE, "patch": {"prompt_template": "Explain this row: {{ row.text }}"}})
RESTORE_NOTICE = (
    "The parked draft was not restored because its steps or sources differ from the current draft. "
    "To restore it, open Composition history on the page and choose Revert to v"
)


async def _head(harness: _TurnHarness) -> CompositionStateRecord:
    record = await harness.service.get_current_state(harness.session_id)
    assert record is not None
    return record


def _handoff(action: str) -> Write:
    return "handoff_to_user", {"action": action, "message": "Which part should we work on next?"}


async def _park(harness: _Harness) -> tuple[Write, int]:
    before = await _head(harness)
    reply = await _message(harness, _handoff("park"))
    assert reply.status_code == 200, reply.text
    assert (await _head(harness)).id == before.id
    with harness.service._engine.connect() as conn:
        parks = composition_graph_parks_table.c
        park_id = conn.execute(
            select(parks.id).where(parks.session_id == str(harness.session_id), parks.state_id == str(before.id))
        ).scalar_one()
    return ("restore_parked_graph", {"park_id": park_id, "message": "Please check this draft."}), before.version


async def _refused(harness: _Harness, parked: tuple[Write, int]) -> None:
    restore, version = parked
    before = await _head(harness)
    cards = await _open_cards(harness)
    reply = await _message(harness, restore)
    assert reply.status_code == 200, reply.text
    assert await _head(harness) == before
    assert reply.json()["state"]["id"] == str(before.id)
    assert await _open_cards(harness) == cards
    notice = reply.json()["recovery_notice"]["content"]
    assert notice == f"{RESTORE_NOTICE}{version}."
    history = _composer_chat_history(await harness.service.get_messages(harness.session_id, limit=None))
    assert SystemMessage(notice) in history


def _install_execution(harness: _Harness, custody: ExecutionTestCustody, *, prompt: bool = False) -> None:
    app = harness.app
    if prompt:
        name = "OPENROUTER_API_KEY"
        rule = _rule(secret=name, component_type="transform", plugin="llm", option_key="api_key")
        app.state.settings = app.state.settings.model_copy(update={"secret_wiring_allowlist": (rule,)})
        resolver = _secret_service(app, {name: "fixture"})
    else:
        resolver = scoped_secret_service_without_secrets(harness.service._engine)
    registry = custody.registry(custody.loop)
    app.state.execution_lease_release_registry = registry
    app.state.execution_service = custody.bind(
        ExecutionServiceImpl.for_trained_operator(
            loop=custody.loop,
            broadcaster=ProgressBroadcaster(custody.loop),
            settings=app.state.settings,
            session_service=harness.service,
            yaml_generator=yaml_generator,
            telemetry=app.state.sessions_telemetry,
            execution_lease_release_registry=registry,
            blob_service=harness.blob_service,
            secret_service=resolver,
        )
    )
    app.include_router(create_execution_router())


async def _run_waits(harness: _Harness, custody: ExecutionTestCustody, *, source: bool = False, validate: bool = False) -> None:
    _install_execution(harness, custody)
    async with _client(harness) as client:
        if validate:
            validated = await client.post(
                f"/api/sessions/{harness.session_id}/validate", params={"state_id": str((await _head(harness)).id)}
            )
            assert validated.status_code == 200, validated.text
            if source:
                [card] = await _open_cards(harness)
                assert card["affected_node_id"] == "source" and card["kind"] == "source_data_contract"
            else:
                await _waits_for(harness, "g", UPPER)
        answer = await client.post(f"/api/sessions/{harness.session_id}/execute", params={"state_id": str((await _head(harness)).id)})
    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert detail["error_type"] == "interpretation_placeholder_unresolved"
    assert detail["interpretation_sites"] == [
        {
            "component_id": "source" if source else "g",
            "component_type": "source" if source else "transform",
            "kind": "source_data_contract" if source else "pipeline_decision",
            "user_term": "source_data_contract" if source else GATE_CONDITION_AUTHORED_USER_TERM,
        }
    ]


async def _run_accepted(harness: _Harness, custody: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch, *, prompt: bool) -> None:
    _install_execution(harness, custody, prompt=prompt)
    # Stop at submission. Admission, including the separate wiring acknowledgement, is real.
    monkeypatch.setattr(harness.app.state.execution_service, "_run_pipeline", lambda *args, **kwargs: None)
    url = f"/api/sessions/{harness.session_id}/execute"
    params = {"state_id": str((await _head(harness)).id)}
    async with _client(harness) as client:
        answer = await client.post(url, params=params)
        if prompt:
            assert answer.status_code == 428, answer.text
            guard = answer.json()["detail"]["secret_guard"]
            answer = await client.post(url, params=params, json={"secret_ack_token": guard["ack_token"]})
    assert answer.status_code == 202, answer.text
    assert answer.json()["run_id"]


@pytest.mark.asyncio
async def test_gate_added_after_park_still_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    restore = await _park(harness)
    await _write(harness, ADD)
    await _waits_for(harness, "g", UPPER)
    await _refused(harness, restore)
    await _run_waits(harness, execution_fixture)


@pytest.mark.asyncio
async def test_only_user_can_restore_over_a_later_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, decided=False)
    parked = await _head(harness)
    restore = await _park(harness)
    await _accept_the_card(harness, "g")
    await _refused(harness, restore)
    assert not pending_execution_interpretation_sites(state_from_record(await _head(harness)))

    await _post(harness, "/state/revert", {"operation_id": str(uuid4()), "state_id": str(parked.id)})
    assert (await _head(harness)).derived_from_state_id == parked.id
    await _waits_for(harness, "g", UPPER)


@pytest.mark.asyncio
async def test_restore_explains_a_changed_step_without_a_review_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", GATE))
    restore = await _park(harness)
    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))
    assert await _open_cards(harness) == []
    await _refused(harness, restore)


@pytest.mark.asyncio
async def test_restore_cannot_replace_a_later_answer_with_the_parked_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch)
    parked = await _head(harness)
    assert state_from_record(parked).nodes[0].condition == UPPER
    restore = await _park(harness)
    await _write(harness, CHANGE_GATE)
    await _waits_for(harness, "g", LOWER)
    await _accept_the_card(harness, "g")
    answered = state_from_record(await _head(harness))
    assert answered.nodes[0].condition == LOWER
    [later] = answered.nodes[0].options["interpretation_requirements"]
    [earlier] = state_from_record(parked).nodes[0].options["interpretation_requirements"]
    assert earlier["status"] == later["status"] == "resolved"
    assert earlier["event_id"] != later["event_id"]

    await _refused(harness, restore)
    assert state_from_record(await _head(harness)).nodes == answered.nodes


def _requires(state: CompositionState, *fields: str) -> CompositionState:
    return state.with_node(
        replace(state.nodes[0], plugin="passthrough", options={"schema": {"mode": "observed", "required_fields": list(fields)}})
    )


def _file_draft(state: CompositionState) -> CompositionState:
    output = state.outputs[0]
    return _requires(state, "text").with_output(replace(output, options={**output.options, **FILE_POLICY}))


async def _save(harness: _Harness, state: CompositionState) -> None:
    await _save_composition_state(harness.service, harness.session_id, checkpoint_data(state), provenance="tool_call")


async def _ask_for(harness: _Harness, *fields: str) -> None:
    await _save(harness, _requires(state_from_record(await _head(harness)), *fields))
    record = await _head(harness)
    state = state_from_record(record)
    assert current_source_data_contract_demand(state, "source") == fields
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        await surface_pending_interpretation_reviews_for_state(
            state,
            sessions_service=harness.service,
            session_id=str(harness.session_id),
            current_state_id=str(record.id),
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier="test-model",
            model_version="1",
            provider="test",
            composer_skill_hash="0" * 64,
            session_operation_context=context,
        )
    [card] = await _open_cards(harness)
    assert card["user_term"] == "source_data_contract"


@pytest.mark.asyncio
async def test_same_source_site_asks_about_different_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_file_draft)
    parked = state_from_record(await _head(harness))
    assert current_source_data_contract_demand(parked, "source") == ("text",)
    restore = await _park(harness)
    await _ask_for(harness, "size")
    assert pending_execution_interpretation_sites(parked) == pending_execution_interpretation_sites(state_from_record(await _head(harness)))
    await _refused(harness, restore)
    await _run_waits(harness, execution_fixture, source=True)


@pytest.mark.asyncio
async def test_two_fields_then_one_keeps_the_latest_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_file_draft)
    await _ask_for(harness, "size", "text")
    await _accept_the_card(harness, "source")
    await _save(harness, _requires(state_from_record(await _head(harness)), "text"))
    parked = state_from_record(await _head(harness))
    assert current_source_data_contract_demand(parked, "source") == ("text",)
    assert pending_execution_interpretation_sites(parked)
    restore = await _park(harness)
    await _ask_for(harness, "size")
    await _accept_the_card(harness, "source")
    answered = state_from_record(await _head(harness))
    assert answered.sources["source"].options["schema"]["guaranteed_fields"] == ("size", "text")
    [row] = answered.sources["source"].options["interpretation_requirements"]
    assert json.loads(row["accepted_value"])["demanded_fields"] == ["size"]
    assert current_source_data_contract_demand(answered, "source") == ("size",)
    assert not pending_execution_interpretation_sites(answered)
    await _refused(harness, restore)


@pytest.mark.asyncio
async def test_park_before_removal_cannot_clear_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    restore = await _park(harness)
    await _write(harness, ADD)
    await _write(harness, REMOVE)
    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: []}
    await _refused(harness, restore)
    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))
    await _waits_for(harness, "g", LOWER)
    await _run_waits(harness, execution_fixture)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reset_to_turn_start", "reset_to_safe_checkpoint"])
@pytest.mark.parametrize("remove_first", [False, True], ids=["on_step", "already_owed"])
async def test_reset_keeps_the_question_for_the_next_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody, action: str, remove_first: bool
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    calls = [ADD, REMOVE] if remove_first else [ADD]
    answer = await _message(harness, *calls, _handoff(action))
    assert answer.status_code == 200, answer.text
    reset = await _head(harness)
    assert reset.version > len(calls) + 1 and reset.derived_from_state_id is not None
    if action == "reset_to_safe_checkpoint" and not remove_first:
        assert pending_execution_interpretation_sites(state_from_record(reset))
        await _write(harness, REMOVE)
    else:
        assert not reset.nodes
    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: []}
    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))
    await _waits_for(harness, "g", LOWER)
    await _run_waits(harness, execution_fixture)


def _with_file_policy(state: CompositionState) -> CompositionState:
    output = state.outputs[0]
    return state.with_output(replace(output, options={**output.options, **FILE_POLICY}))


async def _approve_prompt(harness: _Harness) -> None:
    [card] = await _open_cards(harness)
    assert card["kind"] == "llm_prompt_template"
    path = f"/interpretations/{card['id']}"
    async with _client(harness) as client:
        snapshot = await client.get(f"/api/sessions/{harness.session_id}{path}/prompt")
    assert snapshot.status_code == 200, snapshot.text
    await _post(harness, f"{path}/resolve", {"choice": "accepted_as_drafted", "reviewed_anchor": snapshot.json()["anchor"]})
    assert await _open_cards(harness) == []


async def _approved_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, prompt: bool) -> _Harness:
    if prompt:
        harness = await _session(tmp_path, monkeypatch, seed=_with_file_policy, rows=b"text\nhello\n")
        await _write(harness, PLAIN)
        await _accept_shield_review(harness, PROMPT_SITE)
        await _approve_prompt(harness)
    else:
        harness = await _session(tmp_path, monkeypatch, seed=lambda state: _only_source_and_output(_with_file_policy(state)))
        await _write(harness, ADD)
        await _accept_the_card(harness, "g")
    return harness


def _model_step(*, checked: bool = False) -> dict[str, Any]:
    return {
        "id": NODE,
        "node_type": "transform",
        "plugin": "llm",
        "input": "checked" if checked else "source_out",
        "on_success": "main",
        "on_error": "discard",
        "options": {
            "provider": "openrouter",
            "model": "openai/gpt-4o",
            "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
            "system_prompt": "Classify rows.",
            "prompt_template": "Classify {{ row.text }}",
            "required_input_fields": ["text"],
            "schema": {"mode": "observed"},
        },
    }


async def _new_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, shield: bool = False, imported: bool = False, check_advice: bool = False
) -> tuple[_Harness, str]:
    harness = await _empty_harness(tmp_path, monkeypatch, "auto_commit", shield=shield)
    harness.app.state.blob_service = harness.blob_service
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        blob = await harness.blob_service.create_blob(
            session_id=harness.session_id,
            filename="rows.csv",
            content=b"text\nhello\n",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=context,
            origin=UserRequest(),
        )
    assert await harness.service.get_current_state(harness.session_id) is None
    await _import_draft(harness, str(blob.id), _model_step() if imported else None, check_advice=check_advice)
    record = await _head(harness)
    ready = harness.with_start(record.id, state_from_record(record))
    _install_advisor(ready, monkeypatch)
    return ready, str(blob.id)


SHORT_ROW = {
    "kind": "pipeline_decision",
    "user_term": "prompt_injection_shield_recommendation",
    "draft": "Writers could steer the model to favour their own text.",
    "display_title": "Prompt injection protection",
}


async def _import_draft(harness: _TurnHarness, blob: str, step: dict[str, Any] | None, *, check_advice: bool) -> None:
    document = yaml.safe_load(_YAML)
    document["sinks"]["main"]["options"] = {**FILE_POLICY, "schema": {"mode": "observed"}}
    if step:
        document["sources"]["source"]["on_success"] = "source_out"
        document["sources"]["source"]["options"]["schema"] = {"mode": "fixed", "fields": ["text: str"]}
        document["transforms"] = [{"name": NODE, **{k: v for k, v in step.items() if k not in ("id", "node_type")}}]
    async with _client(harness) as client:
        url = f"/api/sessions/{harness.session_id}/state/yaml"
        bindings = {
            "source_blob_ids": {"source": blob},
            "sink_path_bindings": {"main": {"path": {"folder": "outputs", "relative_path": "out.csv"}}},
        }
        if check_advice:
            options = document["transforms"][0]["options"]
            options["interpretation_requirements"] = [SHORT_ROW]
            refused = await client.post(url, json={"yaml": yaml.safe_dump(document), **bindings})
            assert refused.status_code == 400, refused.text
            assert refused.json()["detail"] == (
                f"Node '{NODE}' carries a malformed interpretation_requirements entry. "
                "Remove the hand-written interpretation_requirements block and re-import; "
                "the importer stages review requirements itself."
            )
            assert await harness.service.get_current_state(harness.session_id) is None
            del options["interpretation_requirements"]
        response = await client.post(url, json={"yaml": yaml.safe_dump(document), **bindings})
    assert response.status_code == 200, response.text


def _pipeline(blob: str, *nodes: dict[str, Any]) -> Write:
    return "set_pipeline", {
        "source": {
            "plugin": "csv",
            "blob_id": blob,
            "on_success": "source_out" if nodes else "main",
            "options": {"schema": {"mode": "fixed", "fields": ["text: str"]}},
            "on_validation_failure": "discard",
        },
        "nodes": list(nodes),
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "csv",
                "options": {"path": "outputs/result.csv", "schema": {"mode": "observed"}, **FILE_POLICY},
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "Classify", "description": ""},
    }


async def _author(harness: _Harness, *calls: Write) -> None:
    before = await _head(harness)
    response = await _message(harness, *calls)
    assert response.status_code == 200, response.text
    assert (await _head(harness)).version > before.version


async def _model_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> tuple[_Harness, Write]:
    harness, blob = await _new_draft(tmp_path, monkeypatch, shield=case == "remove", imported=case == "import")
    step = _model_step()
    if case == "import":
        return harness, CHANGE_PROMPT
    if case == "add":
        await _author(harness, _pipeline(blob))
        return harness, _pipeline(blob, step)
    if case == "remove":
        guard = {
            "id": "guard",
            "node_type": "transform",
            "plugin": "azure_prompt_shield",
            "input": "source_out",
            "on_success": "checked",
            "on_error": "discard",
            "options": {
                "fields": "all",
                "schema": {"mode": "observed"},
                "endpoint": "https://safety.cognitiveservices.azure.com",
                "api_key": {"secret_ref": "SHIELD_KEY"},
            },
        }
        await _author(harness, _pipeline(blob, guard, _model_step(checked=True)))
        return harness, _pipeline(blob, step)
    await _author(harness, _pipeline(blob, step))
    if case == "accepted":
        await _accept_shield_review(harness, PROMPT_SITE, MODEL_SITE)
    if case == "fork":
        parent = await _head(harness)
        assert (await _message(harness)).status_code == 200
        messages = await harness.service.get_messages(harness.session_id, limit=None)
        [point] = [m for m in messages if m.role == "user" and m.composition_state_id == parent.id]
        result = await _post(
            harness, "/fork", {"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Go on here"}
        )
        harness = replace(harness, session_id=UUID(result["session_id"]))
    return harness, CHANGE_PROMPT


@pytest.mark.asyncio
@pytest.mark.parametrize("reviews_enabled", [True, False], ids=["reviews_on", "reviews_off"])
async def test_fork_shows_open_decisions_in_a_copied_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reviews_enabled: bool
) -> None:
    harness, blob = await _new_draft(tmp_path, monkeypatch)
    await _author(harness, _pipeline(blob, _model_step()))
    parent = await _head(harness)
    if not reviews_enabled:
        await _stop_asking(harness)
    assert (await _message(harness)).status_code == 200
    messages = await harness.service.get_messages(harness.session_id, limit=None)
    [point] = [message for message in messages if message.role == "user" and message.composition_state_id == parent.id]

    forked = await _post(
        harness, "/fork", {"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Go on here"}
    )
    copied = replace(harness, session_id=UUID(forked["session_id"]))
    events = await copied.service.list_interpretation_events(copied.session_id, status="all")
    choices = {event.choice for event in events}
    assert choices == {InterpretationChoice.PENDING}
    assert {event.surface_origin for event in events} == {InterpretationSurfaceOrigin.STATE_REVERT}
    expected = [PROMPT_SITE, MODEL_SITE, SHIELD_SITE]
    assert sorted(_card_sites(await _pending_cards(copied))) == sorted(expected)


@pytest.mark.asyncio
async def test_finished_fork_survives_open_decision_surfacing_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, blob = await _new_draft(tmp_path, monkeypatch)
    await _author(harness, _pipeline(blob, _model_step()))
    parent = await _head(harness)
    assert (await _message(harness)).status_code == 200
    messages = await harness.service.get_messages(harness.session_id, limit=None)
    [point] = [message for message in messages if message.role == "user" and message.composition_state_id == parent.id]

    with monkeypatch.context() as isolated:
        surface = create_autospec(
            composer_state_routes._surface_reverted_interpretation_reviews, side_effect=RuntimeError("surface interrupted")
        )
        isolated.setattr(composer_state_routes, "_surface_reverted_interpretation_reviews", surface)
        forked = await _post(
            harness,
            "/fork",
            {"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Go on here"},
        )
        surface.assert_awaited_once()
    copied = replace(harness, session_id=UUID(forked["session_id"]))
    assert await _pending_cards(copied) == []
    assert (await _message(copied)).status_code == 200
    assert sorted(_card_sites(await _pending_cards(copied))) == sorted([PROMPT_SITE, MODEL_SITE, SHIELD_SITE])


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reset_to_turn_start", "reset_to_safe_checkpoint"])
@pytest.mark.parametrize("case", ["open", "accepted", "add", "remove", "import", "fork"])
async def test_reset_restores_shield_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, action: str) -> None:
    harness, edit = await _model_start(tmp_path, monkeypatch, case)
    start = await _head(harness)
    expected = [] if case == "add" else [PROMPT_SITE, MODEL_SITE]
    if case in ("open", "import", "fork"):
        expected.append(SHIELD_SITE)
    sites = pending_execution_interpretation_sites(state_from_record(start))
    assert sorted((s.component_id, s.user_term, s.kind) for s in sites) == sorted(expected)
    events = await _pending_cards(harness)
    assert sorted(_card_sites(events)) == sorted(expected)
    if action == "reset_to_safe_checkpoint":
        _leave_only_checkpoint_editable(harness, monkeypatch, start)
    response = await _message(harness, edit, _handoff(action))
    assert response.status_code == 200, response.text
    restored = await _head(harness)
    assert restored.derived_from_state_id == start.id, response.text
    assert restored.version >= start.version + 2
    table = composition_states_table
    with harness.service._engine.connect() as conn:
        changed = composition_record_from_row(
            conn.execute(select(table).where(table.c.session_id == str(harness.session_id), table.c.version == start.version + 1)).one()
        )
    assert changed.nodes != start.nodes
    [model] = changed.nodes
    assert model["id"] == NODE
    if edit == CHANGE_PROMPT:
        assert model["options"]["prompt_template"] == CHANGE_PROMPT[1]["patch"]["prompt_template"]
    if case == "remove":
        assert [n["plugin"] for n in start.nodes] == ["azure_prompt_shield", "llm"]
    if case == "accepted":
        [accepted] = [r for r in start.nodes[0]["options"]["interpretation_requirements"] if r["user_term"] == SHIELD_SITE[1]]
        assert accepted["status"] == "resolved" and accepted["event_id"]
    elif case in ("remove", "add"):
        [opened] = [r for r in model["options"]["interpretation_requirements"] if r["user_term"] == SHIELD_SITE[1]]
        assert opened["status"] == "pending"
    assert (restored.sources, restored.nodes, restored.edges, restored.outputs) == (start.sources, start.nodes, start.edges, start.outputs)
    assert pending_execution_interpretation_sites(state_from_record(restored)) == sites
    assert sorted(_card_sites(await _pending_cards(harness))) == sorted(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["yaml/missing-files", "e2e-seed"])
async def test_short_review_refused_before_protection_validation(tmp_path: Path, route: str) -> None:
    from tests.unit.web._sync_asgi_client import SyncASGITestClient
    from tests.unit.web.sessions.test_e2e_state_seed_route import _make_app

    from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml

    app, service = _make_app(tmp_path, e2e_state_seed_enabled=True)
    session = await service.create_session("alice", "Review", "local")
    document = yaml.safe_load(_YAML)
    document["sources"]["source"]["on_success"] = "source_out"
    step = _model_step()
    step["options"]["interpretation_requirements"] = [SHORT_ROW]
    document["transforms"] = [{"name": NODE, **{k: v for k, v in step.items() if k not in ("id", "node_type")}}]
    text = yaml.safe_dump(document)
    body = {"yaml": text} if route == "yaml/missing-files" else {"state": composition_state_from_runtime_yaml(text).to_dict()}
    response = SyncASGITestClient(app).post(f"/api/sessions/{session.id}/state/{route}", json=body)
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == (
        f"Node '{NODE}' carries a malformed interpretation_requirements entry. "
        "Remove the hand-written interpretation_requirements block and re-import; "
        "the importer stages review requirements itself."
    )
    assert await service.get_current_state(session.id) is None
    assert await service.list_interpretation_events(session.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["set_pipeline", "patch_node_options", "yaml"])
async def test_short_shield_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    harness, blob = await _new_draft(tmp_path, monkeypatch, imported=route == "yaml", check_advice=route == "yaml")
    step = _model_step()
    if route == "set_pipeline":
        step["options"]["interpretation_requirements"] = [SHORT_ROW]
        await _author(harness, _pipeline(blob, step))
    elif route == "patch_node_options":
        await _author(
            harness,
            _pipeline(blob, step),
            (
                "patch_node_options",
                {
                    "node_id": NODE,
                    "patch": {
                        "interpretation_requirements": [SHORT_ROW],
                        "prompt_template": "Rate {{ row.text }}",
                    },
                },
            ),
        )
    [node] = (await _head(harness)).nodes
    if route == "patch_node_options":
        assert node["options"]["prompt_template"] == "Rate {{ row.text }}"
    [row] = [r for r in node["options"]["interpretation_requirements"] if r["kind"] == "pipeline_decision"]
    assert (row["id"], row["status"], row["event_id"]) == (f"{SHIELD_SITE[1]}:{NODE}", "pending", None)
    cards = await _pending_cards(harness)
    assert sorted(_card_sites(cards)) == sorted([PROMPT_SITE, MODEL_SITE, SHIELD_SITE])
    [shield] = [card for card in cards if card.user_term == SHIELD_SITE[1]]
    assert shield.llm_draft == row["draft"]


def _leave_only_checkpoint_editable(harness: _Harness, monkeypatch: pytest.MonkeyPatch, checkpoint: CompositionStateRecord) -> None:
    """Introduce dangling edges after turn admission, before the real checkpoint selection."""
    prepare = harness.service.prepare_graph_recovery

    async def with_unfinished_edges(*args: Any, **kwargs: Any) -> GraphRecoverySettlement:
        table = composition_states_table
        edge = {"id": "unfinished", "from_node": "source", "to_node": "missing", "edge_type": "route_true", "label": None}
        with harness.service._engine.begin() as conn:
            changed = conn.execute(
                update(table)
                .where(table.c.session_id == str(harness.session_id), table.c.version > checkpoint.version)
                .values(edges=envelope_state_column([edge]))
                .returning(table)
            ).all()
            # Until the turn settles, its writes are invisible to the public head reader.
            assert changed
            for row in changed:
                assert qualify_editable_checkpoint(state_from_record(composition_record_from_row(row))).reason_codes == (
                    "edge_unknown_node",
                )
        settlement: GraphRecoverySettlement = await prepare(*args, **kwargs)
        return settlement

    monkeypatch.setattr(harness.service, "prepare_graph_recovery", with_unfinished_edges)


async def _reset_notice(harness: _Harness, *calls: Write) -> None:
    reply = await _message(harness, *calls)
    assert reply.status_code == 200, reply.text
    assert reply.json()["state"]["id"] == str((await _head(harness)).id)
    notice = reply.json()["recovery_notice"]["content"]
    assert notice == (
        "Resetting would remove or replace a decision, so the current draft keeps the changes from this message. "
        "You can restore an earlier version from Composition history on the page."
    )
    assert SystemMessage(notice) in _composer_chat_history(await harness.service.get_messages(harness.session_id, limit=None))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    ["duplicate", "status", "kind", "event_id", "accepted_artifact_hash", "unreadable_nodes", "safe_reset_nodes", "unreadable_note"],
)
async def test_turn_reset_restores_the_older_draft_with_any_note_from_the_unreadable_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """Reading the published draft loses the turn's note on either reset and hides an unreadable note."""
    if damage in ("unreadable_nodes", "unreadable_note"):
        harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
        calls = [ADD, REMOVE]
    elif damage == "safe_reset_nodes":
        harness = await _gate_session(tmp_path, monkeypatch)
        calls = [REMOVE]
    else:
        harness = await _gate_session(tmp_path, monkeypatch)
        calls = [RENAME]
    before = await _head(harness)
    assert await _noted(harness) == {}
    prepare = harness.service.prepare_graph_recovery

    async def damage_after_write(*args: Any, **kwargs: Any) -> GraphRecoverySettlement:
        # Damage the unfinished turn's checkpoint. The published draft is
        # still the reset target until the turn settles.
        assert (await _head(harness)).id == before.id
        table = composition_states_table
        with harness.service._engine.connect() as conn:
            working_id = conn.execute(
                select(table.c.id)
                .where(
                    table.c.session_id == str(harness.session_id),
                    table.c.creator_operation_id == kwargs["session_operation_context"].fence.operation_id,
                )
                .order_by(table.c.version.desc())
                .limit(1)
            ).scalar_one()
        head = await harness.service.get_state(UUID(working_id), visible_session_id=harness.session_id)
        assert head.version > before.version
        if damage in ("unreadable_nodes", "safe_reset_nodes", "unreadable_note"):
            assert deep_thaw(head.metadata_)["owed_decisions"] == {GATE_CONDITION_AUTHORED_USER_TERM: []}
            nodes: list[dict[str, Any]] = [{}]
        else:
            nodes = deep_thaw(head.nodes)
            rows = nodes[0]["options"]["interpretation_requirements"]
            [row] = rows
            assert row["status"] == "resolved" and row["event_id"] and row["accepted_artifact_hash"]
            if damage == "duplicate":
                rows.append({**row, "id": "other"})
            else:
                row[damage] = "unknown" if damage in ("status", "kind") else None
        with harness.service._engine.begin() as conn:
            change = update(table).where(table.c.id == str(head.id)).values(nodes=envelope_state_column(nodes))
            if damage == "unreadable_note":
                metadata = {**deep_thaw(head.metadata_), "owed_decisions": {GATE_CONDITION_AUTHORED_USER_TERM: ["b", "a"]}}
                change = change.values(metadata_=envelope_state_column(metadata))
            changed = conn.execute(change)
            assert changed.rowcount == 1
        settlement: GraphRecoverySettlement = await prepare(*args, **kwargs)
        assert settlement.expected_state_id == head.id
        return settlement

    monkeypatch.setattr(harness.service, "prepare_graph_recovery", damage_after_write)
    action = "reset_to_safe_checkpoint" if damage == "safe_reset_nodes" else "reset_to_turn_start"
    reply = await _message(harness, *calls, _handoff(action))
    assert reply.status_code == 200, reply.text
    restored = await _head(harness)
    assert restored.derived_from_state_id == before.id
    assert restored.version > before.version + len(calls)
    assert reply.json()["state"]["id"] == str(restored.id)
    assert (restored.nodes, restored.sources, restored.edges, restored.outputs) == (
        before.nodes,
        before.sources,
        before.edges,
        before.outputs,
    )
    warning = "The decision note on the draft you left could not be read. Only the restored draft's own note was kept."
    assert (warning in reply.json()["recovery_notice"]["content"]) == (damage == "unreadable_note")
    if damage in ("unreadable_nodes", "safe_reset_nodes", "unreadable_note"):
        # A metadata-only reset cannot certify that it preserved all the answers.
        assert "We could not check which of your answers the reset left behind." in reply.json()["recovery_notice"]["content"]
    if damage == "safe_reset_nodes":
        assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: ["g"]}
    elif damage == "unreadable_nodes":
        assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: []}
    else:
        assert restored.metadata_ == before.metadata_


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [False, True], ids=["gate", "prompt"])
@pytest.mark.parametrize("action", ["reset_to_turn_start", "reset_to_safe_checkpoint"])
async def test_reset_restores_the_approved_step_and_its_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody, prompt: bool, action: str
) -> None:
    harness = await _approved_draft(tmp_path, monkeypatch, prompt=prompt)
    approved = await _head(harness)
    change = CHANGE_PROMPT if prompt else CHANGE_GATE
    if action == "reset_to_safe_checkpoint":
        await _write(harness, change)
        [card] = await _open_cards(harness)
        assert card["kind"] == ("llm_prompt_template" if prompt else "pipeline_decision")
        _leave_only_checkpoint_editable(harness, monkeypatch, approved)
        reply = await _message(harness, _handoff(action))
    else:
        reply = await _message(harness, change, _handoff(action))
    assert reply.status_code == 200, reply.text
    restored = await _head(harness)
    assert restored.version >= approved.version + 2
    if action == "reset_to_turn_start":
        [edited] = await harness.service.get_state_versions(harness.session_id, offset=approved.version, limit=1)
        [site] = pending_execution_interpretation_sites(state_from_record(edited))
        assert site.kind.value == ("llm_prompt_template" if prompt else "pipeline_decision")
    assert restored.derived_from_state_id == approved.id
    assert (restored.nodes, restored.sources, restored.edges, restored.outputs) == (
        approved.nodes,
        approved.sources,
        approved.edges,
        approved.outputs,
    )
    assert await _open_cards(harness) == []
    await _run_accepted(harness, execution_fixture, monkeypatch, prompt=prompt)


@pytest.mark.asyncio
async def test_reset_removes_only_the_source_demand_of_the_discarded_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=lambda state: _only_source_and_output(_with_file_policy(state)))
    before = await _head(harness)
    step: Write = (
        "upsert_node",
        {
            "id": "fields",
            "node_type": "transform",
            "plugin": "passthrough",
            "input": "source_out",
            "on_success": "main",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed", "required_fields": ["text"]}},
        },
    )
    answer = await _message(harness, step, _handoff("reset_to_turn_start"))
    assert answer.status_code == 200, answer.text
    reset = await _head(harness)
    assert reset.version == before.version + 2 and reset.derived_from_state_id == before.id
    [added] = await harness.service.get_state_versions(harness.session_id, offset=before.version, limit=1)
    [site] = pending_execution_interpretation_sites(state_from_record(added))
    assert (site.component_id, site.kind.value) == ("source", "source_data_contract")
    assert not reset.nodes and reset.sources == before.sources
    assert await _open_cards(harness) == []
    await _write(harness, step)
    assert current_source_data_contract_demand(state_from_record(await _head(harness)), "source") == ("text",)
    await _run_waits(harness, execution_fixture, source=True, validate=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reset_to_turn_start", "reset_to_safe_checkpoint"])
async def test_reset_cannot_settle_a_new_question_on_a_gate_that_still_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody, action: str
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", GATE))
    before = await _head(harness)
    if action == "reset_to_safe_checkpoint":
        await _write(harness, CHANGE_GATE)
        changed = await _head(harness)
        _leave_only_checkpoint_editable(harness, monkeypatch, before)
        await _reset_notice(harness, _handoff(action))
        assert (await _head(harness)).id == changed.id
        await _waits_for(harness, "g", LOWER)
    else:
        await _reset_notice(harness, CHANGE_GATE, _handoff(action))
        assert (await _head(harness)).version == before.version + 1
    head = await _head(harness)
    assert state_from_record(head).nodes[0].condition == LOWER
    await _run_waits(harness, execution_fixture)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["gate", "prompt", "amended_term"])
async def test_safe_reset_preserves_the_later_user_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    harness = await _approved_draft(tmp_path, monkeypatch, prompt=kind != "gate")
    approved = await _head(harness)
    if kind == "gate":
        await _write(harness, CHANGE_GATE)
        await _accept_the_card(harness, "g")
    elif kind == "prompt":
        await _write(harness, CHANGE_PROMPT)
        await _approve_prompt(harness)
    else:
        await _write(harness, VAGUE)
        [term] = [card for card in await _open_cards(harness) if card["kind"] == "vague_term"]
        await _post(harness, f"/interpretations/{term['id']}/resolve", {"choice": "amended", "amended_value": "clear and short"})
    latest = await _head(harness)
    assert latest.nodes != approved.nodes
    cards = await _open_cards(harness)
    _leave_only_checkpoint_editable(harness, monkeypatch, approved)
    await _reset_notice(harness, _handoff("reset_to_safe_checkpoint"))
    retained = await _head(harness)
    assert (retained.id, retained.nodes) == (latest.id, latest.nodes)
    assert await _open_cards(harness) == cards


@pytest.mark.asyncio
async def test_safe_reset_preserves_the_later_source_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_file_draft)
    await _ask_for(harness, "size", "text")
    await _accept_the_card(harness, "source")
    approved = await _head(harness)
    await _ask_for(harness, "size")
    await _accept_the_card(harness, "source")
    latest = await _head(harness)
    assert latest.sources != approved.sources
    _leave_only_checkpoint_editable(harness, monkeypatch, approved)
    await _reset_notice(harness, _handoff("reset_to_safe_checkpoint"))
    retained = await _head(harness)
    assert (retained.id, retained.sources) == (latest.id, latest.sources)


@pytest.mark.asyncio
async def test_safe_reset_can_remove_an_answered_gate_and_keep_the_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    before = await _head(harness)
    await _write(harness, ADD)
    await _accept_the_card(harness, "g")
    _leave_only_checkpoint_editable(harness, monkeypatch, before)
    reply = await _message(harness, _handoff("reset_to_safe_checkpoint"))
    assert reply.status_code == 200, reply.text
    restored = await _head(harness)
    assert restored.derived_from_state_id == before.id and not restored.nodes
    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: []}


@pytest.mark.asyncio
async def test_safe_reset_can_undo_an_automatic_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _approved_draft(tmp_path, monkeypatch, prompt=False)
    approved = await _head(harness)
    await _stop_asking(harness)
    await _write(harness, CHANGE_GATE)
    changed = state_from_record(await _head(harness))
    assert changed.nodes[0].condition == LOWER
    assert not pending_execution_interpretation_sites(changed)
    _leave_only_checkpoint_editable(harness, monkeypatch, approved)
    reply = await _message(harness, _handoff("reset_to_safe_checkpoint"))
    assert reply.status_code == 200, reply.text
    restored = await _head(harness)
    assert restored.derived_from_state_id == approved.id and restored.nodes == approved.nodes


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["description", "output"])
async def test_equal_decisions_restore_the_parked_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, decided=False)
    parked = await _head(harness)
    restore, _ = await _park(harness)
    state = state_from_record(parked)
    if change == "description":
        changed = state.with_source(replace(state.sources["source"], description="CSV exports")).with_node(
            replace(state.nodes[0], description="Check scores")
        )
    else:
        output = state.outputs[0]
        changed = state.with_output(replace(output, options={**output.options, "path": str(tmp_path / "other.csv")}))
    await _save(harness, changed)
    current = await _head(harness)
    assert (current.sources, current.nodes, current.outputs) != (parked.sources, parked.nodes, parked.outputs)
    answer = await _message(harness, restore)
    assert answer.status_code == 200, answer.text
    restored = await _head(harness)
    assert restored.derived_from_state_id == parked.id
    assert (restored.sources, restored.nodes, restored.outputs) == (parked.sources, parked.nodes, parked.outputs)
    await _waits_for(harness, "g", UPPER)


@pytest.mark.asyncio
async def test_restore_refusal_returns_the_gate_written_during_this_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    restore, version = await _park(harness)
    answer = await _message(harness, ADD, restore)
    assert answer.status_code == 200, answer.text
    head = await _head(harness)
    assert answer.json()["state"]["id"] == str(head.id)
    assert answer.json()["recovery_notice"]["content"] == f"{RESTORE_NOTICE}{version}."
    await _run_waits(harness, execution_fixture, validate=True)
