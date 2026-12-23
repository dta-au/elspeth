"""A continued run that meets a server stop, or its user's cancel, while it claims its finished rows for the output.

Through the real routes, execution service, engine, both stores and the
recovery of the next servers. The first server leaves the run with three
finished rows. The second one continues it and is held at its second claim.
Only the number of rows that counts as many, the rows' own step and the moment
of that claim are test-made.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import run_workers_table, token_work_items_table
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.web.execution import recovery
from tests.integration.web import test_execute_terminal_write_held as held_runs
from tests.integration.web.test_a_stopping_server_leaves_its_runs import (
    _STOPPED_IN_ORDER,
    _in_order,
    _next_server,
    _output_ids,
    _stored,
    deployment,
)
from tests.integration.web.test_a_stopping_server_leaves_many_finished_rows import (
    _LEFT_AS_IT_IS,
    _ended,
    _seat_is_free,
    _started,
    _StepThatLetsThrough,
    _stop_at_the_waiting_row,
    ten_rows,
)
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun

__all__ = ["deployment", "ten_rows"]

_FINISHED = 3


class _SecondClaim:
    """Holds the claim of the second finished row until it is let go, or until the run is told to stop."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reached = threading.Event()
        self.go_on = threading.Event()
        self.claims = 0
        real_claim = TokenSchedulerRepository.claim_pending_sink

        def claim(scheduler: TokenSchedulerRepository, **kwargs: Any) -> Any:
            self.claims += 1
            if self.claims == 2:
                self.reached.set()
                assert self.go_on.wait(60)
            return real_claim(scheduler, **kwargs)

        monkeypatch.setattr(TokenSchedulerRepository, "claim_pending_sink", claim)


@pytest.fixture(autouse=True)
def _time_for_several_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held_runs, "_BOUND_SECONDS", 60.0)
    monkeypatch.setattr(held_runs, "_SCENARIO_BOUND_SECONDS", 240.0)


def _claimed_rows(run: _HeldRun) -> int:
    with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db, db.engine.connect() as conn:
        return int(
            conn.execute(
                select(func.count())
                .select_from(token_work_items_table)
                .where(token_work_items_table.c.status == "leased", token_work_items_table.c.pending_sink_name.is_not(None))
            ).scalar_one()
        )


def _let_the_claims_of_ended_servers_lapse(run: _HeldRun) -> int:
    """The next server gets a claimed row when that claim ends, 300 s at most; returns how many were claimed."""
    with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db, db.write_connection() as conn:
        ended = select(run_workers_table.c.worker_id).where(run_workers_table.c.status == "departed")
        return conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.status == "leased", token_work_items_table.c.lease_owner.in_(ended))
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        ).rowcount


@pytest.mark.integration
@pytest.mark.parametrize("counts_as_few", [0, 300], ids=["many rows wait", "few rows wait"])
@_bounded
async def test_a_stop_while_a_continued_run_claims_its_rows_leaves_it_to_the_next_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str], counts_as_few: int
) -> None:
    """With many rows the run is left as it is, with few it is ended in order; the third server completes it either way."""
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", 0)
    step = _StepThatLetsThrough(monkeypatch, _FINISHED)
    async with _started(tmp_path, monkeypatch, deployment) as run:
        await _stop_at_the_waiting_row(run, step)
        assert _in_order(run) == _LEFT_AS_IT_IS

        monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", counts_as_few)
        claim = _SecondClaim(monkeypatch)
        async with _next_server(run.settings, deployment) as app:
            await run.until(claim.reached.is_set)
            assert _claimed_rows(run) == 1
            service = app.state.execution_service

            def go_on_once_the_stop_is_declared() -> None:
                while not service._shutdown_join_declared:
                    threading.Event().wait(0.01)
                claim.go_on.set()

            letting_go = threading.Thread(target=go_on_once_the_stop_is_declared, daemon=True)
            letting_go.start()

        left = counts_as_few == 0
        assert _in_order(run) == (_LEFT_AS_IT_IS if left else _STOPPED_IN_ORDER)
        assert _seat_is_free(run)
        assert (_output_ids(run.output_file) if run.output_file.exists() else []) == ([] if left else ["1", "2", "3"])
        assert _let_the_claims_of_ended_servers_lapse(run) == (_FINISHED if left else 0)

        step.let_through(len(ten_rows))
        async with _next_server(run.settings, deployment) as app:
            assert await _ended(run, app) == ("completed", ["completed"])
            assert run.audit_status() == "completed"
            assert sorted(_output_ids(run.output_file), key=int) == ten_rows


@pytest.mark.integration
@_bounded
async def test_a_users_cancel_while_a_continued_run_claims_its_rows_ends_it_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str]
) -> None:
    """The finished rows are in the output once, no other row is begun, and a further server finds nothing to do."""
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", 0)
    step = _StepThatLetsThrough(monkeypatch, _FINISHED)
    async with _started(tmp_path, monkeypatch, deployment) as run:
        await _stop_at_the_waiting_row(run, step)
        assert _in_order(run) == _LEFT_AS_IT_IS

        step.let_through(len(ten_rows))
        claim = _SecondClaim(monkeypatch)
        async with _next_server(run.settings, deployment) as app:
            await run.until(claim.reached.is_set)
            assert _claimed_rows(run) == 1
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                login = await client.post("/api/auth/login", json={"username": "testuser", "password": "testpass123"})
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
                cancelled = await client.post(f"/api/runs/{run.run_id}/cancel", headers=headers)
            assert cancelled.status_code == 200, cancelled.text
            claim.go_on.set()
            assert await _ended(run, app) == ("cancelled", ["cancelled"])

        assert run.audit_status() == "interrupted"
        assert _output_ids(run.output_file) == ["1", "2", "3"]
        assert step.rows == len(ten_rows)

        async with _next_server(run.settings, deployment) as app:
            assert _stored(app.state.session_engine, run.run_id) == ("cancelled", ["cancelled"])
            assert _output_ids(run.output_file) == ["1", "2", "3"]
