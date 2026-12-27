"""What a claim earns from its runs, and what takes it away again. The runs here are live Python calls."""

from __future__ import annotations

import ast
import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, eligibility_for
from elspeth.web.composer.tool_dictionary.floor import DECIDED_KEYS, Presence, compile_floor
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import (
    ClaimRef,
    FloorAssessment,
    ProofCell,
    RequirementKind,
    Scenario,
    evaluate_inventory,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    WITNESS_ROOT,
    Admitted,
    ClaimOwner,
    ClaimSelector,
    EntryDocument,
    FindingBasis,
    ImplementationBasis,
    Refused,
    ReviewedClaim,
    StatedCall,
    StatedRun,
    parse_shared,
)
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS
from tests.unit.web.composer.tool_dictionary import binder, carried_envelope, facts
from tests.unit.web.composer.tool_dictionary.binder import DESELECTED, RULES, check_claim_owner, check_claim_owners, check_named_tests
from tests.unit.web.composer.tool_dictionary.claim_rules import COMPARED, FAILED, Facet, Ground
from tests.unit.web.composer.tool_dictionary.claim_samples import (
    altered,
    assess_sample,
    had_none,
    sample_claim,
    sample_entry,
    sample_record,
    stores,
)
from tests.unit.web.composer.tool_dictionary.evidence import Run, decode_runs
from tests.unit.web.composer.tool_dictionary.mcp_cases import run_mcp_frame
from tests.unit.web.composer.tool_dictionary.observations import REVISION, case_bytes
from tests.unit.web.composer.tool_dictionary.planner_cases import run_planner_case
from tests.unit.web.composer.tool_dictionary.reference_cases import direct_observations, run_direct_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.web_cases import run_web_case

_REPO = Path(__file__).parents[5]

_TOOL = ToolId("get_expression_grammar")
_CLAIMS = {
    "constraint": ("read", "extra", "array"),
    "admitted_unchanged": ("read",),
    "argument_refusal": ("extra",),
    "reads_only": ("read", "extra"),
    "recorded": ("read", "extra"),
    "repeated_read": ("repeat",),
    "carried_unchanged": ("read",),
    "reference_returned": ("read",),
    "read_decides_nothing": ("read",),
    "read_fills_no_change_keys": ("read",),
    "reference_is_taught": ("read",),
}


def _entry(runs: tuple[Run, ...], claims: dict[str, tuple[str, ...]] | None = None) -> EntryDocument:
    return sample_entry(_TOOL, runs, _CLAIMS if claims is None else claims)


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.fixture(scope="module")
def runs(live: RegistrarSnapshot) -> tuple[Run, ...]:
    found: list[Run] = []
    for case in ("read", "extra", "array", "repeat"):
        rounds = tuple(run_direct_case(live, _TOOL, case, again=again) for again in ((False, True) if case == "repeat" else (False,)))
        found.extend(decode_runs(case_bytes(_TOOL, case, REVISION, direct_observations(rounds)), _TOOL, case))
    return tuple(found)


def _assess(live: RegistrarSnapshot, runs: tuple[Run, ...], entry: EntryDocument | None = None) -> FloorAssessment:
    return assess_sample(live, runs, _entry(runs) if entry is None else entry)


def _owed(result: FloorAssessment) -> set[ProofCell]:
    direct = {cell for cell in result.missing if cell.surface.member.path is EntryPath.DIRECT}
    # The direct samples make no claim about failed calls.
    failures = {cell for cell in direct if cell.subject == (FAILED,)}
    assert len(failures) == 4
    return direct - failures


def test_live_direct_runs_meet_every_direct_obligation_and_no_other(live: RegistrarSnapshot, runs: tuple[Run, ...]) -> None:
    result = _assess(live, runs)
    assert not _owed(result) and not result.divergent
    assert not result.complete
    # The other paths have no run here, and nothing is assumed about them.
    others = {EntryPath.DISCOVERY, EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP, EntryPath.APPROVAL_REPLAY}
    assert {cell.surface.member.path for cell in result.missing} == others | {EntryPath.DIRECT}


@pytest.mark.parametrize("name", _CLAIMS)
def test_a_removed_claim_takes_its_obligations_away(live: RegistrarSnapshot, runs: tuple[Run, ...], name: str) -> None:
    kept = {other: cases for other, cases in _CLAIMS.items() if other != name}
    owed = _owed(_assess(live, runs, _entry(runs, kept)))
    assert owed and {cell.kind for cell in owed} == {RULES[name].kind}


@pytest.mark.parametrize("kept", [("read",), ("extra", "array"), ("read", "extra")])
def test_a_constraint_needs_its_own_refused_call_and_an_admitted_one(
    live: RegistrarSnapshot, runs: tuple[Run, ...], kept: tuple[str, ...]
) -> None:
    owed = _owed(_assess(live, runs, _entry(runs, {**_CLAIMS, "constraint": kept})))
    assert {cell.scenario for cell in owed} == {Scenario.CONSTRAINT}
    expected = {"type"} if "read" in kept and "extra" in kept else {"type", "additionalProperties"}
    assert {cell.subject[-1] for cell in owed} == expected


