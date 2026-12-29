"""Command secret records follow the run that consumes each value."""

from __future__ import annotations

import copy
import sqlite3
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select

from elspeth.cli import app
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.schema import runs_table, secret_resolutions_table
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.engine.orchestrator.core import Orchestrator
from tests.integration.cli.test_cli import _make_minimal_settings, _seed_joinable_completed_pipeline_run, runner


def _declare_landscape_address(settings_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    document = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    url = document["landscape"]["url"]
    document["landscape"]["url"] = "${LANDSCAPE_ADDRESS}"
    settings_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("LANDSCAPE_ADDRESS", url)
    return url


def test_parent_and_dependency_secret_records_link_to_their_own_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_path = _make_minimal_settings(tmp_path)
    document = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    url = document["landscape"]["url"]
    document["landscape"]["url"] = "${LANDSCAPE_ADDRESS}"
    dependency = copy.deepcopy(document)
    dependency["sinks"]["default"]["options"]["path"] = str(tmp_path / "dependency.json")
    innermost = copy.deepcopy(dependency)
    innermost["sinks"]["default"]["options"]["path"] = str(tmp_path / "innermost.json")
    (tmp_path / "innermost.yaml").write_text(yaml.safe_dump(innermost), encoding="utf-8")
    dependency["depends_on"] = [{"name": "before_first", "settings": "./innermost.yaml"}]
    dependency_path = tmp_path / "dependency.yaml"
    dependency_path.write_text(yaml.safe_dump(dependency), encoding="utf-8")
    document["sinks"]["default"]["options"]["path"] = str(tmp_path / "parent.json")
    document["depends_on"] = [{"name": "first", "settings": "./dependency.yaml"}]
    settings_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("LANDSCAPE_ADDRESS", url)
    with LandscapeDB.from_url(url):
        pass
    recorded_at_start: list[int] = []
    real_run = Orchestrator.run

    def count_then_run(self: Orchestrator, *args: Any, **kwargs: Any) -> Any:
        with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as connection:
            recorded_at_start.append(len(connection.execute(select(secret_resolutions_table.c.resolution_id)).all()))
        return real_run(self, *args, **kwargs)

    with (
        patch.object(Orchestrator, "run", count_then_run),
        patch(
            "elspeth.engine.orchestrator.shutdown.shutdown_handler_context",
            autospec=True,
            return_value=nullcontext((threading.Event(), None)),
        ),
    ):
        result = runner.invoke(app, ["run", "--settings", str(settings_path), "--execute"])

    assert result.exit_code == 0, result.output
    with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as connection:
        run_ids = set(connection.execute(select(runs_table.c.run_id)).scalars())
        secret_rows = connection.execute(
            select(
                secret_resolutions_table.c.env_var_name,
                secret_resolutions_table.c.run_id,
            )
        ).all()
    assert len(run_ids) == 3
    assert recorded_at_start == [3, 3, 3]  # every access of the chain is on record before its first run begins
    assert {row.env_var_name for row in secret_rows} == {"LANDSCAPE_ADDRESS"}
    assert {row.run_id for row in secret_rows} == run_ids


def test_join_record_exists_and_is_linked_before_follower_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with patch(
        "elspeth.engine.orchestrator.shutdown.shutdown_handler_context",
        autospec=True,
        return_value=nullcontext((threading.Event(), None)),
    ):
        settings_path, run_id = _seed_joinable_completed_pipeline_run(tmp_path)
    url = _declare_landscape_address(settings_path, monkeypatch)

    def inspect_before_drain(*_args: object) -> None:
        with LandscapeDB.from_url(url, create_tables=False) as db:
            rows = SecretUseRepository(db).get_for_run(run_id)
        matching = [row for row in rows if row.occurrence_kind == "join" and row.env_var_name == "LANDSCAPE_ADDRESS"]
        assert len(matching) == 1

    with (
        patch(
            "elspeth.engine.orchestrator.follower.FollowerProcessor._drain_loop",
            autospec=True,
            side_effect=inspect_before_drain,
        ),
        patch(
            "elspeth.engine.orchestrator.shutdown.shutdown_handler_context",
            autospec=True,
            return_value=nullcontext((threading.Event(), None)),
        ),
        patch(
            "elspeth.engine.orchestrator.follower.interrupt_context",
            autospec=True,
            return_value=nullcontext(),
        ),
    ):
        result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path), "--format", "json"])

    assert result.exit_code == 0, result.output


def test_refused_pre_run_writes_remain_for_the_linked_final_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_path = _make_minimal_settings(tmp_path)
    url = _declare_landscape_address(settings_path, monkeypatch)
    with LandscapeDB.from_url(url):
        pass
    original = SecretUseRepository.record_command
    attempts = 0

    def refuse_until_run_finishes(repository: SecretUseRepository, *args: Any, **kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise LandscapeRecordError("controlled busy store")
        original(repository, *args, **kwargs)

    monkeypatch.setattr(SecretUseRepository, "record_command", refuse_until_run_finishes)
    with patch(
        "elspeth.engine.orchestrator.shutdown.shutdown_handler_context",
        autospec=True,
        return_value=nullcontext((threading.Event(), None)),
    ):
        result = runner.invoke(app, ["run", "--settings", str(settings_path), "--execute"])

    assert result.exit_code == 0, result.output
    assert attempts == 3
    with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as connection:
        rows = connection.execute(
            select(secret_resolutions_table.c.run_id).where(secret_resolutions_table.c.env_var_name == "LANDSCAPE_ADDRESS")
        ).all()
    assert len(rows) == 1
    assert rows[0].run_id is not None


@pytest.mark.timing_sensitive
def test_refused_early_write_is_recorded_once_after_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_path = _make_minimal_settings(tmp_path)
    url = _declare_landscape_address(settings_path, monkeypatch)
    with LandscapeDB.from_url(url):
        pass

    path = tmp_path / "landscape.db"
    lock = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    lock.execute("BEGIN IMMEDIATE")

    def release() -> None:
        time.sleep(6.2)
        lock.execute("ROLLBACK")
        lock.close()

    releaser = threading.Thread(target=release)
    releaser.start()
    with patch(
        "elspeth.engine.orchestrator.shutdown.shutdown_handler_context",
        autospec=True,
        return_value=nullcontext((threading.Event(), None)),
    ):
        result = runner.invoke(app, ["run", "--settings", str(settings_path), "--execute"])
    releaser.join()

    assert result.exit_code == 0, result.output
    assert "waiting for the SQLite write lock" in result.output
    with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as connection:
        rows = connection.execute(
            select(secret_resolutions_table.c.run_id).where(secret_resolutions_table.c.env_var_name == "LANDSCAPE_ADDRESS")
        ).all()
    assert len(rows) == 1
    assert rows[0].run_id is not None
