"""Submissions that once were taken for a proof. Each one starts from the approved files and claims of a real tool."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import (
    ComputedInventoryVerdict,
    InventoryVerdict,
    ObservationRef,
    ProofCell,
    RequirementKind,
    Scenario,
    SchemaDocument,
    evaluate_inventory,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    EntryDocument,
    ExcusedRun,
    FindingBasis,
    ReviewedCase,
    ReviewedClaim,
    StatedCall,
    parse_entry,
    parse_shared,
)
from tests.unit.web.composer.tool_dictionary import binder
from tests.unit.web.composer.tool_dictionary.binder import assess_tool, check_succession
from tests.unit.web.composer.tool_dictionary.claim_rules import INSTRUCTED, NO_OBJECT, OMITTED
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, sample_record
from tests.unit.web.composer.tool_dictionary.evidence import Run, approved_runs
from tests.unit.web.composer.tool_dictionary.grammar_rules import ATTEMPT, UNREAD
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REPO = Path(__file__).parents[5]
_ENTRIES = _REPO / "config/cicd/composer-tool-contracts"
_TOOL = ToolId("get_expression_grammar")
_WEB = ("web.none", "web.openai_strict")
_PLANNER = ("planner.none", "planner.openai_strict")


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.fixture(scope="module")
def entry() -> EntryDocument:
    return parse_entry(_ENTRIES / f"{_TOOL.value}.yaml")


@pytest.fixture(scope="module")
def runs() -> tuple[Run, ...]:
    return approved_runs(_REPO, _TOOL)


def _judge(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> tuple[ComputedInventoryVerdict, tuple[ProofCell, ...]]:
    record = sample_record(live, entry)
    result = assess_tool(live, record, entry, parse_shared(_ENTRIES / "shared.yaml"), runs)
    return evaluate_inventory(record, result), result.missing


def _claim(entry: EntryDocument, claim_id: str) -> ReviewedClaim:
    (claim,) = (claim for claim in entry.claims if claim.id == claim_id)
    assert isinstance(claim, ReviewedClaim)
    return claim


def _with_cases(entry: EntryDocument, change: Callable[[ReviewedCase], ReviewedCase | None], *, only: str | None = None) -> EntryDocument:
    """Change the cases as every claim cites them, or as one claim does. ``None`` takes the case away."""
    claims = []
    for claim in entry.claims:
        assert isinstance(claim, ReviewedClaim)
        if only in (None, claim.id):
            claim = replace(claim, cases=tuple(kept for case in claim.cases if (kept := change(case)) is not None))
        claims.append(claim)
    return replace(entry, claims=tuple(claims))


def _without(entry: EntryDocument, runs: tuple[Run, ...], case_id: str, *variants: str) -> tuple[EntryDocument, tuple[Run, ...]]:
    """Take runs out of the approved files and out of every claim, so that the two agree with each other again."""

    def change(case: ReviewedCase) -> ReviewedCase | None:
        if case.id != case_id:
            return case
        kept = tuple(run for run in case.runs if run.variant_id not in variants)
        excused = tuple(item for item in case.excused if item.variant_id not in variants)
        return replace(case, runs=kept, excused=excused) if kept else None

    left = tuple(run for run in runs if run.ref.case_id != case_id or run.ref.variant_id not in variants)
    assert len(left) == len(runs) - len(variants)
    return _with_cases(entry, change), left


def test_the_submission_that_the_others_start_from_is_verified(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    verdict, missing = _judge(live, entry, runs)
    assert verdict.verdict is InventoryVerdict.VERIFIED and verdict.shared_exception and not missing


# What a claim adds to the floor is owed on every path ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_id", "variants", "subjects"),
    [
        # A repaired call was shown on the plain Web wire alone.
        ("root-repair", ("web.openai_strict", *_PLANNER, "mcp"), {INSTRUCTED}),
        ("root-repair", ("mcp",), {INSTRUCTED}),
        ("omitted", ("planner.openai_strict",), {OMITTED}),
        ("array", ("mcp",), {NO_OBJECT}),
    ],
    ids=["instruction-on-one-path", "instruction-not-over-mcp", "omitted-on-one-wire", "frame-not-over-mcp"],
)
def test_a_path_without_a_run_leaves_the_claim_s_own_obligation_owed(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], case_id: str, variants: tuple[str, ...], subjects: set[str]
) -> None:
    verdict, missing = _judge(live, *_without(entry, runs, case_id, *variants))
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
    reviewed = {cell for cell in missing if cell.scenario is Scenario.REVIEWED}
    assert {cell.subject[0] for cell in reviewed} == subjects
    paths = {(cell.surface.member.path, cell.surface.member.dialect) for cell in reviewed}
    gone = {
        (run.surface.member.path, run.surface.member.dialect)
        for run in runs
        if run.ref in {ObservationRef(_TOOL, case_id, v) for v in variants}
    }
    assert paths == gone


@pytest.mark.parametrize(
    ("claim_id", "case_id", "variants"),
    [
        ("refusal.instruction", "root-repair", ("web.openai_strict", *_PLANNER, "mcp")),
        ("evidence.attempt", "read", ("planner.openai_strict",)),
        ("evidence.attempt_unread", "array", ("planner.openai_strict",)),
        ("reach.omitted", "omitted", ("planner.openai_strict",)),
    ],
)
def test_a_run_that_shows_the_claim_cannot_be_excused_from_it(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], claim_id: str, case_id: str, variants: tuple[str, ...]
) -> None:
    excuses = tuple(ExcusedRun(variant, "Left out.") for variant in variants)
    changed = _with_cases(
        entry, lambda case: replace(case, excused=(*case.excused, *excuses)) if case.id == case_id else case, only=claim_id
    )
    with pytest.raises(ValueError, match=rf"a run shows the claim and is excused from it: {_TOOL.value}/{claim_id}: {case_id}/"):
        _judge(live, changed, runs)


def test_the_planner_s_attempt_record_is_owed_on_both_wires(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    strict = {(run.ref.case_id, run.ref.variant_id) for run in runs if run.ref.variant_id == "planner.openai_strict"}
    kept, left = entry, runs
    for case_id, variant in sorted(strict):
        kept, left = _without(kept, left, case_id, variant)
    _, missing = _judge(live, kept, left)
    owed = {cell.subject[0] for cell in missing if cell.scenario is Scenario.REVIEWED}
    assert owed == {ATTEMPT, UNREAD, INSTRUCTED, OMITTED, "framing.q1b_i"}


def test_a_silent_run_needs_an_excuse_that_names_it(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    excused = [(claim.id, case.id) for claim in entry.claims if isinstance(claim, ReviewedClaim) for case in claim.cases if case.excused]
    assert excused
    for claim_id, case_id in excused:
        changed = _with_cases(entry, lambda case, name=case_id: replace(case, excused=()) if case.id == name else case, only=claim_id)
        with pytest.raises(ValueError, match=rf"a run shows nothing of the claim that cites it: {_TOOL.value}/{claim_id}: {case_id}/"):
            _judge(live, changed, runs)


@pytest.mark.parametrize("last", [True, False], ids=["last", "first"])
def test_an_easier_claim_beside_another_one_takes_nothing_off_it(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch, last: bool
) -> None:
    taught = _claim(entry, "teaching.reference")
    harder = replace(binder.RULES[taught.assertion_id], owed=lambda cell: frozenset({"shown", "a sentence that no run shows"}))
    monkeypatch.setattr(binder, "RULES", {**binder.RULES, "every_sentence": harder})
    beside = replace(taught, id="teaching.sentences", assertion_id="every_sentence")
    claims = (*entry.claims, beside) if last else (beside, *entry.claims)
    verdict, missing = _judge(live, replace(entry, claims=claims), runs)
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY and {cell.scenario for cell in missing} == {Scenario.TEACHING}


def test_the_answer_to_an_unread_call_is_no_proof_that_the_tool_refuses_an_argument(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    frames = _with_cases(entry, lambda case: case if case.id == "array" else None, only="refusal.arguments")
    _, missing = _judge(live, frames, runs)
    refusals = {cell.surface.member.path for cell in missing if cell.kind is RequirementKind.REFUSAL and cell.scenario is Scenario.REFUSAL}
    assert refusals == {EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP}


# The shared framing exception -----------------------------------------------------------------------------------------


def test_a_call_that_is_no_object_is_found_under_any_case_name(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    renamed = _with_cases(entry, lambda case: replace(case, id="list") if case.id == "array" else case)
    moved = tuple(replace(run, ref=replace(run.ref, case_id="list")) if run.ref.case_id == "array" else run for run in runs)
    verdict, missing = _judge(live, renamed, moved)
    assert verdict.verdict is InventoryVerdict.VERIFIED and verdict.shared_exception and not missing


@pytest.mark.parametrize("variant", [*_WEB, *_PLANNER])
def test_each_web_and_planner_wire_owes_a_call_that_is_no_object(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str
) -> None:
    verdict, missing = _judge(live, *_without(entry, runs, "array", variant))
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
    (cell,) = (cell for cell in missing if cell.subject == ("framing.q1b_i",))
    assert f"{cell.surface.member.path.value}.{cell.surface.member.dialect}" == variant


# A run does what its case states ---------------------------------------------------------------------------------------


def _one_call_less(runs: tuple[Run, ...]) -> tuple[Run, ...]:
    return tuple(
        replace(run, steps=run.steps[1:]) if run.ref.case_id == "root-repair" and run.ref.variant_id != "mcp" else run for run in runs
    )


def test_a_lost_call_is_missed_whether_or_not_the_case_still_states_it(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    less = _one_call_less(runs)
    with pytest.raises(ValueError, match=r"root-repair/web\.none: 1 calls, stated 2"):
        _judge(live, entry, less)

    def restated(case: ReviewedCase) -> ReviewedCase:
        stated = tuple(replace(run, calls=run.calls[1:]) if run.variant_id != "mcp" else run for run in case.runs)
        return replace(case, runs=stated) if case.id == "root-repair" else case

    with pytest.raises(ValueError, match=r"shows nothing of the claim that cites it: .*root-repair/web\.none"):
        _judge(live, _with_cases(entry, restated), less)


@pytest.mark.parametrize(
    ("case_id", "variant", "call", "says"),
    [
        ("read", "web.openai_strict", StatedCall('{"_elspeth_no_arguments":1}', None), "call 1 sends"),
        ("read", "web.none", StatedCall("{}", "schema_validation"), "call 1 is admitted"),
        ("extra", "web.none", StatedCall('{"extra":true}', None), "call 1 is refused with schema_validation"),
        ("extra", "web.openai_strict", StatedCall('{"extra":true}', "schema_validation"), "call 1 is refused with invalid_wire_envelope"),
        ("extra", "mcp", StatedCall('{"extra":1}', "schema_validation"), "call 1 sends"),
        ("array", "mcp", StatedCall("[]", "schema_validation"), "call 1 is refused with -32602"),
    ],
    ids=[
        "one-for-true",
        "refused-for-admitted",
        "admitted-for-refused",
        "code-of-another-wire",
        "one-for-true-in-an-argument",
        "frame-code",
    ],
)
def test_a_case_that_states_something_else_is_refused(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], case_id: str, variant: str, call: StatedCall, says: str
) -> None:
    def restated(case: ReviewedCase) -> ReviewedCase:
        stated = tuple(replace(run, calls=(call,)) if run.variant_id == variant else run for run in case.runs)
        return replace(case, runs=stated) if case.id == case_id else case

    with pytest.raises(ValueError, match=rf"approved run differs from its case: {_TOOL.value}/{case_id}/{variant}: {says}"):
        _judge(live, _with_cases(entry, restated), runs)


def _admitting(runs: tuple[Run, ...]) -> tuple[Run, ...]:
    """The runs of a tool that takes the argument which it once refused: the answer of ``read``, for the other call."""
    answers = {run.ref.variant_id: run.steps[0] for run in runs if run.ref.case_id == "read"}
    found = []
    for run in runs:
        if run.ref.case_id == "extra" and run.surface.member.path is EntryPath.DIRECT:
            step = answers[run.ref.variant_id]
            evidence = dict(step.evidence)
            if step.receipt("received") is not None:
                evidence["received"] = {**evidence["received"], "canonical": '{"extra":true}'}
            run = replace(run, steps=(replace(step, received={"extra": True}, admitted={"extra": True}, evidence=evidence),))
        found.append(run)
    return tuple(found)


def _loosened(document: SchemaDocument | None) -> SchemaDocument | None:
    if document is None:
        return None
    schema = json.loads(document.json_text)
    schema.pop("additionalProperties", None)
    return replace(document, json_text=json.dumps(schema))


def test_a_refusal_that_the_tool_and_its_schema_drop_together_is_still_stated(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    derived = binder.surface_facts
    monkeypatch.setattr(
        binder,
        "surface_facts",
        lambda *live_tool: tuple(
            replace(fact, arguments=_loosened(fact.arguments), model_schema=_loosened(fact.model_schema)) for fact in derived(*live_tool)
        ),
    )
    with pytest.raises(ValueError, match=r"extra/direct\.default: call 1 is admitted"):
        _judge(live, entry, _admitting(runs))


# Records and answers ---------------------------------------------------------------------------------------------------


def _absent(step: dict[str, Any]) -> None:
    step["evidence"] = {**step["evidence"], "received": {"availability": "absent"}, "settled": {"availability": "absent"}}


def _invented(step: dict[str, Any]) -> None:
    step["evidence"] = {**step["evidence"], "received": {"availability": "present", "canonical": "[]"}}


def _another_version(step: dict[str, Any]) -> None:
    settled = step["evidence"]["settled"]
    settled["reloaded_json"] = json.dumps({**json.loads(settled["reloaded_json"]), "version_after": 999})


def _asks_for_the_same_call(step: dict[str, Any]) -> None:
    (block,) = step["wire"]["blocks"]
    block["text"] = json.dumps({**json.loads(block["text"]), "repair_instruction": f"Call it with {json.dumps(step['received'])}."})


@pytest.mark.parametrize(
    ("case_id", "variant", "change", "says"),
    [
        *[
            (case, variant, _absent, "has lost its record")
            for case, variant in (("omitted", _PLANNER[1]), ("extra", "mcp"), ("array", _WEB[0]))
        ],
        ("read", "direct.audited", _absent, "has lost its record"),
        ("array", _PLANNER[0], _invented, "has a record that nothing writes"),
        ("read", "direct.default", _invented, "has a record that nothing writes"),
        *[("read", variant, _another_version, "names another version") for variant in ("direct.audited", _WEB[0], _PLANNER[1], "mcp")],
        *[
            ("root-repair", variant, _asks_for_the_same_call, "not the one that the refusal asks for")
            for variant in (*_WEB, _PLANNER[0], "mcp")
        ],
    ],
)
def test_a_record_or_an_answer_that_says_something_else_is_an_error(
    live: RegistrarSnapshot,
    entry: EntryDocument,
    runs: tuple[Run, ...],
    case_id: str,
    variant: str,
    change: Callable[[dict[str, Any]], None],
    says: str,
) -> None:
    with pytest.raises(ValueError, match=says):
        _judge(live, entry, altered(runs, case_id, variant, change))


# A claim that takes the place of another one ---------------------------------------------------------------------------


def _succeed(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], old: ReviewedClaim, *new: ReviewedClaim) -> None:
    check_succession(live, sample_record(live, entry), old, runs, new, runs)


def test_a_successor_with_the_same_proof_is_accepted(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    for claim in entry.claims:
        assert isinstance(claim, ReviewedClaim)
        _succeed(live, entry, runs, claim, replace(claim, id=f"{claim.id}_again"))


def test_a_successor_that_proves_less_is_refused(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    instruction, arguments = _claim(entry, "refusal.instruction"), _claim(entry, "refusal.arguments")
    # The other assertion of the same kind reads the same runs and never asks whether the instruction works.
    weaker = replace(arguments, id="refusal.other", cases=instruction.cases)
    with pytest.raises(ValueError, match=r"takes the place of .*/refusal\.instruction and proves less: refusal\.other: 5 obligations"):
        _succeed(live, entry, runs, instruction, weaker)
    # Several claims may share the place of one. Together they have to meet all of it.
    _succeed(live, entry, runs, instruction, weaker, replace(instruction, id="refusal.kept"))
    none = _claim(entry, "arguments.none")
    halves = [replace(none, id=f"arguments.{case.id}", cases=(case,)) for case in none.cases]
    _succeed(live, entry, runs, none, *halves)
    for left_out in ("read", "extra"):
        rest = [claim for claim in halves if claim.id != f"arguments.{left_out}"]
        with pytest.raises(ValueError, match="and proves less"):
            _succeed(live, entry, runs, none, *rest)


def test_an_open_question_cannot_take_the_place_of_a_proof(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    none = _claim(entry, "effects.none")
    question = replace(none, id="effects.open", basis=FindingBasis("What does it change?"))
    with pytest.raises(ValueError, match=r"takes the place of .*/effects\.none and proves less"):
        _succeed(live, entry, runs, none, question)
    _succeed(live, entry, runs, question, none)


def test_what_the_base_owed_and_did_not_show_is_owed_by_the_successor(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    omitted = _claim(entry, "reach.omitted")
    one_wire = tuple(run for run in runs if (run.ref.case_id, run.ref.variant_id) != ("omitted", "planner.openai_strict"))
    with pytest.raises(ValueError, match="and proves less"):
        check_succession(live, sample_record(live, entry), omitted, one_wire, (omitted,), one_wire)
    # The base showed something that the rule of today refuses. The obligation is there all the same.
    refused = altered(runs, "read", "web.none", lambda step: step["resources"].update(blob_writes=[0, 1]))
    effects = _claim(entry, "effects.none")
    check_succession(live, sample_record(live, entry), effects, refused, (effects,), runs)
    fewer = replace(effects, cases=tuple(case for case in effects.cases if case.id not in ("read", "repeat", "root-repair")))
    with pytest.raises(ValueError, match="and proves less"):
        check_succession(live, sample_record(live, entry), effects, refused, (fewer,), runs)


def test_the_assertion_of_a_replaced_claim_stays_until_the_replacement_is_the_base(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    claim = _claim(entry, "reach.omitted")
    monkeypatch.setattr(binder, "RULES", {name: rule for name, rule in binder.RULES.items() if name != claim.assertion_id})
    with pytest.raises(ValueError, match=r"the assertion of a replaced claim is gone: .*/reach\.omitted: refused_when_omitted"):
        _succeed(live, entry, runs, claim, claim)
