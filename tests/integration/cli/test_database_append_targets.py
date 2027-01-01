"""Fresh execution checks every database output before processing the first row."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from examples.database_sink import seed
from sqlalchemy import event
from sqlalchemy.exc import DatabaseError, OperationalError
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.enums import RunMode
from elspeth.core.dag import ExecutionGraph
from elspeth.engine.orchestrator.run_modes import AppendTargetError, check_fresh_append_targets
from elspeth.plugins.sinks import database_sink
from elspeth.plugins.sinks.database_sink import DatabaseEffectLedgerError, DatabaseSink
from elspeth.web.execution.service import _sanitize_error_for_client
from tests.integration.cli.test_append_targets import run
from tests.integration.plugins.sinks.test_database_sink_effects import _config, _prepare, _provision


def _example(root: Path, target: Path, amount: int):
    settings = yaml.safe_load(Path(seed.__file__).with_name("settings.yaml").read_text())
    source = root / "input.csv"
    source.write_text(f"id,customer,amount,category,region\n1,Alice,{amount},books,east\n")
    settings["sources"]["primary"]["options"]["path"] = str(source)
    settings["sinks"]["high_value_db"]["options"]["url"] = f"sqlite:///{target}"
    settings["sinks"]["standard"]["options"]["path"] = str(root / "standard.csv")
    settings["landscape"]["url"] = f"sqlite:///{root / 'audit.db'}"
    settings["payload_store"]["base_path"] = str(root / "payloads")
    return settings


@pytest.mark.parametrize("amount", [100, 5000])
@pytest.mark.parametrize("missing", ["ledger", "table", "both", "directory", "file", "column"])
def test_database_refusal_precedes_work_even_on_an_unused_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, amount: int, missing: str
) -> None:
    target = tmp_path / "output" / "deals.db"
    settings = _example(tmp_path, target, amount)
    if missing != "directory":
        target.parent.mkdir()
    if missing == "both":
        target.touch()
    if missing in ("ledger", "table", "column"):
        monkeypatch.setattr(seed, "DB_PATH", target)
        seed.main()
        with closing(sqlite3.connect(target)) as db:
            db.execute(
                {
                    "ledger": "DROP TABLE _elspeth_sink_effects",
                    "table": "DROP TABLE high_value_deals",
                    "column": "ALTER TABLE high_value_deals DROP COLUMN customer",
                }[missing]
            )
    before = target.read_bytes() if target.exists() else None
    with patch("elspeth.cli._execute_pipeline_with_instances") as execute:
        result = run(tmp_path, settings)
    assert result.exit_code == 1, result.output
    assert "high_value_db" in result.output
    if missing in ("directory", "file"):
        assert "the database file is missing. Provision it." in result.output
        assert "try again" not in result.output
        assert str(target) not in result.output
    else:
        assert {"both": "ledger", "ledger": "ledger", "table": "target table", "column": "columns"}[missing] in result.output
        assert "Repair this before the run." in result.output
    execute.assert_not_called()
    assert not (tmp_path / "audit.db").exists()
    assert not (tmp_path / "standard.csv").exists()
    assert target.parent.exists() == (missing != "directory")
    assert (target.read_bytes() if target.exists() else None) == before


@pytest.mark.parametrize("writer", ["closed", "crashed", "crashed_without_shm"])
def test_provisioned_example_publishes_after_inspection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str) -> None:
    target = tmp_path / "deals.db"
    monkeypatch.setattr(seed, "DB_PATH", target)
    seed.main()
    if writer != "closed":
        with closing(sqlite3.connect(target)) as db:
            db.execute("ALTER TABLE high_value_deals RENAME TO pending")
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=WAL")
db.execute("ALTER TABLE pending RENAME TO high_value_deals")
db.commit()
os._exit(0)
""",
                str(target),
            ],
            check=True,
        )
        assert Path(f"{target}-wal").stat().st_size > 0
        shm = Path(f"{target}-shm")
        assert shm.exists()
        if writer == "crashed_without_shm":
            shm.unlink()
    result = run(tmp_path, _example(tmp_path, target, 5000))
    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT customer FROM high_value_deals").fetchall() == [("Alice",)]
        assert db.execute("SELECT count(*) FROM _elspeth_sink_effects").fetchone() == (1,)


