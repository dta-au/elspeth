"""What the command line does with a row in work when a signal stops the run.

The commands run for real, down to the plugins, and the signal is a real one.
It arrives while one of three steps has one of three rows. SIGTERM is what a
host sends a process that it is about to end. SIGINT is the person at the
terminal, who pauses the run with Ctrl-C. After either the run is meant to go
on: the row goes back undecided and ``elspeth resume`` finishes it.
"""

from __future__ import annotations

import json
import signal
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.results import TransformResult
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import (
    metadata,
    node_states_table,
    rows_table,
    runs_table,
    token_outcomes_table,
    tokens_table,
    transform_errors_table,
)
from elspeth.engine.orchestrator import Orchestrator
from elspeth.plugins.transforms.passthrough import PassThrough

_ROW_IN_WORK = 2


@dataclass(frozen=True)
class Ended:
    exit_code: int
    stdout: str
    status: RunStatus
    written: list[int]
    row_errors: int
    outcomes: int


class Pipeline:
    """Three rows through three steps into one file."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.url = f"sqlite:///{root / 'audit.db'}"
        self.output = root / "output.jsonl"
        self.output_is_an_array = False
        self.signal: signal.Signals | None = None
        # The row that is in work when the signal arrives, and which of its calls: the second is its second step in a new run.
        self.row_in_work = _ROW_IN_WORK
        self.signal_in_call = 2
        self.first_step_fails_the_row_when_driven_again = False
        self.calls: Counter[int] = Counter()
        (root / "input.csv").write_text("id,amount\n1,10\n2,20\n3,30\n")
        (root / "payloads").mkdir(mode=0o700)
        observed = {"schema": {"mode": "observed"}}
        steps = ["first", "second", "third"]
        self.settings = root / "settings.yaml"
        self.settings.write_text(
            yaml.dump(
                {
                    "sources": {
                        "primary": {
                            "plugin": "csv",
                            "on_success": "to_first",
                            "options": {"path": str(root / "input.csv"), "on_validation_failure": "discard", "snapshot_for_resume": True}
                            | {"schema": {"mode": "fixed", "fields": ["id: int", "amount: int"]}},
                        }
                    },
                    "transforms": [
                        {
                            "name": name,
                            "plugin": "passthrough",
                            "input": f"to_{name}",
                            "on_success": f"to_{steps[at + 1]}" if at + 1 < len(steps) else "output",
                            "on_error": "discard",
                            "options": observed,
                        }
                        for at, name in enumerate(steps)
                    ],
                    "sinks": {
                        "output": {
                            "plugin": "json",
                            "on_write_failure": "discard",
                            "options": observed | {"path": str(self.output), "format": "jsonl"},
                        }
                    },
                    "landscape": {"url": self.url},
                    "payload_store": {"backend": "filesystem", "base_path": str(root / "payloads")},
                }
            )
        )
        process = PassThrough.process

        def signal_and_process(plugin: PassThrough, row: Any, *args: Any) -> Any:
            self.calls[row["id"]] += 1
            if self.signal is not None and row["id"] == self.row_in_work and self.calls[row["id"]] == self.signal_in_call:
                sent, self.signal = self.signal, None
                # Without the run's own handler the signal would end the test process.
                handler = signal.getsignal(sent)
                assert callable(handler) and handler is not signal.default_int_handler
                signal.raise_signal(sent)
            if self.first_step_fails_the_row_when_driven_again and row["id"] == _ROW_IN_WORK and self.calls[row["id"]] == 3:
                return TransformResult.error({"reason": "validation_failed"}, retryable=False)
            return process(plugin, row, *args)

        monkeypatch.setattr(PassThrough, "process", signal_and_process)

    def write_a_json_array(self) -> None:
        settings = yaml.safe_load(self.settings.read_text())
        settings["sinks"]["output"]["options"]["format"] = "json"
        self.output_is_an_array = True
        self.settings.write_text(yaml.dump(settings))

    def command(self, *arguments: str) -> Ended:
        result = CliRunner().invoke(app, ["--no-dotenv", *arguments, "--settings", str(self.settings)])
        with LandscapeDB.from_url(self.url, create_tables=False) as db, db.engine.connect() as conn:
            status = RunStatus(conn.execute(select(runs_table.c.status)).scalar_one())
            row_errors = len(conn.execute(select(transform_errors_table.c.error_id)).all())
            outcomes = len(conn.execute(select(token_outcomes_table.c.outcome_id).where(token_outcomes_table.c.completed == 1)).all())
        text = self.output.read_text() if self.output.exists() else ""
        rows = json.loads(text) if self.output_is_an_array else [json.loads(line) for line in text.splitlines()]
        written = [row["id"] for row in rows]
        return Ended(
            exit_code=result.exit_code, stdout=result.stdout, status=status, written=written, row_errors=row_errors, outcomes=outcomes
        )

    def run_id(self) -> str:
        with LandscapeDB.from_url(self.url, create_tables=False) as db, db.engine.connect() as conn:
            return conn.execute(select(runs_table.c.run_id)).scalar_one()

    def states_of_the_row_in_work(self) -> list[tuple[int, int, str]]:
        """(step, attempt, status) of every state that the row in work has, in that order."""
        states = node_states_table.c
        with LandscapeDB.from_url(self.url, create_tables=False) as db, db.engine.connect() as conn:
            rows = conn.execute(
                select(states.step_index, states.attempt, states.status)
                .join(tokens_table, tokens_table.c.token_id == states.token_id)
                .join(rows_table, rows_table.c.row_id == tokens_table.c.row_id)
                .where(rows_table.c.source_row_index == _ROW_IN_WORK - 1)
                .order_by(states.step_index, states.attempt)
            ).all()
        return [(row.step_index, row.attempt, row.status) for row in rows]


@pytest.fixture
def pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    return Pipeline(tmp_path, monkeypatch)


_SIGNALS = [signal.SIGTERM, signal.SIGINT]


@pytest.mark.parametrize("sent", _SIGNALS)
def test_a_signal_hands_the_row_in_work_back_and_resume_finishes_it(pipeline: Pipeline, sent: signal.Signals) -> None:
    pipeline.signal = sent

    stopped = pipeline.command("run", "--execute")

    # Interrupted in order, and nothing is decided for the row in work.
    assert (stopped.exit_code, stopped.status) == (3, RunStatus.INTERRUPTED), stopped.stdout
    assert (stopped.written, stopped.row_errors, stopped.outcomes) == ([1], 0, 1)
    assert "Pipeline interrupted after 2 rows." in stopped.stdout
    assert "Rows in work, waiting for resume: 1" in stopped.stdout
    assert "Rows not completed" not in stopped.stdout
    # The screen says how to go on.
    assert f"Resume with: elspeth resume {pipeline.run_id()} --execute" in stopped.stdout

    preview = pipeline.command("resume", pipeline.run_id())

    assert preview.exit_code == 0, preview.stdout
    assert "Scheduler work items (to re-drive): 1" in preview.stdout
    assert "Rows in work, waiting for resume: 1" in preview.stdout

    finished = pipeline.command("resume", pipeline.run_id(), "--execute")

    assert (finished.exit_code, finished.status) == (0, RunStatus.COMPLETED), finished.stdout
    assert (sorted(finished.written), finished.row_errors, finished.outcomes) == ([1, 2, 3], 0, 3)
    # Only the row that was in work is called again: twice before the signal, then once by each step.
    assert pipeline.calls == {1: 3, 2: 5, 3: 3}


@pytest.mark.parametrize("sent", _SIGNALS)
@pytest.mark.parametrize("step", [1, 2, 3])
@pytest.mark.parametrize("row", [1, 2, 3])
def test_a_signal_in_any_step_of_any_row_fails_no_row_and_the_resumed_run_ends_as_an_unstopped_one(
    pipeline: Pipeline, sent: signal.Signals, row: int, step: int
) -> None:
    pipeline.signal, pipeline.row_in_work, pipeline.signal_in_call = sent, row, step

    stopped = pipeline.command("run", "--execute")

    assert (stopped.exit_code, stopped.status, stopped.row_errors) == (3, RunStatus.INTERRUPTED, 0), stopped.stdout
    assert "Rows not completed" not in stopped.stdout

    finished = pipeline.command("resume", pipeline.run_id(), "--execute")

    assert (finished.exit_code, finished.status) == (0, RunStatus.COMPLETED), finished.stdout
    assert (sorted(finished.written), finished.row_errors, finished.outcomes) == ([1, 2, 3], 0, 3)
    # A row whose last step had the signal was finished. Any other row in work goes through its steps again.
    again = 0 if step == 3 else step
    assert pipeline.calls == {each: 3 + (again if each == row else 0) for each in (1, 2, 3)}


@pytest.mark.parametrize("sent", _SIGNALS)
def test_a_signal_during_a_resume_hands_the_row_back_again(pipeline: Pipeline, sent: signal.Signals) -> None:
    pipeline.signal = sent
    stopped = pipeline.command("run", "--execute")
    assert (stopped.exit_code, stopped.status, stopped.row_errors) == (3, RunStatus.INTERRUPTED, 0), stopped.stdout

    # The resume drives the row from its first step: its fourth call is its second step again.
    pipeline.signal, pipeline.signal_in_call = sent, 4
    stopped_again = pipeline.command("resume", pipeline.run_id(), "--execute")

    assert (stopped_again.exit_code, stopped_again.status) == (3, RunStatus.INTERRUPTED), stopped_again.stdout
    assert (stopped_again.written, stopped_again.row_errors, stopped_again.outcomes) == ([1], 0, 1)
    assert "Rows in work, waiting for resume: 1" in stopped_again.stdout
    assert "Rows not completed" not in stopped_again.stdout

    finished = pipeline.command("resume", pipeline.run_id(), "--execute")

    assert (finished.exit_code, finished.status) == (0, RunStatus.COMPLETED), finished.stdout
    assert (sorted(finished.written), finished.row_errors, finished.outcomes) == ([1, 2, 3], 0, 3)
    assert pipeline.calls == {1: 3, 2: 7, 3: 3}


def test_a_row_that_fails_when_resume_drives_it_again_is_listed_as_not_completed(pipeline: Pipeline) -> None:
    """The row had passed the first step when the host's signal came. The first step fails it in the new drive."""
    pipeline.signal = signal.SIGTERM
    pipeline.first_step_fails_the_row_when_driven_again = True

    stopped = pipeline.command("run", "--execute")

    assert (stopped.exit_code, stopped.status, stopped.row_errors) == (3, RunStatus.INTERRUPTED, 0), stopped.stdout

    finished = pipeline.command("resume", pipeline.run_id(), "--execute")

    assert (finished.exit_code, finished.status) == (1, RunStatus.COMPLETED_WITH_FAILURES), finished.stdout
    assert (sorted(finished.written), finished.row_errors, finished.outcomes) == ([1, 3], 1, 3)
    assert pipeline.calls == {1: 3, 2: 3, 3: 3}
    # The row passed the first step in the drive that was given up, and failed there in the next.
    assert pipeline.states_of_the_row_in_work() == [(0, 0, "completed"), (1, 0, "completed"), (1, 1, "failed"), (2, 0, "completed")]
    assert "Rows not completed (showing 1 of 1 transform failure)" in finished.stdout
    assert f"Source row index {_ROW_IN_WORK - 1} (" in finished.stdout


