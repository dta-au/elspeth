"""A run's lease statement that gets no answer, at the start and at the close of the run (SQLite).

The statements are the real ones on a real file database. What is planted is
what the store says: nothing (the statement is refused before it starts),
nothing after a commit (the answer is lost), or nothing to any statement at all.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType, SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, event, insert, select, update
from sqlalchemy.exc import OperationalError, ProgrammingError
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web import async_workers
from elspeth.web.coordination import lifecycle
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import _LEASE_END_CLOCK_SLACK_SECONDS, release_ended_run_leases
from elspeth.web.coordination.repository import (
    SessionOperationConflictError,
    SessionOperationRecordDamagedError,
    _SessionOperationAuthorityRepository,
)
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.execution.service import close_execute_lease_before_transfer, run_lease_owned_in_thread
from elspeth.web.execution_lease_cleanup import ExecutionLeaseReleaseRegistry
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import composition_states_table, runs_table, session_operation_fences_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.session_fences import seed_session_operation_fence
from tests.helpers.session_store_errors import busy_store
from tests.unit.web.conftest import _make_session
from tests.unit.web.coordination import test_ended_run_leases as ended_run_leases
from tests.unit.web.execution import test_recovery_coordinator as recovery_coordinator
from tests.unit.web.execution.test_session_operation_lease import _execution_service

execution_fixture = execution_custody.execution_fixture

_OWNER = "run-lease-answers"


def _lease_statement(opened_by: FrameType | None) -> str | None:
    """Which of a run's two lease statements opened this transaction: "acquire", "release" or neither.

    A run acquires through ``acquire_identified``, which opens its transaction
    in the implementation it shares with the ordinary ``acquire``.
    """
    repository = _SessionOperationAuthorityRepository
    if opened_by is None:
        return None
    if opened_by.f_code is repository.release.__code__:
        return "release"
    caller = opened_by.f_back
    if opened_by.f_code is repository._acquire.__code__ and caller is not None and caller.f_code is repository.acquire_identified.__code__:
        return "acquire"
    return None


def _no_answer() -> OperationalError:
    return busy_store()


class _Store:
    """One session in a file database, and what its lease statements are to meet."""

    def __init__(self, tmp_path: Path) -> None:
        self.session_id = uuid4()
        self.engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
        initialize_session_schema(self.engine)
        with self.engine.begin() as connection:
            _make_session(connection, session_id=str(self.session_id))
            seed_session_operation_fence(connection, self.session_id, owner_instance_id="seed")
        self.authority = SQLiteLocalSessionOperationAuthority(self.engine)
        # How many of the next statements of each kind are refused before they start.
        self.refused = {"acquire": 0, "release": 0}
        # How many of the next statements of each kind commit and then lose their answer.
        self.answer_lost = {"acquire": 0, "release": 0}
        # While set, no statement of any kind gets an answer, a plain read included.
        self.answers_nobody = False
        self.tries = {"acquire": 0, "release": 0}
        # This process's clock at the moment each statement of a kind is sent.
        self.sent_at: dict[str, list[float]] = {"acquire": [], "release": []}
        # How long a statement that commits and loses its answer takes to say so.
        self.lost_answer_takes = 0.0
        # What a refused statement is refused with.
        self.refusal: Callable[[], Exception] = _no_answer
        self.planted: list[Exception] = []
        actual = self.authority._locked_transaction

        @contextmanager
        def transaction(session_id: str) -> Iterator[Connection]:
            verb = _lease_statement(sys._getframe(2))
            if verb is None:
                with actual(session_id) as connection:
                    yield connection
                return
            self.tries[verb] += 1
            self.sent_at[verb].append(time.monotonic())
            if self.refused[verb] > 0:
                self.refused[verb] -= 1
                raise self._plant()
            with actual(session_id) as connection:
                yield connection
            if self.answer_lost[verb] > 0:
                self.answer_lost[verb] -= 1
                time.sleep(self.lost_answer_takes)
                raise self._plant()

        self.authority._locked_transaction = transaction

        @event.listens_for(self.engine, "before_cursor_execute")
        def refuse_everybody(*_: Any) -> None:
            if self.answers_nobody:
                raise self._plant()

    def _plant(self) -> Exception:
        error = self.refusal()
        self.planted.append(error)
        return error

    def fence(self) -> Any:
        with self.engine.connect() as connection:
            return (
                connection.execute(
                    select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(self.session_id))
                )
                .mappings()
                .one()
            )


@pytest.fixture
def store(tmp_path: Path) -> Iterator[_Store]:
    made = _Store(tmp_path)
    try:
        yield made
    finally:
        made.answers_nobody = False
        made.engine.dispose()


@asynccontextmanager
async def _registry(custody: ExecutionTestCustody) -> AsyncIterator[ExecutionLeaseReleaseRegistry]:
    """A registry whose entries must all have left it when the test ends.

    The fixture joins every registry it made and waits for that without an end.
    A registry that still holds an entry is taken out of that join, and the test
    fails on it here, unless it has failed already.
    """
    registry = custody.registry(asyncio.get_running_loop())
    try:
        yield registry
    except BaseException:
        registry.observe_ready()
        if registry.has_pending_physical_owners():
            custody.registries.remove(registry)
        raise
    registry.observe_ready()
    if registry.has_pending_physical_owners():
        custody.registries.remove(registry)
        pytest.fail("the registry still holds an entry at the end of the test")


async def _start(custody: ExecutionTestCustody, registry: ExecutionLeaseReleaseRegistry, store: _Store, *, lease_seconds: int = 30) -> Any:
    return await custody.acquire(
        registry,
        store.authority,
        session_id=store.session_id,
        owner_instance_id=_OWNER,
        lease_seconds=lease_seconds,
    )


async def _the_loop_has_run() -> None:
    """A recorded failure reaches the loop before recovery is requested."""
    for _ in range(5):
        await asyncio.sleep(0)


def _recovery_requested(registry: ExecutionLeaseReleaseRegistry) -> bool:
    return registry.recovery.instance_draining.is_set()


def _entry(registry: ExecutionLeaseReleaseRegistry, session_id: UUID) -> Any:
    (entry,) = [held for held in registry._pending.values() if held.session_id == session_id]
    return entry


# ---- the start ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_start_whose_statement_is_refused_once_gets_its_lease(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    async with _registry(execution_fixture) as registry:
        store.refused["acquire"] = 1
        try:
            lease = await _start(execution_fixture, registry, store)
        except OperationalError:
            await _the_loop_has_run()
            pytest.fail(f"the start was given up after one refused statement; recovery requested: {_recovery_requested(registry)}")
        await _the_loop_has_run()
        assert registry._failures == []
        assert not _recovery_requested(registry)
        assert store.tries["acquire"] == 2
        fence = store.fence()
        assert fence["operation_epoch"] == 2 and fence["released_at"] is None
        assert fence["operation_id"] == lease.context.fence.operation_id
        await lease.close()
        assert str(lease.disposition) == "released"
        assert store.fence()["released_at"] is not None
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_start_that_committed_and_lost_its_answer_keeps_that_lease(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    async with _registry(execution_fixture) as registry:
        store.answer_lost["acquire"] = 1
        try:
            lease = await _start(execution_fixture, registry, store)
        except (OperationalError, SessionOperationConflictError) as error:
            await _the_loop_has_run()
            pytest.fail(
                f"the start's own committed lease was not taken up again ({type(error).__name__}); "
                f"recovery requested: {_recovery_requested(registry)}"
            )
        await _the_loop_has_run()
        assert registry._failures == []
        assert not _recovery_requested(registry)
        assert store.tries["acquire"] == 2
        fence = store.fence()
        # The row was advanced once, by the first try; the second found it and did not advance it again.
        assert fence["operation_epoch"] == 2
        assert lease.context.fence.operation_epoch == 2
        assert fence["operation_id"] == lease.context.fence.operation_id
        assert fence["lease_token"] == lease.context.fence.lease_token
        # The lease is the store's: its own renewal and release are accepted.
        store.authority.renew(lease.context, lease_seconds=30)
        await lease.close()
        assert str(lease.disposition) == "released"
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_start_that_finds_its_own_row_extends_it_to_the_deadline_the_server_counts_with(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    """The second try counts the lease from its own time. The row must last at least as long, or another server could take a lease this one still believes in."""
    lease_seconds = 30
    async with _registry(execution_fixture) as registry:
        store.answer_lost["acquire"] = 1
        # The first try's row is older than the second try by more than the slack for the store's clock.
        store.lost_answer_takes = 2.5
        lease = await _start(execution_fixture, registry, store, lease_seconds=lease_seconds)
        assert store.tries["acquire"] == 2
        counted_from = _entry(registry, store.session_id).lease_extended_at
        assert counted_from is not None and counted_from >= store.sent_at["acquire"][0] + store.lost_answer_takes
        servers_end = counted_from + lease_seconds - _LEASE_END_CLOCK_SLACK_SECONDS
        servers_end_by_the_wall_clock = datetime.now(UTC) + timedelta(seconds=servers_end - time.monotonic())
        stored = store.fence()["lease_expires_at"]
        stores_end = stored if stored.tzinfo is not None else stored.replace(tzinfo=UTC)
        assert stores_end >= servers_end_by_the_wall_clock - timedelta(milliseconds=50), (
            f"the row ends {(servers_end_by_the_wall_clock - stores_end).total_seconds():.2f} s before the server's own count of the lease"
        )
        await lease.close()
        assert str(lease.disposition) == "released"


@pytest.mark.asyncio
async def test_a_start_counts_its_lease_from_before_its_statement_is_sent(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    """The store stamps the deadline while the statement runs. A count from after the answer would outlast the row by the statement's length."""
    lease_seconds = 30
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=lease_seconds)
        (sent_at,) = store.sent_at["acquire"]
        counted_from = _entry(registry, store.session_id).lease_extended_at
        assert counted_from is not None and counted_from <= sent_at
        # The lease counts with that reading, and so does the bound of its release.
        assert lease.seconds_left() <= lease_seconds - _LEASE_END_CLOCK_SLACK_SECONDS - (time.monotonic() - sent_at)
        assert _entry(registry, store.session_id).release_ends_at() == counted_from + lease_seconds - _LEASE_END_CLOCK_SLACK_SECONDS

        # A try that is sent again reads the clock again, before that statement.
        await lease.close()
    async with _registry(execution_fixture) as registry:
        store.sent_at["acquire"].clear()
        store.refused["acquire"] = 1
        again = await _start(execution_fixture, registry, store, lease_seconds=lease_seconds)
        refused_at, served_at = store.sent_at["acquire"]
        counted_from = _entry(registry, store.session_id).lease_extended_at
        assert counted_from is not None and refused_at < counted_from <= served_at
        await again.close()


