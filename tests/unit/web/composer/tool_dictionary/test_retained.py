"""A check moved to a model call still needs a refusal that identifies the rule."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import APIRouter, Body, Cookie, Depends, Header
from sqlalchemy import create_engine

from elspeth.web.composer import pipeline_planner
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath
from elspeth.web.composer.tool_dictionary.floor import partition_floor
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import RequirementKind, Scenario
from elspeth.web.composer.tool_dictionary.yaml_contracts import EntryDocument
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.blobs import WireBlobInlineRefArgumentsModel, _execute_wire_blob_inline_ref
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions.schemas import AcceptProposalRequest
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.tool_dictionary import binder, claim_rules, facts
from tests.unit.web.composer.tool_dictionary.claim_rules import Facet
from tests.unit.web.composer.tool_dictionary.claim_samples import sample_claim, sample_record
from tests.unit.web.composer.tool_dictionary.evidence import Run, approved_runs
from tests.unit.web.composer.tool_dictionary.observations import ReturnedObservation
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def _tool(live: RegistrarSnapshot, name: str) -> binder._Tool:
    return binder._live_tool(live, sample_record(live, EntryDocument(ToolId(name), ())))


@pytest.fixture(scope="module")
def grammar() -> tuple[Run, ...]:
    return approved_runs(Path(__file__).parents[5], ToolId("get_expression_grammar"))


@pytest.mark.parametrize("name", ["received", "settled"])
@pytest.mark.parametrize(
    "variant", ["planner.none", "planner.openai_strict", "senior.none", "senior.openai_strict", "mcp", "web.none", "direct.default"]
)
def test_unmeasured_receipts_never_show_absence(grammar: tuple[Run, ...], variant: str, name: str) -> None:
    case = "read" if variant == "direct.default" else "array"
    run = next(r for r in grammar if (r.ref.case_id, r.ref.variant_id) == (case, variant))
    binder._check_complete(run)
    (step,) = run.steps
    changed = replace(step, evidence={**step.evidence, name: {"availability": "not-measured"}})
    with pytest.raises(ValueError, match=name):
        binder._check_complete(replace(run, steps=(changed,)))


def test_schema_refusal_only_shows_its_own_scenario(live: RegistrarSnapshot, grammar: tuple[Run, ...]) -> None:
    run = next(r for r in grammar if (r.ref.case_id, r.ref.variant_id) == ("extra", "direct.default"))
    tool = _tool(live, "set_metadata")
    shown = [
        c.scenario
        for c in tool.floor
        if c.surface.member.path is EntryPath.APPROVAL_REPLAY
        and c.kind is RequirementKind.REFUSAL
        and claim_rules.argument_refusal(run, c, tool.ground(c.surface))
    ]
    assert shown == [Scenario.REFUSAL]
    claim = sample_claim(tool.record.tool, "argument_refusal", (), ())
    rule = claim_rules.ClaimRule(
        RequirementKind.REFUSAL, lambda run, cell, ground: Facet.SHOWN, acceptance=(Scenario.STORED_DAMAGE, "proposal")
    )
    assert [c.subject for c in tool.floor if c.kind is rule.kind and binder._shows(tool, claim, rule, run, c)] == [("proposal",)]


_TARGET = {"kind": "node_option", "option": "system_prompt", "node_id": "n"}
_EDIT = {"expected_sha256": "a" * 64, "expected_state_id": None, "edits": [{"old": "a", "replacement": "b", "replace_all": False}]}
_EDGE = {"id": "e", "from_node": "a", "to_node": "b", "edge_type": "on_success"}
_NODE = {"id": "n", "node_type": "transform", "input": "source"}


@pytest.mark.parametrize(
    ("name", "value", "path", "shown"),
    [
        ("upsert_edge", {**_EDGE, "label": 2}, "model/properties/label/anyOf/0/type", True),
        ("upsert_edge", {**_EDGE, "label": 2}, "model/properties/label/anyOf/1/type", True),
        ("upsert_edge", {**_EDGE, "label": "ok"}, "model/properties/label/anyOf/1/type", False),
        ("upsert_edge", {**_EDGE, "label": 2, "extra": 1}, "model/properties/label/anyOf/0/type", False),
        (
            "change_substring",
            {**_EDIT, "target": {**_TARGET, "node_id": 2}},
            "semantic/properties/target/anyOf/0/properties/node_id/type",
            True,
        ),
        (
            "change_substring",
            {**_EDIT, "target": {**_TARGET, "node_id": 2}},
            "model/properties/target/oneOf/0/properties/node_id/type",
            True,
        ),
        (
            "change_substring",
            {**_EDIT, "target": {**_TARGET, "node_id": 2, "extra": 1}},
            "model/properties/target/oneOf/0/properties/node_id/type",
            False,
        ),
        ("change_substring", {**_EDIT, "target": {**_TARGET, "kind": "unknown"}}, "model/properties/target/discriminator", True),
        ("change_substring", {**_EDIT, "target": {**_TARGET, "node_id": 2}}, "model/properties/target/discriminator", False),
        ("wire_blob_inline_ref", {"field_path": "x", "blob_id": "other"}, "semantic/properties/blob_id/format", True),
        ("upsert_node", {**_NODE, "timeout_seconds": 0}, "model/properties/timeout_seconds/anyOf/0/gt", True),
        ("upsert_node", {**_NODE, "trigger": {"count": 0}}, "model/properties/trigger/anyOf/0/properties/count/anyOf/0/ge", True),
    ],
)
def test_only_the_isolated_branch_rule_is_shown(
    live: RegistrarSnapshot, grammar: tuple[Run, ...], name: str, value: dict, path: str, shown: bool
) -> None:
    tool = _tool(live, name)
    cell = next(c for c in tool.unsent if c.subject == tuple(path.split("/")))
    kept = next(
        c
        for c in tool.floor
        if c.subject == cell.subject and c.surface.member.path is EntryPath.WEB and c.surface.member.dialect.value == "none"
    )
    refusal = next(r for r in grammar if (r.ref.case_id, r.ref.variant_id) == ("extra", "web.none"))
    run = replace(
        refusal, surface=kept.surface, ref=replace(refusal.ref, tool=tool.record.tool), steps=(replace(refusal.steps[0], received=value),)
    )
    assert claim_rules.constraint(run, kept, tool.ground(kept.surface)) == (Facet.REFUSED if shown else None)


def test_format_refusal_from_the_blob_handler(live: RegistrarSnapshot, grammar: tuple[Run, ...]) -> None:
    tool = _tool(live, "wire_blob_inline_ref")
    run = next(r for r in grammar if (r.ref.case_id, r.ref.variant_id) == ("read", "direct.default"))
    cell = next(c for c in tool.floor if c.surface == run.surface and c.subject[-1:] == ("format",))
    args = {"field_path": "source.options.text", "blob_id": "other"}
    engine = create_engine("sqlite://")
    try:
        state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
        result = _execute_wire_blob_inline_ref(
            WireBlobInlineRefArgumentsModel.model_validate(args), state, _context(session_engine=engine, session_id="sample")
        )
    finally:
        engine.dispose()
    members = json.loads(ReturnedObservation(result).members_json)
    assert members["validation"]["errors"][0]["error_code"] == "inline_blob_id_invalid"
    step = replace(run.steps[0], received=args, admitted=args, actual={"kind": "returned", "members": members})
    failed = replace(run, ref=replace(run.ref, tool=tool.record.tool), steps=(step,))
    assert claim_rules.constraint(failed, cell, tool.ground(cell.surface)) == Facet.REFUSED
    members["validation"]["errors"][0]["error_code"] = "inline_blob_missing"
    with pytest.raises(AssertionError, match="admitted"):
        claim_rules.constraint(failed, cell, tool.ground(cell.surface))


@pytest.mark.parametrize("change", [{"type": "integer"}, {"minimum": 1}])
def test_replay_rule_must_match_its_retained_value(live: RegistrarSnapshot, change: dict) -> None:
    tool = _tool(live, "set_metadata")
    original = next(f for f in tool.facts if f.stored)
    schema = json.loads(original.arguments.json_text)
    schema["properties"]["patch"]["properties"]["name"].update(change)
    altered = replace(original, arguments=replace(original.arguments, json_text=json.dumps(schema)))
    with pytest.raises(ValueError, match="no surface owes"):
        partition_floor(tool.record, tool.eligibility, tuple(altered if f.stored else f for f in tool.facts))


@pytest.mark.parametrize("rule", [{"format": "unknown-format"}, {"minLength": 0}, {"anyOf": [{}, {"type": "string"}]}])
def test_an_unshowable_rule_cannot_justify_an_exemption(live: RegistrarSnapshot, rule: dict) -> None:
    tool = _tool(live, "set_metadata")
    schema = json.loads(tool.facts[0].arguments.json_text)
    schema["properties"]["patch"]["properties"]["name"].update(rule)
    changed = tuple(replace(f, arguments=replace(f.arguments, json_text=json.dumps(schema))) for f in tool.facts)
    with pytest.raises(ValueError, match="refusal"):
        partition_floor(tool.record, tool.eligibility, changed)


@pytest.mark.parametrize("place", ["known", "path", "dependency", "alias", "scalar", "query", "cookie", "header"])
def test_accept_request_includes_dependency_and_public_names(live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch, place: str) -> None:
    router = APIRouter()

    def query(arguments: str) -> None:
        pass

    def aliased(draft_hash: str = Header(alias="arguments")) -> None:
        pass

    def accept(session_id: str, proposal_id: str, body: AcceptProposalRequest | None = None) -> None:
        pass

    def extra(session_id: str, proposal_id: str, arguments: str, body: AcceptProposalRequest | None = None) -> None:
        pass

    def scalar(session_id: str, proposal_id: str, draft_hash: str | None = Body(None)) -> None:
        pass

    def cookie(session_id: str, proposal_id: str, arguments: str = Cookie(), body: AcceptProposalRequest | None = None) -> None:
        pass

    def header(session_id: str, proposal_id: str, arguments: str = Header(), body: AcceptProposalRequest | None = None) -> None:
        pass

    deps = {"dependency": [Depends(query)], "alias": [Depends(aliased)]}
    path = "/{session_id}" + ("/{arguments}" if place == "path" else "") + "/proposals/{proposal_id}/accept"
    router.post(path, dependencies=deps.get(place, []))(
        {"path": extra, "query": extra, "cookie": cookie, "header": header, "scalar": scalar}.get(place, accept)
    )
    monkeypatch.setattr(facts.proposals, "router", router)
    assert bool(_tool(live, "set_metadata").unsent) is (place == "known")


def test_acceptance_outcomes_have_separate_duties(live: RegistrarSnapshot) -> None:
    for name in ("delete_blob", "update_blob", "set_metadata", "wire_secret_ref"):
        tool = _tool(live, name)
        changes = {c.subject[0] for c in tool.floor if c.scenario is Scenario.STORED_CALL}
        refusals = {c.subject[0] for c in tool.floor if c.scenario is Scenario.STORED_REFUSAL}
        assert "accepted again" in changes
        assert ("already applied" in changes) is (name in {"delete_blob", "update_blob"})
        assert ("first draft" in refusals) is (name in {"set_metadata", "wire_secret_ref"})
        assert refusals & {"changed reference", "changed policy"} == (
            {"changed reference", "changed policy"} if name == "wire_secret_ref" else set()
        )


def test_map_positions_follow_values() -> None:
    for sources in ({"sales": {"plugin": "csv"}}, [{"plugin": "csv"}]):
        assert claim_rules._position({"sources": sources}, ("sources", "*", "plugin")) == ["csv"]


def test_planner_schema_accepts_both_writer_forms(live: RegistrarSnapshot, grammar: tuple[Run, ...]) -> None:
    tool = _tool(live, "get_plugin_schema")
    run = next(r for r in grammar if (r.ref.case_id, r.ref.variant_id) == ("read", "planner.none"))
    (step,) = run.steps
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    result = ToolResult(
        success=True,
        updated_state=state,
        validation=state.validate(),
        affected_nodes=(),
        data=create_catalog_service().get_schema("source", "csv"),
    )
    call = pipeline_planner._ParsedToolCall("schema", tool.name, "{}", ReceivedToolArguments({}))
    compact = json.loads(pipeline_planner._serialize_provider_discovery_result(call=call, result=result))
    full = json.loads(pipeline_planner.serialize_admitted_discovery_result(pipeline_planner.admit_discovery_result(tool.name, result)))
    assert "plugin_id" in compact["data"] and "plugin_id" not in full["data"]

    def check(answer: dict) -> None:
        block = {"role": "tool", "call_id": step.call_id, "text": json.dumps(answer)}
        changed = replace(
            step,
            actual={"kind": "returned", "members": {**step.actual["members"], "data": full["data"]}},
            wire={**step.wire, "blocks": [block]},
        )
        binder._check_positions(tool, replace(run, ref=replace(run.ref, tool=tool.record.tool), steps=(changed,)))

    check(full)
    check(compact)
    with pytest.raises(ValueError, match="planner schema"):
        check({**full, "data": {**full["data"], **compact["data"]}})
    assert {
        leaf.path for f in tool.facts for leaf in f.result_leaves if leaf.path == ("data", "schema_hash") and leaf.projection != "planner"
    } == set()


def test_plain_json_counts_exclude_maps_with_typed_children() -> None:
    assert facts.plain_json_count("get_plugin_schema") == 2
    assert facts.plain_json_count("preview_pipeline") == 0
    assert facts.plain_json_count("set_source") == 0
    assert facts.plain_json_count("list_models") == 1
    assert facts.plain_json_count("new_session") > 0
    assert facts.plain_json_count("request_advisor_hint") is None
