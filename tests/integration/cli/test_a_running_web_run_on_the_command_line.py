"""What the command line says and does with a run that a web server started and that is still running.

The web service continues such a run by itself, so ``elspeth resume`` refuses
it until it is ended. The dry runs and the hint for a follower have to say
that beforehand, and the way that they name has to lead to a finished run.
"""

from __future__ import annotations

import json
import signal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from elspeth.cli import _emit_leaderless_run_guidance, app
from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import run_start_admissions_table, runs_table
from tests.integration.cli.test_a_signal_names_the_cause_of_the_stop import Pipeline

_OWNED = "this run was started by the web service and is still running there"


@pytest.fixture
def pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    """A run with one row in work, left as RUNNING with no leader, as a server that was killed leaves it."""
    pipeline = Pipeline(tmp_path, monkeypatch)
    pipeline.signal = signal.SIGTERM
    assert pipeline.command("run", "--execute").status is RunStatus.INTERRUPTED
    with LandscapeDB.from_url(pipeline.url, create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(runs_table.update().values(status=RunStatus.RUNNING, completed_at=None, reproducibility_grade=None))
    return pipeline


def _started_by_the_web_service(pipeline: Pipeline) -> None:
    with LandscapeDB.from_url(pipeline.url, create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(
            run_start_admissions_table.insert().values(
                run_id=pipeline.run_id(), permit_id="permit-1", permit_epoch=1, subject_hash="a" * 64, state="executing"
            )
        )


def _said(pipeline: Pipeline, *arguments: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["--no-dotenv", *arguments, "--settings", str(pipeline.settings)])
    return result.exit_code, result.output


def _hint_for_a_follower(pipeline: Pipeline, capsys: pytest.CaptureFixture[str]) -> str:
    with LandscapeDB.from_url(pipeline.url, create_tables=False) as db:
        _emit_leaderless_run_guidance(db, pipeline.run_id())
    return capsys.readouterr().out


def test_the_dry_run_of_resume_refuses_what_execute_refuses(pipeline: Pipeline) -> None:
    _started_by_the_web_service(pipeline)
    run_id = pipeline.run_id()

    dry_run = _said(pipeline, "resume", run_id)
    executed = _said(pipeline, "resume", run_id, "--execute")

    for exit_code, output in (dry_run, executed):
        assert exit_code == 1, output
        assert f"Cannot resume run {run_id}: {_OWNED}" in output
        assert "can be resumed." not in output
        assert f"elspeth abandon {run_id} --execute" in output
    exit_code, output = _said(pipeline, "resume", run_id, "--format", "json")
    assert exit_code == 1
    refused = json.loads(output)
    assert (refused["event"], refused["reason"]) == ("not_resumable", "run_owned_by_admitting_service")


def test_the_dry_run_of_abandon_names_the_way_and_the_way_finishes_the_run(pipeline: Pipeline, capsys: pytest.CaptureFixture[str]) -> None:
    _started_by_the_web_service(pipeline)
    run_id = pipeline.run_id()

    exit_code, output = _said(pipeline, "abandon", run_id)

    assert exit_code == 0, output
    assert "Resumable: not while it is running — the web service that started this run continues it by itself" in output
    assert f"To take it over here, end it with --execute, then use `elspeth resume {run_id} --execute`." in output
    assert "prefer `elspeth resume" not in output
    assert "Pending tokens and open sink effects would remain unchanged." in output
    exit_code, output = _said(pipeline, "abandon", run_id, "--format", "json")
    preflight = json.loads(output)
    assert (exit_code, preflight["resumable"], preflight["admissible"]) == (0, False, True)
    assert _OWNED in preflight["resume_reason"]
    hint = _hint_for_a_follower(pipeline, capsys)
    assert "Take over the run with" not in hint
    assert hint.index(f"elspeth abandon {run_id} --execute") < hint.index(f"elspeth resume {run_id} --execute")

    ended = pipeline.command("abandon", run_id, "--execute")
    assert (ended.exit_code, ended.status) == (0, RunStatus.INTERRUPTED), ended.stdout
    finished = pipeline.command("resume", run_id, "--execute")

    assert (finished.exit_code, finished.status) == (0, RunStatus.COMPLETED), finished.stdout
    assert (sorted(finished.written), finished.row_errors, finished.outcomes) == ([1, 2, 3], 0, 3)


def test_a_refused_join_leaves_the_way_to_the_dry_run_of_resume(pipeline: Pipeline) -> None:
    """The dry run knows who continues the run; a join that names the takeover itself is wrong for a Web run."""
    _started_by_the_web_service(pipeline)
    run_id = pipeline.run_id()

    exit_code, output = _said(pipeline, "join", run_id)

    assert exit_code == 1, output
    assert "take the seat" not in output
    assert f"no live leader — the dry run `elspeth resume {run_id}` says who continues the run and how to take it over" in output
    assert _OWNED in _said(pipeline, "resume", run_id)[1]


def test_a_running_run_of_the_command_line_is_still_offered_a_resume(pipeline: Pipeline, capsys: pytest.CaptureFixture[str]) -> None:
    """Control: the start permit decides, not the status."""
    run_id = pipeline.run_id()

    assert _said(pipeline, "resume", run_id)[0] == 0
    assert f"Resumable: yes — prefer `elspeth resume {run_id} --execute`" in _said(pipeline, "abandon", run_id)[1]
    assert _hint_for_a_follower(pipeline, capsys) == f"Take over the run with: elspeth resume {run_id} --execute\n"

    finished = pipeline.command("resume", run_id, "--execute")

    assert (finished.exit_code, finished.status) == (0, RunStatus.COMPLETED), finished.stdout
    assert sorted(finished.written) == [1, 2, 3]
