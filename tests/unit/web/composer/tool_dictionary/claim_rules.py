"""Meaning assertions that decide what an approved run proves.

A claim names runs. It never says which obligations they meet. An assertion looks at one run and one obligation and
answers with the facet that the run shows, or with ``None`` if the run says nothing about it. It raises
``AssertionError`` if the run contradicts the claim. The binder asks this of every approved run on the surface,
including those that no claim names.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import pairwise
from types import MappingProxyType
from typing import Any

from jsonschema import Draft202012Validator

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.planner_authoring_aids import planner_plugin_contract_from_snapshot
from elspeth.web.composer.state import CompositionState, ValidationEntryDict
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.constraints import refusals
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Lifecycle, OfferProfile, SurfaceCapability, SurfaceKey
from elspeth.web.composer.tool_dictionary.floor import DECIDED_KEYS, NEVER_ABSENT, NEVER_PRESENT, SurfaceFacts
from elspeth.web.composer.tool_dictionary.records import ProofCell, RequirementKind, Scenario, SchemaDocument
from elspeth.web.composer.tool_dictionary.yaml_contracts import Failed
from elspeth.web.composer.tools._common import ToolValidationPayload
from elspeth.web.composer.tools._generation_schema_response import read_plugin_schema_wire
from elspeth.web.composer.tools.wire_projection import EmptyArgumentsMarker
from tests.unit.web.composer.tool_dictionary.carried_envelope import filled_paths
from tests.unit.web.composer.tool_dictionary.drafts import Finding, findings
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step, same
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments, instructed_decision
from tests.unit.web.composer.tool_dictionary.observations import FrameBoundary, Missing


class Facet(StrEnum):
    SHOWN = "shown"
    REFUSED = "refused"
    ADMITTED = "admitted"
    BREACHED = "breached"
    # The Web's answer to a call that it could not read. It is held to the claim, and no obligation is met by it alone.
    ANSWERED = "answered"


def facets_owed(cell: ProofCell) -> frozenset[str]:
    """A constraint needs a call that breaks it and is refused beside a call that keeps it and is admitted.

    The wire schema refuses nothing by itself. A call that breaks it needs a record that notes the breach, unless the
    server could not read the call at all.
    """
    if cell.scenario is not Scenario.CONSTRAINT:
        return frozenset({Facet.SHOWN})
    return frozenset({Facet.ADMITTED, Facet.BREACHED if cell.subject[0] == "wire" else Facet.REFUSED})


@dataclass(frozen=True, slots=True)
class Ground:
    """What the code itself says about the surface of a run. ``facts`` is absent where no call can be made."""

    snapshot: RegistrarSnapshot
    tool: str
    facts: SurfaceFacts | None


# What a run shows of a cell: a facet, or the parts of the cell that this one run can show.
type Shown = Facet | frozenset[str] | None
type Assertion = Callable[[Run, ProofCell, Ground], Shown]


@dataclass(frozen=True, slots=True)
class ClaimRule:
    """The assertion behind a claim, and the further obligations that the claim states for a callable surface."""

    kind: RequirementKind
    check: Assertion
    reviewed: Callable[[SurfaceKey], tuple[str, ...]] = field(default=lambda surface: ())
    # What holds for each run of the tool, whatever its surface.
    every: Callable[[Run], None] = field(default=lambda run: None)
    owed: Callable[[ProofCell], frozenset[str]] = field(default=facets_owed)
    # Only a rule for this exact acceptance outcome may answer it.
    acceptance: tuple[Scenario, str] | None = None


# Arguments ------------------------------------------------------------------------------------------------------------


def broken_constraints(schema: SchemaDocument, value: Any) -> frozenset[tuple[str, ...]]:
    """The constraints of one schema that a value breaks, at the paths the floor gives them."""
    found: set[tuple[str, ...]] = set()
    for error in Draft202012Validator(json.loads(schema.json_text)).iter_errors(value):
        path = tuple(str(part) for part in error.absolute_schema_path if part != "$ref")
        if error.validator == "required":
            found.update((*path, str(name)) for name in error.validator_value if name not in error.instance)
        else:
            found.add(path)
    return frozenset(found)


def semantic(run: Run, value: Any, facts: SurfaceFacts | None) -> Any:
    """The tool's own arguments. The strict wire adds a marker for no arguments, and null for a field left alone.

    Over MCP a request may leave the arguments out or send null. Either counts as an empty object.
    """
    if run.surface.member.path is EntryPath.MCP and value is None:
        return {}
    if not run.strict or type(value) is not dict:
        return value
    plain = {key: item for key, item in deepcopy(value).items() if key != EmptyArgumentsMarker().key}
    for address in () if facts is None else facts.widenings:
        layer, _, rest = address.partition(":")
        pointer, _, operation = rest.rpartition(":")
        if (layer, operation) == ("wire", "strip-null"):
            *parents, name = pointer.removeprefix("/").split("/")
            around: list[Any] = [plain]
            for part in parents:
                items = [value for value in around if type(value) is dict and part in value]
                around = (
                    [value[part] for value in items] if part != "*" else [item for value in around if type(value) is list for item in value]
                )
            for item in around:
                if type(item) is dict and name in item and item[name] is None:
                    del item[name]
    return plain


def _wire_constraint(run: Run, path: tuple[str, ...], facts: SurfaceFacts) -> Facet | None:
    """The record says of every decoded call whether it kept the wire schema. Only the tool's own schema refuses it.

    The judge holds each such note to the arguments before it asks any claim.
    """
    assert facts.wire_schema is not None
    shown = None
    for step in run.steps:
        broken, isolated = refusals(facts.wire_schema, step.received, wire=True)
        conformant = None if step.receipt("settled") is None else _record(step)["wire_conformant"]
        if conformant is None:
            assert step.unread, "no record says whether the call kept the wire schema"
            if path in isolated:
                shown = Facet.BREACHED
            continue
        if not broken and step.executed and step.refusal is None:
            shown = shown or Facet.ADMITTED
        elif path in isolated:
            shown = Facet.BREACHED
    return shown


def constraint(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    if cell.scenario is not Scenario.CONSTRAINT:
        return None
    assert ground.facts is not None
    layer, *path = cell.subject
    if layer == "wire":
        return _wire_constraint(run, tuple(path), ground.facts)
    schema = {"semantic": ground.facts.arguments, "model": ground.facts.model_schema}[layer]
    assert schema is not None
    shown = None
    for step in run.steps:
        value = semantic(run, step.received, ground.facts)
        invalid, isolated = refusals(schema, value)
        if invalid and step.executed:
            # The inline blob handler checks the UUID after its argument model admits the string.
            outcome = step.outcome
            assert (
                ground.tool == "wire_blob_inline_ref"
                and isolated == {("properties", "blob_id", "format")}
                and same(step.admitted, value)
                and isinstance(outcome, Failed)
                and outcome.errors[0].code == "inline_blob_id_invalid"
            ), f"admitted a call that breaks {sorted(isolated)}"
            if tuple(path) in isolated:
                shown = Facet.REFUSED
        elif step.executed and step.refusal is None:
            shown = shown or Facet.ADMITTED
        elif tuple(path) in isolated:
            assert step.admitted is None
            shown = Facet.REFUSED
    return shown


def admitted_unchanged(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The tool receives the arguments as sent. The strict marker is not an argument."""
    if cell.scenario is not Scenario.ADMITTED:
        return None
    shown = None
    for step in run.steps:
        # A refusal before the tool has the form of a result. The tool received nothing then.
        if step.executed and step.refusal is None:
            assert same(step.admitted, semantic(run, step.received, ground.facts))
            shown = Facet.SHOWN
    return shown


