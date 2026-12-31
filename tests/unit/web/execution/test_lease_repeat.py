"""The lease check of a running pipeline goes on through a session store that does not answer.

The store is a real SQLite file that another connection holds past the store's
own busy limit; the lease and its authority are the real ones.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path

import pytest
import structlog
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web import async_workers
from elspeth.web.async_workers import run_lease_upkeep_in_worker, run_sync_in_worker
from elspeth.web.coordination import lifecycle
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease, SessionStoreWaitEnded
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity

_UNANSWERED = OperationalError("UPDATE session_operation_fences", {}, Exception("database is locked"))


@contextmanager
def _store_held(path: Path) -> Iterator[None]:
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
    try:
        holder.execute("BEGIN IMMEDIATE")
        yield
    finally:
        holder.close()


@asynccontextmanager
async def _lease(tmp_path: Path, *, lease_seconds: int = 30) -> AsyncIterator[tuple[SessionOperationLease, Path]]:
    path = tmp_path / "sessions.db"
    engine = create_session_engine(f"sqlite:///{path}")
    initialize_session_schema(engine)
    sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    with engine.begin() as connection:
        ensure_test_identity(connection, identity_id="alice")
    session = await sessions.create_session(user_id="alice", title="Lease repeat", auth_provider_type="local")
    lease = await SessionOperationLease.acquire(
        sessions.session_operation_authority,
        session_id=session.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=sessions.session_operation_owner_instance_id,
        lease_seconds=lease_seconds,
        # No renewal comes between: these tests are about the check alone.
        renew_interval_seconds=lease_seconds / 3,
    )
    try:
        yield lease, path
    finally:
        with suppress(SessionOperationFenceLost):
            await lease.close()
        engine.dispose()


async def _in_a_worker_thread(call: Callable[[], object]) -> object:
    """Run ``call`` as the pipeline does, off the event loop; return its result, or what it raised."""
    ended: list[object] = []

    def run() -> None:
        try:
            ended.append(call())
        except BaseException as error:
            ended.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    await asyncio.to_thread(thread.join, 60)
    assert not thread.is_alive(), "the check did not come back"
    return ended[0]


@pytest.mark.asyncio
async def test_a_store_held_past_its_busy_limit_and_released_does_not_fail_the_check(tmp_path: Path) -> None:
    async with _lease(tmp_path) as (lease, path):
        with _store_held(path):
            # The plain guard gives the store's own error after one busy wait.
            assert isinstance(await _in_a_worker_thread(lease.guard_external_effect), OperationalError)
            check = asyncio.create_task(_in_a_worker_thread(lease.guard_running_pipeline))
            await asyncio.sleep(6)
            assert not check.done()
        assert await check is None


@contextmanager
def _lease_with(
    lease: SessionOperationLease, *, seconds_left: Callable[[], float | None], renewal_error: BaseException | None = None
) -> Iterator[None]:
    """Give the real lease the time left, and the recorded loss, that a test needs."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SessionOperationLease, "seconds_left", lambda _lease: seconds_left())
        patch.setattr(lease, "_renewal_error", renewal_error)
        yield


class _Statement:
    def __init__(self, *errors: BaseException, then: Callable[[], None] | None = None) -> None:
        self.errors = list(errors)
        self.calls = 0
        self._then = then

    def __call__(self) -> str:
        self.calls += 1
        if self._then is not None:
            self._then()
        if self.errors:
            raise self.errors.pop(0)
        return "answered"