def _reloaded(step: dict[str, Any], **changes: Any) -> None:
    settled = step["evidence"]["settled"]
    settled["reloaded_json"] = json.dumps({**json.loads(settled["reloaded_json"]), **changes})
    # The receipt and the answer repeat two of its values.
    if "status" in changes:
        settled["status"] = changes["status"]
    if "wire_conformant" in changes:
        step["wire"]["wire_conformant"] = changes["wire_conformant"]


# A part that a path never has, or one that is gone, is found before any claim is asked.
_FAULT = r"(contradicts [a-z_.]+|is not complete)"
_ALTERATIONS: dict[str, tuple[str, str, Callable[[dict[str, Any]], None]]] = {
    "reference-shortened": ("read", "direct.default", lambda s: s["actual"]["members"]["data"].update(grammar="Use Python.")),
    "second-data-key": ("read", "direct.default", lambda s: s["actual"]["members"]["data"].update(more=1)),
    "data-dropped": ("read", "direct.default", lambda s: s["actual"]["members"].pop("data")),
    "schemas-sent": ("read", "direct.default", lambda s: s["actual"]["members"].update(plugin_schemas={"a": {"b": 1}})),
    "hint-sent": ("read", "direct.default", lambda s: s["actual"]["members"].update(post_call_hints=[{"text": "x"}])),
    "step-touched": ("read", "direct.default", lambda s: s["actual"]["members"].update(affected_nodes=["a"])),
    "another-validation": ("read", "direct.default", lambda s: s["actual"]["members"]["validation"].update(is_valid=False)),
    "draft-changed": ("read", "direct.default", lambda s: s["after"].update(version=99)),
    "draft-changed-by-a-refusal": ("extra", "direct.default", lambda s: s["after"].update(version=99)),
    "review-written": ("read", "direct.default", lambda s: s["resources"].update(changed=[["interpretation_events", 0, 1]])),
    "argument-added": ("read", "direct.default", lambda s: s["admitted"].update(extra=True)),
    "refused-value-admitted": ("extra", "direct.default", lambda s: s.update(admitted={"extra": True})),
    "refusal-without-a-reason": ("extra", "direct.default", lambda s: s["actual"].update(safe_message=" ")),
    "refusal-with-another-code": ("extra", "direct.schema-returning", lambda s: s["actual"]["members"]["data"].update(error_code="x")),
    "record-of-another-call": ("read", "direct.audited", lambda s: _reloaded(s, tool_call_id="other")),
    "record-of-another-draft": ("read", "direct.audited", lambda s: _reloaded(s, version_before=99)),
    "record-hides-a-refusal": ("extra", "direct.audited", lambda s: _reloaded(s, status="success")),
    "read-from-a-cache": ("repeat", "direct.audited", lambda s: _reloaded(s, cache_hit=True)),
}


@pytest.mark.parametrize("name", _ALTERATIONS)
def test_an_approved_run_that_contradicts_a_claim_is_an_error(live: RegistrarSnapshot, runs: tuple[Run, ...], name: str) -> None:
    case, variant, change = _ALTERATIONS[name]
    with pytest.raises(ValueError, match=rf"{_FAULT}: get_expression_grammar/{case}/{variant}: "):
        _assess(live, altered(runs, case, variant, change))


def test_a_tool_with_a_stored_call_needs_the_shared_claim_that_says_why(live: RegistrarSnapshot) -> None:
    shared = parse_shared(_REPO / "config/cicd/composer-tool-contracts/shared.yaml")
    unsaid = replace(shared, claims=tuple(c for c in shared.claims if c.applies is not ClaimSelector.ACCEPTED_PROPOSAL))
    assert len(unsaid.claims) == len(shared.claims) - 1
    entry = EntryDocument(ToolId("set_metadata"), ())
    result = binder.assess_tool(live, sample_record(live, entry), entry, shared, ())
    # What does not apply is listed apart. It is neither owed there nor proven.
    assert result.unsent and not result.complete
    for item in result.unsent:
        assert item.duty not in result.missing and item.retained in result.missing
        assert item.retained.surface.member.path in {EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP}
        assert replace(item.duty, surface=item.retained.surface, capability=item.retained.capability) == item.retained
    for scenario in (Scenario.STORED_CALL, Scenario.STORED_REFUSAL, Scenario.STORED_DAMAGE):
        assert {c.surface for c in result.missing if c.scenario is scenario} == {item.duty.surface for item in result.unsent}
    with pytest.raises(ValueError, match="no shared claim says why a stored call owes less: set_metadata"):
        binder.assess_tool(live, sample_record(live, entry), entry, unsaid, ())


