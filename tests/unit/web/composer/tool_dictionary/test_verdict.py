"""Synthetic proof of mandatory coverage and two-sided exception handling."""

from dataclasses import fields, replace

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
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
from elspeth.web.composer.tool_dictionary.floor import Presence, ResultLeaf, SurfaceFacts, assess_floor, partition_floor
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, Registrar, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import (
    SHARED_EXCEPTION,
    Binding,
    CaseRef,
    ClaimRef,
    DivergenceWitness,
    Exemption,
    FloorAssessment,
    InventoryRecord,
    InventoryVerdict,
    ObservationRef,
    ProofOutcome,
    Requirement,
    RequirementAssessment,
    Scenario,
    SchemaDocument,
    SharedNamespace,
    WitnessAssessment,
    evaluate_inventory,
)
from elspeth.web.composer.tools.declarations import ToolKind

_TOOL = ToolId("example")
_CLAIM = ClaimRef(_TOOL, "example.rule")
_OWNER = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "execute_tool"))
_MEMBER = EntryMember(EntryPath.DIRECT, None)
_SURFACE = SurfaceKey(_MEMBER, AdmissionMode.DEFAULT, Lifecycle.CALL, OfferProfile.DIRECT, Carrier.DIRECT)
_RECORD = InventoryRecord(_TOOL, Registrar.DECLARED, ToolKind.DISCOVERY, (_CLAIM,), (_MEMBER,))
_ELIGIBILITY = ToolEligibility((EligibilityRow(_SURFACE, SurfaceCapability.CALLABLE, Reach.ELIGIBLE, _OWNER),))
_FACTS = SurfaceFacts(
    _TOOL,
    _SURFACE,
    SchemaDocument(_OWNER, '{"type":"object","additionalProperties":false}'),
    (ResultLeaf("direct", ("success",), Presence.OPTIONAL),),
    (),
    ("description",),
    audited=False,
    cacheable=False,
    credit_bearing=False,
    mutating=False,
)
_INPUTS = (_RECORD, partition_floor(_RECORD, _ELIGIBILITY, (_FACTS,)))
_FLOOR = _INPUTS[1][0]


def _requirement(index: int, claim: ClaimRef = _CLAIM) -> Requirement:
    cell = _FLOOR[index]
    case = CaseRef(claim, f"case_{index}")
    return Requirement(claim, cell.kind, cell.surface, case, f"assert_{index}", (ObservationRef(_TOOL, case.case_id, "direct"),))


_BINDINGS = tuple(Binding(cell, _requirement(index)) for index, cell in enumerate(_FLOOR))
_PROOFS = tuple(RequirementAssessment(b.requirement, ProofOutcome.CONFORMS, b.requirement.observations) for b in _BINDINGS)


def _exception(requirement: Requirement, reproduced: bool = True, conforms: bool = False) -> WitnessAssessment:
    witness = DivergenceWitness(requirement.claim, requirement.case, requirement.observations, "reproduced", "repaired", _OWNER)
    return WitnessAssessment(witness, reproduced, conforms)


def test_g13_complete_synthetic_and_sparse_claims() -> None:
    assert [(cell.scenario, cell.subject) for cell in _FLOOR] == [
        (Scenario.ADMITTED, ()),
        (Scenario.REFUSAL, ()),
        (Scenario.SUCCESS, ()),
        (Scenario.REFUSAL, ()),
        (Scenario.AUDIT, ("unaudited",)),
        (Scenario.IDENTITY, ("no-cache", "no-credit")),
        (Scenario.CONSTRAINT, ("semantic", "type")),
        (Scenario.CONSTRAINT, ("semantic", "additionalProperties")),
        (Scenario.PRESENT, ("direct", "success")),
        (Scenario.ABSENT, ("direct", "success")),
        (Scenario.TEACHING, ("description",)),
    ]
    complete = assess_floor(*_INPUTS, _BINDINGS, _PROOFS)
    assert complete.complete and not complete.divergent
    assert not complete.missing and not complete.outstanding
    for kept in (0, 1):
        sparse = assess_floor(*_INPUTS, _BINDINGS[:kept], _PROOFS[:kept])
        assert not sparse.complete and sparse.missing == _FLOOR[kept:]
        assert sparse.outstanding == (_CLAIM,)


