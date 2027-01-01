from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.web.composer.tool_dictionary.discovery_cases import assert_discovery_meaning, run_discovery_case
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, NAME, REFUSALS
from tests.unit.web.composer.tool_dictionary.reference_cases import assert_direct_meaning, run_direct_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import ToolId

_TOOL = ToolId(NAME)


@pytest.mark.parametrize("case", (*EDITS, *REFUSALS))
def test_metadata_on_every_python_path(case: str, tmp_path: Path) -> None:
    live = snapshot_live_registrars()
    rounds = tuple(run_direct_case(live, _TOOL, case, again=again) for again in ((False, True) if case == "repeat" else (False,)))
    for calls in rounds:
        assert len(calls) == 4
        for call in calls:
            assert_direct_meaning(call)
    if case == "repeat":
        for first, second in zip(*rounds, strict=True):
            assert first.after == second.before
            assert second.after.version == first.after.version + 1
            assert second.after.metadata == first.after.metadata
    if case == "rename":
        assert_discovery_meaning(run_discovery_case(live, _TOOL, case, tmp_path))
