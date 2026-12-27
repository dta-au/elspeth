"""F1 obligations come from owned surface and schema facts before YAML binding."""

from dataclasses import replace

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary.constraints import refusals
from elspeth.web.composer.tool_dictionary.eligibility import (
    AdmissionMode,
    Carrier,
    EligibilityRow,
    EntryMember,
    EntryPath,
    Lifecycle,
    OfferProfile,
    Reach,
    SurfaceCapability,
    SurfaceKey,
    ToolEligibility,
)
from elspeth.web.composer.tool_dictionary.floor import (
    MANDATORY_FLOOR,
    CarriedEnvelope,
    Presence,
    ResultLeaf,
    StoredCall,
    SurfaceFacts,
    compile_floor,
    partition_floor,
)
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, Registrar, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import ClaimRef, InventoryRecord, ProofCell, RequirementKind, Scenario, SchemaDocument
from elspeth.web.composer.tools.declarations import ToolKind

_OWNER = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "execute_tool"))
_TOOL = ToolId("synthetic")
_MEMBER = EntryMember(EntryPath.DIRECT, None)
_DIRECT = SurfaceKey(_MEMBER, AdmissionMode.DEFAULT, Lifecycle.CALL, OfferProfile.DIRECT, Carrier.DIRECT)
_ROW = EligibilityRow(_DIRECT, SurfaceCapability.CALLABLE, Reach.ELIGIBLE, _OWNER)
_RECORD = InventoryRecord(_TOOL, Registrar.DECLARED, ToolKind.DISCOVERY, (ClaimRef(_TOOL, "rule"),), (_MEMBER,))
_SCHEMA = SchemaDocument(
    _OWNER,
    '{"type":"object","additionalProperties":false,"required":["x","y"],"properties":'
    '{"x":{"type":"integer","minimum":0},"y":{"type":"array","items":{"$ref":"#/$defs/T"}}},'
    '"$defs":{"T":{"anyOf":[{"type":"string","minLength":1},{"type":"null"}]}}}',
)


def test_two_refused_items_cannot_hide_one_anothers_branch_failures() -> None:
    path = ("properties", "y", "items", "anyOf", "0", "minLength")
    assert path in refusals(_SCHEMA, {"x": 0, "y": [""]})[1]
    for items in ([2, ""], ["", 2]):
        assert path not in refusals(_SCHEMA, {"x": 0, "y": items})[1]


_FACTS = SurfaceFacts(
    _TOOL,
    _DIRECT,
    _SCHEMA,
    (
        ResultLeaf("public", ("data", "x"), Presence.ALWAYS),
        ResultLeaf("public", ("data", "y"), Presence.OPTIONAL),
        ResultLeaf("history", ("data", "y"), Presence.NEVER),
    ),
    (CarriedEnvelope("public", (("validation", "errors"),)),),
    ("description", "usage"),
    audited=False,
    cacheable=True,
    credit_bearing=False,
    mutating=False,
    widenings=("patch",),
)


def test_f1_floor_covers_the_closed_registrar_kind_map() -> None:
    expected = {(Registrar.DECLARED, kind) for kind in ToolKind}
    assert set(MANDATORY_FLOOR) == expected | {(registrar, None) for registrar in Registrar if registrar is not Registrar.DECLARED}
    with pytest.raises(ValueError, match="registrar"):
        compile_floor(replace(_RECORD, kind=None), ToolEligibility((_ROW,)), (_FACTS,))


def test_f1_complete_constraint_paths_and_projection_leaves() -> None:
    cells = compile_floor(_RECORD, ToolEligibility((_ROW,)), (_FACTS,))
    assert {cell.subject for cell in cells if cell.scenario is Scenario.CONSTRAINT} == {
        ("semantic", "type"),
        ("semantic", "additionalProperties"),
        ("semantic", "required", "x"),
        ("semantic", "required", "y"),
        ("semantic", "properties", "x", "type"),
        ("semantic", "properties", "x", "minimum"),
        ("semantic", "properties", "y", "type"),
        ("semantic", "properties", "y", "items", "anyOf"),
        ("semantic", "properties", "y", "items", "anyOf", "0", "type"),
        ("semantic", "properties", "y", "items", "anyOf", "0", "minLength"),
        ("semantic", "properties", "y", "items", "anyOf", "1", "type"),
    }
    # Two cells for every leaf. A state that cannot happen is still asked for: no run may show it.
    assert [cell.subject for cell in cells if cell.scenario is Scenario.PRESENT] == [
        ("public", "data", "x"),
        ("public", "data", "y"),
        ("history", "data", "y", "never present"),
    ]
    assert [cell.subject for cell in cells if cell.scenario is Scenario.ABSENT] == [
        ("public", "data", "x", "never absent"),
        ("public", "data", "y"),
        ("history", "data", "y"),
    ]
    assert [cell.subject for cell in cells if cell.scenario is Scenario.CARRIED] == [("public",)]
    assert {cell.subject for cell in cells if cell.kind is RequirementKind.TEACHING} == {("description",), ("usage",)}
    assert {cell.subject for cell in cells if cell.kind is RequirementKind.WIDENING} == {("patch",)}
    assert {cell.kind for cell in cells} >= {RequirementKind.ARGUMENTS, RequirementKind.REFUSAL, RequirementKind.IDENTITY}


