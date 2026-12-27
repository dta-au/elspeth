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
from dataclasses import asdict, dataclass, fields
from itertools import chain, zip_longest
from pathlib import Path
from types import MappingProxyType
from typing import Any, NotRequired, get_origin, get_type_hints

from elspeth.contracts.composer_audit import ToolInvocationRecord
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
from elspeth.web.composer.tool_dictionary.floor import SurfaceFacts, assess_floor, partition_floor
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, ToolId
from elspeth.web.composer.tool_dictionary.records import (
    SHARED_EXCEPTION,
    Binding,
    CaseRef,
    ClaimRef,
    DivergenceWitness,
    Exemption,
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
    Failed,
    FindingBasis,
    ImplementationBasis,
    Outcome,
    Refused,
    ReviewedCase,
    ReviewedClaim,
    SharedDocument,
    StatedError,
)
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from tests.unit.web.composer.tool_dictionary.claim_rules import (
    FAILED,
    OMITTED,
    SHARED_RULES,
    WITH_STORE,
    ClaimRule,
    Facet,
    Ground,
    broken_constraints,
    constraint,
    failed_as_stated,
)
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step, approved_runs, decode_runs, same, wrong_form
from tests.unit.web.composer.tool_dictionary.facts import PLANNER_SCHEMA_KEYS, scalar_paths, surface_facts
from tests.unit.web.composer.tool_dictionary.grammar_rules import GRAMMAR_RULES
from tests.unit.web.composer.tool_dictionary.metadata_rules import METADATA_RULES
from tests.unit.web.composer.tool_dictionary.observations import Missing
from tests.unit.web.composer.tool_dictionary.snapshot import strict_capable
from tests.unit.web.composer.tool_dictionary.test_handler_success import HANDLERS, handler_node

# The rules that know the words of one tool. A claim of another tool cannot stand under them.
_OWN_RULES: Mapping[str, Mapping[str, ClaimRule]] = MappingProxyType(
    {"get_expression_grammar": GRAMMAR_RULES, "set_metadata": METADATA_RULES}
)
RULES: Mapping[str, ClaimRule] = MappingProxyType({**SHARED_RULES, **GRAMMAR_RULES, **METADATA_RULES})
_RECIPE = "observe_case"
_FILE_TESTS = "tests/unit/web/composer/tool_dictionary/test_approved_observations.py"
# The verdicts rest on these tests. The first alone holds the approved files to what the tools do today, the second holds the
# files to those that the claims name, and the third asks pytest whether it runs each test that a claim or this list names.
BYTE_TEST = f"{_FILE_TESTS}::test_an_approved_file_shows_what_the_tool_does_today"
FILES_TEST = f"{_FILE_TESTS}::test_every_file_that_the_claims_name_is_held_to_the_tool"
COLLECTED_TEST = "tests/unit/web/composer/tool_dictionary/test_named_tests.py::test_pytest_runs_every_test_that_the_dictionary_names"
GUARDS = (BYTE_TEST, FILES_TEST, COLLECTED_TEST)
# The shared framing claim names its test without the file.
FRAMING_TESTS = "tests/unit/web/composer/tool_dictionary/test_q1b_framing.py"
# The marks that the default selection leaves out, and those that let a test pass without proving anything.
DESELECTED = frozenset({"slow", "stress", "performance", "testcontainer", "live_provider", "timing_sensitive"})
_NOT_RUN = DESELECTED | {"skip", "skipif", "xfail"}
_FRAMED = frozenset({EntryPath.WEB, EntryPath.PLANNER})
_CALLS = frozenset({SurfaceCapability.CALLABLE, SurfaceCapability.STAGEABLE, SurfaceCapability.REPLAYABLE})


def _speaks_for(run: Run, cell: ProofCell) -> bool:
    """A run proves its own surface. Beside an excluded surface stands a call that reaches the tool.

    An exclusion itself is proven where it holds: by the refused call, or by the read of a session whose user approves each
    change. The product's own list of what it excludes is no proof.
    """
    target = cell.surface
    if cell.scenario is Scenario.EXCLUDED:
        if target.member.path is EntryPath.APPROVAL_REPLAY:
            # Only what waited for approval can be replayed.
            return run.surface.member.path is EntryPath.WEB and run.surface.lifecycle is Lifecycle.STAGE
        return run.surface == target
    if cell.scenario is Scenario.SIBLING:
        if target.lifecycle is Lifecycle.STAGE:
            return run.surface.member == target.member and run.surface.lifecycle is Lifecycle.CALL
        if target.member.path is EntryPath.DISCOVERY:
            # Its executor can be called and refuses. The plain Python call beside it runs the tool.
            return run.surface.member.path is EntryPath.DIRECT and run.surface.admission is AdmissionMode.DEFAULT
        if target.member.path is EntryPath.PLANNER:
            # The planner refuses the call at both of its stages. The Web turn beside it speaks the same dialect.
            same = run.surface.member.dialect is target.member.dialect and run.surface.lifecycle is Lifecycle.CALL
            return run.surface.member.path is EntryPath.WEB and same
        # Only a Web turn makes proposals, and only a proposal can be replayed.
        return target.member.path is EntryPath.APPROVAL_REPLAY and run.surface.member.path is EntryPath.WEB
    if cell.scenario is Scenario.REVIEWED and cell.subject == (OMITTED,):
        beside = run.surface.member == target.member and run.surface.carrier is target.carrier
        return beside and run.surface.offer_profile is OfferProfile.NARROWED
    return run.surface == target


