"""Compute what a tool's reviewed claims prove, from the approved runs alone.

Nothing here runs a tool. Another test holds the approved files byte for byte to live runs, so that this module may
read them in an ordinary command. A claim gets no credit for naming a run: its assertions have to find the meaning.

What is owed comes from the live code and from the rules, never from the runs or the claims at hand. A run, a receipt or
a citation that is missing therefore leaves an obligation open or is an error. It never makes the obligation smaller.
"""

from __future__ import annotations

import ast
import json
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot, inventory_records
from elspeth.web.composer.tool_dictionary.eligibility import (
    AdmissionMode,
    Carrier,
    EntryPath,
    Lifecycle,
    OfferProfile,
    SurfaceCapability,
    SurfaceKey,
    ToolEligibility,
    eligibility_for,
)
from elspeth.web.composer.tool_dictionary.floor import SurfaceFacts, assess_floor, compile_floor
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, ToolId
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
    RequirementKind,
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
from tests.unit.web.composer.tool_dictionary.claim_rules import OMITTED, SHARED_RULES, ClaimRule, Facet, Ground
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step, approved_runs, same
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.grammar_rules import GRAMMAR_RULES
from tests.unit.web.composer.tool_dictionary.metadata_rules import METADATA_RULES

RULES: Mapping[str, ClaimRule] = MappingProxyType({**SHARED_RULES, **GRAMMAR_RULES, **METADATA_RULES})
_RECIPE = "observe_case"
# The verdicts rest on this test: it alone holds the approved files to what the tools do today.
BYTE_TEST = "tests/unit/web/composer/tool_dictionary/test_approved_observations.py::test_an_approved_file_shows_what_the_tool_does_today"
# The shared framing claim names its test without the file.
FRAMING_TESTS = "tests/unit/web/composer/tool_dictionary/test_q1b_framing.py"
# The marks that the default selection leaves out, and those that let a test pass without proving anything.
DESELECTED = frozenset({"slow", "stress", "performance", "testcontainer", "live_provider", "timing_sensitive"})
_NOT_RUN = DESELECTED | {"skip", "skipif", "xfail"}
_FRAMED = frozenset({EntryPath.WEB, EntryPath.PLANNER})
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


def _stated_runs(tool: str, case: ReviewedCase, runs: Mapping[ObservationRef, Run]) -> tuple[Run, ...]:
    """The runs of a case. Each of them has to make exactly the calls that the case states, with the stated outcomes."""
    if case.recipe != _RECIPE:
        raise ValueError(f"unknown recipe: {tool}/{case.id}: {case.recipe}")
    found = []
    for stated in case.runs:
        ref, place = ObservationRef(ToolId(tool), case.id, stated.variant_id), f"{tool}/{case.id}/{stated.variant_id}"
        if ref not in runs:
            raise ValueError(f"no approved run: {place}")
        steps = runs[ref].steps
        if len(steps) != len(stated.calls):
            raise ValueError(f"approved run differs from its case: {place}: {len(steps)} calls, stated {len(stated.calls)}")
        for number, (call, step) in enumerate(zip(stated.calls, steps, strict=True), 1):
            if not same(json.loads(call.sends), step.received):
                raise ValueError(f"approved run differs from its case: {place}: call {number} sends {json.dumps(step.received)}")
            if step.refusal != call.refused:
                outcome = "is admitted" if step.refusal is None else f"is refused with {step.refusal}"
                raise ValueError(f"approved run differs from its case: {place}: call {number} {outcome}")
        found.append(runs[ref])
    return tuple(found)


def _leaves_a_record(run: Run, step: Step) -> bool:
    """A plain Python call has no record. Neither has a call that the planner or the MCP server could not read."""
    unanswered = step.unread and run.surface.member.path in (EntryPath.PLANNER, EntryPath.MCP)
    return run.surface.carrier is not Carrier.DIRECT and not unanswered


def _check_receipts(run: Run) -> None:
    for step in run.steps:
        for name in ("received", "settled"):
            if (step.receipt(name) is not None) is not _leaves_a_record(run, step):
                fault = "has a record that nothing writes" if step.receipt(name) is not None else "has lost its record"
                raise ValueError(f"approved run {fault}: {run.ref.tool.value}/{run.ref.case_id}/{run.ref.variant_id}: {name}")