# Refusals -------------------------------------------------------------------------------------------------------------


def _wire_marker(ground: Ground) -> bool:
    """A strict wire without arguments asks for a marker. It is checked before the tool's own schema."""
    wire = None if ground.facts is None else ground.facts.wire_schema
    return wire is not None and EmptyArgumentsMarker().key in json.loads(wire.json_text)["properties"]


def _schema_refusal(step: Step) -> tuple[str, str]:
    return "schema_validation", "schema_shape"


# What the answer to a refused call may hold: that it failed, the code, the reason, and what helps to repair the call.
_REFUSAL_KEYS = frozenset({"success", "error_code", "error", "validation_errors", "repair_instruction"})


def argument_refusal(run: Run, cell: ProofCell, ground: Ground, expected: Callable[[Step], tuple[str, str]] = _schema_refusal) -> Shown:
    """A refused call names its reason, repairs nothing silently and returns nothing of the tool.

    ``expected`` gives the code and category that a tool with rules beyond its schema owes for a call.
    """
    if cell.kind is not RequirementKind.REFUSAL or cell.scenario is not Scenario.REFUSAL:
        return None
    shown: set[str] = set()
    for step in run.steps:
        if step.unread and run.surface.member.path is EntryPath.WEB:
            # The planner discards such a call, which the shared framing claim holds. An MCP client is answered by the
            # protocol library. The Web answers it itself, and owes it the body that every argument refusal has.
            answer = step.answer()
            assert "success" in answer and answer["success"] is False, "the refusal does not say that the call failed"
            assert "error_code" in answer and answer["error_code"] == step.actual["code"], "the refusal names no stable code"
            assert answer["error"].strip() and answer.keys() <= _REFUSAL_KEYS, "the refusal returns something else"
            shown.add(Facet.ANSWERED)
        if not step.refused_arguments:
            continue
        assert step.admitted is None, "an argument error after admission cannot show a refusal before the tool"
        actual = step.actual
        marker = run.strict and _wire_marker(ground)
        code, category = ("invalid_wire_envelope", "wire_envelope") if marker else expected(step)
        if actual["kind"] == "raised":
            assert (actual["code"], actual["category"]) == (code, category) and actual["safe_message"].strip()
            assert bool(actual["schema_violations"]) is not marker
        else:
            data = actual["members"]["data"]
            assert actual["members"]["success"] is False and actual["members"]["argument_error_category"] == category
            assert data["success"] is False and data["error_code"] == code and data["error"].strip()
            assert data.keys() <= _REFUSAL_KEYS, "the refusal returns something else"
        if run.has_wire:
            answer = step.answer()
            assert answer["success"] is False and answer["error_code"] == code and answer["error"].strip()
            assert answer.keys() <= _REFUSAL_KEYS, "the refusal returns something else"
            assert step.wire["sdk_is_error"] is (True if run.surface.member.path is EntryPath.MCP else None)
        shown.add(Facet.SHOWN)
    return frozenset(shown) or None