def test_g13_drop_case_and_missing_ordinary_evidence() -> None:
    dropped = assess_floor(*_INPUTS, _BINDINGS[:-1], _PROOFS[:-1])
    assert dropped.missing == (_FLOOR[-1],)
    unobserved = replace(_BINDINGS[-1].requirement, observations=())
    gap = Binding(_FLOOR[-1], unobserved)
    missing = RequirementAssessment(unobserved, ProofOutcome.MISSING, ())
    result = assess_floor(*_INPUTS, (*_BINDINGS[:-1], gap), (*_PROOFS[:-1], missing))
    assert not result.complete and result.missing == dropped.missing
    with pytest.raises(ValueError, match="observation"):
        assess_floor(*_INPUTS, (gap,), (replace(missing, outcome=ProofOutcome.CONFORMS),))


def test_g13_reviewed_addition_cannot_discharge_an_unrelated_floor_cell() -> None:
    extra = replace(_FLOOR[0], scenario=Scenario.REVIEWED, subject=("additional",))
    bindings = (Binding(extra, _BINDINGS[0].requirement), *_BINDINGS[1:])
    result = assess_floor(*_INPUTS, bindings, _PROOFS, reviewed=(extra,))
    assert result.missing == (_FLOOR[0],)
    # A binding cannot bring its own obligation along, or a claim could decide on how many paths it is asked.
    with pytest.raises(ValueError, match="unrecognized proof cell"):
        assess_floor(*_INPUTS, bindings, _PROOFS)
    with pytest.raises(ValueError, match="unbound"):
        assess_floor(*_INPUTS, _BINDINGS[1:], _PROOFS)
    with pytest.raises(ValueError, match="duplicate"):
        assess_floor(*_INPUTS, _BINDINGS, (*_PROOFS, _PROOFS[0]))


def test_g13_a_reviewed_addition_is_owed_also_if_nothing_binds_it() -> None:
    extra = replace(_FLOOR[0], scenario=Scenario.REVIEWED, subject=("additional",))
    result = assess_floor(*_INPUTS, _BINDINGS, _PROOFS, reviewed=(extra,))
    assert result.missing == (extra,) and not result.complete
    assert evaluate_inventory(_RECORD, result).verdict is InventoryVerdict.INVENTORY_ONLY
    elsewhere = replace(extra, surface=replace(_SURFACE, lifecycle=Lifecycle.STAGE))
    for invalid in ((extra, extra), (_FLOOR[0],), (replace(extra, subject=()),), (elsewhere,), (replace(extra, tool=ToolId("wrong")),)):
        with pytest.raises(ValueError, match="invalid reviewed addition"):
            assess_floor(*_INPUTS, _BINDINGS, _PROOFS, reviewed=invalid)


@pytest.mark.parametrize("observations", [(), (ObservationRef(_TOOL, "case_0", "other"),), (ObservationRef(_TOOL, "case_1", "direct"),)])
def test_g13_conformance_requires_exact_bound_evidence(observations: tuple[ObservationRef, ...]) -> None:
    with pytest.raises(ValueError, match="observation"):
        assess_floor(*_INPUTS, _BINDINGS, (replace(_PROOFS[0], observations=observations),))


def test_g13_recomputed_floor_rejects_stale_projection_or_identity() -> None:
    changed = replace(_FACTS, result_leaves=(ResultLeaf("history", ("success",), Presence.OPTIONAL),))
    for stale in (changed, replace(_FACTS, credit_bearing=True)):
        with pytest.raises(ValueError, match="unrecognized proof cell"):
            assess_floor(_RECORD, partition_floor(_RECORD, _ELIGIBILITY, (stale,)), _BINDINGS, _PROOFS)


def test_g13_missing_assessment_cannot_cite_unbound_observations() -> None:
    missing = replace(_PROOFS[0], outcome=ProofOutcome.MISSING, observations=_PROOFS[1].observations)
    with pytest.raises(ValueError, match="observation"):
        assess_floor(*_INPUTS, _BINDINGS, (missing,))


def test_g13_wrong_tool_even_with_matching_supplied_evidence() -> None:
    observations = (ObservationRef(ToolId("wrong"), "case_0", "direct"),)
    requirement = replace(_BINDINGS[0].requirement, observations=observations)
    proof = RequirementAssessment(requirement, ProofOutcome.CONFORMS, observations)
    with pytest.raises(ValueError, match="observation"):
        assess_floor(*_INPUTS, (Binding(_FLOOR[0], requirement),), (proof,))


