"""An output that gives no answer ends the command, says so, and leaves the run to be resumed."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column, MetaData, Table, Text, create_engine, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.sink_effects import SinkEffectCommitResult
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table, sink_effects_table, token_outcomes_table, token_work_items_table
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError
from elspeth.plugins.sinks import dataverse as dataverse_sink
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table
from tests.fixtures.landscape import expire_lease, expire_sink_effect_lease
from tests.unit.plugins.sinks import test_dataverse_sink as dataverse

runner = CliRunner()
_ROWS = ("a", "b", "c")


class _Table(dataverse._RecoverableDataverseClient):
    """A Dataverse table that stops answering at one record's lookup."""

    unreachable_at: str | None = None

    def get_page(self, url: str, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None]) -> Any:
        if self.unreachable_at == self._key(url):
            raise DataverseClientError("Server error (503) at org.example", retryable=True, status_code=503)
        return super().get_page(url, annotations=annotations, before_send=before_send)

    def close(self) -> None:
        """Nothing to release."""


def _settings(root: Path, sink: dict[str, object], *, rows: tuple[str, ...] = _ROWS) -> Path:
    (root / "in.csv").write_text("email,name\n" + "".join(f"{key},{key.upper()}\n" for key in rows), encoding="utf-8")
    source = {"path": str(root / "in.csv"), "schema": {"mode": "fixed", "fields": ["email: str", "name: str"]}}
    settings = root / "settings.yaml"
    settings.write_text(
        json.dumps(
            {
                "sources": {
                    "rows": {
                        "plugin": "csv",
                        "on_success": "out",
                        "options": {**source, "on_validation_failure": "discard", "snapshot_for_resume": True},
                    }
                },
                "sinks": {"out": {"on_write_failure": "discard", **sink}},
                "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
                "payload_store": {"base_path": str(root / "payloads")},
            }
        )
    )
    return settings


def _recorded(root: Path, *, lapse_leases: bool = False) -> tuple[str, str, list[str]]:
    """The run, its status and the ends of its rows; the wait for the leases of a finished worker can be skipped."""
    with closing(LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)) as db:
        with db.connection() as conn:
            run_id, status = conn.execute(select(runs_table.c.run_id, runs_table.c.status)).one()
            ends = conn.execute(select(token_outcomes_table.c.path).where(token_outcomes_table.c.completed == 1)).scalars().all()
            leased = conn.execute(select(sink_effects_table.c.effect_id).where(sink_effects_table.c.lease_owner.is_not(None))).scalars()
            leased = list(leased)
            held = select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.status == "leased")
            rows = list(conn.execute(held).scalars())
        if lapse_leases:
            for effect_id in leased:
                expire_sink_effect_lease(db.engine, effect_id)
            for work_item_id in rows:
                expire_lease(db.engine, work_item_id)
    return run_id, status, list(ends)


@pytest.mark.parametrize("output_format", ["console", "json"])
@pytest.mark.parametrize("unreachable_at", ["a", "b"], ids=["first_lookup", "after_one_row"])
def test_a_run_that_meets_an_outage_says_so_and_keeps_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreachable_at: str, output_format: str
) -> None:
    table = _Table()
    table.unreachable_at = unreachable_at
    monkeypatch.setattr(dataverse_sink, "DataverseClient", lambda **_options: table)
    options = {
        "environment_url": dataverse._ENV_URL,
        "auth": {"method": "managed_identity"},
        "entity": "contacts",
        "alternate_key": "emailaddress1",
        "field_mapping": {"email": "emailaddress1", "name": "fullname"},
        "schema": {"mode": "observed"},
    }
    settings = _settings(tmp_path, {"plugin": "dataverse", "options": options})

    cut = runner.invoke(app, ["run", "--settings", str(settings), "--execute", "--format", output_format])

    run_id, status, ends = _recorded(tmp_path, lapse_leases=True)
    assert (cut.exit_code, status, ends) == (1, "failed", []), cut.output
    assert "Traceback" not in cut.output and "org.example" not in cut.output
    text = "The output (dataverse) could not be reached to check what it already holds (DataverseClientError)."
    if output_format == "json":
        (event,) = [json.loads(line) for line in cut.stderr.splitlines() if '"output_unavailable"' in line]
        assert (event["run_id"], event["plugin"], event["cause"]) == (run_id, "dataverse", "DataverseClientError")
        assert event["message"].startswith(text)
    else:
        assert f"Run {run_id}: {text}" in cut.stderr
    assert table.patch_count_by_key == dict.fromkeys(_ROWS[: _ROWS.index(unreachable_at)], 1)


def test_a_resume_that_loses_its_database_leaves_the_run_resumable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows were written, the answer was lost, and the first resume found no database."""
    folder = tmp_path / "db"
    folder.mkdir()
    path = folder / "target.db"
    ledger = {"table": "_elspeth_sink_effects", "schema_version": 1, "permissions": ["select", "insert"]}
    options = {
        "url": f"sqlite:///{path}",
        "table": "people",
        "if_exists": "append",
        "schema": {"mode": "fixed", "fields": ["email: str", "name: str"]},
        "effect_ledger": ledger,
    }
    metadata = MetaData()
    Table("people", metadata, Column("email", Text), Column("name", Text))
    database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    engine = create_engine(f"sqlite:///{path}")
    metadata.create_all(engine)
    engine.dispose()
    settings = _settings(tmp_path, {"plugin": "database", "options": options})
    commit, check = DatabaseSink.commit_effect, DatabaseSink.validate_output_target

    def commit_and_lose_the_answer(self: DatabaseSink, plan: Any, ctx: Any) -> SinkEffectCommitResult:
        commit(self, plan, ctx)
        raise ConnectionResetError("answer lost")

    with monkeypatch.context() as cut:
        cut.setattr(DatabaseSink, "commit_effect", commit_and_lose_the_answer)
        assert runner.invoke(app, ["run", "--settings", str(settings), "--execute"]).exit_code != 0
    run_id, _status, _ends = _recorded(tmp_path, lapse_leases=True)

    def check_and_lose_the_database(self: DatabaseSink) -> Any:
        found = check(self)
        assert self._engine is not None
        self._engine.dispose()
        folder.rename(tmp_path / "away")
        return found

    with monkeypatch.context() as outage:
        outage.setattr(DatabaseSink, "validate_output_target", check_and_lose_the_database)
        stopped = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
    assert (stopped.exit_code, _recorded(tmp_path, lapse_leases=True)[1]) == (1, "failed"), stopped.output
    assert "The output (database) could not be reached to check what it already holds (OperationalError)." in stopped.stderr
    assert "Traceback" not in stopped.output

    # The next resume finds no database before it asks what the output already holds.
    stopped = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
    assert (stopped.exit_code, _recorded(tmp_path)[1]) == (1, "failed"), stopped.output
    assert "Its existing output cannot be read (OperationalError)." in stopped.stderr
    assert "Traceback" not in stopped.output
    assert isinstance(stopped.exception, SystemExit)

    (tmp_path / "away").rename(folder)
    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert (resumed.exit_code, _recorded(tmp_path)[1:]) == (0, ("completed", ["default_flow"] * 3)), resumed.output
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT email FROM people ORDER BY email").fetchall() == [(key,) for key in _ROWS]