@pytest.fixture(autouse=True)
def _short_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "_UNANSWERED_STATEMENT_PAUSE_SECONDS", 0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unanswered",
    [
        _UNANSWERED,
        InterfaceError("UPDATE session_operation_fences", {}, Exception("connection already closed")),
        PoolTimeoutError("QueuePool limit reached"),
        DisconnectionError("the connection found at checkout is dead"),
        ProgrammingError("UPDATE session_operation_fences", {}, Exception("server went away"), connection_invalidated=True),
        async_workers.AsyncWorkerAdmissionTimeoutError("async worker pool saturated"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_an_unanswered_statement_is_tried_again_and_its_result_returned(tmp_path: Path, unanswered: Exception) -> None:
    statement = _Statement(unanswered, unanswered)
    async with _lease(tmp_path) as (lease, _path):
        with _lease_with(lease, seconds_left=lambda: 20.0):
            assert await _in_a_worker_thread(lambda: lease.until_answered(statement)) == "answered"
    assert statement.calls == 3


@pytest.mark.asyncio
async def test_at_the_end_of_the_lease_the_owned_loss_is_raised_and_not_the_stores_error(tmp_path: Path) -> None:
    left = [20.0]
    statement = _Statement(_UNANSWERED, _UNANSWERED, then=lambda: left.__setitem__(0, 0.0))
    async with _lease(tmp_path) as (lease, _path):
        with _lease_with(lease, seconds_left=lambda: left[0]):
            lost = await _in_a_worker_thread(lambda: lease.until_answered(statement))
    assert isinstance(lost, SessionOperationFenceLost)
    assert (lost.reason, lost.__cause__) == (FenceLossReason.LEASE_EXPIRED, _UNANSWERED)
    assert statement.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        SessionOperationFenceLost(FenceLossReason.STALE_EPOCH),
        TypeError("wrong context"),
        RuntimeError("session operation lease is closing or closed"),
        AuditIntegrityError("run provider admission commit outcome is uncertain"),
        ProgrammingError("UPDATE session_operation_fences", {}, Exception("no such table")),
    ],
    ids=["proved loss", "type error", "closing lease", "integrity error", "a refused statement"],
)
async def test_an_answer_is_raised_at_once(tmp_path: Path, answer: BaseException) -> None:
    statement = _Statement(answer)
    async with _lease(tmp_path) as (lease, _path):
        with _lease_with(lease, seconds_left=lambda: 20.0):
            raised = await _in_a_worker_thread(lambda: lease.until_answered(statement))
            assert await _in_a_worker_thread(lease.guard_running_pipeline) is None
    assert raised is answer
    assert statement.calls == 1


@pytest.mark.asyncio
async def test_a_loss_the_renewal_recorded_ends_the_wait_with_that_loss(tmp_path: Path) -> None:
    recorded = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
    statement = _Statement(_UNANSWERED)
    async with _lease(tmp_path) as (lease, _path):
        with _lease_with(lease, seconds_left=lambda: 20.0, renewal_error=recorded):
            raised = await _in_a_worker_thread(lambda: lease.until_answered(statement))
    assert raised is recorded
    assert statement.calls == 1


@pytest.mark.asyncio
async def test_a_lease_whose_end_is_unknown_is_not_waited_for(tmp_path: Path) -> None:
    statement = _Statement(_UNANSWERED)
    async with _lease(tmp_path) as (lease, _path):
        with _lease_with(lease, seconds_left=lambda: None):
            raised = await _in_a_worker_thread(lambda: lease.until_answered(statement))
    assert raised is _UNANSWERED
    assert statement.calls == 1


@pytest.mark.asyncio
async def test_an_event_loop_never_waits_for_the_store(tmp_path: Path) -> None:
    statement = _Statement()
    async with _lease(tmp_path) as (lease, _path):
        with pytest.raises(FrameworkBugError, match="event loop"):
            lease.until_answered(statement)
        with pytest.raises(FrameworkBugError, match="event loop"):
            lease.guard_running_pipeline()
    assert statement.calls == 0


