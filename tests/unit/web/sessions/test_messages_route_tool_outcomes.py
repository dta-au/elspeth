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

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import insert, select

from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.audit import begin_dispatch, finish_success
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation, StoredToolInvocationEnvelope
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.sessions.models import chat_messages_table, composition_states_table
from elspeth.web.sessions.routes._helpers import _tool_call_outcomes_by_call_id
from tests.helpers.session_fences import make_compose_context
from tests.unit.web.conftest import _make_session
from tests.unit.web.sessions.test_routes import _install_stored_review_handlers


async def _get(test_client: TestClient, url: str) -> Response:
    async with AsyncClient(
        transport=ASGITransport(app=test_client.app),
        base_url="http://test",
        cookies=test_client.cookies,
    ) as client:
        response = await client.get(url)
        test_client.cookies.update(response.cookies)
        return response


def _seed_compose_turn_with_outcomes(
    test_client: TestClient,
    *,
    stored_contents: dict[str, dict[str, Any]] | None = None,
    read_envelope: StoredToolInvocationEnvelope | None = None,
    read_tool_name: str = "list_transforms",
    with_visible_companions: bool = False,
) -> dict[str, Any]:
    """One assistant round-trip: an applied mutation, a lookup, a rejection.

    ``stored_contents`` replaces the stored text of the named tool rows
    (``chat_messages.content`` is append-only, so it is chosen at insert).
    """
    contents: dict[str, dict[str, Any]] = {
        "call_mutate": {"success": True, "validation": {}, "affected_nodes": [], "version": 2},
        "call_read": {"success": True, "data": {"transforms": []}},
        "call_reject": {
            "success": False,
            "validation": {"errors": [{"error_code": "plugin_options_invalid", "message": "<redacted-response-text>"}]},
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
    if with_visible_companions:
        assert read_envelope is None
        context = make_compose_context(session_id)
        for call_id, tool_name in tools.items():
            event = VisibleToolEvent.capture(
                context=context,
                request_id=None,
                tool_call_id=call_id,
                tool_name=tool_name,
                received_arguments="{}",
                effective_arguments="{}",
                # The selected version cannot establish that the tool applied a change.
                selected_result=json.dumps(contents[call_id] | {"version_after": 999}),
                result_variant=ToolResultVariant.COMPLETED,
                display_arguments="{}",
                display_result=json.dumps(contents[call_id]),
            ).with_parent(assistant_id)
            envelopes[call_id] = [event.to_envelope()]
    elif read_envelope is not None:
        envelopes["call_read"] = [read_envelope]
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
                        {"id": call_id, "type": "function", "function": {"name": tool_name, "arguments": "{}"}}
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
                    "tool_calls": envelopes.get("call_mutate"),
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
                    "content": json.dumps(contents["call_read"]),
                    "raw_content": None,
                    "tool_calls": envelopes.get("call_read"),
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
                    "tool_calls": envelopes.get("call_reject"),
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
@pytest.mark.parametrize("path", ["provider", "mcp", "catalogue", "cli", "messages", "audit-grade-messages"])
async def test_returned_composer_hints_are_text_on_every_path(test_client: TestClient, tmp_path: Path, path: str) -> None:
    from elspeth.cli_plugins import inspect_plugin_payload, list_plugins_payload
    from elspeth.contracts.composer_result_origin import ToolResultOrigin
    from elspeth.contracts.prompt_guard import detach_prompt_guard_evidence
    from elspeth.web.catalog.routes import catalog_router
    from elspeth.web.composer.hint_projection import project_request_messages
    from elspeth.web.composer.prompt_guard_rendering import json_content_parts
    from elspeth.web.composer.tool_result_message import build_tool_result_message
    from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT

    catalog = test_client.app.state.catalog_service
    schema = catalog.get_schema("source", "csv")
    expected = [hint.text for hint in schema.composer_hints]
    assert expected
    result = {
        "success": True,
        "validation": {},
        "affected_nodes": [],
        "version": 2,
        "data": PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).to_wire(),
    }
    if path == "provider":
        content = json.dumps(result)
        origin = ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED)
        owned = build_tool_result_message("schema", content, json_content_parts(content), origin)
        offer = frozenset(tool for hint in schema.composer_hints for tool in hint.requires_tools) - {"request_interpretation_review"}
        returned = detach_prompt_guard_evidence(project_request_messages([owned], offer)).messages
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
    elif path == "cli":
        listing = list_plugins_payload("source")
        detail = inspect_plugin_payload("source", "csv")
        summary = next(card for card in listing["source"] if card["name"] == "csv")
        assert summary["composer_hints"] == detail["composer_hints"] == expected
        returned = [listing, detail]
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
        assert stored.content == json.dumps(result)
        assert stored.tool_calls == [deep_thaw(envelope)]
        (stored_receipt,) = stored.tool_calls
        stored_invocation = StoredToolInvocation.from_envelope(stored_receipt)
        assert stored_invocation.result_canonical == invocation.result_canonical
        _assert_listed_hashes_match_stored(receipt["invocation"], stored_receipt["invocation"], ("arguments_hash", "result_hash"))
        with pytest.raises(AuditIntegrityError, match="Historical tool audit field arguments_hash is malformed"):
            StoredToolInvocation.from_envelope(receipt)
        assert json.loads(receipt["invocation"]["result_canonical"])["data"]["composer_hints"] == expected

        primary = _seed_compose_turn_with_outcomes(
            test_client, stored_contents={"call_read": result}, read_tool_name="get_plugin_schema", with_visible_companions=True
        )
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
    result = {"success": True, "validation": {}, "affected_nodes": [], "version": 2}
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
    seeded = _seed_compose_turn_with_outcomes(test_client, with_visible_companions=True)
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
    seeded = _seed_compose_turn_with_outcomes(test_client, with_visible_companions=True)
    rows = await test_client.app.state.session_service.get_messages(UUID(seeded["session_id"]), limit=None)
    row = next(row for row in rows if row.tool_call_id == "call_read")
    assert row.tool_calls is not None
    (event,) = row.tool_calls
    damaged = replace(row, tool_calls=[dict(event) | {damage: "invalid"}])
    with pytest.raises(AuditIntegrityError):
        _tool_call_outcomes_by_call_id([damaged], state_versions_by_id={})