def test_a_stored_call_still_has_to_match_the_claimed_schema(live: RegistrarSnapshot) -> None:
    record = sample_record(live, EntryDocument(ToolId("set_metadata"), ()))
    tool = binder._live_tool(live, record)
    claim = replace(sample_claim(record.tool, "constraint", (), ()), constraints=binder.live_constraints(live, record))
    binder._check_constraints(tool, claim, RULES["constraint"])
    lost = next(cell for cell in tool.unsent if cell.scenario is Scenario.CONSTRAINT)
    changed = replace(tool, exemptions=tuple(item for item in tool.exemptions if item.duty != lost))
    with pytest.raises(ValueError, match=r"constraints differ from the claim: set_metadata/arguments\.constraint: approval-replay: lost"):
        binder._check_constraints(changed, claim, RULES["constraint"])


def test_an_answer_with_a_place_that_no_fact_names_is_an_error(live: RegistrarSnapshot, runs: tuple[Run, ...]) -> None:
    """Such a place has no obligation, so that no claim would miss it. A path without a claim is looked at as well."""
    changed = altered(runs, "read", "direct.default", lambda step: step["actual"]["members"]["data"].update(more=1))
    said = "the answer has what no fact names: get_expression_grammar/read/direct.default: call 1: ['data/more']"
    shared = parse_shared(_REPO / "config/cicd/composer-tool-contracts/shared.yaml")
    for entry in (_entry(runs, {}), _entry(runs, {"reference_returned": ("read",)})):
        record = sample_record(live, entry)
        binder.assess_tool(live, record, entry, shared, runs)
        with pytest.raises(ValueError, match=f"^{re.escape(said)}$"):
            binder.assess_tool(live, record, entry, shared, changed)


@pytest.mark.parametrize(
    ("value", "lost"),
    [
        ({"rows": [{"id": 1}, {"id": 2}], "by_name": {"a": {"id": 1}}, "free": {"any": [1]}}, set()),
        ({"rows": [{"id": 1}, {"id": 2, "more": 3}]}, {("data", "rows", "*", "more")}),
        ({"by_name": {"a": {"id": 1}, "b": {"more": 3}}}, {("data", "by_name", "*", "more")}),
        ({"rows": [], "by_name": None, "more": None}, {("data", "more")}),
    ],
    ids=["all-named", "in-a-list", "in-a-keyed-map", "beside-empty-ones"],
)
def test_a_place_is_found_in_lists_and_keyed_maps(value: dict[str, Any], lost: set[tuple[str, ...]]) -> None:
    paths = ((), ("rows",), ("rows", "*", "id"), ("by_name",), ("by_name", "*", "id"), ("free",))
    assert binder._unnamed(value, frozenset(("data", *path) for path in paths), ("data",)) == lost


