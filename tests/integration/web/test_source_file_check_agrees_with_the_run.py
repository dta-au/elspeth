"""What the check says about the columns of a file is what the source of the pipeline finds in it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tools import generation
from tests.helpers.source_check_run import validate_and_run

_RESOLUTION = "csv_source_field_resolution_error"
_FILE = b"id,Order Status\n1,ok\n2,late\n"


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


_NO_SUCH_COLUMN = [
    pytest.param(_FILE, {"field_mapping": {"nope": "x"}}, id="no such column"),
    pytest.param(_FILE, {"field_mapping": {"Order Status": "state"}}, id="the header as written, not its name in the run"),
    pytest.param(_FILE, {"field_mapping": {"id": "order_status"}}, id="two columns get one name"),
    pytest.param(b"1,ok\n", {"columns": ["id", "status"], "field_mapping": {"nope": "x"}}, id="declared columns"),
    pytest.param(
        _FILE,
        {"field_mapping": {"nope": "x"}, "schema": {"mode": "flexible", "fields": ["id: str?"]}},
        id="a schema that requires no field",
    ),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "options"), _NO_SUCH_COLUMN)
async def test_a_mapping_that_the_source_cannot_apply_is_refused(tmp_path: Path, content: bytes, options: dict[str, Any]) -> None:
    outcome = await validate_and_run(tmp_path, content, options=options)

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (False, [_RESOLUTION], 422)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "options"), _NO_SUCH_COLUMN)
async def test_a_mapping_that_is_refused_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, options: dict[str, Any]
) -> None:
    monkeypatch.setattr(generation, "compute_proof_diagnostics", lambda state, *, context: generation.ProofEvaluated(()))

    outcome = await validate_and_run(tmp_path, content, options=options)

    assert outcome.run is not None and outcome.run["status"] == "failed", outcome.run
    assert "field_mapping" in outcome.run["error"]
    assert not any(outcome.outputs.values())


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_mapping_of_a_column_of_the_file_runs(tmp_path: Path) -> None:
    outcome = await validate_and_run(tmp_path, _FILE, options={"field_mapping": {"order_status": "state"}})

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.values("rows", "state") == ["ok", "late"]
