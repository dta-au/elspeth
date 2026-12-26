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

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Lifecycle, OfferProfile, SurfaceCapability, SurfaceKey
from elspeth.web.composer.tool_dictionary.floor import DECIDED_KEYS, NEVER_ABSENT, NEVER_PRESENT, SurfaceFacts
from elspeth.web.composer.tool_dictionary.records import ProofCell, RequirementKind, Scenario, SchemaDocument
from elspeth.web.composer.tools.wire_projection import EmptyArgumentsMarker
from tests.unit.web.composer.tool_dictionary.carried_envelope import filled_paths
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step, same
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments, instructed_decision
from tests.unit.web.composer.tool_dictionary.observations import FrameBoundary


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
    owed: Callable[[ProofCell], frozenset[str]] = field(default=facets_owed)


# Arguments ------------------------------------------------------------------------------------------------------------


def _broken(schema: SchemaDocument, value: Any) -> frozenset[tuple[str, ...]]:
    """The constraints of one schema that a value breaks, at the paths the floor gives them."""
    found: set[tuple[str, ...]] = set()
    for error in Draft202012Validator(json.loads(schema.json_text)).iter_errors(value):
        path = tuple(str(part) for part in error.absolute_schema_path if part != "$ref")
        if error.validator == "required":
            found.update((*path, str(name)) for name in error.validator_value if name not in error.instance)
        else:
            found.add(path)
    return frozenset(found)


def _isolates(broken: frozenset[tuple[str, ...]], target: tuple[str, ...]) -> bool:
    """Only the target is broken. A wrong type also misses the allowed values of the same position."""
    beside = {(*target[:-1], keyword) for keyword in ("enum", "const")} if target[-1] == "type" else set()
    return target in broken and broken - {target} <= beside


def semantic(run: Run, value: Any, facts: SurfaceFacts | None) -> Any:
    """The tool's own arguments. The strict wire adds a marker for no arguments, and null for a field left alone."""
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
    """The record says of every decoded call whether it kept the wire schema. Only the tool's own schema refuses it."""
    assert facts.wire_schema is not None
    shown = None
    for step in run.steps:
        broken = _broken(facts.wire_schema, step.received)
        conformant = None if step.receipt("settled") is None else _record(step)["wire_conformant"]
        if conformant is None:
            assert step.unread, "no record says whether the call kept the wire schema"
            if _isolates(broken, path):
                shown = Facet.BREACHED
            continue
        assert conformant is not bool(broken), f"the record says {conformant} of a call that breaks {sorted(broken)}"
        if not broken and step.executed:
            shown = shown or Facet.ADMITTED
        elif _isolates(broken, path):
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
        broken = _broken(schema, semantic(run, step.received, ground.facts))
        if step.executed:
            assert not broken, f"admitted a call that breaks {sorted(broken)}"
            shown = shown or Facet.ADMITTED
        elif _isolates(broken, tuple(path)):
            assert step.admitted is None
            shown = Facet.REFUSED
    return shown


