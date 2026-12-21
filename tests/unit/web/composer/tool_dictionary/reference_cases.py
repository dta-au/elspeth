"""Direct execution of reference cases, with independent checks over the actual Python products."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from hashlib import sha256

import pytest

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.expression_parser import ExpressionParser
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import AdmissionMode, Carrier, EntryPath, SurfaceKey, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import InventoryRecord, ObservationRef
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._dispatch import execute_tool
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import BoundToolCall, ReceivedToolArguments, ToolArgumentBinding
from elspeth.web.composer.tools.declarations import ToolEffects
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_prompt_patch_reviews import _amended_approved_state
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.observations import (
    EvidenceObservation,
    Missing,
    ResourceObservation,
    VariantObservation,
    capture_step,
)

_INPUTS = {
    ("set_metadata", "rename"): '{"patch":{"name":"Dispatch"}}',
    ("set_metadata", "extra"): '{"patch":{"name":"Dispatch"},"extra":true}',
    ("inspect_prompt_targets", "multipart"): '{"node_id":"code_themes"}',
    ("inspect_prompt_targets", "missing"): '{"node_id":"missing"}',
    ("inspect_prompt_targets", "extra"): '{"node_id":"code_themes","extra":true}',
    ("get_expression_grammar", "read"): "{}",
    ("get_expression_grammar", "extra"): '{"extra":true}',
}
_REVISION = "inspection-revision"


@dataclass(frozen=True, slots=True)
class DirectExecution:
    ref: ObservationRef
    surface: SurfaceKey
    before: CompositionState
    actual: ToolResult | ToolArgumentError
    received: str
    binding_reached: bool
    admitted: str | None
    meaningful_fields: tuple[str, ...]

    def observation(self) -> VariantObservation:
        na = Missing.NOT_APPLICABLE
        step = capture_step(
            call_id=self.ref.variant_id,
            actual=self.actual,
            before=self.before,
            after=self.actual.updated_state if type(self.actual) is ToolResult else self.before,
            received_arguments_json=self.received,
            admitted_arguments_json=self.admitted,
            meaningful_fields=self.meaningful_fields,
            wire=None,
            resources=ResourceObservation(None, None, None),
            evidence=EvidenceObservation(na, na, na, na),
        )
        return VariantObservation(self.ref, self.surface, (step,))


def _execute(ref: ObservationRef, surface: SurfaceKey, before: CompositionState, context: ToolContext) -> DirectExecution:
    name = ref.tool.value
    received = _INPUTS[name, ref.case_id]
    arguments = json.loads(received)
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

    actual: ToolResult | ToolArgumentError
    with pytest.MonkeyPatch.context() as observer:
        observer.setattr(ToolArgumentBinding, "admit", observe)
        try:
            actual = execute_tool(
                name,
                arguments,
                before,
                context.catalog,
                plugin_snapshot=context.plugin_snapshot,
                current_state_id=context.current_state_id,
                validate_arguments=surface.admission is not AdmissionMode.DEFAULT,
                raise_schema_argument_errors=surface.admission is AdmissionMode.SCHEMA_RAISING,
            )
        except ToolArgumentError as error:
            actual = error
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
    return DirectExecution(ref, surface, before, actual, received, bool(calls), admitted, supplied)


def run_direct_case(snapshot: RegistrarSnapshot, tool: ToolId, case_id: str) -> tuple[DirectExecution, ...]:
    name = tool.value
    if (name, case_id) not in _INPUTS:
        raise ValueError(f"unknown direct case: {name}/{case_id}")
    record = InventoryRecord(
        tool, snapshot.origins()[name], dict(snapshot.declared_kinds)[name], (), eligibility_for(snapshot, name).members
    )
    before = (
        _amended_approved_state(literal_prefix="Ω ")
        if name == "inspect_prompt_targets"
        else replace(_empty_state(), version=7, metadata=PipelineMetadata(name="Orders", description="Saved description"))
    )
    context = _context(current_state_id=_REVISION)
    return tuple(
        _execute(ObservationRef(tool, case_id, f"direct.{fact.surface.admission.value}"), fact.surface, before, context)
        for fact in surface_facts(snapshot, record)
        if fact.surface.member.path is EntryPath.DIRECT and fact.surface.carrier is Carrier.DIRECT
    )


def _assert_extra(run: DirectExecution) -> None:
    name = run.ref.tool.value
    mode = run.surface.admission
    result = run.actual
    assert not run.binding_reached
    assert run.admitted is None and not run.meaningful_fields
    if mode in (AdmissionMode.DEFAULT, AdmissionMode.SCHEMA_RAISING):
        assert type(result) is ToolArgumentError
        assert result.code == "schema_validation" and result.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        assert result.schema_violations == (
            SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=name != "inspect_prompt_targets"),
        )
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
            "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
        }
        if name == "set_metadata":
            expected["repair_instruction"] = "Remove unsupported root properties. Allowed properties: patch."
        elif name == "get_expression_grammar":
            expected["repair_instruction"] = "This tool takes no arguments. Call it with {}."
        assert deep_thaw(result.data) == expected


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


def assert_direct_meaning(run: DirectExecution) -> None:
    """Check admitted values, state and the returned Python product without reading a capture."""
    name, case = run.ref.tool.value, run.ref.case_id
    assert run.received == _INPUTS[name, case]
    if case == "extra":
        _assert_extra(run)
        return
    assert run.binding_reached and run.admitted is not None
    assert json.loads(run.admitted) == json.loads(run.received)
    result = run.actual
    assert type(result) is ToolResult
    if name == "set_metadata":
        assert result.success is True and run.meaningful_fields == ("name",)
        assert result.updated_state == replace(
            run.before, version=run.before.version + 1, metadata=PipelineMetadata(name="Dispatch", description="Saved description")
        )
        assert deep_thaw(result.data) == {"changed_fields": ["name"]}
    elif name == "inspect_prompt_targets":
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
