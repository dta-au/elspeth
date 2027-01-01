"""Web reference controls exercise live tool offers and a scripted provider."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.protocol import ToolArgumentError
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, REFUSALS
from tests.unit.web.composer.tool_dictionary.observations import REVISION, assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.session_store import call_writes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import RegistrarSnapshot, ToolId
from tests.unit.web.composer.tool_dictionary.web_cases import assert_web_meaning, run_web_case


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "case"),
    (
        *(("set_metadata", case) for case in (*EDITS, *REFUSALS)),
        ("set_metadata", "root-repair"),
        ("inspect_prompt_targets", "multipart"),
        ("inspect_prompt_targets", "missing"),
        ("inspect_prompt_targets", "extra"),
        ("inspect_prompt_targets", "root-repair"),
        ("get_expression_grammar", "read"),
        ("get_expression_grammar", "extra"),
        ("get_expression_grammar", "root-repair"),
        ("get_expression_grammar", "repeat"),
        ("get_expression_grammar", "array"),
    ),
)
async def test_web_reference_meaning_and_wire(live: RegistrarSnapshot, name: str, case: str) -> None:
    tool = ToolId(name)
    runs = await run_web_case(live, tool, case)
    # Null is a wrong value only where the model reads the tool's own schema. The strict wire uses it for a field left alone.
    dialects = (ToolContractDialect.NONE,) if case.startswith("null-") else (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT)
    assert tuple(run.surface.member.dialect for run in runs) == dialects
    for run in runs:
        assert_web_meaning(run)
        edits = 0
        for step in run.steps:
            if step.invocation.status is not ComposerToolStatus.SUCCESS:
                assert call_writes(step.resources) == {"composition_rejection_events": 1}
            elif name == "set_metadata":
                expected = {"composition_states": 1, "sessions.current_state_id": 0}
                if step.before.outputs and not edits:
                    expected["approvals"] = 0
                assert call_writes(step.resources) == expected
                edits += 1
            else:
                assert call_writes(step.resources) == {}
    variants = tuple(run.observation() for run in runs)
    captured = case_bytes(tool, case, REVISION, variants)
    assert_observed(captured, tool, case, REVISION, variants)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ("unmarked", "text-marker", "marked-extra"))
async def test_web_marker_cases_run_only_where_the_wire_has_a_marker(live: RegistrarSnapshot, case: str) -> None:
    (run,) = await run_web_case(live, ToolId("get_expression_grammar"), case)
    assert run.surface.member.dialect is ToolContractDialect.OPENAI_STRICT
    assert_web_meaning(run)
    (step,) = run.steps
    assert call_writes(step.resources) == {"composition_rejection_events": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "dialects"),
    (("false-marker", (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT)), ("true-marker", (ToolContractDialect.NONE,))),
)
async def test_the_marker_is_an_argument_too_many_on_the_plain_wire(
    live: RegistrarSnapshot, case: str, dialects: tuple[ToolContractDialect, ...]
) -> None:
    runs = await run_web_case(live, ToolId("get_expression_grammar"), case)
    assert tuple(run.surface.member.dialect for run in runs) == dialects
    for run in runs:
        assert_web_meaning(run)
        assert all(type(step.actual) is ToolArgumentError for step in run.steps)
        for step in run.steps:
            assert call_writes(step.resources) == {"composition_rejection_events": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "same"), (("field-left-out", "rename"), ("name-left-out", "describe")))
async def test_a_strict_call_that_leaves_a_field_out_runs_and_is_recorded_as_not_conformant(
    live: RegistrarSnapshot, case: str, same: str
) -> None:
    """The tool's own schema decides whether a call runs. The check of the wire form is evidence."""
    tool = ToolId("set_metadata")
    (left_out,) = await run_web_case(live, tool, case)
    _, named = await run_web_case(live, tool, same)
    for run in (left_out, named):
        assert_web_meaning(run)
    (step,), (whole,) = left_out.steps, named.steps
    assert step.admitted == whole.admitted and step.after.metadata == whole.after.metadata
    assert (step.wire.wire_conformant, whole.wire.wire_conformant) == (False, True)
    _, missing = await run_web_case(live, tool, "no-patch")
    assert_web_meaning(missing)
    (refused,) = missing.steps
    assert type(refused.actual) is ToolArgumentError and refused.wire.wire_conformant is False
    for changed in (replace(step, wire=replace(step.wire, wire_conformant=True)), replace(step, after=step.before)):
        with pytest.raises(AssertionError):
            assert_web_meaning(replace(left_out, steps=(changed,)))


