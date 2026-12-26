"""What a call that the tool received and that failed has to show, and what is no such call.

The answers come from the product's own builder and serializer. The errors that they have to name are written out here.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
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
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, sample_claim, sample_record
from tests.unit.web.composer.tool_dictionary.evidence import BEFORE_THE_TOOL, Run, Step, approved_runs
from tests.unit.web.composer.tool_dictionary.observations import ReturnedObservation
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REPO = Path(__file__).parents[5]
_TOOL = ToolId("get_expression_grammar")
_CASE = "gone"
_TEXT = "Blob not found for this session."
_OWN = StatedError(None, _TEXT)
_SOURCE, _SINK = StatedError("no_source_configured", None), StatedError("no_sinks_configured", None)
# The draft of a Web run is complete. Every other draft of these runs is empty.
_ON_THE_EMPTY_DRAFT, _ON_A_COMPLETE_DRAFT = (_OWN, _SOURCE, _SINK), (_OWN,)
_WEB = ("web.none", "web.openai_strict")
_DIRECT = ("direct.default", "direct.schema-raising", "direct.schema-returning", "direct.audited")
_PLANNER = ("planner.none", "planner.openai_strict", "senior.none", "senior.openai_strict")
_VARIANTS = (*_DIRECT, "discovery", *_WEB, *_PLANNER, "mcp")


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
def read() -> tuple[Run, ...]:
    return tuple(run for run in approved_runs(_REPO, _TOOL) if run.ref.case_id == "read" and run.ref.variant_id in _VARIANTS)


@pytest.fixture(scope="module")
def failed(read: tuple[Run, ...]) -> tuple[Run, ...]:
    assert {run.ref.variant_id for run in read} == set(_VARIANTS)
    return tuple(replace(run, ref=replace(run.ref, case_id=_CASE), steps=tuple(_failing(step) for step in run.steps)) for run in read)


def _stated(outcomes: dict[str, Outcome] | None = None, variants: tuple[str, ...] = _VARIANTS) -> ReviewedClaim:
    """The claim as its file would state it: written by hand, and not taken from the runs."""
    rows = []
    for variant in variants:
        usual = Failed(_ON_A_COMPLETE_DRAFT if variant in _WEB else _ON_THE_EMPTY_DRAFT)
        sends = '{"_elspeth_no_arguments":true}' if variant.endswith("openai_strict") else "{}"
        rows.append(StatedRun(variant, (StatedCall(sends, (outcomes or {}).get(variant, usual)),)))
    claim = sample_claim(_TOOL, "failed_as_stated", (), ())
    return replace(claim, id="refusal.failed", cases=(ReviewedCase(_CASE, "observe_case", tuple(rows)),))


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


@pytest.mark.parametrize("variant", ["direct.default", "planner.none", "mcp"])
@pytest.mark.parametrize(
    ("outcome", "says"),
    [
        (Failed((_SOURCE, _OWN, _SINK)), f'has as error 1 the text "{_TEXT}", stated the code no_source_configured'),
        (Failed((_OWN, _SINK, _SOURCE)), "has as error 2 the code no_source_configured, stated the code no_sinks_configured"),
        (Failed((_OWN, _SOURCE)), "has as error 3 the code no_sinks_configured, stated nothing"),
        (Failed((_OWN, _SOURCE, _SINK, _SINK)), "has as error 4 nothing, stated the code no_sinks_configured"),
        (
            Failed((_OWN, StatedError(None, "No source configured."), _SINK)),
            "has as error 2 the code no_source_configured, stated the text",
        ),
        (Failed((StatedError("blob_not_found", None), _SOURCE, _SINK)), "stated the code blob_not_found"),
        (Failed((StatedError(None, "Blob not found."), _SOURCE, _SINK)), 'stated the text "Blob not found."'),
        (Refused("no_source_configured"), f'failed with the text "{_TEXT}", the code no_source_configured, the code no_sinks_configured'),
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
        _assess(live, failed, _stated({variant: outcome}))
    assert f"{_CASE}/{variant}: call 1 " in str(error.value) and says in str(error.value)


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


def test_a_refusal_without_a_code_is_not_taken_for_the_code_of_the_draft(read: tuple[Run, ...]) -> None:
    """The draft has one error of its own. That error says nothing of the call."""
    (run,) = (run for run in read if run.ref.variant_id == "direct.default")
    step = _failing(run.steps[0])
    members = deepcopy(step.actual["members"])
    del members["validation"]["errors"][2]
    step = replace(step, actual={**step.actual, "members": members})
    assert step.outcome == Failed((_OWN, _SOURCE)) and step.refusal is None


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
        ("direct.default", lambda step: step["actual"]["members"].update(data={"blob": None}), "the failed call returns data"),
        ("mcp", _answer(lambda body: body.update(data={})), "the answer to the failed call has data"),
        ("planner.none", _kept(lambda body: body.update(data={})), "the record says something else"),
        ("direct.audited", _kept(lambda body: body.update(success=True)), "the record says something else"),
        ("mcp", _answer(_swap), "the answer has other errors, or another order"),
        ("planner.none", _answer(_swap), "the answer has other errors, or another order"),
        ("planner.none", _answer(lambda body: body["validation"]["errors"].pop()), "the answer has other errors, or another order"),
        ("web.none", _answer(lambda body: body["validation"]["errors"][0].update(message="Gone.")), "the answer has other errors"),
        ("direct.audited", _kept(_swap), "the record has other errors, or another order"),
        ("mcp", _kept(lambda body: body["validation"]["errors"].pop()), "the record has other errors, or another order"),
        ("web.none", _answer(lambda body: body.update(success=0)), "does not say that the call failed"),
        ("mcp", _answer(lambda body: body.update(version=float(body["version"]))), "names another version"),
        ("mcp", lambda step: step["wire"].update(sdk_is_error=False), "the MCP flag"),
        # The case states codes and texts. Only this comparison sees the component and the words of the draft's errors.
        *[(variant, _everywhere(_another_component), "are not those of the draft") for variant in ("direct.default", "senior.none", "mcp")],
        *[(variant, _everywhere(_another_text), "are not those of the draft") for variant in ("direct.audited", "planner.openai_strict")],
        ("direct.default", _moves, "the draft changed"),
        ("web.none", _moves, "the draft changed"),
        ("direct.default", _returns_another_draft, "returns another draft"),
        ("direct.default", _returns_the_version_as_a_float, "returns another draft"),
        ("direct.default", lambda step: step["actual"]["members"]["validation"].update(is_valid=True), "calls the draft valid"),
        ("web.none", lambda step: step["resources"].update(blob_writes=[1, 2]), "blob_writes"),
        ("planner.none", lambda step: step["resources"].update(changed=["review_writes"]), "content changed"),
    ],
)
def test_a_failed_call_that_returns_changes_or_hides_something_is_an_error(
    live: RegistrarSnapshot, failed: tuple[Run, ...], variant: str, change: Callable[[dict[str, Any]], None], says: str
) -> None:
    with pytest.raises(ValueError, match=rf"approved run contradicts refusal\.failed: .*{_CASE}/{variant}: .*{says}"):
        _assess(live, altered(failed, _CASE, variant, change), _stated())


@pytest.mark.parametrize("told", [_ON_THE_EMPTY_DRAFT, _ON_A_COMPLETE_DRAFT], ids=["with-the-draft", "alone"])
@pytest.mark.parametrize("withheld", [True, False], ids=["draft-of-its-own", "saved-draft"])
def test_only_a_tool_that_judges_its_own_draft_leaves_out_the_errors_of_the_saved_one(
    live: RegistrarSnapshot, read: tuple[Run, ...], withheld: bool, told: tuple[StatedError, ...]
) -> None:
    (run,) = (run for run in read if run.ref.variant_id == "direct.default")
    step = _failing(run.steps[0], with_draft=told is _ON_THE_EMPTY_DRAFT)
    step.actual["members"]["_state_validation_withheld"] = withheld
    runs = (replace(run, ref=replace(run.ref, case_id=_CASE), steps=(step,)),)
    claim = _stated({"direct.default": Failed(told)}, ("direct.default",))
    if withheld is (told is _ON_A_COMPLETE_DRAFT):
        (cell,) = (cell for cell in binder._claimed(*_ruled(live, claim)) if cell.surface == run.surface and cell.subject == (FAILED,))
        assert cell not in _assess(live, runs, claim).missing
        return
    with pytest.raises(ValueError, match="are not those of the draft before the call"):
        _assess(live, runs, claim)


# Where a call can fail -------------------------------------------------------------------------------------------------


def test_a_path_without_a_failed_call_stays_owed_until_the_claim_says_why(live: RegistrarSnapshot, failed: tuple[Run, ...]) -> None:
    kept = tuple(run for run in failed if run.surface.member.path is EntryPath.DIRECT)
    claim = _stated(variants=_DIRECT)
    assert _owed(_assess(live, kept, claim)) == {"discovery", "web", "planner", "mcp"}
    beyond = tuple(OutOfReach(path, "The path always has a session.") for path in ("web", "planner"))
    assert _owed(_assess(live, kept, replace(claim, out_of_reach=beyond))) == {"discovery", "mcp"}


@pytest.mark.parametrize(
    ("paths", "says"),
    [
        (("mcp",), rf"a call failed on a path out of reach: {_TOOL.value}/refusal\.failed: {_CASE}/mcp"),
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
        _stated(variants=tuple(variant for variant in _VARIANTS if variant != "mcp")),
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


@pytest.mark.parametrize("unfinished", [False, True], ids=["complete-draft", "unfinished-draft"])
@pytest.mark.parametrize("code", sorted(BEFORE_THE_TOOL))
def test_a_refusal_before_the_tool_is_no_failed_call(read: tuple[Run, ...], code: str, unfinished: bool) -> None:
    """The answer of a refusal also lists the errors that the saved draft has. They do not make it a failed call."""
    runs = {run.ref.variant_id: run for run in read}
    run, step = runs["web.none"], runs["web.none"].steps[0]
    if unfinished:
        empty = runs["direct.default"].steps[0].before
        step = replace(step, before=empty, after=empty)
    received = _failing(step, text="Not now.", code=code)
    assert len(received.actual["members"]["validation"]["errors"]) == (3 if unfinished else 1)
    assert received.outcome == Refused(code) and received.refusal == code
    # The tool received nothing, and a recording that says otherwise is not complete. So is one of a failed call without it.
    assert "admitted" in binder._missing_parts(run, received)
    assert "admitted" not in binder._missing_parts(run, replace(received, admitted=None))
    failed = _failing(step)
    assert "admitted" not in binder._missing_parts(run, failed)
    assert "admitted" in binder._missing_parts(run, replace(failed, admitted=None))


def test_a_staged_failure_is_named_apart_from_one_that_acts_at_once(read: tuple[Run, ...]) -> None:
    (run,) = (run for run in read if run.ref.variant_id == "web.none")
    assert binder._place(run.surface) == "web"
    assert binder._place(replace(run.surface, lifecycle=Lifecycle.STAGE)) == "web.stage"