def test_no_resume_is_promised_for_an_output_that_resume_refuses(pipeline: Pipeline) -> None:
    """The report and the dry run say what ``resume --execute`` does with a JSON array."""
    pipeline.write_a_json_array()
    pipeline.signal = signal.SIGINT

    stopped = pipeline.command("run", "--execute")

    assert (stopped.exit_code, stopped.status) == (3, RunStatus.INTERRUPTED), stopped.stdout
    assert "Rows in work when the run stopped: 1" in stopped.stdout
    assert (
        "This run cannot be resumed: elspeth resume cannot continue a run with output 'output' (json). Start a fresh run." in stopped.stdout
    )
    assert "Resume with" not in stopped.stdout
    for arguments in ([], ["--execute"]):
        refused = pipeline.command("resume", pipeline.run_id(), *arguments)
        assert (refused.exit_code, refused.status) == (1, RunStatus.INTERRUPTED), arguments
        assert "can be resumed" not in refused.stdout


@pytest.mark.parametrize("sent", _SIGNALS)
def test_the_machine_reports_count_the_rows_that_wait_for_a_resume(pipeline: Pipeline, sent: signal.Signals) -> None:
    pipeline.signal = sent

    stopped = pipeline.command("run", "--execute", "--format", "json")

    events = [json.loads(line) for line in stopped.stdout.splitlines() if line.startswith("{")]
    (interrupted,) = [event for event in events if event["event"] == "interrupted"]
    assert (interrupted["rows_processed"], interrupted["rows_waiting_for_resume"]) == (2, 1)

    preview = json.loads(pipeline.command("resume", pipeline.run_id(), "--format", "json").stdout)

    assert (preview["scheduler_work_items"], preview["rows_waiting_for_resume"]) == (1, 1)


