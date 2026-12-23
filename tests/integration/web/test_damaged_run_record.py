"""A damaged run record blocks its own session, not the server.

Real app starts and recovery passes on SQLite stores; the PostgreSQL twin is
``tests/testcontainer/web/test_damaged_run_record_postgres.py``. What belongs
to the store as a whole still stops the start.
"""

from __future__ import annotations

import sqlite3
from contextlib import AsyncExitStack, ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.core.landscape import run_coordination_repository
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.sessions.models import sessions_table
from tests.helpers.damaged_run_records import (
    DAMAGED_RUN_DETAIL,
    ENDED_AS,
    DamageKind,
    SeededRun,
    assert_server_stays_up,
    damage_record,
    damage_reports,
    damaged_run_beside_a_healthy_one,
    ensure_owner,
    make_app,
    observed_recovery_passes,
    seed_ended_run,
    session_operation,
    session_status,
    signed_in_client,
    stale_landscape_epoch_still_stops_the_start,
    stored_rows,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def settings(tmp_path: Path) -> WebSettings:
    for name in ("blobs", "outputs", "runs"):
        (tmp_path / name).mkdir()
    (tmp_path / "payloads").mkdir(mode=0o700)
    return WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("found", ["at start-up", "while serving"])
@pytest.mark.parametrize("kind", ["run_row", "run_status", "leadership_event", "session_row"])
async def test_a_damaged_run_blocks_only_its_own_session(
    settings: WebSettings, kind: DamageKind, found: Literal["at start-up", "while serving"]
) -> None:
    await damaged_run_beside_a_healthy_one(settings, kind, found=found)


@pytest.mark.asyncio
async def test_a_store_of_another_epoch_still_stops_the_start(settings: WebSettings) -> None:
    await stale_landscape_epoch_still_stops_the_start(settings)


async def _assert_shown_as_damaged(client: AsyncClient, run: SeededRun) -> None:
    assert (await client.get(f"/api/runs/{run.run_id}")).status_code == 500
    listed = {row["id"]: row for row in (await client.get(f"/api/sessions/{run.session_id}/runs")).json()}
    assert listed[run.run_id]["accounting_corruption"]["violations"] == [DAMAGED_RUN_DETAIL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "kept_out_by"),
    [
        ("run_row", "an operation in the session"),
        ("run_row", "another server's lease"),
        ("run_row", "a store that does not answer"),
        # Discovery passes over a busy session before it reads the run's own row.
        ("session_row", "an operation in the session"),
    ],
)
async def test_a_pass_that_cannot_look_keeps_the_run_damaged(
    settings: WebSettings, monkeypatch: pytest.MonkeyPatch, kind: DamageKind, kept_out_by: str
) -> None:
    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        async with app.router.lifespan_context(app), AsyncExitStack() as stack:
            run = await seed_ended_run(app, await ensure_owner(app), "completed")
            repair = damage_record(settings, run.run_id, kind)
            client = await signed_in_client(app, stack)
            passes.allow()
            await passes.wait_for_more(app, 1)
            passes.hold()
            with ExitStack() as kept_out:
                if kept_out_by == "an operation in the session":
                    kept_out.enter_context(session_operation(app, UUID(run.session_id), SessionOperationKind.COMPOSE))
                else:
                    patch = kept_out.enter_context(monkeypatch.context())
                    if kept_out_by == "another server's lease":
                        service = app.state.session_service
                        discover = service.list_recoverable_run_records
                        taken: list[Any] = []

                        async def discover_then_lose_the_session() -> Any:
                            # The other server takes the session between this pass's discovery and its own acquire.
                            found = await discover()
                            if not taken:
                                assert [str(candidate.id) for candidate in found] == [run.run_id]
                                lease = session_operation(app, UUID(run.session_id), SessionOperationKind.EXECUTE)
                                taken.append(kept_out.enter_context(lease))
                            return found

                        patch.setattr(service, "list_recoverable_run_records", discover_then_lose_the_session)
                    else:
                        patch.setattr(recovery_module, "observe_run", _raise(OperationalError("SELECT 1", {}, Exception("no answer"))))
                passes.allow()
                await passes.wait_for_more(app, 3)
                passes.hold()
                await _assert_shown_as_damaged(client, run)
            passes.allow()
            await passes.wait_for_more(app, 2)
            passes.hold()
            await _assert_shown_as_damaged(client, run)
            assert damage_reports(logs) == [(run.run_id, "AuditIntegrityError")]
            repair()
            passes.allow()
            await passes.wait_for_more(app, 2)
            assert (await client.get(f"/api/runs/{run.run_id}")).json()["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ENDED_AS)
async def test_every_damage_is_found_again_without_a_lease(settings: WebSettings, kind: DamageKind) -> None:
    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        async with app.router.lifespan_context(app):
            run = await seed_ended_run(app, await ensure_owner(app), ENDED_AS[kind])
            repair = damage_record(settings, run.run_id, kind)
            passes.allow()
            await passes.wait_for_more(app, 1)
            passes.hold()
            assert passes.coordinator is not None
            as_found = stored_rows(settings, run.run_id)
            assert await passes.coordinator._still_damaged(run.run_id) is True
            assert stored_rows(settings, run.run_id) == as_found
            repair()
            assert await passes.coordinator._still_damaged(run.run_id) is False
            assert len(damage_reports(logs)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["archived", "deleted"])
async def test_a_damaged_run_leaves_the_list_with_its_session(settings: WebSettings, gone: str) -> None:
    with observed_recovery_passes() as passes:
        app = make_app(settings)
        async with app.router.lifespan_context(app):
            run = await seed_ended_run(app, await ensure_owner(app), "completed")
            damage_record(settings, run.run_id, "run_row")
            passes.allow()
            await passes.wait_for_more(app, 1)
            passes.hold()
            assert app.state.execution_service.get_damaged_run_ids() == {run.run_id}
            session = sessions_table.c.id == run.session_id
            with app.state.session_engine.begin() as connection:
                if gone == "archived":
                    connection.execute(update(sessions_table).where(session).values(archived_at=datetime.now(UTC)))
                else:
                    connection.execute(delete(sessions_table).where(session))
            passes.allow()
            await passes.wait_for_more(app, 2)
            assert app.state.execution_service.get_damaged_run_ids() == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [False, True], ids=["still at work", "finished"])
