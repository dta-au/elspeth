"""What the claims about metadata edits earn while each edit waits for the user, and what takes it away again."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Lifecycle
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import FloorAssessment, ProofCell, RequirementKind, Scenario
from tests.unit.web.composer.tool_dictionary.approval_cases import run_staged_case
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, assess_sample, leaves, sample_entry, stores
from tests.unit.web.composer.tool_dictionary.evidence import Run, decode_runs
from tests.unit.web.composer.tool_dictionary.observations import REVISION, case_bytes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_TOOL = ToolId("set_metadata")
_SENT = ("rename", "empty", "repeat", "extra")
_CLAIMS: dict[str, tuple[str, ...]] = {
    "stages_an_edit": _SENT,
    "metadata_receipt": ("rename", "empty"),
    "staged_receipt_says_unchanged": ("rename", "empty"),
    "metadata_decides": ("rename", "empty", "repeat"),
    "metadata_never_fills": ("rename", "empty"),
    "repeated_edit": ("repeat",),
}


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


async def _runs(live: RegistrarSnapshot, root: Path) -> tuple[Run, ...]:
    found: list[Run] = []
    for case in _SENT:
        found.extend(decode_runs(case_bytes(_TOOL, case, REVISION, await run_staged_case(live, root / case, case)), _TOOL, case))
    return tuple(found)


def _owed(result: FloorAssessment, *kinds: RequirementKind) -> set[ProofCell]:
    return {
        cell
        for cell in result.missing
        if cell.surface.member.path is EntryPath.WEB and cell.surface.lifecycle is Lifecycle.STAGE and cell.kind in kinds
    }


@pytest.mark.asyncio
async def test_staged_edits_earn_their_claims_and_lose_them_with_a_false_run(live: RegistrarSnapshot, tmp_path: Path) -> None:
    runs = await _runs(live, tmp_path)
    assert {run.ref.variant_id for run in runs} == {"staged.none", "staged.openai_strict"}

    def assess(of: tuple[Run, ...], claims: dict[str, tuple[str, ...]] = _CLAIMS) -> FloorAssessment:
        return assess_sample(live, of, sample_entry(_TOOL, of, claims))

    whole = assess(runs)
    assert not _owed(whole, RequirementKind.EFFECTS, RequirementKind.IDENTITY)
    # The rest of the envelope belongs to the shared claims and to the check of the draft at runtime.
    own = {"data", "affected_nodes", "applied_component", "post_call_hints", "validation_delta", "validation_guidance"}
    assert not {cell for cell in _owed(whole, RequirementKind.RESULT) if cell.scenario is not Scenario.CARRIED and cell.subject[1] in own}
    for name, kind in (
        ("stages_an_edit", RequirementKind.EFFECTS),
        ("repeated_edit", RequirementKind.IDENTITY),
        ("staged_receipt_says_unchanged", RequirementKind.RESULT),
        ("metadata_receipt", RequirementKind.RESULT),
    ):
        assert _owed(assess(runs, {other: cases for other, cases in _CLAIMS.items() if other != name}), kind)

    def applied(step: dict[str, Any]) -> None:
        step["after"]["metadata"]["name"] = "Dispatch"

    def claims_a_change(step: dict[str, Any]) -> None:
        step["actual"]["members"]["data"]["changed_fields"] = ["name"]

    def silent(step: dict[str, Any]) -> None:
        step["actual"]["members"]["data"]["message"] = "Done."

    def forgets_the_draft(step: dict[str, Any]) -> None:
        step["actual"]["members"]["validation"]["errors"].pop()

    changes: tuple[tuple[str, int, Callable[[dict[str, Any]], None], str], ...] = (
        ("rename", 0, applied, "stages_an_edit"),
        ("rename", 0, leaves("composition_proposals"), "stages_an_edit"),
        ("rename", 0, stores("approvals", 1, 1), "stages_an_edit"),
        ("repeat", 1, stores("composition_proposals", 1, 2), "stages_an_edit"),
        ("repeat", 1, leaves("composition_rejection_events"), "stages_an_edit"),
        ("repeat", 1, forgets_the_draft, "stages_an_edit"),
        ("extra", 0, leaves("composition_rejection_events"), "stages_an_edit"),
        ("empty", 0, claims_a_change, "staged_receipt_says_unchanged"),
        ("rename", 0, silent, "metadata_receipt"),
    )
    for case, index, change, claim in changes:
        alone = {claim: _CLAIMS[claim]}
        assess(runs, alone)
        with pytest.raises(ValueError, match=rf"contradicts [a-z_]+\.{claim}: set_metadata/{case}/staged.none: "):
            assess(altered(runs, case, "staged.none", change, call=index), alone)