def _named(error: StatedError) -> str:
    return f"the text {json.dumps(error.text)}" if error.code is None else f"the code {error.code}"


def _difference(stated: Outcome, made: Outcome) -> str:
    """What the recorded call did, in the words of a case. Of two lists of errors it names the first that differs."""
    if isinstance(made, Refused):
        return f"is refused with {made.code}"
    if not isinstance(made, Failed):
        return "is admitted"
    if not isinstance(stated, Failed):
        return f"failed with {', '.join(_named(error) for error in made.errors) or 'no error'}"
    pairs = zip_longest(stated.errors, made.errors)
    number, (asked, told) = next((number, pair) for number, pair in enumerate(pairs, 1) if pair[0] != pair[1])
    return f"has as error {number} {'nothing' if told is None else _named(told)}, stated {'nothing' if asked is None else _named(asked)}"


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
            sent = None if call.sends is None else json.loads(call.sends)
            if (call.sends is None) is not step.left_out or not same(sent, step.received):
                made = "leaves its arguments out" if step.left_out else f"sends {json.dumps(step.received)}"
                raise ValueError(f"approved run differs from its case: {place}: call {number} {made}")
            if step.outcome != call.outcome:
                raise ValueError(f"approved run differs from its case: {place}: call {number} {_difference(call.outcome, step.outcome)}")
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


# A call that returned, one that the tool refused, and one that was no call at all. A crash is none of them.
_OUTCOMES = frozenset({"returned", "raised", "refused-frame"})
_RESULT_FIELDS = frozenset(field.name for field in fields(ToolResult))
# Only these parts of a recorded call may be empty. ``_missing_parts`` says of each where it is.
_MAY_BE_EMPTY = frozenset(
    {
        "received",
        "admitted",
        "wire/strict_stamp",
        "wire/wire_conformant",
        "wire/sdk_is_error",
    }
)
# What a draft or a result contains is for the claims to judge.
_CONTENTS = frozenset({"before", "after", "actual/members"})


def _empty_parts(value: Mapping[str, Any], way: str = "") -> list[str]:
    found = []
    for name, part in value.items():
        place = f"{way}{name}"
        if part is None and place not in _MAY_BE_EMPTY:
            found.append(place)
        if isinstance(part, dict) and place not in _CONTENTS and place not in _MAY_BE_EMPTY:
            found += _empty_parts(part, f"{place}/")
    return found


# Who makes the calls of the recorded runs. A run that stands under another path names somebody else.
_ACTORS = MappingProxyType(
    {
        EntryPath.DIRECT: ("direct-audited",),
        EntryPath.WEB: ("composer-web:anonymous", "composer-web:user-alice"),
        EntryPath.PLANNER: ("planner-user",),
        EntryPath.MCP: ("composer-mcp:cli",),
    }
)


# The keys of a stored record, from the class that the product writes. The hints name what may be left out, also where the
# module writes its annotations as text.
_KEYS = get_type_hints(ToolInvocationRecord, include_extras=True)
_ALWAYS_KEPT = frozenset(name for name, hint in _KEYS.items() if get_origin(hint) is not NotRequired)
_AUTHORITY = frozenset({"authority_arguments_canonical", "authority_arguments_hash"})
_PROPOSAL = "staged_proposal_id"


def _waiting_proposal(run: Run, step: Step) -> object:
    """The proposal that a staged change leaves. Its answer names it, and so does its record."""
    if run.surface.lifecycle is not Lifecycle.STAGE or not step.succeeded or "data" not in step.actual["members"]:
        return None
    data = step.actual["members"]["data"]
    return data["proposal_id"] if type(data) is dict and "proposal_id" in data else None


