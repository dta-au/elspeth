"""What a call that the tool received and that failed has to show, and what is no such call.

The answers come from the product's own builder and serializer. The errors that they have to name are written out here.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import AdmissionMode, Carrier, EntryPath, Lifecycle, Reach, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import FloorAssessment, InventoryVerdict, ObservationRef, Scenario, evaluate_inventory
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    Admitted,
    EntryDocument,
    Failed,
    Outcome,
    OutOfReach,
    Refused,
    ReviewedCase,
    ReviewedClaim,
    StatedCall,
    StatedError,
    StatedRun,
    parse_entry,
    parse_shared,
)
from elspeth.web.composer.tools._common import _failure_result
from tests.helpers.tool_calls import open_call
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.tool_dictionary import binder, reference_cases
from tests.unit.web.composer.tool_dictionary.approval_cases import run_staged_case, run_waiting_case
from tests.unit.web.composer.tool_dictionary.binder import assess_tool, check_succession
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS
from tests.unit.web.composer.tool_dictionary.claim_rules import FAILED, ClaimRule
from tests.unit.web.composer.tool_dictionary.claim_samples import (
    altered,
    assess_sample,
    leaves,
    sample_claim,
    sample_entry,
    sample_record,
    stores,
)
from tests.unit.web.composer.tool_dictionary.drafts import complete, draft_of, is_unfinished
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step, approved_runs, decode_runs
from tests.unit.web.composer.tool_dictionary.observations import REVISION, ReturnedObservation, case_bytes, check_capture, check_invocation
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REPO = Path(__file__).parents[5]
_TOOL = ToolId("get_expression_grammar")
_TEXT = "Blob not found for this session."
_OWN = StatedError(None, _TEXT)
_SINK, _NOWHERE = StatedError("no_sinks_configured", None), StatedError("transform_on_success_dangling", None)
# One case for each draft. Behind the tool's own error stand those of the draft, and a complete draft has none.
_COMPLETE, _UNFINISHED = "gone", "gone-unfinished"
_ERRORS = {_COMPLETE: (_OWN,), _UNFINISHED: (_OWN, _SINK, _NOWHERE)}
_DIRECT = ("direct.default", "direct.schema-raising", "direct.schema-returning", "direct.audited")
_WEB = ("web.none", "web.openai_strict")
_PLANNER = ("planner.none", "planner.openai_strict", "senior.none", "senior.openai_strict")
_VARIANTS = (*_DIRECT, "discovery", *_WEB, *_PLANNER, "mcp")
# The recorded call that a case starts from. A Python call meets one of the drafts, every other path meets both.
_PLACES = {
    (_UNFINISHED if is_unfinished(recorded, variant) else _COMPLETE, variant): (recorded, variant)
    for variant in _VARIANTS
    for recorded in (("read",) if variant in _DIRECT else ("read", "repeat"))
}
type _Place = tuple[str, str]


def _failing(step: Step, *, text: str = _TEXT, code: str | None = None, with_draft: bool = True) -> Step:
    """The same call, answered with a failure of the product's own making."""
    draft = CompositionState.from_dict(deep_thaw(step.before))
    result = _failure_result(draft, text, error_code=code, with_state_validation=with_draft)
    payload = json.loads(json.dumps(result.to_dict()))
    actual = {**step.actual, "members": json.loads(ReturnedObservation(result).members_json)}
    wire, evidence = deepcopy(dict(step.wire)), deepcopy(dict(step.evidence))
    if wire["availability"] == "present":
        (block,) = (block for block in wire["blocks"] if block["call_id"] == step.call_id)
        body = json.loads(block["text"])
        if "state" in body:
            payload["state"] = body["state"]
        block["text"] = json.dumps(payload)
        if wire["sdk_is_error"] is not None:
            wire["sdk_is_error"] = True
    if evidence["settled"]["availability"] == "present":
        canonical = json.dumps(payload)
        digest = sha256(canonical.encode()).hexdigest()
        for name in ("received", "settled"):
            row = json.loads(evidence[name]["reloaded_json"])
            row.update(status="failed", result_canonical=canonical, result_hash=digest)
            evidence[name].update(status="failed", reloaded_json=json.dumps(row))
        evidence["settled"].update(canonical=canonical, digest=digest)
    return replace(step, actual=actual, wire=wire, evidence=evidence)


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.fixture(scope="module")
def read() -> dict[_Place, Run]:
    """One call that succeeded, for each draft on each path."""
    recorded = {(run.ref.case_id, run.ref.variant_id): run for run in approved_runs(_REPO, _TOOL)}
    return {
        place: replace(recorded[source], ref=replace(recorded[source].ref, case_id=place[0]), steps=recorded[source].steps[:1])
        for place, source in _PLACES.items()
    }