def _rule(tool: str, claim: ReviewedClaim) -> ClaimRule:
    if claim.assertion_id not in RULES:
        raise ValueError(f"claim names an unknown assertion: {tool}/{claim.id}: {claim.assertion_id}")
    rule = RULES[claim.assertion_id]
    if rule.kind is not claim.kind:
        raise ValueError(f"claim and assertion speak of different things: {tool}/{claim.id}")
    if not claim.cases:
        raise ValueError(f"claim has no cases: {tool}/{claim.id}")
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


def check_named_tests(repo: Path, place: str, text: str) -> None:
    """A test that a text names has to exist, and nothing may keep it from running in the default selection."""
    for name in NAMED_TEST.findall(text):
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
    (step,) = (step for step in run.steps if type(step.received) is not dict)
    (owner,) = claim.owners
    if not step.unread or step.admitted is not None or not step.unchanged:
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


@dataclass(frozen=True, slots=True)
class _Tool:
    """What one tool owes, from the live code alone."""

    snapshot: RegistrarSnapshot
    record: InventoryRecord
    eligibility: ToolEligibility
    facts: tuple[SurfaceFacts, ...]
    floor: tuple[ProofCell, ...]

    @property
    def name(self) -> str:
        return self.record.tool.value

    @property
    def callable(self) -> dict[SurfaceKey, SurfaceCapability]:
        known = {fact.surface for fact in self.facts}
        return {cell.surface: cell.capability for cell in self.floor if cell.capability in _CALLS and cell.surface in known}

    def ground(self, surface: SurfaceKey) -> Ground:
        by_surface = {fact.surface: fact for fact in self.facts}
        return Ground(self.snapshot, self.name, by_surface[surface] if surface in by_surface else None)


def _live_tool(snapshot: RegistrarSnapshot, record: InventoryRecord) -> _Tool:
    eligibility, facts = eligibility_for(snapshot, record.tool.value), surface_facts(snapshot, record)
    return _Tool(snapshot, record, eligibility, facts, compile_floor(record, eligibility, facts))


def _added(tool: _Tool, kind: RequirementKind, subjects: Callable[[SurfaceKey], tuple[str, ...]]) -> tuple[ProofCell, ...]:
    """What a claim adds to the floor, on every surface where it adds it. No run is asked whether it is there."""
    return tuple(
        ProofCell(tool.record.tool, surface, capability, kind, Scenario.REVIEWED, (subject,))
        for surface, capability in tool.callable.items()
        for subject in subjects(surface)
    )


def _claimed(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule) -> tuple[ProofCell, ...]:
    return (*(cell for cell in tool.floor if cell.kind is claim.kind), *_added(tool, claim.kind, rule.reviewed))


def _shows(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule, run: Run, cell: ProofCell) -> frozenset[str]:
    """The facets of one obligation that one run shows. A run that contradicts the claim is an error."""
    try:
        shown = rule.check(run, cell, tool.ground(cell.surface))
    except AssertionError as error:
        place = f"{tool.name}/{run.ref.case_id}/{run.ref.variant_id}"
        raise ValueError(f"approved run contradicts {claim.id}: {place}: {'/'.join(cell.subject)[:120]}: {error}") from error
    if shown is not None and cell.scenario is Scenario.DECIDED and claim.assertion_id in SHARED_RULES:
        raise ValueError(f"a shared assertion cannot say what one tool decides: {tool.name}/{claim.id}: {cell.subject[-1]}")
    return frozenset() if shown is None else frozenset({shown}) if isinstance(shown, Facet) else shown


type _Answers = dict[tuple[ObservationRef, ProofCell], frozenset[str]]


def _answers(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule, runs: tuple[Run, ...]) -> _Answers:
    """Every approved run is asked, so that a run which contradicts the claim cannot be left out of it."""
    cells = _claimed(tool, claim, rule)
    asked = {(run.ref, cell): _shows(tool, claim, rule, run, cell) for cell in cells for run in runs if _speaks_for(run, cell)}
    return {key: shown for key, shown in asked.items() if shown}


