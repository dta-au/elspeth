"""A web run whose audit database is locked before the run exists there waits for it, and a cancel or a server stop ends that wait."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from elspeth.core.landscape import database
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import service as service_module
from tests.integration.pipeline.test_run_waits_for_held_locks import _Holder, _shorten_requests
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _recover_until_settled, _run_with_a_held_write


@asynccontextmanager
async def _run_that_waits_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[_HeldRun, _Holder]]:
    """Another process takes the audit database's write lock just before the run stores its first payload reservation."""
    holder = _Holder(tmp_path / "runs" / "audit.db")
    _shorten_requests(monkeypatch, holder)
    # In place of the shipped 80 s, so that a hold of some seconds outlasts it.
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 0.6)
    stage: Callable[..., Any] = service_module._stage_web_payloads
    reached = threading.Event()

    def locked_first(*args: Any, **kwargs: Any) -> Any:
        if not reached.is_set():
            holder.take(None)
            reached.set()
        return stage(*args, **kwargs)

    monkeypatch.setattr(service_module, "_stage_web_payloads", locked_first)
    try:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="nothing") as run:
            await run.until(reached.is_set)
            # Longer than every limit of a caller that is not a run.
            await asyncio.sleep(2)
            assert not run.thread_has_left_the_run()
            assert (run.stored_status(), run.audit_status()) == ("running", None)
            yield run, holder
    finally:
        holder.end()


@pytest.mark.integration
@_bounded
async def test_a_run_starts_when_the_lock_is_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_that_waits_to_start(tmp_path, monkeypatch) as (run, holder):
        holder.release.set()
        await run.until(run.thread_has_left_the_run)
        assert (run.stored_status(), run.audit_status()) == ("completed", "completed")


@pytest.mark.integration
@_bounded
async def test_a_cancel_ends_the_wait_and_the_next_recovery_pass_records_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_that_waits_to_start(tmp_path, monkeypatch) as (run, holder):
        cancel = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancel.status_code in (200, 202), cancel.text
        await asyncio.wait_for(run.until(run.thread_has_left_the_run), 5)
        assert not holder.release.is_set()
        assert run.audit_status() is None
        holder.end()
        await _recover_until_settled(run)
        assert run.stored_status() == "cancelled"
        assert run.stored_terminal_events() == ["cancelled"]
        assert not run.output_file.exists()
        # The session is free for its next run.
        again = await run.client.post(f"/api/sessions/{run.session_id}/execute", headers=run.headers)
        assert again.status_code == 202, again.text


@pytest.mark.integration
@_bounded
async def test_a_server_stop_ends_the_wait_and_leaves_the_run_for_the_next_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_that_waits_to_start(tmp_path, monkeypatch) as (run, holder):
        await asyncio.wait_for(run.app_lifetime.aclose(), 20)
        assert not holder.release.is_set()
        assert run.thread_has_left_the_run()
        assert (run.stored_status(), run.audit_status()) == ("running", None)


@pytest.mark.integration
@_bounded
async def test_a_start_that_was_stopped_without_a_cancel_is_started_again_by_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the stopped start had reserved belongs to the same permit, so the next start goes on with it."""
    async with _run_that_waits_to_start(tmp_path, monkeypatch) as (run, holder):
        run.app.state.execution_service._shutdown_events[run.run_id].set()
        await asyncio.wait_for(run.until(run.thread_has_left_the_run), 5)
        assert (run.stored_status(), run.audit_status()) == ("running", None)
        holder.end()
        await _recover_until_settled(run)
        assert (run.stored_status(), run.audit_status()) == ("completed", "completed")


@pytest.mark.integration
@_bounded
async def test_a_start_that_lost_its_session_does_not_go_on_waiting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The session may have another owner by then, so nothing is started when the lock is released."""
    guard = SessionOperationLease.guard_external_effect
    lost = threading.Event()

    def check(lease: SessionOperationLease) -> None:
        if lost.is_set():
            raise SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
        guard(lease)

    monkeypatch.setattr(SessionOperationLease, "guard_external_effect", check)
    async with _run_that_waits_to_start(tmp_path, monkeypatch) as (run, holder):
        lost.set()
        await asyncio.wait_for(run.until(run.thread_has_left_the_run), 10)
        assert not holder.release.is_set()
        assert (run.stored_status(), run.audit_status()) == ("running", None)
        lost.clear()
