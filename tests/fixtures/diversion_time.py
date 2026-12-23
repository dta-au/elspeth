"""One command-line run with a diverted row, on a machine far from UTC."""

from __future__ import annotations

import csv
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from elspeth.cli import app


def assert_a_diverted_row_carries_the_true_start_time(root: Path, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "in.csv").write_text("name\nanna\ncaf\u00e9\n", encoding="utf-8")
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: out
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["name: str"]}}
      on_validation_failure: discard
sinks:
  out:
    plugin: csv
    on_write_failure: bad
    options: {{path: {root / "out.csv"}, encoding: ascii, schema: {{mode: observed}}}}
  bad:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root / "bad.csv"}, schema: {{mode: observed}}}}
landscape:
  backend: {database_url.split(":")[0].split("+")[0]}
  url: {database_url}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    before_zone = os.environ.get("TZ")
    try:
        # Fourteen hours ahead of UTC, all year.
        monkeypatch.setenv("TZ", "Pacific/Kiritimati")
        time.tzset()
        assert time.localtime().tm_gmtoff == 14 * 3600
        before = datetime.now(UTC)
        result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
        after = datetime.now(UTC)
    finally:
        if before_zone is None:
            monkeypatch.delenv("TZ")
        else:
            monkeypatch.setenv("TZ", before_zone)
        time.tzset()

    assert result.exit_code == 0, result.output
    with (root / "bad.csv").open(encoding="utf-8", newline="") as stream:
        [row] = csv.DictReader(stream)
    assert row["__diversion_timestamp"].endswith("+00:00")
    assert before <= datetime.fromisoformat(row["__diversion_timestamp"]) <= after
