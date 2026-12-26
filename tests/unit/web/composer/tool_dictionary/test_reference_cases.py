"""Direct reference controls. Local byte comparisons do not approve a fixture."""

from __future__ import annotations

from dataclasses import replace

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import AdmissionMode, Carrier
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tools._common import ToolResult
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, REFUSALS
from tests.unit.web.composer.tool_dictionary.observations import REVISION, assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.reference_cases import assert_direct_meaning, run_direct_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.parametrize(
    ("name", "case"),
    (
        *(("set_metadata", case) for case in (*EDITS, *REFUSALS)),
        ("inspect_prompt_targets", "multipart"),
        ("inspect_prompt_targets", "missing"),
        ("inspect_prompt_targets", "extra"),
        ("get_expression_grammar", "read"),
        ("get_expression_grammar", "extra"),
        ("get_expression_grammar", "array"),
        ("get_expression_grammar", "repeat"),
    ),
)
def test_direct_reference_meaning_and_repeatable_capture(live: RegistrarSnapshot, name: str, case: str) -> None:
    tool = ToolId(name)
    first = run_direct_case(live, tool, case)
    assert tuple(run.surface.admission for run in first) == (
        AdmissionMode.DEFAULT,
        AdmissionMode.SCHEMA_RAISING,
        AdmissionMode.SCHEMA_RETURNING,
        AdmissionMode.ADAPTER,
    )
    assert [run.surface.carrier for run in first] == [Carrier.DIRECT] * 3 + [Carrier.AUDITED]
    for run in first:
        assert_direct_meaning(run)
    observations = tuple(run.observation() for run in first)
    assert tuple(item.ref.variant_id for item in observations) == (
        "direct.default",
        "direct.schema-raising",
        "direct.schema-returning",
        "direct.audited",
    )
    baseline = case_bytes(tool, case, REVISION, observations)
    repeated = run_direct_case(live, tool, case)
    assert_observed(baseline, tool, case, REVISION, tuple(run.observation() for run in repeated))


def test_audited_direct_call_records_its_own_arguments_and_outcome(live: RegistrarSnapshot) -> None:
    tool = ToolId("get_expression_grammar")
    read, refused = (run_direct_case(live, tool, case)[-1] for case in ("read", "extra"))
    for run, other in ((read, refused), (refused, read)):
        assert_direct_meaning(run)
        assert run.invocation is not None and other.invocation is not None
        for changed in (
            replace(run, invocation=None),
            replace(run, invocation=other.invocation),
            replace(run, invocation=replace(run.invocation, cache_hit=True)),
            replace(run, invocation=replace(run.invocation, tool_call_id="another-call")),
        ):
            with pytest.raises(AssertionError):
                assert_direct_meaning(changed)


def test_g10_changed_captured_bytes_fail_independently_of_meaning(live: RegistrarSnapshot) -> None:
    tool = ToolId("get_expression_grammar")
    runs = run_direct_case(live, tool, "read")
    variants = tuple(run.observation() for run in runs)
    baseline = case_bytes(tool, "read", REVISION, variants)
    step = variants[0].steps[0]
    changed = replace(variants[0], steps=(replace(step, received_arguments_json=step.received_arguments_json + " "),))
    with pytest.raises(AssertionError, match="observation differs"):
        assert_observed(baseline, tool, "read", REVISION, (changed, *variants[1:]))
    assert_direct_meaning(runs[0])


@pytest.mark.parametrize(
    ("name", "case", "mutation"),
    (
        ("set_metadata", "rename", "false-version"),
        ("set_metadata", "rename", "ineffective-edit"),
        ("set_metadata", "extra", "refusal-mutated-state"),
        ("inspect_prompt_targets", "multipart", "wrong-target"),
        ("inspect_prompt_targets", "missing", "false-success"),
        ("get_expression_grammar", "read", "empty-grammar"),
    ),
)
def test_g11_rebaselining_cannot_redefine_meaning(live: RegistrarSnapshot, name: str, case: str, mutation: str) -> None:
    tool = ToolId(name)
    runs = run_direct_case(live, tool, case)
    index = 2 if mutation == "refusal-mutated-state" else 0
    run = runs[index]
    assert_direct_meaning(run)
    result = run.actual
    assert type(result) is ToolResult
    if mutation == "false-version":
        changed = replace(result, updated_state=replace(result.updated_state, version=run.before.version))
    elif mutation == "ineffective-edit":
        changed = replace(result, updated_state=replace(result.updated_state, metadata=run.before.metadata))
    elif mutation == "refusal-mutated-state":
        changed = replace(result, updated_state=run.before.with_metadata({"name": "Changed despite refusal"}))
    elif mutation == "wrong-target":
        data = deep_thaw(result.data)
        data["targets"][0]["target"]["node_id"] = "not_the_inspected_node"
        changed = replace(result, data=data)
    elif mutation == "false-success":
        changed = replace(result, success=True)
    else:
        changed = replace(result, data={"grammar": ""})
    altered = replace(run, actual=changed)
    variants = tuple((altered if i == index else original).observation() for i, original in enumerate(runs))
    rewritten = case_bytes(tool, case, REVISION, variants)
    assert rewritten != case_bytes(tool, case, REVISION, tuple(original.observation() for original in runs))
    assert_observed(rewritten, tool, case, REVISION, variants)
    with pytest.raises(AssertionError):
        assert_direct_meaning(altered)
