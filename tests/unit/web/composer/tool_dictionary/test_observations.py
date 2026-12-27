"""Capture controls. No reviewed observations are read or updated by these tests."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tool_dictionary.eligibility import (
    AdmissionMode,
    Carrier,
    EntryMember,
    EntryPath,
    Lifecycle,
    OfferProfile,
    SurfaceKey,
)
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tools._common import ToolResult
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer.test_audit import _make_invocation
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_dictionary.carried_envelope import filled_result
from tests.unit.web.composer.tool_dictionary.observations import (
    REVISION,
    CrashObservation,
    EvidenceObservation,
    FrameBoundary,
    Missing,
    Receipt,
    RefusedFrameObservation,
    ResourceObservation,
    ReturnedObservation,
    StepObservation,
    TerminalObservation,
    ToolArgumentErrorObservation,
    VariantObservation,
    WireBlock,
    WireObservation,
    assert_observed,
    capture_step,
    case_bytes,
)

_DIRECT = SurfaceKey(EntryMember(EntryPath.DIRECT, None), AdmissionMode.DEFAULT, Lifecycle.CALL, OfferProfile.DIRECT, Carrier.DIRECT)
_WEB = SurfaceKey(
    EntryMember(EntryPath.WEB, ToolContractDialect.NONE), AdmissionMode.ADAPTER, Lifecycle.CALL, OfferProfile.FULL, Carrier.WEB_TURN
)
_PLANNER = replace(_WEB, member=EntryMember(EntryPath.PLANNER, ToolContractDialect.NONE), carrier=Carrier.PLANNER_TURN)
_SENIOR = replace(_PLANNER, carrier=Carrier.SENIOR_HATCH)
_MCP = SurfaceKey(EntryMember(EntryPath.MCP, None), AdmissionMode.ADAPTER, Lifecycle.CALL, OfferProfile.DIRECT, Carrier.MCP_CALL)
_TOOL = ToolId("get_expression_grammar")
_REF = ObservationRef(_TOOL, "empty", "direct.default")
_NONE = EvidenceObservation(Missing.ABSENT, Missing.ABSENT)
_RESOURCES = ResourceObservation(Missing.NOT_MEASURED, Missing.NOT_MEASURED, Missing.ABSENT, Missing.ABSENT)


def _dispatch(name: str, arguments: dict[str, object], *, raising: bool = False) -> ToolResult:
    context = _context()
    return execute_tool(
        name, arguments, _empty_state(), context.catalog, plugin_snapshot=context.plugin_snapshot, raise_schema_argument_errors=raising
    )


def _step(actual: ToolResult | Exception, received: str = "{}"):
    return capture_step(
        call_id="tc-1",
        actual=actual,
        before=_empty_state(),
        after=actual.updated_state if type(actual) is ToolResult else _empty_state(),
        received_arguments_json=received,
        admitted_arguments_json=received if type(actual) is ToolResult else None,
        meaningful_fields=(),
        wire=None,
        resources=_RESOURCES,
        evidence=_NONE,
    )


@pytest.mark.parametrize(
    ("name", "arguments"),
    (("set_metadata", {"patch": {}}), ("get_expression_grammar", {}), ("inspect_prompt_targets", {"node_id": "missing"})),
)
def test_concrete_result_and_full_states_survive_capture(name: str, arguments: dict[str, object]) -> None:
    result = _dispatch(name, arguments)
    step = _step(result, json.dumps(arguments))
    assert type(step.actual) is ReturnedObservation
    members = json.loads(step.actual.members_json)
    assert members["success"] is result.success
    assert members["updated_state"] == result.updated_state.to_dict()
    assert members["validation"]["is_valid"] is result.validation.is_valid
    assert "edge_contracts" in members["validation"]
    assert json.loads(step.state.before_json) == _empty_state().to_dict()
    assert json.loads(step.state.after_json) == result.updated_state.to_dict()
    if result.data is None:
        assert "data" not in members
    else:
        assert "data" in members
    with pytest.raises(TypeError):
        _step(result.to_dict())


@pytest.mark.parametrize("name", ["list_sources", "list_sinks"])
def test_inventory_capture_keeps_the_admitted_wire_fields(name: str) -> None:
    result = _dispatch(name, {})
    expected = json.loads(serialize_admitted_discovery_result(admit_discovery_result(name, result)))["data"]
    assert expected["available"]
    assert json.loads(ReturnedObservation(result).members_json)["data"] == expected


def test_capture_keeps_optional_members_and_absent_versus_explicit_null() -> None:
    result = _dispatch("get_expression_grammar", {})
    changed = replace(result, data={"value": None}, prior_validation=result.validation, plugin_schemas={"demo": {"type": "object"}})
    members = json.loads(_step(changed).actual.members_json)
    assert members["data"] == {"value": None}
    assert members["prior_validation"] == members["validation"]
    assert members["plugin_schemas"] == {"demo": {"type": "object"}}
    assert "validation_delta" not in members
    assert "runtime_preflight" not in members
    with pytest.raises((TypeError, ValueError)):
        _step(replace(result, success=1))
    with pytest.raises((TypeError, ValueError)):
        _step(replace(result, data={"value": float("nan")}))


def test_argument_error_is_structured_and_crash_cannot_qualify_by_byte_equality() -> None:
    with pytest.raises(ToolArgumentError) as raised:
        _dispatch(_TOOL.value, {"extra": True}, raising=True)
    step = _step(raised.value, '{"extra":true}')
    assert type(step.actual) is ToolArgumentErrorObservation
    assert step.actual.schema_violations == raised.value.schema_violations
    assert step.actual.schema_violations
    assert step.actual.safe_message == raised.value.safe_message
    assert step.actual.category is raised.value.category
    assert step.actual.code == raised.value.code
    crash = _step(RuntimeError("untrusted exception detail"))
    assert type(crash.actual) is CrashObservation
    variant = VariantObservation(_REF, _DIRECT, (crash,))
    raw = case_bytes(_TOOL, "empty", REVISION, (variant,))
    assert b"builtins.RuntimeError" in raw and b"untrusted exception detail" not in raw
    with pytest.raises(AssertionError, match="crash"):
        assert_observed(raw, _TOOL, "empty", REVISION, (variant,))


def test_full_capture_rejects_identity_order_and_partial_observations() -> None:
    step = _step(_dispatch(_TOOL.value, {}))
    variant = VariantObservation(_REF, _DIRECT, (step, replace(step, call_id="tc-2")))
    other = VariantObservation(
        replace(_REF, variant_id="direct.raising"), replace(_DIRECT, admission=AdmissionMode.SCHEMA_RAISING), (step,)
    )
    variants = (variant, other)
    raw = case_bytes(_TOOL, "empty", REVISION, variants)
    assert_observed(raw, _TOOL, "empty", REVISION, variants)
    for changed in ((other, variant), (replace(variant, steps=variant.steps[::-1]), other), (variant,)):
        with pytest.raises(AssertionError):
            assert_observed(raw, _TOOL, "empty", REVISION, changed)
    for invalid in ((), (variant, variant), (replace(variant, ref=replace(_REF, tool=ToolId("set_metadata"))),)):
        with pytest.raises(ValueError):
            case_bytes(_TOOL, "empty", REVISION, invalid)
    doc = json.loads(raw)
    doc["variants"][0]["steps"][0]["state"] = {"capture_scope": "illustrative-excerpt"}
    with pytest.raises(AssertionError):
        assert_observed(json.dumps(doc).encode(), _TOOL, "empty", REVISION, variants)
    with pytest.raises((TypeError, ValueError)):
        replace(variant, steps=[step])
    with pytest.raises((TypeError, ValueError)):
        replace(variant, surface=replace(_DIRECT, carrier="direct"))
    with pytest.raises((TypeError, ValueError)):
        replace(step, state={"before": {}, "after": {}})
    with pytest.raises((TypeError, ValueError)):
        replace(step, received_arguments_json='{"a":1,"a":2}')


def _audited_step():
    result = _dispatch(_TOOL.value, {})
    invocation = replace(_make_invocation(1), tool_name=_TOOL.value, arguments_canonical="{}", arguments_hash=sha256(b"{}").hexdigest())
    received = Receipt("{}", invocation.arguments_hash, invocation)
    settled = Receipt(invocation.result_canonical, invocation.result_hash, invocation)
    resources = replace(_RESOURCES, held=("blobs",), changed=(("blobs", 1, 2),))
    return replace(_step(result), evidence=EvidenceObservation(received, settled), resources=resources)


def test_evidence_and_resources_require_complete_typed_call_bindings() -> None:
    step = _audited_step()
    assert step.evidence.received.status is ComposerToolStatus.SUCCESS
    assert step.resources.changed == (("blobs", 1, 2),)
    with pytest.raises(ValueError):
        replace(step, call_id="foreign-call")
    with pytest.raises(ValueError):
        Receipt("{}", "0" * 64, _make_invocation(1))
    with pytest.raises(ValueError):
        Receipt("{}", "", _make_invocation(1))
    for wrong in ((("blobs", False, 1),), (("blobs", 1),), (("blobs", -1, 1),), (("", 1, 1),), None):
        with pytest.raises((TypeError, ValueError)):
            replace(step.resources, changed=wrong)
    # A value that nobody looked up has to say so. An empty one is no such word.
    for name in ("held", "information", "attempt"):
        with pytest.raises(TypeError):
            replace(step.resources, **{name: None})
    with pytest.raises((TypeError, ValueError)):
        replace(step.evidence, settled=None)
    with pytest.raises(ValueError):
        VariantObservation(_REF, _WEB, (_step(_dispatch(_TOOL.value, {})),))


def test_wire_bytes_flags_terminal_and_block_order_are_independent_of_nominal_return() -> None:
    step = _audited_step()
    blocks = (WireBlock("tool", "tc-1", "  first\n"), WireBlock("user", None, "second  "))
    wire = WireObservation(blocks, strict_stamp=None, wire_conformant=True, sdk_is_error=None, next_provider_request_count=1)
    variant = VariantObservation(replace(_REF, variant_id="web.none"), _WEB, (replace(step, wire=wire),))
    raw = case_bytes(_TOOL, "empty", REVISION, (variant,))
    assert b"  first\\n" in raw
    for items in (blocks[::-1], (replace(blocks[0], text="first"), blocks[1])):
        changed = replace(variant, steps=(replace(step, wire=replace(wire, blocks=items)),))
        with pytest.raises(AssertionError):
            assert_observed(raw, _TOOL, "empty", REVISION, (changed,))
    with pytest.raises((ValueError, TypeError)):
        replace(wire, sdk_is_error=0)
    with pytest.raises((ValueError, TypeError)):
        replace(wire, blocks=())
    with pytest.raises(ValueError):
        replace(variant, steps=(replace(step, wire=None),))
    with pytest.raises(ValueError):
        replace(variant, surface=_MCP)
    terminal = replace(variant, steps=(replace(step, wire=TerminalObservation("finished", 0)),))
    assert b"absent-terminal" in case_bytes(_TOOL, "empty", REVISION, (terminal,))
    sdk = WireObservation((WireBlock("text", "tc-1", "opaque\n"),), None, None, False, 0)
    mcp = VariantObservation(replace(_REF, variant_id="mcp"), _MCP, (replace(step, wire=sdk),))
    assert json.loads(case_bytes(_TOOL, "empty", REVISION, (mcp,)))["variants"][0]["steps"][0]["wire"]["sdk_is_error"] is False


@pytest.mark.parametrize(
    ("surface", "boundary", "accepted"),
    [
        (_MCP, FrameBoundary.MCP_REQUEST, True),
        (_MCP, FrameBoundary.PLANNER_REPLY, False),
        (_WEB, FrameBoundary.WEB_REPLY, False),
        (_DIRECT, FrameBoundary.MCP_REQUEST, False),
    ],
    ids=["mcp", "other-path", "web-without-answer", "python"],
)
def test_refused_frame_is_bound_to_the_path_that_refuses_it(surface: SurfaceKey, boundary: FrameBoundary, accepted: bool) -> None:
    def observe() -> VariantObservation:
        step = capture_step(
            call_id="tc-1",
            actual=RefusedFrameObservation(boundary, "-32602", "Invalid request parameters"),
            before=_empty_state(),
            after=_empty_state(),
            received_arguments_json="[]",
            admitted_arguments_json=None,
            meaningful_fields=(),
            wire=None,
            resources=_RESOURCES,
            evidence=_NONE,
        )
        return VariantObservation(_REF, surface, (step,))

    if not accepted:
        with pytest.raises(ValueError):
            observe()
        return
    variant = observe()
    assert json.loads(case_bytes(_TOOL, "empty", REVISION, (variant,)))["variants"][0]["steps"][0]["actual"]["kind"] == "refused-frame"
    with pytest.raises(ValueError, match="never admitted"):
        replace(variant.steps[0], admitted_arguments_json="{}")


def test_only_the_senior_model_ends_the_planning_with_an_unreadable_reply() -> None:
    frame = RefusedFrameObservation(FrameBoundary.PLANNER_REPLY, "arguments_not_object", "Send one object.")
    asked_again = capture_step(
        call_id="tc-1",
        actual=frame,
        before=_empty_state(),
        after=_empty_state(),
        received_arguments_json="[]",
        admitted_arguments_json=None,
        meaningful_fields=(),
        wire=None,
        resources=_RESOURCES,
        evidence=_NONE,
    )
    ended = replace(asked_again, wire=TerminalObservation("finished", 0))
    VariantObservation(_REF, _PLANNER, (asked_again,))
    VariantObservation(_REF, _SENIOR, (ended,))
    for surface, steps in ((_PLANNER, (ended,)), (_SENIOR, (asked_again,)), (_SENIOR, (ended, replace(ended, call_id="tc-2")))):
        with pytest.raises(ValueError, match="ends the planning at the senior stage, and nowhere else"):
            VariantObservation(_REF, surface, steps)


def test_only_a_planner_call_outside_the_offer_has_no_strict_stamp() -> None:
    outside = _step(ToolArgumentError(argument="tool", expected="an offered tool", actual_type="unknown", code="tool_not_offered"))
    shape = ToolArgumentErrorCategory.SCHEMA_SHAPE
    another = _step(
        ToolArgumentError(argument="tool", expected="an object", actual_type="unknown", code="schema_validation", category=shape)
    )
    evidence = replace(_audited_step().evidence, settled=Missing.ABSENT)
    unread = WireObservation((WireBlock("tool", "tc-1", "refused"),), None, None, None, 1)
    member = EntryMember(EntryPath.PLANNER, ToolContractDialect.OPENAI_STRICT)
    planner, web = replace(_PLANNER, member=member), replace(_WEB, member=replace(member, path=EntryPath.WEB))

    def observe(surface: SurfaceKey, step: StepObservation, wire: WireObservation) -> VariantObservation:
        return VariantObservation(_REF, surface, (replace(step, wire=wire, evidence=evidence),))

    observe(planner, outside, unread)
    observe(planner, another, replace(unread, strict_stamp=True, wire_conformant=False))
    for surface, step, wire in (
        (web, outside, unread),
        (planner, another, unread),
        (planner, outside, replace(unread, wire_conformant=True)),
    ):
        with pytest.raises(ValueError, match="provider step requires wire or terminal outcome"):
            observe(surface, step, wire)


def test_validation_with_semantic_requirements_is_recorded_in_a_stable_order() -> None:
    result = filled_result()
    members = json.loads(ReturnedObservation(result).members_json)
    (contract,) = members["validation"]["semantic_contracts"]
    requirement = result.validation.semantic_contracts[0].requirement
    assert contract["requirement"]["accepted_content_kinds"] == sorted(requirement.accepted_content_kinds)
    with pytest.raises(TypeError, match="not recordable: object"):
        ReturnedObservation(replace(result, data={"item": object()}))