# Effects --------------------------------------------------------------------------------------------------------------


# These paths keep a session store. A plain Python call and the MCP server get none, so that nobody can count there.
WITH_STORE = frozenset({EntryPath.WEB, EntryPath.PLANNER})
# What a turn writes whatever its calls do. The recording has these too, and no claim has to name them.
EVERY_TURN: Mapping[str, str] = MappingProxyType(
    {
        "chat_messages.added": "the turn appends its messages and the records of its calls",
        "sessions.updated_at": "the session keeps the time of its last change",
        "token_usage_ledger.added": "each request to a model adds an entry with its cost",
        "quota_provider_attempts.reserved_or_settled": "each request adds a reservation and settles it against its ledger entry",
    }
)
DRAFTS = "composition_states"
PROPOSALS = "composition_proposals"
APPROVALS = "approvals"
REFUSED_CALLS = "composition_rejection_events"
# Each run starts with a row of these, so that it can show that a call left them alone.
COMPARED = frozenset({DRAFTS, PROPOSALS, APPROVALS, "sessions", "blobs", "interpretation_events", "stored_files"})
type Writes = Callable[[Run, Step], Mapping[str, int]]


def measured(step: Step, name: str) -> Any:
    """A value that somebody looked up. A rule never takes ``not measured`` as shown."""
    value = step.resources[name]
    assert value != Missing.NOT_MEASURED, f"nobody measured {name}"
    return value


def refused_call_kept(run: Run, step: Step) -> dict[str, int]:
    """The Web keeps each refused or failed call with its reason, one row for each."""
    return {REFUSED_CALLS: 1} if run.surface.member.path is EntryPath.WEB and not step.succeeded else {}


def writes_only(run: Run, step: Step, named: Mapping[str, int], compared: frozenset[str] = COMPARED) -> None:
    """The call changed the tables that the claim on effects names, each by so many rows, and no other table at all.

    The recording compares every table of the live schema. One that had no row before the call shows nothing, so that the
    tables in ``compared`` need one.
    """
    if run.surface.member.path not in WITH_STORE:
        return
    empty = compared - set(measured(step, "held"))
    assert not empty, f"the session had nothing that a call could change: {sorted(empty)}"
    changed = {name: after - before for name, before, after in measured(step, "changed") if name not in EVERY_TURN}
    unsaid, missing = sorted(changed.keys() - named.keys()), sorted(named.keys() - changed.keys())
    assert not unsaid, f"the call changed what no claim names: {unsaid}"
    assert not missing, f"the claim names what the call did not change: {missing}"
    assert changed == named, f"the call changed other numbers of rows: {changed}"


def _call_changes_nothing(run: Run, step: Step) -> None:
    """The draft and everything else that the session keeps are as before. Only the refused call itself is kept."""
    assert step.unchanged, "the draft changed"
    writes_only(run, step, refused_call_kept(run, step))


def changes_nothing(run: Run) -> None:
    """No call of the run changes anything."""
    for step in run.steps:
        _call_changes_nothing(run, step)