def test_g13_remove_witness_and_two_sided_retirement() -> None:
    contradiction = replace(_PROOFS[0], outcome=ProofOutcome.CONTRADICTS)
    active = _exception(contradiction.requirement)
    result = assess_floor(*_INPUTS, _BINDINGS, (contradiction,), (active,))
    assert result.divergent and not result.complete
    assert result.missing == _FLOOR[1:]
    with pytest.raises(ValueError, match="witness"):
        assess_floor(*_INPUTS, _BINDINGS, (contradiction,))
    with pytest.raises(ValueError, match="unexplained"):
        assess_floor(*_INPUTS, _BINDINGS, (contradiction,), (replace(active, reproduced=False),))
    with pytest.raises(ValueError, match="stale"):
        assess_floor(*_INPUTS, _BINDINGS, _PROOFS, (replace(active, conforms=True),))
    with pytest.raises(ValueError, match="witness"):
        assess_floor(*_INPUTS, _BINDINGS, (), (active,))


def test_g13_inventory_placeholder_cannot_be_promoted_by_bindings() -> None:
    placeholder = ClaimRef(_TOOL, "qualification.complete")
    record = replace(_RECORD, claims=(placeholder,))
    bindings = tuple(Binding(cell, _requirement(index, placeholder)) for index, cell in enumerate(_FLOOR))
    proofs = tuple(RequirementAssessment(b.requirement, ProofOutcome.CONFORMS, b.requirement.observations) for b in bindings)
    with pytest.raises(ValueError, match="inventory"):
        assess_floor(record, partition_floor(record, _ELIGIBILITY, (_FACTS,)), bindings, proofs)


def test_g13_shared_framing_cannot_excuse_direct_authoring() -> None:
    shared = ClaimRef(SharedNamespace.SHARED, "framing.q1b_i")
    requirement = _requirement(0, shared)
    binding = Binding(_FLOOR[0], requirement)
    proof = RequirementAssessment(requirement, ProofOutcome.CONTRADICTS, requirement.observations)
    with pytest.raises(ValueError, match="shared framing"):
        assess_floor(*_INPUTS, (binding,), (proof,), (_exception(requirement),), shared_claims=(shared,))


@pytest.mark.parametrize("name", ["framing.q1b_i", "other"])
def test_g13_only_the_named_shared_framing_divergence_is_separate(name: str) -> None:
    shared = ClaimRef(SharedNamespace.SHARED, name)
    member = EntryMember(EntryPath.WEB, ToolContractDialect.NONE)
    surface = SurfaceKey(member, AdmissionMode.ADAPTER, Lifecycle.CALL, OfferProfile.FULL, Carrier.WEB_TURN)
    record = replace(_RECORD, members=(member,))
    eligibility = ToolEligibility((replace(_ELIGIBILITY.rows[0], surface=surface),))
    facts = (replace(_FACTS, surface=surface, wire_schema=_FACTS.arguments),)
    partition = partition_floor(record, eligibility, facts)
    floor = partition[0]
    requirement = replace(_requirement(0, shared), surface=surface)
    # The separate shared status must never replace a tool's ordinary proof.
    extra = replace(floor[0], scenario=Scenario.REVIEWED, subject=(name,))
    bindings = (Binding(extra, requirement),)
    proofs = (RequirementAssessment(requirement, ProofOutcome.CONTRADICTS, requirement.observations),)
    witnesses = (_exception(requirement),)
    with pytest.raises(ValueError, match="claim"):
        assess_floor(record, partition, bindings, proofs, witnesses, reviewed=(extra,))
    result = assess_floor(record, partition, bindings, proofs, witnesses, reviewed=(extra,), shared_claims=(shared,))
    assert result.missing == floor
    assert result.divergent == (name != "framing.q1b_i")
    assert result.shared_framing == (name == "framing.q1b_i")


def test_g13_complete_proof_computes_verified_and_any_gap_takes_it_away() -> None:
    verdict = evaluate_inventory(_RECORD, assess_floor(*_INPUTS, _BINDINGS, _PROOFS))
    assert verdict.verdict is InventoryVerdict.VERIFIED
    assert verdict.outstanding == () and not verdict.shared_exception
    assert verdict.entry_members == (_MEMBER,)
    for index in range(len(_BINDINGS)):
        bindings, proofs = (_BINDINGS[:index] + _BINDINGS[index + 1 :]), (_PROOFS[:index] + _PROOFS[index + 1 :])
        gap = evaluate_inventory(_RECORD, assess_floor(*_INPUTS, bindings, proofs))
        assert gap.verdict is InventoryVerdict.INVENTORY_ONLY
        assert gap.outstanding == (_CLAIM,)


