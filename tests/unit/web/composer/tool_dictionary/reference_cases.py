"""Direct execution of reference cases, with independent checks over the actual Python products."""

from __future__ import annotations

import json
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest

from elspeth.contracts.composer_audit import (
    ComposerToolInvocation,
    ComposerToolStatus,
    SchemaViolation,
    SchemaViolationCode,
    ToolArgumentErrorCategory,
)
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttempt
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.core.expression_parser import ExpressionParser
from elspeth.web.composer import audit
from elspeth.web.composer.call_arguments import CustodySafeArguments, NonObjectCallArguments
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import AdmissionMode, Carrier, EntryPath, SurfaceKey, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import InventoryRecord, ObservationRef
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.composer.tools.declarations import ToolEffects
from tests.helpers.tool_calls import execute_tool, open_call
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS as _INPUTS
from tests.unit.web.composer.tool_dictionary.drafts import draft_of
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, REFUSALS
from tests.unit.web.composer.tool_dictionary.observations import (
    EvidenceObservation,
    Missing,
    Receipt,
    ResourceObservation,
    VariantObservation,
    capture_step,
    check_capture,
    check_invocation,
    made,
)

_REVISION = "inspection-revision"


@dataclass(frozen=True, slots=True)
class DirectExecution:
    """``after`` is the draft that the caller holds when the call is over: the returned one, or the one that was passed."""

    ref: ObservationRef
    surface: SurfaceKey
    before: CompositionState
    after: CompositionState
    actual: ToolResult | ToolArgumentError
    received: str
    binding_reached: bool
    admitted: str | None
    meaningful_fields: tuple[str, ...]
    call_id: str
    invocation: ComposerToolInvocation | None = None

    def observation(self) -> VariantObservation:
        # ``_execute`` holds that a plain call makes neither a record of itself nor one of a planner's attempt.
        evidence = EvidenceObservation(Missing.ABSENT, Missing.ABSENT)
        if self.invocation is not None:
            row = self.invocation
            assert row.result_canonical is not None and row.result_hash is not None
            evidence = EvidenceObservation(
                Receipt(row.arguments_canonical, row.arguments_hash, row),
                Receipt(row.result_canonical, row.result_hash, row),
            )
        step = capture_step(
            call_id=self.call_id,
            actual=self.actual,
            before=self.before,
            after=self.after,
            received_arguments_json=self.received,
            admitted_arguments_json=self.admitted,
            meaningful_fields=self.meaningful_fields,
            wire=None,
            # A Python call gets no session store, so that there is nothing to count.
            resources=ResourceObservation(Missing.NOT_MEASURED, Missing.NOT_MEASURED, Missing.ABSENT, Missing.ABSENT),
            evidence=evidence,
        )
        return VariantObservation(self.ref, self.surface, (step,))


def _settle[T](call: Coroutine[Any, Any, T]) -> T:
    """Finish an envelope that awaits only a synchronous tool. A real suspension would be an error here."""
    try:
        call.send(None)
    except StopIteration as done:
        value: T = done.value
        return value
    call.close()
    raise AssertionError("the audited call suspended")


def _audited(
    name: str, arguments: Any, call_id: str, version: int, admission: AdmissionCapture, run: Callable[[], ToolResult]
) -> tuple[ToolResult | ToolArgumentError, ComposerToolInvocation]:
    """Run one call inside the envelope that every audited owner opens. Both share the one admission."""
    recorder = audit.BufferingRecorder()
    recorded = CustodySafeArguments.of_call(name, arguments) if type(arguments) is dict else NonObjectCallArguments(arguments)
    outcome: ToolResult | ToolArgumentError

    async def dispatch() -> ToolResult:
        return run()

    async def envelope() -> ToolResult:
        done = await audit.dispatch_with_audit(
            recorder=recorder,
            audit=audit.begin_dispatch(call_id, name, recorded, version_before=version, actor="direct-audited", admission=admission),
            do_dispatch=dispatch,
            version_after_provider=lambda result: result.updated_state.version,
            arg_error_payload_factory=lambda error: arg_error_payload(error, name),
        )
        result: ToolResult = done.result
        return result

    ticks = count(0, 1_000_000)
    with pytest.MonkeyPatch.context() as clock:
        clock.setattr(audit, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 1, 1, tzinfo=UTC).astimezone(tz)))
        clock.setattr(audit, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks)))
        try:
            outcome = _settle(envelope())
        except ToolArgumentError as error:
            outcome = error
    (invocation,) = recorder.invocations
    return outcome, invocation