def _wrong_keys(run: Run, step: Step) -> list[str]:
    """A stored record has every key of its class and no other. One that may be left out is there exactly when it is due."""
    due = set(_ALWAYS_KEPT)
    proposal = _waiting_proposal(run, step)
    if proposal is not None:
        due.add(_PROPOSAL)
    wrong = []
    for name in ("received", "settled"):
        item = step.receipt(name)
        if item is not None:
            row = json.loads(item["reloaded_json"])
            keys = set(due)
            if run.ref.tool.value == "set_pipeline" and ((run.surface.member.path in _FRAMED and step.executed) or row.keys() & _AUTHORITY):
                # Only this tool has arguments whose order carries meaning. MCP writes none, and a refused call has both or none.
                keys |= _AUTHORITY
            wrong += [f"evidence/{name}/{key} is missing" for key in sorted(keys - row.keys())]
            wrong += [f"evidence/{name}/{key} is unknown" for key in sorted(row.keys() - keys)]
            if proposal is not None and _PROPOSAL in row and row[_PROPOSAL] != proposal:
                wrong.append(f"evidence/{name}/{_PROPOSAL}")
    return wrong


def _broken_receipts(run: Run, step: Step) -> list[str]:
    """A receipt names its call, and its text is the one that the reloaded record has."""
    wrong = []
    for name, key in (("received", "arguments"), ("settled", "result")):
        item = step.receipt(name)
        if item is None:
            continue
        row = json.loads(item["reloaded_json"])
        if row["actor"] not in _ACTORS.get(run.surface.member.path, ()):
            wrong.append(f"evidence/{name}/actor")
        named = (item["call_id"], item["tool"], item["status"]) == (step.call_id, run.ref.tool.value, row["status"])
        if not named or (item["canonical"], item["digest"]) != (row[f"{key}_canonical"], row[f"{key}_hash"]):
            wrong.append(f"evidence/{name}")
    return wrong


def _expected_wire(run: Run, step: Step) -> tuple[str, ...]:
    """Whether the caller's side of this call was recorded. An unread call has none in the planner and over MCP."""
    if step.unread and run.surface.carrier is Carrier.SENIOR_HATCH:
        return ("absent-terminal",)
    if step.unread and run.surface.member.path is EntryPath.PLANNER:
        # If the planner starts to answer, the shared difference is out of date, and ``_framing`` says so.
        return "not-applicable", "present"
    if step.unread and run.surface.member.path is EntryPath.MCP:
        return ("not-applicable",)
    return ("present" if run.has_wire else "not-applicable",)


# The Web's answers to a call that it could not decode.
_NOT_DECODED = frozenset({"wire_json_bounds", "wire_json_invalid"})


def _beside_an_advisor_that_gives_up(step: Step) -> bool:
    """The Web refuses the whole answer then, before it decodes any call of it."""
    actual = step.actual
    return actual["kind"] == "raised" and (actual["code"], actual["argument"]) == ("model_validation", "tool_calls")


def _form_was_read(run: Run, step: Step) -> bool:
    """Whether somebody compared the arguments with the wire form. An empty note needs one of these reasons."""
    if run.surface.member.path not in _FRAMED or step.refusal == "tool_not_offered":
        # Python and MCP callers get no wire form. A call outside the offer is refused before anybody reads it.
        return False
    in_the_web = run.surface.member.path is EntryPath.WEB
    return not (in_the_web and (step.refusal in _NOT_DECODED or _beside_an_advisor_that_gives_up(step)))


def _stamp(run: Run, step: Step) -> bool | None:
    """The ``strict`` key that was sent for the tool. A strict request has one, and it says whether the tool can be strict."""
    if run.surface.member.path not in _FRAMED or step.refusal == "tool_not_offered" or not run.strict:
        return None
    return strict_capable(run.ref.tool.value)


def _wrong_notes(run: Run, step: Step) -> list[str]:
    """The answer and the stored record say the same of the wire form, and only what somebody read."""
    settled, wire = step.receipt("settled"), step.wire
    if settled is None:
        return []
    told = [json.loads(settled["reloaded_json"])]
    if wire["availability"] == "present":
        told.append({"strict_sent": wire["strict_stamp"], "wire_conformant": wire["wire_conformant"]})
    stamp, read = _stamp(run, step), _form_was_read(run, step)
    notes = [item["wire_conformant"] for item in told]
    wrong = ["strict_stamp"] if any(item["strict_sent"] is not stamp for item in told) else []
    if any(note is not notes[0] or not (type(note) is bool if read else note is None) for note in notes):
        wrong.append("wire_conformant")
    return wrong


