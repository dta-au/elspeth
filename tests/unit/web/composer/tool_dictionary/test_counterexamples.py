"""Submissions that once were taken for a proof. Each one starts from the approved files and claims of a real tool."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import (
    ClaimRef,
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
    WITNESS_ROOT,
    Admitted,
    EntryDocument,
    ExcusedRun,
    FindingBasis,
    Refused,
    ReviewedCase,
    ReviewedClaim,
    StatedCall,
    parse_entry,
    parse_shared,
)
from tests.unit.web.composer.tool_dictionary import binder
from tests.unit.web.composer.tool_dictionary.binder import RULES, assess_tool, check_succession, runs_of_replaced_claim
from tests.unit.web.composer.tool_dictionary.blocks import fold, unfold
from tests.unit.web.composer.tool_dictionary.claim_rules import INSTRUCTED, MARKER, NO_OBJECT, OMITTED, constraint, failed_as_stated
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, had_none, rewritten, sample_record, stores
from tests.unit.web.composer.tool_dictionary.evidence import Run, approved_runs
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.grammar_rules import ATTEMPT, UNREAD
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REPO = Path(__file__).parents[5]
_ENTRIES = _REPO / "config/cicd/composer-tool-contracts"
_TOOL = ToolId("get_expression_grammar")
_WEB = ("web.none", "web.openai_strict")
_PLANNER = ("planner.none", "planner.openai_strict")
_SENIOR = ("senior.none", "senior.openai_strict")
_STAGED = ("staged.none", "staged.openai_strict")
# The parameters below need the names before any fixture runs.
_ASSERTIONS = frozenset(
    claim.assertion_id for claim in parse_entry(_ENTRIES / f"{_TOOL.value}.yaml").claims if isinstance(claim, ReviewedClaim)
)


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


def _of_kind(entry: EntryDocument, kind: RequirementKind) -> EntryDocument:
    return replace(entry, claims=tuple(claim for claim in entry.claims if isinstance(claim, ReviewedClaim) and claim.kind is kind))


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
    ("cases", "variants", "subjects"),
    [
        # A repaired call was shown on the plain Web wire alone.
        (("root-repair",), ("web.openai_strict", *_PLANNER, *_SENIOR, "mcp"), {INSTRUCTED}),
        (("root-repair",), ("mcp",), {INSTRUCTED}),
        (("omitted",), ("planner.openai_strict",), {OMITTED}),
        # The planner's own refusal does not speak for the senior model.
        (("omitted",), ("senior.openai_strict",), {OMITTED}),
        (("array", "text-arguments", "number-arguments"), ("mcp",), {NO_OBJECT}),
        (("true-marker",), ("web.none",), {MARKER}),
        (("true-marker",), ("planner.none", "senior.none"), {MARKER}),
    ],
    ids=[
        "instruction-on-one-path",
        "instruction-not-over-mcp",
        "omitted-on-one-wire",
        "omitted-at-one-stage",
        "frame-not-over-mcp",
        "marker-not-in-the-web",
        "marker-not-in-the-planner",
    ],
)
def test_a_path_without_a_run_leaves_the_claim_s_own_obligation_owed(
    live: RegistrarSnapshot,
    entry: EntryDocument,
    runs: tuple[Run, ...],
    cases: tuple[str, ...],
    variants: tuple[str, ...],
    subjects: set[str],
) -> None:
    changed, left = entry, runs
    for case_id in cases:
        changed, left = _without(changed, left, case_id, *variants)
    verdict, missing = _judge(live, changed, left)
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
    reviewed = {cell for cell in missing if cell.scenario is Scenario.REVIEWED}
    assert {cell.subject[0] for cell in reviewed} == subjects
    paths = {(cell.surface.member.path, cell.surface.member.dialect) for cell in reviewed}
    gone = {
        (run.surface.member.path, run.surface.member.dialect)
        for run in runs
        if run.ref in {ObservationRef(_TOOL, case_id, v) for case_id in cases for v in variants}
    }
    assert paths == gone


@pytest.mark.parametrize(
    ("claim_id", "case_id", "variants"),
    [
        ("refusal.instruction_admitted", "root-repair", ("web.openai_strict", *_PLANNER, *_SENIOR, "mcp")),
        ("evidence.attempt_information", "read", ("planner.openai_strict",)),
        ("evidence.attempt_unread_frames", "array", ("planner.openai_strict",)),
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


@pytest.mark.parametrize("wire", [*_PLANNER, *_SENIOR])
def test_the_planner_s_attempt_record_is_owed_on_each_wire_and_stage(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], wire: str
) -> None:
    strict = {(run.ref.case_id, run.ref.variant_id) for run in runs if run.ref.variant_id == wire}
    kept, left = entry, runs
    for case_id, variant in sorted(strict):
        kept, left = _without(kept, left, case_id, variant)
    _, missing = _judge(live, kept, left)
    owed = {cell.subject[0] for cell in missing if cell.scenario is Scenario.REVIEWED}
    # On the strict wire the marker is no argument.
    assert owed == {ATTEMPT, UNREAD, INSTRUCTED, OMITTED, "framing.q1b_i"} | ({MARKER} if wire.endswith(".none") else set())


def test_a_silent_run_needs_an_excuse_that_names_it(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    excused = [(claim.id, case.id) for claim in entry.claims if isinstance(claim, ReviewedClaim) for case in claim.cases if case.excused]
    assert excused

    def unexcused(name: str, case: ReviewedCase) -> ReviewedCase:
        return replace(case, excused=()) if case.id == name else case

    for claim_id, case_id in excused:
        changed = _with_cases(entry, partial(unexcused, case_id), only=claim_id)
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


def _returns_the_grammar(step: dict[str, Any]) -> None:
    if step["actual"]["kind"] == "returned":
        step["actual"]["members"]["data"]["grammar"] = "row['a']"
        return
    (block,) = step["wire"]["blocks"]
    block["text"] = json.dumps({**json.loads(block["text"]), "grammar": "row['a']"})


@pytest.mark.parametrize(
    ("case_id", "variant"),
    [("extra", "direct.schema-returning"), ("extra", _WEB[0]), ("extra", _PLANNER[1]), ("extra", "mcp"), ("array", _WEB[1])],
)
def test_a_refusal_holds_nothing_but_what_a_refusal_may_hold(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], case_id: str, variant: str
) -> None:
    with pytest.raises(ValueError, match=rf"contradicts refusal\.answered: .*{case_id}/{variant}: .*the refusal returns something else"):
        _judge(live, entry, altered(runs, case_id, variant, _returns_the_grammar))


def test_the_answer_to_an_unread_call_is_no_proof_that_the_tool_refuses_an_argument(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    frames = _with_cases(entry, lambda case: case if case.id == "array" else None, only="refusal.answered")
    _, missing = _judge(live, frames, runs)
    refusals = {cell.surface.member.path for cell in missing if cell.kind is RequirementKind.REFUSAL and cell.scenario is Scenario.REFUSAL}
    assert refusals == {EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP}


def test_a_call_outside_the_offer_is_no_proof_that_the_wire_form_is_asked_for(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    """The call lacks the marker, and was refused before anybody read its form. Here it is recorded under the usual offer."""
    variant = "planner.openai_strict"
    (usual,) = (run.surface for run in runs if (run.ref.case_id, run.ref.variant_id) == ("read", variant))
    (outside,) = (run for run in runs if (run.ref.case_id, run.ref.variant_id) == ("omitted", variant))
    misplaced = replace(outside, ref=replace(outside.ref, case_id="misplaced"), surface=usual)
    (case,) = _claim(entry, "reach.omitted").cases
    cited = replace(case, id="misplaced", runs=tuple(run for run in case.runs if run.variant_id == variant))
    arguments = _claim(entry, "arguments.empty_object")
    claims = tuple(replace(arguments, cases=(*arguments.cases, cited)) if claim is arguments else claim for claim in entry.claims)
    with pytest.raises(ValueError, match=r"approved run contradicts arguments\.empty_object: .*no record says whether the call kept"):
        _judge(live, replace(entry, claims=claims), (*runs, misplaced))


# The shared framing exception -----------------------------------------------------------------------------------------


def test_a_call_that_is_no_object_is_found_under_any_case_name(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    renamed = _with_cases(entry, lambda case: replace(case, id="list") if case.id == "array" else case)
    moved = tuple(replace(run, ref=replace(run.ref, case_id="list")) if run.ref.case_id == "array" else run for run in runs)
    verdict, missing = _judge(live, renamed, moved)
    assert verdict.verdict is InventoryVerdict.VERIFIED and verdict.shared_exception and not missing


@pytest.mark.parametrize("variant", [*_WEB, *_PLANNER, *_SENIOR])
def test_each_web_and_planner_wire_owes_a_call_that_is_no_object(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str
) -> None:
    verdict, missing = _judge(live, *_without(entry, runs, "array", variant))
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
    (cell,) = (cell for cell in missing if cell.subject == ("framing.q1b_i",))
    stage = "senior" if cell.surface.carrier is Carrier.SENIOR_HATCH else cell.surface.member.path.value
    assert f"{stage}.{cell.surface.member.dialect}" == variant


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
        ("read", "web.openai_strict", StatedCall('{"_elspeth_no_arguments":1}', Admitted()), "call 1 sends"),
        ("read", "web.none", StatedCall("{}", Refused("schema_validation")), "call 1 is admitted"),
        ("extra", "web.none", StatedCall('{"extra":true}', Admitted()), "call 1 is refused with schema_validation"),
        (
            "extra",
            "web.openai_strict",
            StatedCall('{"extra":true}', Refused("schema_validation")),
            "call 1 is refused with invalid_wire_envelope",
        ),
        ("extra", "mcp", StatedCall('{"extra":1}', Refused("schema_validation")), "call 1 sends"),
        ("array", "mcp", StatedCall("[]", Refused("schema_validation")), "call 1 is refused with -32602"),
        ("null-arguments", "mcp", StatedCall(None, Admitted()), "call 1 sends null"),
        ("left-out", "mcp", StatedCall("null", Admitted()), "call 1 leaves its arguments out"),
    ],
    ids=[
        "one-for-true",
        "refused-for-admitted",
        "admitted-for-refused",
        "code-of-another-wire",
        "one-for-true-in-an-argument",
        "frame-code",
        "left-out-for-null",
        "null-for-left-out",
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
            evidence = deepcopy(dict(step.evidence))
            if step.receipt("received") is not None:
                rewritten(evidence, "received", '{"extra":true}')
            run = replace(run, steps=(replace(step, received={"extra": True}, admitted={"extra": True}, evidence=evidence),))
        found.append(run)
    return tuple(found)


def _loosened(document: SchemaDocument) -> SchemaDocument:
    schema = json.loads(document.json_text)
    schema.pop("additionalProperties", None)
    return replace(document, json_text=json.dumps(schema))


def test_a_refusal_that_the_tool_and_its_schema_drop_together_is_still_stated(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    derived = surface_facts
    monkeypatch.setattr(
        binder,
        "surface_facts",
        lambda *live_tool: tuple(
            replace(fact, arguments=_loosened(fact.arguments), model_schema=fact.model_schema and _loosened(fact.model_schema))
            for fact in derived(*live_tool)
        ),
    )
    with pytest.raises(ValueError, match=r"extra/direct\.default: call 1 is admitted"):
        _judge(live, entry, _admitting(runs))


# Evidence that is not there --------------------------------------------------------------------------------------------


_SURFACES = ("direct.default", "direct.schema-raising", "direct.schema-returning", "direct.audited", "discovery", "mcp")


@pytest.mark.parametrize("variant", [*_SURFACES, *_WEB, *_STAGED, *_PLANNER, *_SENIOR])
def test_every_claim_is_owed_again_on_a_surface_without_runs(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str
) -> None:
    """Whatever a rule finds on one surface, it finds nothing there once the surface has no run, and says so."""
    tool, claims = binder._live_tool(live, sample_record(live, entry)), [_claim(entry, claim.id) for claim in entry.claims]
    surfaces = {run.surface for run in runs if run.ref.variant_id == variant and run.ref.case_id != "omitted"}
    shown = {
        claim.id: {cell for _, cell in binder._answers(tool, claim, RULES[claim.assertion_id], runs) if cell.surface in surfaces}
        for claim in claims
    }
    # Another surface may speak for a cell. Only what the runs of this one alone have shown can be lost with them.
    others = tuple(run for run in runs if run.ref.variant_id != variant)
    left = {
        claim.id: {cell for _, cell in binder._answers(tool, claim, RULES[claim.assertion_id], others) if cell.surface in surfaces}
        for claim in claims
    }
    lost = {name: cells - left[name] for name, cells in shown.items() if cells - left[name]}
    assert {"effects.whole_store", "evidence.tool_record"} <= set(lost) or variant in _STAGED
    stripped, kept = entry, runs
    for case_id in {run.ref.case_id for run in runs if run.ref.variant_id == variant}:
        stripped, kept = _without(stripped, kept, case_id, variant)
    verdict, missing = _judge(live, stripped, kept)
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
    assert set().union(*lost.values()) <= set(missing)


def test_the_surfaces_above_reach_every_claim(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    assert {run.ref.variant_id for run in runs} == {*_SURFACES, *_WEB, *_STAGED, *_PLANNER, *_SENIOR}
    tool = binder._live_tool(live, sample_record(live, entry))
    for claim in entry.claims:
        assert isinstance(claim, ReviewedClaim)
        if claim.id == "refusal.failed":
            assert not claim.cases and {item.path for item in claim.out_of_reach} == {binder._place(s) for s in tool.callable}
        else:
            assert binder._answers(tool, claim, RULES[claim.assertion_id], runs), claim.id


@pytest.mark.parametrize(
    ("assertion", "fault"),
    [("argument_refusal", "two claims cite one run under one assertion"), ("metadata_refusal", "names an assertion of another tool")],
)
def test_a_claim_cannot_stand_under_an_easier_assertion(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], assertion: str, fault: str
) -> None:
    """Its text would stay, and nothing would ask for the call that the refusal names."""
    instruction = _claim(entry, "refusal.instruction_admitted")
    changed = tuple(replace(instruction, assertion_id=assertion) if claim is instruction else claim for claim in entry.claims)
    with pytest.raises(ValueError, match=fault):
        _judge(live, replace(entry, claims=changed), runs)


def _broken_kind(step: dict[str, Any]) -> None:
    step["actual"]["kind"] = "crash"


def _version(name: str) -> Callable[[dict[str, Any]], None]:
    def change(step: dict[str, Any]) -> None:
        row = json.loads(step["evidence"]["settled"]["reloaded_json"])
        row[name] = float(row[name])
        step["evidence"]["settled"]["reloaded_json"] = json.dumps(row)

    return change


def _cache_text(step: dict[str, Any]) -> None:
    row = json.loads(step["evidence"]["settled"]["reloaded_json"])
    step["evidence"]["settled"]["reloaded_json"] = json.dumps({**row, "cache_hit": "false"})


def _change_record(step: dict[str, Any], **changes: Any) -> None:
    for name in ("received", "settled"):
        receipt = step["evidence"][name]
        receipt["reloaded_json"] = json.dumps({**json.loads(receipt["reloaded_json"]), **changes})
        receipt["status"] = json.loads(receipt["reloaded_json"])["status"]


def _says_that_the_tool_ran(step: dict[str, Any]) -> None:
    _change_record(step, status="success", error_category=None, version_after=step["after"]["version"])


def _notes_of_the_form(note: object) -> Callable[[dict[str, Any]], None]:
    """The run and its stored record say the same of the wire form."""

    def change(step: dict[str, Any]) -> None:
        step["wire"]["wire_conformant"] = note
        _change_record(step, wire_conformant=note)

    return change


def _forgets_the_form(step: dict[str, Any]) -> None:
    settled = step["evidence"]["settled"]
    row = json.loads(settled["reloaded_json"])
    settled["reloaded_json"] = json.dumps({key: value for key, value in row.items() if key != "wire_conformant"})


def _made_by_the_planner(step: dict[str, Any]) -> None:
    _change_record(step, actor="planner-user")


def _zero_success(step: dict[str, Any]) -> None:
    for block in step["wire"]["blocks"]:
        if block["call_id"] == step["call_id"]:
            block["text"] = json.dumps({**json.loads(block["text"]), "success": 0})


@pytest.mark.parametrize(
    ("case_id", "variant", "call", "change", "fault"),
    [
        ("repeat", "web.none", 1, _cache_text, "the record says 'false' of the cache"),
        ("read", "web.none", 0, _version("version_before"), "another version of the draft before the call"),
        ("read", "web.none", 0, _version("version_after"), "another version of the draft"),
        ("omitted", "planner.none", 0, _zero_success, "does not say that the call failed"),
        (
            "read",
            "web.none",
            0,
            stores("blobs", True, True),
            r"is not complete.*changed",
        ),
        ("omitted", "planner.none", 0, stores("blobs", 1, 1.0), r"is not complete.*changed"),
        ("omitted", "planner.none", 0, _says_that_the_tool_ran, r"contradicts reach\.omitted"),
        ("omitted", "planner.none", 0, lambda step: _change_record(step, status="success"), r"contradicts reach\.omitted"),
        (
            "omitted",
            "planner.none",
            0,
            lambda step: _change_record(step, error_category="schema_validation"),
            r"contradicts reach\.omitted",
        ),
        ("omitted", "planner.none", 0, _notes_of_the_form(1), r"is not complete.*wire_conformant"),
        ("omitted", "planner.none", 0, _notes_of_the_form(False), r"is not complete.*wire_conformant"),
        ("omitted", "planner.none", 0, lambda step: _change_record(step, wire_conformant=False), r"is not complete.*wire_conformant"),
        ("omitted", "planner.none", 0, _forgets_the_form, r"is not complete.*wire_conformant"),
        ("read", "web.none", 0, _notes_of_the_form(None), r"is not complete.*wire_conformant"),
        ("read", "web.none", 0, _notes_of_the_form(1), r"is not complete.*wire_conformant"),
        ("read", "web.none", 0, lambda step: _change_record(step, wire_conformant=1), r"is not complete.*wire_conformant"),
        ("unmarked", "planner.openai_strict", 0, _notes_of_the_form(None), r"is not complete.*wire_conformant"),
        ("read", "web.none", 0, _made_by_the_planner, r"is not complete.*actor"),
        ("true-marker", "web.none", 0, _broken_kind, r"an outcome that nobody can approve: .*crash"),
        ("extra", "planner.none", 0, _broken_kind, r"an outcome that nobody can approve: .*crash"),
    ],
    ids=[
        "cache-text",
        "version-before",
        "version-after",
        "answer",
        "count-true",
        "count-float",
        "record-of-a-run",
        "status-outside-the-offer",
        "category-outside-the-offer",
        "form-outside-the-offer",
        "form-false-outside-the-offer",
        "form-in-the-record-alone",
        "form-not-in-the-record",
        "form-of-a-read-call",
        "form-of-a-read-call-as-a-number",
        "form-in-its-record-as-a-number",
        "form-of-a-refused-call",
        "another-actor",
        "crash-in-the-web",
        "crash-in-the-planner",
    ],
)
def test_a_value_of_another_type_or_kind_is_refused(
    live: RegistrarSnapshot,
    entry: EntryDocument,
    runs: tuple[Run, ...],
    case_id: str,
    variant: str,
    call: int,
    change: Callable[[dict[str, Any]], None],
    fault: str,
) -> None:
    with pytest.raises(ValueError, match=fault):
        _judge(live, entry, altered(runs, case_id, variant, change, call=call))


@pytest.mark.parametrize("assertion", sorted(_ASSERTIONS))
def test_a_rule_that_sees_nothing_is_an_error(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch, assertion: str
) -> None:
    rule = RULES[assertion]
    monkeypatch.setattr(binder, "RULES", {**RULES, assertion: replace(rule, check=lambda run, cell, ground: None)})
    # The rule on the arguments is known by its check, so that another check loses the right to state constraints first.
    said = "only the claim on the arguments states constraints" if rule.check is constraint else "shows nothing of the claim that cites it"
    if rule.check is failed_as_stated:
        said = "claim has no cases"
    with pytest.raises(ValueError, match=said):
        _judge(live, entry, runs)


def test_only_the_claim_on_the_arguments_states_constraints(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    stated = next(claim.constraints for claim in entry.claims if isinstance(claim, ReviewedClaim) and claim.constraints)
    effects = _claim(entry, "effects.whole_store")
    claims = tuple(replace(effects, constraints=stated) if claim is effects else claim for claim in entry.claims)
    changed = replace(entry, claims=claims)
    with pytest.raises(
        ValueError, match=r"only the claim on the arguments states constraints: get_expression_grammar/effects\.whole_store"
    ):
        _judge(live, changed, runs)


def _parts(value: Mapping[str, Any], way: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """Every filled part of a recorded call, down to the parts of a receipt. The contents of a draft or a result are for the claims."""
    for name, part in value.items():
        if part is not None:
            yield (*way, name)
        if isinstance(part, dict) and name not in ("before", "after", "members"):
            yield from _parts(part, (*way, name))


def _left_to_what_follows(run: Run, part: tuple[str, ...]) -> str | None:
    """The few losses that the check on completeness leaves to the case or to a claim, and what is then said of them."""
    if part[0] == "received" and (len(part) > 1 or run.surface.member.path is EntryPath.MCP):
        if len(part) > 1 and run.steps[0].wire["wire_conformant"] is True:
            # The record then says of the changed arguments that they keep the form.
            return "approved run is not true"
        # Null is a value there. The case states what was sent.
        return "approved run differs from its case"
    return None


def _kinds(runs: tuple[Run, ...]) -> list[Run]:
    """One run of each kind: the same surface, and the same outcome of its first call."""
    found: dict[tuple[Any, ...], Run] = {}
    for run in runs:
        found.setdefault((run.surface, run.steps[0].actual["kind"], run.steps[0].refusal), run)
    return list(found.values())


@pytest.mark.parametrize("path", list(EntryPath))
def test_each_part_of_a_recorded_call_is_missed_when_it_is_gone(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], path: EntryPath
) -> None:
    """The parts come from the recordings, so that a new one is asked for from its first day. The error names the lost part."""
    seen = set()
    for run in _kinds(runs):
        if run.surface.member.path is not path:
            continue
        for part in _parts(asdict(run.steps[0])):
            if part == ("left_out",):
                # A flag, and not a part: what it says is compared with the call that the case states.
                continue

            def lose(step: dict[str, Any], part: tuple[str, ...] = part) -> None:
                *way, last = part
                for key in way:
                    step = step[key]
                step[last] = None

            seen.add(part)
            changed = altered(runs, run.ref.case_id, run.ref.variant_id, lose)
            (lost,) = (other for other in changed if other.ref == run.ref)
            place, way = f"{run.ref.case_id}/{run.ref.variant_id}", "/".join(part)
            if (says := _left_to_what_follows(run, part)) is None:
                # A part that is empty on some paths is missed by its own name, any other by its whole way.
                name = re.escape(part[-1] if way in binder._MAY_BE_EMPTY else way)
                with pytest.raises(ValueError, match=rf"approved run is not complete: .*/{place}: call 1: .*'{name}'"):
                    binder._check_complete(lost)
            else:
                binder._check_complete(lost)
                with pytest.raises(ValueError, match=rf"{says}: .*{place}"):
                    _judge(live, entry, changed)
    assert bool(seen) is (path in {EntryPath.DIRECT, EntryPath.DISCOVERY, EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP})


@pytest.mark.parametrize(
    ("variant", "group", "name", "value"),
    [
        *[(variant, "resources", name, []) for variant in ("direct.default", "mcp") for name in ("held", "changed")],
        # Somebody who says that there is none has looked. On these paths nobody can.
        *[(variant, "resources", name, "absent") for variant in ("direct.default", "mcp") for name in ("held", "changed")],
        *[("web.none", "resources", name, [[], []]) for name in ("information", "attempt")],
        *[(variant, "resources", name, "not-measured") for variant in ("web.none", "mcp") for name in ("information", "attempt")],
        ("web.none", "wire", "sdk_is_error", False),
        *[(variant, "wire", "availability", "not-applicable") for variant in (*_WEB, *_PLANNER, "mcp")],
        ("planner.none", "wire", "availability", "absent-terminal"),
        ("direct.default", "wire", "availability", "present"),
    ],
)
def test_a_part_that_its_path_never_has_is_an_error(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str, group: str, name: str, value: Any
) -> None:
    changed = altered(runs, "read", variant, lambda step: step[group].update({name: value}))
    said = "wire" if name == "availability" else name
    with pytest.raises(ValueError, match=rf"approved run is not complete: .*/read/{variant}: call 1: \['{said}'\]"):
        _judge(live, entry, changed)


@pytest.mark.parametrize("variant", [*_WEB, *_STAGED, *_PLANNER, *_SENIOR, "mcp"])
def test_an_answer_without_a_word_is_missed(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str) -> None:
    case_id = "explicit" if variant in _STAGED else "read"
    with pytest.raises(ValueError, match=rf"approved run is not complete: .*{case_id}/{variant}: call 1: \['answer'\]"):
        _judge(live, entry, altered(runs, case_id, variant, lambda step: step["wire"].update(blocks=[])))


@pytest.mark.parametrize("ran", [True, False], ids=["of-a-call-that-ran", "of-a-refused-call"])
@pytest.mark.parametrize("variant", ["direct.audited", *_WEB, *_PLANNER, *_SENIOR, "mcp"])
def test_the_records_of_a_call_that_ran_and_of_a_refused_one_are_both_owed(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str, ran: bool
) -> None:
    """Each is written in its own place. The one that is left does not speak for the other."""
    (surface,) = {run.surface for run in runs if (run.ref.case_id, run.ref.variant_id) == ("read", variant)}
    kept, left = entry, runs
    for run in runs:
        if run.ref.variant_id == variant and any(step.executed is ran for step in run.steps):
            kept, left = _without(kept, left, run.ref.case_id, variant)
    assert any(run.surface == surface and run.steps[0].receipt("settled") is not None for run in left)
    _, missing = _judge(live, kept, left)
    assert [cell.surface for cell in missing if cell.scenario is Scenario.AUDIT] == [surface]


@pytest.mark.parametrize("name", ["received", "settled"])
@pytest.mark.parametrize("part", ["call_id", "tool", "status", "canonical", "digest"])
def test_a_receipt_that_differs_from_its_record_is_an_error(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], name: str, part: str
) -> None:
    changed = altered(runs, "read", "web.none", lambda step: step["evidence"][name].update({part: "another"}))
    with pytest.raises(ValueError, match=rf"approved run is not complete: .*read/web\.none: call 1: \['evidence/{name}'\]"):
        _judge(live, entry, changed)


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
            for case, variant in (("omitted", _PLANNER[1]), ("extra", "mcp"), ("array", _WEB[0]), ("read", _SENIOR[0]))
        ],
        ("read", "direct.audited", _absent, "has lost its record"),
        *[("array", variant, _invented, "has a record that nothing writes") for variant in (_PLANNER[0], _SENIOR[1], "mcp")],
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


def _keeps_something_else(step: dict[str, Any]) -> None:
    rewritten(step["evidence"], "received", '{"another":true}')


@pytest.mark.parametrize(
    ("case_id", "variant"),
    [
        *[("extra", variant) for variant in ("direct.audited", *_WEB, *_PLANNER, *_SENIOR, "mcp")],
        *[("array", variant) for variant in ("direct.audited", *_WEB)],
        *[("read", variant) for variant in ("direct.audited", *_WEB, *_PLANNER, *_SENIOR, "mcp")],
        *[("omitted", variant) for variant in (*_PLANNER, *_SENIOR)],
        ("null-arguments", "mcp"),
        ("left-out", "mcp"),
    ],
)
def test_the_record_keeps_the_stated_form_of_the_arguments(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], case_id: str, variant: str
) -> None:
    with pytest.raises(ValueError, match=rf"approved run contradicts .*{case_id}/{variant}"):
        _judge(live, entry, altered(runs, case_id, variant, _keeps_something_else))


def _says_less(step: dict[str, Any]) -> None:
    (block,) = (block for block in step["wire"]["blocks"] if block["call_id"] == step["call_id"])
    block["text"] = json.dumps({**json.loads(block["text"]), "error": "No."})


@pytest.mark.parametrize("variant", [*_PLANNER, *_SENIOR])
def test_the_words_of_the_refusal_outside_the_offer_are_stated(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str
) -> None:
    with pytest.raises(ValueError, match=rf"approved run contradicts reach\.omitted: .*omitted/{variant}"):
        _judge(live, entry, altered(runs, "omitted", variant, _says_less))


# What the product decides is written out -------------------------------------------------------------------------------


def _drop_from_the_wire(step: dict[str, Any], change: Callable[[dict[str, Any]], None]) -> None:
    """Change the validation in the answer, in the result and in the record, as a change of the product would."""
    change(step["actual"]["members"]["validation"])
    for block in (step["wire"] or {}).get("blocks", ()):
        if block["call_id"] == step["call_id"]:
            body = json.loads(block["text"])
            change(body["validation"])
            block["text"] = json.dumps(body)
    if step["evidence"]["settled"]["availability"] == "present":
        body = json.loads(step["evidence"]["settled"]["canonical"])
        change(body["validation"])
        rewritten(step["evidence"], "settled", json.dumps(body))


def _another_code(validation: dict[str, Any]) -> None:
    validation["errors"][0]["error_code"] = "no_input"


def _another_field(validation: dict[str, Any]) -> None:
    validation["errors"][0]["remedy"] = "Add a source."


def _a_warning(validation: dict[str, Any]) -> None:
    validation["warnings"].append({"component": "source", "message": "Slow.", "severity": "low", "error_code": "slow_source"})


def _no_warning(validation: dict[str, Any]) -> None:
    validation["warnings"] = []


def _another_suggestion(validation: dict[str, Any]) -> None:
    validation["suggestions"][0]["message"] = "All is well."


def _another_word(validation: dict[str, Any]) -> None:
    validation["errors"][1]["message"] = "Add a sink."


def _valid_when_empty(validation: dict[str, Any]) -> None:
    validation.update(is_valid=True, errors=[])


def _an_error_of_a_whole_draft(validation: dict[str, Any]) -> None:
    error = {"component": "source", "message": "No source configured.", "severity": "high", "error_code": "no_source_configured"}
    validation.update(is_valid=False, errors=[error])


@pytest.mark.parametrize(
    ("case", "variant", "change"),
    [
        # An unfinished draft. The call is the first of a run that repeats it, or a Python call.
        *[
            (case, variant, change)
            for case, variant in (
                ("read", "direct.schema-raising"),
                *(("repeat", name) for name in (*_WEB, _PLANNER[1], _SENIOR[0], "mcp")),
            )
            for change in (_another_code, _another_field, _another_word, _a_warning, _valid_when_empty)
        ],
        # A complete draft. It has a warning and a suggestion, and no error.
        *[
            ("read", variant, change)
            for variant in ("direct.default", *_WEB, _PLANNER[1], _SENIOR[0], "mcp")
            for change in (_a_warning, _no_warning, _another_suggestion, _an_error_of_a_whole_draft)
        ],
    ],
)
def test_the_validation_of_a_draft_is_stated_and_not_asked_of_the_product(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], case: str, variant: str, change: Callable[[dict[str, Any]], None]
) -> None:
    with pytest.raises(ValueError, match=rf"approved run contradicts .*{case}/{variant}"):
        _judge(live, entry, altered(runs, case, variant, lambda step: _drop_from_the_wire(step, change)))


@pytest.mark.parametrize(
    ("constraints", "says"),
    [
        (lambda stated: stated[1:], "unstated"),
        (lambda stated: (*stated, ("model", "/required/topic")), "lost"),
        (lambda stated: (), "unstated"),
    ],
    ids=["one-less", "one-more", "none"],
)
def test_a_claim_states_every_constraint_of_the_live_schemas(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], constraints: Callable[[Any], Any], says: str
) -> None:
    arguments = _claim(entry, "arguments.empty_object")
    claims = tuple(
        replace(arguments, constraints=constraints(arguments.constraints)) if claim is arguments else claim for claim in entry.claims
    )
    with pytest.raises(ValueError, match=rf"constraints differ from the claim: {_TOOL.value}/arguments\.empty_object: .*{says} \[\("):
        _judge(live, replace(entry, claims=claims), runs)


def test_a_constraint_that_the_schemas_lose_is_missed(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    derived = surface_facts
    monkeypatch.setattr(
        binder,
        "surface_facts",
        lambda *live_tool: tuple(
            replace(fact, arguments=_loosened(fact.arguments), model_schema=fact.model_schema and _loosened(fact.model_schema))
            for fact in derived(*live_tool)
        ),
    )
    lost = r"lost \[\('model', '/additionalProperties'\), \('semantic', '/additionalProperties'\)\]"
    with pytest.raises(ValueError, match=rf"constraints differ from the claim: .*{lost}"):
        _judge(live, entry, runs)


# No effect -------------------------------------------------------------------------------------------------------------


def _moves_the_draft(step: dict[str, Any]) -> None:
    step["after"] = {**step["after"], "metadata": {**step["after"]["metadata"], "name": "Another"}}


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (stores("composition_proposals", 1, 1), "changed what no claim names: .'composition_proposals'"),
        (lambda step: step["resources"].update(changed="not-measured"), "changed"),
        (lambda step: step["resources"].update(held="not-measured"), "held"),
        (stores("interpretation_events", 1, 2), "changed what no claim names: .'interpretation_events'"),
        # A table that the schema gets one day, or one that no run fills.
        (stores("a_table_of_tomorrow", 0, 1), "changed what no claim names: .'a_table_of_tomorrow'"),
        (stores("composition_states", 1, 1), "changed what no claim names: .'composition_states'"),
        (had_none("approvals"), "nothing that a call could change: .'approvals'"),
        (_moves_the_draft, "the draft changed"),
    ],
    ids=[
        "same-count-other-content",
        "content-not-compared",
        "not-counted",
        "one-more",
        "new-table",
        "saved-draft",
        "nothing-there",
        "draft",
    ],
)
def test_every_run_with_a_store_shows_that_nothing_changed(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], change: Callable[[dict[str, Any]], None], says: str
) -> None:
    stored = [run.ref for run in runs if run.surface.member.path in (EntryPath.WEB, EntryPath.PLANNER)]
    assert {"omitted", "explicit", "true-marker"} <= {ref.case_id for ref in stored}
    for ref in stored:
        place = f"{_TOOL.value}/{ref.case_id}/{ref.variant_id}"
        with pytest.raises(ValueError, match=rf"approved run (contradicts effects\.whole_store|is not complete): {place}: .*{says}"):
            _judge(live, entry, altered(runs, ref.case_id, ref.variant_id, change))


# An exclusion is shown where it holds ----------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", _STAGED)
def test_a_read_that_never_waits_needs_a_run_of_a_session_that_approves_each_change(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str
) -> None:
    verdict, missing = _judge(live, *_without(entry, runs, "explicit", variant))
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
    (cell,) = missing
    assert cell.scenario is Scenario.EXCLUDED and f"staged.{cell.surface.member.dialect}" == variant


@pytest.mark.parametrize("variant", _STAGED)
def test_a_read_that_is_not_answered_in_its_turn_is_an_error(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str
) -> None:
    """The case may state the refusal, so that the run does what its case says. The claim still promises an answer."""
    wire = variant.replace("staged", "web")
    (refused,) = (run for run in runs if (run.ref.case_id, run.ref.variant_id) == ("extra", wire))
    (calls,) = {
        run.calls
        for claim in entry.claims
        if isinstance(claim, ReviewedClaim)
        for case in claim.cases
        if case.id == "extra"
        for run in case.runs
        if run.variant_id == wire
    }

    def restated(case: ReviewedCase) -> ReviewedCase:
        stated = tuple(replace(run, calls=calls) if run.variant_id == variant else run for run in case.runs)
        return replace(case, runs=stated) if case.id == "explicit" else case

    moved = tuple(
        replace(run, steps=refused.steps) if (run.ref.case_id, run.ref.variant_id) == ("explicit", variant) else run for run in runs
    )
    reach = _of_kind(entry, RequirementKind.REACH)
    with pytest.raises(
        ValueError, match=rf"approved run contradicts reach\.nothing_to_approve: .*explicit/{variant}: .*the call was not answered at once"
    ):
        _judge(live, _with_cases(reach, restated), moved)


@pytest.mark.parametrize("variant", _STAGED)
def test_a_read_that_leaves_a_proposal_is_no_read(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], variant: str
) -> None:
    # Without the claim on effects, which refuses such a run too, the claim on proposals has to see it.
    reach = _of_kind(entry, RequirementKind.REACH)
    waits = altered(runs, "explicit", variant, stores("composition_proposals", 1, 2))
    with pytest.raises(
        ValueError, match=rf"approved run contradicts reach\.nothing_to_approve: .*explicit/{variant}: .*the call left a proposal"
    ):
        _judge(live, reach, waits)


# A claim that takes the place of another one ---------------------------------------------------------------------------


def _succeed(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], old: ReviewedClaim, *new: ReviewedClaim) -> None:
    check_succession(live, sample_record(live, entry), old, runs, new, runs)


def test_a_successor_with_the_same_proof_is_accepted(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    for claim in entry.claims:
        assert isinstance(claim, ReviewedClaim)
        _succeed(live, entry, runs, claim, replace(claim, id=f"{claim.id}_again"))


def test_a_successor_that_proves_less_is_refused(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    instruction, arguments = _claim(entry, "refusal.instruction_admitted"), _claim(entry, "refusal.answered")
    # The other assertion of the same kind reads the same runs and never asks whether the instruction works.
    weaker = replace(arguments, id="refusal.other", cases=instruction.cases)
    with pytest.raises(
        ValueError, match=r"takes the place of .*/refusal\.instruction_admitted and proves less: refusal\.other: 7 obligations"
    ):
        _succeed(live, entry, runs, instruction, weaker)
    # Several claims may share the place of one. Together they have to meet all of it.
    _succeed(live, entry, runs, instruction, weaker, replace(instruction, id="refusal.kept"))
    none = _claim(entry, "arguments.empty_object")
    halves = [replace(none, id=f"arguments.{case.id}", cases=(case,)) for case in none.cases]
    _succeed(live, entry, runs, none, *halves)
    for left_out in ("read", "extra"):
        rest = [claim for claim in halves if claim.id != f"arguments.{left_out}"]
        with pytest.raises(ValueError, match="and proves less"):
            _succeed(live, entry, runs, none, *rest)


def _taken_back(claim: ReviewedClaim, because: str | None = "A run changed a file.") -> ReviewedClaim:
    return replace(claim, id=f"{claim.id}_open", basis=FindingBasis("What is right?", because))


def test_a_claim_that_proves_false_goes_back_to_an_open_question(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    for claim in entry.claims:
        assert isinstance(claim, ReviewedClaim)
        question = _taken_back(claim)
        _succeed(live, entry, runs, claim, question)
        verdict, _ = _judge(live, replace(entry, claims=tuple(question if item is claim else item for item in entry.claims)), runs)
        assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
        assert verdict.outstanding == (ClaimRef(_TOOL, question.id),)
        with pytest.raises(ValueError, match="does not say why it takes the place of a claim"):
            _succeed(live, entry, runs, claim, _taken_back(claim, None))


def test_an_open_question_keeps_the_debt_of_the_claim_that_it_replaced(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    call, instruction = _claim(entry, "evidence.tool_record"), _claim(entry, "refusal.instruction_admitted")
    # Fewer runs, no run at all, or an assertion that adds less would lose obligations on the way.
    for old, less in (
        (call, replace(_taken_back(call), cases=tuple(case for case in call.cases if case.id == "read"))),
        (call, replace(_taken_back(call), cases=())),
        (instruction, replace(_taken_back(instruction), assertion_id="argument_refusal")),
    ):
        with pytest.raises(ValueError, match="and proves less"):
            _succeed(live, entry, runs, old, less)
    # Whatever takes the place of the question is measured as if it took the place of the claim.
    question = _taken_back(instruction)
    weaker = replace(instruction, id="refusal.other", assertion_id="argument_refusal")
    with pytest.raises(ValueError, match=r"takes the place of .*/refusal\.instruction_admitted_open and proves less: refusal\.other"):
        _succeed(live, entry, runs, question, weaker)
    _succeed(live, entry, runs, question, replace(instruction, id="refusal.repaired"))
    # A second question neither drops the reason nor the debt.
    _succeed(live, entry, runs, question, replace(question, id="refusal.asked_again"))
    with pytest.raises(ValueError, match="does not say why"):
        _succeed(live, entry, runs, question, replace(question, id="refusal.asked_again", basis=FindingBasis("What is right?")))
    with pytest.raises(ValueError, match="and proves less"):
        _succeed(live, entry, runs, question, replace(question, id="refusal.asked_again", cases=()))
    # A claim beside the question may take a part of the debt. Without the question the rest is missed.
    read = replace(call, id="evidence.read", cases=tuple(case for case in call.cases if case.id == "read"))
    _succeed(live, entry, runs, call, read, _taken_back(call))
    with pytest.raises(ValueError, match="and proves less"):
        _succeed(live, entry, runs, _taken_back(call), read)


def test_a_run_that_contradicts_the_claim_does_not_lighten_the_debt(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    """That is the usual reason to take a claim back: the tool does something else, and new recordings show it."""
    call, record = _claim(entry, "evidence.tool_record"), sample_record(live, entry)
    changed = runs
    for run in runs:
        if run.ref.case_id == "read" and run.steps[0].receipt("settled") is not None:
            changed = altered(changed, "read", run.ref.variant_id, _another_version)
    with pytest.raises(ValueError, match=r"contradicts evidence\.tool_record"):
        _judge(live, entry, changed)
    question = _taken_back(call)
    check_succession(live, record, call, runs, (question,), changed)
    # The tool is repaired and recorded again. The debt still comes from the runs that contradicted the claim.
    refused_only = replace(call, id="evidence.refused", cases=tuple(case for case in call.cases if case.id != "read"))
    with pytest.raises(ValueError, match="and proves less"):
        check_succession(live, record, question, changed, (refused_only,), runs)
    check_succession(live, record, question, changed, (replace(call, id="evidence.repaired"),), runs)


def test_a_question_replacing_a_question_must_say_why(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    old = replace(_taken_back(_claim(entry, "effects.whole_store"), None), cases=())
    new = replace(old, id="effects.asked_again")
    with pytest.raises(ValueError, match=r"does not say why.*effects\.asked_again"):
        _succeed(live, entry, runs, old, new)
    _succeed(live, entry, runs, old, _taken_back(old))


def test_a_question_of_the_first_review_owes_nothing_to_its_successor(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    none = _claim(entry, "effects.whole_store")
    _succeed(live, entry, runs, replace(none, id="effects.open", basis=FindingBasis("What does it change?"), cases=()), none)


def test_an_open_question_with_runs_names_a_rule_that_exists(live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    question = replace(_taken_back(_claim(entry, "effects.whole_store")), assertion_id="nobody_wrote_it")
    with pytest.raises(ValueError, match="names an unknown assertion"):
        _judge(live, replace(entry, claims=tuple(question if claim.id == "effects.whole_store" else claim for claim in entry.claims)), runs)


def test_what_the_base_owed_and_did_not_show_is_owed_by_the_successor(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    omitted = _claim(entry, "reach.omitted")
    one_wire = tuple(run for run in runs if (run.ref.case_id, run.ref.variant_id) != ("omitted", "planner.openai_strict"))
    with pytest.raises(ValueError, match="and proves less"):
        check_succession(live, sample_record(live, entry), omitted, one_wire, (omitted,), one_wire)


def test_a_base_run_that_the_rule_of_today_refuses_still_names_the_obligation(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...]
) -> None:
    record = sample_record(live, entry)
    refused = altered(runs, "read", "web.none", _another_version)
    evidence = _claim(entry, "evidence.tool_record")
    (read,) = (case for case in evidence.cases if case.id == "read")
    old = replace(evidence, cases=(read,))
    # The refusals show the other half of what a record owes.
    check_succession(live, record, old, refused, (evidence,), runs)
    beside = replace(read, runs=tuple(run for run in read.runs if run.variant_id != "web.none"))
    with pytest.raises(ValueError, match=r"and proves less: evidence\.tool_record: 1 obligations, \['web/audit/"):
        check_succession(live, record, old, refused, (replace(evidence, cases=(beside,)),), runs)


def test_a_replaced_claim_speaks_through_the_base_or_through_the_same_runs_of_today(entry: EntryDocument, runs: tuple[Run, ...]) -> None:
    """The base may have recorded the calls in another form. That form is not read, and no run may get lost by it."""
    whole = _claim(entry, "effects.whole_store")
    old = replace(whole, cases=tuple(case for case in whole.cases if case.id in ("read", "extra")))
    recorded = {case.id: (_REPO / WITNESS_ROOT / _TOOL.value / f"{case.id}.json").read_bytes() for case in old.cases}
    # Today's runs are no part of it as long as the base can speak for itself.
    base = runs_of_replaced_claim(_TOOL, old, recorded, ())
    assert {run.ref.case_id for run in base} == {"read", "extra"} and set(map(repr, base)) <= set(map(repr, runs))
    older = json.loads(recorded["extra"])
    older["variants"] = unfold(older)
    del older["variants"][-1]["steps"][-1]["resources"]["held"]
    older["variants"], older["blocks"] = fold(older["variants"])
    named = {(case.id, run.variant_id) for case in old.cases for run in case.runs}
    # Another part of a call, or a file of the time before it had a table.
    for written in (older, {"schema_version": 1, "variants": []}):
        recorded["extra"] = json.dumps(written).encode()
        today = runs_of_replaced_claim(_TOOL, old, recorded, runs)
        assert {(run.ref.case_id, run.ref.variant_id) for run in today} == named and len(today) == len(named)
    lost = tuple(run for run in runs if (run.ref.case_id, run.ref.variant_id) != ("extra", "mcp"))
    with pytest.raises(ValueError, match="no approved run: get_expression_grammar/extra/mcp"):
        runs_of_replaced_claim(_TOOL, old, recorded, lost)
    sends = altered(runs, "extra", "mcp", lambda step: step.update(received={"another": 1}))
    with pytest.raises(ValueError, match="approved run differs from its case: get_expression_grammar/extra/mcp"):
        runs_of_replaced_claim(_TOOL, old, recorded, sends)


def test_the_assertion_of_a_replaced_claim_stays_until_the_replacement_is_the_base(
    live: RegistrarSnapshot, entry: EntryDocument, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    claim = _claim(entry, "reach.omitted")
    monkeypatch.setattr(binder, "RULES", {name: rule for name, rule in binder.RULES.items() if name != claim.assertion_id})
    with pytest.raises(ValueError, match=r"the assertion of a replaced claim is gone: .*/reach\.omitted: refused_when_omitted"):
        _succeed(live, entry, runs, claim, claim)
