"""A run asks its session store many things while it works. Each waits while the store gives no answer.

Between the moment a run may write its output and the moment it has ended, no
statement to the session store may go around ``until_answered``: one that did
would end a healthy run as failed whenever the store is away for a few seconds.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

import pytest
import structlog
from sqlalchemy import Engine, create_engine, delete, event, select
from sqlalchemy.exc import DatabaseError

from elspeth.contracts.chat_parts import ChatMessage
from elspeth.core.landscape.schema import sink_effects_table
from elspeth.engine.orchestrator.authority_guard import CallerAuthorityGuard
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient
from elspeth.plugins.sinks import _local_file_effects
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import service as service_module
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.models import blob_run_links_table, blobs_table, session_operation_fences_table
from elspeth.web.sessions.service import SessionServiceImpl
from tests.fixtures.landscape import expire_sink_effect_lease
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_execute_terminal_write_held import _bounded, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import (
    _audit_path,
    _coordinator,
    _let_the_seat_lapse,
    _output_ids,
    _page_record,
    _started_run_whose_input_is_read,
)
from tests.unit.plugins.clients.test_audited_llm_client import FakeOpenAIClient, provider_response
from tests.unit.web.blobs.test_service import reserve_output_blob


@pytest.fixture(autouse=True)
def _wait_out_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held, "_BOUND_SECONDS", 75.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 170.0)


class _Access(NamedTuple):
    part: str
    waits: bool
    thread: str
    where: str
    verb: str


#: What the current thread or task does for a run; carried into every thread and task that it starts.
_part_of_the_run: ContextVar[str | None] = ContextVar("part_of_the_run", default=None)
_waits: ContextVar[bool] = ContextVar("waits_for_the_store", default=False)
_asked_by: ContextVar[str] = ContextVar("asked_by", default="")


def _callers() -> str:
    names: list[str] = []
    frame = sys._getframe(1)
    while frame is not None:
        if "/elspeth/web/" in frame.f_code.co_filename and "/coordination/" not in frame.f_code.co_filename:
            names.append(frame.f_code.co_qualname)
        frame = frame.f_back
    return " < ".join(names[:4])


class _SessionStoreAccesses:
    """Every statement one run sends to the session store, from any thread, and whether it waits for an answer."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.seen: list[_Access] = []
        real_submit = ThreadPoolExecutor.submit
        real_wait = SessionOperationLease.until_answered
        real_run = ExecutionServiceImpl._run_pipeline
        real_bridge = service_module._run_on_loop
        real_admission = BlobServiceImpl.run_output_write_admission

        def submit(pool: ThreadPoolExecutor, call: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
            return real_submit(pool, copy_context().run, call, *args, **kwargs)

        def until_answered(lease: SessionOperationLease, statement: Callable[[], Any]) -> Any:
            def waited() -> Any:
                token = _waits.set(True)
                try:
                    return statement()
                finally:
                    _waits.reset(token)

            return real_wait(lease, waited)

        def run_pipeline(service: ExecutionServiceImpl, *args: Any, **kwargs: Any) -> Any:
            _part_of_the_run.set("before")
            return real_run(service, *args, **kwargs)

        def run_on_loop(*args: Any, **kwargs: Any) -> Any:
            token = _asked_by.set(_callers())
            try:
                return real_bridge(*args, **kwargs)
            finally:
                _asked_by.reset(token)

        @contextmanager
        def admission(blobs: BlobServiceImpl, *args: Any, **kwargs: Any) -> Iterator[None]:
            _part_of_the_run.set("working")
            try:
                with real_admission(blobs, *args, **kwargs):
                    yield
            finally:
                _part_of_the_run.set("after")

        monkeypatch.setattr(ThreadPoolExecutor, "submit", submit)
        monkeypatch.setattr(SessionOperationLease, "until_answered", until_answered)
        monkeypatch.setattr(ExecutionServiceImpl, "_run_pipeline", run_pipeline)
        monkeypatch.setattr(service_module, "_run_on_loop", run_on_loop)
        monkeypatch.setattr(BlobServiceImpl, "run_output_write_admission", admission)

    def _record(self, connection: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        part = _part_of_the_run.get()
        if part is None or not str(connection.engine.url.database).endswith("sessions.db"):
            return
        where = f"{_callers()} | {_asked_by.get()}" if _asked_by.get() else _callers()
        self.seen.append(_Access(part, _waits.get(), threading.current_thread().name, where, statement.split()[0].upper()))

    @contextmanager
    def recorded(self) -> Iterator[None]:
        event.listen(Engine, "before_cursor_execute", self._record)
        try:
            yield
        finally:
            event.remove(Engine, "before_cursor_execute", self._record)

    def places(self, part: str, *, waits: bool) -> Counter[str]:
        return Counter(access.where for access in self.seen if access.part == part and access.waits is waits)


def _one_model_call_for_each_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``passthrough`` step calls a model for its row on a plugin thread, through the product's own audited client."""
    real_process = PassThrough.process

    def call(ctx: Any) -> None:
        parent = LLMAuditParent.for_row(
            state_id=ctx.state_id, token_id=ctx.token.token_id, member_token=ctx.require_member_token(), work_item=ctx.require_work_item()
        )
        AuditedLLMClient(
            execution=ctx.landscape,
            run_id=ctx.run_id,
            telemetry_emit=ctx.telemetry_emit,
            underlying_client=FakeOpenAIClient(response=provider_response(content="ok")),
            llm_call_governance=ctx.llm_call_governance,
            **parent.client_kwargs(),
        ).chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])

    def process(transform: PassThrough, row: Any, ctx: Any) -> Any:
        with ThreadPoolExecutor(max_workers=1) as plugin_threads:
            plugin_threads.submit(call, ctx).result()
        return real_process(transform, row, ctx)

    monkeypatch.setattr(PassThrough, "process", process)