def _missing_parts(run: Run, step: Step) -> list[str]:
    """The parts of a recorded call that its path always has and this one has not, or the other way round."""
    if wrong := _wrong_keys(run, step):
        # The rest reads the record by its keys.
        return wrong
    path, wire, resources = run.surface.member.path, step.wire, step.resources
    with_store, planned = path in WITH_STORE, path is EntryPath.PLANNER
    # Nobody can count where no store is. That a call left no attempt of a planner is looked up on every path.
    due = (
        ("held", with_store, Missing.NOT_MEASURED),
        ("changed", with_store, Missing.NOT_MEASURED),
        ("information", planned, Missing.ABSENT),
        ("attempt", planned, Missing.ABSENT),
    )
    wrong = [name for name, kept, none in due if (type(resources[name]) is not list if kept else resources[name] != none)]
    wrong += ["changed"] if with_store and any(type(rows) is not int for _, *counts in resources["changed"] for rows in counts) else []
    wrong += _broken_receipts(run, step)
    if step.succeeded and step.admitted is None:
        wrong.append("admitted")
    if step.received is None and path is not EntryPath.MCP:
        # Only an MCP client can send null for the arguments, or no arguments at all.
        wrong.append("received")
    if wire["availability"] not in _expected_wire(run, step):
        return [*wrong, "wire"]
    if wire["availability"] == "present" and [block["call_id"] for block in wire["blocks"]].count(step.call_id) != 1:
        wrong.append("answer")
    if wire["availability"] == "present" and (wire["sdk_is_error"] is not None) is not (path is EntryPath.MCP):
        wrong.append("sdk_is_error")
    return [*wrong, *_wrong_notes(run, step)]


def incomplete_call(run: Run, number: int, reason: ValueError | list[str]) -> ValueError:
    place = f"{run.ref.tool.value}/{run.ref.case_id}/{run.ref.variant_id}"
    return ValueError(f"approved run is not complete: {place}: call {number}: {reason}")


def _check_complete(run: Run) -> None:
    """A part that nobody recorded is an error by itself, before any claim is asked. A rule may never pass over it."""
    place = f"{run.ref.tool.value}/{run.ref.case_id}/{run.ref.variant_id}"
    for number, step in enumerate(run.steps, 1):
        if empty := _empty_parts(asdict(step)):
            raise incomplete_call(run, number, empty)
        if step.actual["kind"] not in _OUTCOMES:
            raise ValueError(f"approved run has an outcome that nobody can approve: {place}: call {number}: {step.actual['kind']}")
    _check_receipts(run)
    for number, step in enumerate(run.steps, 1):
        try:
            wrong = _missing_parts(run, step)
            # A plain call may have no wire or record that would ask for its outcome.
            _ = step.outcome
        except ValueError as error:
            raise incomplete_call(run, number, error) from error
        if wrong:
            raise incomplete_call(run, number, wrong)


def _check_form_notes(tool: _Tool, run: Run) -> None:
    """A note on the wire form is true of the arguments that were sent, also where no obligation asks for it."""
    schemas = {fact.surface.member: fact.wire_schema for fact in tool.facts if fact.wire_schema is not None}
    for number, step in enumerate(run.steps, 1):
        note = step.wire["wire_conformant"] if step.wire["availability"] == "present" else None
        if note is None:
            continue
        # A session that approves each change has the same wire as any other.
        broken = broken_constraints(schemas[run.surface.member], step.received)
        if note is bool(broken):
            place = f"{run.ref.tool.value}/{run.ref.case_id}/{run.ref.variant_id}"
            raise ValueError(
                f"approved run is not true: {place}: call {number}: the record says {note} of a call that breaks {sorted(broken)}"
            )


def _rule(tool: str, claim: ReviewedClaim) -> ClaimRule:
    if claim.assertion_id not in RULES:
        raise ValueError(f"claim names an unknown assertion: {tool}/{claim.id}: {claim.assertion_id}")
    if any(claim.assertion_id in rules for name, rules in _OWN_RULES.items() if name != tool):
        raise ValueError(f"claim names an assertion of another tool: {tool}/{claim.id}: {claim.assertion_id}")
    rule = RULES[claim.assertion_id]
    if rule.kind is not claim.kind:
        raise ValueError(f"claim and assertion speak of different things: {tool}/{claim.id}")
    if not claim.cases and rule.check is not failed_as_stated:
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


def _marks(node: ast.expr) -> set[str]:
    """The marks that one expression sets. A mark on one parameter of a test leaves the others to run."""
    if isinstance(node, ast.List | ast.Tuple):
        return {name for item in node.elts for name in _marks(item)}
    node = node.func if isinstance(node, ast.Call) else node
    return {node.attr} if isinstance(node, ast.Attribute) else set()


def check_named_tests(repo: Path, place: str, text: str) -> None:
    """A test that a text names has to exist, without a mark that keeps it from running in the default selection.

    This reads the source, so that the checker alone does not show that pytest runs the test. ``COLLECTED_TEST`` asks
    pytest for that. Neither notices a test that skips itself in its body: that is for the review of the test.
    """
    for name in NAMED_TEST.findall(text):
        file, *classes, function = name.split("::")
        path = repo / file
        body = ast.parse(path.read_text(encoding="utf-8")).body if path.is_file() else []
        marks: set[str] = set()
        for part in (None, *classes):
            if part is not None:
                holder = _defined(body, part)
                marks |= {mark for node in holder.decorator_list for mark in _marks(node)} if isinstance(holder, ast.ClassDef) else set()
                body = holder.body if isinstance(holder, ast.ClassDef) else []
            module_marks = _defined(body, "pytestmark")
            if isinstance(module_marks, ast.Assign | ast.AnnAssign) and module_marks.value is not None:
                marks |= _marks(module_marks.value)
        found = _defined(body, function)
        if not isinstance(found, ast.FunctionDef | ast.AsyncFunctionDef) or not function.startswith("test_"):
            raise ValueError(f"claim names a test that does not exist: {place}: {name}")
        marks |= {mark for node in found.decorator_list for mark in _marks(node)}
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
    exemptions: tuple[Exemption, ...]

    @property
    def unsent(self) -> tuple[ProofCell, ...]:
        return tuple(item.duty for item in self.exemptions)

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
    floor, exemptions = partition_floor(record, eligibility, facts)
    return _Tool(snapshot, record, eligibility, facts, floor, exemptions)