def test_a_tool_that_loses_its_cache_contradicts_the_claim_that_names_the_cache(
    live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved = (_REPO / WITNESS_ROOT / _TOOL.value / "repeat.json").read_bytes()
    repeats = tuple(run for run in decode_runs(approved, _TOOL, "repeat") if run.ref.variant_id.startswith("web."))
    entry = _entry(repeats, {"repeated_read": ("repeat",)})
    _assess(live, repeats, entry)
    for variant in ("web.none", "web.openai_strict"):
        repeats = altered(repeats, "repeat", variant, lambda step: _reloaded(step, cache_hit=False), call=1)
    # The declaration and the runs agree with each other here. Only the claim still names the cache.
    monkeypatch.setattr(facts, "is_cacheable_discovery_tool", lambda name: False)
    with pytest.raises(ValueError, match=r"contradicts .*the claim promises \('cache', 'no-credit'\)"):
        _assess(live, repeats, entry)


@pytest.mark.parametrize("fault", ["credited-again", "never-credited", "credit-not-declared"])
def test_a_credit_that_the_claim_does_not_promise_contradicts_it(
    live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    approved = (_REPO / WITNESS_ROOT / _TOOL.value / "repeat.json").read_bytes()
    repeats = tuple(run for run in decode_runs(approved, _TOOL, "repeat") if run.ref.variant_id == "planner.none")
    entry = _entry(repeats, {"repeated_read": ("repeat",)})
    _assess(live, repeats, entry)
    asked = ["expression.grammar"]
    if fault == "credited-again":
        repeats = altered(repeats, "repeat", "planner.none", lambda step: step["resources"].update(information=[asked, asked]), call=1)
    elif fault == "never-credited":
        repeats = altered(repeats, "repeat", "planner.none", lambda step: step["resources"].update(information=[asked, []]))
    else:
        for call in (0, 1):
            repeats = altered(repeats, "repeat", "planner.none", lambda step: step["resources"].update(information="absent"), call=call)
        monkeypatch.setattr(facts, "_tool_information_keys", lambda *args, **kwargs: ())
    with pytest.raises(ValueError, match=rf"{_FAULT}: get_expression_grammar/repeat/planner\.none"):
        _assess(live, repeats, entry)


def test_a_read_in_the_usual_state_that_brings_new_information_contradicts_the_attempt_claim(live: RegistrarSnapshot) -> None:
    approved = (_REPO / WITNESS_ROOT / _TOOL.value / "read.json").read_bytes()
    reads = tuple(run for run in decode_runs(approved, _TOOL, "read") if run.ref.variant_id.startswith("planner."))
    entry = _entry(reads, {"attempt_recorded": ("read",)})
    _assess(live, reads, entry)
    credited = altered(reads, "read", "planner.none", lambda step: step["resources"].update(information=[["expression.grammar"]] * 2))
    with pytest.raises(ValueError, match=r"contradicts [a-z_.]+: get_expression_grammar/read/planner\.none"):
        _assess(live, credited, entry)


@pytest.mark.parametrize("key", ["success", "version", "data", "affected_nodes"])
def test_a_wire_answer_that_differs_from_its_record_contradicts_the_envelope_claim(live: RegistrarSnapshot, key: str) -> None:
    approved = (_REPO / WITNESS_ROOT / _TOOL.value / "read.json").read_bytes()
    reads = tuple(run for run in decode_runs(approved, _TOOL, "read") if run.has_wire)
    entry = _entry(reads, {"carried_unchanged": ("read",)})
    _assess(live, reads, entry)

    def other(step: dict[str, Any]) -> None:
        (block,) = (block for block in step["wire"]["blocks"] if block["call_id"] == step["call_id"] and block["role"] in ("tool", "text"))
        body = json.loads(block["text"])
        block["text"] = json.dumps({**body, key: {"success": 1, "version": 9, "data": {}, "affected_nodes": ["a"]}[key]})

    for run in reads:
        with pytest.raises(ValueError, match=rf"contradicts [a-z_.]+: get_expression_grammar/read/{run.ref.variant_id}: .*{key}"):
            _assess(live, altered(reads, "read", run.ref.variant_id, other), entry)


def test_leaving_a_contradicting_run_out_of_the_claim_does_not_hide_it(live: RegistrarSnapshot, runs: tuple[Run, ...]) -> None:
    case, variant, change = _ALTERATIONS["hint-sent"]
    changed = altered(runs, case, variant, change)
    named = tuple(run for run in changed if run.ref.variant_id != variant)
    with pytest.raises(ValueError, match=r"get_expression_grammar/read/direct\.default: result/post_call_hints"):
        _assess(live, changed, _entry(named))


def test_a_new_response_position_is_owed_until_a_run_shows_it(
    live: RegistrarSnapshot, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    derived = facts._envelope_leaves
    for presence, owed in ((Presence.OPTIONAL, {Scenario.PRESENT}), (Presence.NEVER, set())):
        monkeypatch.setattr(facts, "_envelope_leaves", lambda *a, p=presence, **k: {**derived(*a, **k), ("new_key",): p})
        assert {cell.scenario for cell in _owed(_assess(live, runs))} == owed
    monkeypatch.setattr(facts, "_envelope_leaves", lambda *a, **k: {**derived(*a, **k), ("new_key",): Presence.ALWAYS})
    with pytest.raises(ValueError, match="new_key is missing"):
        _assess(live, runs)


def test_the_value_of_a_key_that_the_tool_decides_needs_the_tool_s_own_claim(
    live: RegistrarSnapshot, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    without = _entry(runs, {name: cases for name, cases in _CLAIMS.items() if name != "read_decides_nothing"})
    owed = _owed(_assess(live, runs, without))
    assert {cell.scenario for cell in owed} == {Scenario.DECIDED}
    assert {cell.subject[-1] for cell in owed} == DECIDED_KEYS
    # The assertions that all tools share know no value of one tool, whatever they answer.
    shared = replace(RULES["carried_unchanged"], check=lambda run, cell, ground: Facet.SHOWN)
    monkeypatch.setattr(binder, "RULES", {**RULES, "carried_unchanged": shared})
    with pytest.raises(ValueError, match="a shared assertion cannot say what one tool decides"):
        _assess(live, runs, without)


def test_the_shared_sample_has_to_fill_every_nested_position(
    live: RegistrarSnapshot, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    derived = facts._nested
    with monkeypatch.context() as patch:
        patch.setattr(facts, "_nested", lambda schema, prefix=(): (*derived(schema, prefix), ("validation", "new_key")))
        with pytest.raises(ValueError, match=r"leaves positions empty.*new_key"):
            _assess(live, runs)
    emptied = carried_envelope.filled_paths("result") - {("validation", "errors", "*", "contract", "producer")}
    monkeypatch.setattr("tests.unit.web.composer.tool_dictionary.claim_rules.filled_paths", lambda projection: emptied)
    with pytest.raises(ValueError, match=r"leaves positions empty.*producer"):
        _assess(live, runs)


def _stating(claim: ReviewedClaim, variant: str, *calls: StatedCall) -> ReviewedClaim:
    return replace(claim, cases=(replace(claim.cases[0], runs=(StatedRun(variant, calls),)),))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda claim: replace(claim, assertion_id="absent"), "unknown assertion"),
        (lambda claim: replace(claim, kind=RequirementKind.TEACHING), "speak of different things"),
        (lambda claim: replace(claim, cases=()), "has no cases"),
        (lambda claim: replace(claim, cases=(replace(claim.cases[0], recipe="by_hand"),)), "unknown recipe"),
        (lambda claim: _stating(claim, "direct.default", StatedCall('{"a":1}', Admitted())), r"call 1 sends \{\}"),
        (lambda claim: _stating(claim, "direct.default", StatedCall("{}", Refused("schema_validation"))), "call 1 is admitted"),
        (lambda claim: _stating(claim, "direct.default", *[StatedCall("{}", Admitted())] * 2), "1 calls, stated 2"),
        (lambda claim: _stating(claim, "direct.other", StatedCall("{}", Admitted())), "no approved run"),
    ],
    ids=["assertion", "kind", "no-case", "recipe", "input", "outcome", "calls", "run"],
)
def test_a_claim_that_does_not_fit_its_runs_is_refused(
    live: RegistrarSnapshot, runs: tuple[Run, ...], change: Callable[[ReviewedClaim], ReviewedClaim], message: str
) -> None:
    entry = _entry(runs, {"reads_only": ("read",)})
    with pytest.raises(ValueError, match=message):
        _assess(live, runs, replace(entry, claims=tuple(change(claim) for claim in entry.claims if isinstance(claim, ReviewedClaim))))


@pytest.mark.asyncio
async def test_a_wire_constraint_needs_a_record_that_notes_the_breach(live: RegistrarSnapshot, tmp_path: Path) -> None:
    found: list[Run] = []
    for case in ("read", "marked-extra"):
        observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path / case, _TOOL, case))
        found.extend(decode_runs(case_bytes(_TOOL, case, REVISION, observed), _TOOL, case))
    planner = tuple(found)
    strict = {run.surface for run in planner if run.strict}

    def owed(cases: tuple[str, ...]) -> set[str]:
        missing = _assess(live, planner, _entry(planner, {"constraint": cases})).missing
        return {
            cell.subject[-1]
            for cell in missing
            if cell.scenario is Scenario.CONSTRAINT and cell.subject[0] == "wire" and cell.surface in strict
        }

    every = owed(("read",))
    assert "additionalProperties" in every and owed(("read", "marked-extra")) == every - {"additionalProperties"}
    for case, says in (("read", False), ("marked-extra", True)):
        changed = altered(planner, case, "planner.openai_strict", lambda step, says=says: _reloaded(step, wire_conformant=says))
        with pytest.raises(ValueError, match=f"the record says {says} of a call that breaks"):
            _assess(live, changed, _entry(planner, {"constraint": ("read",)}))