@pytest.mark.asyncio
async def test_g11_web_cache_hit_and_refused_frame_keep_their_meaning(live: RegistrarSnapshot) -> None:
    tool = ToolId("get_expression_grammar")
    repeated = (await run_web_case(live, tool, "repeat"))[0]
    first, second = repeated.steps
    assert json.loads(second.wire.blocks[0].text) == json.loads(first.wire.blocks[0].text)
    uncached = replace(second, invocation=replace(second.invocation, cache_hit=False))
    refused = (await run_web_case(live, tool, "array"))[0]
    (frame,) = refused.steps
    for run, changed in (
        (repeated, (first, uncached)),
        (repeated, (replace(first, invocation=replace(first.invocation, cache_hit=True)), second)),
        (refused, (replace(frame, actual=replace(frame.actual, code="schema_shape")),)),
        (refused, (replace(frame, after=first.before.with_metadata({"name": "Changed"})),)),
    ):
        assert_web_meaning(run)
        with pytest.raises(AssertionError):
            assert_web_meaning(replace(run, steps=changed))


@pytest.mark.asyncio
async def test_g10_web_rejects_whitespace_change_in_next_request(live: RegistrarSnapshot) -> None:
    tool = ToolId("get_expression_grammar")
    flat, strict = await run_web_case(live, tool, "read")
    variants = (flat.observation(), strict.observation())
    baseline = case_bytes(tool, "read", REVISION, variants)
    repeated = await run_web_case(live, tool, "read")
    assert_observed(baseline, tool, "read", REVISION, tuple(run.observation() for run in repeated))
    first, *rest = strict.steps[0].wire.blocks
    assert first.role == "tool"
    wire = replace(strict.steps[0].wire, blocks=(replace(first, text=first.text + " "), *rest))
    changed = replace(strict, steps=(replace(strict.steps[0], wire=wire),))
    with pytest.raises(AssertionError, match="observation differs"):
        assert_observed(baseline, tool, "read", REVISION, (variants[0], changed.observation()))


@pytest.mark.asyncio
async def test_g11_web_rebaselining_cannot_bless_ineffective_repair(live: RegistrarSnapshot) -> None:
    tool = ToolId("set_metadata")
    flat, strict = await run_web_case(live, tool, "root-repair")
    assert_web_meaning(strict)
    refused, repaired = strict.steps
    changed = replace(strict, steps=(refused, replace(repaired, after=refused.before)))
    variants = (flat.observation(), changed.observation())
    rewritten = case_bytes(tool, "root-repair", REVISION, variants)
    assert rewritten != case_bytes(tool, "root-repair", REVISION, (flat.observation(), strict.observation()))
    assert_observed(rewritten, tool, "root-repair", REVISION, variants)
    with pytest.raises(AssertionError):
        assert_web_meaning(changed)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "case"), (("set_metadata", "rename"), ("inspect_prompt_targets", "missing")))
async def test_g11_web_rebaseline_cannot_bless_wrong_version(live: RegistrarSnapshot, name: str, case: str) -> None:
    tool = ToolId(name)
    flat, strict = await run_web_case(live, tool, case)
    assert_web_meaning(strict)
    (step,) = strict.steps
    first, *rest = step.wire.blocks
    payload = json.loads(first.text)
    payload["version"] = step.before.version if case == "rename" else step.after.version + 1
    assert payload["version"] != step.after.version
    wire = replace(step.wire, blocks=(replace(first, text=json.dumps(payload)), *rest))
    changed = replace(strict, steps=(replace(step, wire=wire),))
    variants = (flat.observation(), changed.observation())
    rewritten = case_bytes(tool, case, REVISION, variants)
    assert rewritten != case_bytes(tool, case, REVISION, (flat.observation(), strict.observation()))
    assert_observed(rewritten, tool, case, REVISION, variants)
    with pytest.raises(AssertionError):
        assert_web_meaning(changed)


@pytest.mark.asyncio
async def test_web_reload_must_match_the_actual_dispatch(live: RegistrarSnapshot) -> None:
    flat, strict = await run_web_case(live, ToolId("set_metadata"), "root-repair")
    for run in (flat, strict):
        refused, repaired = run.steps
        repaired.check_reload()
        mismatches = [
            replace(repaired.stored, result=refused.stored.result),
            replace(repaired.stored, arguments=refused.stored.arguments),
        ]
        if run is flat:
            mismatches.append(replace(repaired.stored, wire_arguments=refused.stored.wire_arguments))
        for wrong in mismatches:
            with pytest.raises(AssertionError):
                replace(repaired, stored=wrong).observation()
