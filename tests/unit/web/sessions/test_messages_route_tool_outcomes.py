"""GET /messages stamps server-derived tool-call outcomes (elspeth-f5e6723133).

The conversation view's assistant rows carry OpenAI-shaped tool_calls
envelopes. In auto_commit mode executed mutations have no proposal rows, so
the SPA had nothing to distinguish an applied mutation from a lookup and
labelled everything "Looked up". The route now projects the Tier-1
role="tool" rows (per-call ``composition_state_id`` from the primary writer)
into ``outcome`` / ``applied_state_version`` stamps on the matching
envelopes — server-authenticated, never name-derived.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import litellm
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, insert, select

from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.redaction import GetBlobContentValidationModel
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation, StoredToolInvocationEnvelope
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.models import (
    chat_messages_table,
    composer_async_operations_table,
    composition_states_table,
    sessions_table,
)
from elspeth.web.sessions.routes._helpers import _message_response, _tool_call_outcomes_by_call_id
from elspeth.web.sessions.routes.messages import _project_listing
from tests.helpers.composer_operations import SettledComposerOperation, settle_composer_operation
from tests.helpers.session_fences import fenced_operation_context, make_compose_context
from tests.helpers.tool_calls import begin_dispatch
from tests.integration.web.conftest import _build_audit_readiness_app, _lifespan_test_client, _seed_session_with_state_async
from tests.unit.web.conftest import _make_session
from tests.unit.web.sessions.test_routes import _install_stored_review_handlers, _make_composer_mock


async def _get(test_client: TestClient, url: str) -> Response:
    async with AsyncClient(
        transport=ASGITransport(app=test_client.app),
        base_url="http://test",
        cookies=test_client.cookies,
    ) as client:
        response = await client.get(url)
        test_client.cookies.update(response.cookies)
        return response


def _validation(*, valid: bool = True) -> GetBlobContentValidationModel:
    return GetBlobContentValidationModel(
        is_valid=valid, errors=[], warnings=[], suggestions=[], semantic_contracts=[], graph_repair_suggestions=[]
    )


def _seed_compose_turn_with_outcomes(
    test_client: TestClient,
    *,
    stored_contents: dict[str, dict[str, Any]] | None = None,
    read_envelope: StoredToolInvocationEnvelope | None = None,
    damage_visible_hash: bool = False,
    read_tool_name: str = "list_transforms",
    read_selected: tuple[str, ToolResultVariant] | None = None,
) -> dict[str, Any]:
    """One assistant round-trip: an applied mutation, a lookup, a rejection.

    ``stored_contents`` replaces the stored text of the named tool rows
    (``chat_messages.content`` is append-only, so it is chosen at insert).
    """
    contents: dict[str, dict[str, Any]] = {
        "call_mutate": {"success": True, "validation": _validation().model_dump(), "affected_nodes": [], "version": 2},
        "call_read": {
            "success": True,
            "validation": _validation().model_dump(),
            "affected_nodes": [],
            "version": 2,
            "data": {"transforms": []},
        },
        "call_reject": {
            "success": False,
            "validation": {
                **_validation(valid=False).model_dump(),
                "errors": [
                    {"component": "node", "severity": "high", "error_code": "plugin_options_invalid", "message": "<redacted-response-text>"}
                ],
            },
            "affected_nodes": [],
            "version": 2,
        },
        **(stored_contents or {}),
    }
    session_id = str(uuid4())
    assistant_id = str(uuid4())
    state_id = str(uuid4())
    now = datetime.now(UTC)
    tools = {"call_mutate": "upsert_node", "call_read": read_tool_name, "call_reject": "upsert_node"}
    envelopes: dict[str, list[StoredToolInvocationEnvelope | dict[str, Any]]] = {}
    context = make_compose_context(session_id)
    for call_id, tool_name in tools.items():
        if call_id == "call_read" and read_envelope is not None:
            envelopes[call_id] = [read_envelope]
            continue
        selected_result, selected_variant = (
            read_selected
            if call_id == "call_read" and read_selected is not None
            else (json.dumps(contents[call_id] | {"version": 999}), ToolResultVariant.COMPLETED)
        )
        event = VisibleToolEvent.capture(
            context=context,
            request_id=None,
            tool_call_id=call_id,
            tool_name=tool_name,
            received_arguments="{}",
            effective_arguments="{}",
            # The selected version cannot establish that the tool applied a change.
            selected_result=selected_result,
            result_variant=selected_variant,
            display_arguments="{}",
            display_result=json.dumps(contents[call_id]),
            display_result_variant=ToolResultVariant.COMPLETED,
        ).with_parent(assistant_id)
        envelopes[call_id] = [event.to_envelope()]
        if call_id == "call_read" and damage_visible_hash:
            envelopes[call_id] = [dict(event.to_envelope()) | {"payload_hash": "0" * 64}]
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=session_id, user_id="alice")
        conn.execute(
            insert(composition_states_table).values(
                id=state_id,
                session_id=session_id,
                version=2,
                is_valid=False,
                provenance="tool_call",
                created_at=now,
            )
        )
        conn.execute(
            insert(chat_messages_table),
            [
                {
                    "id": str(uuid4()),
                    "session_id": session_id,
                    "role": "user",
                    "content": "Build it",
                    "raw_content": None,
                    "tool_calls": None,
                    "tool_call_id": None,
                    "sequence_no": 1,
                    "writer_principal": "route_user_message",
                    "created_at": now,
                    "composition_state_id": None,
                    "parent_assistant_id": None,
                },
                {
                    "id": assistant_id,
                    "session_id": session_id,
                    "role": "assistant",
                    "content": "Applying the pipeline",
                    "raw_content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": tool_name, "arguments": "{}"},
                            "strict_sent": None,
                            "wire_conformant": None,
                        }
                        for call_id, tool_name in tools.items()
                    ],
                    "tool_call_id": None,
                    "sequence_no": 2,
                    "writer_principal": "compose_loop",
                    "created_at": now,
                    "composition_state_id": None,
                    "parent_assistant_id": None,
                },
                {
                    "id": str(uuid4()),
                    "session_id": session_id,
                    "role": "tool",
                    "content": json.dumps(contents["call_mutate"]),
                    "raw_content": None,
                    "tool_calls": envelopes["call_mutate"],
                    "tool_call_id": "call_mutate",
                    "sequence_no": 3,
                    "writer_principal": "compose_loop",
                    "created_at": now,
                    # Primary-writer semantics: this call inserted state v2.
                    "composition_state_id": state_id,
                    "parent_assistant_id": assistant_id,
                },
                {
                    "id": str(uuid4()),
                    "session_id": session_id,
                    "role": "tool",
                    "content": canonical_json(contents["call_read"]) if read_envelope is not None else json.dumps(contents["call_read"]),
                    "raw_content": None,
                    "tool_calls": envelopes["call_read"],
                    "tool_call_id": "call_read",
                    "sequence_no": 4,
                    "writer_principal": "compose_loop",
                    "created_at": now,
                    "composition_state_id": None,
                    "parent_assistant_id": assistant_id,
                },
                {
                    "id": str(uuid4()),
                    "session_id": session_id,
                    "role": "tool",
                    "content": json.dumps(contents["call_reject"]),
                    "raw_content": None,
                    "tool_calls": envelopes["call_reject"],
                    "tool_call_id": "call_reject",
                    "sequence_no": 5,
                    "writer_principal": "compose_loop",
                    "created_at": now,
                    "composition_state_id": None,
                    "parent_assistant_id": assistant_id,
                },
            ],
        )
    return {"session_id": session_id, "assistant_id": assistant_id}


@pytest.mark.asyncio
async def test_unreadable_assistant_calls_keep_prose_and_count_once(test_client: TestClient) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    with test_client.app.state.phase3_engine.begin() as conn:
        conn.execute(chat_messages_table.update().where(chat_messages_table.c.id == seeded["assistant_id"]).values(tool_calls=[{}]))
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages")
    assert response.status_code == 200
    assistant = next(row for row in response.json() if row["role"] == "assistant")
    assert assistant["content"] == "Applying the pipeline"
    assert assistant["tool_calls"] is None
    assert response.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"


@pytest.mark.asyncio
async def test_tool_response_validation_error_is_local(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from elspeth.web.sessions.routes import messages

    seeded = _seed_compose_turn_with_outcomes(test_client)
    render = messages._message_response

    def reject_one(row, **kwargs):
        if row.role == "tool" and row.tool_call_id == "call_read":
            raise ValidationError.from_exception_data("ChatMessageResponse", [])
        return render(row, **kwargs)

    monkeypatch.setattr(messages, "_message_response", reject_one)
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages?include_tool_rows=true")
    assert response.status_code == 200
    assert response.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"
    assistant = next(row for row in response.json() if row["role"] == "assistant")
    applied, unavailable, rejected = assistant["tool_calls"]
    assert (applied["outcome"], rejected["outcome"]) == ("applied", "rejected")
    assert unavailable["result_unavailable"] is True
    tools = [row for row in response.json() if row["role"] == "tool"]
    assert json.loads(tools[1]["content"]) == {"error_type": "tool_result_unavailable"}


def _assert_returned_hint_text(value: Any) -> int:
    """Walk the entire response, including JSON strings carrying a tool result."""
    if isinstance(value, str) and value.startswith(("{", "[")):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return 0
        return _assert_returned_hint_text(decoded)
    if isinstance(value, dict):
        assert "requires_tools" not in value
        if "composer_hints" in value:
            assert isinstance(value["composer_hints"], list)
            assert all(type(hint) is str for hint in value["composer_hints"])
        return len(value.get("composer_hints", ())) + sum(_assert_returned_hint_text(item) for item in value.values())
    if isinstance(value, list):
        return sum(_assert_returned_hint_text(item) for item in value)
    return 0


def _assert_listed_hashes_match_stored(view: Mapping[str, Any], stored: Mapping[str, Any], fields: tuple[str, ...]) -> None:
    for field in fields:
        digest = stored[field]
        listed_digest = view[f"stored_{field}"]
        if digest is None:
            assert listed_digest is None
        else:
            assert listed_digest.encode("ascii") == digest.encode("ascii")
        assert field not in view


_VISIBLE_TOOL_HASH_FIELDS = ("payload_hash", "display_arguments_hash", "display_result_hash")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["provider", "mcp", "catalogue", "messages", "audit-grade-messages"])
async def test_returned_composer_hints_are_text_on_every_path(test_client: TestClient, tmp_path: Path, path: str) -> None:
    from elspeth.contracts.composer_messages import ToolResultMessage, lower_for_provider
    from elspeth.contracts.composer_result_origin import ToolResultOrigin
    from elspeth.web.catalog.routes import catalog_router
    from elspeth.web.composer.hint_projection import project_request_messages
    from elspeth.web.composer.prompt_guard_rendering import json_content_parts
    from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT

    catalog = test_client.app.state.catalog_service
    schema = catalog.get_schema("source", "csv")
    expected = [hint.text for hint in schema.composer_hints]
    assert expected
    result = {
        "success": True,
        "validation": _validation().model_dump(),
        "affected_nodes": [],
        "version": 2,
        "data": PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).to_wire(),
    }
    if path == "provider":
        content = json.dumps(result)
        origin = ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED)
        owned = ToolResultMessage("schema", content, json_content_parts(content), origin)
        offer = frozenset(tool for hint in schema.composer_hints for tool in hint.requires_tools) - {"request_interpretation_review"}
        returned = lower_for_provider(project_request_messages([owned], offer)).messages
        visible = [hint.text for hint in schema.composer_hints if hint.requires_tools <= offer]
        assert 0 < len(visible) < len(expected)
        assert json.loads(returned[0]["content"])["data"]["composer_hints"] == visible
    elif path == "mcp":
        from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, ListToolsRequest, ListToolsResult, TextContent

        from elspeth.composer_mcp.server import create_server

        server = create_server(catalog, tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
        request = CallToolRequest(
            method="tools/call",
            params=CallToolRequestParams(name="get_plugin_schema", arguments={"plugin_type": "source", "name": "csv"}),
        )
        response = (await server.request_handlers[CallToolRequest](request)).root
        assert isinstance(response, CallToolResult) and not response.isError
        (text,) = response.content
        assert isinstance(text, TextContent)
        returned = text.text
        advertised = (await server.request_handlers[ListToolsRequest](ListToolsRequest(method="tools/list"))).root
        assert isinstance(advertised, ListToolsResult)
        offer = {tool.name for tool in advertised.tools}
        assert json.loads(returned)["data"]["composer_hints"] == [
            hint.text for hint in schema.composer_hints if hint.requires_tools <= offer
        ]
    elif path == "catalogue":
        test_client.app.include_router(catalog_router, prefix="/api/catalog")
        listing = await _get(test_client, "/api/catalog/sources")
        detail = await _get(test_client, "/api/catalog/sources/csv/schema")
        assert listing.status_code == 200, listing.text
        assert detail.status_code == 200, detail.text
        summary = next(card for card in listing.json() if card["name"] == "csv")
        assert summary["composer_hints"] == detail.json()["composer_hints"] == expected
        returned = [listing.json(), detail.json()]
    else:
        query = "include_tool_rows=true"
        if path == "audit-grade-messages":
            query += "&include_llm_audit=true&include_raw_content=true&include_rejection_reasons=true"
        required = [hint.text for hint in schema.composer_hints if "request_interpretation_review" in hint.requires_tools]
        assert required

        invocation = finish_success(
            begin_dispatch("call_read", "get_plugin_schema", {}, version_before=2, actor="compose_loop"),
            result_payload=result,
            version_after=2,
        )
        envelope = StoredToolInvocation.for_write(
            invocation,
            arguments_canonical=invocation.arguments_canonical,
            authority_arguments_canonical=None,
            result_canonical=invocation.result_canonical,
            error_class=None,
            error_message=None,
        ).to_envelope()
        seeded = _seed_compose_turn_with_outcomes(
            test_client, stored_contents={"call_read": result}, read_envelope=envelope, read_tool_name="get_plugin_schema"
        )
        response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages?{query}")
        assert response.status_code == 200, response.text
        returned = response.json()
        (row,) = (row for row in returned if row["role"] == "tool" and row["tool_call_id"] == "call_read")
        listed_hints = json.loads(row["content"])["data"]["composer_hints"]
        assert all(text in listed_hints for text in required)
        assert listed_hints == expected
        (receipt,) = row["tool_calls"]
        with test_client.app.state.phase3_engine.connect() as conn:
            stored = conn.execute(select(chat_messages_table).where(chat_messages_table.c.id == row["id"])).one()
        assert stored.content == canonical_json(result) == invocation.result_canonical
        assert stored.tool_calls == [deep_thaw(envelope)]
        (stored_receipt,) = stored.tool_calls
        stored_invocation = StoredToolInvocation.from_envelope(stored_receipt)
        assert stored_invocation.result_canonical == invocation.result_canonical
        from elspeth.web.composer.stored_tool_invocation import ListedToolInvocation

        listed = ListedToolInvocation.from_envelope(receipt)
        assert listed.tool_call_id == stored_invocation.tool_call_id
        assert listed.status is stored_invocation.status
        assert receipt["invocation"]["result_canonical"] != stored_invocation.result_canonical
        _assert_listed_hashes_match_stored(receipt["invocation"], stored_receipt["invocation"], ("arguments_hash", "result_hash"))
        with pytest.raises(AuditIntegrityError, match="Historical tool audit field arguments_hash is malformed"):
            StoredToolInvocation.from_envelope(receipt)
        assert json.loads(receipt["invocation"]["result_canonical"])["data"]["composer_hints"] == expected

        primary = _seed_compose_turn_with_outcomes(test_client, stored_contents={"call_read": result}, read_tool_name="get_plugin_schema")
        response = await _get(test_client, f"/api/sessions/{primary['session_id']}/messages?{query}")
        assert response.status_code == 200, response.text
        returned_primary = response.json()
        (row,) = (row for row in returned_primary if row["role"] == "tool" and row["tool_call_id"] == "call_read")
        assert json.loads(row["content"])["data"]["composer_hints"] == expected
        (companion,) = row["tool_calls"]
        assert json.loads(json.loads(companion["payload_json"])["selected_result"])["data"]["composer_hints"] == expected
        with test_client.app.state.phase3_engine.connect() as conn:
            stored = conn.execute(select(chat_messages_table).where(chat_messages_table.c.id == row["id"])).one()
        assert stored.content == json.dumps(result)
        (stored_companion,) = stored.tool_calls
        event = VisibleToolEvent.from_envelope(stored_companion)
        assert json.loads(json.loads(event.payload_json)["selected_result"])["data"]["composer_hints"] == result["data"]["composer_hints"]
        _assert_listed_hashes_match_stored(companion, stored_companion, _VISIBLE_TOOL_HASH_FIELDS)
        with pytest.raises(AuditIntegrityError, match="Visible tool event has an unknown stored shape"):
            VisibleToolEvent.from_envelope(companion)
        returned = [returned, returned_primary]

    assert _assert_returned_hint_text(returned) > 0


@pytest.mark.asyncio
async def test_untouched_fallback_listing_keeps_stored_hashes(test_client: TestClient) -> None:
    result = {"success": True, "validation": _validation().model_dump(), "affected_nodes": [], "version": 2}
    invocation = finish_success(
        begin_dispatch("call_read", "set_pipeline", {"sources": {}}, version_before=1, actor="compose_loop"),
        result_payload=result,
        version_after=2,
    )
    assert invocation.authority_arguments_canonical is not None
    assert invocation.authority_arguments_canonical != invocation.arguments_canonical
    envelope = StoredToolInvocation.for_write(
        invocation,
        arguments_canonical=invocation.arguments_canonical,
        authority_arguments_canonical=invocation.authority_arguments_canonical,
        result_canonical=invocation.result_canonical,
        error_class=None,
        error_message=None,
    ).to_envelope()
    seeded = _seed_compose_turn_with_outcomes(
        test_client, stored_contents={"call_read": result}, read_envelope=envelope, read_tool_name="set_pipeline"
    )
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages?include_tool_rows=true")
    assert response.status_code == 200, response.text
    (row,) = (row for row in response.json() if row["role"] == "tool" and row["tool_call_id"] == "call_read")
    (receipt,) = row["tool_calls"]
    with pytest.raises(AuditIntegrityError, match="Historical tool audit field arguments_hash is malformed"):
        StoredToolInvocation.from_envelope(receipt)
    with test_client.app.state.phase3_engine.connect() as conn:
        stored = conn.execute(select(chat_messages_table).where(chat_messages_table.c.id == row["id"])).one()
    (stored_receipt,) = stored.tool_calls
    assert StoredToolInvocation.from_envelope(stored_receipt).authority_arguments_canonical == invocation.authority_arguments_canonical
    assert row["content"] == stored.content
    assert receipt["invocation"]["result_canonical"] == stored_receipt["invocation"]["result_canonical"]
    _assert_listed_hashes_match_stored(
        receipt["invocation"], stored_receipt["invocation"], ("arguments_hash", "result_hash", "authority_arguments_hash")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("include_tool_rows", [False, True], ids=["conversation", "tool-opt-in"])
async def test_visible_companions_preserve_api_outcomes_and_do_not_become_calls(test_client: TestClient, include_tool_rows: bool) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    session_id = seeded["session_id"]

    response = await _get(test_client, f"/api/sessions/{session_id}/messages?include_tool_rows={str(include_tool_rows).lower()}")
    assert response.status_code == 200
    rows = response.json()
    assistant = next(row for row in rows if row["role"] == "assistant")
    assert [call["id"] for call in assistant["tool_calls"]] == ["call_mutate", "call_read", "call_reject"]
    assert [call["outcome"] for call in assistant["tool_calls"]] == ["applied", "completed", "rejected"]
    assert [call["applied_state_version"] for call in assistant["tool_calls"]] == [2, None, None]
    tools = [row for row in rows if row["role"] == "tool"]
    if include_tool_rows:
        records = await test_client.app.state.session_service.get_messages(UUID(session_id), limit=None)
        stored_by_call = {record.tool_call_id: record for record in records if record.role == "tool"}
        assert [row["tool_call_id"] for row in tools] == ["call_mutate", "call_read", "call_reject"]
        for row in tools:
            (envelope,) = row["tool_calls"]
            with pytest.raises(AuditIntegrityError, match="Visible tool event has an unknown stored shape"):
                VisibleToolEvent.from_envelope(envelope)
            stored = stored_by_call[row["tool_call_id"]]
            assert stored.tool_calls is not None
            (stored_envelope,) = stored.tool_calls
            event = VisibleToolEvent.from_envelope(stored_envelope)
            assert event.tool_call_id == row["tool_call_id"]
            assert event.parent_assistant_id == row["parent_assistant_id"]
            assert row["content"] == stored.content
            assert envelope["payload_json"] == event.payload_json
            _assert_listed_hashes_match_stored(envelope, stored_envelope, _VISIBLE_TOOL_HASH_FIELDS)
    else:
        assert tools == []


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["payload_hash", "schema"])
async def test_visible_companion_corruption_is_not_silently_treated_as_a_primary_row(test_client: TestClient, damage: str) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    rows = await test_client.app.state.session_service.get_messages(UUID(seeded["session_id"]), limit=None)
    row = next(row for row in rows if row.tool_call_id == "call_read")
    assert row.tool_calls is not None
    (event,) = row.tool_calls
    damaged = replace(row, tool_calls=[dict(event) | {damage: "invalid"}])
    with pytest.raises(AuditIntegrityError):
        _tool_call_outcomes_by_call_id([damaged], state_versions_by_id={})


@pytest.mark.asyncio
async def test_malformed_stored_invocation_still_fails_closed_with_a_state_id(test_client: TestClient) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    rows = await test_client.app.state.session_service.get_messages(UUID(seeded["session_id"]), limit=None)
    row = next(row for row in rows if row.tool_call_id == "call_mutate")
    for fields, reason in (({}, "unknown envelope fields"), ({"invocation": []}, "invocation is malformed")):
        malformed = replace(row, tool_calls=[{"_kind": "audit", **fields}])
        with pytest.raises(AuditIntegrityError, match=reason):
            _tool_call_outcomes_by_call_id([malformed], state_versions_by_id={str(row.composition_state_id): 2})


@pytest.mark.asyncio
async def test_tool_row_listing_refuses_an_incomplete_stored_planner_schema(test_client: TestClient, tmp_path: Path) -> None:
    from tests.unit.web.composer.test_discovery_only_hint_projection import _completed, _incomplete_planner_card, _stored_csv_schema

    assert isinstance(test_client.app, FastAPI)
    _install_stored_review_handlers(test_client.app, tmp_path)
    seeded = _seed_compose_turn_with_outcomes(
        test_client,
        stored_contents={"call_read": _completed(success=True, data=_stored_csv_schema())},
        read_tool_name="get_plugin_schema",
        read_selected=(json.dumps(_completed(success=True, data=_incomplete_planner_card())), ToolResultVariant.PLANNER_SCHEMA),
    )
    path = f"/api/sessions/{seeded['session_id']}/messages"
    assert (await _get(test_client, path)).status_code == 200
    records = await test_client.app.state.session_service.get_messages(UUID(seeded["session_id"]), limit=None)
    with pytest.raises(AuditIntegrityError):
        _message_response(next(row for row in records if row.tool_call_id == "call_read"))
    response = await _get(test_client, f"{path}?include_tool_rows=true")
    assert response.status_code == 200, response.text
    assert response.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"
    tools = {row["tool_call_id"]: row for row in response.json() if row["role"] == "tool"}
    assert json.loads(tools["call_read"]["content"]) == {"error_type": "tool_result_unavailable"}
    assert tools["call_read"]["tool_calls"] is None
    assert json.loads(tools["call_mutate"]["content"])["success"] is True
    assert json.loads(tools["call_reject"]["content"])["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["missing", "missing-hash-mismatched", "corrupt", "hash-mismatched", "current"])
async def test_get_messages_isolates_damaged_tool_history(test_client: TestClient, tmp_path: Path, shape: str) -> None:
    _install_stored_review_handlers(test_client.app, tmp_path)
    result = {"success": True, "validation": _validation().model_dump(), "affected_nodes": [], "version": 2, "data": {"transforms": []}}
    dispatch = begin_dispatch("call_read", "list_transforms", {}, version_before=2, actor="compose_loop")
    invocation = finish_success(dispatch, result_payload=result, version_after=2)
    envelope = StoredToolInvocation.for_write(
        invocation,
        arguments_canonical=invocation.arguments_canonical,
        authority_arguments_canonical=None,
        result_canonical=invocation.result_canonical,
        error_class=None,
        error_message=None,
    ).to_envelope()
    payload = envelope["invocation"]
    if shape in ("missing", "missing-hash-mismatched"):
        del payload["result_variant"], payload["display_result_variant"]
    if shape == "missing-hash-mismatched":
        payload["result_canonical"] = '{"success":false}'
    elif shape == "corrupt":
        payload["display_result_variant"] = "substitution"
    elif shape == "hash-mismatched":
        payload["result_canonical"] = '{"success":false}'

    seeded = _seed_compose_turn_with_outcomes(test_client, read_envelope=envelope)
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages")
    assert response.status_code == 200
    assistant = next(row for row in response.json() if row["role"] == "assistant")
    applied, read, rejected = assistant["tool_calls"]
    assert applied["outcome"] == "applied"
    assert rejected["outcome"] == "rejected"
    if shape != "current":
        assert response.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"
        assert read["result_unavailable"] is True
        assert "outcome" not in read
        with pytest.raises(AuditIntegrityError):
            StoredToolInvocation.from_envelope(envelope)
    else:
        assert "X-Elspeth-Tool-Results-Unavailable" not in response.headers
        assert read["outcome"] == "completed"


@pytest.fixture(params=["visible-companion", "audit-only"])
def stored_tool_history_client(tmp_path: Path, request: pytest.FixtureRequest):
    app = _build_audit_readiness_app(tmp_path, authed_user_id="alice")
    composer = _make_composer_mock()
    engine = app.state.session_engine

    async def seed():
        service = app.state.session_service
        session_id = await _seed_session_with_state_async(app, user_id="alice")
        head = await service.get_current_state(session_id)
        with fenced_operation_context(engine, session_id) as context:
            first_user = await service.add_message(
                session_id,
                "user",
                "Build it",
                writer_principal="route_user_message",
                composition_state_id=head.id,
                session_operation_context=context,
            )
            dispatch = begin_dispatch("call_lookup", "list_transforms", {}, version_before=1, actor="compose_loop")
            result = {"success": True, "data": {"transforms": []}}
            if request.param in ("audit-only", "corrupt-audit", "hash-mismatched-audit"):
                invocation = finish_success(dispatch, result_payload=result, version_after=1)
                content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
                if request.param == "audit-only":
                    del envelope["invocation"]["result_variant"], envelope["invocation"]["display_result_variant"]
                elif request.param == "corrupt-audit":
                    envelope["invocation"]["display_result_variant"] = "unexpected_variant"
                else:
                    envelope["invocation"]["result_canonical"] = '{"success":false}'
                await service.add_messages_atomic(
                    session_id,
                    (AuditMessageDraft(role="audit", content=content, tool_calls=(envelope,)),),
                    writer_principal="compose_loop",
                    session_operation_context=context,
                )
            else:
                assistant_id = str(uuid4())
                content = json.dumps(result)
                companion = (
                    VisibleToolEvent.capture(
                        context=context,
                        request_id=None,
                        tool_call_id="call_lookup",
                        tool_name="list_transforms",
                        received_arguments="{}",
                        effective_arguments="{}",
                        selected_result=content,
                        result_variant=ToolResultVariant.COMPLETED,
                        display_arguments="{}",
                        display_result=content,
                    )
                    .with_parent(assistant_id)
                    .to_envelope()
                )
                # Bind the damaged payload so a hash mismatch cannot mask the missing variant.
                payload = json.loads(companion["payload_json"])
                del payload["result_variant"], payload["display_result_variant"]
                companion["payload_json"] = json.dumps(payload)
                companion["payload_hash"] = hashlib.sha256(companion["payload_json"].encode()).hexdigest()
                common = {"session_id": str(session_id), "created_at": datetime.now(UTC), "writer_principal": "compose_loop"}
                assert first_user.sequence_no == 1
                with engine.begin() as conn:
                    conn.execute(
                        insert(chat_messages_table).values(
                            **common,
                            id=assistant_id,
                            sequence_no=2,
                            role="assistant",
                            content="Checking the catalog",
                            tool_calls=[
                                {
                                    "id": "call_lookup",
                                    "type": "function",
                                    "function": {"name": "list_transforms", "arguments": "{}"},
                                    "strict_sent": None,
                                    "wire_conformant": None,
                                }
                            ],
                        )
                    )
                    conn.execute(
                        insert(chat_messages_table).values(
                            **common,
                            id=str(uuid4()),
                            sequence_no=3,
                            role="tool",
                            content=content,
                            tool_call_id="call_lookup",
                            parent_assistant_id=assistant_id,
                            tool_calls=[companion],
                        )
                    )
            last_user = await service.add_message(
                session_id,
                "user",
                "Continue",
                writer_principal="route_user_message",
                composition_state_id=head.id,
                session_operation_context=context,
            )
        return session_id, head.id, first_user.id, last_user.id

    with _lifespan_test_client(app) as client:
        app.state.composer_service = composer
        yield client, engine, composer, *asyncio.run(seed()), request.param == "visible-companion"


def _assert_isolated_listing(listing: Response, visible: bool) -> None:
    assert listing.status_code == 200
    assert [row["role"] for row in listing.json()] == (["user", "assistant", "user"] if visible else ["user", "user"])
    assert listing.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"
    assert [row["content"] for row in listing.json() if row["role"] == "user"] == ["Build it", "Continue"]
    for row in listing.json():
        if row["role"] == "assistant":
            assert row["tool_calls"][0]["result_unavailable"] is True
            assert "outcome" not in row["tool_calls"][0]


@pytest.mark.parametrize("stored_tool_history_client", ["audit-only", "corrupt-audit", "hash-mismatched-audit"], indirect=True)
@pytest.mark.parametrize("include_tool_rows", [False, True])
@pytest.mark.parametrize("include_llm_audit", [False, True])
def test_unlisted_tool_damage_counts_only_on_first_page(
    stored_tool_history_client, include_tool_rows: bool, include_llm_audit: bool
) -> None:
    client, _, _, session_id, _, first_user_id, last_user_id, _ = stored_tool_history_client
    url = f"/api/sessions/{session_id}/messages"
    params = {"include_tool_rows": include_tool_rows, "include_llm_audit": include_llm_audit, "limit": 1}
    first = client.get(url, params=params)
    second = client.get(url, params={**params, "offset": 1})
    assert first.status_code == second.status_code == 200
    assert [row["id"] for row in first.json()] == [str(first_user_id)]
    assert [row["id"] for row in second.json()] == [str(last_user_id)]
    assert first.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"
    assert "X-Elspeth-Tool-Results-Unavailable" not in second.headers


def _assert_damaged_tool_history_refusal(post: Response, listing: Response, visible: bool) -> None:
    _assert_isolated_listing(listing, visible)
    assert post.status_code == 500
    assert post.json()["error_type"] == "audit_integrity_error"
    assert post.json()["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."


def test_fork_refuses_damaged_tool_history_before_creating_child(stored_tool_history_client) -> None:
    client, engine, _, session_id, _, _, last_user_id, visible = stored_tool_history_client
    url = f"/api/sessions/{session_id}"
    listing = client.get(f"{url}/messages")
    with engine.connect() as conn:
        count_before = conn.scalar(select(func.count()).select_from(sessions_table))

    response = client.post(
        f"{url}/fork",
        json={
            "operation_id": str(uuid4()),
            "from_message_id": str(last_user_id),
            "new_message_content": "Try a new design",
        },
    )

    _assert_damaged_tool_history_refusal(response, listing, visible)
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(sessions_table)) == count_before


@pytest.mark.parametrize("stored_tool_history_client", ["audit-only"], indirect=True)
def test_fork_excludes_damaged_tool_history_after_the_target(stored_tool_history_client) -> None:
    client, _, _, session_id, _, first_user_id, _, _ = stored_tool_history_client
    response = client.post(
        f"/api/sessions/{session_id}/fork",
        json={"operation_id": str(uuid4()), "from_message_id": str(first_user_id), "new_message_content": "Try a new design"},
    )
    assert response.status_code == 201, response.text
    child = client.get(f"/api/sessions/{response.json()['session_id']}/messages")
    assert child.status_code == 200, child.text
    assert not any(row["role"] in {"assistant", "tool", "audit"} for row in child.json())
    assert [row["content"] for row in child.json() if row["role"] == "user"] == ["Try a new design"]


@pytest.mark.parametrize("stored_tool_history_client", ["corrupt-audit", "hash-mismatched-audit"], indirect=True)
def test_fork_answers_typed_integrity_error_without_child_for_corrupt_tool_history(stored_tool_history_client) -> None:
    """No admission path answers an untranslated 500 or writes on unreadable stored tool history.

    Fork is synchronous: a corrupt current-shape row, including one whose canonical
    bytes no longer match their stored hash, gets the application's typed
    audit-integrity answer before any write, and no child session is created.
    """
    client, engine, _, session_id, _, _, last_user_id, _ = stored_tool_history_client
    with engine.connect() as conn:
        count_before = conn.scalar(select(func.count()).select_from(sessions_table))

    response = client.post(
        f"/api/sessions/{session_id}/fork",
        json={"operation_id": str(uuid4()), "from_message_id": str(last_user_id), "new_message_content": "Try a new design"},
    )

    assert response.status_code == 500
    body = response.json()
    assert body["error_type"] == "audit_integrity_error"
    assert body["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."
    assert body["diagnostic"] == "no_failed_turn_metadata"
    assert body["request_id"]
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(sessions_table)) == count_before


@pytest.mark.parametrize(
    "stored_tool_history_client",
    ["visible-companion", "audit-only", "corrupt-audit"],
    indirect=["stored_tool_history_client"],
    ids=["visible-companion", "audit-only", "corrupt-audit"],
)
@pytest.mark.parametrize("endpoint", ["messages", "recompose"])
def test_compose_accepts_then_fails_for_unreadable_tool_history(stored_tool_history_client, endpoint: str, monkeypatch) -> None:
    """No admission path answers an untranslated 500 on unreadable stored tool history.

    Send and recompose are queued: admission answers 202 and the turn's own decode
    fails the operation with the audit integrity error.
    Nothing is written beyond the operation's bound user row (send appends it,
    recompose reuses the existing one), and no provider call is made.
    """
    client, engine, composer, session_id, state_id, _, last_user_id, visible = stored_tool_history_client
    url = f"/api/sessions/{session_id}"
    listing = client.get(f"{url}/messages")
    provider = AsyncMock(
        spec=litellm.acompletion,
        side_effect=AssertionError("Unreadable tool history must fail before provider dispatch"),
    )
    monkeypatch.setattr(litellm, "acompletion", provider)
    user_rows = (
        select(chat_messages_table.c.id, chat_messages_table.c.content)
        .where(
            chat_messages_table.c.session_id == str(session_id),
            chat_messages_table.c.role == "user",
        )
        .order_by(chat_messages_table.c.sequence_no)
    )
    with engine.connect() as conn:
        users_before = conn.execute(user_rows).all()
    operation_id = str(uuid4())
    inputs = {"content": "Add a filter"} if endpoint == "messages" else {"expected_user_message_id": str(last_user_id)}

    accepted = client.post(f"{url}/{endpoint}", json={"operation_id": operation_id, "state_id": str(state_id), **inputs})
    assert accepted.status_code == 202, accepted.text
    terminal = client.run_in_one_loop(partial(settle_composer_operation, session_id=session_id, operation_id=operation_id))
    settled = SettledComposerOperation(accepted, terminal)
    assert settled.final.json()["status"] == "failed"
    status, body = settled.error()
    _assert_isolated_listing(listing, visible)
    assert status == 500
    assert body["error_type"] == "audit_integrity_error"
    assert body["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."
    with engine.connect() as conn:
        users_after = conn.execute(user_rows).all()
        operation_user_id = conn.execute(
            select(composer_async_operations_table.c.user_message_id).where(composer_async_operations_table.c.operation_id == operation_id)
        ).scalar_one()
    if endpoint == "messages":
        assert operation_user_id is not None
        assert users_after == [*users_before, (operation_user_id, "Add a filter")]
    else:
        # Recompose owns the existing user row and must not append a duplicate.
        assert operation_user_id == str(last_user_id)
        assert users_after == users_before
        assert users_after[-1] == (str(last_user_id), "Continue")
    composer.compose.assert_not_awaited()
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_conversation_view_stamps_outcomes_on_assistant_envelopes(
    test_client: TestClient,
) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    session_id = seeded["session_id"]

    response = await _get(test_client, f"/api/sessions/{session_id}/messages")

    assert response.status_code == 200
    rows = response.json()
    assistant = next(row for row in rows if row["role"] == "assistant")
    by_id = {entry["id"]: entry for entry in assistant["tool_calls"]}

    assert by_id["call_mutate"]["outcome"] == "applied"
    assert by_id["call_mutate"]["applied_state_version"] == 2
    assert by_id["call_read"]["outcome"] == "completed"
    assert by_id["call_read"]["applied_state_version"] is None
    assert by_id["call_reject"]["outcome"] == "rejected"
    assert by_id["call_reject"]["applied_state_version"] is None


@pytest.mark.asyncio
async def test_normal_conversation_resync_keeps_public_rejection_guidance_without_audit_opt_in(test_client: TestClient) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    session_id = seeded["session_id"]

    for _ in range(2):
        response = await _get(test_client, f"/api/sessions/{session_id}/messages")
        assert response.status_code == 200
        rows = response.json()
        assert [row["role"] for row in rows] == ["user", "assistant"]
        assistant = rows[1]
        assert [call["id"] for call in assistant["tool_calls"]] == ["call_mutate", "call_read", "call_reject"]
        assert assistant["tool_calls"][2]["rejection"] == {
            "error_code": "plugin_options_invalid",
            "guidance": list(explain_validation_code("plugin_options_invalid")),
        }
        assert all(row["rejection"] is None for row in rows)
        assert "<redacted-response-text>" not in response.text


@pytest.mark.asyncio
async def test_envelopes_without_tool_rows_are_left_unstamped(
    test_client: TestClient,
) -> None:
    # A turn whose tool rows never landed (e.g. unwind path) must not invent
    # outcomes — the SPA falls back to its conservative default label.
    session_id = str(uuid4())
    now = datetime.now(UTC)
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=session_id, user_id="alice")
        conn.execute(
            insert(chat_messages_table).values(
                id=str(uuid4()),
                session_id=session_id,
                role="assistant",
                content="Calling a tool",
                raw_content=None,
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "upsert_node", "arguments": "{}"},
                        "strict_sent": None,
                        "wire_conformant": None,
                    }
                ],
                tool_call_id=None,
                sequence_no=1,
                writer_principal="compose_loop",
                created_at=now,
                composition_state_id=None,
                parent_assistant_id=None,
            )
        )

    response = await _get(test_client, f"/api/sessions/{session_id}/messages")

    assert response.status_code == 200
    rows = response.json()
    (assistant,) = [row for row in rows if row["role"] == "assistant"]
    (entry,) = assistant["tool_calls"]
    assert "outcome" not in entry


@pytest.mark.asyncio
@pytest.mark.parametrize("include_tool_rows", [False, True], ids=["conversation", "tool-opt-in"])
async def test_current_repair_facts_round_trip_in_admission_and_refusal(test_client: TestClient, include_tool_rows: bool) -> None:
    suggestion = {"code": "<redacted-response-text>", "reason": "<redacted-response-text>"}
    validation = {**_validation(valid=False).model_dump(), "graph_repair_suggestions": [suggestion]}
    entry = {"error_code": "plugin_options_invalid", "message": "<redacted-response-text>", "component": "node", "severity": "high"}
    contents = {
        "call_mutate": {"success": True, "validation": validation, "affected_nodes": [], "version": 2},
        "call_reject": {"success": False, "validation": {**validation, "errors": [entry]}, "affected_nodes": [], "version": 2},
    }
    seeded = _seed_compose_turn_with_outcomes(test_client, stored_contents=contents)
    session_id = seeded["session_id"]

    response = await _get(test_client, f"/api/sessions/{session_id}/messages?include_tool_rows={str(include_tool_rows).lower()}")

    assert response.status_code == 200
    rows = response.json()
    assistant = next(row for row in rows if row["role"] == "assistant")
    assert [call["outcome"] for call in assistant["tool_calls"]] == ["applied", "completed", "rejected"]
    assert assistant["tool_calls"][2]["rejection"] == {
        "error_code": "plugin_options_invalid",
        "guidance": list(explain_validation_code("plugin_options_invalid")),
    }
    tools = {row["tool_call_id"]: row for row in rows if row["role"] == "tool"}
    if include_tool_rows:
        assert {call_id: json.loads(tools[call_id]["content"]) for call_id in contents} == contents
    else:
        assert tools == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("include_tool_rows", [False, True])
@pytest.mark.parametrize("damage", ["extra_key", "display", "validation", "repair_facts", "visible_hash"])
async def test_only_the_unreadable_tool_result_is_withheld(test_client: TestClient, include_tool_rows: bool, damage: str) -> None:
    validation = _validation().model_dump()
    if damage == "validation":
        validation["errors"] = 42
    elif damage == "repair_facts":
        validation["graph_repair_suggestions"] = [{"code": "x", "reason": "y", "tool_sequence": []}]
    result = {"success": True, "validation": validation, "affected_nodes": [], "version": 2, "data": {"transforms": []}}
    invocation = finish_success(
        begin_dispatch("call_read", "list_transforms", {}, version_before=2, actor="compose_loop"), result_payload=result, version_after=2
    )
    envelope = StoredToolInvocation.for_write(
        invocation,
        arguments_canonical=invocation.arguments_canonical,
        authority_arguments_canonical=None,
        result_canonical=invocation.result_canonical,
        error_class=None,
        error_message=None,
    ).to_envelope()
    if damage == "extra_key":
        dict.update(envelope["invocation"], unexpected=1)
    if damage == "display":
        result["version"] = 5
    seeded = _seed_compose_turn_with_outcomes(
        test_client,
        stored_contents={"call_read": result},
        read_envelope=None if damage == "visible_hash" else envelope,
        damage_visible_hash=damage == "visible_hash",
    )
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages?include_tool_rows={str(include_tool_rows).lower()}")
    assert response.status_code == 200
    assert response.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"
    rows = response.json()
    assistant = next(row for row in rows if row["role"] == "assistant")
    applied, unreadable, rejected = assistant["tool_calls"]
    assert applied["outcome"] == "applied"
    assert rejected["outcome"] == "rejected"
    assert unreadable["result_unavailable"] is True
    assert "outcome" not in unreadable
    assert "applied_state_version" not in unreadable
    if include_tool_rows:
        tool_rows = [row for row in rows if row["role"] == "tool"]
        assert [row["tool_call_id"] for row in tool_rows] == ["call_mutate", "call_read", "call_reject"]
        assert json.loads(tool_rows[1]["content"]) == {"error_type": "tool_result_unavailable"}
        assert tool_rows[1]["tool_calls"] is None
        assert tool_rows[1]["rejection"] is None


def test_listing_keeps_the_neighbouring_audit_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.sessions.protocol import ChatMessageRecord

    result = {"success": True, "validation": _validation().model_dump(), "affected_nodes": [], "version": 2, "data": {"transforms": []}}
    dispatch = begin_dispatch("call_read", "list_transforms", {}, version_before=2, actor="compose_loop")
    content, envelope = redacted_tool_invocation_content_and_envelope(finish_success(dispatch, result_payload=result, version_after=2))
    good = ChatMessageRecord(
        id=uuid4(),
        session_id=uuid4(),
        role="audit",
        content=content,
        created_at=datetime.now(UTC),
        writer_principal="compose_loop",
        sequence_no=1,
        tool_calls=[envelope],
    )
    damaged = deep_thaw(good.tool_calls)
    damaged[0]["invocation"]["result_hash"] = "0" * 64
    broken = replace(good, id=uuid4(), sequence_no=2, tool_calls=damaged)
    rows = [good, broken]
    listing, count = _project_listing(rows, rows, state_versions_by_id={}, include_raw_content=True, rejections=None)
    assert count == 1
    assert listing[0].tool_calls == [envelope]
    assert listing[0].content == content
    assert listing[1].tool_calls is None
    assert json.loads(listing[1].content) == {"error_type": "tool_result_unavailable"}

    from elspeth.web.sessions.routes import messages

    checked = []
    admit = messages.require_readable_stored_tool_invocations

    def track(records):
        checked.extend(row.id for row in records)
        return admit(records)

    monkeypatch.setattr(messages, "require_readable_stored_tool_invocations", track)
    for page, first_view, expected in (([good], rows, 0), ([good], None, 0), ([broken], None, 1), ([], None, 0)):
        checked.clear()
        visible, count = _project_listing(
            rows, page, first_page_view=first_view, state_versions_by_id={}, include_raw_content=True, rejections=None
        )
        assert count == expected
        assert checked == [row.id for row in page]
        assert visible == [row for row in listing if row.id in {str(item.id) for item in page}]

    checked.clear()
    assert _project_listing(rows, [], first_page_view=[], state_versions_by_id={}, include_raw_content=True, rejections=None) == ([], 1)
    assert checked == [good.id, broken.id]


@pytest.mark.parametrize("damage", ["bare", "paired", "detached", "missing"])
def test_listing_withholds_only_the_corrupt_call_status(damage: str) -> None:
    paired = damage in ("paired", "detached")
    from elspeth.web.composer.audit import llm_call_audit_envelope
    from elspeth.web.composer.visible_tool_event import visible_response_gap
    from elspeth.web.sessions.protocol import ChatMessageRecord
    from tests.unit.web.composer.test_llm_call_audit_summary import _call

    sid = uuid4()
    call = _call()
    public = llm_call_audit_envelope(call)
    gap = visible_response_gap(call, make_compose_context(sid), public)
    good = ChatMessageRecord(
        id=uuid4(),
        session_id=sid,
        role="audit",
        content="Call recorded",
        created_at=datetime.now(UTC),
        writer_principal="compose_loop",
        sequence_no=1,
        tool_calls=[public, gap] if paired else [public],
    )
    damaged = deep_thaw(good.tool_calls)
    if damage == "detached":
        damaged = [damaged[1]]
    elif damage == "missing":
        del damaged[0]["call"]["status"]
    else:
        damaged[0]["call"]["status"] = False
    if damage == "paired":
        damaged[1]["status"] = False
        damaged[1]["public_call_hash"] = hashlib.sha256(json.dumps(damaged[0], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    from elspeth.web.sessions.routes.messages import _require_listed_call_status

    broken = replace(good, id=uuid4(), sequence_no=2, tool_calls=damaged)
    if damage in ("detached", "missing"):
        with pytest.raises(
            AuditIntegrityError, match="Detached visible response gap" if damage == "detached" else "Public call lacks a status"
        ):
            _require_listed_call_status(broken)
    rows = [good, broken]
    listing, count = _project_listing(rows, rows, state_versions_by_id={}, include_raw_content=True, rejections=None)
    assert count == 1
    assert listing[0] == _message_response(good)
    assert listing[1].tool_calls is None
    assert json.loads(listing[1].content) == {"error_type": "tool_result_unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["display", "absent"])
async def test_off_page_tool_still_requires_bound_display(test_client: TestClient, damage: str) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    rows = await test_client.app.state.session_service.get_messages(UUID(seeded["session_id"]), limit=None)
    assistant = next(row for row in rows if row.role == "assistant")
    target = next(row for row in rows if row.tool_call_id == "call_read")
    broken = replace(target, content=target.content + " ") if damage == "display" else replace(target, tool_calls=None)
    with pytest.raises(AuditIntegrityError):
        _message_response(broken)
    listing, count = _project_listing(
        [broken if row.id == target.id else row for row in rows],
        [assistant],
        state_versions_by_id={},
        include_raw_content=False,
        rejections=None,
    )
    assert count == 1
    assert listing[0].tool_calls is not None
    applied, unavailable, rejected = listing[0].tool_calls
    assert applied["outcome"] == "applied"
    assert rejected["outcome"] == "rejected"
    assert unavailable["result_unavailable"] is True
    assert "outcome" not in unavailable