def _proven_beside_a_question(live: RegistrarSnapshot, runs: tuple[Run, ...], entry: EntryDocument) -> bool:
    """Obligations that no claim explains count against every claim. An open question takes them, so that only it stays owed."""
    (claim,) = entry.claims
    assert isinstance(claim, ReviewedClaim)
    question = replace(claim, id="evidence.open", basis=FindingBasis("What else is recorded?"))
    return _assess(live, runs, replace(entry, claims=(claim, question))).outstanding == (ClaimRef(_TOOL, question.id),)


@pytest.mark.asyncio
async def test_the_attempt_record_names_what_a_readable_call_asked_for(live: RegistrarSnapshot, tmp_path: Path) -> None:
    cases = ("read", "extra", "array", "repeat")
    found: list[Run] = []
    for case in cases:
        observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path / case, _TOOL, case))
        found.extend(decode_runs(case_bytes(_TOOL, case, REVISION, observed), _TOOL, case))
    planner = tuple(found)
    entry = _entry(planner, {"attempt_recorded": cases})
    (claim,) = entry.claims
    assert _proven_beside_a_question(live, planner, entry)
    asked = ["expression.grammar"]
    # Refused by the tool's schema, by the wire form, unread, and answered.
    for case, variant, told in (
        ("extra", "planner.none", [[], []]),
        ("extra", "planner.openai_strict", [asked, []]),
        ("array", "planner.none", [asked, []]),
        ("read", "planner.none", [[], []]),
        ("extra", "planner.none", [asked, asked]),
    ):
        changed = altered(planner, case, variant, lambda step, told=told: step["resources"].update(information=told))
        with pytest.raises(ValueError, match=f"contradicts {claim.id}: get_expression_grammar/{case}/{variant}"):
            _assess(live, changed, entry)


