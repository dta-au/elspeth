"""Live grammar calls that exercise approval mode and MCP argument handling."""

from pathlib import Path

import pytest

from tests.unit.web.composer.tool_dictionary.reference_suite import observe_case
from tests.unit.web.composer.tool_dictionary.session_store import call_writes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import ToolId


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["explicit", "null-arguments", "left-out", "text-arguments", "number-arguments", "root-repair"])
async def test_grammar_calls(tmp_path: Path, case: str) -> None:
    variants = await observe_case(snapshot_live_registrars(), tmp_path, ToolId("get_expression_grammar"), case)
    ids = [run.ref.variant_id for run in variants]
    if case == "explicit":
        assert ids == ["staged.none", "staged.openai_strict"]
        for run in variants:
            (read,) = run.steps
            assert read.state.before_json == read.state.after_json
            assert call_writes(read.resources) == {}
    elif case == "root-repair":
        assert ids[-1] == "mcp" and all(len(run.steps) == 2 for run in variants)
    else:
        assert ids == ["mcp"]
