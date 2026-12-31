"""Bringing a run's token usage up to date must not depend on the size of the run.

Every LLM call is settled when it returns. At the end of a run, at the start of
a resume and in a recovery pass the complete call list is compared with the
ledger. That comparison once ran five statements for each settled call in one
transaction, which also kept the lease from being renewed.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from copy import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
import structlog
from sqlalchemy import Engine, event, func, insert, select, update
from sqlalchemy.exc import OperationalError

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination import quota_authority
from elspeth.web.coordination import repository as repository_module
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import ExecutionLeaseReleaseRegistry, SessionOperationLease
from elspeth.web.coordination.quota_authority import TokenUsageEntry
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.execution.recovery import RecoveryObservation, RunRecoveryCoordinator
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.process_recovery import ProcessRecovery
from elspeth.web.sessions import service as sessions_module
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import quota_provider_attempts_table, session_operation_fences_table, token_usage_ledger_table
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.fixtures.landscape import make_landscape_db

LEASE_SECONDS = 30
STARTED = datetime(2026, 12, 1, 12, tzinfo=UTC)


@dataclass
class _PipelineThreadBridge:
    """The members of the execution service that the usage check of a pipeline thread uses."""

    _session_service: SessionServiceImpl
    loop: asyncio.AbstractEventLoop
    execution_lease_release_registry: ExecutionLeaseReleaseRegistry

    def _call_async(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    _charge_usage_page = ExecutionServiceImpl._charge_usage_page
    _send_usage_page = ExecutionServiceImpl._send_usage_page


@dataclass
class _Run:
    engine: Engine
    sessions: SessionServiceImpl
    lease: SessionOperationLease
    run_id: UUID
    blob_root: Path
    stopping: threading.Event = field(default_factory=threading.Event)

    def _registry(self) -> Mock:
        """The registry of a server whose stop signal is ``stopping``."""
        return Mock(spec=ExecutionLeaseReleaseRegistry, recovery=Mock(spec=ProcessRecovery, instance_draining=self.stopping))

    def _entry(self, call_id: str, number: int) -> TokenUsageEntry:
        return TokenUsageEntry(
            model="test/model",
            prompt_tokens=number,
            completion_tokens=1,
            cached_prompt_tokens=None,
            reasoning_tokens=None,
            recorded_at=STARTED + timedelta(seconds=number),
            call_id=call_id,
        )

    def calls(self, count: int, *, settled: bool, first: int = 0) -> tuple[TokenUsageEntry, ...]:
        """Admit ``count`` calls as the pipeline does and, when asked, settle each as its return does."""
        entries = []
        for number in range(first, first + count):
            attempt = self.sessions.begin_run_provider_attempt_sync(session_operation_context=self.lease.context, run_id=self.run_id)
            entry = self._entry(attempt.attempt_id, number)
            if settled:
                self.sessions.settle_run_provider_attempt_sync(
                    session_operation_context=self.lease.context, attempt_id=attempt.attempt_id, entry=entry
                )
            entries.append(entry)
        return tuple(entries)

    async def bring_up_to_date(self, driver: str, entries: tuple[TokenUsageEntry, ...]) -> None:
        if driver == "pipeline thread":
            bridge = _PipelineThreadBridge(self.sessions, asyncio.get_running_loop(), self._registry())
            with patch("elspeth.web.execution.service._run_token_usage_entries", return_value=entries):
                await run_sync_in_worker(
                    ExecutionServiceImpl._record_run_token_usage,
                    bridge,
                    self.run_id,
                    self.lease,
                    landscape_db=make_landscape_db(),
                    landscape_run_id=str(self.run_id),
                )
            return
        coordinator = RunRecoveryCoordinator(
            self.sessions,
            Mock(spec=ExecutionServiceImpl, execution_lease_release_registry=self._registry()),
            BlobServiceImpl(self.engine, self.blob_root),
            landscape_url="sqlite://",
            create_tables=False,
        )
        observation = RecoveryObservation(RunStatus.COMPLETED, False, None, token_usage_entries=entries)
        await coordinator._reconcile_token_usage(await self.sessions.get_run(self.run_id), observation, self.lease)

    def charged(self) -> list[int | None]:
        with self.engine.connect() as connection:
            return sorted(connection.execute(select(token_usage_ledger_table.c.prompt_tokens)).scalars())

    def pending(self) -> int:
        with self.engine.connect() as connection:
            return connection.execute(
                select(func.count()).select_from(quota_provider_attempts_table).where(quota_provider_attempts_table.c.settled_at.is_(None))
            ).scalar_one()


def _start_server(tmp_path: Path) -> tuple[Engine, SessionServiceImpl]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.run_usage_close_pages"),
        session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
        session_operation_lease_seconds=LEASE_SECONDS,
    )
    return engine, sessions


async def _acquire(sessions: SessionServiceImpl, session_id: UUID, kind: SessionOperationKind) -> SessionOperationLease:
    return await SessionOperationLease.acquire(
        sessions.session_operation_authority,
        session_id=session_id,
        operation_kind=kind,
        owner_instance_id=sessions.session_operation_owner_instance_id,
        lease_seconds=LEASE_SECONDS,
    )


async def _start_run(sessions: SessionServiceImpl) -> tuple[SessionOperationLease, UUID]:
    """A run in a session of its own, under a live EXECUTE lease."""
    session = await sessions.create_session(user_id="alice", title="run close", auth_provider_type="local")
    async with await _acquire(sessions, session.id, SessionOperationKind.COMPOSE) as compose:
        state = await sessions.save_composition_state(
            session.id, CompositionStateData(is_valid=True), provenance="session_seed", session_operation_context=compose.context
        )
    lease = await _acquire(sessions, session.id, SessionOperationKind.EXECUTE)
    run = await sessions.create_run(session.id, state.id, session_operation_context=lease.context)
    return lease, run.id


@asynccontextmanager
async def _open_run(tmp_path: Path) -> AsyncIterator[_Run]:
    engine, sessions = _start_server(tmp_path)
    with engine.begin() as connection:
        ensure_test_identity(connection, identity_id="alice")
        grant_test_pipeline_user(connection, identity_id="alice")
    lease, run_id = await _start_run(sessions)
    try:
        yield _Run(engine, sessions, lease, run_id, tmp_path / "blobs")
    finally:
        with suppress(SessionOperationFenceLost):  # Some tests take the lease away on purpose.
            await lease.close()
        engine.dispose()


@asynccontextmanager
async def _next_server(tmp_path: Path, stopped: _Run) -> AsyncIterator[_Run]:
    """A new process on the same database, after the lease of the stopped server has run out."""
    with stopped.engine.begin() as connection:
        connection.execute(update(session_operation_fences_table).values(lease_expires_at=STARTED))
    engine, sessions = _start_server(tmp_path)
    session_id = (await sessions.get_run(stopped.run_id)).session_id
    lease = await _acquire(sessions, session_id, SessionOperationKind.EXECUTE)
    try:
        yield _Run(engine, sessions, lease, stopped.run_id, stopped.blob_root)
    finally:
        with suppress(SessionOperationFenceLost):  # The second server's lease goes to the third.
            await lease.close()
        engine.dispose()


@pytest.fixture(params=["pipeline thread", "recovery"])
def driver(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _count_statements(engine: Engine) -> Callable[[], int]:
    seen: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)

    def stop() -> int:
        event.remove(engine, "before_cursor_execute", record)
        return len(seen)

    return stop


@pytest.mark.asyncio
async def test_settled_calls_cost_no_statement_of_their_own(tmp_path: Path, driver: str) -> None:
    counts = {}
    for size in (5, 50):
        (tmp_path / str(size)).mkdir()
        async with _open_run(tmp_path / str(size)) as run:
            entries = await run_sync_in_worker(run.calls, size, settled=True)
            stop = _count_statements(run.engine)
            await run.bring_up_to_date(driver, entries)
            counts[size] = stop()
            assert run.charged() == list(range(size))
    assert counts[50] == counts[5], counts


def _advance_clock_per_settlement(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Let the sessions database clock move by ``seconds`` with each call that is settled."""
    elapsed = timedelta()
    real_clock = repository_module.sessions_database_now
    real_settle = quota_authority.settle_provider_attempt_on_connection

    def clock(connection):
        return real_clock(connection) + elapsed

    def settle(*args, **kwargs) -> None:
        nonlocal elapsed
        real_settle(*args, **kwargs)
        elapsed += timedelta(seconds=seconds)

    monkeypatch.setattr(repository_module, "sessions_database_now", clock)
    monkeypatch.setattr(sessions_module, "database_now", clock)
    monkeypatch.setattr(quota_authority, "settle_provider_attempt_on_connection", settle)


