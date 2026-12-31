"""Names and error texts that only read like a credential never stop a run.

A file name, a column name and the text of a row's error all reach the evidence
that a run records about its outputs.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest
from sqlalchemy import Column, MetaData, Table, Text, create_engine, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import RunStatus
from elspeth.engine.orchestrator import Orchestrator
from elspeth.plugins.sinks.database_sink import database_effect_ledger_table
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.pipeline import build_production_graph
from tests.integration.pipeline.test_csv_disposition_reason import _configuration

_LEDGER = "_elspeth_sink_effects"


def _run(root: Path, *, header: str, sink: str, schema: str = "{mode: observed}") -> None:
    (root / "in.csv").write_text(f"{header}\nfirst\n", encoding="utf-8")
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: out
    options:
      path: {root / "in.csv"}
      schema: {schema}
      on_validation_failure: discard
sinks:
  out:
{sink}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
""",
        encoding="utf-8",
    )
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("name", ["password: list.csv", "pwd=reset.csv", "credentials: march.csv"])
def test_a_file_name_reaches_the_output(tmp_path: Path, name: str) -> None:
    target = tmp_path / name

    _run(
        tmp_path,
        header="name",
        sink=f"""    plugin: csv
    on_write_failure: discard
    options: {{path: "{target}", schema: {{mode: observed}}}}""",
    )

    assert target.read_text(encoding="utf-8").splitlines() == ["name", "first"]


def test_a_table_name_reaches_the_output(tmp_path: Path) -> None:
    table = "password: resets"
    engine = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    metadata = MetaData()
    target = Table(table, metadata, Column("name", Text))
    database_effect_ledger_table(metadata, _LEDGER)
    metadata.create_all(engine)
    try:
        _run(
            tmp_path,
            header="name",
            sink=f"""    plugin: database
    on_write_failure: discard
    options:
      url: sqlite:///{tmp_path / "target.db"}
      table: "{table}"
      schema: {{mode: fixed, fields: ["name: str"]}}
      effect_ledger: {{table: {_LEDGER}, schema_version: 1, permissions: [select, insert]}}""",
        )

        with engine.connect() as connection:
            assert connection.execute(select(target.c.name)).scalars().all() == ["first"]
    finally:
        engine.dispose()


def test_an_error_text_reaches_the_output(tmp_path: Path, payload_store) -> None:
    text = "The field password: missing, contact ops@example.test"
    target = tmp_path / "retained.csv"
    config, _ordinary = _configuration(target, error_only=True, rejected=[({"id": "source"}, text)])
    db = make_landscape_db()
    try:
        result = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=payload_store)
    finally:
        db.close()

    # The refused row went to the output it names; nothing else ended the run.
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    with target.open(newline="", encoding="utf-8") as handle:
        (row,) = csv.DictReader(handle)
    assert text in row.values()


# 513 columns are more than one list may hold in a scan of foreign data, 4,200 more than a whole value may.
# A source asks for a fixed schema with every column when a table has more than 1,024.
@pytest.mark.parametrize("columns", [513, 4_200])
@pytest.mark.parametrize("plugin", ["csv", "json"])
def test_a_wide_table_with_every_column_declared_reaches_the_output(tmp_path: Path, plugin: str, columns: int) -> None:
    names = [f"c{number}" for number in range(columns)]
    target = tmp_path / f"wide.{plugin}"
    schema = "{mode: fixed, fields: [" + ", ".join(f'"{name}: str"' for name in names) + "]}"

    _run(
        tmp_path,
        header=",".join(names) + "\n" + ",".join(names),
        sink=f"""    plugin: {plugin}
    on_write_failure: discard
    options: {{path: "{target}", schema: {schema}}}""",
        schema=schema,
    )

    if plugin == "csv":
        written = list(csv.DictReader(target.read_text(encoding="utf-8").splitlines()))
    else:
        written = json.loads(target.read_text(encoding="utf-8"))
    assert written[0] == {name: name for name in names}