@pytest.mark.asyncio
async def test_a_start_that_is_answered_with_a_conflict_is_not_tried_again(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    """Control: a refusal is an answer."""
    async with _registry(execution_fixture) as registry:
        holder = store.authority.acquire(
            session_id=store.session_id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id="another",
            lease_seconds=30,
        )
        store.tries["acquire"] = 0
        with pytest.raises(SessionOperationConflictError):
            await _start(execution_fixture, registry, store)
        await _the_loop_has_run()
        assert store.tries["acquire"] == 1
        assert registry._failures == [] and not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()
        store.authority.release(holder)


@pytest.mark.asyncio
async def test_a_start_nobody_answers_while_the_store_can_be_read_gives_up_that_start_only(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        store.refused["acquire"] = 10_000
        with pytest.raises(OperationalError) as raised:
            await _start(execution_fixture, registry, store, lease_seconds=3)
        await _the_loop_has_run()
        assert raised.value in store.planted
        assert store.tries["acquire"] > 1
        assert registry._failures == []
        assert not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()
        # The next start in the same session is served.
        store.refused["acquire"] = 0
        lease = await _start(execution_fixture, registry, store)
        await lease.close()
        assert str(lease.disposition) == "released"


@pytest.mark.asyncio
async def test_a_start_that_no_statement_answers_gives_up_that_start_only(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    """The store is away: neither the start's statement nor the look that follows it gets an answer."""
    async with _registry(execution_fixture) as registry:
        store.answers_nobody = True
        try:
            with capture_logs() as logs, pytest.raises(OperationalError) as raised:
                await _start(execution_fixture, registry, store, lease_seconds=3)
            await _the_loop_has_run()
        finally:
            store.answers_nobody = False
        recorded = list(registry._failures)
        _witness_all(execution_fixture, registry)
        assert raised.value in store.planted
        assert store.tries["acquire"] > 1
        assert recorded == []
        assert not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()
        assert _reports_of_the_store(logs) == [("session_operation.execution_lease_given_up", "error", "start", "unanswered")]
        # The store answers again: the next start in the same session is served.
        lease = await _start(execution_fixture, registry, store)
        await lease.close()
        assert str(lease.disposition) == "released"


# ---- the close ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_close_whose_statement_is_refused_once_releases_the_lease(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        store.refused["release"] = 1
        try:
            await lease.close()
        except OperationalError:
            await _the_loop_has_run()
            pytest.fail(f"the close was given up after one refused statement; recovery requested: {_recovery_requested(registry)}")
        await _the_loop_has_run()
        assert registry._failures == []
        assert not _recovery_requested(registry)
        assert store.tries["release"] == 2
        assert str(lease.disposition) == "released"
        assert store.fence()["released_at"] is not None
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_close_that_committed_and_lost_its_answer_is_a_release(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        store.answer_lost["release"] = 1
        try:
            await lease.close()
        except BaseException as error:
            await _the_loop_has_run()
            pytest.fail(
                f"the close's own committed release was not recognised ({type(error).__name__}); "
                f"recovery requested: {_recovery_requested(registry)}"
            )
        await _the_loop_has_run()
        assert registry._failures == []
        assert not _recovery_requested(registry)
        assert store.tries["release"] == 2
        assert str(lease.disposition) == "released"
        assert store.fence()["released_at"] is not None
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_close_nobody_answers_while_the_store_can_be_read_gives_up_that_lease_only(
    store: _Store, execution_fixture: ExecutionTestCustody, tmp_path: Path
) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=3)
        store.refused["release"] = 10_000
        try:
            await lease.close()
        except OperationalError:
            await _the_loop_has_run()
            pytest.fail(f"the close raised its statement's error; recovery requested: {_recovery_requested(registry)}")
        await _the_loop_has_run()
        assert store.tries["release"] > 1
        assert registry._failures == []
        assert not _recovery_requested(registry)
        assert str(lease.disposition) == "given_up"
        # Nothing was released: the row is this lease's until it runs out.
        fence = store.fence()
        assert fence["released_at"] is None and fence["operation_id"] == lease.context.fence.operation_id
        assert not registry.has_pending_physical_owners()
        # Another session's start is served by the same server.
        (tmp_path / "other").mkdir()
        other = _Store(tmp_path / "other")
        try:
            other_lease = await _start(execution_fixture, registry, other)
            await other_lease.close()
            assert str(other_lease.disposition) == "released"
        finally:
            other.engine.dispose()


@pytest.mark.asyncio
async def test_a_close_that_no_statement_answers_gives_up_that_lease_only(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    """The store is away until after the lease's end: neither the release nor the look that follows it gets an answer."""
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=3)
        store.answers_nobody = True
        try:
            with capture_logs() as logs:
                try:
                    await lease.close()
                except BaseException as error:
                    await _the_loop_has_run()
                    _witness_all(execution_fixture, registry)
                    pytest.fail(f"the close raised ({type(error).__name__}); recovery requested: {_recovery_requested(registry)}")
            await _the_loop_has_run()
        finally:
            store.answers_nobody = False
        assert store.tries["release"] > 1
        assert registry._failures == [] and not _recovery_requested(registry)
        assert str(lease.disposition) == "given_up"
        assert not registry.has_pending_physical_owners()
        assert _reports_of_the_store(logs) == [("session_operation.execution_lease_given_up", "error", "close", "unanswered")]
        # Nothing was released: the row is this lease's until the next recovery pass releases it.
        fence = store.fence()
        assert fence["released_at"] is None and fence["operation_id"] == lease.context.fence.operation_id
        # The store answers again and the lease has run out: the next start in the same session is served.
        await asyncio.sleep(1.2)
        again = await _start(execution_fixture, registry, store)
        await again.close()
        assert str(again.disposition) == "released"


def _damage() -> ProgrammingError:
    return ProgrammingError("session_operation_fences", {}, sqlite3.OperationalError("no such column: lease_token"))


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", ["start", "close"])
async def test_an_answer_that_is_damage_beside_a_look_nobody_answers_is_recorded_as_before(
    store: _Store, execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    """The statement was answered, and the answer is damage. A look without an answer can not say that only this lease is hit."""
    looked_at = _plant_a_look_nobody_answers(monkeypatch)
    store.refusal = _damage
    async with _registry(execution_fixture) as registry:
        if statement == "start":
            store.refused["acquire"] = 1
            with pytest.raises(ProgrammingError) as raised:
                await _start(execution_fixture, registry, store)
        else:
            lease = await _start(execution_fixture, registry, store)
            store.refused["release"] = 1
            with pytest.raises(ProgrammingError) as raised:
                await lease.close()
        await _the_loop_has_run()
        assert raised.value in store.planted
        assert store.tries["acquire" if statement == "start" else "release"] == 1
        assert looked_at == [store.session_id]
        assert [failure for failure in registry._failures if failure is raised.value] == [raised.value]
        assert _recovery_requested(registry)
        _witness_all(execution_fixture, registry)
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["a text that is no time", "a token that is no UTF-8"])
async def test_a_look_that_finds_only_this_sessions_record_damaged_gives_up_only_this_lease(
    store: _Store, execution_fixture: ExecutionTestCustody, damage: str
) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=3)
        store.refused["release"] = 10**6
        ended_run_leases.damage_the_record(store.engine, str(store.session_id), damage)
        with capture_logs() as logs:
            await lease.close()
        await _the_loop_has_run()
        assert str(lease.disposition) == "given_up"
        assert registry._failures == [] and not _recovery_requested(registry)
        assert _reports_of_the_store(logs) == [("session_operation.execution_lease_given_up", "error", "close", "answered")]
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", ["start", "close"])
async def test_a_look_that_is_answered_with_damage_is_recorded_as_before(
    store: _Store, execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    """The statement got no answer, and the look was answered: with damage. That is no store that is merely away."""
    looked_at = _plant_a_look_nobody_answers(monkeypatch, answer=_damage)
    store.refusal = _no_answer
    async with _registry(execution_fixture) as registry:
        with capture_logs() as logs:
            if statement == "start":
                store.refused["acquire"] = 10**6
                with pytest.raises(OperationalError) as raised:
                    await _start(execution_fixture, registry, store, lease_seconds=3)
            else:
                lease = await _start(execution_fixture, registry, store, lease_seconds=3)
                store.refused["release"] = 10**6
                with pytest.raises(OperationalError) as raised:
                    await lease.close()
        store.refused.update(acquire=0, release=0)
        await _the_loop_has_run()
        assert raised.value in store.planted
        assert looked_at == [store.session_id]
        assert [failure for failure in registry._failures if failure is raised.value] == [raised.value]
        assert _recovery_requested(registry)
        assert [report[:2] for report in _reports_of_the_store(logs)] == [("session_operation.store_look_unanswered", "warning")]
        _witness_all(execution_fixture, registry)
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", ["start", "close"])
async def test_an_answer_that_is_damage_while_the_store_can_be_read_gives_up_that_lease_only(
    store: _Store, execution_fixture: ExecutionTestCustody, statement: str
) -> None:
    """Control of the case above: with a look that is answered, the same damage hits this lease alone, as before."""
    store.refusal = _damage
    async with _registry(execution_fixture) as registry:
        with capture_logs() as logs:
            if statement == "start":
                store.refused["acquire"] = 1
                with pytest.raises(ProgrammingError):
                    await _start(execution_fixture, registry, store)
            else:
                lease = await _start(execution_fixture, registry, store)
                store.refused["release"] = 1
                await lease.close()
                assert str(lease.disposition) == "given_up"
        await _the_loop_has_run()
        assert registry._failures == [] and not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()
        assert [report[:3] for report in _reports_of_the_store(logs)] == [
            ("session_operation.execution_lease_given_up", "error", statement)
        ]


def _reports_of_the_store(logs: list[Any]) -> list[tuple[str, str, str, str]]:
    """Every line about a given-up lease or a look without an answer: event, level, at which statement, what the look got."""
    return [
        (entry["event"], entry["log_level"], entry.get("at", ""), entry.get("look", ""))
        for entry in logs
        if entry["event"] in {"session_operation.execution_lease_given_up", "session_operation.store_look_unanswered"}
    ]


def _plant_a_look_nobody_answers(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Exception] = _no_answer) -> list[UUID]:
    """Any look at the store after a lease statement gets no answer; the list names the sessions looked at.

    With ``answer`` the look ends with that error instead.
    """
    looked_at: list[UUID] = []

    def look(_self: object, session_id: UUID) -> None:
        looked_at.append(session_id)
        raise answer()

    monkeypatch.setattr(_SessionOperationAuthorityRepository, "unreleased_holder", look, raising=False)
    return looked_at


@pytest.mark.asyncio
async def test_a_first_answer_that_the_lease_is_released_already_is_a_lost_lease_and_no_more(
    store: _Store, execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only after an unanswered try can "released already" be this close's own work. It is the store's answer: no look follows it."""
    looked_at = _plant_a_look_nobody_answers(monkeypatch)
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        store.authority.release(lease.context)
        store.tries["release"] = 0
        try:
            await lease.close()
        except BaseException as error:
            await _the_loop_has_run()
            pytest.fail(f"the close raised the store's answer ({error!r}); recovery requested: {_recovery_requested(registry)}")
        await _the_loop_has_run()
        assert store.tries["release"] == 1
        assert looked_at == []
        assert str(lease.disposition) == "lost"
        assert registry._failures == [] and not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
@pytest.mark.parametrize("renewal_was_told", [False, True])
@pytest.mark.parametrize("stopping", [False, True])
async def test_a_close_whose_lease_ran_out_before_it_is_a_lost_lease_and_no_more(
    store: _Store, execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch, renewal_was_told: bool, stopping: bool
) -> None:
    """A lease that ran out has nothing to release. The store says so to the close's statement: nothing is recorded, no look follows."""
    looked_at = _plant_a_look_nobody_answers(monkeypatch)
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=1)
        # Nothing runs on the loop while the lease runs out, its renewal included.
        time.sleep(1.3)
        if renewal_was_told:
            await asyncio.sleep(0.7)
        if stopping:
            registry.recovery.begin_shutdown()
        try:
            await close_execute_lease_before_transfer(lease)
        except BaseException as error:
            await _the_loop_has_run()
            pytest.fail(
                f"the close of a lease that had run out raised ({error!r}); recorded: {registry._failures!r}; "
                f"recovery requested: {_recovery_requested(registry)}"
            )
        await _the_loop_has_run()
        assert store.tries["release"] == 1
        assert looked_at == []
        assert registry._failures == []
        assert _recovery_requested(registry) is stopping
        assert str(lease.disposition) == "lost"
        assert store.fence()["released_at"] is None
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ended_by",
    [
        "the loss",
        "somebody else before the loss",
        "somebody else, still ending at the loss",
        "its own error",
        "the loss, handling its own error",
    ],
)
async def test_only_a_child_that_the_lost_lease_cancelled_itself_is_the_loss_and_no_more(
    store: _Store, execution_fixture: ExecutionTestCustody, ended_by: str
) -> None:
    """A child cancelled by anybody else, and one that fails by itself, are this server's own failures beside the loss, as before."""
    own_error = RuntimeError("the child's own error")
    stopped_waiting = asyncio.Event()

    async def child() -> None:
        try:
            if ended_by == "the loss, handling its own error":
                try:
                    raise own_error
                except RuntimeError:
                    await asyncio.Event().wait()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if ended_by == "its own error":
                raise own_error from None
            if ended_by == "somebody else, still ending at the loss":
                try:
                    await stopped_waiting.wait()
                except asyncio.CancelledError:
                    # The lease's cancellation, on top of the earlier one.
                    stopped_waiting.set()
            raise

    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=1)
        task = lease.create_task(child(), name="child")
        await asyncio.sleep(0)
        if ended_by.startswith("somebody else"):
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        time.sleep(1.3)
        async with asyncio.timeout(30):
            while lease.renewal_error is None:
                await asyncio.sleep(0.02)
        raised: list[BaseException] = []
        try:
            await close_execute_lease_before_transfer(lease)
        except BaseException as error:
            raised.append(error)
        await _the_loop_has_run()
        assert str(lease.disposition) == "lost"
        assert not registry.has_pending_physical_owners()
        recorded, requested = list(registry._failures), _recovery_requested(registry)
        execution_fixture.registries.remove(registry)
    if ended_by == "the loss":
        assert (raised, recorded, requested) == ([], [], False)
    else:
        assert raised and requested
        assert any(
            failure is own_error if ended_by.endswith("its own error") else isinstance(failure, asyncio.CancelledError)
            for failure in recorded
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "work",
    [
        "had failed already",
        "had failed already, its caller cancelled",
        "fails later",
        "fails later, its caller cancelled",
        "fails later, its caller cancelled in the turn of the loss",
    ],
)
async def test_a_failure_of_a_runs_work_reaches_its_caller_or_the_log(
    store: _Store, execution_fixture: ExecutionTestCustody, work: str
) -> None:
    own_error = ValueError("the text of this error is not logged")
    begun, may_fail, failed = threading.Event(), threading.Event(), threading.Event()

    def fails() -> None:
        begun.set()
        assert may_fail.wait(30)
        try:
            raise own_error
        finally:
            failed.set()

    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        with capture_logs() as logs:
            caller = asyncio.create_task(run_lease_owned_in_thread(lease, fails, name="the-work"))
            async with asyncio.timeout(30):
                while not begun.is_set():
                    await asyncio.sleep(0.01)
            if work.startswith("had failed already"):
                # The loop does not run here, so it has not seen the end of the thread's work when the loss comes.
                may_fail.set()
                assert failed.wait(30)
                time.sleep(0.2)
            if not work.endswith("its caller cancelled"):
                (child,) = lease._owned_tasks
                lease._record_renewal_error(SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED))
            if work.endswith("in the turn of the loss"):
                while not child.cancelled():
                    await asyncio.sleep(0)
                assert not caller.done()
            if "its caller cancelled" in work:
                caller.cancel()
            ended = (await asyncio.gather(caller, return_exceptions=True))[0]
            may_fail.set()
            async with asyncio.timeout(30):
                while work != "had failed already" and "run_work_failed_after_its_caller_left" not in {entry["event"] for entry in logs}:
                    await asyncio.sleep(0.01)
        await close_execute_lease_before_transfer(lease)
        await _the_loop_has_run()
        assert not _recovery_requested(registry)
    unread = [{"event": "run_work_failed_after_its_caller_left", "work": "the-work", "exc_class": "ValueError", "log_level": "warning"}]
    told = [{key: value for key, value in entry.items() if key != "session_id"} for entry in logs]
    if work == "had failed already":
        assert ended is own_error and told == []
    elif work == "fails later":
        # Nobody cancelled the caller, so the loss is its answer. A cancelled caller stays cancelled.
        assert isinstance(ended, SessionOperationFenceLost) and told == unread
    else:
        assert isinstance(ended, asyncio.CancelledError) and told == unread


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", ["start", "close"])
@pytest.mark.parametrize("fault", [RuntimeError, TypeError, ValueError])
async def test_an_error_that_is_not_the_stores_answer_is_recorded_as_before_and_leaves_no_entry(
    store: _Store, execution_fixture: ExecutionTestCustody, statement: str, fault: type[Exception]
) -> None:
    """Only what the store said to the statement can be given up. This process's own fault is never looked away.

    A ``TypeError`` or ``ValueError`` of our own code is no damaged record: only the read of the lease row types one.
    """
    own_fault = fault("not an answer of the store")
    store.refusal = lambda: own_fault
    async with _registry(execution_fixture) as registry:
        if statement == "start":
            store.refused["acquire"] = 1
            with pytest.raises(fault) as raised:
                await _start(execution_fixture, registry, store)
        else:
            lease = await _start(execution_fixture, registry, store)
            store.refused["release"] = 1
            with pytest.raises(fault) as raised:
                await lease.close()
        await _the_loop_has_run()
        assert raised.value is own_fault
        assert store.tries["acquire" if statement == "start" else "release"] == 1
        assert [failure for failure in registry._failures if failure is own_fault] == [own_fault]
        assert _recovery_requested(registry)
        _witness_all(execution_fixture, registry)
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_fault_of_the_look_that_is_not_the_stores_answer_is_recorded_too(
    store: _Store, execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch
) -> None:
    own_fault = RuntimeError("not an answer of the store")

    def faulty_look(_self: object, _session_id: UUID) -> None:
        raise own_fault

    monkeypatch.setattr(_SessionOperationAuthorityRepository, "unreleased_holder", faulty_look)
    async with _registry(execution_fixture) as registry:
        store.refused["acquire"] = 10_000
        with pytest.raises(OperationalError) as raised:
            await _start(execution_fixture, registry, store, lease_seconds=2)
        await _the_loop_has_run()
        recorded = [leaf for failure in registry._failures for leaf in execution_custody._leaves(failure)]
        assert own_fault in recorded and raised.value in recorded
        _witness_all(execution_fixture, registry)
        assert not registry.has_pending_physical_owners()