@pytest.mark.parametrize("uri", [False, True])
@pytest.mark.parametrize("wal", ["off", "closed", "open"])
def test_sqlite_inspection_is_read_only_and_publication_rechecks(tmp_path: Path, uri: bool, wal: str) -> None:
    target = tmp_path / "sales #1.db"
    plain = f"sqlite:///{target}"
    url = f"sqlite:///{target.as_uri()}?mode=rw&cache=private&uri=true" if uri else plain
    _provision(plain, table="pending")
    writer = sqlite3.connect(target)
    sink = DatabaseSink(_config(url))
    try:
        if wal != "off":
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("ALTER TABLE pending RENAME TO output")
        if wal != "open":
            writer.close()
        before = set(tmp_path.iterdir())
        checked = []

        def verify(engine):
            @event.listens_for(engine, "do_connect")
            def check_options(_dialect, _record, args, options):
                assert options["uri"]
                params = args[0].partition("?")[2].split("&")
                assert "mode=ro" in params and "mode=rw" not in params
                assert ("cache=private" in params) == uri
                assert ("immutable=1" in params) == (wal != "open")

            with engine.connect() as connection, pytest.raises(OperationalError) as refused:
                connection.exec_driver_sql("CREATE TABLE probe(id INTEGER)")
            assert refused.value.orig.sqlite_errorname == "SQLITE_READONLY"
            checked.append(engine)
            return inspect(engine)

        inspect = sink._inspect_target_contract
        with patch.object(sink, "_inspect_target_contract", side_effect=verify):
            check_fresh_append_targets(RunMode.LIVE, {"sales": sink}, ExecutionGraph())
        assert len(checked) == 1
        assert set(tmp_path.iterdir()) == before
        with closing(sqlite3.connect(target)) as drop:
            drop.execute("DROP TABLE output")
        with pytest.raises(DatabaseEffectLedgerError, match="target table"):
            _prepare(sink, ({"id": 1, "name": "Alice"},))
    finally:
        writer.close()
        sink.close()


@pytest.mark.parametrize("failure", ["ledger", "target", "connection", "driver"])
def test_database_refusal_for_cli_and_web_disposes_the_engine(tmp_path: Path, failure: str) -> None:
    url = f"sqlite:///{tmp_path / 'private.db'}"
    _provision(url, ledger=failure != "ledger", table="another")
    sink = DatabaseSink(_config(url))
    disposed = []
    create = database_sink.create_engine

    def open_engine(address, *, hide_parameters):
        assert hide_parameters
        if failure == "driver":
            raise ModuleNotFoundError(f"driver detail {url}")
        engine = create(address, hide_parameters=hide_parameters)
        event.listen(engine, "engine_disposed", lambda disposed_engine: disposed.append(disposed_engine))
        if failure == "connection":

            def unavailable(*args):
                raise OperationalError("unavailable", {}, OSError(f"driver detail {url}"))

            event.listen(engine, "do_connect", unavailable)
        return engine

    with patch.object(database_sink, "create_engine", side_effect=open_engine), pytest.raises(AppendTargetError) as refused:
        check_fresh_append_targets(RunMode.LIVE, {"sales": sink}, ExecutionGraph())
    assert len(disposed) == {"driver": 0, "connection": 2}.get(failure, 1)  # A failed read is tried again with a lock.
    for message in (str(refused.value), _sanitize_error_for_client(refused.value)):
        assert "sales" in message
        assert "driver detail" not in message and "private.db" not in message
        if failure == "driver":
            assert "database driver isn't installed" in message
        elif failure == "connection":
            assert "try again when the database answers" in message
        else:
            assert failure in message and "before the run" in message