@pytest.fixture(scope="module")
def failed(read: dict[_Place, Run]) -> tuple[Run, ...]:
    """The same calls, each of them failed. The Web keeps a failed call with its reason, as it keeps a refused one."""
    runs = tuple(replace(run, steps=tuple(_failing(step) for step in run.steps)) for run in read.values())
    for place in _PLACES:
        if place[1] in _WEB:
            runs = altered(runs, *place, stores("composition_rejection_events", 0, 1))
        if place[1] in _PLANNER and place[0] == _UNFINISHED:
            # The first call of a repeated read would teach the planner the grammar. A failed call teaches it nothing.
            runs = altered(runs, *place, lambda step: step["resources"].update(information=[["expression.grammar"], []]))
    return runs


def _stated(outcomes: dict[_Place, Outcome] | None = None, places: Iterable[_Place] = tuple(_PLACES)) -> ReviewedClaim:
    """The claim as its file would state it: written by hand, and not taken from the runs."""
    rows: dict[str, list[StatedRun]] = {}
    for place in places:
        case, variant = place
        sends = '{"_elspeth_no_arguments":true}' if variant.endswith("openai_strict") else "{}"
        outcome = (outcomes or {}).get(place, Failed(_ERRORS[case]))
        rows.setdefault(case, []).append(StatedRun(variant, (StatedCall(sends, outcome),)))
    claim = sample_claim(_TOOL, "failed_as_stated", (), ())
    cases = tuple(ReviewedCase(case, "observe_case", tuple(stated)) for case, stated in rows.items())
    return replace(claim, id="refusal.failed", cases=cases)


def _assess(live: RegistrarSnapshot, runs: tuple[Run, ...], *claims: ReviewedClaim) -> FloorAssessment:
    entry = EntryDocument(_TOOL, claims)
    shared = parse_shared(_REPO / "config/cicd/composer-tool-contracts/shared.yaml")
    return assess_tool(live, sample_record(live, entry), entry, shared, runs)


def _ruled(live: RegistrarSnapshot, claim: ReviewedClaim) -> tuple[binder._Tool, ReviewedClaim, ClaimRule]:
    return binder._live_tool(live, sample_record(live, EntryDocument(_TOOL, (claim,)))), claim, binder.RULES[claim.assertion_id]


def _owed(result: FloorAssessment) -> set[str]:
    return {binder._place(cell.surface) for cell in result.missing if cell.scenario is Scenario.REVIEWED and cell.subject == (FAILED,)}