def _added(tool: _Tool, kind: RequirementKind, subjects: Callable[[SurfaceKey], tuple[str, ...]]) -> tuple[ProofCell, ...]:
    """What a claim adds to the floor, on every surface where it adds it. No run is asked whether it is there."""
    return tuple(
        ProofCell(tool.record.tool, surface, capability, kind, Scenario.REVIEWED, (subject,))
        for surface, capability in tool.callable.items()
        for subject in subjects(surface)
    )


def _place(surface: SurfaceKey) -> str:
    """The path of a call, distinguishing a staged edit from one applied immediately."""
    return f"{surface.member.path.value}{'.stage' if surface.lifecycle is Lifecycle.STAGE else ''}"


def _reviewed(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule) -> tuple[ProofCell, ...]:
    """Only the handler test can stand in for the entire set of failed calls."""
    return () if claim.out_of_reach else _added(tool, claim.kind, rule.reviewed)


def _check_handler(tool: ToolId, claim: ReviewedClaim) -> None:
    """Only an argumentless handler in the test table can stand in for every failed call."""
    place = f"{tool.value}/{claim.id}"
    if tool.value not in _DECLARATIONS_BY_NAME:
        raise ValueError(f"no handler test for this tool: {place}")
    declaration = _DECLARATIONS_BY_NAME[tool.value]
    if declaration.json_schema["properties"]:
        raise ValueError(f"the tool has arguments and must show a failed call: {place}")
    for entry in HANDLERS:
        if entry.tool == tool and entry.declaration is declaration:
            node = handler_node(entry)
            for item in claim.out_of_reach:
                if item.reason != node:
                    raise ValueError(f"the reason must name the handler test: {place}/{item.path}: {node}")
            return
    raise ValueError(f"no handler test for this tool: {place}")


def _check_reach(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule, runs: tuple[Run, ...]) -> None:
    """A claim either cites failed calls or names the same handler test for every callable path."""
    if rule.check is failed_as_stated and tool.name in tool.snapshot.data_on_failure:
        raise ValueError(f"a failed call of this tool can return data, which needs an assertion of its own: {tool.name}/{claim.id}")
    if rule.check is not failed_as_stated:
        if claim.out_of_reach:
            raise ValueError(f"only the claim on failed calls has paths out of reach: {tool.name}/{claim.id}")
        return
    if not claim.out_of_reach:
        if not claim.cases:
            raise ValueError(f"claim has no cases: {tool.name}/{claim.id}")
        return
    _check_handler(tool.record.tool, claim)
    places = {_place(surface) for surface in tool.callable}
    if {item.path for item in claim.out_of_reach} != places:
        raise ValueError(f"the handler test must cover all callable paths {sorted(places)}: {tool.name}/{claim.id}")
    if claim.cases:
        raise ValueError(f"a claim with all paths out of reach has no cases: {tool.name}/{claim.id}")
    for run in runs:
        if any(isinstance(step.outcome, Failed) for step in run.steps):
            raise ValueError(f"a call failed on a path out of reach: {tool.name}/{claim.id}: {run.ref.case_id}/{run.ref.variant_id}")


def _claimed(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule) -> tuple[ProofCell, ...]:
    return (*(cell for cell in tool.floor if cell.kind is claim.kind), *_reviewed(tool, claim, rule))


def _shows(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule, run: Run, cell: ProofCell) -> frozenset[str]:
    """The facets of one obligation that one run shows. A run that contradicts the claim is an error."""
    stored = cell.scenario in (Scenario.STORED_CALL, Scenario.STORED_REFUSAL, Scenario.STORED_DAMAGE)
    if rule.acceptance != ((cell.scenario, cell.subject[0]) if stored else None):
        return frozenset()
    try:
        shown = rule.check(run, cell, tool.ground(cell.surface))
    except AssertionError as error:
        place = f"{tool.name}/{run.ref.case_id}/{run.ref.variant_id}"
        raise ValueError(f"approved run contradicts {claim.id}: {place}: {'/'.join(cell.subject)[:120]}: {error}") from error
    if shown is not None and cell.scenario is Scenario.DECIDED and claim.assertion_id in SHARED_RULES:
        raise ValueError(f"a shared assertion cannot say what one tool decides: {tool.name}/{claim.id}: {cell.subject[-1]}")
    return frozenset() if shown is None else frozenset({shown}) if isinstance(shown, Facet) else shown