def test_f1_a_leaf_that_becomes_optional_asks_for_new_proof() -> None:
    certain, _, _ = _FACTS.result_leaves
    before = compile_floor(_RECORD, ToolEligibility((_ROW,)), (replace(_FACTS, result_leaves=(certain,)),))
    loose = replace(certain, presence=Presence.OPTIONAL)
    after = compile_floor(_RECORD, ToolEligibility((_ROW,)), (replace(_FACTS, result_leaves=(loose,)),))
    assert len(before) == len(after)
    assert [cell.subject for cell in set(after) - set(before)] == [("public", "data", "x")]


@pytest.mark.parametrize(
    "envelope",
    [
        CarriedEnvelope("", (("validation", "errors"),)),
        CarriedEnvelope("public", ()),
        # A position the tool owns cannot be handed to the shared case.
        CarriedEnvelope("public", (("data", "x"),)),
    ],
)
def test_f1_invalid_carried_envelope_is_refused(envelope: CarriedEnvelope) -> None:
    with pytest.raises(ValueError, match="carried envelope"):
        compile_floor(_RECORD, ToolEligibility((_ROW,)), (replace(_FACTS, carried=(envelope,)),))


@pytest.mark.parametrize("marker", ["never absent", "never present"])
def test_f1_a_result_key_cannot_imitate_a_marker(marker: str) -> None:
    leaf = ResultLeaf("public", ("data", marker), Presence.OPTIONAL)
    with pytest.raises(ValueError, match="projection leaf"):
        compile_floor(_RECORD, ToolEligibility((_ROW,)), (replace(_FACTS, result_leaves=(leaf,)),))


def test_f1_member_and_mode_coverage_is_independent_of_supplied_facts() -> None:
    audited = replace(_DIRECT, carrier=Carrier.AUDITED, admission=AdmissionMode.SCHEMA_RETURNING)
    both = ToolEligibility((_ROW, replace(_ROW, surface=audited)))
    with pytest.raises(ValueError, match="surface"):
        compile_floor(_RECORD, both, (_FACTS,))
    with pytest.raises(ValueError, match="member"):
        compile_floor(_RECORD, ToolEligibility(()), ())
    with pytest.raises(ValueError, match="duplicate"):
        compile_floor(_RECORD, both, (_FACTS, _FACTS))
    cells = compile_floor(replace(_RECORD, kind=ToolKind.MUTATION), both, (_FACTS, replace(_FACTS, surface=audited)))
    for surface in (_DIRECT, audited):
        scenarios = {cell.scenario for cell in cells if cell.surface == surface}
        assert scenarios >= {Scenario.ADMITTED, Scenario.SUCCESS, Scenario.REFUSAL, Scenario.EQUAL_CONTENT, Scenario.LIFECYCLE}
    assert any(cell.surface == audited and cell.scenario is Scenario.AUDIT for cell in cells)


@pytest.mark.parametrize("presence", Presence)
def test_f1_what_a_tool_decides_is_asked_beside_whether_it_is_there(presence: Presence) -> None:
    leaves = (
        ResultLeaf("public", ("version",), presence),
        ResultLeaf("public", ("success",), presence),
        ResultLeaf("public", ("data", "version"), presence),
    )
    cells = compile_floor(_RECORD, ToolEligibility((_ROW,)), (replace(_FACTS, result_leaves=leaves),))
    assert [cell.subject for cell in cells if cell.scenario is Scenario.DECIDED] == [("public", "version")]
    assert sum(cell.scenario in (Scenario.PRESENT, Scenario.ABSENT) for cell in cells) == 6


def test_f1_facts_of_another_tool_are_refused() -> None:
    with pytest.raises(ValueError, match="facts belong to another tool: synthetic"):
        compile_floor(_RECORD, ToolEligibility((_ROW,)), (replace(_FACTS, tool=ToolId("other")),))


