"""What the expression reference has to mean. The truth of its text is checked against the expression language."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from types import MappingProxyType
from typing import Any

from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, OfferProfile, SurfaceKey
from elspeth.web.composer.tool_dictionary.records import ProofCell, RequirementKind, Scenario
from elspeth.web.composer.tools import get_expression_grammar
from tests.unit.web.composer.tool_dictionary.claim_rules import (
    LEFT_OUT,
    ClaimRule,
    Facet,
    Ground,
    decided,
    never_filled,
    reads_again,
    result_rule,
)
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step
from tests.unit.web.composer.tool_dictionary.reference_sentences import check_reference


@cache
def _true_of_the_language(text: str) -> bool:
    """Every sentence of the text is in the table, and the language does what each one says."""
    check_reference(text)
    return True


def _own_value(run: Run, step: Step, path: tuple[str, ...], value: Any) -> None:
    assert path[0] == "data", f"a read fills {path[0]}"
    text = value["grammar"] if path == ("data",) else value
    if path == ("data",):
        assert set(value) == {"grammar"}
    assert text == get_expression_grammar() and _true_of_the_language(text)


def _nothing_but_the_reference(run: Run, step: Step) -> Mapping[str, Any]:
    """The reference says nothing about the draft but which version it is."""
    return {
        "version": step.before["version"],
        "affected_nodes": [],
        "applied_component": LEFT_OUT,
        "post_call_hints": LEFT_OUT,
        "validation_delta": LEFT_OUT,
    }


def reference_is_taught(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The reference itself, and the description that promises it. A strict description also shows the exact call."""
    if cell.scenario is not Scenario.TEACHING:
        return None
    (span,) = cell.subject
    shown = None
    for step in run.steps:
        if not step.succeeded:
            continue
        text = step.product("result")["data"]["grammar"]
        assert _true_of_the_language(text)
        if span != text:
            assert "The result carries the full reference text under `grammar`." in span and text == get_expression_grammar()
            (uses,) = (line.removeprefix("Applies to ") for line in text.splitlines() if line.startswith("Applies to "))
            assert f"the expression syntax reference for {uses} " in span, "the description does not name every use"
            assert not run.strict or f"Call it with {json.dumps(step.received)} exactly." in span
        shown = Facet.SHOWN
    return shown


ATTEMPT = "the planner's record of what a call asked for"
UNREAD = "the planner's record of a call whose wire form it could not read"
_ASKED = ["expression.grammar"]
_BROKEN_WIRE = "invalid_wire_envelope"


def attempt_recorded(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The record names what a call asked for as soon as its wire form could be read, also if the tool then refuses it.

    A usual request carries the reference already, so that no call brings new information. The request of a repeated read
    does not, so that its first read brings it.
    """
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (ATTEMPT,) or run.surface.offer_profile is OfferProfile.NARROWED:
        return None
    for index, step in enumerate(run.steps):
        asked, new = step.resources["information"]
        assert asked == ([] if step.unread or _broke_the_wire(step) else _ASKED), (asked, step.received)
        assert new == (_ASKED if index == 0 and reads_again(run) else []), (new, step.received)
    return Facet.SHOWN


def attempt_says_unread(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A record that names nothing says why: the reply was no call, or the call broke the wire form."""
    if cell.scenario is not Scenario.REVIEWED or cell.subject != (UNREAD,) or run.surface.offer_profile is OfferProfile.NARROWED:
        return None
    shown = None
    for step in run.steps:
        ended = step.resources["attempt"]
        assert (_BROKEN_WIRE in ended) is _broke_the_wire(step), (ended, step.received)
        assert (ended == ["malformed_response"] * 2) is step.unread, (ended, step.received)
        if step.unread or _broke_the_wire(step):
            shown = Facet.SHOWN
    return shown


def _broke_the_wire(step: Step) -> bool:
    return bool(step.refused_arguments and step.actual["code"] == _BROKEN_WIRE)


def _planned(surface: SurfaceKey) -> tuple[str, ...]:
    return (ATTEMPT,) if surface.member.path is EntryPath.PLANNER else ()


def _planned_unread(surface: SurfaceKey) -> tuple[str, ...]:
    return (UNREAD,) if surface.member.path is EntryPath.PLANNER else ()


GRAMMAR_RULES: Mapping[str, ClaimRule] = MappingProxyType(
    {
        "reference_returned": ClaimRule(RequirementKind.RESULT, result_rule(_own_value)),
        "read_decides_nothing": ClaimRule(RequirementKind.RESULT, decided(_nothing_but_the_reference)),
        "read_fills_no_change_keys": ClaimRule(
            RequirementKind.RESULT,
            never_filled("affected_nodes", "applied_component", "post_call_hints", "runtime_preflight", "validation_delta"),
        ),
        "reference_is_taught": ClaimRule(RequirementKind.TEACHING, reference_is_taught),
        "attempt_recorded": ClaimRule(RequirementKind.EVIDENCE, attempt_recorded, _planned),
        "attempt_says_unread": ClaimRule(RequirementKind.EVIDENCE, attempt_says_unread, _planned_unread),
    }
)
