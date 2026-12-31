"""Ctrl-C at a follower fails no row.

The real ``elspeth join`` command joins a real run and claims its one READY
row. A real SIGINT arrives while the row's step is running. The follower
leaves the run with exit code 3, and nothing is decided for the row: no row
error, no outcome. Its claim stays for the run to take back.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.core.landscape.schema import node_states_table, token_outcomes_table, token_work_items_table, transform_errors_table
from elspeth.plugins.transforms.passthrough import PassThrough
from tests.e2e.recovery.test_join_applies_settings_retry import JoinableRun, a_running_run_with_one_ready_row
from tests.integration.pipeline.test_a_cancelled_run_waits_for_held_locks import (
    _AS_IN_A_TERMINAL,
    SAYS_WHEN_IT_BEATS,
    SOON,
    Holder,
    another_beat,
)
from tests.integration.pipeline.test_run_waits_for_held_locks import _Holder

_PROCESSING_YAML = """
transforms:
  - name: step
    plugin: passthrough
    input: processing
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
"""


@pytest.mark.timeout(120)
def test_ctrl_c_at_a_follower_decides_nothing_for_its_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.cli import app

    joinable = a_running_run_with_one_ready_row(tmp_path, _PROCESSING_YAML)
    calls: list[int] = []

    def interrupted_in_the_step(_plugin: PassThrough, _row: Any, _ctx: Any) -> Any:
        calls.append(len(calls))
        # The first signal interrupts a follower: it arrives as KeyboardInterrupt, here.
        signal.raise_signal(signal.SIGINT)
        raise AssertionError("the signal did not interrupt the step")

    monkeypatch.setattr(PassThrough, "process", interrupted_in_the_step)

    try:
        result = CliRunner().invoke(app, ["join", joinable.run_id, "--settings", str(joinable.settings_path)])

        with joinable.db.engine.connect() as conn:
            states = conn.execute(
                select(node_states_table.c.attempt, node_states_table.c.status)
                .where(node_states_table.c.token_id == joinable.token_id)
                .where(node_states_table.c.node_id == joinable.target_node_id)
                .order_by(node_states_table.c.attempt)
            ).all()
            item_status = conn.execute(
                select(token_work_items_table.c.status).where(token_work_items_table.c.token_id == joinable.token_id)
            ).scalar_one()
            row_errors = conn.execute(
                select(transform_errors_table.c.error_id).where(transform_errors_table.c.token_id == joinable.token_id)
            ).all()
            outcomes = conn.execute(
                select(token_outcomes_table.c.outcome_id).where(token_outcomes_table.c.token_id == joinable.token_id)
            ).all()
    finally:
        joinable.db.close()

    assert result.exit_code == 3, result.output
    assert "interrupted (SIGINT). Departed from run" in result.output
    assert len(calls) == 1
    assert (row_errors, outcomes) == ([], [])
    assert ([(int(state.attempt), str(state.status)) for state in states], str(item_status)) == ([(0, "failed")], "leased")


_PAUSES_IN_THE_STEP = """
import sys, time
from pathlib import Path

from elspeth.cli import app
from elspeth.plugins.transforms.passthrough import PassThrough

folder, process = Path(sys.argv[1]), PassThrough.process


def pausing(self, row, ctx):
    (folder / "reached").touch()
    while not (folder / "go").exists():
        time.sleep(0.01)
    return process(self, row, ctx)


PassThrough.process = pausing
sys.argv = ["elspeth", "join", sys.argv[2], "--settings", sys.argv[3]]
app()
"""


def one_ctrl_c_ends_a_join_that_waits(
    tmp_path: Path,
    joinable: JoinableRun,
    holder: Holder,
    waits: Callable[[str], bool],
    *,
    while_held: Callable[[], None] = lambda: None,
    in_the_step: bool = False,
) -> None:
    """The worker waits for a lock that nobody releases, to record its row. One Ctrl-C ends the command soon.

    ``in_the_step`` keeps the row in its step, so that only the heartbeat waits.
    """
    said = tmp_path / "said.txt"
    with said.open("w") as output:
        command = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _AS_IN_A_TERMINAL + SAYS_WHEN_IT_BEATS + _PAUSES_IN_THE_STEP,
                str(tmp_path),
                joinable.run_id,
                str(joinable.settings_path),
            ],
            stdout=output,
            stderr=output,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        )

    def until(reached: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 60
        while not reached():
            assert command.poll() is None and time.monotonic() < deadline, said.read_text()
            time.sleep(0.05)

    try:
        until((tmp_path / "reached").exists)
        holder.take(None)
        if not in_the_step:
            (tmp_path / "go").touch()
        until(lambda: waits(said.read_text()))
        command.send_signal(signal.SIGINT)
        started = time.monotonic()
        assert command.wait(40) == 3, said.read_text()
        assert time.monotonic() - started < SOON, said.read_text()
        assert "interrupted (SIGINT)" in said.read_text()
        assert not holder.release.is_set()
        while_held()
    finally:
        if command.poll() is None:
            command.kill()
            command.wait(10)
        holder.end()
    with joinable.db.engine.connect() as conn:
        assert (
            conn.scalars(select(transform_errors_table.c.error_id).where(transform_errors_table.c.token_id == joinable.token_id)).all()
            == []
        )
        assert (
            conn.scalars(select(token_outcomes_table.c.outcome_id).where(token_outcomes_table.c.token_id == joinable.token_id)).all() == []
        )


@pytest.mark.timeout(180)
@pytest.mark.parametrize("in_the_step", [False, True], ids=["the row waits", "only the heartbeat waits"])
def test_one_ctrl_c_ends_a_join_that_waits_for_a_held_lock(tmp_path: Path, in_the_step: bool) -> None:
    joinable = a_running_run_with_one_ready_row(tmp_path, _PROCESSING_YAML)
    try:
        holder = _Holder(Path(str(joinable.db.engine.url.database)), at_most=150)
        said = tmp_path / "said.txt"
        beat = another_beat(said.read_text)
        one_ctrl_c_ends_a_join_that_waits(
            tmp_path,
            joinable,
            holder,
            lambda now: beat() if in_the_step else "is waiting for the SQLite write lock" in now,
            in_the_step=in_the_step,
        )
    finally:
        joinable.db.close()