def _execute(ref: ObservationRef, surface: SurfaceKey, before: CompositionState, context: ToolContext, call_id: str) -> DirectExecution:
    name = ref.tool.value
    received = _INPUTS[name, ref.case_id]
    arguments = json.loads(received)
    # The call gets the draft itself. What it was before the call is kept beside it.
    passed, before = before, CompositionState.from_dict(before.to_dict())
    assert passed == before
    original = ToolArgumentBinding.admit
    binding = _DECLARATIONS_BY_NAME[name].binding
    calls: list[ReceivedToolArguments] = []
    admissions: list[BoundToolCall] = []

    def observe(
        self: ToolArgumentBinding,
        tool_name: str,
        received: ReceivedToolArguments,
        state: CompositionState,
        context: ToolContext,
        *,
        default_effects: ToolEffects,
    ) -> BoundToolCall:
        assert self is binding and tool_name == name
        calls.append(received)
        bound = original(self, tool_name, received, state, context, default_effects=default_effects)
        admissions.append(bound)
        return bound

    admission = open_call(name, passed, context)

    def run() -> ToolResult:
        return execute_tool(
            name,
            ReceivedToolArguments(arguments),
            passed,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            current_state_id=context.current_state_id,
            validate_arguments=surface.admission is not AdmissionMode.DEFAULT,
            raise_schema_argument_errors=surface.admission in (AdmissionMode.SCHEMA_RAISING, AdmissionMode.ADAPTER),
            admission=admission,
        )

    actual: ToolResult | ToolArgumentError
    invocation: ComposerToolInvocation | None = None
    with (
        pytest.MonkeyPatch.context() as observer,
        made(ComposerToolInvocation) as records,
        made(ComposerPlannerAttempt) as attempts,
    ):
        observer.setattr(ToolArgumentBinding, "admit", observe)
        if surface.carrier is Carrier.AUDITED:
            actual, invocation = _audited(name, arguments, call_id, before.version, admission, run)
        else:
            try:
                actual = run()
            except ToolArgumentError as error:
                actual = error
    assert records == ([] if invocation is None else [invocation]) and not attempts
    assert len(calls) <= 1
    if calls:
        assert deep_thaw(calls[0].value) == json.loads(received)
    admitted = None
    supplied: tuple[str, ...] = ()
    if admissions and admissions[0].arguments is not None:
        model = admissions[0].arguments
        assert type(model) is binding.model
        admitted = model.model_dump_json(exclude_unset=True)
        values = json.loads(admitted)
        supplied = tuple(values["patch"] if name == "set_metadata" else values)
    if type(actual) is ToolResult:
        check_capture(admission, admitted)
    if invocation is not None:
        check_invocation(invocation, admitted)
    after = actual.updated_state if type(actual) is ToolResult else passed
    return DirectExecution(ref, surface, before, after, actual, received, bool(calls), admitted, supplied, call_id, invocation)