@pytest.mark.asyncio
async def test_malformed_legacy_invocation_still_fails_closed_with_a_state_id(test_client: TestClient) -> None:
    seeded = _seed_compose_turn_with_outcomes(test_client)
    rows = await test_client.app.state.session_service.get_messages(UUID(seeded["session_id"]), limit=None)
    row = next(row for row in rows if row.tool_call_id == "call_mutate")
    malformed = replace(row, tool_calls=[{"_kind": "audit"}])
    with pytest.raises(AuditIntegrityError, match="Historical tool audit invocation is malformed"):
        _tool_call_outcomes_by_call_id([malformed], state_versions_by_id={str(row.composition_state_id): 2})


@pytest.mark.asyncio
@pytest.mark.parametrize(("shape", "status"), [("earlier-release", 409), ("corrupt", 500), ("current", 200)])
async def test_get_messages_refuses_earlier_tool_history(test_client: TestClient, tmp_path: Path, shape: str, status: int) -> None:
    _install_stored_review_handlers(test_client.app, tmp_path)
    result = {"success": True, "data": {"transforms": []}}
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
    if shape == "earlier-release":
        del payload["result_variant"], payload["display_result_variant"]
    elif shape == "corrupt":
        payload["display_result_variant"] = "substitution"

    seeded = _seed_compose_turn_with_outcomes(test_client, read_envelope=envelope)
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages")
    assert response.status_code == status
    if status == 409:
        detail = response.json()["detail"]
        assert detail["code"] == "session_conversation_earlier_release"
        assert detail["message"] == ("This session was recorded by an earlier release. Start a new session to continue in this release.")
    elif status == 500:
        assert response.json()["error_type"] == "audit_integrity_error"
    else:
        assistant = next(row for row in response.json() if row["role"] == "assistant")
        assert assistant["tool_calls"][1]["outcome"] == "completed"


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
                tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "upsert_node", "arguments": "{}"}}],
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


def _stored_old_shape_repair_suggestion() -> list[dict[str, Any]]:
    """``graph_repair_suggestions`` as rows stored before it became facts-only (redacted at write time)."""
    return [
        {
            "code": "<redacted-response-text>",
            "connection": "<redacted-response-text>",
            "strategy": "<redacted-response-text>",
            "reason": "<redacted-response-text>",
            "affected_consumers": [
                {"id": "<redacted-response-text>", "current_input": "<redacted-response-text>", "new_input": "<redacted-response-text>"}
            ],
            "tool_sequence": [
                {"tool": "<redacted-response-text>", "arguments": "<redacted-repair-arguments>"},
                {"tool": "<redacted-response-text>", "arguments": "<redacted-repair-arguments>"},
            ],
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("include_tool_rows", [False, True], ids=["conversation", "tool-opt-in"])
async def test_stored_rows_in_the_old_repair_suggestion_shape_still_read(test_client: TestClient, include_tool_rows: bool) -> None:
    """A stored tool row whose validation carries the pre-facts-only suggestion still reads, unchanged.

    No read path re-validates a stored result against the narrowed shadow
    model: the outcome projection decodes the JSON generically and the
    conversation view returns the row's text as stored.
    """
    old_contents: dict[str, dict[str, Any]] = {
        "call_mutate": {
            "success": True,
            "validation": {"is_valid": False, "errors": [], "graph_repair_suggestions": _stored_old_shape_repair_suggestion()},
        },
        "call_reject": {
            "success": False,
            "validation": {
                "is_valid": False,
                "errors": [{"error_code": "plugin_options_invalid", "message": "<redacted-response-text>"}],
                "graph_repair_suggestions": _stored_old_shape_repair_suggestion(),
            },
        },
    }
    seeded = _seed_compose_turn_with_outcomes(test_client, stored_contents=old_contents)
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
        assert {call_id: json.loads(tools[call_id]["content"]) for call_id in old_contents} == old_contents
    else:
        assert tools == {}