@pytest.mark.asyncio
async def test_the_lease_outlives_a_check_that_takes_longer_than_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str
) -> None:
    """250 calls at 0.2 s each take 50 s under a 30 s lease; the background renewal has no turn in this test."""
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 250, settled=False)
        _advance_clock_per_settlement(monkeypatch, 0.2)
        await run.bring_up_to_date(driver, entries)
        await run_sync_in_worker(run.lease.guard_external_effect)
        assert run.charged() == list(range(250))
        assert run.pending() == 0


@pytest.mark.asyncio
async def test_a_lease_that_is_really_lost_stops_the_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 250, settled=False)
        real_record = sessions_module.record_token_usage_on_connection

        def record_then_lose(connection, **kwargs):
            recorded = real_record(connection, **kwargs)
            connection.execute(
                update(session_operation_fences_table).values(operation_epoch=session_operation_fences_table.c.operation_epoch + 1)
            )
            return recorded

        monkeypatch.setattr(sessions_module, "record_token_usage_on_connection", record_then_lose)
        with pytest.raises(SessionOperationFenceLost) as lost:
            await run.bring_up_to_date(driver, entries)
        assert lost.value.reason is FenceLossReason.STALE_EPOCH
        assert len(run.charged()) == 100


def _stop_after_one_page(run: _Run, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    real_record = run.sessions.record_token_usage
    pages: list[int] = []

    async def record_one_page(**kwargs):
        if pages:
            raise RuntimeError("the server is gone")
        pages.append(len(kwargs["entries"]))
        return await real_record(**kwargs)

    monkeypatch.setattr(run.sessions, "record_token_usage", record_one_page)
    return pages


@pytest.mark.asyncio
async def test_servers_that_stop_between_two_pages_leave_a_state_the_next_one_goes_on_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str
) -> None:
    """Three servers: two are gone after one page each, the third finishes and finds nothing to do when it looks again."""
    async with _open_run(tmp_path) as first:
        settled = await run_sync_in_worker(first.calls, 20, settled=True)
        entries = settled + await run_sync_in_worker(first.calls, 230, settled=False, first=20)
        pages = _stop_after_one_page(first, monkeypatch)
        with pytest.raises(RuntimeError, match="the server is gone"):
            await first.bring_up_to_date(driver, entries)
        assert pages == [100]
        assert (len(first.charged()), first.pending()) == (120, 130)
        async with _next_server(tmp_path, first) as second:
            pages = _stop_after_one_page(second, monkeypatch)
            with pytest.raises(RuntimeError, match="the server is gone"):
                await second.bring_up_to_date(driver, entries)
            assert pages == [100]
            assert (len(second.charged()), second.pending()) == (220, 30)
            async with _next_server(tmp_path, second) as third:
                for _ in range(2):
                    await third.bring_up_to_date(driver, entries)
                    assert third.charged() == list(range(250))
                    assert third.pending() == 0


