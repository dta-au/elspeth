"""Build claims over live runs for the tests of the binder and of the claim rules."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot, inventory_records
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import FloorAssessment, InventoryRecord
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    CaseInputs,
    ClaimOwner,
    EntryDocument,
    ImplementationBasis,
    ObservationBinding,
    ReviewedCase,
    ReviewedClaim,
    parse_shared,
)
from tests.unit.web.composer.tool_dictionary.binder import RULES, assess_tool
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step
from tests.unit.web.composer.tool_dictionary.web_cases import _arguments

_SHARED = parse_shared(Path(__file__).parents[5] / "config/cicd/composer-tool-contracts/shared.yaml")
_OWNER = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools.generation", "get_expression_grammar"))


def sample_claim(tool: ToolId, assertion: str, cases: tuple[str, ...], runs: tuple[Run, ...]) -> ReviewedClaim:
    rows = []
    for case in cases:
        # Outside the offer nothing is decoded, so that the call is the same on every wire.
        strict = "{}" if case == "omitted" else json.dumps(_arguments(tool.value, case, True))
        # A case about the marker exists on the strict wire alone.
        text = INPUTS[tool.value, case] if (tool.value, case) in INPUTS else strict
        named = tuple(ObservationBinding(case, run.ref.variant_id) for run in runs if run.ref.case_id == case)
        rows.append(ReviewedCase(case, "observe_case", assertion, CaseInputs(text, text, strict), named))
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


def assess_sample(live: RegistrarSnapshot, runs: tuple[Run, ...], entry: EntryDocument) -> FloorAssessment:
    return assess_tool(live, sample_record(live, entry), entry, _SHARED, runs)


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
            }
            change(step)
            run = replace(run, steps=(*run.steps[:call], Step(**step), *run.steps[call + 1 :]))
        found.append(run)
    assert found != list(runs)
    return tuple(found)
