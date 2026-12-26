"""Independent expectations for the first three executable dictionary references."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field, create_model

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath, Lifecycle, Reach, SurfaceCapability, eligibility_for
from elspeth.web.composer.tool_dictionary.floor import Presence, SurfaceFacts, compile_floor
from elspeth.web.composer.tool_dictionary.owners import Registrar, ToolId, resolve_owner
from elspeth.web.composer.tool_dictionary.records import ClaimRef, InventoryRecord, Scenario
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS, should_augment_with_plugin_schemas
from elspeth.web.composer.tools.declarations import ToolKind
from elspeth.web.composer.tools.generation import get_expression_grammar
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.composer.tools.prompt_target_responses import PromptTargetsResponse
from elspeth.web.sessions.schemas import CompositionProposalResponse
from tests.unit.web.composer.tool_dictionary.facts import _presence, surface_facts
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REFERENCES = ("set_metadata", "inspect_prompt_targets", "get_expression_grammar")
_SOURCE = Path(__file__).resolve().parents[5] / "src"


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def _record(snapshot: RegistrarSnapshot, name: str) -> InventoryRecord:
    tool = ToolId(name)
    return InventoryRecord(tool, Registrar.DECLARED, dict(snapshot.declared_kinds)[name], (), eligibility_for(snapshot, name).members)


def _positions(fact: SurfaceFacts) -> set[tuple[str, tuple[str, ...]]]:
    return {(leaf.projection, leaf.path) for leaf in fact.result_leaves}


def _presence_of(live: RegistrarSnapshot, name: str, projection: str, *path: str) -> set[Presence]:
    """What a call says. A staged write answers with its proposal, which has keys of its own."""
    facts = (fact for fact in surface_facts(live, _record(live, name)) if fact.surface.lifecycle is Lifecycle.CALL)
    return {leaf.presence for fact in facts for leaf in fact.result_leaves if (leaf.projection, leaf.path) == (projection, path)}


def test_presence_follows_the_response_types_and_the_deciding_code(live: RegistrarSnapshot) -> None:
    always, optional, never = {Presence.ALWAYS}, {Presence.OPTIONAL}, {Presence.NEVER}
    # Own data: required, defaulted, nullable, and a key that only one kind of target has.
    assert _presence_of(live, "set_metadata", "result", "data") == always
    assert _presence_of(live, "set_metadata", "result", "data", "changed_fields") == always
    assert _presence_of(live, "set_metadata", "result", "data", "message") == optional
    assert _presence_of(live, "inspect_prompt_targets", "result", "data", "state_id") == optional
    assert _presence_of(live, "inspect_prompt_targets", "result", "data", "targets", "*", "sha256") == always
    assert _presence_of(live, "inspect_prompt_targets", "result", "data", "targets", "*", "target", "node_id") == always
    assert _presence_of(live, "inspect_prompt_targets", "result", "data", "targets", "*", "target", "part_index") == optional
    # A write without data models: only the mode that returns refused arguments as a result has data.
    assert _presence_of(live, "remove_edge", "result", "data") == never | optional
    assert _presence_of(live, "remove_edge", "mcp", "data") == never
    # Envelope keys that the dispatcher decides by the tool's name.
    assert _presence_of(live, "get_expression_grammar", "web", "validation_guidance") == never
    assert _presence_of(live, "set_metadata", "web", "validation_guidance") == optional
    for name in ("set_metadata", "create_blob"):
        assert _presence_of(live, name, "result", "validation_delta") == always
    assert _presence_of(live, "get_expression_grammar", "result", "validation_delta") == optional
    for name in ("set_metadata", "upsert_node"):
        expected = optional if should_augment_with_plugin_schemas(name) else never
        assert _presence_of(live, name, "web", "plugin_schemas") == expected
    assert should_augment_with_plugin_schemas("upsert_node") and not should_augment_with_plugin_schemas("set_metadata")
    # Only the bounded file reads leave validation out.
    assert _presence_of(live, "get_expression_grammar", "web", "validation") == always
    # Nothing forbids a read to send this key, so its absence is not computed. It needs a reviewed reason.
    assert _presence_of(live, "get_expression_grammar", "web", "applied_component") == optional


def _response_models() -> tuple[type[BaseModel], ...]:
    contracts = [tool.response_contract for tool in _REGISTERED_TOOLS if isinstance(tool.response_contract, MutationResponseContract)]
    writes = (model for contract in contracts for model in (*contract.success, *contract.failure))
    return tuple(dict.fromkeys((*writes, PromptTargetsResponse, CompositionProposalResponse)))


@pytest.mark.parametrize("model", _response_models(), ids=lambda model: model.__name__)
def test_a_position_with_a_default_can_be_absent(model: type[BaseModel]) -> None:
    """Such a position is null until it is filled, so that an answer which writes the default shows it as absent."""
    presence = _presence(model.model_json_schema())
    defaulted = {
        name: field.get_default(call_default_factory=True) for name, field in model.model_fields.items() if not field.is_required()
    }
    assert all(value is None for value in defaulted.values())
    assert all(presence[(name,)] is Presence.OPTIONAL for name in defaulted)


@pytest.mark.parametrize("default", [Field(default=0), Field(default_factory=list)], ids=["value", "factory"])
def test_a_default_that_is_not_null_has_no_known_presence(default: Any) -> None:
    model = create_model("Answer", count=(Any, default))
    with pytest.raises(ValueError, match="unsupported response default: count"):
        _presence(model.model_json_schema())


def test_a_null_default_can_be_absent_even_if_the_type_forbids_null() -> None:
    model = create_model("Answer", count=(int, Field(default=None)), total=(int, ...))
    assert _presence(model.model_json_schema()) == {("count",): Presence.OPTIONAL, ("total",): Presence.ALWAYS}


def test_carried_positions_are_the_whole_nested_envelope(live: RegistrarSnapshot) -> None:
    for name in ("set_metadata", "inspect_prompt_targets"):
        for fact in surface_facts(live, _record(live, name)):
            for envelope in fact.carried:
                assert len(set(envelope.paths)) == len(envelope.paths)
                assert ("validation", "errors", "*", "message") in envelope.paths
                assert (("state", "nodes") in envelope.paths) is (envelope.projection == "mcp")
                assert not any(path[0] == "data" or len(path) == 1 for path in envelope.paths)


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
        mine = [cell for cell in cells if cell.surface == fact.surface]
        for scenario, impossible, marker in (
            (Scenario.PRESENT, Presence.NEVER, "never present"),
            (Scenario.ABSENT, Presence.ALWAYS, "never absent"),
        ):
            assert {cell.subject for cell in mine if cell.scenario is scenario} == {
                (leaf.projection, *leaf.path, marker) if leaf.presence is impossible else (leaf.projection, *leaf.path)
                for leaf in fact.result_leaves
            }
        decided = {cell.subject for cell in mine if cell.scenario is Scenario.DECIDED}
        projections = {leaf.projection for leaf in fact.result_leaves} - {"approval"}
        assert decided == {
            (projection, key)
            for projection in projections
            for key in ("affected_nodes", "applied_component", "post_call_hints", "validation_delta", "version")
        }
        carried = {cell.subject for cell in mine if cell.scenario is Scenario.CARRIED}
        # Every projection that carries the shared result envelope, and no other.
        assert carried == {(leaf.projection,) for leaf in fact.result_leaves if leaf.path == ("affected_nodes",)}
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
        leaves = _positions(fact)
        if fact.surface.lifecycle is Lifecycle.STAGE:
            assert ("web", ("data", "proposal_id")) in leaves
            # A change is answered with its proposal, equal content with the tool's own receipt.
            assert ("web", ("data", "changed_fields")) in leaves
            presence = {leaf.path: leaf.presence for leaf in fact.result_leaves if leaf.projection == "web"}
            assert presence["data",] is Presence.ALWAYS and presence["validation_delta",] is Presence.NEVER
            assert presence["data", "proposal_id"] is presence["data", "changed_fields"] is Presence.OPTIONAL
        elif fact.surface.lifecycle is Lifecycle.ACCEPT:
            assert ("approval", ("committed_state_id",)) in leaves
            assert ("approval", ("audit_event_id",)) in leaves
        else:
            assert ("result", ("data", "changed_fields")) in leaves
            assert ("result", ("data", "message")) in leaves
            assert ("web", ("data", "proposal_id")) not in leaves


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
        assert (("mcp", ("isError",)) in _positions(fact)) is mcp
        assert (("mcp", ("state",)) in _positions(fact)) is mcp


def test_grammar_marker_is_wire_only_and_returned_reference_is_teaching(live: RegistrarSnapshot) -> None:
    facts = surface_facts(live, _record(live, "get_expression_grammar"))
    for fact in facts:
        assert get_expression_grammar() in fact.teaching
        assert ("result", ("data", "grammar")) in _positions(fact)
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