@pytest.mark.asyncio
async def test_the_attempt_record_says_that_a_call_could_not_be_read(live: RegistrarSnapshot, tmp_path: Path) -> None:
    found: list[Run] = []
    for case in ("read", "extra", "array", "omitted"):
        observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path / case, _TOOL, case))
        found.extend(decode_runs(case_bytes(_TOOL, case, REVISION, observed), _TOOL, case))

    def ended(runs: tuple[Run, ...], case: str, variant: str, *says: str) -> tuple[Run, ...]:
        return tuple(
            replace(run, steps=tuple(replace(step, resources={**step.resources, "attempt": list(says)}) for step in run.steps))
            if (run.ref.case_id, run.ref.variant_id) == (case, variant)
            else run
            for run in runs
        )

    # The record as it has to be, whatever the planner writes today.
    planner = ended(tuple(found), "extra", "planner.openai_strict", "discovery_executed", "invalid_wire_envelope")
    for variant in ("planner.none", "planner.openai_strict"):
        planner = ended(planner, "omitted", variant, "discovery_executed", "tool_not_offered")
    entry = _entry(planner, {"attempt_says_unread": ("extra", "array")})
    (claim,) = entry.claims
    assert _proven_beside_a_question(live, planner, entry)
    # The plain wire breaks nothing there, so that a claim without the reply that is no call stays owed.
    assert not _proven_beside_a_question(live, planner, _entry(planner, {"attempt_says_unread": ("read",)}))
    for case, variant, says in (
        ("extra", "planner.openai_strict", ("discovery_executed",)),
        ("extra", "planner.none", ("discovery_executed", "invalid_wire_envelope")),
        ("read", "planner.openai_strict", ("discovery_executed", "invalid_wire_envelope")),
        ("array", "planner.none", ("discovery_executed",)),
        ("read", "planner.none", ("malformed_response", "malformed_response")),
    ):
        with pytest.raises(ValueError, match=f"contradicts {claim.id}: get_expression_grammar/{case}/{variant}"):
            _assess(live, ended(planner, case, variant, *says), entry)
    left_out = _entry(planner, {"refused_when_omitted": ("omitted",)})
    assert _proven_beside_a_question(live, planner, left_out)
    with pytest.raises(ValueError, match=r"get_expression_grammar/omitted/planner\.none"):
        _assess(live, ended(planner, "omitted", "planner.none", "discovery_executed"), left_out)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["planner", "web"])
async def test_a_path_with_a_session_store_has_to_count_what_it_holds(live: RegistrarSnapshot, tmp_path: Path, path: str) -> None:
    made = await (run_planner_case(live, tmp_path, _TOOL, "read") if path == "planner" else run_web_case(live, _TOOL, "read"))
    planner = decode_runs(case_bytes(_TOOL, "read", REVISION, tuple(run.observation() for run in made)), _TOOL, "read")
    entry = _entry(planner, {"reads_only": ("read",)})
    _assess(live, planner, entry)
    for name in ("held", "changed"):
        for value in (None, "not-measured", "absent"):
            unsaid = altered(planner, "read", f"{path}.none", lambda step, name=name, value=value: step["resources"].update({name: value}))
            with pytest.raises(ValueError, match=rf"is not complete: .*{name}"):
                _assess(live, unsaid, entry)
    for name in sorted(COMPARED):
        for change in (stores(name, 1, 2), stores(name, 1, 1), had_none(name)):
            with pytest.raises(ValueError, match=rf"contradicts effects\.reads_only: .*{name}"):
                _assess(live, altered(planner, "read", f"{path}.none", change), entry)


@pytest.mark.asyncio
async def test_a_planner_reply_that_starts_to_answer_makes_the_shared_exception_stale(live: RegistrarSnapshot, tmp_path: Path) -> None:
    observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path, _TOOL, "array"))
    discarded = decode_runs(case_bytes(_TOOL, "array", REVISION, observed), _TOOL, "array")
    entry = _entry(discarded, {"constraint": ("array",)})
    result = _assess(live, discarded, entry)
    assert result.shared_framing and not result.divergent

    def answer(step: dict[str, Any]) -> None:
        block = {"role": "tool", "call_id": step["call_id"], "text": '{"error": "Send one object."}'}
        step["wire"] = {"availability": "present", "blocks": [block], "sdk_is_error": None, "strict_stamp": None, "wire_conformant": None}

    with pytest.raises(ValueError, match="stale divergence witness"):
        _assess(live, altered(discarded, "array", "planner.none", answer), entry)
    other = altered(discarded, "array", "planner.none", lambda step: step["actual"].update(code="other"))
    with pytest.raises(ValueError, match="unexplained change"):
        _assess(live, other, _entry(other, {"constraint": ("array",)}))


@pytest.mark.asyncio
async def test_the_protocol_refuses_arguments_that_are_no_object_before_any_tool_call(live: RegistrarSnapshot, tmp_path: Path) -> None:
    observed = (await run_mcp_frame(live, tmp_path, _TOOL, "array", "[]"),)
    refused = decode_runs(case_bytes(_TOOL, "array", REVISION, observed), _TOOL, "array")
    entry = _entry(refused, {"refused_by_the_protocol": ("array",)})
    result = _assess(live, refused, entry)
    (claim,) = entry.claims
    assert ClaimRef(_TOOL, claim.id) not in result.outstanding
    receipt = {"availability": "present", "reloaded_json": "{}"}
    changes: tuple[tuple[Callable[[dict[str, Any]], None], str], ...] = (
        (lambda step: step["actual"].update(code="-32603"), f"contradicts {claim.id}"),
        (lambda step: step["after"].update(version=99), f"contradicts {claim.id}"),
        (lambda step: step["evidence"].update(settled=receipt), f"contradicts {claim.id}"),
    )
    for change, fault in changes:
        with pytest.raises(ValueError, match=fault):
            _assess(live, altered(refused, "array", "mcp", change), entry)