def run_direct_case(
    snapshot: RegistrarSnapshot, tool: ToolId, case_id: str, *, again: bool = False, draft: CompositionState | None = None
) -> tuple[DirectExecution, ...]:
    """Run one case on the three argument modes and in the audit envelope. ``again`` only names a second call.

    ``draft`` is the one that another recorder compares its own call with. Else each mode has the draft that is due to it.
    """
    name = tool.value
    if (name, case_id) not in _INPUTS:
        raise ValueError(f"unknown direct case: {name}/{case_id}")
    record = InventoryRecord(
        tool, snapshot.origins()[name], dict(snapshot.declared_kinds)[name], (), eligibility_for(snapshot, name).members
    )
    context = _context(current_state_id=_REVISION)
    runs = []
    for fact in surface_facts(snapshot, record):
        surface = fact.surface
        if surface.member.path is EntryPath.DIRECT:
            variant = "direct.audited" if surface.carrier is Carrier.AUDITED else f"direct.{surface.admission.value}"
            call_id = f"{variant}.again" if again else variant
            before = draft_of(case_id, variant) if draft is None else draft
            if again and name == "set_metadata":
                # A write leaves another draft behind, and the second call has to meet that one.
                before = replace(before, version=before.version + 1, metadata=EDITS[case_id].applied(before.metadata))
            runs.append(_execute(ObservationRef(tool, case_id, variant), surface, before, context, call_id))
    return tuple(runs)


def direct_observations(rounds: tuple[tuple[DirectExecution, ...], ...]) -> tuple[VariantObservation, ...]:
    """Join the calls that one surface answered in turn."""
    return tuple(
        VariantObservation(calls[0].ref, calls[0].surface, tuple(call.observation().steps[0] for call in calls))
        for calls in zip(*rounds, strict=True)
    )


def _assert_unread(run: DirectExecution) -> None:
    """Arguments that break the schema at the root. The tool never sees them."""
    name = run.ref.tool.value
    extra = run.ref.case_id == "extra"
    mode = run.surface.admission
    result = run.actual
    assert not run.binding_reached
    assert run.admitted is None and not run.meaningful_fields
    if mode is not AdmissionMode.SCHEMA_RETURNING:
        assert type(result) is ToolArgumentError
        assert result.code == "schema_validation" and result.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        violation = (
            SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=name != "inspect_prompt_targets")
            if extra
            else SchemaViolation((), SchemaViolationCode.INVALID_TYPE)
        )
        assert result.schema_violations == (violation,)
    else:
        assert type(result) is ToolResult and result.success is False
        assert result.updated_state == run.before and result.affected_nodes == ()
        assert result.argument_error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        (first,) = result.validation.errors
        assert first.error_code == "schema_validation"
        assert first.message == f"Tool '{name}' arguments do not match the declared schema."
        expected: dict[str, object] = {
            "success": False,
            "error_code": "schema_validation",
            "error": first.message,
            "validation_errors": [
                {"loc": [], "msg": "Unexpected value", "type": "unexpected"}
                if extra
                else {"loc": [], "msg": "Value has invalid type", "type": "invalid_type"}
            ],
        }
        if extra and name == "get_expression_grammar":
            expected["repair_instruction"] = "This tool takes no arguments. Call it with {}."
        assert deep_thaw(result.data) == expected


def _assert_metadata(run: DirectExecution) -> None:
    """Hold an edit or a refusal to the table that says what each case has to do."""
    result = run.actual
    if run.ref.case_id in EDITS:
        edit = EDITS[run.ref.case_id]
        assert run.binding_reached and run.admitted is not None
        assert json.loads(run.admitted) == json.loads(run.received)
        assert type(result) is ToolResult and result.success is True and run.meaningful_fields == edit.supplied
        assert result.updated_state == replace(run.before, version=run.before.version + 1, metadata=edit.applied(run.before.metadata))
        assert deep_thaw(result.data) == edit.receipt(run.before.metadata)
        return
    refused = REFUSALS[run.ref.case_id]
    # The schema decides before the tool's own model. Only a blank name gets as far as the model.
    assert run.binding_reached is (refused.category is ToolArgumentErrorCategory.MODEL_VALIDATION)
    assert run.admitted is None and not run.meaningful_fields
    if type(result) is ToolArgumentError:
        assert result.code == refused.code and result.category is refused.category
        assert result.schema_violations == (refused.schema_violation,)
        assert arg_error_payload(result, run.ref.tool.value) == refused.body()
        return
    assert run.surface.admission is AdmissionMode.SCHEMA_RETURNING and not run.binding_reached
    assert type(result) is ToolResult and result.success is False
    assert result.updated_state == run.before and result.affected_nodes == ()
    assert result.argument_error_category is refused.category
    (first,) = result.validation.errors
    assert (first.error_code, first.message) == (refused.code, refused.error)
    assert deep_thaw(result.data) == refused.body()


