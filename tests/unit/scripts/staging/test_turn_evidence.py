"""Per-turn provider, tool, time and history-shedding figures read from the audit-grade messages view."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from scripts.staging.opslib import OperationFailed
from scripts.staging.turn_evidence import operation_rows, shed_state, shed_this_turn, turn_evidence

from tests.fixtures.listed_tool_invocation import listed_tool_row

OP = "op-1"


def call(started: str, finished: str, latency: int, *, status: str = "success", shed: list[int] | None = None) -> dict[str, Any]:
    budget = None
    if shed is not None:
        budget = {
            "shed_history_indices": shed,
            "stubbed_tool_call_ids": [],
            "shed_hatch_event_indices": [],
            "request_wire_bytes": 1000,
            "estimated_tokens_before": 400,
            "over_estimate": False,
        }
    return {
        "_kind": "llm_call_audit",
        "call": {"status": status, "latency_ms": latency, "started_at": started, "finished_at": finished, "context_budget": budget},
    }


def tool(name: str, outcome: str | None, *, ordinal: int = 1) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": f"{name}-{ordinal}", "type": "function", "function": {"name": name, "arguments": "{}"}}
    if outcome is not None:
        entry["outcome"] = outcome
    return entry


def rows(*audit: dict[str, Any], tools: list[dict[str, Any]] | None = None, operation: str = OP) -> list[dict[str, Any]]:
    result = [{"role": "user", "operation_id": operation, "tool_calls": None, "created_at": "2026-01-01T00:00:00+00:00"}]
    if tools:
        result.append({"role": "assistant", "operation_id": None, "tool_calls": tools, "created_at": "2026-01-01T00:00:01+00:00"})
    result.append({"role": "audit", "operation_id": None, "tool_calls": list(audit), "created_at": "2026-01-01T00:00:10+00:00"})
    return result


def test_a_turn_is_its_stamped_user_row_and_the_unstamped_rows_after_it_up_to_the_next_turn() -> None:
    # As the live server: only the user row that opened a turn carries its operation id.
    before = [{"role": "user", "operation_id": "op-0", "n": 0}, {"role": "audit", "operation_id": None, "n": 1}]
    turn = [
        {"role": "user", "operation_id": OP, "n": 2},
        {"role": "assistant", "operation_id": None, "n": 3},
        {"role": "user", "operation_id": None, "n": 4},  # a backend control event opens no turn
        {"role": "audit", "operation_id": None, "n": 5},
    ]
    after = [{"role": "user", "operation_id": "op-2", "n": 6}, {"role": "audit", "operation_id": None, "n": 7}]
    assert [row["n"] for row in operation_rows([*before, *turn, *after], OP)] == [2, 3, 4, 5]
    assert operation_rows([*before, *after], OP) == []
    assert [row["n"] for row in operation_rows(turn, OP)] == [2, 3, 4, 5]


def test_provider_time_is_the_union_of_call_intervals_and_server_time_the_rest_of_the_span() -> None:
    evidence = turn_evidence(
        rows(
            call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:04+00:00", 3000),
            call("2026-01-01T00:00:03+00:00", "2026-01-01T00:00:05+00:00", 2000),
        ),
        OP,
        shed_before=None,
    )
    assert evidence["span_ms"] == 10_000
    assert evidence["provider_busy_ms"] == 4000
    assert evidence["provider_latency_ms_sum"] == 5000
    assert evidence["server_ms"] == 6000
    assert evidence["provider_calls"] == 2


def test_a_call_finishing_after_the_last_row_extends_the_span() -> None:
    evidence = turn_evidence(rows(call("2026-01-01T00:00:08+00:00", "2026-01-01T00:00:12+00:00", 4000)), OP, shed_before=None)
    assert evidence["span_ms"] == 12_000
    assert evidence["server_ms"] == 8000


def test_a_span_shorter_than_provider_time_gives_no_server_time_rather_than_a_negative_one() -> None:
    # The call began 30 s before the turn's first stored row, so the stored span cannot contain it.
    evidence = turn_evidence(rows(call("2025-12-31T23:59:30+00:00", "2026-01-01T00:00:02+00:00", 32_000)), OP, shed_before=None)
    assert evidence["span_ms"] == 10_000
    assert evidence["provider_busy_ms"] == 32_000
    assert evidence["server_ms"] is None


def test_untimed_calls_leave_the_figures_unavailable_rather_than_estimated() -> None:
    untimed = {"_kind": "llm_call_audit", "call": {"status": "timeout", "latency_ms": None}}
    evidence = turn_evidence(rows(untimed), OP, shed_before=None)
    assert evidence["provider_busy_ms"] is None
    assert evidence["provider_latency_ms_sum"] is None
    assert evidence["server_ms"] is None
    assert evidence["successful_provider_calls"] == 0
    assert evidence["failed_provider_statuses"] == ["timeout"]


def test_tools_are_counted_by_name_and_server_stamped_outcome() -> None:
    evidence = turn_evidence(
        rows(
            tools=[
                tool("inspect_prompt_targets", "completed"),
                tool("change_substring", "rejected"),
                tool("change_substring", "applied", ordinal=2),
                tool("upsert_node", None),
            ]
        ),
        OP,
        shed_before=None,
    )
    assert evidence["tool_calls"] == 4
    assert evidence["tool_calls_by_name"] == {"change_substring": 2, "inspect_prompt_targets": 1, "upsert_node": 1}
    assert evidence["tool_outcomes"]["change_substring"] == {"applied": 1, "rejected": 1}
    assert evidence["tool_outcomes"]["upsert_node"] == {"unstamped": 1}


def test_only_the_operations_own_rows_count() -> None:
    other = rows(
        call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000), tools=[tool("set_pipeline", "applied")], operation="op-0"
    )
    evidence = turn_evidence([*other, *rows(call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000))], OP, shed_before=None)
    assert evidence["provider_calls"] == 1
    assert evidence["tool_calls_by_name"] == {}


def test_history_shed_in_the_turn_is_reported_with_what_was_newly_shed() -> None:
    evidence = turn_evidence(
        rows(call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000, shed=[0, 1, 2])), OP, shed_before=[0, 1]
    )
    assert shed_this_turn(evidence)
    assert evidence["history"]["newly_shed_history"] == [2]
    assert evidence["history"]["shed_history_after"] == [0, 1, 2]
    assert evidence["history"]["max_shed_history_messages"] == 3
    unshed = turn_evidence(rows(call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000, shed=[])), OP, shed_before=None)
    assert not shed_this_turn(unshed)
    assert unshed["budgeted_provider_calls"] == 1


def test_shed_state_reads_the_newest_budgeted_call_and_skips_unbudgeted_ones() -> None:
    history = [
        *rows(call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000, shed=[3]), operation="op-0"),
        *rows(call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000), operation="op-1"),
    ]
    assert shed_state(history) == [3]
    assert shed_state(rows()) is None


# ── sanitised per-call telemetry, end reviews and tool time ───────────────


def full_call() -> dict[str, Any]:
    """A provider call carrying every public field, text and identifiers included."""
    return {
        "_kind": "llm_call_audit",
        "call": {
            "call_id": "call-secret-id",
            "provider_request_id": "req_123",
            "messages_hash": "a" * 64,
            "error_message": "the prompt said: classify the patient",
            "status": "success",
            "finish_reason": "tool_calls",
            "prompt_tokens": 238_385,
            "completion_tokens": 5165,
            "total_tokens": 243_550,
            "cached_prompt_tokens": None,
            "latency_ms": 47_340,
            "provider_cost": 0.58,
            "model_requested": "openai/sonnet",
            "model_returned": "https://models.invalid/sonnet",
            "pricing_model": "/srv/models/pricing.json",
            "error_class": "a reply with spaces is not a token",
            "started_at": "2026-01-01T00:00:01+00:00",
            "finished_at": "2026-01-01T00:00:04+00:00",
            "request_byte_split": {"message_bytes": [146_288, 12], "tools_bytes": 79_078, "total_bytes": 808_785, "raw": "x"},
            "context_budget": {
                "authored_bytes": 296_976,
                "estimated_tokens_before": 637_608,
                "authored_refuted": False,
                "anchor_status": "no_previous_call",
                "bytes_per_token": "3.0",
                "shed_history_indices": [0, 2],
                "stubbed_tool_call_ids": ["call_a", "call_b", "call_c"],
                "shed_hatch_event_indices": [],
                "request_wire_bytes": 815_782,
            },
        },
    }


def test_each_call_keeps_usage_bytes_and_budget_figures_and_no_text_or_identifiers() -> None:
    evidence = turn_evidence(rows(full_call()), OP, shed_before=None)
    (record,) = evidence["calls"]
    assert record["prompt_tokens"] == 238_385
    assert record["finish_reason"] == "tool_calls"
    assert record["model_requested"] == "openai/sonnet"
    assert record["cached_prompt_tokens"] is None
    assert record["reasoning_tokens"] is None  # absent fields are listed as null
    # A URL, a path and free text are dropped; identifiers and hashes are never copied.
    for kept_out in (
        "model_returned",
        "pricing_model",
        "error_class",
        "call_id",
        "provider_request_id",
        "messages_hash",
        "error_message",
        "started_at",
        "finished_at",
    ):
        assert kept_out not in record
    assert record["request_byte_split"] == {"message_bytes": [146_288, 12], "tools_bytes": 79_078, "total_bytes": 808_785}
    budget = record["context_budget"]
    assert budget["authored_bytes"] == 296_976
    assert budget["authored_refuted"] is False
    assert budget["shed_history_indices"] == [0, 2]
    assert budget["stubbed_tool_call_count"] == 3
    assert "stubbed_tool_call_ids" not in budget
    assert "anchor_status" not in budget
    assert "bytes_per_token" not in budget
    assert "call_a" not in repr(evidence)


def test_end_reviews_are_the_end_phase_checkpoint_records_reduced_to_their_verdicts() -> None:
    def review(phase: str, verdict: str, publication: str | None) -> dict[str, Any]:
        return {
            "_kind": "advisor_checkpoint_pass_audit",
            "pass": {
                "phase": phase,
                "verdict": verdict,
                "publication_verdict": publication,
                "source": "model",
                "findings_hash": "f" * 64,
                "publication_binding": "binding-secret",
            },
        }

    evidence = turn_evidence(
        rows(review("start", "clean", None), review("end", "flagged", "ADMIT"), review("end", "clean", "ADMIT")), OP, shed_before=None
    )
    assert evidence["end_reviews"] == [
        {"phase": "end", "verdict": "flagged", "publication_verdict": "ADMIT", "source": "model"},
        {"phase": "end", "verdict": "clean", "publication_verdict": "ADMIT", "source": "model"},
    ]
    assert "binding-secret" not in repr(evidence)


def tool_row(*, latency: int) -> dict[str, Any]:
    return listed_tool_row(
        "upsert_node-1",
        "upsert_node",
        {
            "id": "step",
            "node_type": "transform",
            "description": "argument text",
            "plugin": "passthrough",
            "input": "raw",
            "on_success": "out",
            "on_error": "discard",
            "options": {},
        },
        timing=(datetime.fromisoformat("2026-01-01T00:00:05+00:00"), datetime.fromisoformat("2026-01-01T00:00:07+00:00"), latency),
    )


@pytest.mark.parametrize("conflict", ["other_call", "other_name", "duplicate_result", "duplicate_call"])
def test_turn_refuses_timing_that_does_not_match_one_assistant_call(conflict: str) -> None:
    requested = tool("upsert_node", "applied")
    timed = tool_row(latency=1999)
    calls = [requested]
    results = [timed]
    if conflict == "other_call":
        calls = [tool("remove_node", "applied")]
    elif conflict == "other_name":
        requested["function"]["name"] = "remove_node"
    elif conflict == "duplicate_result":
        calls.append(tool("remove_node", "applied"))
        results.append(timed)
    else:
        calls.append(requested)
    turn = rows(tools=calls)
    turn[2:2] = results
    with pytest.raises(OperationFailed) as caught:
        turn_evidence(turn, OP, shed_before=None)
    assert "upsert_node-1" not in str(caught.value)


@pytest.mark.parametrize("latency", [2000, 1999])
def test_timed_tool_rows_give_tool_time_and_the_server_time_outside_provider_and_tool_calls(latency: int) -> None:
    turn = rows(call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:04+00:00", 3000), tools=[tool("upsert_node", "applied")])
    turn.insert(2, tool_row(latency=latency))
    evidence = turn_evidence(turn, OP, shed_before=None)
    assert evidence["tool_timings"] == [{"tool": "upsert_node", "status": "success", "latency_ms": latency}]
    assert evidence["tool_timings_complete"] is True
    assert evidence["tool_busy_ms"] == 2000
    # span 10 s - provider 3 s - tool 2 s
    assert evidence["server_ms_outside_provider_and_tools"] == 5000
    assert evidence["server_ms"] == 7000
    assert "argument text" not in repr(evidence)
    assert "result text" not in repr(evidence)
    assert "arguments_canonical" not in repr(evidence)
    assert "result_canonical" not in repr(evidence)


@pytest.mark.parametrize("primary_row", [False, True], ids=["no-row", "primary-row"])
def test_a_tool_call_without_a_timed_record_leaves_tool_time_unknown_rather_than_zero(primary_row: bool) -> None:
    # Two calls, one timed record: the primary tool row of the other carries no timing.
    turn = rows(
        call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:04+00:00", 3000),
        tools=[tool("upsert_node", "applied"), tool("remove_node", "applied")],
    )
    turn.insert(2, tool_row(latency=1999))
    if primary_row:
        turn.insert(3, {"role": "tool", "tool_call_id": "remove_node-1", "operation_id": None, "tool_calls": None})
    evidence = turn_evidence(turn, OP, shed_before=None)
    assert evidence["tool_timings"] == [{"tool": "upsert_node", "status": "success", "latency_ms": 1999}]
    assert evidence["tool_timings_complete"] is False
    assert evidence["tool_busy_ms"] is None
    assert evidence["server_ms_outside_provider_and_tools"] is None
    assert evidence["server_ms"] == 7000


@pytest.mark.parametrize(
    "corruption",
    [
        "missing_display",
        "missing_latency",
        "bool_latency",
        "negative_latency",
        "null_start",
        "bad_finish",
        "naive_start",
        "reversed_interval",
        "bad_status",
        "changed_arguments",
        "wrong_call",
        "multiple_claims",
        "missing_record",
    ],
)
def test_malformed_claimed_invocation_refuses_turn_timing_without_echoing_values(corruption: str) -> None:
    turn = rows(tools=[tool("upsert_node", "applied")])
    row = tool_row(latency=1999)
    turn.insert(2, row)
    envelope = row["tool_calls"][0]
    invocation = envelope["invocation"]
    canary = "unexpected-record-value"
    if corruption == "missing_display":
        del invocation["display_result_variant"]
    elif corruption == "missing_latency":
        del invocation["latency_ms"]
    elif corruption == "bool_latency":
        invocation["latency_ms"] = True
    elif corruption == "negative_latency":
        invocation["latency_ms"] = -1
    elif corruption == "null_start":
        invocation["started_at"] = None
    elif corruption == "bad_finish":
        invocation["finished_at"] = canary
    elif corruption == "naive_start":
        invocation["started_at"] = "2026-01-01T00:00:05"
    elif corruption == "reversed_interval":
        invocation["started_at"] = "2026-01-01T00:00:08+00:00"
    elif corruption == "bad_status":
        invocation["status"] = canary
    elif corruption == "changed_arguments":
        invocation["arguments_canonical"] = canary
    elif corruption == "wrong_call":
        invocation["tool_call_id"] = canary
    elif corruption == "multiple_claims":
        row["tool_calls"].append(envelope)
    else:
        del envelope["invocation"]
    with pytest.raises(OperationFailed) as caught:
        turn_evidence(turn, OP, shed_before=None)
    message = str(caught.value)
    assert message and canary not in message
    assert "argument text" not in message and "result text" not in message


def test_a_turns_output_tokens_are_the_sum_of_its_calls_completion_tokens() -> None:
    first = call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000)
    second = call("2026-01-01T00:00:03+00:00", "2026-01-01T00:00:04+00:00", 1000)
    first["call"]["completion_tokens"] = 1200
    second["call"]["completion_tokens"] = 34
    evidence = turn_evidence(rows(first, second), OP, shed_before=None)
    assert evidence["completion_tokens"] == 1234
    assert evidence["calls_without_completion_tokens"] == 0
    # Each call's own count is still kept in ``calls``.
    assert [item["completion_tokens"] for item in evidence["calls"]] == [1200, 34]


def test_a_call_without_a_completion_count_leaves_the_turns_output_tokens_unknown_rather_than_short() -> None:
    first = call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000)
    second = call("2026-01-01T00:00:03+00:00", "2026-01-01T00:00:04+00:00", 1000, status="error")
    first["call"]["completion_tokens"] = 1200
    second["call"]["completion_tokens"] = None
    evidence = turn_evidence(rows(first, second), OP, shed_before=None)
    assert evidence["completion_tokens"] is None
    assert evidence["calls_without_completion_tokens"] == 1
    assert turn_evidence(rows(), OP, shed_before=None)["completion_tokens"] == 0


def test_a_turns_output_tokens_are_split_by_the_model_each_call_requested() -> None:
    planner = call("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00", 1000)
    advisor = call("2026-01-01T00:00:03+00:00", "2026-01-01T00:00:04+00:00", 1000)
    again = call("2026-01-01T00:00:05+00:00", "2026-01-01T00:00:06+00:00", 1000)
    unsafe = call("2026-01-01T00:00:07+00:00", "2026-01-01T00:00:08+00:00", 1000)
    for row, model, count in ((planner, "openai/gpt-5.5", 300), (advisor, "anthropic/claude-sonnet-4-6", 40), (again, "openai/gpt-5.5", 5)):
        row["call"]["model_requested"], row["call"]["completion_tokens"] = model, count
    # A model label that is not a safe token (a URL) is not kept, so its tokens are in the total only.
    unsafe["call"]["model_requested"], unsafe["call"]["completion_tokens"] = "https://models.invalid/x", 7
    evidence = turn_evidence(rows(planner, advisor, again, unsafe), OP, shed_before=None)
    assert evidence["completion_tokens"] == 352
    assert evidence["completion_tokens_by_model"] == {"anthropic/claude-sonnet-4-6": 40, "openai/gpt-5.5": 305}
