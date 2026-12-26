"""Hold every approved file to what the tool does today.

The dictionary computes its verdicts from the approved files and runs no tool. A changed tool turns this test red. Then
its cases are captured and reviewed again.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.yaml_contracts import WITNESS_ROOT, parse_entry
from tests.unit.web.composer.tool_dictionary.capture import audit_observations
from tests.unit.web.composer.tool_dictionary.observations import assert_observed
from tests.unit.web.composer.tool_dictionary.reference_suite import observe_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REPO = Path(__file__).parents[5]
_APPROVED = tuple(sorted((_REPO / WITNESS_ROOT).glob("*/*.json")))


def test_every_file_that_the_claims_name_is_held_to_the_tool() -> None:
    entries = tuple(
        parse_entry(path) for path in sorted((_REPO / "config/cicd/composer-tool-contracts").glob("*.yaml")) if path.stem != "shared"
    )
    named = {(ref.tool.value, ref.case_id) for ref in audit_observations(_REPO, entries)}
    assert named and {(path.parent.name, path.stem) for path in _APPROVED} == named


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _APPROVED, ids=[f"{path.parent.name}-{path.stem}" for path in _APPROVED])
async def test_an_approved_file_shows_what_the_tool_does_today(tmp_path: Path, path: Path) -> None:
    approved, tool = path.read_bytes(), ToolId(path.parent.name)
    observed = await observe_case(snapshot_live_registrars(), tmp_path, tool, path.stem)
    assert_observed(approved, tool, path.stem, json.loads(approved)["observed_on"], observed)
