"""Scorer both-ways, near-miss, cross-class negatives, terminal boundaries, instrument honesty (spec §6)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from evals.lib.battery_capture import Capture, Instrument, tool_outcomes
from evals.lib.battery_scenario import Floor, load_scenario
from evals.lib.battery_score import (
    EXCLUSION_KINDS,
    INSTRUMENT_KINDS,
    MEASUREMENT_KINDS,
    PATH_CLASSES,
    SEVERITY,
    PathScore,
    Score,
    judge,
    path_from_disk,
    score_from_disk,
    score_path,
    score_run,
    write_score,
)

from elspeth.web.composer.tools.discovery import is_mutation_tool
from elspeth.web.composer.visible_tool_event import VISIBLE_TOOL_EVENT_KIND
from tests.fixtures.listed_tool_invocation import listed_tool_row
from tests.unit.evals.composer_battery import threadgen as tg

REPO = Path(__file__).resolve().parents[4]
SC = load_scenario(REPO / "evals/composer-battery/scenarios/fork_coalesce/scenario.json")
ARGS = SC.canonical_arguments

SPEC_MUTATION_VOCAB = {
    "set_pipeline",
    "set_source",
    "set_source_from_blob",
    "set_source_from_blobs",
    "set_output",
    "upsert_node",
    "upsert_edge",
    "patch_source_options",
    "patch_node_options",
    "patch_output_options",
    "remove_node",
    "remove_edge",
    "remove_output",
    "clear_source",
    "splice_transform",
    "set_metadata",
}


def _classes(score: Score) -> list[str]:
    return [d.cls for d in score.deviations]


def _ideal() -> Capture:
    return tg.capture(tg.ideal_thread(ARGS), state=copy.deepcopy(ARGS))


def test_spec_mutation_vocabulary_is_the_registry_mutation_set() -> None:
    assert all(is_mutation_tool(n) for n in SPEC_MUTATION_VOCAB), [n for n in SPEC_MUTATION_VOCAB if not is_mutation_tool(n)]


def test_ideal_thread_at_floor_is_clean_and_optimal() -> None:
    s = score_run(_ideal(), SC)
    assert s.surface_observed == "compose_loop"
    assert (s.tool_bearing_calls, s.advisor_calls, s.other_text_calls, s.audited_provider_calls) == (2, 0, 0, 2)
    assert s.floor == 2 and s.excess == 0
    assert s.deviations == [] and s.green and not s.red and s.is_valid and not s.wrong_shape
    assert s.clean and s.optimal and s.excluded is None
    assert s.tokens == {"prompt": 200, "completion": 20, "cached_prompt": 0, "unknown_calls": 0}
    assert s.cost == pytest.approx(0.02) and s.wall_ms == 6000  # audit rows :02→:03 and :07→:08
    assert s.review_rounds == 0


def test_advisor_bucket_by_model_not_by_null_tools_hash() -> None:
    rows = tg.ideal_thread(ARGS)
    rows.append(tg.audit_row(30, tools=False, model=tg.ADVISOR))
    rows.append(tg.audit_row(31, tools=False, model=tg.COMPOSER))  # a text-only composer call is NOT advisor
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert (s.tool_bearing_calls, s.advisor_calls, s.other_text_calls, s.audited_provider_calls) == (2, 1, 1, 4)
    assert s.optimal  # text-only calls do not count against the floor


def test_repair_fires_on_durable_not_applied_then_retry_and_not_backtrack() -> None:
    rows = tg.ideal_thread(ARGS)
    rows[-2]["tool_calls"][0]["outcome"] = "applied"  # lying stamp on the first attempt
    rows[-1]["composition_state_id"] = None
    rows[-1]["content"] = json.dumps({"success": False, "error": "validation failed", "errors": [{"code": "E_MISSING_SINK"}]})
    rows.append(tg.audit_row(20))
    rows.append(tg.assistant_row(21, [tg.call("sp2", "set_pipeline", ARGS, stamp="applied")]))
    rows.append(tg.tool_row(22, "sp2", "as21", state_id="state-3"))
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert _classes(s) == ["repair"]
    d = s.deviations[0]
    assert d.tool == "set_pipeline" and d.sequence_no == (9, 22) and "E_MISSING_SINK" in d.codes and d.audit_ordinal == 2
    assert s.tool_bearing_calls == 3 and s.excess == 1 and not s.clean and s.green


def test_near_miss_durable_applied_with_lying_rejected_stamp_does_not_repair() -> None:
    rows = tg.ideal_thread(ARGS)
    rows[-2]["tool_calls"][0]["outcome"] = "rejected"  # stamp lies; tool row has composition_state_id
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert s.deviations == [] and s.clean


def test_cancelled_outcome_is_not_applied_so_a_retry_is_a_repair() -> None:
    rows = tg.ideal_thread(ARGS)
    rows[-1]["composition_state_id"] = None
    rows[-1]["tool_calls"] = listed_tool_row("sp", "set_pipeline", ARGS, status="cancelled")["tool_calls"]
    rows.append(tg.audit_row(20))
    rows.append(tg.assistant_row(21, [tg.call("sp2", "set_pipeline", ARGS)]))
    rows.append(tg.tool_row(22, "sp2", "as21", state_id="state-3"))
    assert _classes(score_run(tg.capture(rows, state=ARGS), SC)) == ["repair"]


def test_backtrack_fires_on_wholesale_reset_and_not_repair() -> None:
    rows = tg.ideal_thread(ARGS)  # first set_pipeline applied
    rows.append(tg.audit_row(20))
    rows.append(tg.assistant_row(21, [tg.call("sp2", "set_pipeline", ARGS)]))
    rows.append(tg.tool_row(22, "sp2", "as21", state_id="state-3"))
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert _classes(s) == ["backtrack"] and s.deviations[0].sequence_no == (9, 22)


def test_backtrack_fires_on_remove_after_apply() -> None:
    rows = tg.ideal_thread(ARGS)
    rows.append(tg.audit_row(20))
    rows.append(tg.assistant_row(21, [tg.call("rm", "remove_node", {"node_id": "fork"})]))
    rows.append(tg.tool_row(22, "rm", "as21", state_id="state-3"))
    assert _classes(score_run(tg.capture(rows, state=ARGS), SC)) == ["backtrack"]


def test_excess_discovery_both_ways() -> None:
    p0 = {"plugin_type": "transform", "plugin_name": "p0"}
    rows = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(3, [tg.call("d0", "get_plugin_schema", p0)]),
        tg.tool_row(4, "d0", "as3"),
        tg.audit_row(5),
        tg.assistant_row(6, [tg.call("d0b", "get_plugin_schema", p0)]),
        tg.tool_row(7, "d0b", "as6"),  # second read, no mutation between
        tg.audit_row(8),
        tg.assistant_row(9, [tg.call("sp", "set_pipeline", ARGS)]),
        tg.tool_row(10, "sp", "as9", state_id="state-2"),
    ]
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert _classes(s) == ["excess_discovery"] and s.deviations[0].tool == "get_plugin_schema" and s.deviations[0].sequence_no == (6, 7)
    # a re-read AFTER an applied mutation is not excess_discovery (state may have changed) — but the extra
    # tool-bearing call is still above floor, so it surfaces honestly as unattributed_excess
    rows2 = tg.ideal_thread(ARGS)
    rows2.append(tg.audit_row(30))
    rows2.append(tg.assistant_row(31, [tg.call("st", "get_pipeline_state", {})]))
    rows2.append(tg.tool_row(32, "st", "as31"))
    assert _classes(score_run(tg.capture(rows2, state=ARGS), SC)) == ["unattributed_excess"]


def test_schema_fumble_on_repeated_patch_of_same_target() -> None:
    rows = tg.ideal_thread(ARGS)
    for i, seq in enumerate((20, 23)):
        rows.append(tg.audit_row(seq))
        rows.append(tg.assistant_row(seq + 1, [tg.call(f"pn{i}", "patch_node_options", {"node_id": "fork", "options": {"x": i}})]))
        rows.append(tg.tool_row(seq + 2, f"pn{i}", f"as{seq + 1}", state_id=f"state-{3 + i}"))
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert _classes(s) == ["schema_fumble"] and s.deviations[0].sequence_no == (24, 25)


def test_data_setup_detour_and_rework() -> None:
    rows = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(3, [tg.call("cb", "create_blob", {"filename": "rows.csv", "content": "a,b\n1,2"})]),
        tg.tool_row(4, "cb", "as3", content={"success": True, "blob_id": "b1"}),
    ]
    rows += [
        tg.audit_row(5),
        tg.assistant_row(6, [tg.call("ub", "update_blob", {"blob_id": "b1", "content": "a,b\n1,3"})]),
        tg.tool_row(7, "ub", "as6", content={"success": True}),
    ]
    rows += [tg.audit_row(8), tg.assistant_row(9, [tg.call("sp", "set_pipeline", ARGS)]), tg.tool_row(10, "sp", "as9", state_id="state-2")]
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert _classes(s) == ["data_setup_detour", "data_rework"]
    assert [SEVERITY[c] for c in _classes(s)] == ["soft", "soft"]


def test_wire_blob_inline_ref_is_the_bind_half_of_the_detour() -> None:
    rows = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(3, [tg.call("cb", "create_blob", {"filename": "rows.csv", "content": "a,b\n1,2"})]),
        tg.tool_row(4, "cb", "as3", content={"success": True, "blob_id": "b1"}),
        tg.audit_row(5),
        tg.assistant_row(6, [tg.call("wb", "wire_blob_inline_ref", {"blob_id": "b1", "target": "source.options.path"})]),
        tg.tool_row(7, "wb", "as6", content={"success": True}, state_id="state-2"),
        tg.audit_row(8),
        tg.assistant_row(9, content="I have prepared the inline data."),
    ]
    s = score_run(tg.capture(rows, state=None, is_valid=None), SC)
    # wire_blob_inline_ref (spec §3 data tool) is the BIND half of the create_blob detour: it fires no
    # deviation of its own and never becomes a pipeline first_mut. Since no PIPELINE mutation was ever
    # attempted, the thread still ends in a decline — the same "nothing built" outcome as a pure data-only
    # thread with no passivity phrase (mirrors test_blob_only_thread_still_fires_passivity below).
    assert _classes(s) == ["decline", "data_setup_detour"]
    assert "repair" not in _classes(s) and "backtrack" not in _classes(s)
    assert score_path(tg.capture(rows, state=None, is_valid=None)).schema_read_before_first_mutation is None


def test_blob_only_thread_still_fires_passivity() -> None:
    rows = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(3, [tg.call("cb", "create_blob", {"filename": "rows.csv", "content": "a,b\n1,2"})]),
        tg.tool_row(4, "cb", "as3", content={"success": True, "blob_id": "b1"}),
        tg.audit_row(5, tools=True),
        tg.assistant_row(6, content="I have the data ready. Would you like me to proceed?"),
    ]
    s = score_run(tg.capture(rows, state=None, is_valid=None), SC)
    assert _classes(s) == ["passivity", "data_setup_detour"]


def test_schema_before_first_pipeline_mutation_ignores_a_preceding_data_tool() -> None:
    rows = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(3, [tg.call("cb", "create_blob", {"filename": "rows.csv", "content": "a,b\n1,2"})]),
        tg.tool_row(4, "cb", "as3", content={"success": True, "blob_id": "b1"}),
        tg.audit_row(5),
        tg.assistant_row(6, [tg.call("d0", "get_plugin_schema", {"plugin_type": "source", "plugin_name": "csv"})]),
        tg.tool_row(7, "d0", "as6", content={"success": True, "schema": {}}),
        tg.audit_row(8),
        tg.assistant_row(9, [tg.call("sp", "set_pipeline", ARGS)]),
        tg.tool_row(10, "sp", "as9", content={"success": True}, state_id="state-2"),
    ]
    p = score_path(tg.capture(rows, state=ARGS))
    assert p.schema_read_before_first_mutation is True
    assert _classes(p) == ["data_setup_detour"]


def test_retried_provider_error_counts_but_unrecovered_transport_excludes() -> None:
    rows = tg.ideal_thread(ARGS)
    rows.insert(
        1, tg.audit_row(0, status="api_error", prompt_tokens=None, completion_tokens=None, cost=None, error_class="APIConnectionError")
    )
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert _classes(s) == ["retried_provider_error"] and s.retried_calls == 1 and s.excluded is None
    assert s.tokens["unknown_calls"] == 1 and s.audited_provider_calls == 3
    dead = [tg.user_row(1), tg.audit_row(2, status="timeout", prompt_tokens=None, completion_tokens=None, cost=None)]
    s2 = score_run(tg.capture(dead, state=None, is_valid=None, meta_doc=tg.meta(post_status=500)), SC)
    assert s2.excluded == "transport" and not s2.clean


def test_malformed_output_is_a_hard_deviation_not_an_exclusion() -> None:
    rows = tg.ideal_thread(ARGS)
    rows.insert(2, tg.audit_row(20, status="malformed_response"))
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert _classes(s) == ["malformed_output"] and SEVERITY["malformed_output"] == "hard" and s.excluded is None


def test_surface_honesty_zero_audit_rows_and_planner_rows() -> None:
    empty = tg.capture([tg.user_row(1), tg.assistant_row(2, content="I built it.")], state=ARGS)
    s = score_run(empty, SC)
    assert s.surface_observed == "undetermined" and s.excluded == "surface"
    rows = tg.ideal_thread(ARGS)
    rows.append(tg.audit_row(30, planner_ordinal=1))
    assert score_run(tg.capture(rows, state=ARGS), SC).excluded == "surface"
    rows2 = tg.ideal_thread(ARGS)
    rows2.append(tg.planner_attempt_row(30))
    s3 = score_run(tg.capture(rows2, state=ARGS), SC)
    assert s3.surface_observed == "planner" and s3.excluded == "surface"


def test_truncated_and_read_integrity_and_auth_and_http_come_from_meta() -> None:
    base = tg.ideal_thread(ARGS)

    def excl(**kw):
        return score_run(tg.capture(base, state=ARGS, meta_doc=tg.meta(instrument=Instrument(**kw).to_dict())), SC)

    assert excl(truncated=True).excluded == "truncated"
    assert excl(read_integrity="AuditIntegrityError: seq gap").excluded == "read_integrity"
    assert excl(auth_failed=True).excluded == "auth"
    assert excl(http_unrecovered="GET /messages 502").excluded == "http"
    s = excl(review_rounds_exhausted=True)
    assert s.excluded == "http" and "review rounds" in (s.exclusion_evidence or "")
    # a drifted meta contract (renamed key) is a CAPTURE exclusion, never a clean run
    bad = tg.meta()
    bad["instrument"] = {**Instrument().to_dict(), "http_error": None}
    del bad["instrument"]["http_unrecovered"]
    with pytest.raises(Exception, match="instrument"):
        score_path(tg.capture(base, state=ARGS, meta_doc=bad))


def test_terminal_boundaries_read_the_captured_body_not_turn_counts() -> None:
    dead = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(3, [tg.call("d0", "get_plugin_schema", {"plugin_type": "source", "plugin_name": "csv"})]),
        tg.tool_row(4, "d0", "as3"),
    ]
    comp = tg.meta(
        post_status=422,
        detail={"turns_used": 40, "budget_exhausted": "composition", "reason": "convergence_composition_budget"},
        terminal={"budget_exhausted": "composition", "reason": "convergence_composition_budget", "source": "422_detail"},
    )
    s = score_run(tg.capture(dead, state=None, is_valid=None, meta_doc=comp), SC)
    assert _classes(s) == ["turn_exhaustion"] and s.excluded is None and not s.green
    disc = tg.meta(
        post_status=422,
        detail={"turns_used": 39, "budget_exhausted": "discovery", "reason": "convergence_discovery_budget"},
        terminal={"budget_exhausted": "discovery", "reason": "convergence_discovery_budget", "source": "422_detail"},
    )
    assert _classes(score_run(tg.capture(dead, state=None, is_valid=None, meta_doc=disc), SC)) == ["turn_exhaustion"]
    wall = tg.meta(
        post_status=None,
        terminal={"budget_exhausted": "timeout", "reason": "convergence_wall_clock_timeout", "source": "composer_progress"},
    )
    assert _classes(score_run(tg.capture(dead, state=None, is_valid=None, meta_doc=wall), SC)) == ["wall_timeout"]
    # a provider-call TIMEOUT status is NOT wall_timeout; with a recovered retry it is retried_provider_error
    prov = list(dead)
    prov.insert(1, tg.audit_row(0, status="timeout", prompt_tokens=None, completion_tokens=None, cost=None))
    s4 = score_run(tg.capture(prov, state=None, is_valid=None, meta_doc=comp), SC)
    assert "wall_timeout" not in _classes(s4) and "retried_provider_error" in _classes(s4)
    # non-200 with no terminal body ⇒ terminal_missing (excluded)
    missing = tg.meta(post_status=500)
    assert score_run(tg.capture(dead, state=None, is_valid=None, meta_doc=missing), SC).excluded == "terminal_missing"
    # a 200 with a valid state is never terminal_missing even though the terminal source is none
    assert score_run(_ideal(), SC).excluded is None


def test_decline_and_passivity_are_hard_and_not_terminal_missing() -> None:
    passive = [tg.user_row(1), tg.audit_row(2, tools=True), tg.assistant_row(3, content="I can build that. Would you like me to proceed?")]
    s = score_run(tg.capture(passive, state=None, is_valid=None), SC)
    assert _classes(s) == ["passivity"] and s.red and s.excluded is None
    prose = [tg.user_row(1), tg.audit_row(2, tools=True), tg.assistant_row(3, content="Here is how you would do it: use csv then json.")]
    s2 = score_run(tg.capture(prose, state=None, is_valid=None), SC)
    assert _classes(s2) == ["decline"] and s2.red


def test_courteous_closing_after_an_applied_valid_mutation_is_still_clean() -> None:
    """spec §3: passivity is 'no mutation + permission-seeking'. A finished, valid, at-floor build whose last
    sentence offers further help must stay clean/optimal — folding the RGR phrase list into red would dent the
    headline rates with an EMPTY deviation ledger, so nothing in the report could explain the dent."""
    rows = tg.ideal_thread(ARGS)
    rows[-2]["content"] = "Pipeline built and validated. Let me know if you want any changes."
    cap = tg.capture(rows, state=copy.deepcopy(ARGS))
    path = score_path(cap)
    # the phrase is still OBSERVED — this is a judgement change, not a blinding (a gate that dropped
    # passivity_hits, or the deviation, would pass a clean-only assertion)
    assert path.passivity_hits == ("let me know if",) and path.applied_any
    assert [d.cls for d in path.deviations] == []
    s = judge(SC, path)
    assert s.red_reasons == [] and not s.red and s.green
    assert s.clean and s.optimal and s.deviations == []
    # and the same sentence with NOTHING applied is still red passivity
    passive = tg.capture(
        [tg.user_row(1), tg.audit_row(2), tg.assistant_row(3, content="Ready when you are. Let me know if you want me to build it.")],
        state=None,
        is_valid=None,
    )
    s2 = score_run(passive, SC)
    assert _classes(s2) == ["passivity"] and s2.red and "let me know if" in s2.red_reasons[0]


def test_build_failure_sentinel_stays_red_even_after_an_applied_mutation() -> None:
    """Only the passivity list is gated on applied_any: a sentinel says the build did NOT finish, which is a
    contradiction worth reporting no matter what the tool timeline claims."""
    rows = tg.ideal_thread(ARGS)
    rows[-2]["content"] = "I cannot mark this pipeline complete."
    s = score_run(tg.capture(rows, state=copy.deepcopy(ARGS)), SC)
    assert s.red and s.red_reasons == ["build failure sentinels in final message: ['i cannot mark this pipeline complete']"]
    assert not s.clean


def test_zero_audit_rows_with_a_non_200_compose_is_an_instrument_fault_not_a_surface_finding() -> None:
    """A dead substrate (5xx before any provider call) must EXCLUDE as an instrument kind so it feeds the
    abort rule and the 15% flag — not land in the measurement bucket that never aborts and reads as a
    product finding. The 200-with-zero-rows and planner shapes stay measurement kinds."""
    dead = [tg.user_row(1)]
    s = score_run(tg.capture(dead, state=None, is_valid=None, meta_doc=tg.meta(post_status=500)), SC)
    assert s.surface_observed == "undetermined"
    assert s.excluded != "surface" and s.excluded in INSTRUMENT_KINDS and "500" in (s.exclusion_evidence or "")
    p = score_path(tg.capture(dead, state=None, is_valid=None, meta_doc=tg.meta(post_status=500)))
    assert p.excluded_by_instrument  # the property the driver's abort rule reads
    # a client timeout with nothing written is the same class of fault
    assert score_path(tg.capture(dead, state=None, is_valid=None, meta_doc=tg.meta(post_status=None))).excluded_by_instrument
    # …but a 200 that simply never called a provider is a PRODUCT finding, and so are planner rows
    ok200 = score_path(tg.capture(dead, state=None, is_valid=None, meta_doc=tg.meta(post_status=200)))
    assert ok200.excluded == "surface" and not ok200.excluded_by_instrument
    planner = tg.ideal_thread(ARGS)
    planner.append(tg.planner_attempt_row(30))
    assert score_run(tg.capture(planner, state=ARGS), SC).excluded == "surface"


def test_wrong_shape_and_option_assertions() -> None:
    wrong = copy.deepcopy(ARGS)
    wrong["outputs"][0]["plugin"] = "jsonl"
    s = score_run(tg.capture(tg.ideal_thread(wrong), state=wrong), SC)
    assert s.wrong_shape and _classes(s) == ["wrong_shape"] and not s.green and not s.clean and s.is_valid
    # invalid final state: not wrong_shape (shape is only judged on is_valid), red
    s2 = score_run(tg.capture(tg.ideal_thread(ARGS), state=ARGS, is_valid=False), SC)
    assert not s2.wrong_shape and s2.red and not s2.green


def test_unattributed_excess_is_visible() -> None:
    rows = tg.ideal_thread(ARGS)
    rows.insert(2, tg.audit_row(20))  # an extra tool-bearing call that produced no tool call at all
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert s.excess == 1 and _classes(s) == ["unattributed_excess"] and not s.clean


def test_approval_pending_is_flagged() -> None:
    """A mutation that returned APPROVAL_REQUIRED is a hard-classed deviation.

    The predecessor bundled this with a ``recipe_used`` assertion and
    overrode the mutating call's name to ``apply_pipeline_recipe``; it died
    with the recipe system (e7a85bf8e), leaving the only exercise of a
    ``"hard"``-classed deviation with no coverage at all. The recipe half was
    never load-bearing here: the ideal thread's own ``set_pipeline`` is a
    mutation tool, so the deviation reproduces without touching the name.
    """
    rows = tg.ideal_thread(ARGS)
    rows[-1]["composition_state_id"] = None
    # The real envelope nesting: ``success`` on the envelope, the proposal
    # discriminator under ``data`` (tool_batch proposal payload).
    rows[-1]["content"] = json.dumps({"success": True, "data": {"status": "APPROVAL_REQUIRED", "proposal_id": "p1"}})
    s = score_run(tg.capture(rows, state=ARGS), SC)
    assert "approval_pending" in _classes(s)


def test_cancelled_last_row_on_a_wall_timeout_is_hard_not_excluded() -> None:
    dead = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(3, [tg.call("d0", "get_plugin_schema", {"plugin_type": "source", "plugin_name": "csv"})]),
        tg.tool_row(4, "d0", "as3"),
    ]
    dead.append(
        tg.audit_row(5, status="cancelled", prompt_tokens=None, completion_tokens=None, cost=None)
    )  # coordinator cancelled the in-flight call at shutdown
    wall = tg.meta(
        post_status=None,
        terminal={"budget_exhausted": "timeout", "reason": "convergence_wall_clock_timeout", "source": "composer_progress"},
    )
    s = score_run(tg.capture(dead, state=None, is_valid=None, meta_doc=wall), SC)
    assert s.excluded is None and _classes(s) == ["wall_timeout"]
    # an api_error as the last row with a captured turn budget: still hard turn_exhaustion, not transport
    dead2 = [*dead[:-1], tg.audit_row(5, status="api_error", prompt_tokens=None, completion_tokens=None, cost=None)]
    comp = tg.meta(
        post_status=422,
        detail={"turns_used": 40, "budget_exhausted": "composition", "reason": "convergence_composition_budget"},
        terminal={"budget_exhausted": "composition", "reason": "convergence_composition_budget", "source": "422_detail"},
    )
    s2 = score_run(tg.capture(dead2, state=None, is_valid=None, meta_doc=comp), SC)
    assert s2.excluded is None and _classes(s2) == ["turn_exhaustion"]


def test_codes_are_read_from_the_persisted_redacted_shape_not_only_the_synthetic_one() -> None:
    """A real stored row carries codes under validation.errors[].error_code — nowhere else.

    The other fixtures in this file build ``{"success": false, "errors":
    [{"code": ...}]}``. No envelope has ever had that shape; it is a synthetic
    convenience, so those tests cannot tell whether the scorer works on a
    capture. A persisted row is the REDACTED projection — ``data`` is a
    placeholder because ``redaction.py`` drops ``"data"`` from
    ``_TOOL_RESULT_OPTIONAL_RESPONSE_KEYS`` — and the surviving structured
    carrier is ``validation``, whose shadow entry keeps ``error_code``.

    Before elspeth-6aa477c78e's fix this returned an empty tuple here, so every
    repair deviation scored off a real capture cited no codes at all.
    """
    rows = tg.ideal_thread(ARGS)
    rows[-1]["composition_state_id"] = None
    rows[-1]["content"] = json.dumps(
        {
            "success": False,
            "version": 3,
            "validation": {
                "is_valid": False,
                "errors": [
                    {"component": "output:out", "message": "sink contract unmet", "severity": "high", "error_code": "E_MISSING_SINK"}
                ],
                "warnings": [],
                "suggestions": [],
            },
        }
    )
    rows.append(tg.assistant_row(30, content="I could not complete the pipeline."))
    s = score_run(tg.capture(rows, state=None, is_valid=None), SC)

    assert s.deviations[0].codes == ("E_MISSING_SINK",)


def test_abandoned_mutation_keeps_its_codes_and_is_not_a_decline() -> None:
    rows = tg.ideal_thread(ARGS)
    rows[-1]["composition_state_id"] = None
    rows[-1]["content"] = json.dumps({"success": False, "errors": [{"code": "E_BAD_SINK"}]})
    rows.append(tg.assistant_row(30, content="I could not complete the pipeline."))
    s = score_run(tg.capture(rows, state=None, is_valid=None), SC)
    assert _classes(s) == ["abandoned_mutation"] and s.deviations[0].codes == ("E_BAD_SINK",) and SEVERITY["abandoned_mutation"] == "hard"
    assert "decline" not in _classes(s) and s.red


def test_below_floor_is_flagged_not_hidden() -> None:
    rows = [
        tg.user_row(1),
        tg.audit_row(2),
        tg.assistant_row(
            3, [tg.call("d0", "get_plugin_schema", {"plugin_type": "source", "plugin_name": "csv"}), tg.call("sp", "set_pipeline", ARGS)]
        ),
        tg.tool_row(4, "d0", "as3"),
        tg.tool_row(5, "sp", "as3", state_id="state-2"),
    ]
    s = score_run(tg.capture(rows, state=ARGS), SC)  # discovery and mutation in ONE tool-bearing call: 1 < floor 2
    assert s.tool_bearing_calls == 1 and s.below_floor and s.clean and not s.optimal and s.excess == 0
    assert SEVERITY["unattributed_excess"] == "unattributed" and s.scenario_sha256 and len(s.scenario_sha256) == 64


def test_no_calls_when_audit_rows_exist_but_none_are_tool_bearing() -> None:
    rows = [tg.user_row(1), tg.audit_row(2, tools=False, model=tg.ADVISOR), tg.assistant_row(3, content="ok")]
    assert score_run(tg.capture(rows, state=None, is_valid=None), SC).excluded == "no_calls"


def test_score_path_is_scenario_free_and_judge_binds_the_floor() -> None:
    path = score_path(_ideal())
    assert isinstance(path, PathScore) and path.excluded is None and path.deviations == [] and path.tool_bearing_calls == 2
    assert path.schema_read_before_first_mutation is True and path.applied_any and not path.state_empty
    assert {d.cls for d in path.deviations} <= PATH_CLASSES
    s = judge(SC, path)
    assert s.optimal
    stricter = copy.deepcopy(SC)
    stricter.floor = Floor(
        tool_bearing_calls=1,
        components={"discovery": 0, "dependent_listing": 0, "mutation": 1},
        repairs=0,
        backtracks=0,
        derivation=["test"],
        pre_calibration=1,
        post_calibration=None,
    )
    s2 = judge(stricter, path)  # same path, tighter floor: excess appears, and only in judge
    assert s2.excess == 1 and [d.cls for d in s2.deviations] == ["unattributed_excess"] and not s2.clean
    assert (
        set(EXCLUSION_KINDS) == set(INSTRUMENT_KINDS) | set(MEASUREMENT_KINDS)
        and "surface" in MEASUREMENT_KINDS
        and "no_calls" in MEASUREMENT_KINDS
    )
    assert not score_path(
        tg.capture([tg.user_row(1), tg.assistant_row(2, content="hi")], state=None, is_valid=None)
    ).excluded_by_instrument  # surface: a finding, not a fault


def test_score_json_round_trip_and_capture_error(tmp_path: Path) -> None:
    s = score_run(_ideal(), SC)
    p = write_score(tmp_path, s)
    doc = json.loads(p.read_text())
    assert (
        doc["clean"] is True
        and doc["deviations"] == []
        and doc["excluded"] is None
        and set(doc["tokens"]) == {"prompt", "completion", "cached_prompt", "unknown_calls"}
    )
    assert set(EXCLUSION_KINDS) == {
        "no_calls",
        "auth",
        "http",
        "read_integrity",
        "truncated",
        "surface",
        "terminal_missing",
        "transport",
        "capture",
        "approval_unobservable",
    }
    (tmp_path / "meta.json").write_text("{}")  # no messages.json
    s2 = score_from_disk(tmp_path, SC)
    assert s2.excluded == "capture" and s2.exclusion_evidence
    assert path_from_disk(tmp_path).excluded == "capture" and path_from_disk(tmp_path).excluded_by_instrument


@pytest.mark.parametrize("evidence", ["redacted", "absent", "completed", "applied", "approval"])
def test_mutation_observability_uses_persisted_redaction_and_durable_delta(evidence: str) -> None:
    from elspeth.web.composer.redaction import redact_tool_call_response
    from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
    from elspeth.web.composer.state import CompositionState, PipelineMetadata, ValidationSummary
    from elspeth.web.composer.tools._common import ToolResult

    rows = tg.ideal_thread(ARGS)
    mutation = rows[-1]
    mutation["composition_state_id"] = None
    mutation["tool_calls"] = None
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=2)
    payload = ToolResult(
        success=True,
        updated_state=state,
        validation=ValidationSummary(is_valid=True, errors=()),
        affected_nodes=(),
        data={"status": "APPLIED"} if evidence == "applied" else {"status": "APPROVAL_REQUIRED", "proposal_id": "proposal-canary"},
    ).to_dict()
    if evidence != "approval":
        payload = redact_tool_call_response("set_pipeline", payload, telemetry=NoopRedactionTelemetry())
        assert "APPROVAL_REQUIRED" not in json.dumps(payload)
        assert "proposal-canary" not in json.dumps(payload)
    if evidence == "absent":
        payload.pop("data", None)
    mutation["content"] = json.dumps(payload)
    if evidence in {"applied", "completed"}:
        listed = listed_tool_row("sp", "set_pipeline", ARGS, before=2, after=3 if evidence == "applied" else 2)
        mutation["tool_calls"] = listed["tool_calls"]
    cap = tg.capture(rows, state=ARGS)
    path = score_path(cap)
    score = score_run(cap, SC)
    assert path.applied_any is (evidence == "applied")
    assert path.applied_mutation_calls == int(evidence == "applied")
    assert path.approval_pending_calls == int(evidence == "approval")
    unknown = evidence not in {"applied", "approval"}
    assert path.approval_unknown_calls == int(unknown)
    assert score.to_dict()["approval_unknown_calls"] == int(unknown)
    if unknown:
        assert score.excluded == "approval_unobservable"
        assert not score.green and not score.clean and not score.optimal
        assert not path.excluded_by_instrument
        assert path.schema_read_before_first_mutation is None
    else:
        assert score.excluded is None


@pytest.mark.parametrize("corruption", ["missing_row", "missing_id", "malformed_id", "duplicate_row", "duplicate_call", "wrong_parent"])
def test_ambiguous_mutation_correlation_cannot_prove_application(corruption: str) -> None:
    rows = tg.ideal_thread(ARGS)
    if corruption == "missing_row":
        rows.pop()
    elif corruption == "missing_id":
        rows[-1].pop("tool_call_id")
    elif corruption == "malformed_id":
        rows[-1]["tool_call_id"] = 42
    elif corruption == "duplicate_row":
        rows.append(copy.deepcopy(rows[-1]))
    elif corruption == "duplicate_call":
        rows[-2]["tool_calls"].append(copy.deepcopy(rows[-2]["tool_calls"][0]))
    else:
        rows[-1]["parent_assistant_id"] = "other-assistant"
    path = score_path(tg.capture(rows, state=ARGS))
    assert not path.applied_any
    assert path.approval_unknown_calls > 0
    assert path.excluded == "approval_unobservable"


@pytest.mark.parametrize(
    "corruption",
    [
        "pending_state",
        "inner_id",
        "inner_name",
        "failed_delta",
        "negative_delta",
        "early_row",
        "wrong_kind",
        "masquerading_companion",
        "multiple_envelopes",
        "unknown_status",
        "missing_status",
        "missing_display",
        "missing_display_with_pending_content",
        "changed_arguments",
        "rejected_content",
        "completed_refusal",
    ],
)
def test_conflicting_capture_evidence_never_certifies_clean_application(corruption: str) -> None:
    rows = tg.ideal_thread(ARGS)
    row = rows[-1]
    if corruption == "pending_state":
        row["content"] = json.dumps({"success": True, "data": {"status": "APPROVAL_REQUIRED"}})
    elif corruption == "early_row":
        row["sequence_no"] = 0
    else:
        if corruption == "failed_delta":
            listed = listed_tool_row("sp", "set_pipeline", ARGS, status="arg_error")
        elif corruption == "completed_refusal":
            listed = listed_tool_row("sp", "set_pipeline", ARGS, status="failed", after=1)
        else:
            listed = listed_tool_row("sp", "set_pipeline", ARGS)
        row["tool_calls"] = listed["tool_calls"]
        invocation = row["tool_calls"][0]["invocation"]
        if corruption == "inner_id":
            invocation["tool_call_id"] = "another-call"
        elif corruption == "inner_name":
            invocation["tool_name"] = "set_source"
        elif corruption == "failed_delta":
            invocation["version_after"] = 2
        elif corruption == "unknown_status":
            invocation["status"] = "banana"
        elif corruption == "missing_status":
            invocation.pop("status")
        elif corruption in {"missing_display", "missing_display_with_pending_content"}:
            del invocation["display_result_variant"]
            if corruption == "missing_display_with_pending_content":
                row["content"] = json.dumps({"success": True, "data": {"status": "APPROVAL_REQUIRED"}})
        elif corruption == "changed_arguments":
            invocation["arguments_canonical"] += " "
        elif corruption in {"rejected_content", "completed_refusal"}:
            row["content"] = json.dumps({"success": False})
        elif corruption == "negative_delta":
            invocation.update(version_before=-2, version_after=-1)
        elif corruption == "wrong_kind":
            row["tool_calls"][0]["_kind"] = "unrelated"
        elif corruption == "masquerading_companion":
            row["tool_calls"][0]["_kind"] = VISIBLE_TOOL_EVENT_KIND
            assert tool_outcomes(tg.capture(rows, state=ARGS))["sp"] == "unknown"
        elif corruption == "multiple_envelopes":
            row["tool_calls"].extend(listed_tool_row("sp", "set_pipeline", ARGS, status="arg_error")["tool_calls"])
    path = score_path(tg.capture(rows, state=ARGS))
    score = score_run(tg.capture(rows, state=ARGS), SC)
    assert not path.applied_any and path.applied_mutation_calls == 0
    assert not score.clean and not score.optimal
    if corruption == "pending_state":
        assert path.approval_pending_calls == 1 and path.approval_unknown_calls == 0
    elif corruption in {"failed_delta", "completed_refusal"}:
        assert "abandoned_mutation" in _classes(score)
    else:
        assert path.approval_unknown_calls == 1 and path.approval_pending_calls == 0 and not score.green


@pytest.mark.parametrize("corruption", ["schema", "call_id", "name", "parent", "missing_reference", "bad_reference", "mixed"])
def test_listed_primary_requires_its_companion_identity(corruption: str) -> None:
    rows = tg.ideal_thread(ARGS)
    row = listed_tool_row("sp", "set_pipeline", ARGS, primary=True)
    row["sequence_no"] = rows[-1]["sequence_no"]
    rows[-2]["id"] = row["parent_assistant_id"]
    rows[-1] = row
    cap = tg.capture(rows, state=ARGS)
    assert tool_outcomes(cap)["sp"] == "applied"
    assert score_path(cap).applied_mutation_calls == 1
    (event,) = row["tool_calls"]
    if corruption == "schema":
        event["schema"] = "other"
    elif corruption == "call_id":
        event["tool_call_id"] = "other"
    elif corruption == "name":
        event["tool_name"] = "set_source"
    elif corruption == "parent":
        event["parent_assistant_id"] = "other"
    elif corruption == "missing_reference":
        del event["stored_payload_hash"]
    elif corruption == "bad_reference":
        event["stored_display_result_hash"] = "invalid"
    else:
        event["invocation"] = listed_tool_row("sp", "set_pipeline", ARGS)["tool_calls"][0]["invocation"]
    path = score_path(cap)
    assert not path.applied_any and path.applied_mutation_calls == 0
    assert path.approval_unknown_calls == 1 and path.excluded == "approval_unobservable"


def test_invalid_listed_lookup_cannot_certify_a_clean_run() -> None:
    rows = tg.ideal_thread(ARGS)
    rows[2]["tool_calls"][0] = tg.call("d0", "get_pipeline_state")
    lookup = listed_tool_row("d0", "get_pipeline_state", {}, after=1)
    rows[3]["tool_calls"] = lookup["tool_calls"]
    rows[3]["content"] = lookup["content"]
    cap = tg.capture(rows, state=ARGS)
    assert tool_outcomes(cap)["d0"] == "completed"
    assert score_run(cap, SC).clean
    del rows[3]["tool_calls"][0]["invocation"]["display_result_variant"]
    assert tool_outcomes(cap)["d0"] == "unknown"
    score = score_run(cap, SC)
    assert score.excluded == "capture" and not score.clean and not score.optimal


def test_shared_cohort_state_id_does_not_transfer_application_between_calls() -> None:
    rows = tg.ideal_thread(ARGS)
    rows.extend(
        [
            tg.audit_row(20),
            tg.assistant_row(21, [tg.call("unknown", "set_pipeline", ARGS)]),
            tg.tool_row(22, "unknown", "as21", state_id=rows[-1]["composition_state_id"]),
        ]
    )
    rows[-1].pop("tool_calls")
    path = score_path(tg.capture(rows, state=ARGS))
    assert path.applied_mutation_calls == 1
    assert path.approval_unknown_calls == 1
    assert path.excluded == "approval_unobservable"
    assert not any(d.cls == "backtrack" for d in path.deviations)
    assert not score_run(tg.capture(rows, state=ARGS), SC).green


@pytest.mark.parametrize("envelope", ["missing", [], {}, {"bad": True}, [None], "bad"])
def test_only_explicit_null_can_use_primary_per_call_state_evidence(envelope: object) -> None:
    rows = tg.ideal_thread(ARGS)
    if envelope == "missing":
        rows[-1].pop("tool_calls")
    else:
        rows[-1]["tool_calls"] = envelope
    path = score_path(tg.capture(rows, state=ARGS))
    assert not path.applied_any and path.approval_unknown_calls == 1


def test_unknown_approval_is_excluded_from_actual_report_denominator() -> None:
    from evals.lib.battery_report import _rates

    rows = tg.ideal_thread(ARGS)
    rows[-1]["composition_state_id"] = None
    unknown = score_run(tg.capture(rows, state=ARGS), SC)
    rates = _rates([score_run(_ideal(), SC), unknown])
    assert rates["n"] == 1 and rates["clean"] == 1
    assert rates["excluded_measurement"] == 1 and rates["excluded_instrument"] == 0
    assert rates["clean_rate"] == 1.0
    only_unknown = _rates([unknown])
    assert only_unknown["n"] == 0 and only_unknown["clean_rate"] is None
