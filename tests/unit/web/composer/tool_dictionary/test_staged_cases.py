from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from tests.unit.web.composer.tool_dictionary.approval_cases import run_staged_case
from tests.unit.web.composer.tool_dictionary.drafts import findings
from tests.unit.web.composer.tool_dictionary.evidence import answer
from tests.unit.web.composer.tool_dictionary.metadata_cases import NOTHING_CHANGED
from tests.unit.web.composer.tool_dictionary.observations import Receipt, ReturnedObservation
from tests.unit.web.composer.tool_dictionary.session_store import call_writes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_SENT = ("rename", "empty", "repeat", "extra")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _SENT)
async def test_staged_metadata_effects(case: str, tmp_path: Path) -> None:
    runs = await run_staged_case(snapshot_live_registrars(), tmp_path, case)
    assert {run.ref.variant_id for run in runs} == {"staged.none", "staged.openai_strict"}
    for run in runs:
        for index, step in enumerate(run.steps):
            assert step.state.before_json == step.state.after_json
            writes = call_writes(step.resources, staged=True)
            if case == "extra" or index:
                assert writes == {"composition_rejection_events": 1}
            elif case == "empty":
                assert writes == {}
                assert answer(step)["data"] == {"changed_fields": [], "message": NOTHING_CHANGED}
            else:
                assert writes == {"composition_proposals": 1, "proposal_events": 1}
                data = answer(step)["data"]
                assert set(data) == {"status", "proposal_id", "tool_name", "summary", "message"}
                assert data["status"] == "APPROVAL_REQUIRED" and data["tool_name"] == "set_metadata"
                assert str(UUID(data["proposal_id"])) == data["proposal_id"]
                assert data["summary"].strip()
                for part in (
                    "has not been applied",
                    "describes the unchanged current pipeline",
                    "until the user accepts or rejects this proposal",
                ):
                    assert part in data["message"]
            if index:
                assert isinstance(step.actual, ReturnedObservation)
                assert isinstance(step.evidence.settled, Receipt)
                reply = answer(step)
                actual = json.loads(step.actual.members_json)
                stored = json.loads(step.evidence.settled.canonical)
                for body in (actual, reply, stored):
                    assert body["success"] is False and "data" not in body
                    assert body["validation"]["is_valid"] is False
                    assert body["validation"]["errors"][0]["error_code"] == "approval_proposal_pending"
                assert reply["validation"]["errors"] == stored["validation"]["errors"]
                errors = actual["validation"]["errors"][1:]
                assert (
                    tuple((e["component"], e["message"], e["severity"], e["error_code"]) for e in errors)
                    == findings(json.loads(step.state.before_json)).errors
                )
