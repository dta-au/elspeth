"""What a call that the tool received and that failed has to show, and what is no such call.

The answers come from the product's own builder and serializer. The errors that they have to name are written out here.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.session_tool import _INTERPRETATION_REVIEW_BLOCKED
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Lifecycle
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import FloorAssessment, Scenario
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
    parse_shared,
)
from elspeth.web.composer.tools._common import _failure_result
from tests.unit.web.composer.tool_dictionary import binder
from tests.unit.web.composer.tool_dictionary.binder import assess_tool, check_succession
from tests.unit.web.composer.tool_dictionary.claim_rules import FAILED, ClaimRule
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, leaves, sample_claim, sample_record, stores
from tests.unit.web.composer.tool_dictionary.drafts import is_unfinished
from tests.unit.web.composer.tool_dictionary.evidence import BEFORE_THE_TOOL, Run, Step, approved_runs
from tests.unit.web.composer.tool_dictionary.observations import ReturnedObservation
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
        block["text"] = json.dumps({**payload, **({"state": body["state"]} if "state" in body else {})})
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


def test_a_path_without_a_failed_call_stays_owed_until_the_claim_says_why(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    kept = tuple(run for run in failed if run.surface.member.path is EntryPath.DIRECT)
    claim = _stated(places=[place for place in _PLACES if place[1] in _DIRECT])
    assert _owed(_assess(live, kept, claim)) == {"discovery", "web", "planner", "mcp"}
    beyond = tuple(OutOfReach(path, "The path always has a session.") for path in ("web", "planner"))
    assert _owed(_assess(live, kept, replace(claim, out_of_reach=beyond))) == {"discovery", "mcp"}


@pytest.mark.parametrize(
    ("paths", "says"),
    [
        (("mcp",), rf"a call failed on a path out of reach: {_TOOL.value}/refusal\.failed: {_COMPLETE}/mcp"),
        (("web.stage",), "paths out of reach are some of"),
        (("canonical-commit",), "paths out of reach are some of"),
        (("direct", "web", "planner", "mcp"), "paths out of reach are some of .*, not all"),
    ],
    ids=["fails-there", "not-called-there", "cannot-be-called", "everywhere"],
)
def test_a_path_is_out_of_reach_only_where_no_call_fails(
    live: RegistrarSnapshot, failed: tuple[Run, ...], paths: tuple[str, ...], says: str
) -> None:
    tool = binder._live_tool(live, sample_record(live, EntryDocument(_TOOL, (_stated(),))))
    places = {binder._place(surface) for surface in tool.callable}
    if says.endswith("not all"):
        paths = tuple(sorted(places))
    elif paths[0] in places and paths != ("mcp",):
        pytest.fail(f"{paths[0]} is a path of this tool")
    with pytest.raises(ValueError, match=says):
        _assess(live, failed, replace(_stated(), out_of_reach=tuple(OutOfReach(path, "No.") for path in paths)))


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
    claim = replace(sample_claim(_TOOL, "argument_refusal", ("extra",), runs), out_of_reach=(OutOfReach("web", "No."),))
    with pytest.raises(ValueError, match="only the claim on failed calls has paths out of reach"):
        _assess(live, runs, claim)


def test_a_successor_cannot_put_a_path_out_of_reach_that_its_predecessor_owed(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    claim = _stated()
    record = sample_record(live, EntryDocument(_TOOL, (claim,)))
    less = replace(
        _stated(places=[place for place in _PLACES if place[1] != "mcp"]),
        id="refusal.failed_less",
        out_of_reach=(OutOfReach("mcp", "No."),),
    )
    with pytest.raises(ValueError, match="and proves less"):
        check_succession(live, record, claim, failed, (less,), tuple(run for run in failed if run.ref.variant_id != "mcp"))


# What the tool never received ------------------------------------------------------------------------------------------


def test_every_refusal_that_the_web_gives_before_the_tool_is_known() -> None:
    """The product has no list of them, but each leaves through a record that says so. One more turns this red.

    So does one that is built in another way, or that is recorded in another place.
    """
    composer = _REPO / "src/elspeth/web/composer"
    sources = {path.name: ast.parse(path.read_text(encoding="utf-8")) for path in composer.rglob("*.py")}
    recorded = [
        name
        for name, source in sources.items()
        for node in ast.walk(source)
        if isinstance(node, ast.keyword) and node.arg == "refused_before_admission"
    ]
    # The record's own module hands the note on.
    assert sorted(recorded) == ["audit.py", "session_tool.py", "tool_batch.py"]
    built = [
        node.value
        for node in ast.walk(sources["tool_batch.py"])
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "blocked" for target in node.targets)
    ]
    refusals = [call for call in built if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "reject"]
    # The one other assignment adds the usual parts of an answer to the refusal.
    assert len(built) == len(refusals) + 1
    before_a_review = [
        call
        for call in ast.walk(sources["session_tool.py"])
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_saved_graph_rejection_result"
    ]
    codes = [
        _INTERPRETATION_REVIEW_BLOCKED
        if ast.unparse(keyword.value) == "_INTERPRETATION_REVIEW_BLOCKED"
        else ast.literal_eval(keyword.value)
        for call in (*refusals, *before_a_review)
        for keyword in call.keywords
        if keyword.arg == "error_code"
    ]
    assert len(codes) == len(refusals) + len(before_a_review) == 5
    assert set(codes) == BEFORE_THE_TOOL


@pytest.mark.parametrize("draft", _ERRORS)
@pytest.mark.parametrize("code", sorted(BEFORE_THE_TOOL))
def test_a_refusal_before_the_tool_is_no_failed_call(read: dict[_Place, Run], code: str, draft: str) -> None:
    """The answer of a refusal also lists the errors that the saved draft has. They do not make it a failed call."""
    run = read[draft, "web.none"]
    (step,) = run.steps
    received = _failing(step, text="Not now.", code=code)
    assert len(received.actual["members"]["validation"]["errors"]) == len(_ERRORS[draft])
    assert received.outcome == Refused(code) and received.refusal == code
    # The tool received nothing, and a recording that says otherwise is not complete. So is one of a failed call without it.
    assert "admitted" in binder._missing_parts(run, received)
    assert "admitted" not in binder._missing_parts(run, replace(received, admitted=None))
    failed = _failing(step)
    assert "admitted" not in binder._missing_parts(run, failed)
    assert "admitted" in binder._missing_parts(run, replace(failed, admitted=None))


def test_a_staged_failure_is_named_apart_from_one_that_acts_at_once(read: dict[_Place, Run]) -> None:
    run = read[_COMPLETE, "web.none"]
    assert binder._place(run.surface) == "web"
    assert binder._place(replace(run.surface, lifecycle=Lifecycle.STAGE)) == "web.stage"