def test_only_the_floor_builds_an_assessment() -> None:
    root = Path(__file__).parents[5]
    builders = [
        path.relative_to(root).as_posix()
        for folder in ("src/elspeth/web/composer/tool_dictionary", "scripts/cicd")
        for path in sorted((root / folder).glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == FloorAssessment.__name__
    ]
    assert builders == ["src/elspeth/web/composer/tool_dictionary/floor.py"]


def test_an_open_question_proves_nothing_and_stays_owed(live: RegistrarSnapshot, runs: tuple[Run, ...]) -> None:
    entry = _entry(runs)
    settled = sample_claim(_TOOL, "reads_only", ("read", "extra"), runs)
    question = replace(settled, id="effects.open", basis=FindingBasis("Which path is right?"))
    alone = replace(entry, claims=tuple(question if claim.id == settled.id else claim for claim in entry.claims))
    assert {cell.kind for cell in _owed(_assess(live, runs, alone))} == {RequirementKind.EFFECTS}
    # Another claim meets the same obligations. The question is still open, so that the tool is not verified.
    beside = replace(entry, claims=(*entry.claims, question))
    result = _assess(live, runs, beside)
    assert not _owed(result)
    assert ClaimRef(_TOOL, "effects.open") in evaluate_inventory(sample_record(live, beside), result).outstanding


def test_a_quoted_text_has_to_be_offered_on_every_path(live: RegistrarSnapshot, runs: tuple[Run, ...]) -> None:
    entry = _entry(runs, {"reads_only": ("read",)})
    (claim,) = entry.claims
    assert isinstance(claim, ReviewedClaim)
    (offered,) = (tool.description for tool in _REGISTERED_TOOLS if tool.name == _TOOL.value)
    for text, refused in ((offered, False), (offered + " It also saves it.", True)):
        quoted = replace(entry, claims=(replace(claim, basis=ImplementationBasis(text)),))
        if refused:
            with pytest.raises(ValueError, match="quotes a text that is not offered"):
                _assess(live, runs, quoted)
        else:
            _assess(live, runs, quoted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "fault"),
    [
        ({"success": False, "error_code": "wire_not_object", "error": "Send one object."}, None),
        ({"error": "Send one object."}, "does not say that the call failed"),
        ({"success": False, "error": "Send one object."}, "names no stable code"),
        ({"success": False, "error_code": "schema_validation", "error": "Send one object."}, "names no stable code"),
    ],
    ids=["complete", "bare", "no-code", "other-code"],
)
async def test_the_web_owes_an_unread_call_the_same_refusal_body(
    live: RegistrarSnapshot, tmp_path: Path, answer: dict[str, Any], fault: str | None
) -> None:
    observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path, _TOOL, "array"))
    discarded = decode_runs(case_bytes(_TOOL, "array", REVISION, observed), _TOOL, "array")

    def answered(step: dict[str, Any]) -> None:
        step["actual"].update(boundary="web", code="wire_not_object")
        block = {"role": "tool", "call_id": step["call_id"], "text": json.dumps(answer)}
        step["wire"] = {"availability": "present", "blocks": [block], "sdk_is_error": None}

    (planner,) = (run for run in altered(discarded, "array", "planner.none", answered) if run.ref.variant_id == "planner.none")
    record = sample_record(live, _entry(discarded, {}))
    fact = next(
        fact
        for fact in facts.surface_facts(live, record)
        if fact.surface.member.path is EntryPath.WEB and fact.surface.member.dialect is planner.surface.member.dialect
    )
    web = replace(planner, surface=fact.surface)
    floor = compile_floor(record, eligibility_for(live, _TOOL.value), facts.surface_facts(live, record))
    cell = next(cell for cell in floor if cell.surface == fact.surface and cell.kind is RequirementKind.REFUSAL)
    check, ground = RULES["argument_refusal"].check, Ground(live, _TOOL.value, fact)
    if fault is None:
        check(web, cell, ground)
    else:
        with pytest.raises(AssertionError, match=fault):
            check(web, cell, ground)


@pytest.mark.parametrize(
    ("module", "qualname", "selector", "fault"),
    [
        ("elspeth.web.composer.tools.generation", "get_expression_grammar", (), None),
        ("elspeth.web.composer.tools.transforms", "_SET_METADATA_DECLARATION", (), None),
        ("elspeth.web.composer.tools._common", "ToolResult", ("to_dict",), None),
        ("elspeth.web.composer.tools.absent", "get_expression_grammar", (), "a module that does not exist"),
        ("elspeth.web.composer.tools.generation", "get_grammar", (), "a name that its module does not define"),
        # The module only imports this class.
        ("elspeth.web.composer.tools.generation", "EmptyToolArgumentsModel", (), "a name that its module does not define"),
        ("elspeth.web.composer.tools._common", "ToolResult", ("to_text",), "a name that its module does not define"),
    ],
)
def test_a_claim_cites_code_that_exists(module: str, qualname: str, selector: tuple[str, ...], fault: str | None) -> None:
    repo, owner = Path(__file__).parents[5], PythonOwnerRef(SymbolRef(module, qualname), selector)
    if fault is None:
        check_claim_owner(repo, "sample/claim", owner)
    else:
        with pytest.raises(ValueError, match=fault):
            check_claim_owner(repo, "sample/claim", owner)


