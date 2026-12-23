"""Independent expectations for the first three executable dictionary references."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath, Lifecycle, Reach, SurfaceCapability, eligibility_for
from elspeth.web.composer.tool_dictionary.floor import ResultLeaf, compile_floor
from elspeth.web.composer.tool_dictionary.owners import Registrar, ToolId, resolve_owner
from elspeth.web.composer.tool_dictionary.records import ClaimRef, InventoryRecord, Scenario
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS
from elspeth.web.composer.tools.declarations import ToolKind
from elspeth.web.composer.tools.generation import get_expression_grammar
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REFERENCES = ("set_metadata", "inspect_prompt_targets", "get_expression_grammar")
_SOURCE = Path(__file__).resolve().parents[5] / "src"


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def _record(snapshot: RegistrarSnapshot, name: str) -> InventoryRecord:
    tool = ToolId(name)
    return InventoryRecord(tool, Registrar.DECLARED, dict(snapshot.declared_kinds)[name], (), eligibility_for(snapshot, name).members)


@pytest.mark.parametrize("name", _REFERENCES)
def test_facts_follow_live_owners_for_every_executable_surface(live: RegistrarSnapshot, name: str) -> None:
    record = _record(live, name)
    declaration = next(tool for tool in _REGISTERED_TOOLS if tool.name == name)
    eligibility = eligibility_for(live, name)
    facts = surface_facts(live, record)
    assert facts == surface_facts(live, replace(record, claims=(ClaimRef(record.tool, "unrelated"),)))
    assert tuple(fact.surface for fact in facts) == tuple(
        row.surface
        for row in eligibility.rows
        if row.reach is Reach.ELIGIBLE
        and row.capability in (SurfaceCapability.CALLABLE, SurfaceCapability.STAGEABLE, SurfaceCapability.REPLAYABLE)
    )
    for fact in facts:
        member = fact.surface.member
        assert json.loads(fact.arguments.json_text) == deep_thaw(declaration.json_schema)
        assert fact.model_schema is not None
        assert json.loads(fact.model_schema.json_text) == declaration.binding.model.model_json_schema()
        for schema in (fact.arguments, fact.model_schema):
            assert resolve_owner(schema.owner, _SOURCE) is _REGISTERED_TOOLS
        assert fact.mutating is (name == "set_metadata")
        assert fact.audited is (fact.surface.carrier is not Carrier.DIRECT)
        assert fact.cacheable is (member.path is EntryPath.WEB and name == "get_expression_grammar")
        assert fact.credit_bearing is (member.path is EntryPath.PLANNER and name == "get_expression_grammar")
        if member.dialect is None:
            assert fact.wire_schema is None
            assert declaration.description in fact.teaching
        else:
            builder = planner_tool_definitions if member.path is EntryPath.PLANNER else composer_loop_tool_definitions
            function = next(tool["function"] for tool in builder(dialect=member.dialect) if tool["function"]["name"] == name)
            assert fact.wire_schema is not None
            assert resolve_owner(fact.wire_schema.owner, _SOURCE) is builder
            assert json.loads(fact.wire_schema.json_text) == function["parameters"]
            assert function["description"] in fact.teaching
    cells = compile_floor(record, eligibility, facts)
    for fact in facts:
        required = {cell.subject for cell in cells if cell.surface == fact.surface and cell.scenario is Scenario.PRESENT}
        assert required == {(leaf.projection, *leaf.path) for leaf in fact.result_leaves}
    with pytest.raises(ValueError, match="surface facts"):
        compile_floor(record, eligibility, facts[1:])


def test_every_declared_write_has_facts_and_a_floor(live: RegistrarSnapshot) -> None:
    writes = {tool.name: tool for tool in _REGISTERED_TOOLS if isinstance(tool.response_contract, MutationResponseContract)}
    assert len(writes) == 23
    assert writes.keys() == {name for name, kind in live.declared_kinds if kind.value.endswith("mutation")}
    without_data = set()
    for name, tool in writes.items():
        contract = tool.response_contract
        assert isinstance(contract, MutationResponseContract)
        record = _record(live, name)
        facts = surface_facts(live, record)
        assert compile_floor(record, eligibility_for(live, name), facts)
        assert all(fact.mutating for fact in facts)
        assert all(span.strip() for fact in facts for span in fact.teaching)
        direct = facts[0]
        own = {leaf.path[1] for leaf in direct.result_leaves if len(leaf.path) > 1 and leaf.path[0] == "data"}
        assert own == {field for model in (*contract.success, *contract.failure) for field in model.model_fields}
        if not own:
            without_data.add(name)
    assert without_data == {"clear_source", "upsert_edge", "remove_node", "remove_edge", "remove_output", "wire_secret_ref"}


def test_metadata_widenings_and_approval_products_are_distinct(live: RegistrarSnapshot) -> None:
    facts = surface_facts(live, _record(live, "set_metadata"))
    for fact in facts:
        assert {"semantic:/properties/patch:all-optional", "model:/properties/patch:all-optional"} <= set(fact.widenings)
        strict = fact.surface.member.dialect is ToolContractDialect.OPENAI_STRICT
        assert {item for item in fact.widenings if item.startswith("wire:")} == (
            {"wire:/patch/name:strip-null", "wire:/patch/description:strip-null"} if strict else set()
        )
        leaves = set(fact.result_leaves)
        if fact.surface.lifecycle is Lifecycle.STAGE:
            assert ResultLeaf("web", ("data", "proposal_id")) in leaves
            assert ResultLeaf("web", ("data", "changed_fields")) not in leaves
        elif fact.surface.lifecycle is Lifecycle.ACCEPT:
            assert ResultLeaf("approval", ("committed_state_id",)) in leaves
            assert ResultLeaf("approval", ("audit_event_id",)) in leaves
        else:
            assert ResultLeaf("result", ("data", "changed_fields")) in leaves
            assert ResultLeaf("result", ("data", "message")) in leaves
            assert ResultLeaf("web", ("data", "proposal_id")) not in leaves


def test_inspection_tracks_both_address_arms_and_mcp_transport(live: RegistrarSnapshot) -> None:
    facts = surface_facts(live, _record(live, "inspect_prompt_targets"))
    for fact in facts:
        assert fact.surface.member.path is not EntryPath.PLANNER
        paths = {leaf.path for leaf in fact.result_leaves if leaf.projection == "result"}
        assert ("data", "state_id") in paths
        for key in ("length_chars", "size_bytes", "sha256"):
            assert ("data", "targets", "*", key) in paths
        for key in ("kind", "node_id", "option", "part_index"):
            assert ("data", "targets", "*", "target", key) in paths
        assert ("data", "targets", "*", "text") not in paths
        mcp = fact.surface.member.path is EntryPath.MCP
        assert (ResultLeaf("mcp", ("isError",)) in fact.result_leaves) is mcp
        assert (ResultLeaf("mcp", ("state",)) in fact.result_leaves) is mcp


def test_grammar_marker_is_wire_only_and_returned_reference_is_teaching(live: RegistrarSnapshot) -> None:
    facts = surface_facts(live, _record(live, "get_expression_grammar"))
    for fact in facts:
        assert get_expression_grammar() in fact.teaching
        assert ResultLeaf("result", ("data", "grammar")) in fact.result_leaves
        assert "_elspeth_no_arguments" not in fact.arguments.json_text
        if fact.wire_schema is not None:
            keys = json.loads(fact.wire_schema.json_text)["properties"]
            assert ("_elspeth_no_arguments" in keys) is (fact.surface.member.dialect is ToolContractDialect.OPENAI_STRICT)


def test_unqualified_or_contradictory_record_cannot_produce_facts(live: RegistrarSnapshot) -> None:
    record = _record(live, "set_metadata")
    for invalid in (
        _record(live, "list_sources"),
        replace(record, registrar=Registrar.ASYNC),
        replace(record, kind=ToolKind.DISCOVERY),
        replace(record, members=record.members[1:]),
    ):
        with pytest.raises(ValueError, match=invalid.tool.value):
            surface_facts(live, invalid)
    with pytest.raises(ValueError, match="web_strict"):
        surface_facts(replace(live, web_strict=live.web_strict[::-1]), record)
