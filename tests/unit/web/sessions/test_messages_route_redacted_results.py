"""Stored display copies of tool results are redacted; every reader must accept the forms the redaction writes."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.core.canonical import canonical_json
from elspeth.web.composer import hint_projection
from elspeth.web.composer.availability import ComposerAvailability
from elspeth.web.composer.hint_projection import CorruptDiscoveryResultError
from elspeth.web.composer.redaction import redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT
from elspeth.web.composer.tools._registry import _AUGMENTS_ON_FAILURE_TOOL_NAMES
from elspeth.web.dependencies import create_catalog_service
from tests.helpers.composer_operations import SettledComposerOperation, message_body, settle_composer_operation
from tests.integration.web.conftest import _build_audit_readiness_app, _lifespan_test_client, _seed_session_with_state_async
from tests.unit.web.composer._helpers import _make_settings
from tests.unit.web.composer.test_compose_loop_llm_audit import _make_llm_response as _make_raw_llm_response
from tests.unit.web.composer.test_failure_schema_augmentation import _empty_state, execute_tool
from tests.unit.web.composer.test_planner_authoring_aids import _profile_view

from .test_messages_route_tool_outcomes import _get, _seed_compose_turn_with_outcomes

_OBSERVED = {"schema": {"mode": "observed"}}


def _node(plugin: str, options: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "id": "n1",
        "node_type": "transform",
        "plugin": plugin,
        "input": "rows",
        "on_success": "out",
        "on_error": "discard",
        "options": options,
        **changes,
    }


def _pipeline(nodes: list[dict[str, Any]], result: str) -> dict[str, Any]:
    return {
        "source": {"plugin": "null", "on_success": "rows", "options": {}, "on_validation_failure": "discard"},
        "nodes": nodes,
        "edges": [],
        "outputs": [
            {
                "sink_name": result,
                "plugin": "json",
                "options": {"path": "outputs/result.json", "mode": "write", **_OBSERVED},
                "on_write_failure": "discard",
            }
        ],
    }


def _run(tool: str, arguments: dict[str, Any], state: CompositionState) -> Any:
    return execute_tool(tool, arguments, state, create_catalog_service())


def _redacted(tool: str, result: dict[str, Any]) -> dict[str, Any]:
    """The display copy exactly as the compose loop stores it."""
    projected = redact_tool_call_response(tool, json.loads(canonical_json(result)), telemetry=NoopRedactionTelemetry())
    stored = json.loads(canonical_json(projected))
    assert type(stored) is dict
    return stored


def _draft_with_many_findings() -> CompositionState:
    """Seventy mappers that each read a field the step before does not guarantee."""
    state = _empty_state()
    source = {"plugin": "null", "on_success": "c0", "options": {}, "on_validation_failure": "discard"}
    state = _run("set_source", source, state).updated_state
    for index in range(1, 71):
        step = _node("field_mapper", {**_OBSERVED, "mapping": {"a": "b"}}, id=f"n{index}", input=f"c{index - 1}", on_success=f"c{index}")
        result = _run("upsert_node", step, state)
        assert result.success, result.validation.errors[0].message
        state = result.updated_state
    return state


def _llm_without_schema(tmp_path: Path) -> tuple[str, Any]:
    return "upsert_node", _run("upsert_node", _node("llm", {}), _empty_state())


def _mapper_with_unknown_option(tmp_path: Path) -> tuple[str, Any]:
    return "upsert_node", _run("upsert_node", _node("field_mapper", {"nonsense": 1, **_OBSERVED}), _empty_state())


def _llm_without_profile(tmp_path: Path) -> tuple[str, Any]:
    """A deployment with operator profiles refuses an LLM step that selects none."""
    view, snapshot = _profile_view(tmp_path)
    step = _node("llm", {**_OBSERVED, "prompt_template": "Describe {{ row.a }}"})
    return "upsert_node", execute_tool("upsert_node", step, _empty_state(), view, plugin_snapshot=snapshot)


def _unknown_plugin(tmp_path: Path) -> tuple[str, Any]:
    return "upsert_node", _run("upsert_node", _node("no_such_plugin", {}), _empty_state())


def _output_without_schema(tmp_path: Path) -> tuple[str, Any]:
    output = {"sink_name": "out", "plugin": "json", "options": {}, "on_write_failure": "discard"}
    return "set_output", _run("set_output", output, _empty_state())


def _pipeline_with_llm_without_schema(tmp_path: Path) -> tuple[str, Any]:
    return "set_pipeline", _run("set_pipeline", _pipeline([_node("llm", {})], "out"), _empty_state())


def _unknown_node(tmp_path: Path) -> tuple[str, Any]:
    return "patch_node_options", _run("patch_node_options", {"node_id": "missing", "patch": {}}, _empty_state())


def _accepted_node(tmp_path: Path) -> tuple[str, Any]:
    return "upsert_node", _run("upsert_node", _node("passthrough", _OBSERVED), _empty_state())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "attachment"),
    [
        (_llm_without_schema, "<redacted-response-projection-limit>"),
        (_llm_without_profile, "card"),
        (_mapper_with_unknown_option, "card"),
        (_output_without_schema, "card"),
        (_pipeline_with_llm_without_schema, "<redacted-response-projection-limit>"),
        (_unknown_plugin, None),
        (_unknown_node, None),
        (_accepted_node, None),
    ],
)
async def test_tool_rows_are_listed_after_a_plugin_option_refusal(
    test_client: TestClient, tmp_path: Path, call: Callable[[Path], tuple[str, Any]], attachment: str | None
) -> None:
    tool, result = call(tmp_path)
    selected = result.to_dict()
    stored = _redacted(tool, selected)
    if attachment == "card":
        (card,) = stored["plugin_schemas"].values()
        assert "_redacted_response_field_1" in card
    else:
        assert stored.get("plugin_schemas") == attachment
    seeded = _seed_compose_turn_with_outcomes(
        test_client,
        stored_contents={"call_read": stored},
        read_tool_name=tool,
        with_visible_companions=True,
        read_selected=(canonical_json(selected), ToolResultVariant.COMPLETED),
    )
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages?include_tool_rows=true")
    assert response.status_code == 200, response.text
    (row,) = (row for row in response.json() if row["role"] == "tool" and row["tool_call_id"] == "call_read")
    assert json.loads(row["content"]) == stored
    if attachment is not None:
        # The retained selected result still shows its hints as plain text.
        (companion,) = row["tool_calls"]
        shown = json.loads(json.loads(companion["payload_json"])["selected_result"])["plugin_schemas"]
        assert all(type(hint) is str for card in shown.values() for hint in card["composer_hints"])


@pytest.mark.asyncio
async def test_tool_rows_are_listed_for_a_draft_with_many_findings(test_client: TestClient) -> None:
    state = _draft_with_many_findings()
    repeat = state.nodes[-1]
    same_step = _node("field_mapper", {**_OBSERVED, "mapping": {"a": "b"}}, id=repeat.id, input=repeat.input, on_success="c70")
    upsert = _redacted("upsert_node", _run("upsert_node", same_step, state).to_dict())
    lookup = _redacted("list_sources", {**_run("list_sources", {}, state).to_dict(), "data": {}})
    assert upsert["validation"] == lookup["validation"] == "<redacted-response-projection-limit>"
    seeded = _seed_compose_turn_with_outcomes(
        test_client,
        stored_contents={"call_mutate": upsert, "call_read": lookup},
        read_tool_name="list_sources",
        with_visible_companions=True,
    )
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages?include_tool_rows=true")
    assert response.status_code == 200, response.text
    contents = {row["tool_call_id"]: json.loads(row["content"]) for row in response.json() if row["role"] == "tool"}
    assert contents["call_mutate"] == upsert
    assert contents["call_read"] == lookup


@pytest.mark.asyncio
async def test_tool_rows_are_listed_for_a_result_with_many_affected_nodes(test_client: TestClient) -> None:
    result = _run("upsert_node", _node("passthrough", _OBSERVED), _empty_state()).to_dict()
    stored = _redacted("upsert_node", {**result, "affected_nodes": [f"n{index}" for index in range(65)]})
    assert stored["affected_nodes"] == "<redacted-response-projection-limit>"
    seeded = _seed_compose_turn_with_outcomes(test_client, stored_contents={"call_mutate": stored}, with_visible_companions=True)
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages?include_tool_rows=true")
    assert response.status_code == 200, response.text
    (row,) = (row for row in response.json() if row["role"] == "tool" and row["tool_call_id"] == "call_mutate")
    assert json.loads(row["content"]) == stored


def _refusal(attachments: Any) -> dict[str, Any]:
    result: dict[str, Any] = _run("patch_node_options", {"node_id": "missing", "patch": {}}, _empty_state()).to_dict()
    return {**result, "plugin_schemas": attachments}


def _catalogue_cards() -> dict[str, dict[str, Any]]:
    catalog = create_catalog_service()
    cards: dict[str, dict[str, Any]] = {}
    for summary in (*catalog.list_sources(), *catalog.list_transforms(), *catalog.list_sinks()):
        card = PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(catalog.get_schema(summary.plugin_type, summary.name)).to_wire()
        assert type(card) is dict
        cards[f"{summary.plugin_type}/{summary.name}"] = card
    return cards


def _list(tool: str, result: object) -> str:
    return hint_projection._project_listed_content(canonical_json(result), tool, ToolResultVariant.COMPLETED)


def test_every_catalogue_card_stays_listable_in_the_form_each_tool_stores() -> None:
    cards = _catalogue_cards()
    results = [_refusal({name: card}) for name, card in cards.items()]
    results.append(_refusal({name: cards[name] for name in ("source/csv", "transform/field_mapper", "sink/json")}))
    forms = set()
    assert _AUGMENTS_ON_FAILURE_TOOL_NAMES
    for tool in sorted(_AUGMENTS_ON_FAILURE_TOOL_NAMES):
        for result in results:
            stored = _redacted(tool, result)
            assert _list(tool, stored) == canonical_json(stored)
            attached = stored["plugin_schemas"]
            forms.add(attached if type(attached) is str else "cards")
    assert forms == {"cards", "<redacted-response-mapping>", "<redacted-response-projection-limit>"}


def _drop_field(card: dict[str, Any]) -> None:
    del card["_redacted_response_field_10"]


def _skip_number(card: dict[str, Any]) -> None:
    card["_redacted_response_field_11"] = card.pop("_redacted_response_field_4")


def _show_text(card: dict[str, Any]) -> None:
    card["description"] = "Read a file."


def _show_number(card: dict[str, Any]) -> None:
    card["description"] = 7


def _show_nested_name(card: dict[str, Any]) -> None:
    card["_redacted_response_field_3"] = {"mode": "<redacted-response-text>"}


def _show_text_in_list(card: dict[str, Any]) -> None:
    card["_redacted_response_field_3"] = ["Read a file."]


@pytest.mark.parametrize("damage", [_drop_field, _skip_number, _show_text, _show_number, _show_nested_name, _show_text_in_list])
def test_a_card_that_the_redaction_did_not_write_is_refused(damage: Callable[[dict[str, Any]], None]) -> None:
    stored = _redacted("upsert_node", _refusal({"source/csv": _catalogue_cards()["source/csv"]}))
    assert _list("upsert_node", stored) == canonical_json(stored)
    (card,) = stored["plugin_schemas"].values()
    damage(card)
    with pytest.raises(CorruptDiscoveryResultError, match="outside its owned wire contract"):
        _list("upsert_node", stored)


def test_damaged_and_mixed_attachments_are_refused() -> None:
    real = _catalogue_cards()["source/csv"]
    stored = _redacted("upsert_node", _refusal({"source/csv": real}))
    (redacted_card,) = stored["plugin_schemas"].values()
    without_hints = {name: value for name, value in real.items() if name != "composer_hints"}
    for attachments in (
        {"source/csv": without_hints},
        {"_redacted_response_field_1": real, "_redacted_response_field_2": redacted_card},
        {"source/csv": redacted_card},
        {"_redacted_response_field_2": redacted_card},
        {"error": redacted_card},
        "<redacted-response-text>",
        "<redacted-response-sequence>",
        [redacted_card],
    ):
        with pytest.raises(CorruptDiscoveryResultError):
            _list("upsert_node", {**stored, "plugin_schemas": attachments})
    with pytest.raises(CorruptDiscoveryResultError, match="invalid failure schema attachments"):
        _list("upsert_node", {**stored, "success": True})


@pytest.mark.parametrize(
    "change",
    [
        {"validation": "<redacted-response-text>"},
        {"validation": None},
        {"affected_nodes": "<redacted-response-mapping>"},
        {"affected_nodes": "<redacted-response-text>"},
        {"affected_nodes": [1]},
    ],
)
def test_an_envelope_that_the_redaction_did_not_write_is_refused(change: dict[str, Any]) -> None:
    stored = _redacted("list_sources", {**_refusal(None), "success": True, "data": {}})
    withheld = "<redacted-response-projection-limit>"
    for written in ({}, {"validation": withheld}, {"validation": "<redacted-response-mapping>"}, {"affected_nodes": withheld}):
        _list("list_sources", {**stored, **written})
    with pytest.raises(CorruptDiscoveryResultError, match="invalid completed discovery envelope"):
        _list("list_sources", {**stored, **change})


_CLEAN_REVIEW = json.dumps(
    {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "", "note": None, "publication_verdict": "ADMIT"}
)


@pytest.mark.parametrize("failed_before", [False, True], ids=["first-message", "after-a-failed-message"])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("upsert_node", _node("field_mapper", {"nonsense": 1, **_OBSERVED})),
        ("set_pipeline", {"pipeline": _pipeline([_node("llm", {})], "out")}),
    ],
    ids=["mapper", "pipeline-with-llm"],
)
def test_a_fork_of_a_conversation_with_a_refused_call_finishes_its_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], failed_before: bool
) -> None:
    """The fork holds only the stored copies of its parent's tool results, and the Advisor's review must read them.

    A fork whose message failed on a reader without these forms is not lost:
    the same stored history serves its next messages.
    """
    app = _build_audit_readiness_app(tmp_path, authed_user_id="alice")
    model = "anthropic/claude-opus-4-7"
    settings = _make_settings(data_dir=tmp_path, composer_model=model)
    replies = [_make_raw_llm_response(tool_calls=[{"id": "call_refused", "name": tool, "arguments": arguments}])]
    reviews: list[str] = []

    async def provider(**kwargs: Any) -> Any:
        if kwargs["model"] == settings.composer_advisor_model:
            reviews.append(kwargs["messages"][1]["content"])
            return _make_raw_llm_response(content=_CLEAN_REVIEW)
        return replies.pop(0) if replies else _make_raw_llm_response(content="Which step should we edit next?")

    monkeypatch.setattr("litellm.acompletion", provider)
    with _lifespan_test_client(app) as client:
        composer = ComposerServiceImpl.for_trained_operator(
            catalog=app.state.catalog_service,
            settings=settings,
            sessions_service=app.state.session_service,
            session_engine=app.state.session_engine,
        )
        monkeypatch.setattr(composer, "_availability", ComposerAvailability(True, model, "anthropic"))
        app.state.composer_service = composer

        def send(session_id: UUID, content: str) -> SettledComposerOperation:
            state = client.get(f"/api/sessions/{session_id}/state")
            assert state.status_code == 200, state.text
            body = message_body(content, state_id=UUID(state.json()["id"]))
            accepted = client.post(f"/api/sessions/{session_id}/messages", json=body)
            assert accepted.status_code == 202, accepted.text
            terminal = client.run_in_one_loop(partial(settle_composer_operation, session_id=session_id, operation_id=body["operation_id"]))
            # The terminal row can be visible before the worker releases its lease.
            deadline = time.monotonic() + 10
            while app.state.composer_async_worker._jobs:
                assert time.monotonic() < deadline, "the composer worker still owns the operation"
                time.sleep(0.005)
            return SettledComposerOperation(accepted, terminal)

        parent = asyncio.run(_seed_session_with_state_async(app, user_id="alice"))
        for content in ("Add a step.", "Explain the pipeline."):
            settled = send(parent, content)
            assert settled.final.json()["status"] == "completed", settled.final.text
        assert not replies
        listing = client.get(f"/api/sessions/{parent}/messages?include_tool_rows=true")
        (question,) = (row for row in client.get(f"/api/sessions/{parent}/messages").json() if row["content"] == "Explain the pipeline.")
        forked = client.post(
            f"/api/sessions/{parent}/fork",
            json={"operation_id": str(uuid4()), "from_message_id": question["id"], "new_message_content": "Take another way."},
        )
        assert forked.status_code == 201, forked.text
        child = UUID(forked.json()["session_id"])
        reviewed = len(reviews)
        if failed_before:
            with monkeypatch.context() as earlier:
                earlier.setattr(hint_projection, "_are_redacted_schema_cards", lambda _attachments: False)
                earlier.setattr(hint_projection, "is_withheld_response_mapping", lambda value: value == "<redacted-response-mapping>")
                settled = send(child, "Explain the pipeline again.")
            assert settled.final.json()["status"] == "failed", settled.final.text
            status, error = settled.error()
            assert (status, error["error_type"]) == (500, "audit_integrity_error")
            assert len(reviews) == reviewed
        history = asyncio.run(app.state.session_service.get_messages(child, limit=None))
        for content in ("Explain the pipeline once more.", "Which step is missing?"):
            settled = send(child, content)
            assert settled.final.json()["status"] == "completed", settled.final.text
        assert len(reviews) == reviewed + 2
        assert asyncio.run(app.state.session_service.get_messages(child, limit=None))[: len(history)] == history
        assert listing.status_code == 200, listing.text
        (row,) = (row for row in listing.json() if row["role"] == "tool" and row["tool_call_id"] == "call_refused")
        stored = json.loads(row["content"])
        assert stored["success"] is False
        assert stored["plugin_schemas"]