def test_f1_strict_wire_and_semantic_constraints_are_independent() -> None:
    member = EntryMember(EntryPath.WEB, ToolContractDialect.OPENAI_STRICT)
    web = SurfaceKey(member, AdmissionMode.ADAPTER, Lifecycle.CALL, OfferProfile.FULL, Carrier.WEB_TURN)
    eligibility = ToolEligibility((replace(_ROW, surface=web),))
    facts = replace(_FACTS, surface=web)
    record = replace(_RECORD, members=(member,))
    with pytest.raises(ValueError, match="wire"):
        compile_floor(record, eligibility, (facts,))
    schema = SchemaDocument(_OWNER, '{"type":"object","required":["marker"]}')
    cells = compile_floor(record, eligibility, (replace(facts, wire_schema=schema, model_schema=_SCHEMA),))
    assert {cell.subject[0] for cell in cells if cell.scenario is Scenario.CONSTRAINT} == {"model", "wire", "semantic"}


def test_f1_exclusions_require_negative_and_positive_control_without_claiming_execution() -> None:
    excluded = replace(_DIRECT, member=EntryMember(EntryPath.DISCOVERY, None))
    eligibility = ToolEligibility((_ROW, replace(_ROW, surface=excluded, reach=Reach.EXCLUDED)))
    cells = compile_floor(_RECORD, eligibility, (_FACTS,))
    assert {cell.scenario for cell in cells if cell.surface == excluded} == {Scenario.EXCLUDED, Scenario.SIBLING}
    with pytest.raises(ValueError, match="surface"):
        compile_floor(_RECORD, eligibility, (_FACTS, replace(_FACTS, surface=excluded)))


@pytest.mark.parametrize("schema", ['{"$ref":"#/$defs/missing"}', '{"$ref":"https://invalid.example/schema"}'])
def test_f1_unresolved_reference_never_erases_constraints(schema: str) -> None:
    with pytest.raises(ValueError, match="reference"):
        compile_floor(_RECORD, ToolEligibility((_ROW,)), (replace(_FACTS, arguments=SchemaDocument(_OWNER, schema)),))


@pytest.mark.parametrize("facts", [replace(_FACTS, result_leaves=()), replace(_FACTS, teaching=())])
def test_f1_empty_projection_or_teaching_inventory_refused(facts: SurfaceFacts) -> None:
    with pytest.raises(ValueError, match=r"projection|teaching"):
        compile_floor(_RECORD, ToolEligibility((_ROW,)), (facts,))


def test_f1_conflicting_flags_cannot_remove_owned_obligations() -> None:
    facts = replace(_FACTS, cacheable=False, credit_bearing=False, audited=False, mutating=False)
    cells = compile_floor(replace(_RECORD, kind=ToolKind.MUTATION), ToolEligibility((_ROW,)), (facts,))
    assert {cell.scenario for cell in cells} >= {Scenario.IDENTITY, Scenario.AUDIT, Scenario.EQUAL_CONTENT, Scenario.LIFECYCLE}


@pytest.mark.parametrize("registrar", [Registrar.ASYNC, Registrar.MCP_MANAGEMENT, Registrar.PLANNER_CONTROL])
def test_f1_external_mutation_applicability_requires_proof_even_without_a_descriptor(registrar: Registrar) -> None:
    record = replace(_RECORD, registrar=registrar, kind=None)
    for mutating in (True, False):
        facts = replace(_FACTS, mutating=mutating)
        cells = compile_floor(record, ToolEligibility((_ROW,)), (facts,))
        assert {cell.scenario for cell in cells} >= {Scenario.LIFECYCLE, Scenario.EQUAL_CONTENT}


def test_f1_listing_is_a_reach_check_not_an_executable_member() -> None:
    listed = replace(_ROW, capability=SurfaceCapability.LISTED)
    with pytest.raises(ValueError, match="member"):
        compile_floor(_RECORD, ToolEligibility((listed,)), ())
    cells = compile_floor(_RECORD, ToolEligibility((listed, _ROW)), (_FACTS,))
    assert [cell.kind for cell in cells if cell.capability is SurfaceCapability.LISTED] == [RequirementKind.REACH]


