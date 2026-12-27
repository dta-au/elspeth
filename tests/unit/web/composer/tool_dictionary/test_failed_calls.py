from __future__ import annotations

import json
from pathlib import Path

import pytest

from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tools._common import ToolResult
from tests.helpers.tool_calls import open_call
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.tool_dictionary import reference_cases
from tests.unit.web.composer.tool_dictionary.approval_cases import run_waiting_case
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS
from tests.unit.web.composer.tool_dictionary.drafts import complete, draft_of
from tests.unit.web.composer.tool_dictionary.evidence import answer
from tests.unit.web.composer.tool_dictionary.observations import check_capture, check_invocation
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import (
    AdmissionMode,
    Carrier,
    EntryPath,
    ObservationRef,
    Reach,
    RegistrarSnapshot,
    ToolId,
    eligibility_for,
)

_DIRECT = ("direct.default", "direct.schema-raising", "direct.schema-returning", "direct.audited")


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.asyncio
async def test_real_refusals_and_a_failed_call(live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inspect = ToolId("inspect_prompt_targets")
    first = reference_cases.run_direct_case(live, inspect, "missing")[0]
    assert first.admitted is not None and isinstance(first.actual, ToolResult) and first.actual.success is False
    assert [error.error_code for error in first.actual.validation.errors] == ["node_not_found"]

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
    _assert_no_service(call)

    waiting = await run_waiting_case(live, tmp_path, moved=False)
    assert len(waiting) == 2
    for turn in waiting:
        refused = turn.steps[1]
        assert refused.admitted_arguments_json is None
        assert answer(refused)["validation"]["errors"][0]["error_code"] == "approval_proposal_pending"


def _assert_no_service(call: reference_cases.DirectExecution) -> None:
    assert not call.binding_reached and call.admitted is None, call.ref
    assert isinstance(call.actual, ToolResult) and call.actual.success is False
    assert call.actual.validation.errors[0].error_code == "secret_context_unavailable"
    assert call.before == call.after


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
            _assert_no_service(call)
            observations.append(call.observation())
        assert tuple(run.ref.variant_id for run in observations) == _DIRECT, name


def test_an_exception_after_admission_cannot_prove_a_refusal_before_the_tool(
    live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = ToolId("report_composer_bug")
    # Each field fits. The handler raises when the combined report exceeds the byte limit.
    report = {"summary": "Report", "expected_behavior": "界" * 3000, "observed_behavior": "界" * 3000}
    monkeypatch.setitem(INPUTS, (tool.value, "large"), json.dumps(report))
    calls = reference_cases.run_direct_case(live, tool, "large")
    assert tuple(call.ref.variant_id for call in calls) == _DIRECT
    for call in calls:
        assert call.admitted is not None and json.loads(call.admitted) == report
        assert isinstance(call.actual, ToolArgumentError) and call.actual.code == "semantic_rule"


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
