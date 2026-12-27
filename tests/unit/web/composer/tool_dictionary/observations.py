"""Complete, ordered execution witnesses. Recording never decides what a tool ought to do."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from hashlib import sha256
from typing import Any

import pytest
from pydantic import BaseModel

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, SchemaViolation, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.catalog.schemas import PluginSummary
from elspeth.web.composer.inventory_response_contracts import InventoryPluginWire, _plugin, _plugin_wire
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState, ValidationSummary
from elspeth.web.composer.tool_admission import AdmissionCapture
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
from elspeth.web.composer.tool_dictionary.yaml_contracts import _refuse_json_constant, _unique_json_object, decode_witness_identities
from elspeth.web.composer.tools._common import ToolResult
from tests.unit.web.composer.tool_dictionary.blocks import FORM, fold


def check_capture(capture: AdmissionCapture, admitted: str | None) -> None:
    """A returned call either bound its arguments or explicitly refused them."""
    assert capture.refused is (admitted is None), f"{capture.tool_name}: admission differs from the capture"


def check_invocation(invocation: ComposerToolInvocation, admitted: str | None) -> None:
    """Audit keeps the operation only for an admitted call, including on failure."""
    place = f"{invocation.tool_name}/{invocation.tool_call_id}"
    assert (invocation.admission is None) is (admitted is None), f"{place}: admission differs from the invocation"


def _identifier(value: str) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError("expected nonempty identity")


def _wire_value(value: object) -> list[str] | InventoryPluginWire:
    """Use the inventory writer for catalog rows and stable ordering for sets of names."""
    if type(value) is PluginSummary:
        return _plugin_wire(_plugin(value))
    if type(value) is not frozenset or any(not isinstance(item, str) for item in value):
        raise TypeError(f"not recordable: {type(value).__name__}")
    return sorted(value)


def _json(value: object) -> str:
    return json.dumps(value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_wire_value)


def _document(text: str) -> None:
    _identifier(text)
    parsed = json.loads(text, object_pairs_hook=_unique_json_object, parse_constant=_refuse_json_constant)
    _json(parsed)  # Reject non-finite exponents as well as named constants.


def _state(state: CompositionState) -> dict[str, object]:
    if type(state) is not CompositionState:
        raise TypeError("expected a complete CompositionState")
    return dict(state.to_dict())


@dataclass(frozen=True, slots=True, init=False)
class StateObservation:
    before_json: str
    after_json: str

    def __init__(self, before: CompositionState, after: CompositionState) -> None:
        object.__setattr__(self, "before_json", _json(_state(before)))
        object.__setattr__(self, "after_json", _json(_state(after)))


@dataclass(frozen=True, slots=True, init=False)
class ReturnedObservation:
    members_json: str

    def __init__(self, result: ToolResult) -> None:
        # Capture before ToolResult.to_dict selects a display validation or calculates a delta.
        if type(result) is not ToolResult or type(result.success) is not bool or type(result.validation) is not ValidationSummary:
            raise TypeError("expected a concrete ToolResult with validation")
        if type(result.affected_nodes) is not tuple or any(type(node) is not str for node in result.affected_nodes):
            raise TypeError("invalid affected nodes")
        members: dict[str, object] = {
            "success": result.success,
            "updated_state": _state(result.updated_state),
            "validation": asdict(result.validation),
            "affected_nodes": result.affected_nodes,
            "post_call_hints": [{"text": hint.text, "requires_tools": sorted(hint.requires_tools)} for hint in result.post_call_hints],
            "_state_validation_withheld": result._state_validation_withheld,
        }
        if result.argument_error_category is not None:
            members["argument_error_category"] = result.argument_error_category.value
        for key, value in (
            ("data", result.data),
            ("plugin_schemas", result.plugin_schemas),
            ("validation_guidance", result.validation_guidance),
            ("applied_component", result.applied_component),
            ("_validation_snapshot_hash", result._validation_snapshot_hash),
        ):
            if value is not None:
                members[key] = value.model_dump(mode="json", exclude_unset=True) if isinstance(value, BaseModel) else deep_thaw(value)
        for key, validation in (("prior_validation", result.prior_validation), ("_wire_validation", result._wire_validation)):
            if validation is not None:
                if type(validation) is not ValidationSummary:
                    raise TypeError("invalid validation")
                members[key] = asdict(validation)
        if result.runtime_preflight is not None:
            members["runtime_preflight"] = result.runtime_preflight.model_dump(mode="json", exclude_unset=True)
        object.__setattr__(self, "members_json", _json(members))


@dataclass(frozen=True, slots=True, init=False)
class ToolArgumentErrorObservation:
    argument: str
    expected: str
    actual_type: str
    code: str
    category: ToolArgumentErrorCategory
    schema_violations: tuple[SchemaViolation, ...]
    safe_message: str

    def __init__(self, error: ToolArgumentError) -> None:
        if type(error) is not ToolArgumentError:
            raise TypeError("expected ToolArgumentError")
        object.__setattr__(self, "argument", error.argument)
        object.__setattr__(self, "expected", error.expected)
        object.__setattr__(self, "actual_type", error.actual_type)
        object.__setattr__(self, "code", error.code)
        object.__setattr__(self, "category", error.category)
        object.__setattr__(self, "schema_violations", error.schema_violations)
        object.__setattr__(self, "safe_message", error.safe_message)


@dataclass(frozen=True, slots=True, init=False)
class CrashObservation:
    python_type: str

    def __init__(self, error: Exception) -> None:
        if not isinstance(error, Exception) or type(error) is ToolArgumentError:
            raise TypeError("expected unexpected exception")
        object.__setattr__(self, "python_type", f"{type(error).__module__}.{type(error).__qualname__}")


class FrameBoundary(StrEnum):
    WEB_REPLY = "web-reply"
    PLANNER_REPLY = "planner-reply"
    MCP_REQUEST = "mcp-request"


@dataclass(frozen=True, slots=True)
class RefusedFrameObservation:
    """A call whose arguments are not an object, so that no tool arguments exist to admit or to refuse."""

    boundary: FrameBoundary
    code: str
    answer: str

    def __post_init__(self) -> None:
        if type(self.boundary) is not FrameBoundary:
            raise TypeError("unknown frame boundary")
        _identifier(self.code)
        _identifier(self.answer)


@dataclass(frozen=True, slots=True)
class WireBlock:
    role: str
    call_id: str | None
    text: str

    def __post_init__(self) -> None:
        if type(self.role) is not str or self.role not in ("tool", "user", "assistant", "text") or type(self.text) is not str:
            raise TypeError("invalid wire block")
        if self.call_id is not None or self.role in ("tool", "text"):
            _identifier(self.call_id)


@dataclass(frozen=True, slots=True)
class WireObservation:
    blocks: tuple[WireBlock, ...]
    strict_stamp: bool | None
    wire_conformant: bool | None
    sdk_is_error: bool | None
    next_provider_request_count: int

    def __post_init__(self) -> None:
        if type(self.blocks) is not tuple or not self.blocks or any(type(block) is not WireBlock for block in self.blocks):
            raise ValueError("ordered wire blocks required")
        if any(value is not None and type(value) is not bool for value in (self.strict_stamp, self.wire_conformant, self.sdk_is_error)):
            raise TypeError("wire flags must be booleans or absent")
        if type(self.next_provider_request_count) is not int or self.next_provider_request_count < 0:
            raise ValueError("invalid request count")


@dataclass(frozen=True, slots=True)
class TerminalObservation:
    outcome: str
    next_provider_request_count: int

    def __post_init__(self) -> None:
        _identifier(self.outcome)
        if type(self.next_provider_request_count) is not int or self.next_provider_request_count != 0:
            raise ValueError("a terminal cannot have a next request")


@contextmanager
def made(kind: type) -> Iterator[list[object]]:
    """Every object of this class that is made while the block runs. An empty list then says that none was made."""
    found: list[object] = []
    build = vars(kind)["__init__"]

    def observe(self: object, *args: Any, **kwargs: Any) -> None:
        build(self, *args, **kwargs)
        found.append(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(kind, "__init__", observe)
        yield found


class Missing(StrEnum):
    """Why a recording has no value. A recorder that did not look never writes what it expects to be there."""

    # Somebody looked, and there is none.
    ABSENT = "absent"
    # Nobody looked. No claim may take this as shown.
    NOT_MEASURED = "not-measured"


@dataclass(frozen=True, slots=True)
class ResourceObservation:
    """What the session store holds around one call, and what the planner recorded of its attempt.

    ``held`` names each table that had a row before the call. ``changed`` names each table whose content is another one
    after it, with the number of its rows before and after. ``information`` is what the planner recorded for the attempt: the
    information classes the call asked for, and those it was credited with as new. ``attempt`` is how that record says the
    attempt ended: its outcome, then its codes.
    """

    held: tuple[str, ...] | Missing
    changed: tuple[tuple[str, int, int], ...] | Missing
    information: tuple[tuple[str, ...], tuple[str, ...]] | Missing
    attempt: tuple[str, ...] | Missing

    def __post_init__(self) -> None:
        for counted in (self.held, self.changed, self.information, self.attempt):
            if type(counted) is not tuple and type(counted) is not Missing:
                raise TypeError("a resource is counted, or it says why it is not")
        names = [] if type(self.held) is Missing else [*self.held]
        for name, *rows in () if isinstance(self.changed, Missing) else self.changed:
            names.append(name)
            if len(rows) != 2 or any(type(count) is not int or count < 0 for count in rows):
                raise ValueError("invalid resource counts")
        for name in (*names, *(() if type(self.attempt) is Missing else self.attempt)):
            _identifier(name)
        requested, credited = ((), ()) if type(self.information) is Missing else self.information
        for name in (*requested, *credited):
            _identifier(name)


@dataclass(frozen=True, slots=True, init=False)
class Receipt:
    canonical: str
    digest: str
    tool: str
    call_id: str
    status: ComposerToolStatus
    reloaded_json: str

    def __init__(self, canonical: str, digest: str, reloaded: ComposerToolInvocation) -> None:
        if type(reloaded) is not ComposerToolInvocation or type(reloaded.status) is not ComposerToolStatus:
            raise TypeError("expected a reloaded invocation")
        _identifier(reloaded.tool_name)
        _identifier(reloaded.tool_call_id)
        _document(canonical)
        if type(digest) is not str or sha256(canonical.encode()).hexdigest() != digest:
            raise ValueError("invalid receipt digest")
        object.__setattr__(self, "canonical", canonical)
        object.__setattr__(self, "digest", digest)
        object.__setattr__(self, "tool", reloaded.tool_name)
        object.__setattr__(self, "call_id", reloaded.tool_call_id)
        object.__setattr__(self, "status", reloaded.status)
        object.__setattr__(self, "reloaded_json", _json(reloaded.to_dict()))


@dataclass(frozen=True, slots=True)
class EvidenceObservation:
    """The record that a call left: its arguments, and its result."""

    received: Receipt | Missing
    settled: Receipt | Missing

    def __post_init__(self) -> None:
        for item in (self.received, self.settled):
            if type(item) not in (Receipt, Missing):
                raise TypeError("unknown evidence availability")
        for item, key in ((self.received, "arguments"), (self.settled, "result")):
            if type(item) is Receipt:
                row = json.loads(item.reloaded_json)
                if (row[f"{key}_canonical"], row[f"{key}_hash"]) != (item.canonical, item.digest):
                    raise ValueError("receipt differs from reloaded invocation")

    @property
    def receipts(self) -> tuple[Receipt, ...]:
        return tuple(item for item in (self.received, self.settled) if type(item) is Receipt)


@dataclass(frozen=True, slots=True)
class StepObservation:
    call_id: str
    actual: ReturnedObservation | ToolArgumentErrorObservation | CrashObservation | RefusedFrameObservation
    state: StateObservation
    # None stands for a request that left its arguments out, which only an MCP client can do.
    received_arguments_json: str | None
    admitted_arguments_json: str | None
    meaningful_fields: tuple[str, ...]
    wire: WireObservation | TerminalObservation | None
    resources: ResourceObservation
    evidence: EvidenceObservation

    def __post_init__(self) -> None:
        _identifier(self.call_id)
        if type(self.actual) not in (ReturnedObservation, ToolArgumentErrorObservation, CrashObservation, RefusedFrameObservation):
            raise TypeError("unknown outcome")
        if (
            type(self.state) is not StateObservation
            or type(self.resources) is not ResourceObservation
            or type(self.evidence) is not EvidenceObservation
        ):
            raise TypeError("incomplete observation")
        if self.received_arguments_json is not None:
            _document(self.received_arguments_json)
        if self.admitted_arguments_json is not None:
            _document(self.admitted_arguments_json)
        if type(self.meaningful_fields) is not tuple or len(set(self.meaningful_fields)) != len(self.meaningful_fields):
            raise ValueError("invalid supplied fields")
        for name in self.meaningful_fields:
            _identifier(name)
        if self.wire is not None and type(self.wire) not in (WireObservation, TerminalObservation):
            raise TypeError("unknown wire observation")
        if type(self.wire) is WireObservation and not any(block.call_id == self.call_id for block in self.wire.blocks):
            raise ValueError("wire lacks the observed call")
        if any(item.call_id != self.call_id for item in self.evidence.receipts):
            raise ValueError("receipt names another call")
        if type(self.actual) is RefusedFrameObservation:
            answered = self.actual.boundary is FrameBoundary.WEB_REPLY
            # The senior model's reply ends the planning. Then no next request exists that could tell it anything.
            ended = self.actual.boundary is FrameBoundary.PLANNER_REPLY and type(self.wire) is TerminalObservation
            told = self.wire is not None and not ended
            if self.admitted_arguments_json is not None or told != answered or bool(self.evidence.receipts) != answered:
                raise ValueError("a refused frame is never admitted, and only the Web answers and records it as a call")


def capture_step(
    *,
    call_id: str,
    actual: ToolResult | Exception | RefusedFrameObservation,
    before: CompositionState,
    after: CompositionState,
    received_arguments_json: str,
    admitted_arguments_json: str | None,
    meaningful_fields: tuple[str, ...],
    wire: WireObservation | TerminalObservation | None,
    resources: ResourceObservation,
    evidence: EvidenceObservation,
) -> StepObservation:
    outcome: ReturnedObservation | ToolArgumentErrorObservation | CrashObservation | RefusedFrameObservation
    if type(actual) is RefusedFrameObservation:
        outcome = actual
    elif type(actual) is ToolResult:
        outcome = ReturnedObservation(actual)
    elif type(actual) is ToolArgumentError:
        outcome = ToolArgumentErrorObservation(actual)
    elif isinstance(actual, Exception):
        outcome = CrashObservation(actual)
    else:
        raise TypeError("expected a nominal result or exception")
    return StepObservation(
        call_id,
        outcome,
        StateObservation(before, after),
        received_arguments_json,
        admitted_arguments_json,
        meaningful_fields,
        wire,
        resources,
        evidence,
    )


@dataclass(frozen=True, slots=True)
class VariantObservation:
    ref: ObservationRef
    surface: SurfaceKey
    steps: tuple[StepObservation, ...]

    def __post_init__(self) -> None:
        if type(self.ref) is not ObservationRef or type(self.ref.tool) is not ToolId:
            raise TypeError("expected an observation identity")
        for value in (self.ref.tool.value, self.ref.case_id, self.ref.variant_id):
            _identifier(value)
        surface = self.surface
        if (
            type(surface) is not SurfaceKey
            or type(surface.member) is not EntryMember
            or type(surface.admission) is not AdmissionMode
            or type(surface.lifecycle) is not Lifecycle
            or type(surface.offer_profile) is not OfferProfile
            or type(surface.carrier) is not Carrier
        ):
            raise TypeError("invalid surface identity")
        carriers = {
            EntryPath.DIRECT: (Carrier.DIRECT, Carrier.AUDITED),
            EntryPath.DISCOVERY: (Carrier.DIRECT,),
            EntryPath.MCP: (Carrier.MCP_CALL,),
            EntryPath.WEB: (Carrier.WEB_TURN, Carrier.LAST_CHANCE, Carrier.REPLY_ONLY),
            EntryPath.PLANNER: (Carrier.PLANNER_TURN, Carrier.SENIOR_HATCH),
            EntryPath.APPROVAL_REPLAY: (Carrier.AUDITED,),
        }
        path = surface.member.path
        if path not in carriers or surface.carrier not in carriers[path]:
            raise ValueError("unsupported observation carrier")
        if type(self.steps) is not tuple or not self.steps or any(type(step) is not StepObservation for step in self.steps):
            raise ValueError("ordered steps required")
        for step in self.steps:
            wire = step.wire
            if type(step.actual) is RefusedFrameObservation and type(wire) is not WireObservation:
                # Only the senior model's unreadable reply ends the planning. The planner itself is asked again.
                if (wire is not None) is not (surface.carrier is Carrier.SENIOR_HATCH) or (wire is not None and step is not self.steps[-1]):
                    raise ValueError("an unreadable reply ends the planning at the senior stage, and nowhere else")
                if (path, step.actual.boundary) not in (
                    (EntryPath.PLANNER, FrameBoundary.PLANNER_REPLY),
                    (EntryPath.MCP, FrameBoundary.MCP_REQUEST),
                ):
                    raise ValueError("refused frame belongs to another path")
                continue
            if path is EntryPath.MCP:
                if (
                    type(wire) is not WireObservation
                    or wire.sdk_is_error is None
                    or wire.next_provider_request_count
                    or wire.strict_stamp is not None
                    or wire.wire_conformant is not None
                    or any(block.role != "text" or block.call_id != step.call_id for block in wire.blocks)
                ):
                    raise ValueError("MCP requires SDK text and error flag")
            elif path in (EntryPath.WEB, EntryPath.PLANNER):
                if type(wire) is TerminalObservation:
                    if step is not self.steps[-1]:
                        raise ValueError("terminal must end the sequence")
                elif (
                    type(wire) is not WireObservation
                    or wire.sdk_is_error is not None
                    or not wire.next_provider_request_count
                    or any(block.role == "text" for block in wire.blocks)
                    or (
                        (wire.strict_stamp is not None)
                        != (
                            surface.member.dialect is ToolContractDialect.OPENAI_STRICT
                            and not (path is EntryPath.PLANNER and _outside_the_offer(step) and wire.wire_conformant is None)
                        )
                    )
                ):
                    raise ValueError("provider step requires wire or terminal outcome")
            elif wire is not None:
                raise ValueError("unexpected wire for a Python call")
            if any(item.tool != self.ref.tool.value for item in step.evidence.receipts):
                raise ValueError("receipt names another tool")
            if surface.carrier is not Carrier.DIRECT and type(step.evidence.received) is not Receipt:
                raise ValueError("audited step requires a reloaded receipt")


def _outside_the_offer(step: StepObservation) -> bool:
    """The planner refuses such a call undecoded, so that its record says nothing of the form."""
    return type(step.actual) is ToolArgumentErrorObservation and step.actual.code == "tool_not_offered"


def _step_document(step: StepObservation) -> dict[str, object]:
    actual = step.actual
    if type(actual) is ReturnedObservation:
        outcome = {
            "kind": "returned",
            "python_type": f"{ToolResult.__module__}.{ToolResult.__qualname__}",
            "members": json.loads(actual.members_json),
        }
    elif type(actual) is ToolArgumentErrorObservation:
        outcome = {"kind": "raised", "python_type": f"{ToolArgumentError.__module__}.{ToolArgumentError.__qualname__}", **asdict(actual)}
    elif type(actual) is RefusedFrameObservation:
        outcome = {"kind": "refused-frame", **asdict(actual)}
    else:
        outcome = {"kind": "crash", **asdict(actual)}
    if step.wire is None:
        wire = {"availability": "not-applicable"}
    else:
        wire = {"availability": "absent-terminal" if type(step.wire) is TerminalObservation else "present", **asdict(step.wire)}
    evidence = {
        key: {"availability": "present", **value} if type(value) is dict else {"availability": value}
        for key, value in asdict(step.evidence).items()
    }
    return {
        "call_id": step.call_id,
        "received_arguments_json": step.received_arguments_json,
        "admitted_arguments_json": step.admitted_arguments_json,
        "meaningful_fields": step.meaningful_fields,
        "actual": outcome,
        "wire": wire,
        "state": {"before": json.loads(step.state.before_json), "after": json.loads(step.state.after_json)},
        "resources": asdict(step.resources),
        "evidence": evidence,
    }


# Stands in the files that a test writes for itself. An approved file names the commit whose code was observed.
REVISION = "0" * 40


def case_bytes(tool: ToolId, case_id: str, observed_on: str, variants: tuple[VariantObservation, ...]) -> bytes:
    """Encode only nominal captures. Never write or refresh an approved file."""
    _identifier(case_id)
    _identifier(observed_on)
    if type(tool) is not ToolId or type(variants) is not tuple or not variants:
        raise ValueError("expected a tool and ordered variants")
    rows = []
    for variant in variants:
        if type(variant) is not VariantObservation or variant.ref.tool != tool or variant.ref.case_id != case_id:
            raise ValueError("variant identity does not match case")
        surface = variant.surface
        rows.append(
            {
                "variant_id": variant.ref.variant_id,
                "path": surface.member.path,
                "dialect": surface.member.dialect,
                "admission": surface.admission,
                "lifecycle": surface.lifecycle,
                "offer_profile": surface.offer_profile,
                "carrier": surface.carrier,
                "steps": [_step_document(step) for step in variant.steps],
            }
        )
    # Plain JSON from here on, as a reader of the file will find it.
    folded, blocks = fold(json.loads(json.dumps(rows, allow_nan=False)))
    envelope = {
        "schema_version": FORM,
        "tool": tool.value,
        "case_id": case_id,
        "observed_on": observed_on,
        "variants": folded,
        "blocks": blocks,
    }
    raw = (json.dumps(envelope, allow_nan=False, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    decode_witness_identities(raw, tool, case_id)
    return raw


def assert_observed(approved: bytes, tool: ToolId, case_id: str, observed_on: str, variants: tuple[VariantObservation, ...]) -> None:
    """G10 compares exact bytes. An unexpected crash never becomes acceptable by regeneration."""
    if type(approved) is not bytes:
        raise TypeError("expected approved case bytes")
    decode_witness_identities(approved, tool, case_id)
    current = case_bytes(tool, case_id, observed_on, variants)
    for variant in variants:
        for step in variant.steps:
            if type(step.actual) is CrashObservation:
                raise AssertionError(f"unexpected crash in {variant.ref.variant_id}: {step.actual.python_type}")
    if current != approved:
        raise AssertionError(f"observation differs for {tool.value}/{case_id}")
