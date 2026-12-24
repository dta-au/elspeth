"""CSV review hints describe authoring intent independent of the provider wire."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner
from elspeth.web.composer.service import ComposerAvailability
from elspeth.web.composer.source_demand import SOURCE_DATA_CONTRACT_USER_TERM, build_source_data_contract_draft
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.tools.wire_projection import decode_wire_arguments, wire_tool_definitions
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, SOURCE_AUTHORING_KEY
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.session_fences import acquire_compose_context, ensure_session_fence
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _composer_service_with_session, _make_settings
from tests.unit.web.composer._hint_selection import one_hint
from tests.unit.web.composer.test_compose_loop_interpretation_review_dispatch import (
    _fake_response_with_tool_call,
    _fake_text_response,
    _ScriptedLLM,
    _state_with_source_data_contract,
    _state_with_source_review,
)
from tests.unit.web.composer.test_fork_repair_suggestion_size import _wire
from tests.unit.web.composer.test_tools import _empty_state, execute_tool

_TOOL = "request_interpretation_review"
_INVENTED_TERM = "staged_csv_term"
_INVENTED_DRAFT = "name\nAda\n"
_CONTRACT_REVIEW = "In observed mode, call request_interpretation_review"
_INVENTED_REVIEW = "Then call request_interpretation_review"
_NAMED_SOURCE_FORM = "affected_node_id='source' (or 'source:<name>' for a named source)"
_REVIEWS = [
    pytest.param(_CONTRACT_REVIEW, "source_data_contract", SOURCE_DATA_CONTRACT_USER_TERM, "source", id="source-data-contract"),
    pytest.param(_INVENTED_REVIEW, "invented_source", _INVENTED_TERM, "source", id="invented-source"),
    pytest.param(_INVENTED_REVIEW, "invented_source", _INVENTED_TERM, "orders", id="invented-named-source"),
]
_DIALECTS = [ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT]


def _csv_hint(prefix: str) -> str:
    result = execute_tool(
        "get_plugin_schema", {"plugin_type": "source", "name": "csv"}, _empty_state(), create_catalog_service(), validate_arguments=True
    )
    assert result.success
    card = _wire("get_plugin_schema", result)["data"]
    return one_hint(card["composer_hints"], prefix)["text"]


def _component_id(source_key: str) -> str:
    return "source" if source_key == "source" else f"source:{source_key}"


def _review_arguments(kind: str, term: str, source_key: str = "source") -> dict[str, str]:
    return {"affected_node_id": _component_id(source_key), "kind": kind, "user_term": term}


def _wire_arguments(dialect: ToolContractDialect, semantic: dict[str, str]) -> dict[str, str | None]:
    [definition] = [tool["function"] for tool in wire_tool_definitions(dialect) if tool["function"]["name"] == _TOOL]
    draft_required = "llm_draft" in definition["parameters"]["required"]
    assert draft_required is (dialect is ToolContractDialect.OPENAI_STRICT)
    wire: dict[str, str | None] = dict(semantic)
    if draft_required:
        wire["llm_draft"] = None
    return wire


def _assert_hint_intent(prefix: str, kind: str) -> None:
    hint = _csv_hint(prefix)
    assert "omit llm_draft" not in hint
    assert "let the server supply the draft" in hint
    assert "request_interpretation_review" in hint
    assert "affected_node_id='source'" in hint
    assert f"kind='{kind}'" in hint
    if kind == "source_data_contract":
        assert f"user_term='{SOURCE_DATA_CONTRACT_USER_TERM}'" in hint
    else:
        assert "the staged source's exact user_term" in hint


@pytest.mark.parametrize("prefix", [_CONTRACT_REVIEW, _INVENTED_REVIEW], ids=["source-data-contract", "invented-source"])
def test_csv_review_hints_give_the_named_source_target(prefix: str) -> None:
    """Both review hints give the named-source form the review tool's contract states."""
    [definition] = [tool for tool in get_tool_definitions() if tool["name"] == _TOOL]
    assert "'source:<name>'" in definition["parameters"]["properties"]["affected_node_id"]["description"]
    assert _NAMED_SOURCE_FORM in _csv_hint(prefix)