@pytest.mark.asyncio
async def test_a_missing_table_ends_the_wait_with_the_lease(tmp_path: Path) -> None:
    """Such an error is tried again too; the lease's own end bounds it, by the check's clock and by the renewal's."""
    async with _lease(tmp_path, lease_seconds=3) as (lease, path):
        with sqlite3.connect(path, timeout=30) as store:
            store.execute("PRAGMA legacy_alter_table = ON")
            store.execute("ALTER TABLE session_operation_fences RENAME TO put_away")
        lost = await _in_a_worker_thread(lease.guard_running_pipeline)
        ended_at = time.monotonic()
        assert isinstance(lost, SessionOperationFenceLost) and lost.reason is FenceLossReason.LEASE_EXPIRED
        assert isinstance(lost.__cause__, OperationalError) and "no such table" in str(lost.__cause__)
        assert lease._lease_extended_at is not None and ended_at - lease._lease_extended_at >= 2.0
        with sqlite3.connect(path, timeout=30) as store:
            store.execute("PRAGMA legacy_alter_table = ON")
            store.execute("ALTER TABLE put_away RENAME TO session_operation_fences")


@pytest.mark.asyncio
async def test_a_statement_refused_for_a_whole_lease_length_while_the_renewal_succeeds_ends_the_wait(tmp_path: Path) -> None:
    """A full disk can refuse an insert and still take the renewal, so the lease never ends; the wait must."""
    full = OperationalError("INSERT INTO run_events", {}, sqlite3.OperationalError("database or disk is full"))

    def refused() -> None:
        raise full

    async with _lease(tmp_path, lease_seconds=3) as (lease, _path):
        acquired = lease._lease_extended_at
        started_at = time.monotonic()
        ended = await _in_a_worker_thread(lambda: lease.until_answered(refused))
        waited = time.monotonic() - started_at
        assert isinstance(ended, SessionStoreWaitEnded) and ended.__cause__ is full
        assert acquired is not None and lease._lease_extended_at is not None and lease._lease_extended_at > acquired
        lease.raise_if_lost()
    assert waited >= 3.0


@pytest.mark.asyncio
async def test_seconds_left_is_measured_from_before_the_last_successful_renewal(tmp_path: Path) -> None:
    before = time.monotonic()
    async with _lease(tmp_path, lease_seconds=3) as (lease, _path):
        acquired = lease._lease_extended_at
        assert acquired is not None and acquired >= before
        left = lease.seconds_left()
        assert left is not None and 0 < left <= 3 - lifecycle._LEASE_END_CLOCK_SLACK_SECONDS
        deadline = time.monotonic() + 10
        while lease._lease_extended_at == acquired and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert lease._lease_extended_at is not None and lease._lease_extended_at > acquired
        lease.raise_if_lost()


@asynccontextmanager
async def _pool_full(run: Callable[..., Awaitable[object]], places: int) -> AsyncIterator[threading.Event]:
    """Take every place of a real worker pool until the event is set."""
    leave = threading.Event()
    taken = [asyncio.create_task(run(leave.wait, 60)) for _ in range(places)]
    try:
        # A task takes its place, or finds none, at its first step.
        await asyncio.sleep(0)
        yield leave
    finally:
        leave.set()
        assert await asyncio.gather(*taken) == [True] * places


@pytest.mark.asyncio
async def test_a_store_call_that_finds_no_free_worker_is_made_once_a_worker_is_free(tmp_path: Path) -> None:
    loop = asyncio.get_running_loop()
    refusals: list[str] = []
    made: list[str] = []

    async def store_call() -> str:
        try:
            await run_sync_in_worker(made.append, "once")
        except TimeoutError as refusal:
            refusals.append(type(refusal).__name__)
            raise
        return "stored"

    async with _lease(tmp_path) as (lease, _path), _pool_full(run_sync_in_worker, async_workers.ADMISSION_CAPACITY) as leave:
        waiting = asyncio.create_task(
            _in_a_worker_thread(lambda: lease.until_answered(lambda: asyncio.run_coroutine_threadsafe(store_call(), loop).result(30)))
        )
        while not refusals:
            await asyncio.sleep(0.05)
        assert made == []
        leave.set()
        assert await waiting == "stored"
        lease.raise_if_lost()
    assert set(refusals) == {"AsyncWorkerAdmissionTimeoutError"}
    assert made == ["once"]