@pytest.mark.asyncio
async def test_a_page_repeated_after_it_was_charged_changes_nothing(tmp_path: Path) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 3, settled=False)
        for _ in range(2):
            await run.sessions.record_token_usage(
                session_operation_context=run.lease.context, source="run", run_id=run.run_id, entries=entries
            )
            assert run.charged() == [0, 1, 2]


@pytest.mark.asyncio
async def test_a_run_is_not_charged_in_one_page_without_a_bound(tmp_path: Path) -> None:
    async with _open_run(tmp_path) as run:
        entries = tuple(run._entry(f"call-{number}", number) for number in range(101))
        with pytest.raises(ValueError, match="at most 100 calls at a time"):
            await run.sessions.record_token_usage(
                session_operation_context=run.lease.context, source="run", run_id=run.run_id, entries=entries
            )
        assert run.charged() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "value"), [("prompt_tokens", 77), ("model", "other/model"), ("recorded_at", STARTED - timedelta(days=1))]
)
async def test_a_settled_call_with_other_evidence_is_refused(tmp_path: Path, driver: str, column: str, value: object) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 3, settled=True)
        with run.engine.begin() as connection:
            connection.execute(
                update(token_usage_ledger_table).where(token_usage_ledger_table.c.prompt_tokens == 1).values({column: value})
            )
        with pytest.raises(AuditIntegrityError, match=r"contradicts (previously )?recorded"):
            await run.bring_up_to_date(driver, entries)


