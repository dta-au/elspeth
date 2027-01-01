"""``elspeth run``, ``elspeth resume`` and a Web run write to a PostgreSQL output whose URL holds a password."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Column, MetaData, Table, Text, create_engine, select
from sqlalchemy.engine import Engine, make_url
from tests.helpers.credential_search import files_holding
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.cli.test_output_that_cannot_be_reached import _recorded, _settings
from tests.integration.web.test_an_output_with_a_secret_reference import approved_run, session_with_output
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import sink_effects_table
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table

pytestmark = pytest.mark.testcontainer

runner = CliRunner()
_LEDGER = "_elspeth_sink_effects"
# The table takes each email once, so the second "a" goes to the fallback.
_ROWS = ("a", "b", "a", "c")


@pytest.fixture(scope="module")
def admin() -> Iterator[Engine]:
    with postgres_test_target(driver="psycopg") as url:
        engine = create_engine(url)
        yield engine
        engine.dispose()


class _Output:
    """A table with its ledger, and a role that may write to both and signs in with a password."""

    def __init__(self, admin: Engine) -> None:
        self._admin = admin
        self.name = f"writer_{uuid4().hex[:12]}"
        self.password = f"pw-{uuid4().hex}"
        metadata = MetaData(schema=self.name)
        self.table = Table("people", metadata, Column("email", Text, unique=True), Column("name", Text))
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE ROLE {self.name} LOGIN PASSWORD '{self.password}'")
            conn.exec_driver_sql(f"CREATE SCHEMA {self.name}")
            conn.exec_driver_sql(f"ALTER ROLE {self.name} SET search_path = {self.name}")
        database_effect_ledger_table(metadata, _LEDGER)
        metadata.create_all(admin)
        with admin.begin() as conn:
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {self.name} TO {self.name}")
            conn.exec_driver_sql(f"GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA {self.name} TO {self.name}")

    @property
    def url(self) -> str:
        return make_url(self._admin.url).set(username=self.name, password=self.password).render_as_string(hide_password=False)

    def written(self) -> list[str]:
        with self._admin.connect() as conn:
            return sorted(conn.execute(select(self.table.c.email)).scalars())

    def drop(self) -> None:
        with self._admin.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {self.name} CASCADE")
            conn.exec_driver_sql(f"DROP ROLE {self.name}")


@pytest.fixture
def output(admin: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Output]:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    found = _Output(admin)
    yield found
    found.drop()


def _options(url: object) -> dict[str, object]:
    return {
        "url": url,
        "table": "people",
        "if_exists": "append",
        "schema": {"mode": "fixed", "fields": ["email: str", "name: str"]},
        "effect_ledger": {"table": _LEDGER, "schema_version": 1, "permissions": ["select", "insert"]},
    }


def _with_the_url(root: Path, url: str) -> Path:
    sink: dict[str, object] = {"plugin": "database", "on_write_failure": "refused", "options": _options(url)}
    settings = _settings(root, sink, rows=_ROWS)
    config = json.loads(settings.read_text())
    fallback = {"path": str(root / "refused.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}}
    config["sinks"]["refused"] = {"plugin": "json", "on_write_failure": "discard", "options": fallback}
    settings.write_text(json.dumps(config))
    return settings


def _assert_finished(root: Path, output: _Output) -> None:
    assert output.written() == ["a", "b", "c"]
    (refused,) = [json.loads(line) for line in (root / "refused.jsonl").read_text().splitlines()]
    assert refused["email"] == "a"
    assert _recorded(root)[1] == "completed"


@pytest.mark.parametrize("spelling", ["written_out", "from_the_environment"])
def test_the_rows_reach_the_table_and_the_password_stays_in_the_settings(
    tmp_path: Path, output: _Output, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, spelling: str
) -> None:
    monkeypatch.setenv("OUTPUT_URL", output.url)
    settings = _with_the_url(tmp_path, output.url if spelling == "written_out" else "${OUTPUT_URL}")

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    _assert_finished(tmp_path, output)
    assert files_holding(tmp_path, output.password) == ({"settings.yaml"} if spelling == "written_out" else set())
    assert "audit.db" in files_holding(tmp_path, output.name)
    assert output.password not in result.output + caplog.text


def test_a_resume_finds_the_write_whose_answer_was_lost(tmp_path: Path, output: _Output, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _with_the_url(tmp_path, output.url)
    commit = DatabaseSink.commit_effect

    def commit_and_lose_the_answer(self: DatabaseSink, plan: Any, ctx: Any) -> Any:
        commit(self, plan, ctx)
        raise ConnectionResetError("answer lost")

    with monkeypatch.context() as cut:
        cut.setattr(DatabaseSink, "commit_effect", commit_and_lose_the_answer)
        assert runner.invoke(app, ["run", "--settings", str(settings), "--execute"]).exit_code != 0
    run_id, _status, _ends = _recorded(tmp_path, lapse_leases=True)
    assert output.written() == ["a", "b", "c"]

    command = ["resume", run_id, "--settings", str(settings), "--execute"]
    with monkeypatch.context() as other:
        other.setenv("ELSPETH_FINGERPRINT_KEY", "another-fingerprint-key")
        refused = runner.invoke(app, command)
    assert refused.exit_code == 1, refused.output
    told = " ".join(refused.output.split())
    assert (
        "Changed since the start: sink " in told
        and "(url). ELSPETH_FINGERPRINT_KEY or a credential in these options is not the one" in told
    )
    assert output.written() == ["a", "b", "c"]

    result = runner.invoke(app, command)

    assert result.exit_code == 0, result.output
    _assert_finished(tmp_path, output)
    assert files_holding(tmp_path, output.password) == {"settings.yaml"}
    with closing(LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False)) as db, db.connection() as conn:
        assert len(conn.execute(select(sink_effects_table.c.effect_id).where(sink_effects_table.c.role == "primary")).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["ledger", "target table", "INSERT permission"])
async def test_web_checks_the_database_after_secret_approval_before_processing(
    tmp_path: Path, output: _Output, admin: Engine, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("OUTPUT_SECRET", output.url)
    with admin.begin() as conn:
        if missing == "ledger":
            conn.exec_driver_sql(f"DROP TABLE {output.name}.{_LEDGER}")
        elif missing == "target table":
            output.table.drop(conn)
        else:
            conn.exec_driver_sql(f"REVOKE INSERT ON {output.name}.people FROM {output.name}")
    async with session_with_output(tmp_path, "database", "url", _options({"secret_ref": "OUTPUT_SECRET"})) as session:
        run = await approved_run(session)

    assert run["status"] == "failed", run
    assert "'out'" in run["error"] and missing in run["error"] and "before the run" in run["error"]
    assert output.password not in run["error"] and output.url not in run["error"]
    assert files_holding(tmp_path, output.password) == set()


@pytest.mark.asyncio
async def test_a_web_run_writes_through_a_secret_reference(tmp_path: Path, output: _Output, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OUTPUT_SECRET", output.url)
    async with session_with_output(tmp_path, "database", "url", _options({"secret_ref": "OUTPUT_SECRET"})) as session:
        run = await approved_run(session)

    assert run["status"] == "completed", run
    assert output.written() == ["a", "b"]
    assert files_holding(tmp_path, output.password) == set()
    assert "runs" in files_holding(tmp_path, output.name)


@pytest.mark.asyncio
async def test_a_web_run_records_why_a_write_failed_and_no_value(
    tmp_path: Path, output: _Output, admin: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server refuses the write as it does when its disk is full."""
    monkeypatch.setenv("OUTPUT_SECRET", output.url)
    with admin.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE FUNCTION {output.name}.full() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'no space left' USING ERRCODE = '53100'; END $$"
        )
        conn.exec_driver_sql(f"CREATE TRIGGER full_disk BEFORE INSERT ON {output.name}.people EXECUTE FUNCTION {output.name}.full()")
    options = _options({"secret_ref": "OUTPUT_SECRET"})
    async with session_with_output(tmp_path, "database", "url", options, rows=b"a,INVENTEDVALUE7Q\n") as session:
        run = await approved_run(session)

    assert run["status"] == "failed", run
    assert "DiskFull" in run["error"] and "no space left" in run["error"]
    assert "INVENTEDVALUE7Q" not in run["error"]
