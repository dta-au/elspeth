from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from evals.lib.battery_capture import (
    INSTRUMENT_KEYS,
    CaptureError,
    Instrument,
    assistant_turns,
    llm_calls,
    load_capture,
    parse_instrument,
    planner_attempts,
    tool_outcomes,
    tool_rows,
)
from evals.lib.battery_scenario import load_scenario

from tests.fixtures.listed_tool_invocation import completed_result, listed_tool_row
from tests.unit.evals.composer_battery import threadgen as tg

FIXTURES = Path(__file__).parent / "fixtures"
REPO = Path(__file__).resolve().parents[4]
PIPELINE = load_scenario(REPO / "evals/composer-battery/scenarios/fork_coalesce/scenario.json").canonical_arguments


def test_ideal_run_parses_into_typed_rows() -> None:
    cap = load_capture(FIXTURES / "run_ideal")
    calls = llm_calls(cap)
    assert [c.status for c in calls] == ["success", "success", "success"]
    assert [c.tools_spec_hash is not None for c in calls] == [True, False, True]  # tool, advisor, tool
    turns = assistant_turns(cap)
    assert [len(t.tool_calls) for t in turns] == [3, 1]  # batched discovery, then set_pipeline
    assert turns[1].tool_calls[0].name == "set_pipeline"
    assert planner_attempts(cap) == []
    rows = tool_rows(cap)
    assert len(rows) == 4 and all(r.parent_assistant_id for r in rows)


def test_outcomes_use_the_durable_pair_not_the_stamp() -> None:
    cap = load_capture(FIXTURES / "run_ideal")
    out = tool_outcomes(cap)
    assert out["call_sp"] == "applied"  # composition_state_id set on the tool row
    assert out["call_d1"] == "completed"
    # mutate: strip the state id and give a rejecting content → rejected, regardless of the assistant stamp
    doc = json.loads((FIXTURES / "run_ideal/messages.json").read_text())
    for m in doc:
        if m["role"] == "tool" and m["tool_call_id"] == "call_sp":
            m["composition_state_id"] = None
            m["content"] = json.dumps({"success": False, "error": "rejected"})
        if m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                if tc.get("id") == "call_sp":
                    tc["outcome"] = "applied"  # lying stamp
    cap2 = load_capture(FIXTURES / "run_ideal")
    cap2.messages = doc
    assert tool_outcomes(cap2)["call_sp"] == "rejected"


def test_envelope_cancelled_and_failed_statuses() -> None:
    cap = load_capture(FIXTURES / "run_ideal")
    doc = json.loads((FIXTURES / "run_ideal/messages.json").read_text())
    tool = next(m for m in doc if m["role"] == "tool" and m["tool_call_id"] == "call_sp")
    tool["composition_state_id"] = None
    tool["tool_calls"] = listed_tool_row("call_sp", "set_pipeline", {}, status="cancelled")["tool_calls"]
    cap.messages = doc
    assert tool_outcomes(cap)["call_sp"] == "cancelled"
    tool["tool_calls"] = listed_tool_row("call_sp", "set_pipeline", {}, status="arg_error")["tool_calls"]
    assert tool_outcomes(cap)["call_sp"] == "failed"
    tool["tool_calls"] = listed_tool_row("call_sp", "set_pipeline", PIPELINE)["tool_calls"]
    assert tool_outcomes(cap)["call_sp"] == "applied"


@pytest.mark.parametrize(
    "corruption",
    [
        "missing_display",
        "missing_variant",
        "wrong_variant",
        "partial_authority",
        "changed_arguments",
        "missing_result_reference",
        "mixed_hashes",
        "bool_version",
        "bool_latency",
        "missing_name",
        "invalid_category",
    ],
)
def test_claimed_listing_requires_a_complete_invocation(corruption: str) -> None:
    row = listed_tool_row("sp", "set_pipeline", PIPELINE)
    cap = tg.capture([row], state=None)
    assert tool_outcomes(cap) == {"sp": "applied"}
    invocation = row["tool_calls"][0]["invocation"]
    if corruption == "missing_display":
        del invocation["display_result_variant"]
    elif corruption == "missing_variant":
        del invocation["result_variant"]
    elif corruption == "wrong_variant":
        invocation["result_variant"] = "argument_error"
    elif corruption == "partial_authority":
        del invocation["stored_authority_arguments_hash"]
    elif corruption == "changed_arguments":
        invocation["arguments_canonical"] += " "
    elif corruption == "missing_result_reference":
        invocation["stored_result_hash"] = None
    elif corruption == "mixed_hashes":
        invocation["result_hash"] = invocation["stored_result_hash"]
    elif corruption == "bool_version":
        invocation["version_before"] = True
    elif corruption == "bool_latency":
        invocation["latency_ms"] = True
    elif corruption == "missing_name":
        del invocation["tool_name"]
    else:
        invocation["error_category"] = "unknown"
    assert tool_outcomes(cap) == {"sp": "unknown"}