def silent_runs(
    snapshot: RegistrarSnapshot, record: InventoryRecord, claim: ReviewedClaim, runs: tuple[Run, ...]
) -> frozenset[ObservationRef]:
    """The runs of the claim's cases that show nothing of the claim."""
    tool = _live_tool(snapshot, record)
    speaking = {ref for ref, _ in _answers(tool, claim, _rule(tool.name, claim), runs)}
    return frozenset(ObservationRef(record.tool, case.id, run.variant_id) for case in claim.cases for run in case.runs) - speaking


def _check_silence(tool: _Tool, claim: ReviewedClaim, answers: _Answers) -> None:
    """Each run of a case shows something of every claim that cites the case, or the claim says why it cannot."""
    speaking = {ref for ref, _ in answers}
    for case in claim.cases:
        excused = {item.variant_id for item in case.excused}
        for run in case.runs:
            silent = ObservationRef(tool.record.tool, case.id, run.variant_id) not in speaking
            if silent is not (run.variant_id in excused):
                fault = "shows nothing of the claim that cites it" if silent else "shows the claim and is excused from it"
                raise ValueError(f"a run {fault}: {tool.name}/{claim.id}: {case.id}/{run.variant_id}")


def assess_tool(
    snapshot: RegistrarSnapshot, record: InventoryRecord, entry: EntryDocument, shared: SharedDocument, runs: tuple[Run, ...]
) -> FloorAssessment:
    """Bind every obligation that an approved run meets. What no run meets stays owed."""
    tool = _live_tool(snapshot, record)
    by_ref = {run.ref: run for run in runs}
    if len(by_ref) != len(runs) or any(run.ref.tool != record.tool for run in runs):
        raise ValueError(f"duplicate or foreign approved run: {tool.name}")
    for run in runs:
        _check_receipts(run)
    bindings: list[Binding] = []
    reviewed: list[ProofCell] = []
    met: dict[ProofCell, set[str]] = defaultdict(set)
    owed: dict[ProofCell, set[str]] = defaultdict(set)
    for claim in entry.claims:
        if not isinstance(claim, ReviewedClaim):
            continue
        _check_teaching(tool.name, claim, tool.facts)
        cited = {case.id: _stated_runs(tool.name, case, by_ref) for case in claim.cases}
        if isinstance(claim.basis, FindingBasis):
            # Nothing says yet what is right, so that no run can prove it. The claim stays owed.
            continue
        rule, ref = _rule(tool.name, claim), ClaimRef(entry.namespace, claim.id)
        reviewed.extend(_added(tool, claim.kind, rule.reviewed))
        answers = _answers(tool, claim, rule, runs)
        _check_silence(tool, claim, answers)
        for case_id, named in cited.items():
            for cell in _claimed(tool, claim, rule):
                refs = tuple(run.ref for run in named if (run.ref, cell) in answers)
                if refs:
                    met[cell].update(*(answers[run_ref, cell] for run_ref in refs))
                    # Two claims may meet one obligation. Then each has to be shown in full.
                    owed[cell] |= rule.owed(cell)
                    # One claim meets many obligations with one run. The name of the assertion tells them apart.
                    assertion = "/".join((claim.assertion_id, cell.capability, cell.scenario, *cell.subject))
                    requirement = Requirement(ref, cell.kind, cell.surface, CaseRef(ref, case_id), assertion, refs)
                    bindings.append(Binding(cell, requirement))
    proofs = [
        RequirementAssessment(binding.requirement, ProofOutcome.CONFORMS, binding.requirement.observations)
        if owed[binding.cell] <= met[binding.cell]
        else RequirementAssessment(binding.requirement, ProofOutcome.MISSING, ())
        for binding in bindings
    ]
    witnesses: list[WitnessAssessment] = []
    framing = _shared_framing(shared)
    framed = _added(tool, framing.kind, lambda surface: (framing.id,) if surface.member.path in _FRAMED else ())
    reviewed.extend(framed)
    for cell in framed:
        for run in runs:
            # What the run sent decides that it is one, not the name of its case.
            if run.surface == cell.surface and any(type(step.received) is not dict for step in run.steps):
                binding, proof, witness = _framing(framing, cell, run)
                bindings.append(binding)
                proofs.append(proof)
                witnesses.extend(() if witness is None else (witness,))
    return assess_floor(
        record,
        tool.eligibility,
        tool.facts,
        tuple(bindings),
        tuple(proofs),
        tuple(witnesses),
        reviewed=tuple(dict.fromkeys(reviewed)),
        shared_claims=shared_claims_of(record.members),
    )