def _constraints(tool: _Tool, surface: SurfaceKey) -> frozenset[tuple[str, str]]:
    """The constraints that the live schemas of one surface state, as (layer, place)."""
    found = set()
    # A stored call still has the full schema even though the caller cannot supply fresh arguments.
    for cell in chain(tool.floor, tool.unsent):
        if cell.surface == surface and cell.scenario is Scenario.CONSTRAINT:
            layer, *path = cell.subject
            found.add((f"wire.{surface.member.dialect}" if layer == "wire" else layer, "/" + "/".join(path)))
    return frozenset(found)


def live_constraints(snapshot: RegistrarSnapshot, record: InventoryRecord) -> tuple[tuple[str, str], ...]:
    tool = _live_tool(snapshot, record)
    return tuple(sorted({item for surface in tool.callable for item in _constraints(tool, surface)}))


def _check_constraints(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule) -> None:
    """The claim writes out what the schemas forbid. Else a schema that lost a constraint would take its proof along."""
    if rule.check is not constraint:
        if claim.constraints:
            raise ValueError(f"only the claim on the arguments states constraints: {tool.name}/{claim.id}")
        return
    for surface in tool.callable:
        layers = {"semantic", "model", f"wire.{surface.member.dialect}"}
        stated, live = {item for item in claim.constraints if item[0] in layers}, _constraints(tool, surface)
        if stated != live:
            place = f"{tool.name}/{claim.id}: {surface.member.path.value}"
            raise ValueError(f"constraints differ from the claim: {place}: lost {sorted(stated - live)}, unstated {sorted(live - stated)}")


def _check_every_run(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule, runs: tuple[Run, ...]) -> None:
    """What a claim says of each call holds on every run, also where no obligation asks for it."""
    for run in runs:
        try:
            rule.every(run)
        except AssertionError as error:
            place = f"{tool.name}/{run.ref.case_id}/{run.ref.variant_id}"
            raise ValueError(f"approved run contradicts {claim.id}: {place}: {error}") from error


type _Answers = dict[tuple[ObservationRef, ProofCell], frozenset[str]]


def _answers(tool: _Tool, claim: ReviewedClaim, rule: ClaimRule, runs: tuple[Run, ...]) -> _Answers:
    """Every approved run is asked, so that a run which contradicts the claim cannot be left out of it."""
    if rule.check is constraint:
        # A stored call can contradict its schema but cannot earn credit for sending arguments.
        for cell in tool.unsent:
            if cell.scenario is Scenario.CONSTRAINT:
                for run in runs:
                    if _speaks_for(run, cell):
                        _shows(tool, claim, rule, run, cell)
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


def _check_one_place(tool: str, entry: EntryDocument) -> None:
    """Two claims under one assertion say the same of a run. The text of one of them is then held by nothing.

    A claim that is split has its parts under one assertion too. They cite different runs.
    """
    seen: dict[tuple[str, str, str], str] = {}
    for claim in entry.claims:
        if not isinstance(claim, ReviewedClaim) or isinstance(claim.basis, FindingBasis):
            continue
        for case in claim.cases:
            for run in case.runs:
                first = seen.setdefault((claim.assertion_id, case.id, run.variant_id), claim.id)
                if first != claim.id:
                    place = f"{case.id}/{run.variant_id}"
                    raise ValueError(f"two claims cite one run under one assertion: {tool}/{claim.id} and {first}: {place}")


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


def _unnamed(
    value: Any, named: frozenset[tuple[str, ...]], way: tuple[str, ...], scalars: frozenset[tuple[str, ...]] = frozenset()
) -> set[tuple[str, ...]]:
    """Only a typed collection or open JSON can hold children beyond the named keys."""
    below = {path[len(way)] for path in named if len(path) > len(way) and path[: len(way)] == way}
    if not below:
        return {way} if way in scalars and isinstance(value, (dict, list)) else set()
    if value is None:
        return set()
    if below == {"*"} and isinstance(value, (list, dict)):
        members = value if isinstance(value, list) else value.values()
        return {place for member in members for place in _unnamed(member, named, (*way, "*"), scalars)}
    if type(value) is not dict:
        return {way}
    lost = {(*way, key) for key in value.keys() - below}
    return lost.union(*(_unnamed(value[key], named, (*way, key), scalars) for key in value.keys() & below))


