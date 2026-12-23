"""An early recovery pass continues a run at most once between two periodic passes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import select

from elspeth.contracts.enums import RunStatus
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import recovery
from elspeth.web.execution.recovery import HANDOVERS_AT_ONE_EPOCH_LIMIT, RecoveryObservation, RunRecoveryCoordinator
from elspeth.web.execution.service import close_execute_lease_before_transfer
from elspeth.web.sessions.models import sessions_table
from elspeth.web.sessions.protocol import RunRecord
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.unit.web.execution.test_recovery_not_decidable_now import _running_run_without_baseline, _sessions
from tests.unit.web.execution.test_session_operation_lease import _execution_service

execution_fixture = execution_custody.execution_fixture


@dataclass
class _World:
    """One running run whose worker takes it over and always fails at once, before it reaches the engine."""

    coordinator: RunRecoveryCoordinator
    sessions: SessionServiceImpl
    run: RunRecord
    hand_over: AsyncMock
    settle: AsyncMock
    epoch: int = 1
    another_process_leads: bool = False

    async def handed_over_by(self, *, early: bool) -> bool:
        before = self.hand_over.await_count
        await self.coordinator.recover(early=early)
        return self.hand_over.await_count > before


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: ExecutionTestCustody) -> AsyncIterator[_World]:
    engine, sessions = _sessions(tmp_path)
    run = await _running_run_without_baseline(engine, sessions)
    execution, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)

    async def fails_at_once(_run: RunRecord, lease: SessionOperationLease, **_options: object) -> bool:
        await close_execute_lease_before_transfer(lease, primary=None)
        return True

    hand_over = AsyncMock(spec=execution.recover_run, side_effect=fails_at_once)
    monkeypatch.setattr(execution, "recover_run", hand_over)
    coordinator = RunRecoveryCoordinator(
        sessions, execution, BlobServiceImpl(engine, tmp_path), landscape_url=f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=True
    )
    settle = AsyncMock(spec=RunRecoveryCoordinator._settle_recovery)
    monkeypatch.setattr(coordinator, "_settle_recovery", settle)
    world = _World(coordinator, sessions, run, hand_over, settle)
    monkeypatch.setattr(
        recovery,
        "observe_run",
        Mock(
            spec=recovery.observe_run,
            side_effect=lambda *_args, **_options: RecoveryObservation(
                RunStatus.RUNNING, world.another_process_leads, None, sources_complete=True, leader_epoch=world.epoch
            ),
        ),
    )
    try:
        yield world
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_after_the_pass_at_start_up_an_early_pass_leaves_the_run_to_the_next_periodic_one(world: _World) -> None:
    """Also when the failed continuation had taken the engine seat, so that the epoch moved."""
    assert await world.handed_over_by(early=False)
    world.epoch += 1
    assert not await world.handed_over_by(early=True)
    assert await world.handed_over_by(early=False)
    assert not await world.handed_over_by(early=True)


@pytest.mark.asyncio
async def test_an_early_pass_continues_a_run_that_this_process_has_not_handed_over_yet(world: _World) -> None:
    assert await world.handed_over_by(early=True)
    world.epoch += 1
    assert not await world.handed_over_by(early=True)
    assert await world.handed_over_by(early=False)


@pytest.mark.asyncio
async def test_a_run_that_went_on_past_a_periodic_pass_is_continued_early_again(world: _World) -> None:
    assert await world.handed_over_by(early=False)
    world.another_process_leads = True
    assert not await world.handed_over_by(early=False)
    world.another_process_leads = False
    assert await world.handed_over_by(early=True)


@pytest.mark.asyncio
async def test_an_early_pass_ends_a_run_whose_continuations_are_used_up(world: _World) -> None:
    for _ in range(HANDOVERS_AT_ONE_EPOCH_LIMIT):
        assert await world.handed_over_by(early=False)
    world.settle.assert_not_awaited()
    assert not await world.handed_over_by(early=True)
    world.settle.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_early_pass_carries_out_a_cancel_of_a_run_it_would_not_continue(world: _World) -> None:
    assert await world.handed_over_by(early=False)
    with world.sessions._engine.connect() as connection:
        owner = connection.execute(select(sessions_table).where(sessions_table.c.id == str(world.run.session_id))).one()
    await world.sessions.request_run_cancellation(
        world.run.id, session_id=world.run.session_id, user_id=owner.user_id, auth_provider_type=owner.auth_provider_type
    )
    assert await world.handed_over_by(early=True)