def _every_row_of_the_audit_store(url: str) -> dict[str, list[str]]:
    with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.connect() as conn:
        return {table.name: sorted(repr(tuple(row)) for row in conn.execute(select(table))) for table in metadata.sorted_tables}


@pytest.mark.parametrize("command", ["run", "resume"])
def test_a_cause_without_a_stop_signal_is_refused_before_anything_is_written(
    pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """A caller in code names the cause of a stop and passes no stop signal with it.

    The command line builds the real arguments, and the call is changed on its
    way into the engine. Every row of the audit store is read just before the
    engine's entry point and again when it has refused: nothing was added and
    nothing was changed.
    """
    if command == "resume":
        pipeline.signal = signal.SIGINT
        assert pipeline.command("run", "--execute").status is RunStatus.INTERRUPTED
        arguments = ["resume", pipeline.run_id(), "--execute"]
    else:
        LandscapeDB.from_url(pipeline.url).close()
        arguments = ["run", "--execute"]
    entry_point = {"run": Orchestrator.run, "resume": Orchestrator.resume}[command]
    with_its_signal: list[threading.Event] = []
    refusals: list[tuple[BaseException, dict[str, list[str]], dict[str, list[str]]]] = []

    def called_with_a_cause(orchestrator: Orchestrator, *args: Any, **named: Any) -> Any:
        if with_its_signal:
            named["shutdown_event"] = with_its_signal[0]
        before = _every_row_of_the_audit_store(pipeline.url)
        try:
            return entry_point(orchestrator, *args, stop_cause=lambda: StopCause.HOST, **named)
        except OrchestrationInvariantError as refused:
            refusals.append((refused, before, _every_row_of_the_audit_store(pipeline.url)))
            raise

    monkeypatch.setattr(Orchestrator, command, called_with_a_cause)

    result = CliRunner().invoke(app, ["--no-dotenv", *arguments, "--settings", str(pipeline.settings)])

    ((refused, before, after),) = refusals
    assert "pass shutdown_event with it" in str(refused)
    assert result.exit_code != 0
    assert after == before, {name: (len(before[name]), len(after[name])) for name in before if before[name] != after[name]}

    # Control: with its signal the same call is taken, the run finishes, and the reading above sees what it wrote.
    with_its_signal.append(threading.Event())
    ended = pipeline.command(*arguments)

    assert (ended.status, sorted(ended.written), len(refusals)) == (RunStatus.COMPLETED, [1, 2, 3], 1), ended.stdout
    assert _every_row_of_the_audit_store(pipeline.url) != before