def _held(tool: _Tool, claim: ReviewedClaim, runs: tuple[Run, ...]) -> dict[ProofCell, set[str]]:
    """The obligations that the runs of a claim's own cases meet."""
    cited = {(case.id, run.variant_id) for case in claim.cases for run in case.runs}
    held: dict[ProofCell, set[str]] = defaultdict(set)
    if not isinstance(claim.basis, FindingBasis):
        for (ref, cell), shown in _answers(tool, claim, _rule(tool.name, claim), runs).items():
            if (ref.case_id, ref.variant_id) in cited:
                held[cell] |= shown
    return held


def check_succession(
    snapshot: RegistrarSnapshot,
    record: InventoryRecord,
    old: ReviewedClaim,
    old_runs: tuple[Run, ...],
    successors: tuple[ReviewedClaim, ...],
    runs: tuple[Run, ...],
) -> None:
    """The claims that take the place of another one meet at least what that one had to meet.

    The old claim is measured with the runs of the base and with the surfaces of today, so that an obligation which the
    tool no longer has is not asked for. Its assertion has to stay in the code until the replacement is on the base. A
    base run that today's rule refuses still names the obligation.
    """
    tool = _live_tool(snapshot, record)
    if isinstance(old.basis, FindingBasis):
        return
    if old.assertion_id not in RULES:
        raise ValueError(f"the assertion of a replaced claim is gone: {tool.name}/{old.id}: {old.assertion_id}")
    rule = _rule(tool.name, old)
    due: dict[ProofCell, set[str]] = {cell: set(rule.owed(cell)) for cell in _added(tool, old.kind, rule.reviewed)}
    cited = {(case.id, run.variant_id) for case in old.cases for run in case.runs}
    for cell in _claimed(tool, old, rule):
        for run in old_runs:
            if (run.ref.case_id, run.ref.variant_id) in cited and _speaks_for(run, cell):
                try:
                    shown = _shows(tool, old, rule, run, cell)
                except ValueError:
                    shown = rule.owed(cell)
                due.setdefault(cell, set()).update(shown)
    held: dict[ProofCell, set[str]] = defaultdict(set)
    for successor in successors:
        for cell, facets in _held(tool, successor, runs).items():
            held[cell] |= facets
    lost = sorted(
        f"{cell.surface.member.path.value}/{cell.scenario.value}/{'/'.join(cell.subject)[:60]}"
        for cell, facets in due.items()
        if not facets <= held[cell]
    )
    if lost:
        names = ", ".join(claim.id for claim in successors)
        raise ValueError(f"a claim takes the place of {tool.name}/{old.id} and proves less: {names}: {len(lost)} obligations, {lost[:3]}")


def assess_entries(
    repo: Path, snapshot: RegistrarSnapshot, entries: tuple[EntryDocument, ...], shared: SharedDocument
) -> tuple[FloorAssessment, ...]:
    """Assess each tool that has a reviewed claim. A tool without one owes everything."""
    framing = _shared_framing(shared)
    check_named_tests(repo, "the approved files", BYTE_TEST)
    check_named_tests(repo, f"{SHARED_EXCEPTION.namespace.value}/{framing.id}", f"{FRAMING_TESTS}::{framing.assertion_id}")
    documents: tuple[EntryDocument | SharedDocument, ...] = (*entries, shared)
    for document in documents:
        for claim in document.claims:
            if isinstance(claim, ReviewedClaim):
                place = f"{document.namespace.value}/{claim.id}"
                check_claim_owners(repo, place, claim.owners)
                check_named_tests(repo, place, f"{claim.assertion_id} {claim.rule}")
    records = {record.tool: record for record in inventory_records(snapshot, entries)}
    return tuple(
        assess_tool(snapshot, records[entry.namespace], entry, shared, approved_runs(repo, entry.namespace))
        for entry in entries
        if any(isinstance(claim, ReviewedClaim) for claim in entry.claims)
    )
