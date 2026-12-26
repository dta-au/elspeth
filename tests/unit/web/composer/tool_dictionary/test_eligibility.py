"""The imported denominator, effective default palettes and invocation obligations."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary.eligibility import (
    AdmissionMode,
    Carrier,
    EntryMember,
    EntryPath,
    Reach,
    SurfaceCapability,
    eligibility_for,
)
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, Registrar, resolve_owner
from elspeth.web.composer.tools.declarations import ToolKind
from tests.unit.web.composer.tool_dictionary import snapshot


def test_live_paths_and_exclusions_have_resolvable_authorities() -> None:
    live = snapshot.snapshot_live_registrars()
    origins = live.origins()
    assert origins["set_metadata"] is Registrar.DECLARED
    assert origins["new_session"] is Registrar.MCP_MANAGEMENT
    assert origins["request_interpretation_review"] is Registrar.ASYNC
    assert origins["handoff_to_user"] is Registrar.PLANNER_CONTROL
    for name in live.universe:
        evidence = eligibility_for(live, name)
        assert len({(row.surface, row.capability) for row in evidence.rows}) == len(evidence.rows)
        assert evidence.members
        for row in evidence.rows:
            assert isinstance(row.authority, PythonOwnerRef)
            assert resolve_owner(row.authority, Path(__file__).resolve().parents[5] / "src") is not None
    for name, paths in (
        ("new_session", {EntryPath.MCP}),
        ("request_advisor_hint", {EntryPath.WEB}),
        ("request_interpretation_review", {EntryPath.WEB}),
        ("emit_pipeline_proposal", {EntryPath.PLANNER}),
        ("handoff_to_user", {EntryPath.WEB, EntryPath.PLANNER}),
        ("restore_parked_graph", {EntryPath.WEB, EntryPath.PLANNER}),
        ("get_blob_metadata", {EntryPath.DIRECT, EntryPath.DISCOVERY, EntryPath.WEB, EntryPath.PLANNER}),
        ("list_secret_refs", {EntryPath.DIRECT, EntryPath.DISCOVERY, EntryPath.WEB, EntryPath.PLANNER}),
        ("inspect_prompt_targets", {EntryPath.DIRECT, EntryPath.DISCOVERY, EntryPath.WEB, EntryPath.MCP}),
        ("set_metadata", {EntryPath.DIRECT, EntryPath.WEB, EntryPath.MCP, EntryPath.APPROVAL_REPLAY}),
    ):
        result = eligibility_for(live, name)
        assert set(result.members) == {
            EntryMember(path, dialect)
            for path in paths
            for dialect in (tuple(ToolContractDialect) if path in (EntryPath.WEB, EntryPath.PLANNER) else (None,))
        }, name
        for row in result.rows:
            if row.capability is SurfaceCapability.CALLABLE:
                assert (row.reach is Reach.ELIGIBLE) == (row.surface.member.path in paths)
    with pytest.raises(ValueError, match="unknown tool"):
        eligibility_for(live, "no_such_tool")


def test_admission_modes_staging_and_replay_require_distinct_obligations() -> None:
    live = snapshot.snapshot_live_registrars()
    pipeline = eligibility_for(live, "set_pipeline")
    assert {
        row.surface.admission
        for row in pipeline.rows
        if row.surface.carrier is Carrier.DIRECT and row.surface.member.path is EntryPath.DIRECT
    } == {AdmissionMode.DEFAULT, AdmissionMode.SCHEMA_RAISING, AdmissionMode.SCHEMA_RETURNING}
    assert {member.path for member in pipeline.members} >= {EntryPath.APPROVAL_REPLAY, EntryPath.CANONICAL_COMMIT, EntryPath.FROZEN_RETRY}
    for name, expected in (
        ("update_blob", True),
        ("delete_blob", True),
        ("create_blob", False),
        ("report_composer_bug", False),
        ("get_audit_info", False),
    ):
        result = eligibility_for(live, name)
        assert [
            (row.capability, row.reach is Reach.ELIGIBLE)
            for row in result.rows
            if row.capability in (SurfaceCapability.STAGEABLE, SurfaceCapability.REPLAYABLE)
        ] == [(SurfaceCapability.STAGEABLE, expected), (SurfaceCapability.STAGEABLE, expected), (SurfaceCapability.REPLAYABLE, expected)]


def test_the_senior_stage_owes_what_the_planner_owes() -> None:
    live = snapshot.snapshot_live_registrars()
    for name in live.universe:
        rows = [row for row in eligibility_for(live, name).rows if row.surface.member.path is EntryPath.PLANNER]
        stages = {
            carrier: [(row.surface.member.dialect, row.capability, row.reach) for row in rows if row.surface.carrier is carrier]
            for carrier in (Carrier.PLANNER_TURN, Carrier.SENIOR_HATCH)
        }
        assert stages[Carrier.PLANNER_TURN] == stages[Carrier.SENIOR_HATCH] != []


def test_listing_and_offer_do_not_establish_execution() -> None:
    live = snapshot.snapshot_live_registrars()
    result = eligibility_for(live, "set_metadata")
    advertised = tuple(
        row
        for row in result.rows
        if row.capability in (SurfaceCapability.LISTED, SurfaceCapability.OFFERED) and row.reach is Reach.ELIGIBLE
    )
    assert {row.capability for row in advertised} == {SurfaceCapability.LISTED, SurfaceCapability.OFFERED}
    assert replace(result, rows=advertised).members == ()


def test_wire_census_preserves_flat_order_model_and_roots() -> None:
    score = snapshot.census_scorecard()
    definitions = snapshot.get_tool_definitions()
    snapshot._check_census(definitions, score)
    assert {"request_advisor_hint", "request_interpretation_review"} <= {row["tool"] for row in score["rows"]}
    assert {"new_session", "handoff_to_user", "emit_pipeline_proposal"}.isdisjoint(row["tool"] for row in score["rows"])
    for change in ("drop", "duplicate", "reorder", "model", "root", "unresolved", "failed"):
        changed = deepcopy(score)
        rows = changed["rows"]
        if change == "drop":
            rows.pop()
        elif change == "duplicate":
            rows[-1] = rows[0]
        elif change == "reorder":
            rows.reverse()
        elif change == "model":
            rows[0]["MODEL"]["model"] = "different.Owner"
        elif change == "root":
            rows[0]["SHIPPED"]["root_keys"].append("unknown")
        elif change == "unresolved":
            rows[0]["MODEL"]["unresolved"] = 0
        else:
            changed["failures"].append("unresolved")
        with pytest.raises(ValueError, match="wire census"):
            snapshot._check_census(definitions, changed)


def test_strict_stamp_is_a_boolean_and_is_absent_for_none() -> None:
    terminal = snapshot.planner_terminal_tool_definition(dialect=ToolContractDialect.OPENAI_STRICT)
    assert snapshot._provider_names([terminal], ToolContractDialect.OPENAI_STRICT) == ("emit_pipeline_proposal",)
    terminal["function"]["strict"] = 0
    for dialect in ToolContractDialect:
        with pytest.raises(ValueError, match="strict stamp"):
            snapshot._provider_names([terminal], dialect)


def test_declared_kind_and_name_are_nominal() -> None:
    class Name(str):
        pass

    live = snapshot.snapshot_live_registrars()
    name, kind = live.declared_kinds[0]
    different = next(other for other in ToolKind if other is not kind)
    for pair in ((Name(name), kind), (name, different), (name, kind.value)):
        with pytest.raises(ValueError, match="kind"):
            replace(live, declared_kinds=(pair, *live.declared_kinds[1:])).origins()