def reads_only(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """Neither a successful nor a refused call changes anything. ``changes_nothing`` asks that of every run."""
    if cell.scenario not in (Scenario.SUCCESS, Scenario.REFUSAL) or cell.kind is not RequirementKind.EFFECTS:
        return None
    assert ground.facts is not None and ground.facts.mutating is False
    shown = None
    for step in run.steps:
        if step.executed:
            assert same(step.actual["members"]["updated_state"], step.before)
        if step.succeeded if cell.scenario is Scenario.SUCCESS else not step.executed:
            shown = Facet.SHOWN
    return shown


# Results --------------------------------------------------------------------------------------------------------------

_LOST = object()


def _position(product: Mapping[str, Any], path: tuple[str, ...]) -> list[Any]:
    """The values at one position, where the object around it is there. A missing key gives ``_LOST``."""
    around: list[Any] = [product]
    for part in path[:-1]:
        if part == "*":
            around = [item for value in around if value is not None for item in (value.values() if isinstance(value, Mapping) else value)]
        else:
            around = [value[part] for value in around if isinstance(value, Mapping) and part in value]
    return [value[path[-1]] if path[-1] in value else _LOST for value in around]


def _finding(entry: Mapping[str, Any]) -> Finding:
    told = {key: value for key, value in entry.items() if value not in (None, [], ())}
    assert {"component", "message", "severity"} <= told.keys() <= {"component", "message", "severity", "error_code"}, (
        f"a finding has other fields: {sorted(told)}"
    )
    return told["component"], told["message"], told["severity"], told.get("error_code")


def _listed(entries: Any) -> tuple[Finding, ...]:
    return tuple(_finding(item) for item in entries)


def _envelope_value(step: Step, path: tuple[str, ...], value: Any) -> None:
    """The keys that every tool answers with, held to the draft that the call left behind."""
    if path == ("success",):
        assert value is True
    elif path == ("version",):
        assert type(value) is int and value == step.after["version"]
    elif path == ("validation",):
        own = findings(step.after)
        assert value["is_valid"] is (not own.errors)
        told = {name: _listed(value[name]) for name in ("errors", "warnings", "suggestions")}
        assert told == {"errors": own.errors, "warnings": own.warnings, "suggestions": own.suggestions}, "the validation differs"
        assert all(value[name] in ([], None) for name in value.keys() - {"is_valid", *told}), "the validation tells more"
    elif path == ("validation_delta",):
        old, new = findings(step.before), findings(step.after)
        if "is_valid" in value:
            # The Python result holds the earlier validation. The wire shows the difference.
            assert (_listed(value["errors"]), _listed(value["warnings"])) == (old.errors, old.warnings)
        else:
            for name, earlier, now in (("errors", old.errors, new.errors), ("warnings", old.warnings, new.warnings)):
                assert set(_listed(value[f"new_{name}"])) == set(now) - set(earlier)
                assert set(_listed(value[f"resolved_{name}"])) == set(earlier) - set(now)
    elif path == ("state",):
        assert value["version"] == step.after["version"]
        assert CompositionState.from_dict(deep_thaw(step.after)).metadata.name == value["metadata"]["name"]
        assert all(len(value[name]) == len(step.after[name]) for name in ("sources", "nodes", "edges", "outputs"))
    elif path == ("isError",):
        assert value is False
    elif path == ("content", "*", "type"):
        assert value == "text"
    elif path == ("content", "*", "text"):
        assert json.loads(value) == step.answer()
    else:
        raise AssertionError(f"no rule for {'/'.join(path)}")


FAILED = "a call that the tool received and that failed"
type _Told = tuple[Any, Any, Any, Any]


def _told(product: Mapping[str, Any]) -> tuple[_Told, ...]:
    """The errors of an answer in their order. The Python result and a wire name these four fields alike."""
    return tuple(
        (entry["component"], entry["message"], entry["severity"], entry["error_code"] if "error_code" in entry else None)
        for entry in product["validation"]["errors"]
    )


def _compare_members(expected: Mapping[str, Any], actual: Mapping[str, Any], place: str, apart: frozenset[str] = frozenset()) -> None:
    for key in (expected.keys() | actual.keys()) - apart:
        assert key in expected and key in actual and same(expected[key], actual[key]), f"{place} differs at {key}"


def _failed_result(run: Run, step: Step) -> dict[str, Any]:
    """Show the Python result as the caller sees it on the two recorded drafts."""
    result = dict(step.product("result"))
    validation = result["validation"]
    # Neither draft has a semantic contract or a duplicate consumer to repair.
    assert not validation["semantic_contracts"] and not validation["edge_contracts"], "the draft has contracts"
    shown = {"is_valid": validation["is_valid"], "semantic_contracts": [], "graph_repair_suggestions": []}
    for name in ("errors", "warnings", "suggestions"):
        shown[name] = [
            {key: value for key, value in entry.items() if key in ValidationEntryDict.__annotations__ and value not in (None, [])}
            for entry in validation[name]
        ]
    result["validation"] = shown
    if run.surface.member.path is EntryPath.MCP:
        result["state"] = step.actual["members"]["updated_state"]
    return result


def fails_cleanly(run: Run) -> None:
    """An unsuccessful result, including a refusal before admission, returns no data and changes nothing.

    Argument errors have their own answer. For other results the call's error comes first, then those of the draft.

    This does not hold for a tool whose declaration names data for a failed call: some failed editing calls return what
    is needed to repair them. The judge accepts no such claim for it. It needs an assertion of its own.

    The model, the Python caller and the stored record get the same errors in the same order. The errors behind the first
    are the ones that the draft had before the call, or none at all if the tool judges a draft of its own.
    """
    for step in run.steps:
        if not step.executed or step.succeeded:
            continue
        members = step.actual["members"]
        errors = _told(members)
        assert errors, "the failed call has no error"
        assert errors[0][0] == "rejected_mutation", "the first error names another component"
        assert errors[0][2] == "high", "the first error has another severity"
        assert "data" not in members, "the failed call returns data"
        own = () if members["_state_validation_withheld"] is True else findings(step.before).errors
        assert errors[1:] == own, f"the errors behind the tool's own are not those of the draft before the call: {errors[1:]}"
        assert members["validation"]["is_valid"] is False, "the failed call calls the draft valid"
        assert same(members["updated_state"], step.before), "the failed call returns another draft"
        _call_changes_nothing(run, step)
        expected = _failed_result(run, step)
        if run.has_wire:
            answer = step.answer()
            assert answer["success"] is False, "the answer does not say that the call failed"
            assert "data" not in answer, "the answer to the failed call has data"
            assert _told(answer) == errors, "the answer has other errors, or another order"
            assert same(answer["version"], step.before["version"]), "the answer names another version of the draft"
            assert step.wire["sdk_is_error"] is (True if run.surface.member.path is EntryPath.MCP else None), "the MCP flag"
            _compare_members(expected, answer, "the answer")
        if step.receipt("settled") is not None:
            kept = json.loads(_record(step)["result_canonical"])
            assert kept["success"] is False and "data" not in kept, "the record says something else of the failed call"
            assert _told(kept) == errors, "the record has other errors, or another order"
            _compare_members(expected, kept, "the record")


def failed_as_stated(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The case states each error. ``fails_cleanly`` holds what every failed call has in common."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (FAILED,):
        return None
    return Facet.SHOWN if any(isinstance(step.outcome, Failed) for step in run.steps) else None


def _wherever_called(surface: SurfaceKey) -> tuple[str, ...]:
    """Each callable surface owes a failed call unless the handler test covers the whole tool."""
    return (FAILED,)


_OWN = frozenset({"data", "affected_nodes", "applied_component", "post_call_hints"})


def result_rule(own_value: Callable[[Run, Step, tuple[str, ...], Any], None]) -> Assertion:
    """Check every position that a successful run fills. ``own_value`` holds the meaning of what the tool itself fills."""

    def check(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
        if cell.scenario not in (Scenario.PRESENT, Scenario.ABSENT):
            return None
        projection, *rest = cell.subject
        ruled = rest[-1] if rest[-1] in (NEVER_ABSENT, NEVER_PRESENT) else None
        path = tuple(rest[:-1] if ruled else rest)
        shown = None
        for step in run.steps:
            if not step.succeeded:
                continue
            for value in _position(step.product(projection), path):
                if ruled == NEVER_PRESENT:
                    assert value is _LOST, f"{'/'.join(path)} is sent"
                    shown = Facet.SHOWN
                elif ruled == NEVER_ABSENT:
                    assert value is not _LOST and value is not None, f"{'/'.join(path)} is missing"
                    shown = Facet.SHOWN
                elif cell.scenario is Scenario.ABSENT:
                    shown = Facet.SHOWN if value is _LOST or value is None else shown
                elif value is not _LOST and value is not None and value not in ("", [], {}):
                    own_value(run, step, path, value) if path[0] in _OWN else _envelope_value(step, path, value)
                    shown = Facet.SHOWN
        return shown

    return check


LEFT_OUT = "left out"
NO_DIFFERENCE: Mapping[str, Any] = MappingProxyType({"new_errors": [], "resolved_errors": [], "new_warnings": [], "resolved_warnings": []})


def _difference(product: Mapping[str, Any]) -> Any:
    """What the call changed in the validation. The Python result holds the earlier validation, a wire the difference."""
    if "validation_delta" not in product:
        return LEFT_OUT
    earlier, now = product["validation_delta"], product["validation"]
    if "is_valid" not in earlier:
        return earlier

    def beyond(entries: list[Any], others: list[Any]) -> list[Any]:
        known = {(item["component"], item["message"]) for item in others}
        return [item for item in entries if (item["component"], item["message"]) not in known]

    return {
        "new_errors": beyond(now["errors"], earlier["errors"]),
        "resolved_errors": beyond(earlier["errors"], now["errors"]),
        "new_warnings": beyond(now["warnings"], earlier["warnings"]),
        "resolved_warnings": beyond(earlier["warnings"], now["warnings"]),
    }


def said(value: Any) -> Any:
    """Hints as a caller reads them. The Python result holds the tools that a hint requires beside its text."""
    return [item["text"] if isinstance(item, Mapping) else item for item in value]


def decided(expected: Callable[[Run, Step], Mapping[str, Any]]) -> Assertion:
    """Hold every envelope key that a tool decides to the value that the tool's own claim states for the call.

    ``expected`` states all of these keys for each call that ran, and ``LEFT_OUT`` for one that must not be there.
    """

    def check(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
        if cell.scenario is not Scenario.DECIDED:
            return None
        projection, key = cell.subject
        shown = None
        for step in run.steps:
            if not step.executed:
                continue
            stated = {name: dict(item) if isinstance(item, Mapping) else item for name, item in expected(run, step).items()}
            assert stated.keys() == DECIDED_KEYS, "the claim does not state every key that a tool decides"
            product = step.product(projection)
            value = _difference(product) if key == "validation_delta" else product[key] if key in product else LEFT_OUT
            value = said(value) if key == "post_call_hints" and value != LEFT_OUT else value
            assert same(value, stated[key]), f"{key} says {value}"
            shown = Facet.SHOWN
        return shown

    return check


def never_filled(*keys: str) -> Assertion:
    """The reviewed claim says why no call can fill these keys. Every successful run then has to leave them empty."""

    def check(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
        if cell.scenario is not Scenario.PRESENT or len(cell.subject) != 2 or cell.subject[1] not in keys:
            return None
        projection, key = cell.subject
        products = [step.product(projection) for step in run.steps if step.succeeded]
        for product in products:
            assert key not in product or product[key] == [], f"{key} is filled"
        return Facet.SHOWN if products else None

    return check


def _as_recorded(tool: str, product: Mapping[str, Any]) -> Mapping[str, Any]:
    """The audit writer stores whole-number schema defaults and bounds such as 90.0 as 90."""
    if tool == "get_plugin_schema" and "data" in product:
        return {**product, "data": json.loads(canonical_json(product["data"]))}
    return product


def carried_unchanged(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The projection shows the envelope of the recorded result. One shared case fills every nested position."""
    if cell.scenario is not Scenario.CARRIED:
        return None
    assert ground.facts is not None
    (projection,) = cell.subject
    (envelope,) = (item for item in ground.facts.carried if item.projection == projection)
    unfilled = set(envelope.paths) - filled_paths(projection)
    assert not unfilled, f"the shared case leaves positions empty: {sorted(unfilled)}"
    shown = None
    for step in run.steps:
        if not step.succeeded:
            continue
        product = step.product(projection)
        _envelope_value(step, ("validation",), product["validation"])
        settled = step.receipt("settled")
        if settled is not None:
            recorded = json.loads(settled["canonical"])
            if "validation" in recorded:
                assert recorded["validation"].keys() <= ToolValidationPayload.__annotations__.keys(), "unknown validation field"
            if projection == "planner" and ground.tool == "get_plugin_schema":
                recorded["data"] = planner_plugin_contract_from_snapshot(read_plugin_schema_wire(recorded["data"])).to_dict()
            if "post_call_hints" in recorded:
                recorded["post_call_hints"] = [hint["text"] for hint in recorded["post_call_hints"]]
            assert ("validation_delta" in product) is ("validation_delta" in recorded), "validation_delta"
            if projection == "result" and "validation_delta" in product:
                told, kept = _difference(product), recorded["validation_delta"]
                assert told.keys() == kept.keys(), "validation_delta"
                assert all([*map(_finding, told[name])] == [*map(_finding, kept[name])] for name in told), "validation_delta"
            _compare_members(_as_recorded(ground.tool, product), recorded, "the record", _BESIDE_THE_RECORD[projection])
        shown = Facet.SHOWN
    return shown


# What one projection has beside the recorded result: the MCP library's own fields. The Python result holds the longer
# form of the validation, which ``_envelope_value`` compares, and the earlier validation in place of the difference, which
# is compared above. It leaves out the draft that MCP adds.
_BESIDE_THE_RECORD: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "result": frozenset({"validation", "validation_delta", "state"}),
        "web": frozenset(),
        "planner": frozenset(),
        "mcp": frozenset({"content", "isError"}),
    }
)


# Records, cache and credit --------------------------------------------------------------------------------------------


def _record(step: Step) -> Mapping[str, Any]:
    settled = step.receipt("settled")
    assert settled is not None
    return dict(json.loads(settled["reloaded_json"]))


def _cache_hit(step: Step) -> bool:
    hit = _record(step)["cache_hit"]
    assert type(hit) is bool, f"the record says {hit!r} of the cache"
    return hit


def _kept_form(run: Run, step: Step, ground: Ground) -> Any:
    """What the record keeps of the arguments. Arguments that could not be taken as they are leave a marker in their place."""
    path = run.surface.member.path
    refused = {"_redaction_status": "invalid_tool_arguments", "error_class": "ToolArgumentError"}
    if step.executed:
        return semantic(run, step.received, ground.facts)
    if step.refusal == "tool_not_offered":
        return {"_redaction_status": "tool_not_offered"}
    if path is EntryPath.MCP:
        return {**refused, "field_count": len(step.received)}
    if type(step.received) is not dict:
        return {"_decoded_non_object": step.received}
    if step.refusal != "invalid_wire_envelope":
        return semantic(run, step.received, ground.facts)
    return refused if path is EntryPath.WEB else {"_invalid_wire_arguments": True, "field_count": len(step.received)}


def _both_ends(cell: ProofCell) -> frozenset[str]:
    """The record of a call that ran and that of a refused one. A plain call has neither."""
    return frozenset({Facet.SHOWN} if cell.subject == ("unaudited",) else {Facet.ADMITTED, Facet.REFUSED})


def recorded(run: Run, cell: ProofCell, ground: Ground) -> Shown:
    """A recorded call keeps what was received and what came of it. A plain Python call has no record."""
    if cell.scenario is not Scenario.AUDIT:
        return None
    if cell.subject == ("unaudited",):
        assert all(item["availability"] == Missing.ABSENT for step in run.steps for item in step.evidence.values())
        return Facet.SHOWN
    shown: set[str] = set()
    for step in run.steps:
        received = step.receipt("received")
        if received is None:
            # Nobody could read the call as one. ``_check_receipts`` holds which calls these are.
            assert step.unread
            continue
        row = _record(step)
        assert same(json.loads(received["canonical"]), _kept_form(run, step, ground)), "the record keeps other arguments"
        assert row["tool_name"] == run.ref.tool.value and row["tool_call_id"] == step.call_id
        assert same(row["version_before"], step.before["version"]), "the record names another version of the draft before the call"
        if step.executed:
            assert same(row["version_after"], step.after["version"]), "the record names another version of the draft"
            assert row["status"] == ("success" if step.succeeded else "failed")
            result, members = json.loads(row["result_canonical"]), _as_recorded(ground.tool, step.actual["members"])
            assert ("data" in result) is ("data" in members) and ("data" not in result or same(result["data"], members["data"]))
        else:
            assert row["status"] == "arg_error" and row["version_after"] is None
            assert row["error_category"] == step.actual["code" if step.unread else "category"]
        shown.add(Facet.ADMITTED if step.executed else Facet.REFUSED)
    return frozenset(shown) or None


def reads_again(run: Run) -> bool:
    """The run is a read and nothing but the same tool's next read. Its recipe leaves the built-in copy out of the request."""
    return len(run.steps) > 1 and all(step.succeeded for step in run.steps)


def repeated_read(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The same read twice in one turn: the Web answers from the cache, and the planner credits new information once.

    The floor takes the subject from the live declaration, so it would follow a tool that lost its cache. This assertion
    does not. A tool that answers a second read in another way needs an assertion of its own.
    """
    if cell.scenario is not Scenario.IDENTITY:
        return None
    if not reads_again(run):
        return None
    first, second = reads = run.steps
    cache, credit = cell.subject
    path = run.surface.member.path
    promised = ("cache" if path is EntryPath.WEB else "no-cache", "credit" if path is EntryPath.PLANNER else "no-credit")
    assert cell.subject == promised, f"the claim promises {promised}, the tool declares {cell.subject}"
    assert same(first.received, second.received)
    assert same(first.actual["members"]["data"], second.actual["members"]["data"])
    hits = [None if step.receipt("settled") is None else _cache_hit(step) for step in reads]
    assert hits == ([False, True] if cache == "cache" else [hits[0]] * 2) and hits[0] is not True
    information = [step.resources["information"] for step in reads]
    if credit == "credit":
        (asked, new), (asked_again, new_again) = information
        assert asked == new == asked_again and asked and new_again == []
    else:
        assert information == [Missing.ABSENT, Missing.ABSENT]
    return Facet.SHOWN


# Reach ----------------------------------------------------------------------------------------------------------------

OMITTED = "omitted from the offer"


def _offered(ground: Ground, surface: SurfaceKey) -> bool:
    names = {
        "web/none": ground.snapshot.web_none,
        "web/openai_strict": ground.snapshot.web_strict,
        "planner/none": ground.snapshot.planner_none,
        "planner/openai_strict": ground.snapshot.planner_strict,
        "mcp/None": ground.snapshot.mcp,
    }
    dialect = surface.member.dialect
    return ground.tool in names[f"{surface.member.path.value}/{None if dialect is None else dialect.value}"]


def listed_and_called(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The tool stands in the list of this path, and a call by that name reaches it."""
    if cell.scenario is not Scenario.PARTICIPATION or not any(step.succeeded for step in run.steps):
        return None
    assert cell.capability in (SurfaceCapability.LISTED, SurfaceCapability.OFFERED) and _offered(ground, run.surface)
    return Facet.SHOWN


def never_proposed(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A read is answered in its turn, also where the user approves each change. So no approval can replay it."""
    if cell.scenario not in (Scenario.EXCLUDED, Scenario.SIBLING):
        return None
    if cell.scenario is Scenario.SIBLING:
        # The same call on the surface beside the excluded one: it reaches the tool, so that the exclusion is no accident.
        return Facet.SHOWN if any(step.succeeded for step in run.steps) else None
    assert run.surface.lifecycle is Lifecycle.STAGE
    for step in run.steps:
        assert step.succeeded, "the call was not answered at once"
        # The rule on effects holds that the call changes no table, and that the session has a proposal to change.
        assert PROPOSALS in measured(step, "held"), "the session had no proposal that a call could change"
        assert PROPOSALS not in {name for name, *_ in measured(step, "changed")}, "the call left a proposal"
    return Facet.SHOWN


def assert_refused_outside_the_offer(run: Run, step: Step, ground: Ground) -> None:
    """The planner refuses a call to a tool that it did not offer. The record keeps no arguments.

    Nor does it keep a word on their form. ``_missing_parts`` holds that before any claim is asked.
    """
    received, row, answer = step.receipt("received"), _record(step), step.answer()
    assert received is not None and same(json.loads(received["canonical"]), _kept_form(run, step, ground))
    assert row["status"] == "arg_error" and row["error_category"] == "tool_not_offered"
    assert answer["error"] == "This tool was not offered in this request. Nothing ran and nothing changed."
    assert step.unchanged and step.admitted is None


def refused_when_omitted(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A turn whose offer leaves the tool out refuses its call and says so, to the model and in the record of its attempt."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (OMITTED,) or run.surface.offer_profile is not OfferProfile.NARROWED:
        return None
    for step in run.steps:
        assert step.actual["kind"] == "raised" and step.actual["code"] == "tool_not_offered"
        answer = step.answer()
        assert answer["success"] is False, "the refusal does not say that the call failed"
        assert answer["error_code"] == "tool_not_offered" and ground.tool not in json.dumps(answer)
        assert "tool_not_offered" in step.resources["attempt"], "the record of the attempt does not say why it names nothing"
        assert_refused_outside_the_offer(run, step, ground)
    return Facet.SHOWN


def _omissible(surface: SurfaceKey) -> tuple[str, ...]:
    return (OMITTED,) if surface.member.path is EntryPath.PLANNER else ()


INSTRUCTED = "the call that a refusal asks for"


def instruction_followed(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A refusal may say which call to make instead. The very next call is that one, and it is admitted."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (INSTRUCTED,) or not run.has_wire:
        return None
    shown = None
    for refused, following in pairwise(run.steps):
        if refused.unread or not refused.refused_arguments:
            continue
        told = instructed_arguments(refused.answer(), refused.received)
        if told is None:
            continue
        assert same(following.received, told), "the next call is not the one that the refusal asks for"
        assert following.admitted is not None and following.succeeded, "the call that the refusal asks for was refused"
        shown = Facet.SHOWN
    return shown


def _answered(surface: SurfaceKey) -> tuple[str, ...]:
    """Each of these paths answers a model, on its own wire and in its own words."""
    return (INSTRUCTED,) if surface.member.path in (EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP) else ()


DECIDED_FIRST = ("the user accepts first", "the user rejects first")
_PENDING = "approval_proposal_pending"


def decision_followed(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """While a change waits, the refusal of the next one says what the user has to decide. Then the same call is admitted."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject[0] not in DECIDED_FIRST:
        return None
    shown = None
    for waits, refused, asked in zip(run.steps, run.steps[1:], run.steps[2:], strict=False):
        answer = {} if refused.unread or refused.refused_arguments else refused.answer()
        if not answer or answer["success"] or [error["error_code"] for error in answer["validation"]["errors"]] != [_PENDING]:
            continue
        told = instructed_decision(answer)
        assert told is not None, "the refusal does not say what the user has to decide"
        proposal, verb = told
        assert proposal == waits.answer()["data"]["proposal_id"], "the refusal names another proposal"
        assert same(asked.received, refused.received) and asked.admitted is not None and asked.succeeded, "the same call was refused again"
        if cell.subject[0].startswith(f"the user {verb}s"):
            shown = Facet.SHOWN
    return shown


def _staged(surface: SurfaceKey) -> tuple[str, ...]:
    return DECIDED_FIRST if surface.lifecycle is Lifecycle.STAGE else ()


NO_OBJECT = "arguments that are not an object"
# The code that JSON-RPC 2.0 reserves for invalid parameters.
_INVALID_PARAMS = "-32602"


def refused_by_the_protocol(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """Over MCP such a request never becomes a tool call. The protocol library answers it, nothing runs, nothing is recorded."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (NO_OBJECT,):
        return None
    shown = None
    for step in run.steps:
        if step.unread:
            assert step.actual["boundary"] == FrameBoundary.MCP_REQUEST and step.actual["code"] == _INVALID_PARAMS
            assert step.unchanged and step.admitted is None and type(step.received) is not dict
            assert all(step.receipt(name) is None for name in step.evidence), "the server kept a record of the call"
            shown = Facet.SHOWN
    return shown


def _answered_by_the_library(surface: SurfaceKey) -> tuple[str, ...]:
    return (NO_OBJECT,) if surface.member.path is EntryPath.MCP else ()


MARKER = "the strict marker as an argument on the plain wire"


def marker_is_an_argument(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The marker of a strict call without arguments means nothing on the plain wire. The tool refuses it as any argument."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (MARKER,):
        return None
    sent = [step for step in run.steps if same(step.received, {EmptyArgumentsMarker().key: True})]
    for step in sent:
        assert step.refused_arguments and step.refusal == "schema_validation", "the plain wire admits the marker"
    return Facet.SHOWN if sent else None


def _plain_wire(surface: SurfaceKey) -> tuple[str, ...]:
    return (MARKER,) if surface.member.dialect is ToolContractDialect.NONE and surface.lifecycle is Lifecycle.CALL else ()


SHARED_RULES: Mapping[str, ClaimRule] = MappingProxyType(
    {
        "constraint": ClaimRule(RequirementKind.ARGUMENTS, constraint),
        "marker_is_an_argument": ClaimRule(RequirementKind.ARGUMENTS, marker_is_an_argument, _plain_wire),
        "admitted_unchanged": ClaimRule(RequirementKind.ARGUMENTS, admitted_unchanged),
        "argument_refusal": ClaimRule(RequirementKind.REFUSAL, argument_refusal),
        "failed_as_stated": ClaimRule(RequirementKind.REFUSAL, failed_as_stated, _wherever_called, every=fails_cleanly),
        "instruction_followed": ClaimRule(RequirementKind.REFUSAL, instruction_followed, _answered),
        "decision_followed": ClaimRule(RequirementKind.REFUSAL, decision_followed, _staged),
        "refused_by_the_protocol": ClaimRule(RequirementKind.REFUSAL, refused_by_the_protocol, _answered_by_the_library),
        "reads_only": ClaimRule(RequirementKind.EFFECTS, reads_only, every=changes_nothing),
        "recorded": ClaimRule(RequirementKind.EVIDENCE, recorded, owed=_both_ends),
        "repeated_read": ClaimRule(RequirementKind.IDENTITY, repeated_read),
        "carried_unchanged": ClaimRule(RequirementKind.RESULT, carried_unchanged),
        "listed_and_called": ClaimRule(RequirementKind.REACH, listed_and_called),
        "never_proposed": ClaimRule(RequirementKind.REACH, never_proposed),
        "refused_when_omitted": ClaimRule(RequirementKind.REACH, refused_when_omitted, _omissible),
    }
)
