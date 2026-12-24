"""Compute what a tool's reviewed claims prove, from the approved runs alone.

Nothing here runs a tool. Another test holds the approved files byte for byte to live runs, so that this module may
read them in an ordinary command. A claim gets no credit for naming a run: its assertions have to find the meaning.
"""

from __future__ import annotations

import ast
import json
from collections import defaultdict
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import MappingProxyType

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot, inventory_records
from elspeth.web.composer.tool_dictionary.eligibility import (
    AdmissionMode,
    EntryPath,
    Lifecycle,
    OfferProfile,
    SurfaceCapability,
    eligibility_for,
)
from elspeth.web.composer.tool_dictionary.floor import SurfaceFacts, assess_floor, compile_floor
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef
from elspeth.web.composer.tool_dictionary.records import (
    SHARED_EXCEPTION,
    Binding,
    CaseRef,
    ClaimRef,
    DivergenceWitness,
    FloorAssessment,
    InventoryRecord,
    ObservationRef,
    ProofCell,
    ProofOutcome,
    Requirement,
    RequirementAssessment,
    Scenario,
    WitnessAssessment,
    shared_claims_of,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    NAMED_TEST,
    ClaimOwner,
    ClaimSelector,
    EntryDocument,
    FindingBasis,
    ImplementationBasis,
    ReviewedCase,
    ReviewedClaim,
    SharedDocument,
)
from tests.unit.web.composer.tool_dictionary.claim_rules import OMITTED, SHARED_RULES, ClaimRule, Facet, Ground, Shown
from tests.unit.web.composer.tool_dictionary.evidence import Run, approved_runs
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.grammar_rules import GRAMMAR_RULES
from tests.unit.web.composer.tool_dictionary.metadata_rules import METADATA_RULES

RULES: Mapping[str, ClaimRule] = MappingProxyType({**SHARED_RULES, **GRAMMAR_RULES, **METADATA_RULES})
_RECIPE = "observe_case"
_FRAMING = "array"
# The marks that the default selection leaves out, and those that let a test pass without proving anything.
DESELECTED = frozenset({"slow", "stress", "performance", "testcontainer", "live_provider", "timing_sensitive"})
_NOT_RUN = DESELECTED | {"skip", "skipif", "xfail"}
_CALLS = frozenset({SurfaceCapability.CALLABLE, SurfaceCapability.STAGEABLE, SurfaceCapability.REPLAYABLE})


def _speaks_for(run: Run, cell: ProofCell) -> bool:
    """A run proves its own surface. An excluded surface has no runs, so that the call beside it speaks for it."""
    target = cell.surface
    if cell.scenario in (Scenario.EXCLUDED, Scenario.SIBLING):
        if target.lifecycle is Lifecycle.STAGE:
            return run.surface.member == target.member and run.surface.lifecycle is Lifecycle.CALL
        if target.member.path is EntryPath.DISCOVERY:
            # Its executor can be called and refuses. The plain Python call beside it runs the tool.
            beside = run.surface.member.path is EntryPath.DIRECT and run.surface.admission is AdmissionMode.DEFAULT
            return run.surface == target if cell.scenario is Scenario.EXCLUDED else beside
        if target.member.path is EntryPath.PLANNER:
            # A tool outside the planner's offer has no recorded planner run. The Web turn beside it speaks the same dialect.
            same = run.surface.member.dialect is target.member.dialect and run.surface.lifecycle is Lifecycle.CALL
            return run.surface.member.path is EntryPath.WEB and same
        # Only a Web turn makes proposals, and only a proposal can be replayed.
        return target.member.path is EntryPath.APPROVAL_REPLAY and run.surface.member.path is EntryPath.WEB
    if cell.scenario is Scenario.REVIEWED and cell.subject == (OMITTED,):
        return run.surface.member == target.member and run.surface.offer_profile is OfferProfile.NARROWED
    return run.surface == target


