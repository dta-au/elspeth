"""Run pytest explicitly on this module to capture reviewed reference cases.

Select a single case with its pytest node ID. Default collection excludes
this command. All inputs, provider fixtures and assertion paths are the same
as in the ordinary test job. The command has no promotion mode.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from elspeth.web.composer.tool_dictionary.owners import ToolId
from tests.unit.web.composer.tool_dictionary.capture import write_candidate
from tests.unit.web.composer.tool_dictionary.observations import assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.reference_suite import REFERENCE_CASES, observe_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "case"), REFERENCE_CASES, ids=[f"{tool.value}-{case}" for tool, case in REFERENCE_CASES])
async def test_capture_candidate(tmp_path: Path, tool: ToolId, case: str) -> None:
    repo = Path(__file__).resolve().parents[5]
    revision = subprocess.check_output(("git", "-C", str(repo), "rev-parse", "--verify", "HEAD"), text=True).strip()
    snapshot = snapshot_live_registrars()
    first = await observe_case(snapshot, tmp_path / "first", tool, case)
    payload = case_bytes(tool, case, revision, first)
    repeated = await observe_case(snapshot, tmp_path / "second", tool, case)
    assert_observed(payload, tool, case, revision, repeated)
    print(write_candidate(repo, tool, case, payload))
