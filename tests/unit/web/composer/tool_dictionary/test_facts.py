"""Independent expectations for the first three executable dictionary references."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, NotRequired, ReadOnly, Required, TypedDict

import pytest
from pydantic import BaseModel, Field, JsonValue, ValidationError, create_model

from elspeth.composer_mcp.session_tools import SESSION_TOOL_DEFS, SESSION_TOOL_EFFECTS, SESSION_TOOL_MODELS
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath, Lifecycle, Reach, SurfaceCapability, eligibility_for
from elspeth.web.composer.tool_dictionary.floor import Presence, StoredCall, SurfaceFacts, compile_floor, partition_floor
from elspeth.web.composer.tool_dictionary.owners import Registrar, ToolId, resolve_owner
from elspeth.web.composer.tool_dictionary.records import ClaimRef, InventoryRecord, Scenario
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS, should_augment_with_plugin_schemas
from elspeth.web.composer.tools.declarations import ToolKind
from elspeth.web.composer.tools.generation import get_expression_grammar
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.composer.tools.prompt_target_responses import PromptTargetsResponse
from elspeth.web.sessions.schemas import AcceptProposalRequest, CompositionProposalResponse
from tests.unit.web.composer.tool_dictionary import facts as facts_module
from tests.unit.web.composer.tool_dictionary.facts import _presence, _shape, accept_request_fields, surface_facts
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REFERENCES = ("set_metadata", "inspect_prompt_targets", "get_expression_grammar")
_SOURCE = Path(__file__).resolve().parents[5] / "src"


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def _record(snapshot: RegistrarSnapshot, name: str) -> InventoryRecord:
    tool = ToolId(name)
    return InventoryRecord(
        tool, snapshot.origins()[name], dict(snapshot.declared_kinds).get(name), (), eligibility_for(snapshot, name).members
    )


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


# Written by hand from the answers as a caller reads them. A question mark says that the key can be missing or null.
_READS = {
    "list_transforms": "available available/*/name available/*/description available/*/capability_tags available/*/web_config_authority "
    "available/*/policy_capabilities available/*/policy_capabilities/*/capability available/*/policy_capabilities/*/control_role? "
    "available/*/policy_capabilities/*/blocks_positive_detection prohibited prohibited/*/name prohibited/*/reason "
    "prohibited/*/explanation details_tool",
    "get_audit_info": "enabled composer_modifiable summary audit_export_summary",
    "get_plugin_assistance": "plugin_type plugin_name issue_code? summary? suggested_fixes examples examples/*/title examples/*/before? "
    "examples/*/after? composer_hints composer_hints/*/text composer_hints/*/requires_tools",
    "list_composer_blobs": "blobs blobs/*/blob_id blobs/*/filename blobs/*/mime_type blobs/*/size_bytes blobs/*/content_hash",
    "list_blobs": "*/id */filename */mime_type */size_bytes */status */created_by */creation_modality",
    "list_models": "models? count? truncated? providers? total_models? hint?",
    "read_attachment": "blob_id filename mime_type content truncated size_bytes created_by creation_modality content_hash total_chars "
    "start_char end_char next_offset_chars?",
}


@pytest.mark.parametrize("name", _READS)
def test_the_answer_of_a_read_has_the_positions_of_its_own_type(live: RegistrarSnapshot, name: str) -> None:
    for fact in surface_facts(live, _record(live, name)):
        data = {leaf.path[1:]: leaf.presence for leaf in fact.result_leaves if leaf.projection == "result" and leaf.path[0] == "data"}
        assert data.pop(()) is Presence.ALWAYS
        told = {"/".join(path) + ("" if presence is Presence.ALWAYS else "?") for path, presence in data.items()}
        assert told == set(_READS[name].split())


def test_every_declared_read_has_facts_and_a_floor(live: RegistrarSnapshot) -> None:
    reads = {tool.name for tool in _REGISTERED_TOOLS if not isinstance(tool.response_contract, MutationResponseContract)}
    assert len(reads) == 21 and reads == {name for name, kind in live.declared_kinds if not kind.value.endswith("mutation")}
    for name in sorted(reads):
        record = _record(live, name)
        facts = surface_facts(live, record)
        assert compile_floor(record, eligibility_for(live, name), facts)
        assert not any(fact.mutating for fact in facts)


type _Alias = tuple[int | None, ...]


class _Inner(TypedDict):
    kept: str


class _Keys(TypedDict, total=False):
    sure: Required[int]
    maybe: str


class _Nested(TypedDict):
    left_out: NotRequired[int]
    nothing: ReadOnly[str | None]
    plain: JsonValue
    one_of: Literal["a", None]
    counted: _Alias
    rows: list[_Inner]
    keyed: Mapping[str, _Inner]
    either: _Inner | _Keys


@dataclass(frozen=True)
class _Owned:
    inner: _Keys
    pair: tuple[int, _Inner]


@pytest.mark.parametrize(
    ("kind", "told"),
    [
        (_Keys, "sure maybe?"),
        (
            _Nested,
            "left_out? nothing? plain? one_of? counted rows rows/*/kept keyed keyed/*/kept either either/kept? either/sure? either/maybe?",
        ),
        (_Owned, "inner inner/sure inner/maybe? pair pair/*/kept?"),
        (list[_Inner], "*/kept"),
        (JsonValue, ""),
    ],
    ids=["totality", "nested", "owned", "list", "plain-json"],
)
def test_a_type_says_where_its_keys_are_and_which_can_be_missing(kind: Any, told: str) -> None:
    found = {"/".join(path) + ("" if presence is Presence.ALWAYS else "?") for path, presence in _shape(kind).items()}
    assert found == set(told.split())


class _Loop(TypedDict):
    again: list[_Loop]


@pytest.mark.parametrize("kind", [_Loop, set[int]], ids=["contains-itself", "unknown-form"])
def test_a_type_that_nobody_can_read_out_has_no_facts(kind: Any) -> None:
    with pytest.raises(ValueError, match="unsupported response type"):
        _shape(kind)


@pytest.mark.parametrize("default", [Field(default=0), Field(default_factory=list)], ids=["value", "factory"])
def test_a_read_with_a_default_that_is_not_null_has_no_facts(default: Any) -> None:
    with pytest.raises(ValueError, match="unsupported response default: count"):
        _shape(create_model("Answer", count=(Any, default)))


def test_session_facts_follow_the_live_arguments_and_typed_answers(live: RegistrarSnapshot) -> None:
    answers = {
        "new_session": "success data data/name data/session_id state",
        "save_session": "success data? data/session_id state? error? code? requested_session_id? active_session_id?",
        "load_session": "success data? data/session_id error? state",
        "delete_session": "success data? data/session_id error? state",
        "list_sessions": "success data data/sessions data/sessions/*/session_id data/sessions/*/name data/sessions/*/version state",
        "generate_yaml": "success data? error? validation? state",
    }
    assert {d["name"] for d in SESSION_TOOL_DEFS} == answers.keys()
    for definition in SESSION_TOOL_DEFS:
        name = definition["name"]
        record = _record(live, name)
        (fact,) = surface_facts(live, record)
        assert fact.surface.member.path is EntryPath.MCP and fact.audited
        assert json.loads(fact.arguments.json_text) == definition["parameters"]
        assert fact.model_schema and json.loads(fact.model_schema.json_text) == SESSION_TOOL_MODELS[name].model_json_schema()
        assert definition["description"] in fact.teaching
        effect = SESSION_TOOL_EFFECTS[name]
        assert fact.mutating is (effect.saved_sessions or effect.draft)
        for projection in ("result", "mcp"):
            keys = {
                "/".join(leaf.path) + ("?" if leaf.presence is Presence.OPTIONAL else "")
                for leaf in fact.result_leaves
                if leaf.projection == projection
            }
            transport = {"content/*/type", "content/*/text", "isError"} if projection == "mcp" else set()
            assert keys == set(answers[name].split()) | transport
            (paths,) = (item.paths for item in fact.carried if item.projection == projection)
            assert ("state", "nodes") in paths
            assert (("validation", "errors", "*", "message") in paths) is (name == "generate_yaml")
        assert compile_floor(record, eligibility_for(live, name), (fact,))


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
        replace(record, tool=ToolId("list_sessions")),
        replace(record, registrar=Registrar.ASYNC),
        replace(record, kind=ToolKind.DISCOVERY),
        replace(record, members=record.members[1:]),
    ):
        with pytest.raises(ValueError, match=invalid.tool.value):
            surface_facts(live, invalid)
    with pytest.raises(ValueError, match="web_strict"):
        surface_facts(replace(live, web_strict=live.web_strict[::-1]), record)


def test_the_request_to_accept_a_proposal_brings_no_arguments() -> None:
    assert accept_request_fields() == (("body", "draft_hash"), ("path", "proposal_id"), ("path", "session_id"))
    with pytest.raises(ValidationError):
        AcceptProposalRequest.model_validate({"arguments": {"patch": {"name": "Another"}}})


def test_an_accepted_proposal_owes_less_and_each_duty_is_owed_elsewhere(live: RegistrarSnapshot) -> None:
    """Counted from the live tools. ``compile_floor`` refuses a duty that would be owed nowhere."""
    stored, unsent = {}, {}
    for name in live.proposal:
        record, eligibility = _record(live, name), eligibility_for(live, name)
        facts = surface_facts(live, record)
        kept = {fact.stored for fact in facts if fact.surface.member.path is EntryPath.APPROVAL_REPLAY}
        assert {fact.stored for fact in facts if fact.surface.member.path is not EntryPath.APPROVAL_REPLAY} == {None}
        (stored[name],) = kept
        owed, exemptions = partition_floor(record, eligibility, facts)
        cells = tuple(item.duty for item in exemptions)
        assert {cell.surface.member.path for cell in cells} <= {EntryPath.APPROVAL_REPLAY}
        full = compile_floor(record, eligibility, tuple(replace(fact, stored=None) for fact in facts))
        assert set(full) - set(owed) == set(cells) and len(cells) == len(set(cells))
        unsent[name] = len(cells)
    # Its proposal holds a prepared pipeline and not the call, and it has a commit of its own.
    assert stored.pop("set_pipeline") is None and unsent.pop("set_pipeline") == 0
    files = {name for name, call in stored.items() if call == StoredCall(draft_bound=False)}
    assert files == {"update_blob", "delete_blob"}
    assert {stored[name] for name in stored.keys() - files} == {StoredCall(draft_bound=True)}
    assert len(stored) == 20 and all(unsent.values())


@pytest.mark.parametrize("fields", [{"draft_hash", "arguments"}, set()], ids=["brings-more", "brings-nothing"])
def test_a_request_of_another_form_takes_every_exemption_back(
    live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch, fields: set[str]
) -> None:
    record, eligibility = _record(live, "set_metadata"), eligibility_for(live, "set_metadata")
    assert partition_floor(record, eligibility, surface_facts(live, record))[1]
    monkeypatch.setattr(facts_module, "accept_request_fields", lambda: frozenset(fields))
    changed = surface_facts(live, record)
    cells, exemptions = partition_floor(record, eligibility, changed)
    assert exemptions == ()
    owed = {cell.scenario for cell in cells if cell.surface.lifecycle is Lifecycle.ACCEPT}
    assert {Scenario.CONSTRAINT, Scenario.TEACHING} < owed and Scenario.STORED_CALL not in owed
