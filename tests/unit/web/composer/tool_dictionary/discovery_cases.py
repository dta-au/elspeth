"""Standalone Python discovery through one frozen request context per sequence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import (
    ComposerToolInvocation,
    SchemaViolation,
    SchemaViolationCode,
    ToolArgumentErrorCategory,
)
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttempt
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Reach, SurfaceCapability, SurfaceKey, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.composer.tools.declarations import ToolEffects
from tests.helpers.tool_calls import execute_discovery_tool_with_context, open_call
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS as _INPUTS
from tests.unit.web.composer.tool_dictionary.drafts import draft_of
from tests.unit.web.composer.tool_dictionary.observations import VariantObservation, check_capture, made
from tests.unit.web.composer.tool_dictionary.reference_cases import _REVISION, DirectExecution, assert_direct_meaning

_DISCOVERY_INPUTS = {
    **_INPUTS,
    ("inspect_prompt_targets", "empty"): "{}",
    ("inspect_prompt_targets", "malformed"): '{"node_id":42}',
}
_VIOLATIONS = {
    "extra": SchemaViolation((), SchemaViolationCode.UNEXPECTED),
    "array": SchemaViolation((), SchemaViolationCode.INVALID_TYPE),
    "empty": SchemaViolation(("node_id",), SchemaViolationCode.MISSING),
    "malformed": SchemaViolation(("node_id",), SchemaViolationCode.INVALID_TYPE),
}


def _execute(ref: ObservationRef, surface: SurfaceKey, before: CompositionState, request: ToolContext) -> DirectExecution:
    name = ref.tool.value
    raw = _DISCOVERY_INPUTS[name, ref.case_id]
    original = ToolArgumentBinding.admit
    calls: list[ReceivedToolArguments] = []
    admissions: list[str] = []

    def observe(
        self: ToolArgumentBinding,
        tool_name: str,
        received: ReceivedToolArguments,
        state: CompositionState,
        context: ToolContext,
        *,
        default_effects: ToolEffects,
    ) -> BoundToolCall:
        assert self is _DECLARATIONS_BY_NAME[name].binding and tool_name == name
        assert state is before and context is request and deep_thaw(received.value) == json.loads(raw)
        calls.append(received)
        bound = original(self, tool_name, received, state, context, default_effects=default_effects)
        assert bound.tool_name == name and bound.effects == ToolEffects()
        assert bound.arguments is not None and type(bound.arguments) is self.model
        admissions.append(bound.arguments.model_dump_json(exclude_unset=True))
        return bound

    actual: ToolResult | ToolArgumentError
    # The call gets the draft itself. What it was before the call is kept beside it.
    prior = CompositionState.from_dict(before.to_dict())
    capture = open_call(name, before, request)
    assert prior == before
    with (
        pytest.MonkeyPatch.context() as observer,
        made(ComposerToolInvocation) as records,
        made(ComposerPlannerAttempt) as attempts,
    ):
        observer.setattr(ToolArgumentBinding, "admit", observe)
        try:
            actual = execute_discovery_tool_with_context(name, ReceivedToolArguments(json.loads(raw)), before, request, admission=capture)
        except ToolArgumentError as error:
            actual = error
    assert not records and not attempts and len(calls) <= 1
    after = actual.updated_state if type(actual) is ToolResult else before
    admitted = admissions[0] if admissions else None
    if type(actual) is ToolResult:
        check_capture(capture, admitted)
    fields = tuple(json.loads(admitted)) if admitted is not None else ()
    return DirectExecution(ref, surface, prior, after, actual, raw, bool(calls), admitted, fields, ref.variant_id)


def run_discovery_case(snapshot: RegistrarSnapshot, tool: ToolId, case_id: str, data_dir: Path) -> tuple[DirectExecution, ...]:
    name = tool.value
    if (name, case_id) not in _DISCOVERY_INPUTS:
        raise ValueError(f"unknown discovery case: {name}/{case_id}")
    (row,) = (
        row
        for row in eligibility_for(snapshot, name).rows
        if row.surface.member.path is EntryPath.DISCOVERY and row.capability is SurfaceCapability.CALLABLE
    )
    assert row.reach is (Reach.EXCLUDED if name == "set_metadata" else Reach.ELIGIBLE)
    before = draft_of(case_id, "discovery")
    request = _context(current_state_id=_REVISION, data_dir=str(data_dir))
    first = _execute(ObservationRef(tool, case_id, "discovery"), row.surface, before, request)
    if name == "set_metadata" or case_id in ("multipart", "read"):
        return (first,)
    if case_id == "repeat":
        return first, _execute(ObservationRef(tool, case_id, "discovery.again"), row.surface, before, request)
    repair = "multipart" if name == "inspect_prompt_targets" else "read"
    return first, _execute(ObservationRef(tool, repair, "discovery.repair"), row.surface, before, request)


def discovery_observation(runs: tuple[DirectExecution, ...]) -> VariantObservation:
    return VariantObservation(runs[0].ref, runs[0].surface, tuple(run.observation().steps[0] for run in runs))


def assert_discovery_meaning(runs: tuple[DirectExecution, ...]) -> None:
    """Check refusals before binding and admitted reads against independent Python expectations."""
    first = runs[0]
    name, case = first.ref.tool.value, first.ref.case_id
    assert first.received == _DISCOVERY_INPUTS[name, case]
    if name == "set_metadata" or case in _VIOLATIONS:
        assert not first.binding_reached and first.admitted is None and not first.meaningful_fields
        error = first.actual
        assert type(error) is ToolArgumentError
        if name == "set_metadata":
            assert len(runs) == 1 and not error.schema_violations
            assert error.code == "discovery_only" and error.category is ToolArgumentErrorCategory.DISCOVERY_ONLY
            return
        assert error.code == "schema_validation" and error.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        expected = (
            SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=True)
            if case == "extra" and name == "get_expression_grammar"
            else _VIOLATIONS[case]
        )
        assert error.schema_violations == (expected,)
    else:
        assert_direct_meaning(first)
        if case == "repeat":
            _, second = runs
            assert second.received == first.received and second.binding_reached
            assert_direct_meaning(second)
            return
        if case != "missing":
            assert len(runs) == 1
            return
    _, corrected = runs
    expected = "multipart" if name == "inspect_prompt_targets" else "read"
    assert corrected.ref == ObservationRef(first.ref.tool, expected, "discovery.repair")
    assert corrected.surface == first.surface and corrected.before == first.after
    assert_direct_meaning(corrected)