@pytest.mark.asyncio
@pytest.mark.parametrize(("kept", "message"), [(2, "more rows than the run has LLM calls"), (3, "omits previously recorded calls")])
async def test_a_recorded_call_that_the_run_does_not_have_is_refused(tmp_path: Path, driver: str, kept: int, message: str) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 3, settled=True)
        listed = entries[:2] if kept == 2 else (*entries[:2], run._entry("a-call-never-recorded", 9))
        with pytest.raises(AuditIntegrityError, match=message):
            await run.bring_up_to_date(driver, listed)
        assert run.charged() == [0, 1, 2]


@pytest.mark.asyncio
async def test_the_calls_of_another_run_in_the_session_are_not_read(tmp_path: Path, driver: str) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 5, settled=True)
        with run.engine.begin() as connection:
            row = connection.execute(select(token_usage_ledger_table).limit(1)).mappings().one()
            connection.execute(
                insert(token_usage_ledger_table).values({**row, "entry_id": "an-earlier-run", "run_id": "earlier", "prompt_tokens": 1000})
            )
        await run.bring_up_to_date(driver, entries)
        assert run.charged() == [0, 1, 2, 3, 4, 1000]


@pytest.mark.asyncio
async def test_a_call_that_is_listed_twice_is_refused(tmp_path: Path, driver: str) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 3, settled=False)
        with pytest.raises(AuditIntegrityError, match="repeats a call_id"):
            await run.bring_up_to_date(driver, (*entries, entries[0]))
        assert run.charged() == []


@pytest.mark.asyncio
async def test_a_charged_call_whose_attempt_is_still_pending_is_refused(tmp_path: Path, driver: str) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 3, settled=True)
        with run.engine.begin() as connection:
            connection.execute(
                update(quota_provider_attempts_table)
                .where(quota_provider_attempts_table.c.attempt_id == entries[1].call_id)
                .values(settled_at=None, ledger_entry_id=None)
            )
        with pytest.raises(AuditIntegrityError, match="settlement contradicts"):
            await run.bring_up_to_date(driver, entries)
        assert run.pending() == 1


async def _check(run: _Run, lease: SessionOperationLease, run_id: UUID, entries: tuple[TokenUsageEntry, ...]) -> None:
    await run.sessions.unsettled_run_token_usage(session_operation_context=lease.context, run_id=run_id, entries=entries)


async def _charge(run: _Run, lease: SessionOperationLease, run_id: UUID, entries: tuple[TokenUsageEntry, ...]) -> None:
    await run.sessions.record_token_usage(session_operation_context=lease.context, source="run", run_id=run_id, entries=entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [_check, _charge])
async def test_a_run_of_another_session_is_refused(tmp_path: Path, step: Callable[..., Coroutine[Any, Any, None]]) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 3, settled=False)
        other_lease, other_run_id = await _start_run(run.sessions)
        async with other_lease:
            with pytest.raises(AuditIntegrityError, match="outside the operation's session"):
                await step(run, run.lease, other_run_id, entries)
        assert run.charged() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [_check, _charge])
async def test_a_server_that_lost_the_run_is_refused(tmp_path: Path, step: Callable[..., Coroutine[Any, Any, None]]) -> None:
    async with _open_run(tmp_path) as stopped:
        entries = await run_sync_in_worker(stopped.calls, 3, settled=False)
        async with _next_server(tmp_path, stopped):
            with pytest.raises(SessionOperationFenceLost):
                await step(stopped, stopped.lease, stopped.run_id, entries)
        assert stopped.charged() == []


def _fail_renewals(run: _Run, monkeypatch: pytest.MonkeyPatch, *, failing: int, seconds: float = 0.0) -> list[int]:
    """Let the first ``failing`` page renewals meet a passing database error, each after ``seconds``."""
    authority = copy(run.sessions.session_operation_authority)  # The background renewal keeps the original.
    real_renew = authority.renew
    attempts: list[int] = []
    elapsed = 0.0

    def renew(context, *, lease_seconds):
        nonlocal elapsed
        attempts.append(len(attempts) + 1)
        if len(attempts) <= failing:
            elapsed += seconds
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return real_renew(context, lease_seconds=lease_seconds)

    monkeypatch.setattr(authority, "renew", renew)
    monkeypatch.setattr(run.sessions, "_session_operation_authority", authority)
    monkeypatch.setattr(sessions_module, "monotonic", lambda: elapsed)
    monkeypatch.setattr(sessions_module, "sleep", lambda _seconds: None)
    return attempts