# ---- the row a lease leaves behind, and the first step of the recovery pass ----------------------


def _pass_releases(registry: ExecutionLeaseReleaseRegistry, store: _Store) -> Awaitable[int]:
    """The first step of a recovery pass, as the pass makes it; no run has a worker here."""
    return release_ended_run_leases(registry, store.authority, owner_instance_id=_OWNER, live_run_ids=frozenset())


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["none", "damage"])
async def test_the_pass_releases_the_row_of_a_given_up_lease_once_it_has_run_out(
    store: _Store, execution_fixture: ExecutionTestCustody, answer: str
) -> None:
    """A release that no try answers, and a release that is answered with damage: either leaves the row, and the pass takes it."""
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=2)
        if answer == "damage":
            store.refusal = _damage
        store.refused["release"] = 10_000
        try:
            await lease.close()
        except (OperationalError, ProgrammingError):
            pytest.fail("the close raised its statement's error")
        assert str(lease.disposition) == "given_up"
        store.refused["release"] = 0
        left = store.fence()
        assert left["released_at"] is None and left["operation_id"] == lease.context.fence.operation_id
        if answer == "damage":
            # The answer came at once and the lease has not run out: the pass leaves the row to its deadline.
            assert await _pass_releases(registry, store) == 0
            assert store.fence() == left
        await asyncio.sleep(2.2 if answer == "damage" else 1.2)
        with capture_logs() as logs:
            assert await _pass_releases(registry, store) == 1
            # Nothing is left for the pass after it.
            assert await _pass_releases(registry, store) == 0
        released = store.fence()
        assert released["released_at"] is not None
        assert {**released, "released_at": None} == dict(left)
        assert [(entry["event"], entry["count"]) for entry in logs if entry["event"].startswith("session_operation.ended")] == [
            ("session_operation.ended_run_leases_released", 1)
        ]
        assert registry._failures == [] and not _recovery_requested(registry)
        again = await _start(execution_fixture, registry, store)
        await again.close()
        assert str(again.disposition) == "released"