@pytest.mark.integration
@_bounded
async def test_a_working_run_asks_its_session_store_nothing_without_waiting_for_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run with model calls and a file output; the recorder is told by the statements around it that it sees both kinds."""
    accesses = _SessionStoreAccesses(monkeypatch)
    _one_model_call_for_each_row(monkeypatch)
    with accesses.recorded():
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event", through_a_transform=True) as run:
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: run.stored_terminal_events() != [])
            assert (run.audit_status(), run.stored_status(), sorted(_output_ids(run))) == ("completed", "completed", ["1", "2", "3"])
    for part in ("before", "working", "after"):
        for waits in (True, False):
            for where, count in sorted(accesses.places(part, waits=waits).items()):
                print(f"MEASURED {part}, {'waits' if waits else 'asked once'}, {count} statements: {where}")
    waited = " ".join(accesses.places("working", waits=True))
    for known in (
        "_admit_run_llm_call",
        "_settle_run_llm_call",
        "_append_run_event",
        "run_output_write_admission.<locals>._admit",
        "_reconcile_run_output_storage",
    ):
        assert known in waited, known
    assert accesses.places("before", waits=False) and accesses.places("after", waits=False)
    assert accesses.places("working", waits=False) == Counter()


class _StoreHeldAt:
    """Another connection takes the session store's write lock when the run comes to one place, and keeps it.

    ``place`` is the first look at the run's storage, the first reservation, or
    the last look after the engine returned. ``seconds`` of None holds the lock
    until ``let_go``.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, place: str, database: Path, *, seconds: float | None) -> None:
        self.held = threading.Event()
        self._database = database
        self._seconds = seconds
        self._holder: sqlite3.Connection | None = None
        reserved = threading.Event()
        real_admit = _local_file_effects._admit_local_file_storage
        real_reconcile = BlobServiceImpl._reconcile_run_output_storage

        def admit(target: Path, *, size_bytes: int | None = None) -> None:
            if place == "reservation":
                self._hold()
            reserved.set()
            real_admit(target, size_bytes=size_bytes)

        def reconcile(blobs: BlobServiceImpl, *args: Any, **kwargs: Any) -> None:
            if place == ("exit" if reserved.is_set() else "entry"):
                self._hold()
            real_reconcile(blobs, *args, **kwargs)

        monkeypatch.setattr(_local_file_effects, "_admit_local_file_storage", admit)
        monkeypatch.setattr(BlobServiceImpl, "_reconcile_run_output_storage", reconcile)

    def _hold(self) -> None:
        if self.held.is_set():
            return
        self._holder = sqlite3.connect(self._database, isolation_level=None, check_same_thread=False, timeout=30)
        self._holder.execute("BEGIN IMMEDIATE")
        self.held.set()
        if self._seconds is not None:
            threading.Timer(self._seconds, self.let_go).start()

    def let_go(self) -> None:
        assert self._holder is not None
        self._holder.close()


