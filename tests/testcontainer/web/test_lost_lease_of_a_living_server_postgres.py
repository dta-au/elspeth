"""PostgreSQL: a run's session lease runs out while the server that works on the run lives on.

The next recovery pass of that server ends the run or goes on with it, and its session is free again without a restart.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine, make_url
from tests.testcontainer.web import test_run_settlement_postgres as settlement

from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.engine.processor import RowProcessor
from elspeth.web.execution.settlement import MID_READ
from elspeth.web.sessions.engine import create_session_engine

pytestmark = pytest.mark.testcontainer

databases = settlement.databases
harness = settlement.harness

_PASS_SECONDS = 5
_FAIL_NOW, _FAILED, _RAN_OUT = "fail-now", "failed", "ran-out"


def _server_whose_row_fails(
    session_url: str, landscape_url: str, data_dir: str, *rest: Any, lease_runs_out: Literal["with the row", "after the ending"]
) -> None:
    """The ordinary server; once told to, one row fails, and the lease runs out during it or right after the audit record says failed."""
    process_row, complete, folder = RowProcessor.process_row, RunLifecycleRepository._complete_run_in, Path(data_dir)

    def run_out() -> None:
        sessions = create_session_engine(session_url)
        _run_out(sessions)
        sessions.dispose()
        (folder / _RAN_OUT).touch()

    def fails_once(self: RowProcessor, *args: Any, **kwargs: Any) -> Any:
        if (folder / _FAIL_NOW).exists() and not (folder / _FAILED).exists():
            (folder / _FAILED).touch()
            if lease_runs_out == "with the row":
                run_out()
            raise RuntimeError("the row failed")
        return process_row(self, *args, **kwargs)

    def ends_and_loses_the_lease(self: RunLifecycleRepository, *args: Any, **kwargs: Any) -> Any:
        ended = complete(self, *args, **kwargs)
        if lease_runs_out == "after the ending" and (folder / _FAILED).exists() and not (folder / _RAN_OUT).exists():
            run_out()
        return ended

    patch.object(RowProcessor, "process_row", fails_once).start()
    patch.object(RunLifecycleRepository, "_complete_run_in", ends_and_loses_the_lease).start()
    settlement._successor_process(session_url, landscape_url, data_dir, *rest)


def _run_out(sessions: Engine) -> None:
    """End the one open lease of a run in the store's own time; nothing releases it."""
    with sessions.begin() as conn:
        expired = conn.execute(
            text(
                "UPDATE session_operation_fences SET lease_expires_at = now() - interval '1 second' "
                "WHERE operation_kind = 'execute' AND released_at IS NULL"
            )
        ).rowcount
    assert expired == 1


@pytest.mark.parametrize("lease_runs_out", ["between two rows", "with the row", "after the ending"])
def test_a_run_whose_lease_ran_out_is_settled_while_its_server_lives(
    harness: settlement._Harness, lease_runs_out: Literal["between two rows", "with the row", "after the ending"]
) -> None:
    """An engine whose caller lost the run records no ending and gives its seat back, also when a row failed at that moment.

    The input was still being read, so the next pass ends such a run as interrupted.
    """
    assert make_url(harness.databases.session_runtime_url).get_backend_name() == "postgresql"
    session_id, run_id = settlement._start_prepared(harness)
    if lease_runs_out == "between two rows":
        target: Any = settlement._successor_process
    else:
        target = partial(_server_whose_row_fails, lease_runs_out=lease_runs_out)
    server, pipe = harness.spawn(target, other_settings={"orphan_run_check_interval_seconds": _PASS_SECONDS})
    harness.receive(pipe, "serving")
    harness.wait(lambda: harness.landscape_view(run_id)["rows"] > 20)

    if lease_runs_out == "between two rows":
        _run_out(harness.sessions)
    else:
        (harness.data_dir / _FAIL_NOW).touch()
        harness.wait((harness.data_dir / _RAN_OUT).exists)

    # Longer than a dead leader's seat (80 s) and many passes; without the repair the run stays running for as long as the server lives.
    try:
        row = harness.wait(lambda: found if (found := harness.run(run_id)).saga_state == "terminal" else None)
    except AssertionError:
        left = harness.run(run_id)
        pytest.fail(f"no pass settled the run: session {left.status} {left.saga_state}, audit {harness.landscape_view(run_id)}")
    assert (row.status, harness.landscape_view(run_id)["status"]) == (
        ("failed", "failed") if lease_runs_out == "after the ending" else ("cancelled", "interrupted")
    )
    assert server.is_alive()
    status, body = settlement._request(harness, pipe, "get", run_id)
    assert status == 200, body
    assert body["status"] == row.status
    assert body["error"] if lease_runs_out == "after the ending" else body["error"].startswith(MID_READ.message)
    status, _ = settlement._request(harness, pipe, "execute", session_id)
    assert status == 202