def admitted_unchanged(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The tool receives the arguments as sent. The strict marker is not an argument."""
    if cell.scenario is not Scenario.ADMITTED:
        return None
    shown = None
    for step in run.steps:
        if step.executed and step.admitted is None:
            # The turn's cache answered. The tool received nothing.
            # The cache answered, or the server refused the call before it looked at the arguments.
            assert _cache_hit(step) or not step.succeeded
        elif step.executed:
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


def argument_refusal(run: Run, cell: ProofCell, ground: Ground, expected: Callable[[Step], tuple[str, str]] = _schema_refusal) -> Shown:
    """A refused call names its reason, repairs nothing silently and returns nothing of the tool.

    ``expected`` gives the code and category that a tool with rules beyond its schema owes for a call.
    """
    if cell.kind is not RequirementKind.REFUSAL:
        return None
    shown: set[str] = set()
    for step in run.steps:
        if step.unread and run.surface.member.path is EntryPath.WEB:
            # The planner discards such a call, which the shared framing claim holds. An MCP client is answered by the
            # protocol library. The Web answers it itself, and owes it the body that every argument refusal has.
            answer = step.answer()
            assert "success" in answer and answer["success"] is False, "the refusal does not say that the call failed"
            assert "error_code" in answer and answer["error_code"] == step.actual["code"], "the refusal names no stable code"
            assert answer["error"].strip()
            shown.add(Facet.ANSWERED)
        if not step.refused_arguments:
            continue
        assert step.admitted is None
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
        if run.has_wire:
            answer = step.answer()
            assert answer["success"] is False and answer["error_code"] == code and answer["error"].strip()
            assert "data" not in answer and step.wire["sdk_is_error"] is (True if run.surface.member.path is EntryPath.MCP else None)
        shown.add(Facet.SHOWN)
    return frozenset(shown) or None


# Effects --------------------------------------------------------------------------------------------------------------


# These paths keep a session store with proposals, files and reviews. The other paths have none that a call could change.
_WITH_STORE = frozenset({EntryPath.WEB, EntryPath.PLANNER})


def reads_only(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """Neither a successful nor a refused call changes the draft, a proposal, a file or a review."""
    if cell.scenario not in (Scenario.SUCCESS, Scenario.REFUSAL) or cell.kind is not RequirementKind.EFFECTS:
        return None
    assert ground.facts is not None and ground.facts.mutating is False
    shown = None
    for step in run.steps:
        assert step.unchanged
        for name in ("pending_proposals", "blob_writes", "review_writes"):
            pair = step.resources[name]
            assert pair is not None or run.surface.member.path not in _WITH_STORE, f"nobody counted {name}"
            assert pair is None or pair[0] == pair[1], name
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
            around = [item for value in around for item in value]
        else:
            around = [value[part] for value in around if part in value]
    return [value[path[-1]] if path[-1] in value else _LOST for value in around]


def _own_validation(step: Step) -> Any:
    return CompositionState.from_dict(deep_thaw(step.after)).validate()


def _envelope_value(step: Step, path: tuple[str, ...], value: Any) -> None:
    """The keys that every tool answers with, held to the draft that the call left behind."""
    if path == ("success",):
        assert value is True
    elif path == ("version",):
        assert type(value) is int and value == step.after["version"]
    elif path == ("validation",):
        own = _own_validation(step)
        assert value["is_valid"] is own.is_valid
        for name, entries in (("errors", own.errors), ("warnings", own.warnings), ("suggestions", own.suggestions)):
            assert [(item["component"], item["message"]) for item in value[name]] == [(item.component, item.message) for item in entries]
    elif path == ("validation_delta",):
        before = CompositionState.from_dict(deep_thaw(step.before)).validate()
        if "is_valid" in value:
            # The Python result holds the earlier validation. The wire shows the difference.
            earlier = {(item["component"], item["message"]) for item in value["errors"]}
            assert earlier == {(item.component, item.message) for item in before.errors}
        else:
            own = _own_validation(step)
            old, new = ({(item.component, item.message) for item in entries} for entries in (before.errors, own.errors))
            assert {(item["component"], item["message"]) for item in value["new_errors"]} == new - old
            assert {(item["component"], item["message"]) for item in value["resolved_errors"]} == old - new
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
        if settled is not None and projection != "result":
            recorded = json.loads(settled["canonical"])
            if "post_call_hints" in recorded:
                recorded["post_call_hints"] = [hint["text"] for hint in recorded["post_call_hints"]]
            for key in {path[0] for path in envelope.paths} - {"state"}:
                assert (key in product) is (key in recorded) and (key not in product or same(product[key], recorded[key])), key
        shown = Facet.SHOWN
    return shown


# Records, cache and credit --------------------------------------------------------------------------------------------


def _record(step: Step) -> Mapping[str, Any]:
    settled = step.receipt("settled")
    assert settled is not None
    return dict(json.loads(settled["reloaded_json"]))


def _cache_hit(step: Step) -> bool:
    return bool(_record(step)["cache_hit"])


def recorded(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A recorded call keeps what was received and what came of it. A plain Python call has no record."""
    if cell.scenario is not Scenario.AUDIT:
        return None
    if cell.subject == ("unaudited",):
        assert all(item["availability"] == "not-applicable" for step in run.steps for item in step.evidence.values())
        return Facet.SHOWN
    shown: set[bool] = set()
    for step in run.steps:
        if step.unread:
            continue
        received, row = step.receipt("received"), _record(step)
        assert received is not None and row["tool_name"] == run.ref.tool.value and row["tool_call_id"] == step.call_id
        assert row["version_before"] == step.before["version"]
        if step.executed:
            assert same(json.loads(received["canonical"]), semantic(run, step.received, ground.facts))
            assert row["version_after"] == step.after["version"], "the record names another version of the draft"
            assert row["status"] == ("success" if step.succeeded else "failed")
            result, members = json.loads(row["result_canonical"]), step.actual["members"]
            assert ("data" in result) is ("data" in members) and ("data" not in result or same(result["data"], members["data"]))
        else:
            assert row["status"] == "arg_error" and row["version_after"] is None
            assert row["error_category"] == step.actual["category"]
        shown.add(step.executed)
    # One run shows either half. The claim names both.
    return Facet.SHOWN if shown else None


def repeated_read(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The same read twice in one turn: the Web answers from the cache, and the planner credits new information once.

    The floor takes the subject from the live declaration, so it would follow a tool that lost its cache. This assertion
    does not. A tool that answers a second read in another way needs an assertion of its own.
    """
    if cell.scenario is not Scenario.IDENTITY:
        return None
    reads = [step for step in run.steps if step.succeeded]
    if len(reads) < 2 or len(reads) != len(run.steps):
        return None
    first, second = reads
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
        assert information == [None, None]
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
    """A read is answered in its turn. It never waits for approval, so that no approval can replay it."""
    if cell.scenario not in (Scenario.EXCLUDED, Scenario.SIBLING):
        return None
    if cell.scenario is Scenario.SIBLING:
        # The same call on the surface beside the excluded one: it reaches the tool, so that the exclusion is no accident.
        return Facet.SHOWN if any(step.succeeded for step in run.steps) else None
    assert ground.tool not in ground.snapshot.proposal
    for step in run.steps:
        assert step.resources["pending_proposals"] == [0, 0]
    return Facet.SHOWN


def refused_when_omitted(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A turn whose offer leaves the tool out refuses its call and says so, to the model and in the record of its attempt."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (OMITTED,) or run.surface.offer_profile is not OfferProfile.NARROWED:
        return None
    for step in run.steps:
        assert step.actual["kind"] == "raised" and step.actual["code"] == "tool_not_offered"
        answer = step.answer()
        assert (answer["success"], answer["error_code"]) == (False, "tool_not_offered") and ground.tool not in json.dumps(answer)
        assert "tool_not_offered" in step.resources["attempt"], "the record of the attempt does not say why it names nothing"
        assert step.unchanged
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
            assert step.unchanged and step.admitted is None
            assert all(step.receipt(name) is None for name in step.evidence), "the server kept a record of the call"
            shown = Facet.SHOWN
    return shown


def _answered_by_the_library(surface: SurfaceKey) -> tuple[str, ...]:
    return (NO_OBJECT,) if surface.member.path is EntryPath.MCP else ()


SHARED_RULES: Mapping[str, ClaimRule] = MappingProxyType(
    {
        "constraint": ClaimRule(RequirementKind.ARGUMENTS, constraint),
        "admitted_unchanged": ClaimRule(RequirementKind.ARGUMENTS, admitted_unchanged),
        "argument_refusal": ClaimRule(RequirementKind.REFUSAL, argument_refusal),
        "instruction_followed": ClaimRule(RequirementKind.REFUSAL, instruction_followed, _answered),
        "decision_followed": ClaimRule(RequirementKind.REFUSAL, decision_followed, _staged),
        "refused_by_the_protocol": ClaimRule(RequirementKind.REFUSAL, refused_by_the_protocol, _answered_by_the_library),
        "reads_only": ClaimRule(RequirementKind.EFFECTS, reads_only),
        "recorded": ClaimRule(RequirementKind.EVIDENCE, recorded),
        "repeated_read": ClaimRule(RequirementKind.IDENTITY, repeated_read),
        "carried_unchanged": ClaimRule(RequirementKind.RESULT, carried_unchanged),
        "listed_and_called": ClaimRule(RequirementKind.REACH, listed_and_called),
        "never_proposed": ClaimRule(RequirementKind.REACH, never_proposed),
        "refused_when_omitted": ClaimRule(RequirementKind.REACH, refused_when_omitted, _omissible),
    }
)
