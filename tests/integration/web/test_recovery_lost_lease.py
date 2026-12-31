"""A recovery pass that loses its session lease of one run puts that run off, and goes on with the others."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.protocol import RunRecord
from tests.helpers.recovered_run_app import admit_runs, ended, lose_workers
from tests.helpers.recovery_passes import RecoveryPasses, serving, still_waits, wait_log


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["at-the-start", "in-the-sweep"])
async def test_a_lease_lost_on_one_run_stops_neither_the_server_nor_the_other_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    workers_are_back = lose_workers(monkeypatch)
    async with serving(tmp_path) as first:
        slow, healthy = await admit_runs(first, tmp_path, 2)

    recover_run: Callable[..., Awaitable[bool]] = ExecutionServiceImpl.recover_run
    outlasts_the_lease = when == "at-the-start"

    async def recover(self: ExecutionServiceImpl, run: RunRecord, lease: SessionOperationLease, *args: Any, **kwargs: Any) -> bool:
        if run.id == slow.id and outlasts_the_lease:
            # What the next proof of the lease says once a step took longer than the lease.
            raise SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
        return await recover_run(self, run, lease, *args, **kwargs)

    monkeypatch.setattr(ExecutionServiceImpl, "recover_run", recover)
    passes = RecoveryPasses(monkeypatch)
    if when == "at-the-start":
        workers_are_back()
    with capture_logs() as logs:
        async with serving(tmp_path) as second:
            if when == "in-the-sweep":
                # The start handed both runs to workers that are lost; the sweep finds them again.
                outlasts_the_lease = True
                workers_are_back()
            assert (await ended(second, healthy)).status == "completed"
            await passes.more_than_a_sweep_forgives(second)
            await still_waits(second, slow)
            assert wait_log(logs, slow) == [("run_recovery_deferred", "session_lease_lost")]

            outlasts_the_lease = False
            assert (await ended(second, slow)).status == "completed"
            await passes.more_than_a_sweep_forgives(second)
    assert wait_log(logs, slow) == [
        ("run_recovery_deferred", "session_lease_lost"),
        ("run_recovery_no_longer_deferred", "session_lease_lost"),
    ]