@pytest.mark.asyncio
async def test_the_pass_leaves_a_lease_that_ran_out_while_its_obligation_is_open_and_its_close_is_then_no_fault(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    """The worker under the lease may still be in a call: its row is not released from under it, and never twice."""
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=1)
        # Nothing runs on the loop while the lease runs out, its renewal included.
        time.sleep(1.3)
        assert await _pass_releases(registry, store) == 0
        held = store.fence()
        assert held["released_at"] is None and held["operation_id"] == lease.context.fence.operation_id
        try:
            await close_execute_lease_before_transfer(lease)
        except BaseException as error:
            await _the_loop_has_run()
            pytest.fail(f"the close of a lease that had run out raised ({error!r}); recorded: {registry._failures!r}")
        await _the_loop_has_run()
        assert str(lease.disposition) == "lost"
        assert not registry.has_pending_physical_owners()
        # Its obligation is settled: the next pass releases the row, once.
        assert await _pass_releases(registry, store) == 1
        assert await _pass_releases(registry, store) == 0
        assert store.fence()["released_at"] is not None
        assert registry._failures == [] and not _recovery_requested(registry)


@pytest.mark.asyncio
async def test_a_store_that_gives_the_pass_no_answer_ends_it_with_that_error_and_the_next_pass_releases(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=1)
        time.sleep(1.3)
        await close_execute_lease_before_transfer(lease)
        await _the_loop_has_run()
        store.answers_nobody = True
        try:
            with pytest.raises(OperationalError) as raised:
                await _pass_releases(registry, store)
        finally:
            store.answers_nobody = False
        assert raised.value in store.planted
        assert store.fence()["released_at"] is None
        assert registry._failures == [] and not _recovery_requested(registry)
        assert await _pass_releases(registry, store) == 1


def _ended_run_lease_in_a_session_of_its_own(store: _Store) -> str:
    session_id = ended_run_leases._session(store.engine)
    ended_run_leases._hold(store.engine, session_id, owner=_OWNER)
    return session_id


def _is_released(store: _Store, session_id: str) -> bool:
    with store.engine.connect() as connection:
        return bool(
            connection.exec_driver_sql(
                "SELECT released_at IS NOT NULL FROM session_operation_fences WHERE session_id = ?", (session_id,)
            ).scalar_one()
        )


