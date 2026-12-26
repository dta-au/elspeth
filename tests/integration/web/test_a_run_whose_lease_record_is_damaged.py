"""A run whose session's lease record is damaged while it works ends alone: the server and its other sessions go on.

Through the real routes, execution service, engine and session store. Only the
hold and the damaged value are test-made.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import structlog

from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_execute_terminal_write_held import _bounded, _run_with_a_held_write
from tests.unit.web.coordination.test_ended_run_leases import DAMAGED_RECORDS, damage_the_record


@pytest.mark.integration
@pytest.mark.parametrize("damage", ["a text that is no time", "a token that is no UTF-8"])
@_bounded
async def test_a_renewal_that_meets_the_damage_ends_that_run_and_not_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """The run is left as it is stored and said to wait for the repair; the recovery pass does not touch it."""
    # The run's lease lasts 30 s and is renewed every 10 s.
    monkeypatch.setattr(held, "_BOUND_SECONDS", 40.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 90.0)
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
            registry = run.app.state.execution_service.execution_lease_release_registry
            (obligation,) = [entry for entry in registry._pending.values() if str(entry.session_id) == run.session_id]
            damage_the_record(run.session_engine, run.session_id, damage)
            await run.until(lambda: obligation.lease.renewal_error is not None)
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: obligation.retired or run.app.state.instance_draining.is_set())

            recorded = [type(failure).__name__ for failure in registry._failures]
            assert (recorded, run.app.state.instance_draining.is_set()) == ([], False)
            another = await run.client.post("/api/sessions", headers=run.headers, json={"title": "another session"})
            assert another.status_code == 201, another.text
            await run.recover()
            assert (run.stored_status(), run.stored_terminal_events()) == ("running", [])
            assert dict(run.app.state.execution_service._damaged_runs) == {run.run_id: DAMAGED_RECORDS[damage][1]}
            assert not run.app.state.instance_draining.is_set()
    damaged = [entry["session_id"] for entry in logs if entry["event"] == "session_operation.lease_record_damaged"]
    assert damaged == [run.session_id]