def test_cancelled_listing_keeps_null_result_reference_without_a_variant() -> None:
    row = listed_tool_row("cancelled", "set_pipeline", {}, status="cancelled")
    cap = tg.capture([row], state=None)
    invocation = row["tool_calls"][0]["invocation"]
    assert invocation["stored_result_hash"] is invocation["result_canonical"] is None
    assert "result_variant" not in invocation
    assert tool_outcomes(cap) == {"cancelled": "cancelled"}
    invocation["result_variant"] = invocation["display_result_variant"]
    assert tool_outcomes(cap) == {"cancelled": "unknown"}


def test_stored_envelope_is_not_a_listed_invocation() -> None:
    from elspeth.web.composer.audit import finish_success
    from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
    from tests.helpers.tool_calls import begin_dispatch

    dispatch = begin_dispatch("mutation", "set_metadata", {"patch": {"name": "Example"}}, version_before=1, actor="composer")
    invocation = finish_success(dispatch, result_payload=completed_result(2), version_after=2)
    content, stored = redacted_tool_invocation_content_and_envelope(invocation)
    row = tg.tool_row(2, "mutation", "as1", content=json.loads(content), envelope=stored)
    assert tool_outcomes(tg.capture([row], state=None)) == {"mutation": "unknown"}


def test_missing_messages_is_a_capture_error(tmp_path: Path) -> None:
    (tmp_path / "meta.json").write_text("{}")
    with pytest.raises(CaptureError):
        load_capture(tmp_path)


def test_non_object_message_elements_are_a_capture_error_not_an_attribute_error(tmp_path: Path) -> None:
    """The element TYPE is part of the contract: every accessor calls ``m.get(...)``, so a list of scalars
    used to escape as an AttributeError through ``path_from_disk`` — which is documented "never raises" and is
    the driver's containment seam and the report's whole-round scoring loop."""
    from evals.lib.battery_score import path_from_disk

    (tmp_path / "meta.json").write_text(json.dumps(tg.meta()))
    (tmp_path / "messages.json").write_text("[1, 2, 3]")
    with pytest.raises(CaptureError, match="must be an object"):
        load_capture(tmp_path)
    assert path_from_disk(tmp_path).excluded == "capture"
    (tmp_path / "messages.json").write_text(json.dumps([tg.user_row(1), "not a row"]))
    with pytest.raises(CaptureError, match="must be an object"):
        load_capture(tmp_path)


def test_instrument_contract_is_closed() -> None:
    assert set(INSTRUMENT_KEYS) == {"truncated", "read_integrity", "http_unrecovered", "auth_failed", "review_rounds_exhausted"}
    good = {"instrument": Instrument(truncated=True).to_dict()}
    assert parse_instrument(good) == Instrument(truncated=True)
    with pytest.raises(CaptureError, match="instrument"):
        parse_instrument({"instrument": {**Instrument().to_dict(), "http_error": "renamed key"}})  # unknown key
    with pytest.raises(CaptureError, match="instrument"):
        parse_instrument({"instrument": {"truncated": False}})  # missing keys
    with pytest.raises(CaptureError, match="instrument"):
        parse_instrument({})  # absent block