def _assert_inspection(run: DirectExecution, result: ToolResult) -> None:
    assert result.updated_state == run.before and result.affected_nodes == ()
    assert run.meaningful_fields == ("node_id",)
    if run.ref.case_id == "missing":
        assert result.success is False and result.data is None
        assert result.validation.errors[0].error_code == "node_not_found"
        return
    assert result.success is True
    node = next(node for node in run.before.nodes if node.id == "code_themes")
    expected = []
    for address, text in (
        ({"kind": "node_option", "option": "system_prompt"}, node.options["system_prompt"]),
        *(
            ({"kind": "prompt_part", "part_index": index}, part["text"])
            for index, part in enumerate(node.options["prompt_template_parts"])
            if part["kind"] == "text"
        ),
    ):
        raw = text.encode("utf-8")
        expected.append(
            {
                "target": {"node_id": node.id, **address},
                "length_chars": len(text),
                "size_bytes": len(raw),
                "sha256": sha256(raw).hexdigest(),
            }
        )
    assert any(item["length_chars"] != item["size_bytes"] for item in expected)
    assert deep_thaw(result.data) == {"state_id": _REVISION, "targets": expected}


def _assert_audited(run: DirectExecution) -> None:
    """The envelope records the received arguments and exactly the outcome of the call."""
    row = run.invocation
    if run.surface.carrier is not Carrier.AUDITED:
        assert row is None
        return
    assert row is not None and row.tool_call_id == run.call_id and row.tool_name == run.ref.tool.value
    received = json.loads(run.received)
    assert row.arguments_canonical == canonical_json(received if type(received) is dict else {"_decoded_non_object": received})
    assert row.version_before == run.before.version and row.cache_hit is False
    assert row.result_canonical is not None
    if type(run.actual) is ToolArgumentError:
        assert row.status is ComposerToolStatus.ARG_ERROR and row.version_after is None
        assert row.error_category is run.actual.category
        assert json.loads(row.result_canonical) == arg_error_payload(run.actual, row.tool_name)
        return
    assert type(run.actual) is ToolResult
    assert row.status is (ComposerToolStatus.SUCCESS if run.actual.success else ComposerToolStatus.FAILED)
    assert row.version_after == run.actual.updated_state.version
    assert row.result_canonical == canonical_json(run.actual.to_dict())


def assert_direct_meaning(run: DirectExecution) -> None:
    """Check admitted values, state and the returned Python product without reading a capture."""
    name, case = run.ref.tool.value, run.ref.case_id
    assert run.received == _INPUTS[name, case]
    _assert_audited(run)
    if name == "set_metadata":
        _assert_metadata(run)
        return
    if case in ("extra", "array"):
        _assert_unread(run)
        return
    assert run.binding_reached and run.admitted is not None
    assert json.loads(run.admitted) == json.loads(run.received)
    result = run.actual
    assert type(result) is ToolResult
    if name == "inspect_prompt_targets":
        _assert_inspection(run, result)
    else:
        assert name == "get_expression_grammar" and not run.meaningful_fields
        assert result.success is True and result.updated_state == run.before and result.affected_nodes == ()
        data = deep_thaw(result.data)
        assert type(data) is dict and set(data) == {"grammar"} and type(data["grammar"]) is str
        example = "row['confidence'] >= 0.85"
        assert example in data["grammar"].split("Examples:")[-1].split("Forbidden:")[0]
        expression = ExpressionParser(example)
        assert expression.evaluate({"confidence": 0.85}) is True
        assert expression.evaluate({"confidence": 0.84}) is False