def test_a_failed_call_that_is_stated_meets_the_claim_on_every_path(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    result = _assess(live, failed, _stated())
    assert not _owed(result)
    # It is no proof that the tool refuses wrong arguments.
    assert {cell.surface.member.path for cell in result.missing if cell.scenario is Scenario.REFUSAL} >= {EntryPath.WEB, EntryPath.MCP}


@pytest.mark.parametrize("variant", ["direct.schema-raising", "planner.none", "mcp"])
@pytest.mark.parametrize(
    ("outcome", "says"),
    [
        (Failed((_SINK, _OWN, _NOWHERE)), f'has as error 1 the text "{_TEXT}", stated the code no_sinks_configured'),
        (Failed((_OWN, _NOWHERE, _SINK)), "has as error 2 the code no_sinks_configured, stated the code transform_on_success_dangling"),
        (Failed((_OWN, _SINK)), "has as error 3 the code transform_on_success_dangling, stated nothing"),
        (Failed((_OWN, _SINK, _NOWHERE, _SINK)), "has as error 4 nothing, stated the code no_sinks_configured"),
        (
            Failed((_OWN, StatedError(None, "No sinks configured."), _NOWHERE)),
            "has as error 2 the code no_sinks_configured, stated the text",
        ),
        (Failed((StatedError("blob_not_found", None), _SINK, _NOWHERE)), "stated the code blob_not_found"),
        (Failed((StatedError(None, "Blob not found."), _SINK, _NOWHERE)), 'stated the text "Blob not found."'),
        (
            Refused("no_sinks_configured"),
            f'failed with the text "{_TEXT}", the code no_sinks_configured, the code transform_on_success_dangling',
        ),
        (Admitted(), "failed with the text"),
    ],
    ids=[
        "own-not-first",
        "draft-swapped",
        "one-too-few",
        "one-too-many",
        "text-for-a-code",
        "code-for-a-text",
        "text",
        "refused",
        "admitted",
    ],
)
def test_a_case_that_states_other_errors_is_refused(
    live: RegistrarSnapshot, failed: tuple[Run, ...], variant: str, outcome: Outcome, says: str
) -> None:
    with pytest.raises(ValueError, match="approved run differs from its case") as error:
        _assess(live, failed, _stated({(_UNFINISHED, variant): outcome}))
    assert f"{_UNFINISHED}/{variant}: call 1 " in str(error.value) and says in str(error.value)


@pytest.mark.parametrize(
    ("case_id", "says"),
    [("read", "call 1 is admitted"), ("extra", "call 1 is refused with schema_validation")],
    ids=["admitted", "refused"],
)
def test_a_call_that_did_not_fail_cannot_be_stated_as_failed(live: RegistrarSnapshot, case_id: str, says: str) -> None:
    runs = approved_runs(_REPO, _TOOL)
    call = StatedCall('{"extra":true}' if case_id == "extra" else "{}", Failed((_OWN,)))
    case = ReviewedCase(case_id, "observe_case", (StatedRun("direct.default", (call,)),))
    with pytest.raises(ValueError, match=rf"{case_id}/direct\.default: {says}"):
        _assess(live, runs, replace(_stated(), cases=(case,)))


def test_a_refusal_without_a_code_is_not_taken_for_the_code_of_the_draft(read: dict[_Place, Run]) -> None:
    """The draft has one error of its own. That error says nothing of the call."""
    step = _failing(read[_UNFINISHED, "direct.schema-raising"].steps[0])
    members = deepcopy(step.actual["members"])
    del members["validation"]["errors"][2]
    step = replace(step, actual={**step.actual, "members": members})
    assert step.outcome == Failed((_OWN, _SINK)) and step.refusal is None


# What every failed call has in common ----------------------------------------------------------------------------------


def _answer(change: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def alter(step: dict[str, Any]) -> None:
        for block in step["wire"]["blocks"]:
            if block["call_id"] == step["call_id"]:
                body = json.loads(block["text"])
                change(body)
                block["text"] = json.dumps(body)

    return alter


def _kept(change: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def alter(step: dict[str, Any]) -> None:
        body = json.loads(step["evidence"]["settled"]["canonical"])
        change(body)
        canonical = json.dumps(body)
        digest = sha256(canonical.encode()).hexdigest()
        step["evidence"]["settled"].update(canonical=canonical, digest=digest)
        for name in ("received", "settled"):
            row = json.loads(step["evidence"][name]["reloaded_json"])
            step["evidence"][name]["reloaded_json"] = json.dumps({**row, "result_canonical": canonical, "result_hash": digest})

    return alter


def _everywhere(change: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def alter(step: dict[str, Any]) -> None:
        change(step["actual"]["members"])
        if step["wire"]["availability"] == "present":
            _answer(change)(step)
        if step["evidence"]["settled"]["availability"] == "present":
            _kept(change)(step)

    return alter


def _swap(body: dict[str, Any]) -> None:
    errors = body["validation"]["errors"]
    errors[1], errors[2] = errors[2], errors[1]


def _moves(step: dict[str, Any]) -> None:
    step["after"] = {**step["after"], "metadata": {**step["after"]["metadata"], "name": "Another"}}


def _returns_another_draft(step: dict[str, Any]) -> None:
    step["actual"]["members"]["updated_state"]["metadata"]["name"] = "Another"


def _returns_the_version_as_a_float(step: dict[str, Any]) -> None:
    draft = step["actual"]["members"]["updated_state"]
    draft["version"] = float(draft["version"])


def _another_component(body: dict[str, Any]) -> None:
    body["validation"]["errors"][1]["component"] = "sources"


def _another_text(body: dict[str, Any]) -> None:
    body["validation"]["errors"][2]["message"] = "Add a sink."


@pytest.mark.parametrize(
    ("variant", "change", "says"),
    [
        ("web.none", _answer(lambda b: b["validation"].update(is_valid=True)), "answer.*validation"),
        ("mcp", _answer(lambda b: b["validation"].update(is_valid=True)), "answer.*validation"),
        ("planner.none", _kept(lambda b: b["validation"].update(is_valid=True)), "record.*validation"),
        ("mcp", _answer(lambda b: b["state"]["metadata"].update(name="Another")), "answer.*state"),
        ("mcp", _answer(lambda b: b["state"].update(version=99)), "answer.*state"),
        ("web.none", _answer(lambda b: b.update(plugin_schemas={"source/csv": {}})), "answer.*plugin_schemas"),
        ("web.none", _answer(lambda b: b.update(runtime_preflight={"is_valid": True})), "answer.*runtime_preflight"),
        (
            "web.none",
            _answer(lambda b: b["validation"]["warnings"].append({"component": "x", "message": "y", "severity": "low"})),
            "answer.*validation",
        ),
        ("web.none", _answer(lambda b: b["validation"]["errors"][0].update(rejected_component="node:other")), "answer.*validation"),
        ("planner.none", _kept(lambda b: b.update(version=99)), "record.*version"),
        ("planner.none", _kept(lambda b: b.update(affected_nodes=["n1"])), "record.*affected_nodes"),
        ("web.none", _everywhere(lambda b: b["validation"]["errors"][0].update(component="source")), "first error.*component"),
        ("web.none", _everywhere(lambda b: b["validation"]["errors"][0].update(severity="low")), "first error.*severity"),
    ],
    ids=[
        "web-valid",
        "mcp-valid",
        "record-valid",
        "draft",
        "revision",
        "schemas",
        "preflight",
        "warning",
        "rejected",
        "version",
        "affected",
        "component",
        "severity",
    ],
)
def test_a_failed_call_agrees_in_every_member(
    live: RegistrarSnapshot, failed: tuple[Run, ...], variant: str, change: Callable[[dict[str, Any]], None], says: str
) -> None:
    with pytest.raises(ValueError, match=rf"contradicts refusal\.failed: .*{_COMPLETE}/{variant}: .*{says}"):
        _assess(live, altered(failed, _COMPLETE, variant, change), _stated())


@pytest.mark.asyncio
async def test_a_returned_refusal_must_agree_with_its_answer_and_record(live: RegistrarSnapshot, tmp_path: Path) -> None:
    edit = ToolId("set_metadata")
    observed = await run_staged_case(live, tmp_path, "repeat")
    runs = decode_runs(case_bytes(edit, "repeat", REVISION, observed), edit, "repeat")
    entry = sample_entry(edit, runs, {"failed_as_stated": ("repeat",)})
    assert all(run.steps[1].outcome == Refused("approval_proposal_pending") for run in runs)
    assert "web.stage" in _owed(assess_sample(live, runs, entry))
    for change, says in (
        (_answer(lambda b: b.update(success=True)), "answer does not say"),
        (_answer(lambda b: b["validation"]["errors"][0].update(message="Applied.")), "answer has other errors"),
        (_answer(lambda b: b["validation"].update(is_valid=True)), "answer differs at validation"),
        (_answer(lambda b: b.update(data={"status": "APPLIED"})), "answer to the failed call has data"),
        (_kept(lambda b: b.update(success=True, validation={**b["validation"], "errors": []})), "record says something else"),
    ):
        for run in runs:
            changed = altered(runs, "repeat", run.ref.variant_id, change, call=1)
            with pytest.raises(ValueError, match=rf"contradicts .*{run.ref.variant_id}: .*{says}"):
                assess_sample(live, changed, entry)


# Each row is tried on every draft that its path meets.
_CHANGES: tuple[tuple[str, Callable[[dict[str, Any]], None], str], ...] = (
    ("direct.default", lambda step: step["actual"]["members"].update(data={"blob": None}), "the failed call returns data"),
    ("mcp", _answer(lambda body: body.update(data={})), "the answer to the failed call has data"),
    ("planner.none", _kept(lambda body: body.update(data={})), "the record says something else"),
    ("direct.audited", _kept(lambda body: body.update(success=True)), "the record says something else"),
    ("planner.none", _answer(lambda body: body["validation"]["errors"].pop()), "the answer has other errors, or another order"),
    ("web.none", _answer(lambda body: body["validation"]["errors"][0].update(message="Gone.")), "the answer has other errors"),
    ("mcp", _kept(lambda body: body["validation"]["errors"].pop()), "the record has other errors, or another order"),
    ("web.none", _answer(lambda body: body.update(success=0)), "does not say that the call failed"),
    ("mcp", _answer(lambda body: body.update(version=float(body["version"]))), "names another version"),
    ("mcp", lambda step: step["wire"].update(sdk_is_error=False), "the MCP flag"),
    ("direct.default", _moves, "the draft changed"),
    ("web.none", _moves, "the draft changed"),
    ("direct.default", _returns_another_draft, "returns another draft"),
    ("direct.default", _returns_the_version_as_a_float, "returns another draft"),
    ("direct.default", lambda step: step["actual"]["members"]["validation"].update(is_valid=True), "calls the draft valid"),
    ("web.none", stores("blobs", 1, 2), "changed what no claim names: .'blobs'"),
    ("planner.none", stores("interpretation_events", 1, 1), "changed what no claim names: .'interpretation_events'"),
    ("web.none", leaves("composition_rejection_events"), "the claim names what the call did not change"),
)
_CHANGES_OF_THE_DRAFTS_OWN: tuple[tuple[str, Callable[[dict[str, Any]], None], str], ...] = (
    ("mcp", _answer(_swap), "the answer has other errors, or another order"),
    ("planner.none", _answer(_swap), "the answer has other errors, or another order"),
    ("direct.audited", _kept(_swap), "the record has other errors, or another order"),
    # The case states codes and texts. Only this comparison sees the component and the words of the draft's errors.
    *[
        (variant, _everywhere(_another_component), "are not those of the draft")
        for variant in ("direct.schema-raising", "senior.none", "mcp")
    ],
    *[(variant, _everywhere(_another_text), "are not those of the draft") for variant in ("direct.audited", "planner.openai_strict")],
)


@pytest.mark.parametrize(
    ("case", "variant", "change", "says"),
    [
        *[(case, *row) for row in _CHANGES for case in _ERRORS if (case, row[0]) in _PLACES],
        *[(_UNFINISHED, *row) for row in _CHANGES_OF_THE_DRAFTS_OWN],
    ],
)
def test_a_failed_call_that_returns_changes_or_hides_something_is_an_error(
    live: RegistrarSnapshot, failed: tuple[Run, ...], case: str, variant: str, change: Callable[[dict[str, Any]], None], says: str
) -> None:
    with pytest.raises(ValueError, match=rf"approved run contradicts refusal\.failed: .*{case}/{variant}: .*{says}"):
        _assess(live, altered(failed, case, variant, change), _stated())


@pytest.mark.parametrize("told", [_ERRORS[_UNFINISHED], (_OWN,)], ids=["with-the-draft", "alone"])
@pytest.mark.parametrize("withheld", [True, False], ids=["draft-of-its-own", "saved-draft"])
def test_only_a_tool_that_judges_its_own_draft_leaves_out_the_errors_of_the_saved_one(
    live: RegistrarSnapshot, read: dict[_Place, Run], withheld: bool, told: tuple[StatedError, ...]
) -> None:
    """On a complete draft nobody could tell the two apart, because it has no errors."""
    place = (_UNFINISHED, "direct.schema-raising")
    run, alone = read[place], told == (_OWN,)
    step = _failing(run.steps[0], with_draft=not alone)
    step.actual["members"]["_state_validation_withheld"] = withheld
    runs = (replace(run, steps=(step,)),)
    claim = _stated({place: Failed(told)}, (place,))
    if withheld is alone:
        (cell,) = (cell for cell in binder._claimed(*_ruled(live, claim)) if cell.surface == run.surface and cell.subject == (FAILED,))
        assert cell not in _assess(live, runs, claim).missing
        return
    with pytest.raises(ValueError, match="are not those of the draft before the call"):
        _assess(live, runs, claim)


# Where a call can fail -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["no-call", "true", "mcp-order", "web-data", "planner-order", "direct-data"])
def test_failure_is_owed_even_without_a_claim(live: RegistrarSnapshot, failed: tuple[Run, ...], change: str) -> None:
    folder = _REPO / "config/cicd/composer-tool-contracts"
    entry = parse_entry(folder / f"{_TOOL.value}.yaml")
    claims = [claim for claim in entry.claims if isinstance(claim, ReviewedClaim) and claim.assertion_id != "failed_as_stated"]
    runs = approved_runs(_REPO, _TOOL)
    if change != "no-call":
        if change == "mcp-order":
            failed = altered(failed, _UNFINISHED, "mcp", _answer(_swap))
        elif change == "web-data":
            failed = altered(failed, _COMPLETE, "web.none", _answer(lambda body: body.update(data={})))
        elif change == "planner-order":
            failed = altered(failed, _UNFINISHED, "planner.none", _kept(_swap))
        elif change == "direct-data":
            failed = altered(failed, _COMPLETE, "direct.default", lambda step: step["actual"]["members"].update(data={}))
        runs = (*runs, *failed)
        (recorded,) = (claim for claim in claims if claim.assertion_id == "recorded")
        claims[claims.index(recorded)] = replace(recorded, cases=(*recorded.cases, *_stated().cases))
    entry = replace(entry, claims=tuple(claims))
    record = sample_record(live, entry)
    result = assess_tool(live, record, entry, parse_shared(folder / "shared.yaml"), runs)
    assert evaluate_inventory(record, result).verdict is InventoryVerdict.INVENTORY_ONLY
    assert {cell.surface for cell in result.missing if cell.subject == (FAILED,)} == set(binder._live_tool(live, record).callable)


def test_a_tool_with_failure_data_owes_every_surface(live: RegistrarSnapshot) -> None:
    entry = parse_entry(_REPO / "config/cicd/composer-tool-contracts/set_output.yaml")
    record = sample_record(live, entry)
    result = assess_tool(live, record, entry, parse_shared(_REPO / "config/cicd/composer-tool-contracts/shared.yaml"), ())
    assert evaluate_inventory(record, result).verdict is InventoryVerdict.INVENTORY_ONLY
    assert _owed(result) == {"direct", "web", "web.stage", "approval-replay", "mcp"}
    assert {cell.surface for cell in result.missing if cell.subject == (FAILED,)} == set(binder._live_tool(live, record).callable)


_HANDLER = "tests/unit/web/composer/tool_dictionary/test_handler_success.py::test_handler_succeeds[get_expression_grammar]"
_OTHER = "tests/unit/web/composer/tool_dictionary/test_failed_calls.py::test_a_tool_with_failure_data_owes_every_surface"
_PATHS = ("direct", "discovery", "web", "planner", "mcp")


def _never(paths: tuple[str, ...] = _PATHS) -> ReviewedClaim:
    return replace(_stated(), cases=(), out_of_reach=tuple(OutOfReach(path, _HANDLER) for path in paths))


def test_all_paths_require_the_handler_test_on_each_path(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    claim = _never()
    assert not _owed(_assess(live, (), claim))
    with pytest.raises(ValueError, match="a call failed on a path out of reach"):
        _assess(live, failed, claim)
    for reason in (_OTHER, _HANDLER + "other", _HANDLER.replace("grammar]", "grammar2]"), f"{_OTHER} {_HANDLER}"):
        changed = replace(claim, out_of_reach=(*claim.out_of_reach[:-1], OutOfReach("mcp", reason)))
        with pytest.raises(ValueError, match="must name the handler test"):
            _assess(live, (), changed)


def test_all_paths_cannot_have_a_case(live: RegistrarSnapshot) -> None:
    runs = approved_runs(_REPO, _TOOL)
    claim = replace(_never(), cases=sample_claim(_TOOL, "recorded", ("read",), runs).cases)
    with pytest.raises(ValueError, match=r"all paths out of reach.*no cases"):
        _assess(live, runs, claim)


def test_a_claim_without_the_handler_test_requires_a_case(live: RegistrarSnapshot) -> None:
    with pytest.raises(ValueError, match="has no cases"):
        _assess(live, (), _never(()))


def test_a_tool_with_an_argument_must_show_a_failure(live: RegistrarSnapshot) -> None:
    entry = EntryDocument(ToolId("set_metadata"), (_never(("direct", "web", "web.stage", "approval-replay", "mcp")),))
    with pytest.raises(ValueError, match=r"has arguments.*set_metadata"):
        assess_tool(live, sample_record(live, entry), entry, parse_shared(_REPO / "config/cicd/composer-tool-contracts/shared.yaml"), ())


def test_a_direct_failure_cannot_excuse_the_other_paths_of_a_tool_with_arguments(live: RegistrarSnapshot) -> None:
    tool = ToolId("inspect_prompt_targets")
    observed = tuple(call.observation() for call in reference_cases.run_direct_case(live, tool, "missing"))
    runs = decode_runs(case_bytes(tool, "missing", REVISION, observed), tool, "missing")
    claim = sample_claim(tool, "failed_as_stated", ("missing",), runs)
    entry = EntryDocument(tool, (claim,))
    assert _owed(assess_sample(live, runs, entry)) == {"discovery", "web", "mcp"}
    other = "tests/unit/web/composer/tool_dictionary/test_blocks.py::test_two_values_that_differ_never_share_a_block"
    paths = tuple(OutOfReach(path, other) for path in ("discovery", "web", "mcp"))
    with pytest.raises(ValueError, match=r"has arguments.*inspect_prompt_targets"):
        assess_sample(live, runs, EntryDocument(tool, (replace(claim, out_of_reach=paths),)))


def test_an_argumentless_tool_must_be_in_the_table() -> None:
    with pytest.raises(ValueError, match=r"no handler test.*list_secret_refs"):
        binder._check_handler(ToolId("list_secret_refs"), _never())


def test_a_path_without_a_failed_call_stays_owed(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    kept = tuple(run for run in failed if run.surface.member.path is EntryPath.DIRECT)
    claim = _stated(places=[place for place in _PLACES if place[1] in _DIRECT])
    assert _owed(_assess(live, kept, claim)) == {"discovery", "web", "planner", "mcp"}
    with pytest.raises(ValueError, match="all callable paths"):
        _assess(live, kept, replace(claim, out_of_reach=_never(_PATHS[1:]).out_of_reach))


@pytest.mark.parametrize("paths", [("web",), (*_PATHS, "web.stage"), (*_PATHS, "canonical-commit")])
def test_the_handler_test_covers_exactly_the_callable_paths(live: RegistrarSnapshot, paths: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="all callable paths"):
        _assess(live, (), _never(paths))


def test_a_tool_that_returns_data_with_a_failure_needs_an_assertion_of_its_own(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    # Written out by hand, from the declarations of the product.
    assert set(live.data_on_failure) == {
        "patch_node_options",
        "patch_output_options",
        "patch_source_options",
        "set_output",
        "set_pipeline",
        "set_source",
        "splice_transform",
        "upsert_node",
    }
    declared = replace(live, data_on_failure=(*live.data_on_failure, _TOOL.value))
    with pytest.raises(ValueError, match=rf"needs an assertion of its own: {_TOOL.value}/refusal\.failed"):
        _assess(declared, failed, _stated())


def test_no_other_claim_has_paths_out_of_reach(live: RegistrarSnapshot) -> None:
    runs = approved_runs(_REPO, _TOOL)
    claim = replace(sample_claim(_TOOL, "argument_refusal", ("extra",), runs), out_of_reach=(OutOfReach("web", _OTHER),))
    with pytest.raises(ValueError, match="only the claim on failed calls has paths out of reach"):
        _assess(live, runs, claim)


def test_a_successor_cannot_drop_a_failed_call_that_its_predecessor_owed(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    claim = _stated()
    record = sample_record(live, EntryDocument(_TOOL, (claim,)))
    less = replace(
        _stated(places=[place for place in _PLACES if place[1] != "mcp"]),
        id="refusal.failed_less",
    )
    with pytest.raises(ValueError, match="and proves less"):
        check_succession(live, record, claim, failed, (less,), tuple(run for run in failed if run.ref.variant_id != "mcp"))


# What the tool never received ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_refusals_and_a_failed_call(live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inspect = ToolId("inspect_prompt_targets")
    first = reference_cases.run_direct_case(live, inspect, "missing")[0]
    (run,) = decode_runs(case_bytes(inspect, "missing", REVISION, (first.observation(),)), inspect, "missing")
    assert run.steps[0].outcome == Failed((StatedError("node_not_found", None),))

    secret = ToolId("list_secret_refs")
    monkeypatch.setitem(INPUTS, (secret.value, "absent"), "{}")
    ref = ObservationRef(secret, "absent", "direct.default")
    (surface,) = (
        row.surface
        for row in eligibility_for(live, secret.value).rows
        if row.reach is Reach.ELIGIBLE and row.surface.member.path is EntryPath.DIRECT and row.surface.admission is AdmissionMode.DEFAULT
    )
    call = reference_cases._execute(ref, surface, complete(), _context(), ref.variant_id)
    assert not call.binding_reached and call.admitted is None
    (run,) = decode_runs(case_bytes(secret, "absent", REVISION, (call.observation(),)), secret, "absent")
    assert run.steps[0].outcome == Refused("secret_context_unavailable")
    binder._check_complete(run)

    edit = ToolId("set_metadata")
    waiting = await run_waiting_case(live, tmp_path, moved=False)
    for turn in decode_runs(case_bytes(edit, "waiting", REVISION, waiting), edit, "waiting"):
        assert turn.steps[1].outcome == Refused("approval_proposal_pending")


def test_secret_tools_without_a_service_are_refused_on_every_direct_variant(
    live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(current_state_id=reference_cases._REVISION)
    assert context.secret_service is None
    for name, arguments in (("list_secret_refs", "{}"), ("validate_secret_ref", '{"name":"example"}')):
        tool = ToolId(name)
        monkeypatch.setitem(INPUTS, (name, "absent"), arguments)
        observations = []
        for row in eligibility_for(live, name).rows:
            surface = row.surface
            if row.reach is not Reach.ELIGIBLE or surface.member.path is not EntryPath.DIRECT:
                continue
            variant = "direct.audited" if surface.carrier is Carrier.AUDITED else f"direct.{surface.admission.value}"
            ref = ObservationRef(tool, "absent", variant)
            call = reference_cases._execute(ref, surface, draft_of("absent", variant), context, variant)
            assert not call.binding_reached and call.admitted is None, ref
            observations.append(call.observation())
        raw = case_bytes(tool, "absent", REVISION, tuple(observations))
        runs = decode_runs(raw, tool, "absent")
        assert tuple(run.ref.variant_id for run in runs) == _DIRECT, name
        for run in runs:
            binder._check_complete(run)
            (step,) = run.steps
            assert step.actual["kind"] == "returned" and step.admitted is None, run.ref
            assert step.outcome == Refused("secret_context_unavailable"), run.ref


@pytest.mark.parametrize("admitted", [True, False])
def test_the_case_distinguishes_a_refusal_from_a_failure(read: dict[_Place, Run], admitted: bool) -> None:
    place = (_COMPLETE, "direct.default")
    run = read[place]
    step = replace(_failing(run.steps[0], code="node_not_found"), admitted={} if admitted else None)
    recorded = replace(run, steps=(step,))
    refused, failure = Refused("node_not_found"), Failed((StatedError("node_not_found", None),))
    for outcome in (refused, failure):
        (case,) = _stated({place: outcome}, (place,)).cases
        if admitted == (outcome == failure):
            assert binder._stated_runs(_TOOL.value, case, {run.ref: recorded}) == (recorded,)
        else:
            with pytest.raises(ValueError, match="approved run differs from its case"):
                binder._stated_runs(_TOOL.value, case, {run.ref: recorded})


@pytest.mark.parametrize("code", [None, "", " ", 1, "missing", "no-errors"])
def test_a_refusal_needs_a_first_error_code(read: dict[_Place, Run], code: object) -> None:
    run = read[_UNFINISHED, "direct.schema-raising"]
    step = replace(_failing(run.steps[0]), admitted=None)
    errors = step.actual["members"]["validation"]["errors"]
    if code == "missing":
        del errors[0]["error_code"]
    elif code == "no-errors":
        errors.clear()
    else:
        errors[0]["error_code"] = code
    with pytest.raises(ValueError, match="refusal has no first error code"):
        _ = step.outcome
    with pytest.raises(ValueError, match=r"not complete.*refusal has no first error code"):
        binder._check_complete(replace(run, steps=(step,)))


def test_success_without_admission_is_incomplete(read: dict[_Place, Run]) -> None:
    run = read[_COMPLETE, "direct.default"]
    with pytest.raises(ValueError, match=r"not complete.*admitted"):
        binder._check_complete(replace(run, steps=(replace(run.steps[0], admitted=None),)))


def test_an_exception_after_admission_cannot_prove_a_refusal_before_the_tool(
    live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = ToolId("report_composer_bug")
    # Each field fits. The handler raises when the combined report exceeds the byte limit.
    report = {"summary": "Report", "expected_behavior": "界" * 3000, "observed_behavior": "界" * 3000}
    monkeypatch.setitem(INPUTS, (tool.value, "large"), json.dumps(report))
    calls = reference_cases.run_direct_case(live, tool, "large")
    runs = decode_runs(case_bytes(tool, "large", REVISION, tuple(call.observation() for call in calls)), tool, "large")
    assert tuple(run.ref.variant_id for run in runs) == _DIRECT
    for run in runs:
        (step,) = run.steps
        assert step.admitted == report and step.actual["kind"] == "raised" and step.actual["code"] == "semantic_rule"
        with pytest.raises(ValueError, match="raised an argument error after admission"):
            binder._check_complete(run)


def test_the_recorder_catches_a_lost_or_invented_admission(live: RegistrarSnapshot) -> None:
    name = ToolId("inspect_prompt_targets")
    failed = reference_cases.run_direct_case(live, name, "missing")[-1]
    assert failed.invocation is not None
    with pytest.raises(AssertionError, match="admission"):
        check_invocation(failed.invocation, None)
    capture = open_call(name.value, complete(), _context())
    capture.refuse()
    with pytest.raises(AssertionError, match="admission"):
        check_capture(capture, "{}")


@pytest.mark.parametrize("draft", _ERRORS)
@pytest.mark.parametrize(
    "code",
    [
        "approval_batch_not_atomic",
        "approval_proposal_pending",
        "batch_dependency_refused",
        "inspect_after_uncheckpointed_mutation",
        "interpretation_review_blocked",
        "another_code",
    ],
)
def test_a_refusal_before_the_tool_is_no_failed_call(read: dict[_Place, Run], code: str, draft: str) -> None:
    """The answer of a refusal also lists the errors that the saved draft has. They do not make it a failed call."""
    run = read[draft, "web.none"]
    (step,) = run.steps
    received = _failing(step, text="Not now.", code=code)
    assert len(received.actual["members"]["validation"]["errors"]) == len(_ERRORS[draft])
    assert isinstance(received.outcome, Failed) and received.refusal is None
    refused = replace(received, admitted=None)
    assert refused.outcome == Refused(code) and refused.refusal == code
    assert "admitted" not in binder._missing_parts(run, refused)
    assert "admitted" not in binder._missing_parts(run, received)


def test_a_staged_failure_is_named_apart_from_one_that_acts_at_once(read: dict[_Place, Run]) -> None:
    run = read[_COMPLETE, "web.none"]
    assert binder._place(run.surface) == "web"
    assert binder._place(replace(run.surface, lifecycle=Lifecycle.STAGE)) == "web.stage"