def test_tool_outcomes_agree_with_the_server_projection() -> None:
    """Characterization: the offline durable-pair projection must equal
    ``sessions/routes/_helpers.py:_tool_call_outcomes_by_call_id`` over the same rows,
    across applied / rejected / failed / cancelled / lying-stamp shapes."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
    from elspeth.contracts.composer_result_origin import ToolResultVariant
    from elspeth.web.composer.audit import finish_arg_error, finish_cancelled, finish_success
    from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
    from elspeth.web.composer.visible_tool_event import VisibleToolEvent
    from elspeth.web.sessions.protocol import ChatMessageRecord
    from elspeth.web.sessions.routes._helpers import _message_response, _tool_call_outcomes_by_call_id
    from tests.helpers.session_fences import make_compose_context
    from tests.helpers.tool_calls import begin_dispatch

    state_id = uuid4()
    upsert_args = {
        "id": "step",
        "node_type": "transform",
        "plugin": "passthrough",
        "input": "raw",
        "on_success": "out",
        "on_error": "discard",
        "options": {},
    }
    failed_content, failed_envelope = redacted_tool_invocation_content_and_envelope(
        finish_arg_error(
            begin_dispatch("failed", "set_pipeline", {}, version_before=1, actor="composer"),
            error_class="ToolArgumentError",
            error_category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
            error_message="Tool arguments were rejected.",
        )
    )
    cancelled_content, cancelled_envelope = redacted_tool_invocation_content_and_envelope(
        finish_cancelled(
            begin_dispatch("cancelled", "set_pipeline", {}, version_before=1, actor="composer"),
            exc=asyncio.CancelledError(),
        )
    )
    applied_content, applied_envelope = redacted_tool_invocation_content_and_envelope(
        finish_success(
            begin_dispatch("env_applied", "upsert_node", upsert_args, version_before=1, actor="composer"),
            result_payload=completed_result(2),
            version_after=2,
        )
    )
    rows = [
        tg.assistant_row(
            1,
            [
                tg.call("applied_pair", "set_pipeline", {}, stamp="rejected"),
                tg.call("rejected", "set_pipeline", {}),
                tg.call("failed", "set_pipeline", {}),
                tg.call("cancelled", "set_pipeline", {}),
                tg.call("completed", "get_pipeline_state", {}),
                tg.call("env_applied", "upsert_node", upsert_args),
                tg.call("err_cancelled", "set_output", {}),
            ],
        ),
        tg.tool_row(2, "applied_pair", "as1", content=completed_result(2), state_id=str(state_id)),
        tg.tool_row(3, "rejected", "as1", content=completed_result(2, success=False)),
        tg.tool_row(4, "failed", "as1", content=json.loads(failed_content), envelope=failed_envelope),
        tg.tool_row(5, "cancelled", "as1", content=json.loads(cancelled_content), envelope=cancelled_envelope),
        tg.tool_row(6, "completed", "as1", content=completed_result(2)),
        tg.tool_row(7, "env_applied", "as1", content=json.loads(applied_content), envelope=applied_envelope),
        tg.tool_row(8, "err_cancelled", "as1", content=json.loads(cancelled_content)),
    ]
    session_id, parent = uuid4(), uuid4()
    displays = {"failed": failed_content, "cancelled": cancelled_content, "env_applied": applied_content}
    for tool, call in zip(rows[1:], rows[0]["tool_calls"], strict=True):
        call.update(strict_sent=None, wire_conformant=None)
        if call["outcome"] is None:
            del call["outcome"]
        call_id = tool["tool_call_id"]
        if call_id in displays:
            tool["content"] = displays[call_id]
            continue
        event = VisibleToolEvent.capture(
            context=make_compose_context(session_id),
            request_id=None,
            tool_call_id=call_id,
            tool_name=call["function"]["name"],
            received_arguments="{}",
            effective_arguments="{}",
            display_arguments="{}",
            display_result=tool["content"],
            selected_result=None,
            result_variant=ToolResultVariant.SUBSTITUTION if call_id == "err_cancelled" else ToolResultVariant.COMPLETED,
        ).with_parent(str(parent))
        tool["tool_calls"] = [event.to_envelope()]
    records = [
        ChatMessageRecord(
            id=parent if m["role"] == "assistant" else uuid4(),
            session_id=session_id,
            role=m["role"],
            content=m["content"],
            created_at=datetime(2026, 8, 17, tzinfo=UTC),
            writer_principal="compose_loop",
            sequence_no=m["sequence_no"],
            tool_calls=m["tool_calls"],
            composition_state_id=state_id if m.get("composition_state_id") else None,
            tool_call_id=m.get("tool_call_id"),
            parent_assistant_id=parent if m.get("parent_assistant_id") else None,
        )
        for m in rows
    ]
    theirs = {k: v.outcome for k, v in _tool_call_outcomes_by_call_id(records, state_versions_by_id={str(state_id): 2}).items()}
    listed = [_message_response(record).model_dump(mode="json") for record in records]
    rendered = next(m for m in listed if m["tool_call_id"] == "env_applied")["tool_calls"][0]["invocation"]
    stored = applied_envelope["invocation"]
    assert rendered["result_canonical"] != stored["result_canonical"]
    assert rendered["stored_result_hash"] == stored["result_hash"]
    assert "result_hash" not in rendered
    ours = tool_outcomes(tg.capture(listed, state=None, is_valid=None))
    assert (
        ours
        == theirs
        == {
            "applied_pair": "applied",
            "rejected": "rejected",
            "failed": "failed",
            "cancelled": "cancelled",
            "completed": "completed",
            "env_applied": "applied",
            "err_cancelled": "cancelled",
        }
    )


def test_duplicate_durable_rows_do_not_prove_application() -> None:
    rows = [
        tg.assistant_row(1, [tg.call("mutation", "set_pipeline", {})]),
        tg.tool_row(2, "mutation", "as1", state_id="state-2"),
        tg.tool_row(3, "mutation", "as1", content={"success": True}),
    ]
    assert tool_outcomes(tg.capture(rows, state=None))["mutation"] == "unknown"
    assert tool_outcomes(tg.capture(list(reversed(rows)), state=None))["mutation"] == "unknown"