def _left_lines(logs: list[Any]) -> list[tuple[str, str, str]]:
    lines = [entry for entry in logs if entry["event"] == "session_operation.ended_run_lease_left"]
    assert all(entry["operator_action"] for entry in lines)
    return [(entry["log_level"], entry["session_id"], entry["error_type"]) for entry in lines]


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(ended_run_leases.DAMAGED_DEADLINES))
async def test_the_pass_leaves_a_row_the_store_answers_with_an_error_releases_the_others_and_says_so_once(
    store: _Store, execution_fixture: ExecutionTestCustody, damage: str
) -> None:
    """A damaged record holds its own session only: the pass leaves it, names it once, and is no failure of the server."""
    cause = ended_run_leases.DAMAGED_DEADLINES[damage][1]
    async with _registry(execution_fixture) as registry:
        damaged, other, third = (_ended_run_lease_in_a_session_of_its_own(store) for _ in range(3))
        ended_run_leases.damage_the_record(store.engine, damaged, damage)
        with capture_logs() as logs:
            try:
                released = await _pass_releases(registry, store)
            except (ValueError, TypeError, OperationalError) as error:
                pytest.fail(
                    f"one damaged row ended the pass: {error!r}; released beside it: {[_is_released(store, other), _is_released(store, third)]}"
                )
            assert released == 2
            # The damage is still there at the next pass.
            assert await _pass_releases(registry, store) == 0
        assert _left_lines(logs) == [("error", damaged, cause)]
        assert [_is_released(store, session_id) for session_id in (damaged, other, third)] == [False, True, True]
        assert registry.ended_run_lease_was_left(damaged) and not registry.ended_run_lease_was_left(other)
        assert registry._failures == [] and not _recovery_requested(registry)

        # A pass that gets no answer for that row ends as every pass without an answer; what is known of the row stays.
        actual = store.authority._locked_transaction

        @contextmanager
        def no_answer_for_the_damaged_one(session_id: str) -> Iterator[Connection]:
            if session_id == damaged:
                raise _no_answer()
            with actual(session_id) as connection:
                yield connection

        store.authority._locked_transaction = no_answer_for_the_damaged_one
        try:
            with capture_logs() as logs, pytest.raises(OperationalError):
                await _pass_releases(registry, store)
        finally:
            store.authority._locked_transaction = actual
        assert _left_lines(logs) == []
        assert registry.ended_run_lease_was_left(damaged)

        # The record is repaired by hand: the next pass releases it and forgets the session.
        with store.engine.begin() as connection:
            connection.execute(
                update(session_operation_fences_table)
                .where(session_operation_fences_table.c.session_id == damaged)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(hours=1))
            )
        with capture_logs() as logs:
            assert await _pass_releases(registry, store) == 1
        assert _left_lines(logs) == []
        assert _is_released(store, damaged) and not registry.ended_run_lease_was_left(damaged)
        assert registry._failures == [] and not _recovery_requested(registry)


@pytest.mark.asyncio
async def test_a_row_the_pass_had_to_leave_is_known_until_it_is_seen_released_and_is_said_once(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    """The pass's own start may take the lapsed row for the length of a lease. A pass that then has nothing to leave forgets nothing."""
    async with _registry(execution_fixture) as registry:
        refused = _ended_run_lease_in_a_session_of_its_own(store)
        ended_run_leases._refuse_the_release_of(store.engine, refused, how="refused")
        with capture_logs() as logs:
            assert await _pass_releases(registry, store) == 0
            # Taken again by this server: an unreleased run lease that has not run out, which no pass has to leave.
            ended_run_leases._hold(store.engine, refused, owner=_OWNER, ran_out=False)
            assert await _pass_releases(registry, store) == 0
            assert registry.ended_run_lease_was_left(refused)
            # It ran out, and its release is refused as before.
            ended_run_leases._hold(store.engine, refused, owner=_OWNER)
            assert await _pass_releases(registry, store) == 0
        assert _left_lines(logs) == [("error", refused, "IntegrityError")]
        assert registry.ended_run_lease_was_left(refused)

        # The row is no run lease of this server any more: the session is forgotten, and a later refusal is said again.
        ended_run_leases._hold(store.engine, refused, owner=_OWNER, kind=SessionOperationKind.COMPOSE)
        assert await _pass_releases(registry, store) == 0
        assert not registry.ended_run_lease_was_left(refused)
        ended_run_leases._hold(store.engine, refused, owner=_OWNER)
        with capture_logs() as logs:
            assert await _pass_releases(registry, store) == 0
        assert _left_lines(logs) == [("error", refused, "IntegrityError")]
        assert registry._failures == [] and not _recovery_requested(registry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "own_fault", [TypeError("our own"), ValueError("our own"), RuntimeError("our own")], ids=lambda fault: type(fault).__name__
)
async def test_a_fault_of_this_process_at_one_row_ends_the_pass_and_is_not_taken_for_that_rows_damage(
    store: _Store, execution_fixture: ExecutionTestCustody, own_fault: Exception
) -> None:
    """Only the store's word about a row leaves the row. A fault of our own code is never looked away as one session's damage."""
    async with _registry(execution_fixture) as registry:
        session_id = _ended_run_lease_in_a_session_of_its_own(store)
        actual = store.authority._locked_transaction

        @contextmanager
        def faulty(locked_session_id: str) -> Iterator[Connection]:
            if locked_session_id == session_id:
                raise own_fault
            with actual(locked_session_id) as connection:
                yield connection

        store.authority._locked_transaction = faulty
        try:
            with capture_logs() as logs, pytest.raises(type(own_fault)) as raised:
                await _pass_releases(registry, store)
        finally:
            store.authority._locked_transaction = actual
        assert raised.value is own_fault
        assert _left_lines(logs) == [] and not registry.ended_run_lease_was_left(session_id)
        assert not _is_released(store, session_id)


def _damaged_record_lines(logs: list[Any]) -> list[tuple[str, str, str]]:
    lines = [entry for entry in logs if entry["event"] == "session_operation.lease_record_damaged"]
    assert all(entry["operator_action"] and "operation_id" not in entry for entry in lines)
    return [(entry["log_level"], entry["session_id"], entry["error_type"]) for entry in lines]


async def _a_start_in_another_session_is_served(
    custody: ExecutionTestCustody, registry: ExecutionLeaseReleaseRegistry, store: _Store
) -> None:
    other = ended_run_leases._session(store.engine)
    served = await custody.acquire(registry, store.authority, session_id=UUID(other), owner_instance_id=_OWNER, lease_seconds=30)
    await served.close()
    assert str(served.disposition) == "released"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(ended_run_leases.DAMAGED_RECORDS))
async def test_a_start_in_a_session_whose_lease_record_cannot_be_read_fails_alone_and_at_once(
    store: _Store, execution_fixture: ExecutionTestCustody, damage: str
) -> None:
    """Nobody holds that session, so nothing is waited for: one try, the damage as the answer, said once, and the server goes on."""
    cause = ended_run_leases.DAMAGED_RECORDS[damage][1]
    async with _registry(execution_fixture) as registry:
        ended_run_leases.damage_the_record(store.engine, str(store.session_id), damage)
        with capture_logs() as logs:
            for _ in range(2):
                began = time.monotonic()
                try:
                    await _start(execution_fixture, registry, store)
                except SessionOperationRecordDamagedError as refused:
                    assert refused.error_type == cause
                except BaseException as error:
                    await _the_loop_has_run()
                    pytest.fail(
                        f"the start ended with {[type(leaf).__name__ for leaf in execution_custody._leaves(error)]}; "
                        f"recovery requested: {_recovery_requested(registry)}"
                    )
                else:
                    pytest.fail("a start was served although the session's lease record cannot be read")
                # The bounded wait of a start is for a statement without an answer. This one was answered.
                assert time.monotonic() - began < 2.0
                await _the_loop_has_run()
        assert store.tries["acquire"] == 2, "a start was sent again for a record that is damaged"
        assert _damaged_record_lines(logs) == [("warning", str(store.session_id), cause)]
        assert registry._failures == [] and not _recovery_requested(registry)
        registry.observe_ready()
        assert not registry.has_pending_physical_owners()
        await _a_start_in_another_session_is_served(execution_fixture, registry, store)


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(ended_run_leases.DAMAGED_RECORDS))
async def test_a_close_in_a_session_whose_lease_record_cannot_be_read_gives_up_that_lease_only(
    store: _Store, execution_fixture: ExecutionTestCustody, damage: str
) -> None:
    """The record was damaged under a lease. Its close releases nothing, says so once, and is no failure of the server."""
    cause = ended_run_leases.DAMAGED_RECORDS[damage][1]
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        ended_run_leases.damage_the_record(store.engine, str(store.session_id), damage)
        with capture_logs() as logs:
            began = time.monotonic()
            try:
                await lease.close()
            except BaseException as error:
                await _the_loop_has_run()
                pytest.fail(
                    f"the close ended with {[type(leaf).__name__ for leaf in execution_custody._leaves(error)]}; "
                    f"recovery requested: {_recovery_requested(registry)}"
                )
            assert time.monotonic() - began < 2.0
            await _the_loop_has_run()
        assert store.tries["release"] == 1, "a release was sent again for a record that is damaged"
        assert str(lease.disposition) == "given_up"
        assert _damaged_record_lines(logs) == [("warning", str(store.session_id), cause)]
        assert registry._failures == [] and not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()
        await _a_start_in_another_session_is_served(execution_fixture, registry, store)