_MCP = replace(_DIRECT, member=EntryMember(EntryPath.MCP, None), admission=AdmissionMode.ADAPTER, carrier=Carrier.MCP_CALL)
_REPLAY = replace(
    _DIRECT,
    member=EntryMember(EntryPath.APPROVAL_REPLAY, None),
    admission=AdmissionMode.ADAPTER,
    lifecycle=Lifecycle.ACCEPT,
    carrier=Carrier.AUDITED,
)
_BOTH = ToolEligibility((replace(_ROW, surface=_MCP), replace(_ROW, surface=_REPLAY, capability=SurfaceCapability.REPLAYABLE)))
_TWO = replace(_RECORD, kind=ToolKind.MUTATION, members=_BOTH.members)
_SENDS = replace(_FACTS, surface=_MCP, mutating=True)
_RUNS_STORED = replace(_SENDS, surface=_REPLAY, stored=StoredCall(draft_bound=True))
_ONLY_SENT = {Scenario.CONSTRAINT, Scenario.TEACHING, Scenario.WIDENING}


def _on(cells: tuple[ProofCell, ...], surface: SurfaceKey) -> set[tuple[RequirementKind, Scenario, tuple[str, ...]]]:
    return {(cell.kind, cell.scenario, cell.subject) for cell in cells if cell.surface == surface}


def test_a_stored_call_owes_what_no_model_sends_nowhere_but_where_it_is_sent() -> None:
    facts = (_SENDS, _RUNS_STORED)
    whole, none = partition_floor(_TWO, _BOTH, (_SENDS, replace(_RUNS_STORED, stored=None)))
    assert none == ()
    owed, exemptions = partition_floor(_TWO, _BOTH, facts)
    unsent = tuple(item.duty for item in exemptions)
    assert {cell.surface for cell in unsent} == {_REPLAY} and {cell.scenario for cell in unsent} == _ONLY_SENT
    # Nothing falls between the two: what is no longer owed is listed, and the surface that a model reaches keeps all of it.
    assert not set(owed) & set(unsent) and set(whole) <= set(owed) | set(unsent)
    assert _on(owed, _MCP) == _on(whole, _MCP) >= _on(unsent, _REPLAY)
    assert _on(owed, _REPLAY) - _on(whole, _REPLAY) == {
        (RequirementKind.EFFECTS, Scenario.STORED_CALL, ("the same call",)),
        (RequirementKind.EFFECTS, Scenario.STORED_CALL, ("the same call after a restart",)),
        (RequirementKind.EFFECTS, Scenario.STORED_CALL, ("accepted again",)),
        (RequirementKind.REFUSAL, Scenario.STORED_REFUSAL, ("first draft",)),
        (RequirementKind.REFUSAL, Scenario.STORED_REFUSAL, ("refused arguments",)),
        (RequirementKind.REFUSAL, Scenario.STORED_REFUSAL, ("another draft",)),
        (RequirementKind.REFUSAL, Scenario.STORED_DAMAGE, ("proposal",)),
        (RequirementKind.REFUSAL, Scenario.STORED_DAMAGE, ("creation event",)),
    }


def test_a_stored_change_of_a_file_owes_what_happens_when_the_file_moved_on() -> None:
    cells = compile_floor(_TWO, _BOTH, (_SENDS, replace(_RUNS_STORED, stored=StoredCall(draft_bound=False))))
    changes = {cell.subject for cell in cells if cell.scenario is Scenario.STORED_REFUSAL}
    assert changes == {("refused arguments",), ("another draft",), ("another file",), ("no file",)}
    effects = {cell.subject for cell in cells if cell.scenario is Scenario.STORED_CALL}
    assert ("first draft",) in effects and ("another draft",) not in effects


@pytest.mark.parametrize(
    "lost",
    [
        replace(_SENDS, teaching=("description",)),
        replace(_SENDS, widenings=()),
        replace(_SENDS, arguments=SchemaDocument(_OWNER, '{"type":"object","additionalProperties":false}')),
        replace(_SENDS, stored=StoredCall(draft_bound=True)),
    ],
    ids=["teaching", "widening", "constraint", "sent-is-stored"],
)
def test_a_duty_that_no_surface_owes_is_an_error(lost: SurfaceFacts) -> None:
    """The surface that a model reaches lost one duty. The stored call may not take the last place of it away."""
    message = "only approval replay" if lost.stored else "obligations that no surface owes: synthetic"
    with pytest.raises(ValueError, match=message):
        compile_floor(_TWO, _BOTH, (lost, _RUNS_STORED))


def test_a_plain_python_call_is_no_place_where_a_model_sends_the_call() -> None:
    eligibility = ToolEligibility((_ROW, _BOTH.rows[1]))
    with pytest.raises(ValueError, match="obligations that no surface owes"):
        compile_floor(replace(_TWO, members=eligibility.members), eligibility, (replace(_FACTS, mutating=True), _RUNS_STORED))