def test_g13_a_tool_without_an_assessment_owes_every_claim() -> None:
    second = ClaimRef(_TOOL, "second.rule")
    verdict = evaluate_inventory(replace(_RECORD, claims=(_CLAIM, second)), None)
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY and verdict.outstanding == (_CLAIM, second)


def test_g13_a_proof_counts_only_for_the_tool_it_was_computed_for() -> None:
    complete = assess_floor(*_INPUTS, _BINDINGS, _PROOFS)
    with pytest.raises(ValueError, match="another tool"):
        evaluate_inventory(replace(_RECORD, tool=ToolId("wrong")), complete)


def test_g13_a_claim_added_after_the_proof_is_owed() -> None:
    complete = assess_floor(*_INPUTS, _BINDINGS, _PROOFS)
    added = ClaimRef(_TOOL, "added.rule")
    with pytest.raises(ValueError, match="other claims"):
        evaluate_inventory(replace(_RECORD, claims=(_CLAIM, added)), complete)


def test_g13_a_contradicted_rule_computes_divergent_and_stays_owed() -> None:
    contradiction = replace(_PROOFS[0], outcome=ProofOutcome.CONTRADICTS)
    result = assess_floor(*_INPUTS, _BINDINGS, (contradiction, *_PROOFS[1:]), (_exception(contradiction.requirement),))
    verdict = evaluate_inventory(_RECORD, result)
    assert verdict.verdict is InventoryVerdict.DIVERGENT and verdict.outstanding == (_CLAIM,)


@pytest.mark.parametrize("name", ["framing.q1b_i", "second.exception"])
def test_g13_verified_shows_the_one_shared_exception_and_admits_no_second(name: str) -> None:
    shared = ClaimRef(SharedNamespace.SHARED, name)
    member = EntryMember(EntryPath.WEB, ToolContractDialect.NONE)
    surface = SurfaceKey(member, AdmissionMode.ADAPTER, Lifecycle.CALL, OfferProfile.FULL, Carrier.WEB_TURN)
    record = replace(_RECORD, members=(member,))
    eligibility = ToolEligibility((replace(_ELIGIBILITY.rows[0], surface=surface),))
    facts = (replace(_FACTS, surface=surface, wire_schema=_FACTS.arguments),)
    partition = partition_floor(record, eligibility, facts)
    floor = partition[0]
    refs = (ObservationRef(_TOOL, "case", "web"),)
    own = tuple(
        Binding(cell, Requirement(_CLAIM, cell.kind, surface, CaseRef(_CLAIM, "case"), f"assert_{index}", refs))
        for index, cell in enumerate(floor)
    )
    requirement = Requirement(shared, floor[0].kind, surface, CaseRef(shared, "case"), "assert_shared", refs)
    extra = replace(floor[0], scenario=Scenario.REVIEWED, subject=(name,))
    bindings = (*own, Binding(extra, requirement))
    proofs = (
        *(RequirementAssessment(item.requirement, ProofOutcome.CONFORMS, refs) for item in own),
        RequirementAssessment(requirement, ProofOutcome.CONTRADICTS, refs),
    )
    result = assess_floor(record, partition, bindings, proofs, (_exception(requirement),), reviewed=(extra,), shared_claims=(shared,))
    assert result.missing == () and result.shared == (shared,)
    if name != "framing.q1b_i":
        assert result.divergent and not result.shared_framing
        with pytest.raises(ValueError, match="other shared claims"):
            evaluate_inventory(record, result)
        return
    assert shared == SHARED_EXCEPTION
    verdict = evaluate_inventory(record, result)
    assert verdict.verdict is InventoryVerdict.VERIFIED and verdict.shared_exception
    # A proof that never looked at the shared difference is no proof for a tool that has it.
    silent = assess_floor(record, partition, own, proofs[:-1])
    assert silent.complete
    with pytest.raises(ValueError, match="other shared claims"):
        evaluate_inventory(record, silent)
    # Leaving the shared difference unproved is a gap in the tool, never a silent pass.
    unproved = evaluate_inventory(record, assess_floor(record, partition, own, proofs[:-1], shared_claims=(shared,)))
    assert unproved.verdict is InventoryVerdict.INVENTORY_ONLY and unproved.outstanding == (_CLAIM,)


def test_g13_an_assessment_has_no_verdict_field_to_set() -> None:
    assert {field.name for field in fields(FloorAssessment)} == {
        "tool",
        "claims",
        "shared",
        "missing",
        "outstanding",
        "divergent",
        "shared_framing",
        "unsent",
    }
    assert {field.name for field in fields(Exemption)} == {"duty", "retained", "replacements"}