@pytest.mark.asyncio
@pytest.mark.parametrize("before_the_close", ["still damaged", "repaired", "a store that answers nobody", "a successor"])
@pytest.mark.parametrize("damage", ["a text that is no time", "a token that is no UTF-8"])
async def test_a_renewal_that_finds_its_lease_record_damaged_loses_that_lease_only(
    store: _Store, execution_fixture: ExecutionTestCustody, damage: str, before_the_close: str
) -> None:
    """The renewal meets the damage while the run works. That ends this run's lease, whatever its close then meets, and never the server."""
    cause = ended_run_leases.DAMAGED_RECORDS[damage][1]
    async with _registry(execution_fixture) as registry:
        # Renewed each second.
        lease = await _start(execution_fixture, registry, store, lease_seconds=3)
        with store.engine.connect() as connection:
            written = dict(connection.execute(select(session_operation_fences_table)).mappings().one())
        work = lease.create_task(asyncio.sleep(3600))
        with capture_logs() as logs:
            ended_run_leases.damage_the_record(store.engine, str(store.session_id), damage)
            loss = await lease.wait_until_lost()
            assert isinstance(loss, SessionOperationRecordDamagedError)
            if before_the_close == "a store that answers nobody":
                store.answers_nobody = True
            elif before_the_close != "still damaged":
                if before_the_close == "a successor":
                    written["operation_epoch"] += 1
                with store.engine.begin() as connection:
                    connection.execute(update(session_operation_fences_table).values(written))
            await lease.close()
            store.answers_nobody = False
            await _the_loop_has_run()
        assert work.cancelled()
        assert str(lease.disposition) == "lost"
        assert registry._failures == [] and not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()
        assert _damaged_record_lines(logs) == [("warning", str(store.session_id), cause)]
        await _a_start_in_another_session_is_served(execution_fixture, registry, store)


