"""A database output that runs full: the error says what happened and repeats no value of a row."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.web.sessions.engine import create_session_engine
from tests.integration.plugins.sinks.test_database_sink_effects import _config, _provision

_VALUE = "INVENTEDVALUE7Q"


@pytest.fixture
def full_output() -> Iterator[None]:
    """SQLite itself refuses the write: the output's file may not grow."""

    def limit(connection, _record) -> None:
        cursor = connection.cursor()
        if any(row[2].endswith("full.db") for row in cursor.execute("PRAGMA database_list")):
            pages = cursor.execute("PRAGMA page_count").fetchone()[0]
            cursor.execute(f"PRAGMA max_page_count={pages}")
        cursor.close()

    event.listen(Engine, "connect", limit)
    yield
    event.remove(Engine, "connect", limit)


@pytest.mark.parametrize("flags", [[], ["--verbose"], ["--format", "json"]])
def test_the_command_line_names_the_error_and_no_row(tmp_path: Path, full_output: None, flags: list[str]) -> None:
    url = f"sqlite:///{tmp_path / 'full.db'}"
    _provision(url)
    (tmp_path / "input.csv").write_text("id,name\n" + "".join(f"{row},{_VALUE}-{'x' * 3000}\n" for row in range(3)))
    options = _config(url)
    settings = {
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "output",
                "options": {
                    "path": str(tmp_path / "input.csv"),
                    "schema": options["schema"],
                    "on_validation_failure": "discard",
                },
            }
        },
        "sinks": {"output": {"plugin": "database", "on_write_failure": "discard", "options": options}},
        "landscape": {"url": f"sqlite:///{tmp_path / 'audit.db'}"},
        "payload_store": {"base_path": str(tmp_path / "payloads")},
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(settings))

    result = CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(path), "--execute", *flags])

    assert result.exit_code == 4, result.output
    assert "disk is full" in result.stderr
    assert _VALUE not in result.stdout + result.stderr
    if "json" in flags:
        (error,) = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
        assert "disk is full" in error["error"]


def test_an_error_of_the_session_database_names_the_statement_and_no_value() -> None:
    engine = create_session_engine("sqlite://")
    with engine.connect() as connection, pytest.raises(OperationalError) as refused:
        connection.execute(text("INSERT INTO missing VALUES (:value)"), {"value": _VALUE})
    engine.dispose()
    assert "no such table" in str(refused.value)
    assert _VALUE not in str(refused.value)
