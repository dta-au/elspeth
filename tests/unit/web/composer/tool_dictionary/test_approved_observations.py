"""Hold every approved file to what the tool does today.

The dictionary computes its verdicts from the approved files and runs no tool. A changed tool turns this test red. Then
its cases are captured and reviewed again.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.yaml_contracts import WITNESS_ROOT
from tests.unit.web.composer.tool_dictionary.observations import assert_observed
from tests.unit.web.composer.tool_dictionary.reference_suite import observe_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_APPROVED = tuple(sorted((Path(__file__).parents[5] / WITNESS_ROOT).glob("*/*.json")))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _APPROVED, ids=[f"{path.parent.name}-{path.stem}" for path in _APPROVED])
async def test_an_approved_file_shows_what_the_tool_does_today(tmp_path: Path, path: Path) -> None:
    approved, tool = path.read_bytes(), ToolId(path.parent.name)
    observed = await observe_case(snapshot_live_registrars(), tmp_path, tool, path.stem)
    assert_observed(approved, tool, path.stem, json.loads(approved)["observed_on"], observed)