@pytest.mark.asyncio
async def test_a_passing_database_error_in_a_page_renewal_does_not_end_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str
) -> None:
    """The page is charged and the lease is healthy, so nothing is wrong with the run."""
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 150, settled=False)
        attempts = _fail_renewals(run, monkeypatch, failing=4)
        await run.bring_up_to_date(driver, entries)
        assert len(attempts) == 6  # Four errors and a success after the first page, one success after the second.
        await run_sync_in_worker(run.lease.guard_external_effect)
        assert run.charged() == list(range(150))
        assert run.pending() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("seconds", "tried"), [(7.0, 5), (16.0, 2)])
async def test_a_page_renewal_that_keeps_failing_ends_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: float, tried: int
) -> None:
    """No attempt starts when the 30 s lease can no longer hold."""
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 150, settled=False)
        attempts = _fail_renewals(run, monkeypatch, failing=100, seconds=seconds)
        with pytest.raises(OperationalError, match="database is locked"):
            await run.bring_up_to_date("recovery", entries)
        assert len(attempts) == tried
        assert len(run.charged()) == 100


@pytest.mark.asyncio
async def test_a_pipeline_thread_asks_again_for_a_page_and_charges_it_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The renewal gives the first page up after five errors; the run still holds its lease, so the page is sent again."""
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 150, settled=False)
        attempts = _fail_renewals(run, monkeypatch, failing=7, seconds=7.0)
        await run.bring_up_to_date("pipeline thread", entries)
        assert len(attempts) == 9  # Five errors, then two and a success for the same page, one success for the second.
        assert run.charged() == list(range(150))
        assert run.pending() == 0


@pytest.mark.asyncio
async def test_a_pipeline_thread_asks_again_which_calls_are_not_settled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 3, settled=False)
        real_read = run.sessions.unsettled_run_token_usage
        asked: list[int] = []

        async def read(**kwargs):
            asked.append(len(kwargs["entries"]))
            if len(asked) == 1:
                raise OperationalError("SELECT", {}, Exception("database is locked"))
            return await real_read(**kwargs)

        monkeypatch.setattr(run.sessions, "unsettled_run_token_usage", read)
        await run.bring_up_to_date("pipeline thread", entries)
        assert asked == [3, 3]
        assert run.charged() == [0, 1, 2]


@pytest.mark.asyncio
async def test_a_stopping_server_does_not_wait_for_a_page_renewal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stop comes in the first pause: one more try, and what is charged stays charged. The next server charges the rest."""
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 150, settled=False)
        attempts = _fail_renewals(run, monkeypatch, failing=100, seconds=0.1)
        monkeypatch.setattr(sessions_module, "sleep", lambda _seconds: run.stopping.set())
        with pytest.raises(OperationalError, match="database is locked"):
            await run.bring_up_to_date("recovery", entries)
        assert len(attempts) == 2
        assert (len(run.charged()), run.pending()) == (100, 50)
        assert (await run.sessions.get_run(run.run_id)).status == "pending"
        async with _next_server(tmp_path, run) as following:
            await following.bring_up_to_date("recovery", entries)
            assert following.charged() == list(range(150))
            assert following.pending() == 0


@pytest.mark.asyncio
async def test_every_charge_of_a_page_knows_the_servers_stop_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 150, settled=False)
        real_record = run.sessions.record_token_usage
        handed_in: list[threading.Event] = []

        async def record(**kwargs):
            handed_in.append(kwargs["stopping"])
            return await real_record(**kwargs)

        monkeypatch.setattr(run.sessions, "record_token_usage", record)
        await run.bring_up_to_date(driver, entries)
        assert handed_in == [run.stopping, run.stopping]


@pytest.mark.asyncio
async def test_a_lease_that_ends_during_a_passing_error_is_not_renewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str
) -> None:
    async with _open_run(tmp_path) as run:
        entries = await run_sync_in_worker(run.calls, 150, settled=False)
        attempts = _fail_renewals(run, monkeypatch, failing=1)

        def expire(_seconds: float) -> None:
            with run.engine.begin() as connection:
                connection.execute(update(session_operation_fences_table).values(lease_expires_at=STARTED))

        monkeypatch.setattr(sessions_module, "sleep", expire)
        with pytest.raises(SessionOperationFenceLost) as lost:
            await run.bring_up_to_date(driver, entries)
        assert lost.value.reason is FenceLossReason.LEASE_EXPIRED
        assert len(attempts) == 2
        assert len(run.charged()) == 100