def _case_runs(tool: str, case: ReviewedCase, runs: Mapping[ObservationRef, Run]) -> Iterator[Run]:
    """The runs that a case names. Each of them has to make the call that the case declares."""
    if case.recipe != _RECIPE:
        raise ValueError(f"unknown recipe: {tool}/{case.id}: {case.recipe}")
    for binding in case.observation_bindings:
        found = [run for ref, run in runs.items() if (ref.case_id, ref.variant_id) == (binding.case_id, binding.variant_id)]
        if len(found) != 1:
            raise ValueError(f"no approved run: {tool}/{binding.case_id}/{binding.variant_id}")
        (run,) = found
        dialect = run.surface.member.dialect
        inputs = case.inputs
        declared = inputs.semantic_json if dialect is None else inputs.openai_strict_json if run.strict else inputs.none_json
        if declared is None or json.loads(declared) not in [step.received for step in run.steps]:
            raise ValueError(f"case input differs from the approved run: {tool}/{case.id}/{binding.variant_id}")
        yield run


def _rule(tool: str, claim: ReviewedClaim) -> ClaimRule:
    if claim.assertion_id not in RULES:
        raise ValueError(f"claim names an unknown assertion: {tool}/{claim.id}: {claim.assertion_id}")
    rule = RULES[claim.assertion_id]
    if rule.kind is not claim.kind:
        raise ValueError(f"claim and assertion speak of different things: {tool}/{claim.id}")
    if not claim.cases or any(case.assertion_id != claim.assertion_id for case in claim.cases):
        raise ValueError(f"claim has no cases, or a case names another assertion: {tool}/{claim.id}")
    return rule


def _defined(body: list[ast.stmt], name: str) -> ast.stmt | None:
    """The statement that defines a name here. An import of the name is no definition."""
    for node in body:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return node
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            return node
    return None


def check_claim_owner(repo: Path, place: str, owner: PythonOwnerRef) -> None:
    """A claim cites the code that decides its rule. That code has to stand where the claim says."""
    path = (repo / "src").joinpath(*owner.symbol.module.split(".")).with_suffix(".py")
    if not path.is_file():
        raise ValueError(f"claim cites a module that does not exist: {place}: {owner.symbol.module}")
    body = ast.parse(path.read_text(encoding="utf-8")).body
    for name in (*owner.symbol.qualname.split("."), *owner.selector):
        found = _defined(body, name)
        if found is None:
            raise ValueError(f"claim cites a name that its module does not define: {place}: {owner.symbol.module}.{name}")
        body = found.body if isinstance(found, ast.ClassDef) else []


def check_claim_owners(repo: Path, place: str, owners: tuple[ClaimOwner, ...]) -> None:
    for owner in owners:
        check_claim_owner(repo, place, owner.ref)


def check_named_tests(repo: Path, place: str, claim: ReviewedClaim) -> None:
    """A test that a claim names has to exist, and nothing may keep it from running in the default selection."""
    for name in NAMED_TEST.findall(f"{claim.assertion_id} {claim.rule}"):
        file, _, function = name.partition("::")
        path = repo / file
        body = ast.parse(path.read_text(encoding="utf-8")).body if path.is_file() else []
        found = _defined(body, function)
        if not isinstance(found, ast.FunctionDef | ast.AsyncFunctionDef) or not function.startswith("test_"):
            raise ValueError(f"claim names a test that does not exist: {place}: {name}")
        module_marks = _defined(body, "pytestmark")
        marked = [*found.decorator_list, *([] if module_marks is None else [module_marks])]
        marks = {node.attr for part in marked for node in ast.walk(part) if isinstance(node, ast.Attribute)}
        if marks & _NOT_RUN:
            raise ValueError(f"claim names a test that is not run: {place}: {name}: {sorted(marks & _NOT_RUN)}")


