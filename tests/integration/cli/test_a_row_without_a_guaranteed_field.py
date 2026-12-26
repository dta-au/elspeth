"""A row that lacks a field its source guarantees is rejected; the run goes on.

``guaranteed_fields`` is a promise about data that ELSPETH does not own. A row
that breaks it costs that row, exactly as a row that fails a declared schema
does. A source that drops a field which it writes itself is a fault in the
plugin code, and that still ends the run.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

import elspeth.plugins.sources.llm.source as llm_source
from elspeth.cli import app
from elspeth.contracts import SourceRow
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.errors import SourceGuaranteedFieldsViolation
from elspeth.plugins.sources.blob_rows import BlobRowsSource
from elspeth.plugins.sources.text_source import TextSource
from tests.integration.cli import test_llm_source_transient_errors as local_llm

provider = local_llm.provider

_COMPLETE_1, _INCOMPLETE, _COMPLETE_3 = {"id": 1, "colour": "red"}, {"id": 2}, {"id": 3, "colour": "blue"}
_GUARANTEE = {"mode": "observed", "guaranteed_fields": ["colour"]}
_MISSING_COLOUR = "Required field 'colour' (colour) is missing"


def _settings(root: Path, plugin: str, options: dict[str, Any], *, rejects: str = "discard") -> Path:
    def output(name: str) -> dict[str, Any]:
        options = {"path": str(root / f"{name}.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}}
        return {"plugin": "json", "on_write_failure": "discard", "options": options}

    root.mkdir(parents=True, exist_ok=True)
    sinks = {"out": output("out")} | ({} if rejects == "discard" else {rejects: output(rejects)})
    settings = root / "settings.yaml"
    settings.write_text(
        yaml.safe_dump(
            {
                "sources": {"rows": {"plugin": plugin, "on_success": "out", "options": options | {"on_validation_failure": rejects}}},
                "sinks": sinks,
                "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
                "payload_store": {"base_path": str(root / "payloads")},
            }
        ),
        encoding="utf-8",
    )
    return settings


def _json_settings(root: Path, rows: list[dict[str, Any]], *, schema: dict[str, Any] = _GUARANTEE, rejects: str = "discard") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return _settings(root, "json", {"path": str(root / "in.jsonl"), "format": "jsonl", "schema": schema}, rejects=rejects)


def _command(command: str, settings: Path, *arguments: str) -> Result:
    return CliRunner().invoke(app, ["--no-dotenv", command, "--settings", str(settings), *arguments])


def _run(settings: Path) -> Result:
    return _command("run", settings, "--execute")


def _rows(root: Path, name: str = "out") -> list[dict[str, Any]]:
    path = root / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _query(root: Path, sql: str) -> list[tuple[Any, ...]]:
    engine = create_engine(f"sqlite:///{root / 'audit.db'}")
    try:
        with engine.connect() as connection:
            return [tuple(row) for row in connection.execute(text(sql))]
    finally:
        engine.dispose()


def _rejections(root: Path) -> list[tuple[Any, ...]]:
    return _query(root, "SELECT error, schema_mode, destination FROM validation_errors ORDER BY created_at")


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([_COMPLETE_1, _INCOMPLETE, _COMPLETE_3], id="a-later-row"),
        # The source has not fixed its field list yet when it meets this row.
        pytest.param([_INCOMPLETE, _COMPLETE_1, _COMPLETE_3], id="the-first-row"),
    ],
)
def test_only_the_incomplete_row_is_rejected(tmp_path: Path, rows: list[dict[str, Any]]) -> None:
    result = _run(_json_settings(tmp_path, rows))

    assert result.exit_code == 0, result.output
    assert _rows(tmp_path) == [_COMPLETE_1, _COMPLETE_3]
    assert _rejections(tmp_path) == [(_MISSING_COLOUR, "observed", "discard")]


def test_the_rejected_row_goes_to_its_output(tmp_path: Path) -> None:
    result = _run(_json_settings(tmp_path, [_INCOMPLETE, _COMPLETE_1, _COMPLETE_3], rejects="rejects"))

    # A rejected row that an output takes is a partial run, as for a declared schema.
    assert result.exit_code == 1, result.output
    assert _rows(tmp_path) == [_COMPLETE_1, _COMPLETE_3]
    assert _rows(tmp_path, "rejects") == [_INCOMPLETE]
    assert _rejections(tmp_path) == [(_MISSING_COLOUR, "observed", "rejects")]


def test_the_outcome_is_that_of_a_declared_field(tmp_path: Path) -> None:
    """The contrast: the same rows under a schema that names the field."""
    rows = [_COMPLETE_1, _INCOMPLETE, _COMPLETE_3]
    declares = {"mode": "flexible", "fields": ["id: int", "colour: str"]}

    guaranteed = _run(_json_settings(tmp_path / "guaranteed", rows, rejects="rejects"))
    declared = _run(_json_settings(tmp_path / "declared", rows, schema=declares, rejects="rejects"))

    assert guaranteed.exit_code == declared.exit_code
    for name in ("out", "rejects"):
        assert _rows(tmp_path / "guaranteed", name) == _rows(tmp_path / "declared", name)


def test_a_null_value_keeps_the_guarantee(tmp_path: Path) -> None:
    rows = [_COMPLETE_1, {"id": 2, "colour": None}, _COMPLETE_3]

    result = _run(_json_settings(tmp_path, rows))

    assert result.exit_code == 0, result.output
    assert _rows(tmp_path) == rows
    assert _rejections(tmp_path) == []


def test_a_csv_file_without_the_column_loses_every_row(tmp_path: Path) -> None:
    (tmp_path / "in.csv").write_text("id,size\n1,a\n2,b\n", encoding="utf-8")

    result = _run(_settings(tmp_path, "csv", {"path": str(tmp_path / "in.csv"), "schema": _GUARANTEE}))

    assert result.exit_code == 0, result.output
    assert _rows(tmp_path) == []
    assert _rejections(tmp_path) == [(_MISSING_COLOUR, "observed", "discard")] * 2


def _message(result: Result) -> str:
    """The output without line breaks and the frame that ``validate`` draws."""
    return " ".join(result.output.replace("\u2502", " ").split())


def _text_settings(root: Path, schema: dict[str, Any]) -> Path:
    (root / "lines.txt").write_text("one\ntwo\n", encoding="utf-8")
    return _settings(root, "text", {"path": str(root / "lines.txt"), "column": "line", "schema": schema})


def _blob_settings(root: Path, schema: dict[str, Any]) -> Path:
    # The command line stages no blob. A first run registers its own rows in
    # the payload store, and the blob is the stored bytes of one of them.
    assert _run(_text_settings(root, {"mode": "observed"})).exit_code == 0
    (root / "out.jsonl").unlink()
    payload_ref = _query(root, "SELECT source_data_ref FROM rows ORDER BY row_index")[0][0]
    blob = {
        "blob_id": "11111111-1111-1111-1111-111111111111",
        "payload_ref": payload_ref,
        "filename": "page-1.png",
        "mime_type": "image/png",
        "size_bytes": 6,
    }
    return _settings(root, "blob_rows", {"blobs": [blob], "schema": schema})


def _assert_the_plugin_fault_ends_the_run(settings: Path, missing: str) -> None:
    result = _run(settings)

    assert result.exit_code == 4, result.output
    assert SourceGuaranteedFieldsViolation.__name__ in result.output
    assert f"missing ['{missing}']" in result.output
    assert _rows(settings.parent) == []
    assert _rejections(settings.parent) == []


def test_a_text_source_that_drops_its_own_column_ends_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    correct = TextSource._validate_and_yield

    def planted(self: TextSource, row: dict[str, Any], ctx: SourceContext, *, source_row_index: int) -> Iterator[SourceRow]:
        return correct(self, {"planted": row["line"]}, ctx, source_row_index=source_row_index)

    monkeypatch.setattr(TextSource, "_validate_and_yield", planted)

    _assert_the_plugin_fault_ends_the_run(_text_settings(tmp_path, {"mode": "observed"}), "line")


def test_a_blob_source_that_drops_its_own_field_ends_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    correct = BlobRowsSource._validate_and_yield

    def planted(self: BlobRowsSource, row: dict[str, Any], ctx: SourceContext, *, source_row_index: int) -> Iterator[SourceRow]:
        kept = {name: value for name, value in row.items() if name != "blob_filename"}
        return correct(self, kept, ctx, source_row_index=source_row_index)

    monkeypatch.setattr(BlobRowsSource, "_validate_and_yield", planted)
    settings = _blob_settings(tmp_path, {"mode": "observed", "guaranteed_fields": ["blob_filename", "blob_ref"]})

    _assert_the_plugin_fault_ends_the_run(settings, "blob_filename")


def test_an_llm_source_that_drops_its_own_field_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: local_llm._ScriptedProvider
) -> None:
    correct = llm_source.populate_llm_operational_fields

    def planted(output: dict[str, object], field_prefix: str, **facts: Any) -> None:
        correct(output, field_prefix, **facts)
        del output[f"{field_prefix}_model"]

    monkeypatch.setattr(llm_source, "populate_llm_operational_fields", planted)
    options = {
        "provider": "openrouter",
        "api_key": "local-test-key",
        "base_url": f"http://127.0.0.1:{provider.server_address[1]}/v1",
        "model": "local/model",
        "prompt_template": "Write a brief.",
        "response_field": "brief",
        "schema": {"mode": "observed"},
    }

    _assert_the_plugin_fault_ends_the_run(_settings(tmp_path, "llm", options), "brief_model")


@pytest.mark.parametrize("command", [("validate",), ("run", "--execute")], ids=["validate", "run"])
@pytest.mark.parametrize(
    ("schema", "named"),
    [
        pytest.param({"mode": "observed", "guaranteed_fields": ["other"]}, "guaranteed field(s) 'other'", id="observed"),
        pytest.param({"mode": "flexible", "fields": ["line: str", "other: str"]}, "required field(s) 'other'", id="flexible"),
        pytest.param(
            {"mode": "flexible", "fields": ["line: str", "other: str", "extra: str?"], "guaranteed_fields": ["other"]},
            "required field(s) 'other'",
            id="declared-and-guaranteed",
        ),
    ],
)
def test_a_guarantee_that_a_text_source_can_never_meet_is_refused(
    tmp_path: Path, command: tuple[str, ...], schema: dict[str, Any], named: str
) -> None:
    result = _command(command[0], _text_settings(tmp_path, schema), *command[1:])

    assert result.exit_code == 1, result.output
    assert f"text source can never provide the {named}; every row has only 'line'" in _message(result)
    assert not (tmp_path / "audit.db").exists()


def test_a_guarantee_that_a_blob_source_can_never_meet_is_refused(tmp_path: Path) -> None:
    result = _run(_blob_settings(tmp_path, {"mode": "observed", "guaranteed_fields": ["other"]}))

    assert result.exit_code == 1, result.output
    assert "blob_rows source can never provide the guaranteed field(s) 'other'" in _message(result)