_FAILURE_LOGS = {"run_worker_failure_left_to_recovery", "run_worker_ended_early", "run_pipeline_failed"}


def _the_session_is_free(run: Any) -> bool:
    """The worker's lease was released, or the store had been away too long for that and it has run out."""
    fences = session_operation_fences_table
    with run.session_engine.connect() as connection:
        released = connection.execute(select(fences.c.released_at).where(fences.c.session_id == run.session_id)).scalar_one()
    return released is not None or run.lease_has_lapsed()


def _let_the_begun_output_writes_lapse(run: Any) -> None:
    """The time a begun output write stays its worker's own has passed; until then the next worker waits for it."""
    engine = create_engine(f"sqlite:///{_audit_path(run)}")
    try:
        with engine.connect() as connection:
            begun = (
                connection.execute(select(sink_effects_table.c.effect_id).where(sink_effects_table.c.lease_owner.is_not(None)))
                .scalars()
                .all()
            )
        for effect_id in begun:
            expire_sink_effect_lease(engine, effect_id, seconds_ago=1.0)
    finally:
        engine.dispose()


@pytest.mark.integration
@pytest.mark.parametrize("place", ["entry", "reservation", "exit"])
@_bounded
async def test_a_store_away_for_seven_seconds_at_a_runs_output_storage_costs_the_run_only_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """Seven seconds is longer than one busy limit, so the statement itself fails, and far shorter than the lease."""
    store = _StoreHeldAt(monkeypatch, place, tmp_path / "sessions.db", seconds=7.0)
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: run.stored_terminal_events() != [])
            ended = (run.audit_status(), run.stored_status(), run.stored_terminal_events(), sorted(_output_ids(run)))
    assert store.held.is_set()
    assert ended == ("completed", "completed", ["completed"], ["1", "2", "3"])
    assert [entry for entry in logs if entry["event"] == "session_operation_statement_unanswered"]
    assert not [entry for entry in logs if entry["event"] in _FAILURE_LOGS]


@pytest.mark.integration
@pytest.mark.parametrize(("place", "audit_status"), [("reservation", "running"), ("exit", "completed")])
@_bounded
async def test_a_store_away_longer_than_the_lease_at_a_runs_output_storage_leaves_the_run_to_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str, audit_status: str
) -> None:
    monkeypatch.setattr(SessionServiceImpl, "session_operation_lease_seconds", property(lambda _self: 6))
    store = _StoreHeldAt(monkeypatch, place, tmp_path / "data" / "sessions.db", seconds=None)
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        # The pass is made by hand below, so that what the worker left can be read first.
        asked: list[str] = []
        monkeypatch.setattr(run.app.state.execution_service._early_recovery_passes, "request", asked.append)
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        assert store.held.is_set()
        store.let_go()
        await run.until(lambda: not run.app.state.execution_service.execution_lease_release_registry._pending)
        left = (run.audit_status(), run.stored_status(), run.stored_terminal_events(), False in run.output_finalisations)
        _let_the_seat_lapse(run)
        _let_the_begun_output_writes_lapse(run)
        await run.until(lambda: _the_session_is_free(run))
        await _coordinator(run).recover()
        await run.until(lambda: run.stored_terminal_events() != [])
        ended = (run.audit_status(), run.stored_status(), run.stored_terminal_events(), sorted(_output_ids(run)))
    assert left == (audit_status, "running", [], False)
    assert ended == ("completed", "completed", ["completed"], ["1", "2", "3"])