def _check_teaching(tool: str, claim: ReviewedClaim, facts: tuple[SurfaceFacts, ...]) -> None:
    """A claim may quote the text that a model gets. Then every surface has to offer exactly those words."""
    if not isinstance(claim.basis, ImplementationBasis) or claim.basis.teaching is None:
        return
    quoted = " ".join(claim.basis.teaching.split())
    for fact in facts:
        if not any(quoted in " ".join(text.split()) for text in fact.teaching):
            raise ValueError(f"claim quotes a text that is not offered: {tool}/{claim.id}: {fact.surface.member.path.value}")


def _framing(claim: ReviewedClaim, cell: ProofCell, run: Run) -> tuple[Binding, RequirementAssessment, WitnessAssessment | None]:
    """A call whose arguments are not an object: does the caller get an answer to this call?"""
    case = CaseRef(SHARED_EXCEPTION, run.ref.case_id)
    (step,) = run.steps
    (owner,) = claim.owners
    if not step.unread or step.admitted is not None or step.before != step.after:
        raise ValueError(f"{run.ref.variant_id}: the call was read")
    answered = step.wire["availability"] == "present" and bool(step.answer()["error"].strip())
    requirement = Requirement(SHARED_EXCEPTION, cell.kind, cell.surface, case, claim.assertion_id, (run.ref,))
    proof = RequirementAssessment(requirement, ProofOutcome.CONFORMS if answered else ProofOutcome.CONTRADICTS, (run.ref,))
    if cell.surface.member.path is EntryPath.WEB:
        if not answered:
            raise ValueError(f"{run.ref.variant_id}: the call got no answer")
        return Binding(cell, requirement), proof, None
    witness = DivergenceWitness(SHARED_EXCEPTION, case, (run.ref,), "planner_discards_the_reply", "planner_answers_the_call", owner.ref)
    reproduced = step.actual["boundary"] == "planner-reply" and step.actual["code"] == "malformed_response"
    return Binding(cell, requirement), proof, WitnessAssessment(witness, reproduced, answered)


def _shared_framing(shared: SharedDocument) -> ReviewedClaim:
    (claim,) = (claim for claim in shared.claims if claim.applies is ClaimSelector.WEB_PLANNER_FRAMING)
    if ClaimRef(shared.namespace, claim.id) != SHARED_EXCEPTION:
        raise ValueError(f"the framing claim has another name: {claim.id}")
    return claim


