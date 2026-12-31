"""What the command line reports when a user's stop meets a leader that may no longer lead.

The commands run for real, down to the plugins. The stop is a real SIGINT. It
arrives inside the batch that the end of the input flushes, right after the
heartbeat made its finding, and one more transform is still to do.
"""

from __future__ import annotations

import signal
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import runs_table
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.plugins.transforms.batch_stats import BatchStats
from tests.fixtures.landscape import expire_leader_seat

_COMMANDS = ["run", "resume"]


@dataclass(frozen=True)
class Ended:
    exit_code: int
    stdout: str
    stderr: str
    status: RunStatus
    output_written: bool


class Pipeline:
    """Three rows, one batch at the end of the input, one transform after it."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.url = f"sqlite:///{root / 'audit.db'}"
        self.output = root / "output.jsonl"
        self.during_batch: Callable[[], None] = lambda: None
        self.heartbeats: list[RunHeartbeatThread] = []
        self._monkeypatch = monkeypatch
        (root / "input.csv").write_text("id,amount\n1,10\n2,20\n3,30\n")
        (root / "payloads").mkdir(mode=0o700)
        observed = {"schema": {"mode": "observed"}}
        self.settings = root / "settings.yaml"
        self.settings.write_text(
            yaml.dump(
                {
                    "sources": {
                        "primary": {
                            "plugin": "csv",
                            "on_success": "batch_in",
                            "options": {"path": str(root / "input.csv"), "on_validation_failure": "discard"}
                            | {"schema": {"mode": "fixed", "fields": ["id: int", "amount: int"]}},
                        }
                    },
                    "aggregations": [
                        {
                            "name": "totals",
                            "plugin": "batch_stats",
                            "input": "batch_in",
                            "on_success": "summary",
                            "on_error": "discard",
                            "trigger": {"count": 100},
                            "output_mode": "transform",
                            "options": observed | {"value_field": "amount"},
                        }
                    ],
                    "transforms": [
                        {
                            "name": "last_step",
                            "plugin": "passthrough",
                            "input": "summary",
                            "on_success": "output",
                            "on_error": "discard",
                            "options": observed,
                        }
                    ],
                    "sinks": {
                        "output": {
                            "plugin": "json",
                            "on_write_failure": "discard",
                            "options": observed | {"path": str(self.output)},
                        }
                    },
                    "landscape": {"url": self.url},
                    "payload_store": {"backend": "filesystem", "base_path": str(root / "payloads")},
                }
            )
        )
        process, start = BatchStats.process, RunHeartbeatThread.start

        def act_and_process(plugin: BatchStats, *args: Any) -> Any:
            self.during_batch()
            return process(plugin, *args)

        def remember_and_start(heartbeat: RunHeartbeatThread) -> None:
            self.heartbeats.append(heartbeat)
            start(heartbeat)

        monkeypatch.setattr(BatchStats, "process", act_and_process)
        monkeypatch.setattr(RunHeartbeatThread, "start", remember_and_start)

    def end(self, command: str, during_batch: Callable[[], None]) -> Ended:
        """Run ``command`` to its end. A run for ``resume`` first fails in the same batch."""
        if command == "resume":

            def fail() -> None:
                raise RuntimeError("the first attempt fails")

            self.during_batch = fail
            first = CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(self.settings), "--execute"])
            assert first.exit_code == 4, first.output
            assert self._status() is RunStatus.FAILED
        self.during_batch = during_batch
        target = [self._run_id()] if command == "resume" else []
        result = CliRunner().invoke(app, ["--no-dotenv", command, *target, "--settings", str(self.settings), "--execute"])
        return Ended(
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            status=self._status(),
            output_written=self.output.exists() and self.output.read_text() != "",
        )

    def lose_the_seat(self) -> None:
        with LandscapeDB.from_url(self.url, create_tables=False) as db:
            run_id = self._run_id()
            expire_leader_seat(db, run_id)
            RecorderFactory(db).run_coordination.acquire_run_leadership(
                run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=300, entry_point="resume"
            )
        self.heartbeats[-1]._step_beat()

    def find_damage(self) -> None:
        def damaged(*_args: Any, **_arguments: Any) -> Any:
            raise AuditIntegrityError("the worker's registration is gone")

        self._monkeypatch.setattr(RunCoordinationRepository, "worker_heartbeat", damaged)
        self.heartbeats[-1]._step_beat()

    def _run_id(self) -> str:
        with LandscapeDB.from_url(self.url, create_tables=False) as db, db.engine.connect() as conn:
            return conn.execute(select(runs_table.c.run_id)).scalar_one()

    def _status(self) -> RunStatus:
        with LandscapeDB.from_url(self.url, create_tables=False) as db, db.engine.connect() as conn:
            return RunStatus(conn.execute(select(runs_table.c.status)).scalar_one())


@pytest.fixture
def pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    return Pipeline(tmp_path, monkeypatch)


def the_users_stop() -> None:
    signal.raise_signal(signal.SIGINT)


def _reported_as_a_stop(ended: Ended) -> bool:
    return "interrupted after" in ended.stdout or "Resume with: elspeth resume" in ended.stdout


@pytest.mark.parametrize("command", _COMMANDS)
def test_a_users_stop_alone_ends_the_run_interrupted(pipeline: Pipeline, command: str) -> None:
    """The control: the stop is reported as a stop when nothing else happened."""
    ended = pipeline.end(command, the_users_stop)

    assert (ended.exit_code, ended.status) == (3, RunStatus.INTERRUPTED), ended.stderr
    assert _reported_as_a_stop(ended)
    assert not ended.output_written


@pytest.mark.parametrize("command", _COMMANDS)
def test_a_stop_after_the_seat_was_taken_over_is_not_reported_as_a_stop(pipeline: Pipeline, command: str) -> None:
    def lose_the_seat_then_stop() -> None:
        pipeline.lose_the_seat()
        the_users_stop()

    ended = pipeline.end(command, lose_the_seat_then_stop)

    assert ended.exit_code == 4, ended.stdout
    assert "Run leadership lost" in ended.stderr
    assert not _reported_as_a_stop(ended)
    # The run is the new leader's now: this process recorded no ending for it.
    assert ended.status is RunStatus.RUNNING
    assert not ended.output_written


@pytest.mark.parametrize("command", _COMMANDS)
def test_a_stop_after_a_stored_finding_ends_with_the_finding(pipeline: Pipeline, command: str) -> None:
    def find_damage_then_stop() -> None:
        pipeline.find_damage()
        the_users_stop()

    ended = pipeline.end(command, find_damage_then_stop)

    assert ended.exit_code == 4, ended.stdout
    assert "AuditIntegrityError: the worker's registration is gone" in ended.stderr
    assert not _reported_as_a_stop(ended)
    assert ended.status is RunStatus.FAILED
    assert not ended.output_written
