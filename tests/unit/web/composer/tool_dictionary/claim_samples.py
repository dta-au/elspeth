"""Build claims over live runs for the tests of the binder and of the claim rules."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot, inventory_records
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import FloorAssessment, InventoryRecord
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    ClaimOwner,
    EntryDocument,
    ExcusedRun,
    FindingBasis,
    ImplementationBasis,
    ReviewedCase,
    ReviewedClaim,
    StatedCall,
    StatedRun,
    parse_shared,
)
from tests.unit.web.composer.tool_dictionary.binder import RULES, assess_tool, incomplete_call, live_constraints, silent_runs
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step

_SHARED = parse_shared(Path(__file__).parents[5] / "config/cicd/composer-tool-contracts/shared.yaml")
_OWNER = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools.generation", "get_expression_grammar"))


def _sample_run(run: Run) -> StatedRun:
    calls = []
    for number, step in enumerate(run.steps, 1):
        try:
            outcome = step.outcome
        except ValueError as error:
            raise incomplete_call(run, number, error) from error
        calls.append(StatedCall(None if step.left_out else json.dumps(step.received), outcome))
    return StatedRun(run.ref.variant_id, tuple(calls))


def sample_claim(tool: ToolId, assertion: str, cases: tuple[str, ...], runs: tuple[Run, ...]) -> ReviewedClaim:
    """State the calls of each run as the run made them, so that only the rules decide what a sample earns."""
    rows = []
    for case in cases:
        named = tuple(_sample_run(run) for run in runs if run.ref.case_id == case)
        rows.append(ReviewedCase(case, "observe_case", named))
    kind = RULES[assertion].kind
    return ReviewedClaim(
        f"{kind.value}.{assertion}", kind, "rule", ImplementationBasis(None), (ClaimOwner(_OWNER, None),), assertion, (), tuple(rows), ()
    )


def sample_entry(tool: ToolId, runs: tuple[Run, ...], claims: Mapping[str, tuple[str, ...]]) -> EntryDocument:
    return EntryDocument(tool, tuple(sample_claim(tool, name, cases, runs) for name, cases in claims.items()))


def sample_record(live: RegistrarSnapshot, entry: EntryDocument) -> InventoryRecord:
    others = tuple(EntryDocument(ToolId(name), entry.claims) for name in sorted(live.universe - {entry.namespace.value}))
    (record,) = (record for record in inventory_records(live, (entry, *others)) if record.tool == entry.namespace)
    return record


def excused(live: RegistrarSnapshot, runs: tuple[Run, ...], entry: EntryDocument) -> EntryDocument:
    """Excuse every silent run. A sample seldom has all the claims and runs that a real tool has."""
    record, claims = sample_record(live, entry), []
    for claim in entry.claims:
        if isinstance(claim, ReviewedClaim) and not isinstance(claim.basis, FindingBasis) and claim.assertion_id in RULES and claim.cases:
            silent = {(ref.case_id, ref.variant_id) for ref in silent_runs(live, record, claim, runs)}
            cases = tuple(
                replace(
                    case, excused=tuple(ExcusedRun(run.variant_id, "sample") for run in case.runs if (case.id, run.variant_id) in silent)
                )
                for case in claim.cases
            )
            claim = replace(claim, cases=cases)
        claims.append(claim)
    return replace(entry, claims=tuple(claims))


def constrained(live: RegistrarSnapshot, entry: EntryDocument) -> EntryDocument:
    """State the constraints as the live schemas have them. Only a real claim file writes them out by hand."""
    stated = live_constraints(live, sample_record(live, entry))
    claims = (
        replace(claim, constraints=stated) if isinstance(claim, ReviewedClaim) and claim.assertion_id == "constraint" else claim
        for claim in entry.claims
    )
    return replace(entry, claims=tuple(claims))


def assess_sample(live: RegistrarSnapshot, runs: tuple[Run, ...], entry: EntryDocument) -> FloorAssessment:
    entry = excused(live, runs, constrained(live, entry))
    return assess_tool(live, sample_record(live, entry), entry, _SHARED, runs)


def rewritten(evidence: dict[str, Any], name: str, canonical: str) -> None:
    """Give a receipt another text and write it into the reloaded record too, as the recorder would have done."""
    key = {"received": "arguments", "settled": "result"}[name]
    digest = sha256(canonical.encode()).hexdigest()
    evidence[name].update(canonical=canonical, digest=digest)
    for item in (evidence["received"], evidence["settled"]):
        if item["availability"] == "present":
            item["reloaded_json"] = json.dumps({**json.loads(item["reloaded_json"]), f"{key}_canonical": canonical, f"{key}_hash": digest})


def altered(runs: tuple[Run, ...], case: str, variant: str, change: Callable[[dict[str, Any]], None], *, call: int = 0) -> tuple[Run, ...]:
    """Change one call of an approved run and leave everything else as it is."""
    found = []
    for run in runs:
        if (run.ref.case_id, run.ref.variant_id) == (case, variant):
            first = deepcopy(run.steps[call])
            step = {
                "call_id": first.call_id,
                "received": first.received,
                "admitted": first.admitted,
                "actual": first.actual,
                "wire": first.wire,
                "before": first.before,
                "after": first.after,
                "resources": first.resources,
                "evidence": first.evidence,
                "left_out": first.left_out,
            }
            change(step)
            run = replace(run, steps=(*run.steps[:call], Step(**step), *run.steps[call + 1 :]))
        found.append(run)
    # Python takes 1, 1.0 and True for equal, and a change from one to the other is a change here.
    assert repr(found) != repr(list(runs))
    return tuple(found)


def stores(name: str, before: int, after: float) -> Callable[[dict[str, Any]], None]:
    """The recording says that the call changed this table."""

    def change(step: dict[str, Any]) -> None:
        step["resources"]["changed"] = [row for row in step["resources"]["changed"] if row[0] != name] + [[name, before, after]]

    return change


def leaves(name: str) -> Callable[[dict[str, Any]], None]:
    """The recording says nothing of a change of this table."""

    def change(step: dict[str, Any]) -> None:
        step["resources"]["changed"] = [row for row in step["resources"]["changed"] if row[0] != name]

    return change


def had_none(name: str) -> Callable[[dict[str, Any]], None]:
    """The recording says that this table had no row before the call."""

    def change(step: dict[str, Any]) -> None:
        step["resources"]["held"].remove(name)

    return change