async def test_a_repaired_run_taken_up_by_another_server_is_no_longer_damaged_here(settings: WebSettings, finished: bool) -> None:
    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        async with app.router.lifespan_context(app), AsyncExitStack() as stack:
            run = await seed_ended_run(app, await ensure_owner(app), "completed")
            repair = damage_record(settings, run.run_id, "run_row")
            client = await signed_in_client(app, stack)
            passes.allow()
            await passes.wait_for_more(app, 1)
            passes.hold()
            await _assert_shown_as_damaged(client, run)
            repair()
            assert passes.coordinator is not None
            with ExitStack() as other_server:
                if finished:
                    # The same visit, made outside this server's own pass.
                    await passes.coordinator._recover_candidate(await app.state.session_service.get_run(UUID(run.run_id)))
                else:
                    other_server.enter_context(session_operation(app, UUID(run.session_id), SessionOperationKind.EXECUTE))
                passes.allow()
                await passes.wait_for_more(app, 2)
                passes.hold()
                answer = await client.get(f"/api/runs/{run.run_id}")
                assert (answer.status_code, answer.json()["status"]) == (200, "completed" if finished else "running")
                assert app.state.execution_service.get_damaged_run_ids() == frozenset()
            assert len(damage_reports(logs)) == 1


async def _seed_before_the_start(settings: WebSettings, *ended_as: Any) -> list[SeededRun]:
    with observed_recovery_passes():
        app = make_app(settings)
        async with app.router.lifespan_context(app):
            owner_id = await ensure_owner(app)
            return [await seed_ended_run(app, owner_id, ended) for ended in ended_as]


@pytest.mark.asyncio
async def test_two_records_that_contradict_each_other_block_only_that_run(settings: WebSettings) -> None:
    """The session store says ``failed``, Landscape says ``completed``: neither is changed, and no leadership is taken."""
    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        async with app.router.lifespan_context(app), AsyncExitStack() as stack:
            owner_id = await ensure_owner(app)
            contradicting = await seed_ended_run(app, owner_id, "completed", session_status="failed")
            healthy = await seed_ended_run(app, owner_id, "completed")
            as_found = stored_rows(settings, contradicting.run_id)
            passes.allow()
            await passes.wait_for_more(app, 3)
            assert session_status(app, healthy.run_id) == "completed"
            assert stored_rows(settings, contradicting.run_id) == as_found
            assert damage_reports(logs) == [(contradicting.run_id, "AuditIntegrityError")]
            client = await signed_in_client(app, stack)
            refused = await client.get(f"/api/runs/{contradicting.run_id}")
            assert (refused.status_code, refused.json()["detail"]) == (500, DAMAGED_RUN_DETAIL)
            await _assert_shown_as_damaged(client, contradicting)


@pytest.mark.asyncio
async def test_a_run_without_its_coordination_seat_blocks_only_itself(settings: WebSettings) -> None:
    """Found when the run is read, before a step that would take the seat."""
    path = make_url(settings.get_landscape_url()).database
    assert path is not None
    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        async with app.router.lifespan_context(app):
            run = await seed_ended_run(app, await ensure_owner(app), "interrupted_mid_read")
            with sqlite3.connect(path) as connection:
                seat = connection.execute("SELECT * FROM run_coordination WHERE run_id = ?", (run.run_id,)).fetchone()
                connection.execute("DELETE FROM run_coordination WHERE run_id = ?", (run.run_id,))
            as_found = stored_rows(settings, run.run_id)
            passes.allow()
            await passes.wait_for_more(app, 2)
            passes.hold()
            assert damage_reports(logs) == [(run.run_id, "AuditIntegrityError")]
            assert stored_rows(settings, run.run_id) == as_found
            with sqlite3.connect(path) as connection:
                connection.execute(f"INSERT INTO run_coordination VALUES ({', '.join('?' * len(seat))})", seat)
            passes.allow()
            await passes.wait_for_more(app, 2)
            assert session_status(app, run.run_id) == "cancelled"