@pytest.mark.parametrize("cause", ["not a database", "folder", "no access"])
def test_a_database_that_cannot_be_read_is_named_with_the_code_of_its_driver(tmp_path: Path, cause: str) -> None:
    target = tmp_path / "private.db"
    if cause == "folder":
        target.mkdir()
    else:
        target.write_bytes(b"no database " * 100)
    if cause == "no access":
        target.chmod(0)
    sink = DatabaseSink(_config(f"sqlite:///{target}"))
    with pytest.raises(AppendTargetError) as refused:
        check_fresh_append_targets(RunMode.LIVE, {"sales": sink}, ExecutionGraph())
    code = {"not a database": "SQLITE_NOTADB", "folder": "SQLITE_", "no access": "SQLITE_CANTOPEN"}[cause]
    assert f"the database can't be read ({code}" in str(refused.value)
    assert "private.db" not in str(refused.value)


def test_a_column_name_that_is_no_text_is_refused_with_the_output_named(tmp_path: Path) -> None:
    target = tmp_path / "private.db"
    _provision(f"sqlite:///{target}")
    with closing(sqlite3.connect(target)) as db:
        db.execute("ALTER TABLE output ADD COLUMN zzzz TEXT")
    target.write_bytes(target.read_bytes().replace(b"zzzz", b"Str\xdf"))
    with pytest.raises(AppendTargetError, match=r"Output 'sales': the database can't be read \(OperationalError\)"):
        check_fresh_append_targets(RunMode.LIVE, {"sales": DatabaseSink(_config(f"sqlite:///{target}"))}, ExecutionGraph())


def test_a_run_undoes_the_unfinished_commit_of_an_interrupted_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a connection that writes can undo it, so the check leaves this database to the run."""
    source = tmp_path / "source.db"
    target = tmp_path / "deals.db"
    monkeypatch.setattr(seed, "DB_PATH", source)
    seed.main()
    with closing(sqlite3.connect(source, isolation_level=None)) as writer:
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE unfinished(id INTEGER)")
        writer.executemany("INSERT INTO high_value_deals(id, customer) VALUES (?, ?)", [(7, "x" * 3000)] * 200)
        written = source.read_bytes()
        target.write_bytes(written[:100] + bytes(924) + written[1024:])  # The first page was torn. The journal has the old one.
        target.with_name("deals.db-journal").write_bytes(source.with_name("source.db-journal").read_bytes())
    with (
        closing(sqlite3.connect(f"file:{target}?mode=ro", uri=True)) as reader,
        pytest.raises(sqlite3.OperationalError) as unfinished,
    ):
        reader.execute("SELECT * FROM high_value_deals")
    assert unfinished.value.sqlite_errorname == "SQLITE_READONLY_ROLLBACK"

    result = run(tmp_path, _example(tmp_path, target, 5000))

    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT id, customer FROM high_value_deals").fetchall() == [(1, "Alice")]


def test_a_page_that_is_being_written_is_read_again_with_a_lock(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'sales.db'}"
    _provision(url, table="output")
    sink = DatabaseSink(_config(url))
    modes = []
    inspect = sink._inspect_target_contract

    def half_written_at_first(engine):
        @event.listens_for(engine, "do_connect")
        def note(_dialect, _record, args, _options):
            modes.append(args[0].partition("?")[2])

        with engine.connect():
            pass
        if len(modes) == 1:
            raise DatabaseError("SELECT 1", {}, sqlite3.DatabaseError("database disk image is malformed"))
        return inspect(engine)

    with patch.object(sink, "_inspect_target_contract", side_effect=half_written_at_first):
        check_fresh_append_targets(RunMode.LIVE, {"sales": sink}, ExecutionGraph())
    assert modes == ["mode=ro&immutable=1", "mode=ro"]


def test_database_inspection_only_runs_for_live_execution(tmp_path: Path) -> None:
    target = tmp_path / "missing.db"
    settings = _example(tmp_path, target, 5000)
    sink = DatabaseSink(_config(f"sqlite:///{target}"))
    with patch.object(database_sink, "create_engine") as create:
        for mode in (RunMode.REPLAY, RunMode.VERIFY):
            check_fresh_append_targets(mode, {"sales": sink}, ExecutionGraph())
        dry = run(tmp_path, settings, dry_run=True)
        assert dry.exit_code == 0, dry.output
        validate = CliRunner().invoke(app, ["--no-dotenv", "validate", "-s", str(tmp_path / "settings.yaml")])
        assert validate.exit_code == 0, validate.output
        create.assert_not_called()
    assert not target.exists()
