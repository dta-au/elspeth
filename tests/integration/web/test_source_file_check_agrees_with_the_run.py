"""What the check says about the columns of a file is what the source of the pipeline finds in it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tools import generation
from tests.helpers.source_check_run import SourceRunOutcome, validate_and_run

_RESOLUTION = "csv_source_field_resolution_error"
_FILE = b"id,Order Status\n1,ok\n2,late\n"


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "schema", "code"),
    [
        (b"id\n1\n", {"mode": "flexible", "fields": ["amount: int"]}, "csv_source_blob_header_mismatch"),
        (_FILE, {"mode": "fixed", "fields": ["id: str"]}, "csv_fixed_schema_omits_observed_columns"),
    ],
)
async def test_discarding_one_csv_still_allows_the_other_to_deliver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, schema: dict[str, Any], code: str
) -> None:
    async def run(name: str) -> SourceRunOutcome:
        folder = tmp_path / name
        folder.mkdir()
        return await validate_and_run(
            folder,
            content,
            options={"schema": schema},
            second_csv=(b"id\nkept\n", {}),
            second_on_success="other",
            output_names=("rows", "other"),
        )

    with monkeypatch.context() as control:
        control.setattr(generation, "compute_proof_diagnostics", lambda state, *, context: generation.ProofEvaluated(()))
        unchecked = await run("unchecked")
    assert unchecked.run is not None and unchecked.run["status"] == "completed", unchecked.run
    assert unchecked.run["accounting"]["source"]["rows_rejected"] == len(content.splitlines()) - 1
    assert not unchecked.outputs.get("rows")
    assert unchecked.values("other", "id") == ["kept"]

    checked = await run("checked")
    assert (checked.validation["is_valid"], checked.blocking_codes, checked.execute_status) == (True, [], 202), checked.validation
    (warning,) = [item for item in checked.validation["warnings"] if item["warning_code"] == code]
    assert "discard" in warning["message"] and "terminate empty" not in warning["message"]
    assert checked.run is not None and checked.run["status"] == unchecked.run["status"]
    assert checked.outputs == unchecked.outputs


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_rejected_json_record_reserves_no_mapped_name(tmp_path: Path) -> None:
    outcome = await validate_and_run(
        tmp_path,
        b'\xef\xbb\xbf[{"code":1},{"id":2,"colour":"blue"}]',
        plugin="json",
        filename="items.json",
        mime_type="application/json",
        options={"field_mapping": {"code": "id"}, "schema": {"mode": "observed", "guaranteed_fields": ["colour"]}},
    )
    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["accounting"]["source"]["rows_rejected"] == 1
    assert outcome.values("rows", "id") == ["2"]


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
    pytest.param(b"p\n" * 100 + b"id\na\n", {"skip_rows": 100, "field_mapping": {"missing": "x"}}, id="after 100 skipped records"),
    pytest.param(_FILE, {"field_mapping": {"nope": "x"}}, id="no such column"),
    pytest.param(_FILE, {"field_mapping": {"Order Status": "state"}}, id="the header as written, not its name in the run"),
    pytest.param(_FILE, {"field_mapping": {"id": "order_status"}}, id="two columns get one name"),
    pytest.param(b"1,ok\n", {"columns": ["id", "status"], "field_mapping": {"nope": "x"}}, id="declared columns"),
    pytest.param(b'\xef\xbb\xbf"last, first",who\n1,a\n', {"field_mapping": {"nope": "x"}}, id="byte order mark before a quoted name"),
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


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", [None, "utf-8", "utf-8-sig"])
async def test_a_byte_order_mark_before_a_quoted_name_is_no_part_of_it(tmp_path: Path, encoding: str | None) -> None:
    options: dict[str, Any] = {"field_mapping": {"last_first": "person"}} | ({} if encoding is None else {"encoding": encoding})

    outcome = await validate_and_run(tmp_path, b'\xef\xbb\xbf"last, first",who\n1,a\n', options=options)

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.values("rows", "person") == ["1"]


def _behind_a_long_line(header: bytes) -> bytes:
    """The check reads 8,192 bytes, of which the last five are the first five of ``header``."""
    return b"x" * 8_186 + b"\n" + header + b"\n1,2\n"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_name_that_the_check_reads_only_in_part_is_not_a_repeated_one(tmp_path: Path) -> None:
    outcome = await validate_and_run(tmp_path, _behind_a_long_line(b"id,id2"), options={"skip_rows": 1})

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.values("rows", "id2") == ["2"]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [True, False])
async def test_a_repeated_name_that_the_check_reads_whole_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checked: bool
) -> None:
    if not checked:
        monkeypatch.setattr(generation, "compute_proof_diagnostics", lambda state, *, context: generation.ProofEvaluated(()))

    outcome = await validate_and_run(tmp_path, b"x\nid,id\n1,2\n", options={"skip_rows": 1})

    if checked:
        assert (outcome.validation["is_valid"], outcome.execute_status) == (False, 422)
        assert "csv_duplicate_headers" in outcome.blocking_codes
    else:
        assert outcome.run is not None and outcome.run["status"] == "failed", outcome.run
        (stop,) = outcome.run["accounting"]["sources_cut_short"]
        assert "the CSV header at line 2 gives two columns the same name" in stop
        assert outcome.run["accounting"]["source"]["rows_processed"] == 0
        assert outcome.run["accounting"]["source"]["rows_rejected"] == 1
        assert not any(outcome.outputs.values())