@pytest.mark.asyncio
async def test_a_landscape_file_that_cannot_be_read_still_stops_the_start(settings: WebSettings) -> None:
    """The recorder reports an unreadable store with a subclass of the integrity failure; it is still the store."""
    await _seed_before_the_start(settings, "completed")
    path = make_url(settings.get_landscape_url()).database
    assert path is not None
    app = make_app(settings)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (page_size,) = connection.execute("PRAGMA page_size").fetchone()
        (root,) = connection.execute("SELECT rootpage FROM sqlite_master WHERE type = 'table' AND name = 'runs'").fetchone()
    with Path(path).open("r+b") as file:
        file.seek((root - 1) * page_size)
        file.write(b"\xff" * page_size)
    with capture_logs() as logs, pytest.raises((AuditIntegrityError, SQLAlchemyError)) as stopped:
        async with app.router.lifespan_context(app):
            pytest.fail("the server started on an unreadable store")
    assert damage_reports(logs) == []
    # The page is read by the run's own reader, so the class alone does not tell the store from the run.
    assert isinstance(stopped.value.__cause__, SQLAlchemyError)


def _raise(failure: Exception) -> Any:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise failure

    return fail


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [AuditIntegrityError, ValueError])
@pytest.mark.parametrize("step", ["opening the store", "building its readers", "reading its clock"])
async def test_a_failure_beside_the_runs_own_rows_still_stops_the_start(
    settings: WebSettings, monkeypatch: pytest.MonkeyPatch, step: str, failure_type: type[Exception]
) -> None:
    """The classes that damage to a run raises, met before or beside the run's own rows."""
    await _seed_before_the_start(settings, "interrupted_mid_read")
    app = make_app(settings)
    failure = failure_type(f"failure while {step}")
    real_observe = recovery_module.observe_run

    def observe_failing_store(*args: Any, **kwargs: Any) -> Any:
        # Only recovery's own look at the run meets the failing store, not the rest of the start.
        with pytest.MonkeyPatch.context() as patch:
            if step == "opening the store":
                patch.setattr(recovery_module.LandscapeDB, "from_url", _raise(failure))
            elif step == "building its readers":
                patch.setattr(recovery_module, "RecorderFactory", _raise(failure))
            else:
                patch.setattr(run_coordination_repository, "read_landscape_decision_time", _raise(failure))
            return real_observe(*args, **kwargs)

    monkeypatch.setattr(recovery_module, "observe_run", observe_failing_store)
    with capture_logs() as logs, pytest.raises(failure_type) as stopped:
        async with app.router.lifespan_context(app):
            pytest.fail("the server started")
    assert stopped.value is failure
    assert damage_reports(logs) == []


@pytest.mark.asyncio
async def test_a_programming_error_in_a_run_reader_still_stops_the_start(settings: WebSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed_before_the_start(settings, "completed")
    app = make_app(settings)
    failure = FrameworkBugError("a reader broke its own contract")
    monkeypatch.setattr(recovery_module, "load_run_accounting_from_db", _raise(failure))
    with pytest.raises(FrameworkBugError) as stopped:
        async with app.router.lifespan_context(app):
            pytest.fail("the server started")
    assert stopped.value is failure


@pytest.mark.asyncio
async def test_a_run_damaged_again_after_its_repair_is_reported_again(settings: WebSettings) -> None:
    """The single report lasts as long as the damage: a record that reads again starts afresh."""

    async def settle_nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        async with app.router.lifespan_context(app):
            run = await seed_ended_run(app, await ensure_owner(app), "interrupted_mid_read")
            repair = damage_record(settings, run.run_id, "run_status")
            passes.allow()
            await passes.wait_for_more(app, 2)
            passes.hold()
            assert damage_reports(logs) == [(run.run_id, "ValueError")]
            # With its settlement held back, the repaired run stays a candidate until it is damaged again.
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(recovery_module.RunRecoveryCoordinator, "_settle_recovery", settle_nothing)
                repair()
                passes.allow()
                await passes.wait_for_more(app, 2)
                passes.hold()
                damage_record(settings, run.run_id, "run_status")
                passes.allow()
                await passes.wait_for_more(app, 2)
                passes.hold()
            assert_server_stays_up(app)
            assert damage_reports(logs) == [(run.run_id, "ValueError")] * 2
