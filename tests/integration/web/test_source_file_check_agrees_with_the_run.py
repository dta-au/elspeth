"""What the check says about the columns of a file is what the source of the pipeline finds in it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers.source_check_run import validate_and_run


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "options"),
    [
        pytest.param(b"a,a,b\nc,d,e\n", {}, id="a cell twice in the first line"),
        pytest.param(b"a,c,b\nc,d,e\n", {"schema": {"mode": "fixed", "fields": ["line: str"]}}, id="a schema with the field of the source"),
    ],
)
async def test_a_text_source_reads_lines_of_a_csv_file(tmp_path: Path, content: bytes, options: dict[str, Any]) -> None:
    outcome = await validate_and_run(tmp_path, content, plugin="text", options={"column": "line", **options})

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.values("rows", "line") == content.decode().splitlines()
