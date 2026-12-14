"""Delivery routes send plugin hint text without the stored hint object."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import litellm
import pytest
from pydantic import JsonValue
from typer.testing import CliRunner

from elspeth.composer_mcp.server import create_server
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer import hint_projection
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory, AdvisorTranscriptOwner
from elspeth.web.composer.tools import ToolContext
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.dependencies import create_catalog_service
from tests.helpers.advisor_review import _TRANSCRIPT_HEADER, _section
from tests.helpers.session_fences import make_compose_context
from tests.unit.composer_mcp.test_call_tool_audit import _call_handler
from tests.unit.web.composer._helpers import (
    _composer_service_with_session,
    _empty_state,
    _make_settings,
)
from tests.unit.web.composer.test_advisor_transcript import _row
from tests.unit.web.composer.test_compose_loop_context_budget import _RecordingProvider
from tests.unit.web.composer.test_compose_loop_llm_audit import _make_llm_response as _make_raw_llm_response
from tests.unit.web.composer.test_pipeline_planner import (
    _hatch_visible_events,
    _invalid_pipeline,
    _pipeline,
    _plan,
    _response_with_call_id,
    _ScriptedCompletion,
)

_ASSISTANCE = "get_plugin_assistance"
_ASSISTANCE_ARGS = {"plugin_type": "source", "plugin_name": "csv"}
_ASSISTANCE_CALL = "csv-assistance"
_HATCH_MODEL = "openrouter/advisor-under-test"


def _objects(value: JsonValue) -> Iterator[dict[str, JsonValue]]:
    if type(value) is dict:
        yield value
        for child in value.values():
            yield from _objects(child)
    elif type(value) is list:
        for child in value:
            yield from _objects(child)


def _assert_plain_hints(payload: JsonValue) -> None:
    hint_lists = [obj["composer_hints"] for obj in _objects(payload) if "composer_hints" in obj]
    assert any(hint_lists), "the delivered payload must include nonempty composer_hints"
    for hints in hint_lists:
        assert type(hints) is list
        assert all({"text", "requires_tools"}.isdisjoint(obj) for obj in _objects(hints)), "stored hint metadata reached delivery"
        assert all(type(hint) is str for hint in hints)


def _assert_csv_assistance(records: list[dict[str, Any]]) -> None:
    payloads = [json.loads(record["content"]) for record in records if record["role"] == "tool"]
    (assistance,) = [
        payload
        for payload in payloads
        if type(payload) is dict and type(payload.get("data")) is dict and payload["data"].get("plugin_name") == "csv"
    ]
    assert assistance["success"] is True
    assert assistance["data"]["composer_hints"]
    _assert_plain_hints(payloads)


@pytest.mark.asyncio
async def test_web_loop_and_advisor_deliver_plain_hints_to_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings()
    service, session_id = _composer_service_with_session(create_catalog_service(), settings)
    provider = _RecordingProvider(
        _make_raw_llm_response(tool_calls=[{"id": _ASSISTANCE_CALL, "name": _ASSISTANCE, "arguments": _ASSISTANCE_ARGS}]),
        _make_raw_llm_response(content="CSV guidance is available."),
        _make_raw_llm_response(
            content=json.dumps(
                {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "", "note": None, "publication_verdict": "ADMIT"}
            )
        ),
    )

    monkeypatch.setattr(litellm, "acompletion", provider.complete)
    await service.compose("Describe the CSV source.", [], _empty_state(), session_id=session_id)

    first, reply, advisor = provider.requests
    assert first["model"] == reply["model"] != advisor["model"] == settings.composer_advisor_model
    _assert_csv_assistance(reply["messages"])
    (advisor_input,) = (message["content"] for message in advisor["messages"] if message["role"] == "user")
    transcript = json.loads(_section(advisor_input, _TRANSCRIPT_HEADER))
    _assert_csv_assistance(transcript["events"])


@pytest.mark.parametrize(
    ("writer", "foreign_binding", "availability"),
    [
        ("compose_loop", True, "unavailable_original_session_or_operation_binding"),
        ("session_fork", False, "unavailable_writer_custody"),
    ],
    ids=["fork", "writer-gap"],
)
def test_advisor_checks_display_hash_even_without_selected_result_custody(writer, foreign_binding, availability) -> None:
    session_id = uuid4()
    source_session_id = uuid4() if foreign_binding else session_id
    arguments = json.dumps(_ASSISTANCE_ARGS)
    display = '{"success":true}'
    assistant = _row(
        session_id,
        "assistant",
        "Checking the catalog",
        sequence_no=1,
        tool_calls=[{"id": _ASSISTANCE_CALL, "type": "function", "function": {"name": _ASSISTANCE, "arguments": arguments}}],
    )
    companion = VisibleToolEvent.capture(
        context=make_compose_context(str(source_session_id)),
        request_id=None,
        tool_call_id=_ASSISTANCE_CALL,
        tool_name=_ASSISTANCE,
        received_arguments=arguments,
        effective_arguments=arguments,
        selected_result=display,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments=arguments,
        display_result=display,
    ).with_parent(str(assistant.id))
    tool = _row(
        session_id,
        "tool",
        display,
        sequence_no=2,
        writer=writer,
        tool_call_id=_ASSISTANCE_CALL,
        parent_assistant_id=assistant.id,
        tool_calls=[companion.to_envelope()],
    )
    current = _row(session_id, "user", "Continue", sequence_no=3, writer="route_user_message")

    def history(row):
        return AdvisorTranscriptHistory.from_records(
            session_id=str(session_id),
            actor_user_id="alice",
            current_request_id=str(current.id),
            request=current.content,
            records=(assistant, row, current),
        )

    transcript = AdvisorTranscriptOwner(request=current.content, history=history(tool)).snapshot()
    (event,) = (entry for entry in json.loads(transcript.provider_json)["events"] if entry["role"] == "tool")
    assert event["visible_event_availability"] == availability
    assert event["content"] == display
    assert "selected_variant" not in event
    with pytest.raises(AuditIntegrityError, match="Visible tool event differs from its recorded display row"):
        history(replace(tool, content='{"success":false}'))


@pytest.mark.asyncio
@pytest.mark.parametrize("senior_hatch", [False, True], ids=["planner", "senior-hatch"])
async def test_planning_delivers_plain_hints_to_the_sdk(tmp_path: Path, tool_context: ToolContext, senior_hatch: bool) -> None:
    responses = [_response_with_call_id(_ASSISTANCE_CALL, _ASSISTANCE, _ASSISTANCE_ARGS)]
    overrides: dict[str, object] = {}
    if senior_hatch:
        invalid = {"pipeline": _invalid_pipeline(tmp_path)}
        responses.extend(
            [
                _response_with_call_id("first-rejection", "emit_pipeline_proposal", invalid),
                _response_with_call_id("second-rejection", "emit_pipeline_proposal", invalid),
            ]
        )
        overrides = {
            "escape_hatch_model": _HATCH_MODEL,
            "escape_hatch_provider": "openrouter",
            "escape_hatch_tool_contract_dialect": ToolContractDialect.OPENAI_STRICT,
        }
    responses.append(_response_with_call_id("final-proposal", "emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)}))
    completion = _ScriptedCompletion(*responses)

    # _plan patches the physical litellm.acompletion boundary and keeps the
    # actual planner, request preparation, and hatch handoff in the call path.
    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, repair_budget=1, model_overrides=overrides)

    assert len(completion.requests) == len(responses)
    request = completion.requests[-1]
    assert (request["model"] == _HATCH_MODEL) is senior_hatch
    records = _hatch_visible_events(request) if senior_hatch else request["messages"]
    _assert_csv_assistance(records)


@pytest.mark.parametrize("command", [("list",), ("inspect", "source", "csv")], ids=["list", "inspect"])
def test_cli_json_delivers_plain_hints(command: tuple[str, ...]) -> None:
    from elspeth.cli import app

    result = CliRunner().invoke(app, ["plugins", *command, "--format", "json"])

    assert result.exit_code == 0, result.output
    _assert_plain_hints(json.loads(result.stdout))


async def _mcp_payload(tmp_path: Path, tool: str, arguments: dict[str, str]) -> dict[str, Any]:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    # The request handler calls the real _dispatch_tool and projects its result.
    response = await _call_handler(server.request_handlers, tool, arguments)
    assert not response.root.isError, response.root.content
    payload = json.loads(response.root.content[0].text)
    assert payload["success"] is True
    return payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_sources", {}),
        ("list_sinks", {}),
        ("list_transforms", {}),
        ("get_plugin_schema", {"plugin_type": "source", "name": "csv"}),
        (_ASSISTANCE, _ASSISTANCE_ARGS),
    ],
    ids=["list-sources", "list-sinks", "list-transforms", "schema", "assistance"],
)
async def test_mcp_delivers_plain_hints(tmp_path: Path, tool: str, arguments: dict[str, str]) -> None:
    payload = await _mcp_payload(tmp_path, tool, arguments)
    if tool == "list_transforms":
        # The transform selection index has entries but carries no hints.
        assert payload["data"]["available"]
        assert all("composer_hints" not in obj for obj in _objects(payload))
    else:
        _assert_plain_hints(payload)


@pytest.mark.asyncio
async def test_mcp_projection_control_rejects_a_delivered_hint_object(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def leave_result_unprojected(result: JsonValue, _offered: frozenset[str], _name: str, _variant: ToolResultVariant) -> JsonValue:
        return result

    monkeypatch.setattr(hint_projection, "project_wire_result", leave_result_unprojected)
    payload = await _mcp_payload(tmp_path, _ASSISTANCE, _ASSISTANCE_ARGS)

    assert {"text", "requires_tools"} <= payload["data"]["composer_hints"][0].keys()
    with pytest.raises(AssertionError, match="stored hint metadata reached delivery"):
        _assert_plain_hints(payload)