@pytest.mark.asyncio
async def test_a_whole_recovery_pass_goes_on_to_its_candidates_past_a_row_the_store_answers_with_an_error(
    store: _Store, execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step is the head of the pass: what it leaves must not keep the pass from the runs that wait for it."""
    from elspeth.web.execution.recovery import RunRecoveryCoordinator

    async with _registry(execution_fixture) as registry:
        damaged, other = (_ended_run_lease_in_a_session_of_its_own(store) for _ in range(2))
        ended_run_leases.damage_the_record(store.engine, damaged)

        class Sessions(recovery_coordinator._Candidates):
            session_operation_authority = store.authority
            session_operation_owner_instance_id = _OWNER

        class Execution(recovery_coordinator._LiveRuns):
            async def release_ended_run_leases(self, authority: Any, *, owner_instance_id: str) -> int:
                return await release_ended_run_leases(
                    registry, authority, owner_instance_id=owner_instance_id, live_run_ids=self.get_live_run_ids()
                )

        waiting = SimpleNamespace(id=uuid4())
        coordinator = RunRecoveryCoordinator(Sessions([waiting]), Execution(), None, landscape_url="sqlite://", create_tables=False)
        recovered: list[UUID] = []

        async def recover_candidate(candidate: Any, *, early: bool) -> None:
            recovered.append(candidate.id)

        monkeypatch.setattr(coordinator, "_recover_candidate", recover_candidate)
        for _ in range(2):
            try:
                undecided = await coordinator.recover()
            except ValueError as error:
                pytest.fail(f"one damaged row ended the whole pass before its candidates: {error!r}")
            assert undecided == frozenset()
        assert recovered == [waiting.id, waiting.id]
        assert [_is_released(store, damaged), _is_released(store, other)] == [False, True]
        assert registry._failures == [] and not _recovery_requested(registry)


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", sorted(ended_run_leases.DAMAGED_RECORDS))
async def test_the_pass_sets_a_waiting_run_aside_whose_sessions_lease_record_cannot_be_read_and_says_so_once(
    store: _Store, execution_fixture: ExecutionTestCustody, damage: str
) -> None:
    """The pass takes a candidate's lease itself, with its own function: a damaged record there is that run's alone, at start-up and later."""
    from elspeth.web.execution.recovery import RunRecoveryCoordinator

    cause = ended_run_leases.DAMAGED_RECORDS[damage][1]
    async with _registry(execution_fixture) as registry:
        ended_run_leases.damage_the_record(store.engine, str(store.session_id), damage)

        class Sessions(recovery_coordinator._Candidates):
            session_operation_authority = store.authority
            session_operation_owner_instance_id = _OWNER
            session_operation_lease_seconds = 30

        told: list[Any] = []

        class Execution(recovery_coordinator._LiveRuns):
            execution_lease_release_registry = registry

            def set_damaged_runs(self, damaged_runs: Any) -> None:
                told.append(dict(damaged_runs))

        waiting = SimpleNamespace(id=uuid4(), session_id=store.session_id)
        coordinator = RunRecoveryCoordinator(Sessions([waiting]), Execution(), None, landscape_url="sqlite://", create_tables=False)
        with capture_logs() as logs:
            for early in (True, False):
                try:
                    await coordinator._recover_candidate(waiting, early=early)
                except BaseException as error:
                    await _the_loop_has_run()
                    pytest.fail(
                        f"the candidate ended the pass with {[type(leaf).__name__ for leaf in execution_custody._leaves(error)]}; "
                        f"recovery requested: {_recovery_requested(registry)}"
                    )
                await _the_loop_has_run()
        assert store.tries["acquire"] == 2
        assert _damaged_record_lines(logs) == [("warning", str(store.session_id), cause)]
        # The service is told, so that the session's user reads of the damage.
        assert told == [{str(waiting.id): cause}]
        assert registry._failures == [] and not _recovery_requested(registry)
        registry.observe_ready()
        assert not registry.has_pending_physical_owners()
        await _a_start_in_another_session_is_served(execution_fixture, registry, store)


@pytest.mark.asyncio
async def test_the_pass_takes_only_the_applications_own_registry_and_authority(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        stand_in: Any = object()
        with pytest.raises(AuditIntegrityError):
            await release_ended_run_leases(registry, stand_in, owner_instance_id=_OWNER, live_run_ids=frozenset())
        with pytest.raises(AuditIntegrityError):
            await release_ended_run_leases(stand_in, store.authority, owner_instance_id=_OWNER, live_run_ids=frozenset())


@pytest.mark.asyncio
async def test_the_service_keeps_from_the_pass_what_its_own_process_still_holds(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    """The step as the recovery pass asks the execution service for it: an open obligation holds a lease, and so does a live worker."""
    service, _, _ = _execution_service(asyncio.get_running_loop(), execution_fixture)
    registry = service.execution_lease_release_registry

    def step() -> Awaitable[int]:
        return service.release_ended_run_leases(store.authority, owner_instance_id=_OWNER)

    lease = await _start(execution_fixture, registry, store, lease_seconds=1)
    try:
        # Nothing runs on the loop while the lease runs out, its renewal included.
        time.sleep(1.3)
        assert await step() == 0
    finally:
        # Closed whatever the step did: an open lease would keep the fixture's cleanup waiting.
        await close_execute_lease_before_transfer(lease)
    await _the_loop_has_run()
    assert str(lease.disposition) == "lost" and not registry.has_pending_physical_owners()
    held = store.fence()
    assert held["released_at"] is None

    # No obligation is open any more, and a worker of this process still works on a run of the session.
    state_id, run_id, now = str(uuid4()), str(uuid4()), datetime.now(UTC)
    with store.engine.begin() as connection:
        connection.execute(
            insert(composition_states_table).values(
                id=state_id, session_id=str(store.session_id), version=1, is_valid=True, provenance="session_seed", created_at=now
            )
        )
        connection.execute(
            insert(runs_table).values(
                id=run_id,
                session_id=str(store.session_id),
                state_id=state_id,
                status="running",
                started_at=now,
                rows_processed=0,
                rows_failed=0,
            )
        )
    with service._shutdown_events_lock:
        service._shutdown_events[run_id] = threading.Event()
    assert service.get_live_run_ids() == frozenset({run_id})
    assert await step() == 0
    assert store.fence() == held

    with service._shutdown_events_lock:
        del service._shutdown_events[run_id]
    assert await step() == 1
    assert {**store.fence(), "released_at": None} == dict(held)
    assert registry._failures == [] and not _recovery_requested(registry)


@pytest.mark.asyncio
async def test_a_given_up_lease_is_reported_with_its_session_and_once_a_minute_for_each(
    store: _Store, execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store that can be read and refuses its writes gives up every start; no other session hides behind the first."""
    first, other = store.session_id, uuid4()
    with store.engine.begin() as connection:
        _make_session(connection, session_id=str(other))
        seed_session_operation_fence(connection, other, owner_instance_id="seed")

    async def give_up(session_id: UUID) -> None:
        store.session_id = session_id
        with pytest.raises(OperationalError):
            await _start(execution_fixture, registry, store, lease_seconds=2)

    async with _registry(execution_fixture) as registry:
        store.refused["acquire"] = 10_000
        with capture_logs() as logs:
            for session_id in (first, first, other):
                await give_up(session_id)
            # The minute is over for the first session.
            monkeypatch.setattr(lifecycle, "_GIVEN_UP_REPORT_SECONDS", 0.0)
            await give_up(first)
            monkeypatch.setattr(lifecycle, "_GIVEN_UP_REPORT_SECONDS", 60.0)
            await give_up(first)
            monkeypatch.setattr(lifecycle, "_GIVEN_UP_REPORT_SECONDS", 0.0)
            await give_up(other)
        reports = [entry for entry in logs if entry["event"] == "session_operation.execution_lease_given_up"]
        assert [(entry["log_level"], entry["at"], entry["session_id"], entry["given_up_since_last_report"]) for entry in reports] == [
            ("error", "start", str(first), 1),
            ("error", "start", str(other), 1),
            ("error", "start", str(first), 2),
            # Given up within its minute, and said once that is over and another session reports.
            ("error", "earlier", str(first), 1),
            ("error", "start", str(other), 1),
        ]
        assert registry._given_up_reports.keys() == {other}
        assert registry._failures == [] and not _recovery_requested(registry)


@pytest.mark.asyncio
async def test_a_sessions_given_up_leases_are_all_counted_when_another_session_reports_first(
    execution_fixture: ExecutionTestCustody,
) -> None:
    """A session's minute is over and another one reports: what the first still has to say is said then, and its entry goes."""
    first, other = uuid4(), uuid4()
    async with _registry(execution_fixture) as registry:
        told = [
            registry.take_given_up_report(session_id, now, every_seconds=60.0)
            for session_id, now in (
                (first, 0.0),
                (first, 10.0),
                (other, 61.0),
                (first, 62.0),
                (first, 63.0),
                (first, 122.0),
                (other, 300.0),
            )
        ]
        assert told == [{first: 1}, {}, {first: 1, other: 1}, {first: 1}, {}, {first: 2}, {other: 1}]
        # Nothing stays of a session whose minute is over.
        assert registry._given_up_reports.keys() == {other}


# ---- no free worker -----------------------------------------------------------------------------


@asynccontextmanager
async def _a_full_worker_pool() -> AsyncIterator[threading.Event]:
    """Every place of the shared pool is taken until the event that is yielded is set."""
    free = threading.Event()
    held = [asyncio.create_task(async_workers.run_sync_in_worker(free.wait, 60)) for _ in range(async_workers.ADMISSION_CAPACITY)]
    try:
        async with asyncio.timeout(10):
            while async_workers.outstanding_admissions() < async_workers.ADMISSION_CAPACITY:
                await asyncio.sleep(0.01)
        yield free
    finally:
        free.set()
        await asyncio.gather(*held, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_close_that_finds_no_free_worker_for_two_seconds_still_releases(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        async with _a_full_worker_pool() as free:
            closing = asyncio.create_task(lease.close())
            await asyncio.sleep(2.0)
            waited = not closing.done()
            free.set()
            try:
                await closing
            except BaseException as error:
                await _the_loop_has_run()
                pytest.fail(
                    f"the close did not release after two seconds without a free worker ({type(error).__name__}); "
                    f"recovery requested: {_recovery_requested(registry)}"
                )
        assert waited
        await _the_loop_has_run()
        assert registry._failures == [] and not _recovery_requested(registry)
        assert str(lease.disposition) == "released"
        assert store.fence()["released_at"] is not None
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_close_that_finds_no_free_worker_until_its_lease_ends_gives_up_that_lease_only(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=3)
        async with _a_full_worker_pool():
            try:
                await lease.close()
            except BaseException as error:
                await _the_loop_has_run()
                pytest.fail(
                    f"the close raised without a free worker ({type(error).__name__}); recovery requested: {_recovery_requested(registry)}"
                )
            await _the_loop_has_run()
            assert registry._failures == [] and not _recovery_requested(registry)
            assert str(lease.disposition) == "given_up"
            assert store.tries["release"] == 0
            assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_start_that_finds_no_free_worker_is_refused_to_its_caller_only(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    """Control: the caller gets the refusal after the ordinary wait, and nothing else happens."""
    async with _registry(execution_fixture) as registry:
        async with _a_full_worker_pool():
            with pytest.raises(async_workers.AsyncWorkerAdmissionTimeoutError):
                await _start(execution_fixture, registry, store)
        await _the_loop_has_run()
        assert store.tries["acquire"] == 0
        assert registry._failures == [] and not _recovery_requested(registry)
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_starts_that_wait_for_an_answer_give_their_workers_to_other_work(
    tmp_path: Path, execution_fixture: ExecutionTestCustody
) -> None:
    """Every worker thread is held by a start that tries again. Other work that then arrives is served at once."""
    stores: list[_Store] = []
    try:
        for number in range(async_workers.MAX_WORKERS):
            (tmp_path / str(number)).mkdir()
            waiting_store = _Store(tmp_path / str(number))
            waiting_store.refused["acquire"] = 10_000
            stores.append(waiting_store)
        async with _registry(execution_fixture) as registry:
            starts = [asyncio.create_task(_start(execution_fixture, registry, waiting)) for waiting in stores]
            async with asyncio.timeout(20):
                while not all(waiting.tries["acquire"] >= 1 for waiting in stores):
                    if any(start.done() for start in starts):
                        pytest.fail("a start was given up after its first refused statement")
                    await asyncio.sleep(0.01)
            asked_at = time.monotonic()
            assert await async_workers.run_sync_in_worker(lambda: "served") == "served"
            assert time.monotonic() - asked_at < 5.0
            outcomes = await asyncio.gather(*starts, return_exceptions=True)
            await _the_loop_has_run()
            assert all(type(outcome) is OperationalError for outcome in outcomes), outcomes
            assert registry._failures == [] and not _recovery_requested(registry)
            assert not registry.has_pending_physical_owners()
    finally:
        for made in stores:
            made.engine.dispose()


# ---- the server stops while a statement is tried again ------------------------------------------


def _witness_all(custody: ExecutionTestCustody, registry: ExecutionLeaseReleaseRegistry) -> None:
    for failure in registry._failures:
        for leaf in execution_custody._leaves(failure):
            custody.witness_cleanup_original(leaf)


async def _tried_again(store: _Store, verb: str, waiting: asyncio.Task[Any], registry: ExecutionLeaseReleaseRegistry) -> None:
    async with asyncio.timeout(60):
        while store.tries[verb] < 2:
            if waiting.done():
                await _the_loop_has_run()
                pytest.fail(
                    f"the {verb} was given up after its first refused statement; recovery requested: {_recovery_requested(registry)}"
                )
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_stop_ends_the_tries_of_a_start_at_once(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    async with _registry(execution_fixture) as registry:
        store.refused["acquire"] = 10_000
        starting = asyncio.create_task(_start(execution_fixture, registry, store))
        await _tried_again(store, "acquire", starting, registry)
        registry.recovery.begin_shutdown()
        asked_at = time.monotonic()
        with pytest.raises(OperationalError) as raised:
            await starting
        assert time.monotonic() - asked_at < 3.0
        await _the_loop_has_run()
        # No look at the store while the server stops: the start's error is recorded as it is.
        assert [failure for failure in registry._failures if failure is raised.value] == [raised.value]
        _witness_all(execution_fixture, registry)
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_stop_ends_the_tries_of_a_close_at_once(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        store.refused["release"] = 10_000
        closing = asyncio.create_task(lease.close())
        await _tried_again(store, "release", closing, registry)
        registry.recovery.begin_shutdown()
        asked_at = time.monotonic()
        with pytest.raises(OperationalError) as raised:
            await closing
        assert time.monotonic() - asked_at < 3.0
        await _the_loop_has_run()
        assert raised.value in store.planted
        assert [failure for failure in registry._failures if failure is raised.value] == [raised.value]
        _witness_all(execution_fixture, registry)
        assert str(lease.disposition) == "unknown"
        assert not registry.has_pending_physical_owners()


async def _stopped_in_the_pause_after(
    store: _Store, verb: str, waiting: asyncio.Task[Any], registry: ExecutionLeaseReleaseRegistry
) -> None:
    """The first statement got no answer, and the server stops while the second one waits to be sent."""
    draining = registry.recovery.instance_draining
    pauses, wait = threading.Event(), draining.wait

    def pausing(seconds: float | None = None) -> bool:
        pauses.set()
        return wait(seconds)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(draining, "wait", pausing)
        async with asyncio.timeout(60):
            while not pauses.is_set():
                assert not waiting.done()
                await asyncio.sleep(0.01)
    assert len(store.planted) == 1
    assert store.tries[verb] == 1
    registry.recovery.begin_shutdown()


@pytest.mark.asyncio
async def test_a_stop_in_the_pause_after_a_refused_release_sends_it_once_more_and_is_no_fault(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        store.refused["release"] = 1
        closing = asyncio.create_task(lease.close())
        await _stopped_in_the_pause_after(store, "release", closing, registry)
        await closing
        await _the_loop_has_run()
        assert store.tries["release"] == 2
        assert store.fence()["released_at"] is not None
        assert registry._failures == []
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_stop_in_the_pause_after_a_refused_start_sends_it_once_more_and_is_no_fault(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        store.refused["acquire"] = 1
        starting = asyncio.create_task(_start(execution_fixture, registry, store))
        await _stopped_in_the_pause_after(store, "acquire", starting, registry)
        lease = await starting
        await lease.close()
        await _the_loop_has_run()
        assert (store.tries["acquire"], store.tries["release"]) == (2, 1)
        assert store.fence()["released_at"] is not None
        assert registry._failures == []
        assert not registry.has_pending_physical_owners()


@pytest.mark.asyncio
async def test_a_stopping_server_sends_a_statement_that_gets_no_answer_no_third_time(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        store.refused["release"] = 2
        closing = asyncio.create_task(lease.close())
        await _stopped_in_the_pause_after(store, "release", closing, registry)
        with pytest.raises(OperationalError):
            await closing
        await _the_loop_has_run()
        assert store.tries["release"] == 2
        _witness_all(execution_fixture, registry)
        assert not registry.has_pending_physical_owners()


# ---- the end of the registry's join -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_join_ends_when_a_failure_is_recorded_and_nobody_works_on_what_is_left(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    async with _registry(execution_fixture) as registry:
        # Admitted and never started: no statement, no task and no worker belongs to this entry.
        registry.admit(store.authority, session_id=store.session_id, owner_instance_id=_OWNER, lease_seconds=30)
        joining = asyncio.create_task(registry.join_all())
        try:
            await asyncio.sleep(0.3)
            # Without a recorded failure the join waits, as before: an owner may still come.
            assert not joining.done()
            recorded = RuntimeError("a recorded failure")
            registry.record_failure(recorded)
            await asyncio.wait({joining}, timeout=60)
            assert joining.done(), "the join waits for an entry that no owner works on"
            ended_with = joining.exception()
            assert isinstance(ended_with, BaseExceptionGroup)
            leaves = execution_custody._leaves(ended_with)
            assert recorded in leaves
            (unsettled,) = [leaf for leaf in leaves if leaf is not recorded]
            assert type(unsettled) is AuditIntegrityError and "1 unsettled" in str(unsettled)
        finally:
            # A join that did not end cannot be cancelled either: what it waits for is taken away.
            registry._pending.clear()
            await asyncio.wait({joining}, timeout=5)
            _witness_all(execution_fixture, registry)
            execution_fixture.registries.remove(registry)


@pytest.mark.asyncio
async def test_the_join_waits_for_an_entry_that_an_owner_still_works_on(store: _Store, execution_fixture: ExecutionTestCustody) -> None:
    """Control: a recorded failure does not end the join while a lease of the registry is still held."""
    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store)
        recorded = RuntimeError("a recorded failure")
        registry.record_failure(recorded)
        joining = asyncio.create_task(registry.join_all())
        await asyncio.sleep(0.5)
        assert not joining.done()
        await lease.close()
        await asyncio.wait({joining}, timeout=60)
        assert joining.done() and joining.exception() is recorded
        _witness_all(execution_fixture, registry)


# ---- a running pipeline that waits for the store ------------------------------------------------


@pytest.mark.asyncio
async def test_a_stop_ends_one_runs_wait_for_the_store_and_leaves_the_other_run_alone(
    tmp_path: Path, execution_fixture: ExecutionTestCustody
) -> None:
    from elspeth.web.coordination.lifecycle import SessionStoreWaitEnded

    (tmp_path / "waiting").mkdir()
    (tmp_path / "served").mkdir()
    waiting_store, served_store = _Store(tmp_path / "waiting"), _Store(tmp_path / "served")
    answers = threading.Event()

    def unanswered() -> str:
        if answers.is_set():
            return "answered late"
        raise _no_answer()

    try:
        async with _registry(execution_fixture) as registry:
            waiting_lease = await _start(execution_fixture, registry, waiting_store)
            served_lease = await _start(execution_fixture, registry, served_store)
            waiting = asyncio.create_task(asyncio.to_thread(waiting_lease.until_answered, unanswered))
            try:
                await asyncio.sleep(1.2)
                assert not waiting.done(), "the wait ended before the server stopped"
                registry.recovery.begin_shutdown()
                await asyncio.wait({waiting}, timeout=3)
                ended = waiting.done()
            finally:
                answers.set()
                await asyncio.wait({waiting}, timeout=10)
            assert ended, "the worker still waits for the store although its server stops"
            assert type(waiting.exception()) is SessionStoreWaitEnded
            # From then on that run's worker is refused, also when the store is back.
            with pytest.raises(SessionStoreWaitEnded):
                await asyncio.to_thread(waiting_lease.until_answered, unanswered)
            # The other run's store answers: its statements go on to the end of its own work.
            assert await asyncio.to_thread(served_lease.until_answered, lambda: "answered") == "answered"
            await waiting_lease.close()
            await served_lease.close()
            assert registry._failures == []
    finally:
        waiting_store.engine.dispose()
        served_store.engine.dispose()


# ---- a recovery visit whose close fails too -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_visit_that_failed_and_whose_close_is_given_up_raises_the_visits_own_error_only(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    from elspeth.web.execution.recovery import is_retryable_recovery_failure
    from elspeth.web.execution.service import close_execute_lease_before_transfer

    async with _registry(execution_fixture) as registry:
        lease = await _start(execution_fixture, registry, store, lease_seconds=3)
        store.refused["release"] = 10_000
        visit_error = _no_answer()
        try:
            # As the visit does it: the close runs while the visit's error is on its way out.
            try:
                raise visit_error
            finally:
                await close_execute_lease_before_transfer(lease, primary=visit_error)
        except BaseException as raised:
            await _the_loop_has_run()
            assert raised is visit_error, f"the close put its own error beside the visit's: {raised!r}"
            assert is_retryable_recovery_failure(raised, store.engine)
        assert registry._failures == [] and not _recovery_requested(registry)
        assert str(lease.disposition) == "given_up"
        assert not registry.has_pending_physical_owners()


async def _a_visit_and_its_close_that_no_statement_answers(
    store: _Store, custody: ExecutionTestCustody
) -> tuple[BaseException, BaseException, bool, list[BaseException]]:
    """The visit's error, what its close raised, whether the registry still holds the entry, and what it recorded."""
    from elspeth.web.execution.service import close_execute_lease_before_transfer

    async with _registry(custody) as registry:
        lease = await _start(custody, registry, store, lease_seconds=3)
        store.answers_nobody = True
        visit_error = _no_answer()
        try:
            # As the visit does it: the close runs while the visit's error is on its way out.
            with pytest.raises(BaseException) as raised:
                try:
                    raise visit_error
                finally:
                    await close_execute_lease_before_transfer(lease, primary=visit_error)
            await _the_loop_has_run()
        finally:
            store.answers_nobody = False
        recorded = list(registry._failures)
        _witness_all(custody, registry)
        return visit_error, raised.value, registry.has_pending_physical_owners(), recorded


@pytest.mark.asyncio
async def test_a_visit_and_its_close_that_no_statement_answers_raise_the_visits_own_error_only(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    """The look at the store gets no answer either: the lease is given up, and the close puts no error beside the visit's."""
    visit_error, raised, entries_left, recorded = await _a_visit_and_its_close_that_no_statement_answers(store, execution_fixture)
    assert raised is visit_error, f"the close put its own error beside the visit's: {raised!r}"
    assert recorded == []
    assert not entries_left


@pytest.mark.asyncio
async def test_a_visit_and_its_close_that_both_get_no_answer_are_put_off_by_the_recovery_pass(
    store: _Store, execution_fixture: ExecutionTestCustody
) -> None:
    from elspeth.web.execution.recovery import is_retryable_recovery_failure

    _visit_error, raised, _entries_left, _recorded = await _a_visit_and_its_close_that_no_statement_answers(store, execution_fixture)
    assert is_retryable_recovery_failure(raised, store.engine), "a visit and its close that both got no answer are not put off"