def _check_positions(tool: _Tool, run: Run) -> None:
    """The facts name all that a tool answers with. A place beyond them would have no obligation, and nobody would miss it."""
    for fact in tool.facts:
        if fact.surface != run.surface:
            continue
        for projection in {leaf.projection for leaf in fact.result_leaves} - {"approval"}:
            scalars = scalar_paths(tool.name, projection, fact.surface.lifecycle is Lifecycle.STAGE)
            named = frozenset(leaf.path for leaf in fact.result_leaves if leaf.projection == projection)
            named |= {p for envelope in fact.carried if envelope.projection == projection for p in envelope.paths}
            named |= {p for p in scalars if p[-1:] == ("*",)}
            for number, step in enumerate(run.steps, 1):
                product = step.product(projection) if step.succeeded else {}
                if step.succeeded and projection == "planner" and tool.name == "get_plugin_schema":
                    data = product.get("data")
                    if not isinstance(data, dict) or data.keys() != PLANNER_SCHEMA_KEYS:
                        raise ValueError(f"unknown planner schema answer: {run.ref}: call {number}")
                lost = {p for key in ("data", "state") if key in product for p in _unnamed(product[key], named, (key,), scalars)}
                if projection == "result" and step.succeeded:
                    lost.update((key,) for key in step.actual["members"].keys() - _RESULT_FIELDS)
                if lost:
                    place = f"{run.ref.tool.value}/{run.ref.case_id}/{run.ref.variant_id}: call {number}"
                    raise ValueError(f"the answer has what no fact names: {place}: {sorted('/'.join(path) for path in lost)}")


def assess_tool(
    snapshot: RegistrarSnapshot,
    record: InventoryRecord,
    entry: EntryDocument,
    shared: SharedDocument,
    runs: tuple[Run, ...],
    *,
    repo: Path = Path(__file__).parents[5],
) -> FloorAssessment:
    """Bind every obligation that an approved run meets. What no run meets stays owed."""
    tool = _live_tool(snapshot, record)
    by_ref = {run.ref: run for run in runs}
    if len(by_ref) != len(runs) or any(run.ref.tool != record.tool for run in runs):
        raise ValueError(f"duplicate or foreign approved run: {tool.name}")
    for run in runs:
        _check_complete(run)
        _check_form_notes(tool, run)
        _check_positions(tool, run)
    _check_one_place(tool.name, entry)
    bindings: list[Binding] = []
    reviewed: list[ProofCell] = []
    handler_claims: set[ClaimRef] = set()
    met: dict[ProofCell, set[str]] = defaultdict(set)
    owed: dict[ProofCell, set[str]] = defaultdict(set)
    for claim in entry.claims:
        if not isinstance(claim, ReviewedClaim):
            continue
        _check_teaching(tool.name, claim, tool.facts)
        cited = {case.id: _stated_runs(tool.name, case, by_ref) for case in claim.cases}
        question = isinstance(claim.basis, FindingBasis)
        if question and not claim.out_of_reach:
            if claim.cases:
                _rule(tool.name, claim)  # Succession measures the question by its original rule.
            continue
        rule, ref = _rule(tool.name, claim), ClaimRef(entry.namespace, claim.id)
        _check_reach(tool, claim, rule, () if question else runs)
        if claim.out_of_reach:
            check_named_tests(repo, f"{tool.name}/{claim.id}", claim.out_of_reach[0].reason)
            # A retracted handler claim keeps its test reference but proves nothing on any path.
            if question:
                continue
            handler_claims.add(ref)
        reviewed.extend(_reviewed(tool, claim, rule))
        _check_constraints(tool, claim, rule)
        _check_every_run(tool, claim, rule, runs)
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
    # No claim at all leaves a failed call owed on every callable surface.
    if not handler_claims:
        reviewed.extend(_added(tool, RequirementKind.REFUSAL, lambda surface: (FAILED,)))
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
    assessment = assess_floor(
        record,
        (tool.floor, tool.exemptions),
        tuple(bindings),
        tuple(proofs),
        tuple(witnesses),
        reviewed=tuple(dict.fromkeys(reviewed)),
        handler_claims=frozenset(handler_claims),
        shared_claims=shared_claims_of(record.members),
    )
    if assessment.unsent and not any(
        claim.applies is ClaimSelector.ACCEPTED_PROPOSAL and claim.id == "accepted.call_of_the_proposal" for claim in shared.claims
    ):
        raise ValueError(f"no shared claim says why a stored call owes less: {tool.name}")
    return assessment


def _held(tool: _Tool, claim: ReviewedClaim, runs: tuple[Run, ...]) -> dict[ProofCell, set[str]]:
    """The obligations that the runs of a claim's own cases meet."""
    cited = {(case.id, run.variant_id) for case in claim.cases for run in case.runs}
    held: dict[ProofCell, set[str]] = defaultdict(set)
    if not isinstance(claim.basis, FindingBasis):
        for (ref, cell), shown in _answers(tool, claim, _rule(tool.name, claim), runs).items():
            if (ref.case_id, ref.variant_id) in cited:
                held[cell] |= shown
    return held