def test_each_of_several_owners_has_to_exist() -> None:
    repo, audit = Path(__file__).parents[5], "elspeth.web.composer.audit"
    ran = ClaimOwner(PythonOwnerRef(SymbolRef(audit, "finish_success")), "The record of a call that ran.")
    refused = ClaimOwner(PythonOwnerRef(SymbolRef(audit, "finish_arg_error")), "The record of a refused call.")
    check_claim_owners(repo, "sample/claim", (ran, refused))
    gone = replace(refused, ref=PythonOwnerRef(SymbolRef(audit, "finish_refusal")))
    with pytest.raises(ValueError, match=r"sample/claim: elspeth\.web\.composer\.audit\.finish_refusal"):
        check_claim_owners(repo, "sample/claim", (ran, gone))


_OFFER_TESTS = "tests/unit/web/composer/test_tool_offer.py"
_TIMED_TEST = "tests/unit/web/composer/test_sample.py::test_timed"


@pytest.mark.parametrize(
    ("text", "fault"),
    [
        (f"{_OFFER_TESTS}::test_loop_runs_a_tool_its_request_offered", None),
        (f"{_OFFER_TESTS}::test_loop_runs_every_tool", "does not exist"),
        ("tests/unit/web/composer/test_absent.py::test_loop_runs_a_tool_its_request_offered", "does not exist"),
        # A helper of that file, and a name that it only imports.
        (f"{_OFFER_TESTS}::_run_loop", "does not exist"),
        (f"{_OFFER_TESTS}::instructed_tools", "does not exist"),
    ],
    ids=["present", "no-function", "no-file", "helper", "imported"],
)
@pytest.mark.parametrize("place", ["assertion", "rule"])
def test_a_claim_names_a_test_that_exists(text: str, fault: str | None, place: str) -> None:
    (sample, *_) = parse_shared(_REPO / "config/cicd/composer-tool-contracts/shared.yaml").claims
    claim = replace(sample, assertion_id=text) if place == "assertion" else replace(sample, rule=f"Held by {text}.")
    said = f"{claim.assertion_id} {claim.rule}"
    if fault is None:
        check_named_tests(_REPO, "shared/sample", said)
        return
    with pytest.raises(ValueError, match=fault):
        check_named_tests(_REPO, "shared/sample", said)


@pytest.mark.parametrize(
    ("source", "runs"),
    [
        ("import pytest\n\ndef test_timed(): ...\n", True),
        ("import pytest\n\n@pytest.mark.asyncio\nasync def test_timed(): ...\n", True),
        ("import pytest\n\n@pytest.mark.timing_sensitive\ndef test_timed(): ...\n", False),
        ("import pytest\n\n@pytest.mark.skipif(True, reason='x')\ndef test_timed(): ...\n", False),
        ("import pytest\n\npytestmark = [pytest.mark.testcontainer]\n\ndef test_timed(): ...\n", False),
    ],
    ids=["plain", "async", "deselected", "skipped", "module-mark"],
)
def test_a_claim_names_a_test_that_the_ordinary_run_takes(tmp_path: Path, source: str, runs: bool) -> None:
    path = tmp_path / _TIMED_TEST.partition("::")[0]
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    if runs:
        check_named_tests(tmp_path, "shared/sample", _TIMED_TEST)
        return
    with pytest.raises(ValueError, match="names a test that is not run: shared/sample"):
        check_named_tests(tmp_path, "shared/sample", _TIMED_TEST)


def test_a_claim_may_name_a_test_in_a_class(tmp_path: Path) -> None:
    path = tmp_path / _TIMED_TEST.partition("::")[0]
    path.parent.mkdir(parents=True)
    name = f"{_TIMED_TEST.partition('::')[0]}::TestTimes::test_timed"
    source = "import pytest\n\nclass TestTimes:\n    def test_timed(self): ...\n"
    path.write_text(source, encoding="utf-8")
    check_named_tests(tmp_path, "shared/sample", f"Held by {name}.")
    for changed, fault in (
        (source.replace("class", "@pytest.mark.skip\nclass"), "is not run"),
        (source.replace("    def", "    pytestmark = pytest.mark.slow\n\n    def"), "is not run"),
        (source.replace("    def test_timed", "    def test_other"), "does not exist"),
        (source.replace("TestTimes", "TestOthers"), "does not exist"),
    ):
        assert changed != source
        path.write_text(changed, encoding="utf-8")
        with pytest.raises(ValueError, match=fault):
            check_named_tests(tmp_path, "shared/sample", f"Held by {name}.")


def test_the_marks_left_out_are_those_of_the_project() -> None:
    options = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]["addopts"]
    assert set(re.findall(r"not (\w+)", options[options.index("-m") + 1])) == DESELECTED
