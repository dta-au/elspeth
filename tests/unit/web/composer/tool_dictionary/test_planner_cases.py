"""Default planner exclusions and real grammar discovery with scripted responses."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.pipeline_planner import _aid_supplied_information
from elspeth.web.composer.planner_authoring_aids import planner_expression_grammar
from tests.unit.web.composer.tool_dictionary.observations import REVISION, TerminalObservation, assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.planner_cases import PlannerExecution, assert_planner_meaning, run_planner_case
from tests.unit.web.composer.tool_dictionary.session_store import call_writes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import Carrier, RegistrarSnapshot, ToolId

_GRAMMAR = ToolId("get_expression_grammar")
# The planner on each wire, and then the senior model on each wire.
_BOTH_STAGES = tuple(
    (stage, dialect)
    for stage in (Carrier.PLANNER_TURN, Carrier.SENIOR_HATCH)
    for dialect in (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT)
)


def _stages(runs: tuple[PlannerExecution, ...]) -> tuple[tuple[Carrier, ToolContractDialect | None], ...]:
    return tuple((run.surface.carrier, run.surface.member.dialect) for run in runs)


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def test_absent_grammar_aid_cannot_earn_credit() -> None:
    assert "expression.grammar" in _aid_supplied_information({"expression_grammar": planner_expression_grammar()})
    assert "expression.grammar" not in _aid_supplied_information({})


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ("read", "extra", "root-repair", "false-marker", "repeat", "array"))
async def test_planner_discovery_and_receiving_request(tmp_path: Path, live: RegistrarSnapshot, case: str) -> None:
    runs = await run_planner_case(live, tmp_path, _GRAMMAR, case)
    assert _stages(runs) == _BOTH_STAGES
    for run in runs:
        assert_planner_meaning(run)
    variants = tuple(run.observation() for run in runs)
    for variant in variants:
        for step in variant.steps:
            assert call_writes(step.resources) == {}
            assert step.state.before_json == step.state.after_json
    assert_observed(case_bytes(_GRAMMAR, case, REVISION, variants), _GRAMMAR, case, REVISION, variants)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ("unmarked", "text-marker", "marked-extra"))
async def test_planner_marker_cases_run_only_where_the_wire_has_a_marker(tmp_path: Path, live: RegistrarSnapshot, case: str) -> None:
    runs = await run_planner_case(live, tmp_path, _GRAMMAR, case)
    assert _stages(runs) == _BOTH_STAGES[1::2]
    for run in runs:
        assert_planner_meaning(run)


@pytest.mark.asyncio
async def test_the_planner_refuses_the_marker_on_the_plain_wire(tmp_path: Path, live: RegistrarSnapshot) -> None:
    runs = await run_planner_case(live, tmp_path, _GRAMMAR, "true-marker")
    assert _stages(runs) == _BOTH_STAGES[::2]
    for run in runs:
        assert_planner_meaning(run)


@pytest.mark.asyncio
async def test_observation_names_the_credit_of_each_attempt(tmp_path: Path, live: RegistrarSnapshot) -> None:
    for run in await run_planner_case(live, tmp_path / "repeat", _GRAMMAR, "repeat"):
        first, second = run.observation().steps
        assert first.resources.information == (("expression.grammar",), ("expression.grammar",))
        assert second.resources.information == (("expression.grammar",), ())
    for run in await run_planner_case(live, tmp_path / "array", _GRAMMAR, "array"):
        observed = run.observation()
        (frame,) = observed.steps
        assert frame.resources.information == ((), ()) and not frame.evidence.receipts
        # The planner is asked again. The senior model is not, so that its reply is the end.
        senior = run.surface.carrier is Carrier.SENIOR_HATCH
        assert frame.wire == (TerminalObservation("malformed_response", 0) if senior else None)
        with pytest.raises(ValueError, match="ends the planning at the senior stage, and nowhere else"):
            replace(observed, steps=(replace(frame, wire=None if senior else TerminalObservation("malformed_response", 0)),))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("inspect_prompt_targets", "set_metadata"))
async def test_excluded_tools_are_refused_before_dispatch(tmp_path: Path, live: RegistrarSnapshot, name: str) -> None:
    runs = await run_planner_case(live, tmp_path, ToolId(name), "excluded")
    assert _stages(runs) == _BOTH_STAGES
    for run in runs:
        assert_planner_meaning(run)
        (step,) = run.steps
        assert step.invocation.status is ComposerToolStatus.ARG_ERROR
        assert len(run.attempts) == 2 and case_bytes(ToolId(name), "excluded", REVISION, (run.observation(),))


@pytest.mark.asyncio
async def test_omitted_grammar_is_refused_without_wire_decode(tmp_path: Path, live: RegistrarSnapshot) -> None:
    runs = await run_planner_case(live, tmp_path, _GRAMMAR, "omitted")
    assert _stages(runs) == _BOTH_STAGES
    for run in runs:
        assert_planner_meaning(run)
        (step,) = run.steps
        assert step.invocation.status is ComposerToolStatus.ARG_ERROR
        assert step.wire.strict_stamp is None and step.wire.wire_conformant is None
    flat, strict, *_ = (run.observation() for run in runs)
    case_bytes(_GRAMMAR, "omitted", REVISION, (flat, strict))
    (unstamped,) = strict.steps
    with pytest.raises(ValueError, match="provider step"):
        replace(strict, steps=(replace(unstamped, wire=replace(unstamped.wire, wire_conformant=True)),))


@pytest.mark.asyncio
async def test_g10_planner_next_request_bytes_are_stable_and_sensitive(tmp_path: Path, live: RegistrarSnapshot) -> None:
    flat, strict, *_ = await run_planner_case(live, tmp_path, _GRAMMAR, "read")
    baseline = case_bytes(_GRAMMAR, "read", REVISION, (flat.observation(), strict.observation()))
    repeated = await run_planner_case(live, tmp_path, _GRAMMAR, "read")
    assert_observed(baseline, _GRAMMAR, "read", REVISION, tuple(run.observation() for run in repeated[:2]))
    (step,) = strict.steps
    first, *rest = step.wire.blocks
    changed = replace(step.wire, blocks=(replace(first, text=first.text + " "), *rest))
    mutated = replace(strict, steps=(replace(step, wire=changed),))
    with pytest.raises(AssertionError, match="observation differs"):
        assert_observed(baseline, _GRAMMAR, "read", REVISION, (flat.observation(), mutated.observation()))


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_version", (2, True))
async def test_g11_planner_rebaseline_cannot_bless_wrong_version(tmp_path: Path, live: RegistrarSnapshot, wrong_version: int) -> None:
    flat, strict, *_ = await run_planner_case(live, tmp_path, _GRAMMAR, "read")
    assert_planner_meaning(strict)
    (step,) = strict.steps
    assert step.before.version == 1
    first, *rest = step.wire.blocks
    payload = json.loads(first.text)
    payload["version"] = wrong_version
    canonical = canonical_json(payload)
    invocation = replace(step.invocation, result_canonical=canonical, result_hash=sha256(canonical.encode()).hexdigest())
    wire = replace(step.wire, blocks=(replace(first, text=json.dumps(payload)), *rest))
    changed = replace(strict, steps=(replace(step, wire=wire, invocation=invocation),))
    variants = (flat.observation(), changed.observation())
    rewritten = case_bytes(_GRAMMAR, "read", REVISION, variants)
    assert rewritten != case_bytes(_GRAMMAR, "read", REVISION, (flat.observation(), strict.observation()))
    assert_observed(rewritten, _GRAMMAR, "read", REVISION, variants)
    with pytest.raises(AssertionError):
        assert_planner_meaning(changed)


@pytest.mark.asyncio
async def test_g11_rebaseline_cannot_bless_empty_grammar_or_double_credit(tmp_path: Path, live: RegistrarSnapshot) -> None:
    flat, strict, *_ = await run_planner_case(live, tmp_path, _GRAMMAR, "repeat")
    assert_planner_meaning(strict)
    first, second = strict.steps
    empty = replace(second, actual=replace(second.actual, data={"grammar": ""}))
    changed = replace(strict, steps=(first, empty))
    variants = (flat.observation(), changed.observation())
    rewritten = case_bytes(_GRAMMAR, "repeat", REVISION, variants)
    assert rewritten != case_bytes(_GRAMMAR, "repeat", REVISION, (flat.observation(), strict.observation()))
    assert_observed(rewritten, _GRAMMAR, "repeat", REVISION, variants)
    with pytest.raises(AssertionError):
        assert_planner_meaning(changed)
    initial, repeated, terminal = strict.attempts
    duplicated = replace(repeated, new_information=initial.new_information)
    with pytest.raises(AssertionError):
        assert_planner_meaning(replace(strict, attempts=(initial, duplicated, terminal)))