@pytest.mark.integration
@_bounded
async def test_a_failed_run_is_logged_with_its_own_error_when_its_last_look_at_its_storage_gets_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SessionServiceImpl, "session_operation_lease_seconds", property(lambda _self: 6))
    store = _StoreHeldAt(monkeypatch, "exit", tmp_path / "data" / "sessions.db", seconds=None)
    reserve = _local_file_effects._admit_local_file_storage

    def fail_after_the_reservation(target: Path, *, size_bytes: int | None = None) -> None:
        reserve(target, size_bytes=size_bytes)
        raise TypeError("the fault of the run itself")

    monkeypatch.setattr(_local_file_effects, "_admit_local_file_storage", fail_after_the_reservation)
    with structlog.testing.capture_logs() as logs:
        async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            assert store.held.is_set()
            store.let_go()
            audit_status = run.audit_status()
    assert audit_status == "failed"
    told = [entry["exc_message"] for entry in logs if entry["event"] == "run_pipeline_failed"]
    assert told and all("the fault of the run itself" in message for message in told)


@pytest.mark.integration
@_bounded
async def test_a_run_whose_storage_is_used_up_still_fails_at_once_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store that answers no is not a store that gives no answer."""
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
            monkeypatch.setattr(run.app.state.blob_service, "_max_storage_per_session", 1)
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: run.stored_terminal_events() != [])
            ended = (run.audit_status(), run.stored_status(), run.stored_terminal_events())
            error = _page_record(run)["error"]
    assert ended == ("failed", "failed", ["failed"])
    assert "BlobQuotaExceededError" in error
    assert not [entry for entry in logs if entry["event"] == "session_operation_statement_unanswered"]


@pytest.mark.integration
@_bounded
async def test_a_store_error_met_by_the_engines_own_question_deletes_no_file_and_records_no_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine asks whether it still owns the run and meets a store error that is not a missing answer.

    It then records no end, so the audit record stays running, and the worker
    must not end the run in the other record or remove an output that waits to
    be finished. No run of today has such a file: this one is reserved by hand.
    """
    armed = threading.Event()
    raised: list[str] = []
    engine_asks = threading.local()
    real_check = CallerAuthorityGuard.check
    real_guard = SessionOperationLease.guard_external_effect

    def check(guard: CallerAuthorityGuard) -> None:
        engine_asks.now = True
        try:
            real_check(guard)
        finally:
            engine_asks.now = False

    def guard_external_effect(lease: SessionOperationLease) -> None:
        if armed.is_set() and not raised and vars(engine_asks).get("now"):
            raised.append(threading.current_thread().name)
            raise DatabaseError("SELECT 1", {}, sqlite3.DatabaseError("the store is gone"))
        real_guard(lease)

    monkeypatch.setattr(CallerAuthorityGuard, "check", check)
    monkeypatch.setattr(SessionOperationLease, "guard_external_effect", guard_external_effect)
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        asked: list[str] = []
        monkeypatch.setattr(run.app.state.execution_service._early_recovery_passes, "request", asked.append)
        (obligation,) = tuple(run.app.state.execution_service.execution_lease_release_registry._pending.values())
        waiting = reserve_output_blob(run.app.state.blob_service, UUID(run.session_id), UUID(run.run_id), obligation.lease.context)
        file = Path(waiting.storage_path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"an output that waits to be finished")
        armed.set()
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: not run.app.state.execution_service.execution_lease_release_registry._pending)
        with run.session_engine.begin() as connection:
            row = connection.execute(select(blobs_table.c.status).where(blobs_table.c.id == str(waiting.id))).scalar_one()
            # Only the worker that reserved the file can finish it, so the next one could not.
            connection.execute(delete(blob_run_links_table).where(blob_run_links_table.c.blob_id == str(waiting.id)))
            connection.execute(delete(blobs_table).where(blobs_table.c.id == str(waiting.id)))
        left = (run.audit_status(), run.stored_status(), run.stored_terminal_events(), row, file.exists(), list(run.output_finalisations))

        _let_the_seat_lapse(run)
        await _coordinator(run).recover()
        await run.until(lambda: run.stored_terminal_events() != [])
        ended = (run.audit_status(), run.stored_status(), run.stored_terminal_events(), sorted(_output_ids(run)))
    assert len(raised) == 1
    assert left == ("running", "running", [], "pending", True, [])
    assert ended == ("completed", "completed", ["completed"], ["1", "2", "3"])