@pytest.mark.asyncio
async def test_a_renewal_that_finds_no_free_worker_is_made_once_a_worker_is_free(tmp_path: Path) -> None:
    async with _lease(tmp_path, lease_seconds=12) as (lease, _path):
        acquired = lease._lease_extended_at
        with capture_logs() as logs:
            async with _pool_full(run_lease_upkeep_in_worker, async_workers.LEASE_UPKEEP_ADMISSION_CAPACITY) as leave:
                while not (retried := [entry for entry in logs if entry["event"] == "session_operation.renewal_retrying"]):
                    lease.raise_if_lost()
                    await asyncio.sleep(0.05)
                assert retried[0]["exc_class"] == "AsyncWorkerAdmissionTimeoutError"
                assert lease._lease_extended_at == acquired
                leave.set()
                while lease._lease_extended_at == acquired:
                    lease.raise_if_lost()
                    await asyncio.sleep(0.05)
        lease.guard_external_effect()


def _commit_without_an_answer() -> AuditIntegrityError:
    error = AuditIntegrityError("run provider admission commit outcome is uncertain")
    error.__cause__ = _UNANSWERED
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["the lease's end", "a whole lease length", "a commit without an answer"])
async def test_a_worker_that_stopped_waiting_never_passes_the_runs_check_again(tmp_path: Path, ending: str) -> None:
    """The store is back and the lease is held when the engine asks before it records the error; the check still refuses."""
    left = [0.0 if ending == "the lease's end" else 20.0]
    async with _lease(tmp_path, lease_seconds=3) as (lease, _path):
        with _lease_with(lease, seconds_left=lambda: left[0]):
            statement = (
                _Statement(_commit_without_an_answer()) if ending == "a commit without an answer" else _Statement(*[_UNANSWERED] * 10_000)
            )
            ended = await _in_a_worker_thread(lambda: lease.until_answered(statement))
            assert isinstance(
                ended,
                {
                    "the lease's end": SessionOperationFenceLost,
                    "a whole lease length": SessionStoreWaitEnded,
                    "a commit without an answer": AuditIntegrityError,
                }[ending],
            )
            left[0] = 20.0
            lease.guard_external_effect()
            asked_again = _Statement()
            assert isinstance(await _in_a_worker_thread(lease.guard_running_pipeline), SessionStoreWaitEnded)
            assert isinstance(await _in_a_worker_thread(lambda: lease.until_answered(asked_again)), SessionStoreWaitEnded)
            assert asked_again.calls == 0


@pytest.mark.asyncio
async def test_a_renewal_refused_at_once_is_tried_again_before_the_next_ordinary_one(tmp_path: Path) -> None:
    """The ordinary renewal comes every 10 s here; a store that is back is asked within about one."""
    async with _lease(tmp_path, lease_seconds=30) as (lease, path):
        acquired = lease._lease_extended_at
        with sqlite3.connect(path, timeout=30) as store:
            store.execute("PRAGMA legacy_alter_table = ON")
            store.execute("ALTER TABLE session_operation_fences RENAME TO put_away")
        with capture_logs() as logs:
            while not any(entry["event"] == "session_operation.renewal_retrying" for entry in logs):
                lease.raise_if_lost()
                await asyncio.sleep(0.05)
        with sqlite3.connect(path, timeout=30) as store:
            store.execute("PRAGMA legacy_alter_table = ON")
            store.execute("ALTER TABLE put_away RENAME TO session_operation_fences")
        returned_at = time.monotonic()
        while lease._lease_extended_at == acquired:
            lease.raise_if_lost()
            await asyncio.sleep(0.05)
        assert lease._lease_extended_at is not None and lease._lease_extended_at - returned_at < 6.0


@pytest.mark.asyncio
async def test_renewals_that_keep_failing_are_logged_at_the_first_and_then_about_once_a_minute(tmp_path: Path) -> None:
    async with _lease(tmp_path) as (lease, _path):
        with capture_logs() as logs:
            for failures in range(1, 122):
                lease._log_renewal_retry(_UNANSWERED, consecutive_failures=failures)
    assert [entry["consecutive_failures"] for entry in logs] == [1, 61, 121]
