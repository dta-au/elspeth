"""Ctrl-C at a follower fails no row.

The real ``elspeth join`` command joins a real run and claims its one READY
row. A real SIGINT arrives while the row's step is running. The follower
leaves the run with exit code 3, and nothing is decided for the row: no row
error, no outcome. Its claim stays for the run to take back.
"""

from __future__ import annotations

import signal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.core.landscape.schema import node_states_table, token_outcomes_table, token_work_items_table, transform_errors_table
from elspeth.plugins.transforms.passthrough import PassThrough
from tests.e2e.recovery.test_join_applies_settings_retry import a_running_run_with_one_ready_row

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
        # Python's own handler is in place for a follower: the signal arrives as KeyboardInterrupt, here.
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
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