@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize(("prefix", "kind", "term", "source_key"), _REVIEWS)
def test_csv_hint_intent_has_a_wire_conformant_call(
    dialect: ToolContractDialect, prefix: str, kind: str, term: str, source_key: str
) -> None:
    semantic = _review_arguments(kind, term, source_key)
    wire = _wire_arguments(dialect, semantic)
    decoded = decode_wire_arguments(_TOOL, dialect, wire)
    assert decoded.wire_conformant is True
    assert decoded.semantic == semantic
    assert "llm_draft" not in decoded.semantic

    # The retired hint directed omission regardless of which tool definition the provider saw.
    old_instruction = decode_wire_arguments(_TOOL, ToolContractDialect.OPENAI_STRICT, semantic)
    assert old_instruction.wire_conformant is False
    assert old_instruction.semantic == semantic
    _assert_hint_intent(prefix, kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize(("prefix", "kind", "term", "source_key"), _REVIEWS)
async def test_csv_hint_call_creates_pending_review_with_server_draft(
    dialect: ToolContractDialect, prefix: str, kind: str, term: str, source_key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = "openrouter/deepseek/deepseek-v4.1-flash" if dialect is ToolContractDialect.OPENAI_STRICT else "gpt-5.5"
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, model=model, provider="test"),
    )
    monkeypatch.setattr(AdvisorCheckpointOwner, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    composer, session_id = _composer_service_with_session(create_catalog_service(), _make_settings(composer_model=model, data_dir=tmp_path))
    assert composer._planner_dialect is dialect
    sessions = composer._require_sessions_service()
    session_uuid = UUID(session_id)

    path = tmp_path / "rows.csv"
    if kind == "source_data_contract":
        state = _state_with_source_data_contract(path)
        expected_draft = build_source_data_contract_draft(["colour"], ("colour",))
    else:
        path.write_text(_INVENTED_DRAFT, encoding="utf-8")
        template = _state_with_source_review()
        source = template.sources["source"]
        options = {
            "path": str(path),
            "schema": {"mode": "observed"},
            SOURCE_AUTHORING_KEY: {
                "modality": "llm_generated",
                "content_hash": hashlib.sha256(_INVENTED_DRAFT.encode()).hexdigest(),
                "review_event_id": None,
                "resolved_kind": None,
            },
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": f"source_review:{term}",
                    "kind": kind,
                    "user_term": term,
                    "status": "pending",
                    "draft": _INVENTED_DRAFT,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        }
        state = replace(template, sources={source_key: replace(source, options=options)})
        expected_draft = _INVENTED_DRAFT

    snapshot = state.to_dict()
    saved = await sessions.save_composition_state(
        session_uuid,
        CompositionStateData(sources=snapshot["sources"], nodes=snapshot["nodes"], metadata_=snapshot["metadata"], is_valid=True),
        provenance="tool_call",
    )
    wire = _wire_arguments(dialect, _review_arguments(kind, term, source_key))
    call_id = "csv_review"
    script = _ScriptedLLM(
        [
            _fake_response_with_tool_call(tool_call_id=call_id, tool_name=_TOOL, arguments=wire, response_model=model),
            _fake_text_response("The review is ready."),
        ]
    )
    monkeypatch.setattr(composer._provider_gateway, "_call_llm", script)
    ensure_session_fence(sessions._engine, session_uuid, owner_instance_id=sessions.session_operation_owner_instance_id)
    async with acquire_compose_context(sessions, session_uuid) as context:
        result = await composer._run_one_turn_for_test(
            session_id=session_id,
            current_state_id=str(saved.id),
            initial_state=state,
            message="Show me the CSV source review.",
            session_operation_context=context,
        )

    [sent] = [tool["function"] for tool in script.tools[0] if tool["function"]["name"] == _TOOL]
    assert ("llm_draft" in sent["parameters"]["required"]) is (dialect is ToolContractDialect.OPENAI_STRICT)
    [invocation] = [item for item in result.tool_invocations if item.tool_call_id == call_id]
    assert invocation.status.value == "success", result.tool_outcomes
    assert invocation.wire_conformant is True
    [event] = [item for item in await sessions.list_interpretation_events(session_uuid, status="pending") if item.tool_call_id == call_id]
    assert (event.affected_node_id, event.kind.value, event.user_term) == (_component_id(source_key), kind, term)
    assert event.llm_draft == expected_draft
    _assert_hint_intent(prefix, kind)