def _due(tool: _Tool, claim: ReviewedClaim, runs: tuple[Run, ...]) -> dict[ProofCell, set[str]]:
    """What a claim has to meet: all that its rule adds, and whatever a run of its cases speaks about.

    A run that contradicts the rule names the obligation all the same, and then all of it.
    """
    rule = _rule(tool.name, claim)
    due: dict[ProofCell, set[str]] = {cell: set(rule.owed(cell)) for cell in _reviewed(tool, claim, rule)}
    cited = {(case.id, run.variant_id) for case in claim.cases for run in case.runs}
    for cell in _claimed(tool, claim, rule):
        for run in runs:
            if (run.ref.case_id, run.ref.variant_id) in cited and _speaks_for(run, cell):
                try:
                    shown = _shows(tool, claim, rule, run, cell)
                except ValueError:
                    shown = rule.owed(cell)
                due.setdefault(cell, set()).update(shown)
    return due


def runs_of_replaced_claim(tool: ToolId, old: ReviewedClaim, recorded: Mapping[str, bytes], runs: tuple[Run, ...]) -> tuple[Run, ...]:
    """The runs that show what a replaced claim had to meet: those that the base has recorded.

    If the recorder writes another form since then, those files are not read. The same runs then speak as they are
    recorded today. None may be missing, and each has to make the calls that the old claim states, with their outcomes.
    """
    if all(wrong_form(raw) is None for raw in recorded.values()):
        return tuple(run for case_id, raw in recorded.items() for run in decode_runs(raw, tool, case_id))
    by_ref = {run.ref: run for run in runs}
    return tuple(run for case in old.cases for run in _stated_runs(tool.value, case, by_ref))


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
    tool no longer has is not asked for. Its assertion has to stay in the code until the replacement is on the base.

    Every question that replaces a claim or question says why. The question meets nothing and owes at
    least what the claim had to meet: it cites runs that name the same obligations. The tool is then not verified, and
    whatever takes the place of the question later is measured by that debt.
    """
    tool = _live_tool(snapshot, record)
    place = f"{tool.name}/{old.id}"
    for successor in successors:
        if isinstance(successor.basis, FindingBasis) and successor.basis.because is None:
            raise ValueError(f"an open question does not say why it takes the place of a claim: {place} -> {successor.id}")
    if isinstance(old.basis, FindingBasis) and not old.cases:
        # A question from the first review, which no run has ever answered.
        return
    if old.assertion_id not in RULES:
        raise ValueError(f"the assertion of a replaced claim is gone: {place}: {old.assertion_id}")
    due = _due(tool, old, old_runs)
    held: dict[ProofCell, set[str]] = defaultdict(set)
    for successor in successors:
        carried = _due if isinstance(successor.basis, FindingBasis) and successor.cases else _held
        for cell, facets in carried(tool, successor, runs).items():
            held[cell] |= facets
    lost = sorted(
        f"{cell.surface.member.path.value}/{cell.scenario.value}/{'/'.join(cell.subject)[:60]}"
        for cell, facets in due.items()
        if not facets <= held[cell]
    )
    if lost:
        names = ", ".join(claim.id for claim in successors)
        raise ValueError(f"a claim takes the place of {place} and proves less: {names}: {len(lost)} obligations, {lost[:3]}")


def assess_entries(
    repo: Path, snapshot: RegistrarSnapshot, entries: tuple[EntryDocument, ...], shared: SharedDocument
) -> tuple[FloorAssessment, ...]:
    """Assess reviewed tools and count proposal exemptions even when a tool still owes every claim."""
    framing = _shared_framing(shared)
    check_named_tests(repo, "the dictionary", " ".join(GUARDS))
    check_named_tests(repo, f"{SHARED_EXCEPTION.namespace.value}/{framing.id}", f"{FRAMING_TESTS}::{framing.assertion_id}")
    documents: tuple[EntryDocument | SharedDocument, ...] = (*entries, shared)
    for document in documents:
        for claim in document.claims:
            if isinstance(claim, ReviewedClaim):
                place = f"{document.namespace.value}/{claim.id}"
                check_claim_owners(repo, place, claim.owners)
                reasons = " ".join(item.reason for item in claim.out_of_reach)
                check_named_tests(repo, place, f"{claim.assertion_id} {claim.rule} {reasons}")
    for question in shared.questions:
        place = f"{shared.namespace.value}/{question.id}"
        check_claim_owners(repo, place, question.owners)
        # What holds today may name its test.
        check_named_tests(repo, place, question.rule)
    records = {record.tool: record for record in inventory_records(snapshot, entries)}
    return tuple(
        assess_tool(snapshot, records[entry.namespace], entry, shared, approved_runs(repo, entry.namespace), repo=repo)
        for entry in entries
        if entry.namespace.value in snapshot.proposal or any(isinstance(claim, ReviewedClaim) for claim in entry.claims)
    )