def assess_tool(
    snapshot: RegistrarSnapshot, record: InventoryRecord, entry: EntryDocument, shared: SharedDocument, runs: tuple[Run, ...]
) -> FloorAssessment:
    """Bind every obligation that an approved run meets. What no run meets stays owed."""
    tool = record.tool.value
    eligibility = eligibility_for(snapshot, tool)
    facts = surface_facts(snapshot, record)
    by_surface = {fact.surface: fact for fact in facts}
    floor = compile_floor(record, eligibility, facts)
    by_ref = {run.ref: run for run in runs}
    if len(by_ref) != len(runs) or any(run.ref.tool != record.tool for run in runs):
        raise ValueError(f"duplicate or foreign approved run: {tool}")

    def ask(claim: ReviewedClaim, rule: ClaimRule, run: Run, cell: ProofCell) -> Shown:
        ground = Ground(snapshot, tool, by_surface[cell.surface] if cell.surface in by_surface else None)
        try:
            shown = rule.check(run, cell, ground)
        except AssertionError as error:
            place = f"{tool}/{run.ref.case_id}/{run.ref.variant_id}"
            raise ValueError(f"approved run contradicts {claim.id}: {place}: {'/'.join(cell.subject)[:120]}: {error}") from error
        if shown is not None and cell.scenario is Scenario.DECIDED and claim.assertion_id in SHARED_RULES:
            raise ValueError(f"a shared assertion cannot say what one tool decides: {tool}/{claim.id}: {cell.subject[-1]}")
        return shown

    bindings: list[Binding] = []
    met: dict[ProofCell, set[str]] = defaultdict(set)
    owed: dict[ProofCell, frozenset[str]] = {}
    callable_surfaces = {cell.surface: cell.capability for cell in floor if cell.capability in _CALLS and cell.surface in by_surface}
    for claim in entry.claims:
        if not isinstance(claim, ReviewedClaim):
            continue
        _check_teaching(tool, claim, facts)
        if isinstance(claim.basis, FindingBasis):
            # Nothing says yet what is right, so that no run can prove it. The claim stays owed.
            continue
        rule, ref = _rule(tool, claim), ClaimRef(entry.namespace, claim.id)
        further = tuple(
            ProofCell(record.tool, surface, capability, claim.kind, Scenario.REVIEWED, (subject,))
            for surface, capability in callable_surfaces.items()
            for subject in rule.reviewed(surface)
        )
        cells = (*(cell for cell in floor if cell.kind is claim.kind), *further)
        # Every approved run is asked, so that a run which contradicts the claim cannot be left out of it.
        answers = {(run.ref, cell): ask(claim, rule, run, cell) for cell in cells for run in runs if _speaks_for(run, cell)}
        for case in claim.cases:
            named = tuple(_case_runs(tool, case, by_ref))
            for cell in cells:
                shown = {run.ref: answers.get((run.ref, cell)) for run in named}
                refs = tuple(run_ref for run_ref, facet in shown.items() if facet is not None)
                if refs:
                    for facet in shown.values():
                        met[cell] |= frozenset() if facet is None else {facet} if isinstance(facet, Facet) else facet
                    owed[cell] = rule.owed(cell)
                    # One claim meets many obligations with one run. The name of the assertion tells them apart.
                    assertion = "/".join((case.assertion_id, cell.capability, cell.scenario, *cell.subject))
                    requirement = Requirement(ref, cell.kind, cell.surface, CaseRef(ref, case.id), assertion, refs)
                    bindings.append(Binding(cell, requirement))
    proofs = [
        RequirementAssessment(binding.requirement, ProofOutcome.CONFORMS, binding.requirement.observations)
        if owed[binding.cell] <= met[binding.cell]
        else RequirementAssessment(binding.requirement, ProofOutcome.MISSING, ())
        for binding in bindings
    ]
    witnesses: list[WitnessAssessment] = []
    framed = {
        surface: capability
        for surface, capability in callable_surfaces.items()
        if surface.member.path in (EntryPath.WEB, EntryPath.PLANNER)
    }
    claim = _shared_framing(shared)
    for surface, capability in framed.items():
        cell = ProofCell(record.tool, surface, capability, claim.kind, Scenario.REVIEWED, (claim.id,))
        for run in runs:
            if run.surface == surface and run.ref.case_id == _FRAMING:
                binding, proof, witness = _framing(claim, cell, run)
                bindings.append(binding)
                proofs.append(proof)
                witnesses.extend(() if witness is None else (witness,))
    return assess_floor(
        record,
        eligibility,
        facts,
        tuple(bindings),
        tuple(proofs),
        tuple(witnesses),
        shared_claims=shared_claims_of(record.members),
    )


def assess_entries(
    repo: Path, snapshot: RegistrarSnapshot, entries: tuple[EntryDocument, ...], shared: SharedDocument
) -> tuple[FloorAssessment, ...]:
    """Assess each tool that has a reviewed claim. A tool without one owes everything."""
    documents: tuple[EntryDocument | SharedDocument, ...] = (*entries, shared)
    for document in documents:
        for claim in document.claims:
            if isinstance(claim, ReviewedClaim):
                place = f"{document.namespace.value}/{claim.id}"
                check_claim_owners(repo, place, claim.owners)
                check_named_tests(repo, place, claim)
    records = {record.tool: record for record in inventory_records(snapshot, entries)}
    return tuple(
        assess_tool(snapshot, records[entry.namespace], entry, shared, approved_runs(repo, entry.namespace))
        for entry in entries
        if any(isinstance(claim, ReviewedClaim) for claim in entry.claims)
    )
