"""A run's status in the page follows its audit record, whatever its worker met on the way.

Through the real routes, execution service, engine, session store, audit store
and the recovery task the application starts. The run is made to need the
audit store while its worker gets no free connection to it, or its worker
meets an error at a place where such an error can arise; nothing else is
replaced. A write lock that another connection holds does not end a run: its
worker waits. Time is not waited for: where an engine seat has to lapse, its
stored deadline is moved into the past.
"""

from __future__ import annotations

import asyncio
import csv
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from sqlalchemy import Engine, event, select
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core import rate_limit
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.landscape import database as landscape_database
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.held_locks import LockWaitStopped
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.core.payload_ledger.files import MissingPayloadError, MissKind, PayloadObservation
from elspeth.engine.orchestrator.ceremony import RunCeremony
from elspeth.web import app as app_module
from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError
from elspeth.web.blobs.service import BlobServiceImpl, OutputStoreAway
from elspeth.web.coordination.lifecycle import SessionStoreWaitEnded
from elspeth.web.execution import recovery
from elspeth.web.execution import service as service_module
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.execution.schemas import RunEvent
from elspeth.web.execution.settlement import CONTINUATIONS_USED_UP, NOTHING_WRITTEN, WRITTEN_AGAIN
from elspeth.web.sessions.models import runs_table
from elspeth.web.sessions.protocol import RunEventRecord
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write

#: More passes than either bound allows, so a missing bound ends the test instead of hanging it.
_PASSES = 7


@pytest.fixture(autouse=True)
def _wait_out_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    # The time that a write to a held audit store may take without a run that waits for it (80 s), shortened.
    monkeypatch.setattr(landscape_database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 1.0)
    monkeypatch.setattr(held, "_BOUND_SECONDS", 100.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 240.0)
    _record_worker_databases(monkeypatch)


#: The engine of every audit database that the application's workers opened in this test. Some are closed again.
_WORKER_ENGINES: list[Engine] = []
#: What refuses their connections now. It holds for a database that a worker opens meanwhile, too.
_REFUSALS: list[Callable[..., None]] = []


def _record_worker_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = service_module.open_landscape_db
    _WORKER_ENGINES.clear()

    def record(*args: Any, **kwargs: Any) -> landscape_database.LandscapeDB:
        database = opened(*args, **kwargs)
        _WORKER_ENGINES.append(database.engine)
        for refuse in _REFUSALS:
            event.listen(database.engine, "checkout", refuse)
        return database

    monkeypatch.setattr(service_module, "open_landscape_db", record)


@contextmanager
def _worker_without_a_connection(refused: Callable[[], bool] = lambda: True, *, storage_away: Path | None = None) -> Iterator[None]:
    """The connections of the run's worker are all in use, so what it asks of the audit store gets no answer in time.

    With ``storage_away``, a file in a folder that does not exist, the worker
    gets the driver's own error for a store that cannot be opened instead.
    """

    def refuse(*_: Any) -> None:
        if refused():
            if storage_away is not None:
                sqlite3.connect(storage_away).close()
            raise PoolTimeoutError("QueuePool limit reached, connection timed out")

    for engine in tuple(_WORKER_ENGINES):
        event.listen(engine, "checkout", refuse)
    _REFUSALS.append(refuse)
    try:
        yield
    finally:
        _REFUSALS.remove(refuse)
        for engine in tuple(_WORKER_ENGINES):
            if event.contains(engine, "checkout", refuse):
                event.remove(engine, "checkout", refuse)


def _audit_path(run: _HeldRun) -> Path:
    return Path(str(run.settings.landscape_url).removeprefix("sqlite:///"))


@contextmanager
def _audit_store_held(run: _HeldRun) -> Iterator[None]:
    """Another connection holds the audit store's write lock: every audit write waits."""
    holder = sqlite3.connect(_audit_path(run), isolation_level=None, check_same_thread=False, timeout=30)
    try:
        holder.execute("BEGIN IMMEDIATE")
        yield
    finally:
        holder.close()


@contextmanager
def _audit_store_not_openable(run: _HeldRun) -> Iterator[None]:
    """The storage under the audit store is away: a connection made now cannot open it.

    Its folder is out of reach, not the file: for a file this process has open,
    SQLite hands a kept descriptor to a new connection, whatever became of the
    file. A link that leads to itself stands in for the folder: no process can
    follow it, also not one of root, to whom a file mode denies nothing.
    """
    folder = _audit_path(run).parent
    aside = folder.with_name(f"{folder.name}.aside")
    folder.rename(aside)
    folder.symlink_to(folder.name)
    try:
        yield
    finally:
        folder.unlink()
        aside.rename(folder)


def _let_the_seat_lapse(run: _HeldRun) -> None:
    """The time an engine seat stays live after its last heartbeat has passed."""
    with sqlite3.connect(_audit_path(run), timeout=30) as store:
        for table, column in (("run_coordination", "leader_heartbeat_expires_at"), ("run_workers", "heartbeat_expires_at")):
            store.execute(
                f"UPDATE {table} SET {column} = '2020-01-01 00:00:00.000000' WHERE run_id = ? AND {column} IS NOT NULL", (run.run_id,)
            )
    store.close()


def _date_the_first_leadership(run: _HeldRun, *, seconds: int) -> None:
    """Move the moment the first worker took the engine seat; the rows it processed keep theirs.

    The audit store dates a row's progress in whole seconds, so in a run this
    short the order of the two is not decided by the stored times alone.
    """
    with sqlite3.connect(_audit_path(run), timeout=30) as store:
        moved = store.execute(
            "UPDATE run_coordination_events SET recorded_at = strftime('%Y-%m-%d %H:%M:%f', recorded_at, ?) || '000' "
            "WHERE run_id = ? AND event_type = 'leader_acquire' AND leader_epoch = 1",
            (f"{seconds:+d} seconds", run.run_id),
        )
        assert moved.rowcount == 1
    store.close()


def _page_record(run: _HeldRun) -> dict[str, Any]:
    with run.session_engine.connect() as connection:
        row = connection.execute(
            select(runs_table.c.status, runs_table.c.saga_state, runs_table.c.recovery_required_reason, runs_table.c.error).where(
                runs_table.c.id == run.run_id
            )
        ).one()
    return dict(row._mapping)


def _output_ids(run: _HeldRun) -> list[str]:
    with run.output_file.open(newline="") as handle:
        return [row["id"] for row in csv.DictReader(handle)]


def told(run: _HeldRun, message: str) -> str:
    """What the page says of a run that ended here, with what the output file really holds."""
    rows_written = run.output_file.exists() and _output_ids(run) != []
    return f"{message} {WRITTEN_AGAIN if rows_written else NOTHING_WRITTEN}"


def _told(logs: list[Any], run: _HeldRun, event: str) -> list[Any]:
    """The lines of this event about the run."""
    return [entry for entry in logs if entry["event"] == event and entry.get("run_id") == run.run_id]


def _early_requests(run: _HeldRun, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every early recovery pass asked for from here on, by run."""
    requests: list[str] = []
    early = run.app.state.execution_service._early_recovery_passes
    ask = early.request

    def request(run_id: str) -> None:
        requests.append(run_id)
        ask(run_id)

    monkeypatch.setattr(early, "request", request)
    return requests


def _coordinator(run: _HeldRun) -> RunRecoveryCoordinator:
    """One coordinator kept across passes, as the application keeps its own."""
    return RunRecoveryCoordinator(
        run.app.state.session_service,
        run.app.state.execution_service,
        run.app.state.blob_service,
        landscape_url=str(run.settings.landscape_url),
        create_tables=True,
        landscape_passphrase=run.settings.landscape_passphrase,
    )


@asynccontextmanager
async def _started_run_whose_input_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_HeldRun]:
    """A real run held at its first progress event, with its whole input already in the audit store."""
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    async with _run_with_a_held_write(
        data, monkeypatch, hold="progress event", deployment=ActivationTarget(control / "record", "web", 1), snapshot_for_resume=True
    ) as run:
        yield run


async def _leave_the_run_running(run: _HeldRun) -> None:
    """The audit store gives no answer while the run needs it, so the run's failure is never recorded there."""
    with _worker_without_a_connection():
        run.release.set()
        await run.until(run.thread_has_left_the_run)
    assert run.audit_status() == "running"


async def _leave_the_run_to_driven_passes(run: _HeldRun, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """As above, with the seat lapsed; every later pass is the test's own, and early ones are only asked for.

    The application's own early pass takes such a run too, whenever it comes after the seat has lapsed.
    """
    requests: list[str] = []
    monkeypatch.setattr(run.app.state.execution_service._early_recovery_passes, "request", requests.append)
    await _leave_the_run_running(run)
    await run.until(lambda: not _lease_is_held(run))
    await run.until(lambda: requests == [run.run_id])
    requests.clear()
    _let_the_seat_lapse(run)
    return requests


@pytest.mark.integration
@_bounded
async def test_a_run_the_audit_store_could_not_answer_for_is_continued_by_the_same_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page never says failed, and the application's own early pass finishes the run without a restart."""
    monkeypatch.setattr(app_module, "_EARLY_PASS_RETRY_SECONDS", 3.0)
    with structlog.testing.capture_logs() as logs:
        async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
            await _leave_the_run_running(run)
            assert {
                "status": _page_record(run)["status"],
                "terminal writes": run.terminal_writes(),
                "terminal events": run.stored_terminal_events(),
                "output finalisations": run.output_finalisations,
            } == {"status": "running", "terminal writes": [], "terminal events": [], "output finalisations": []}

            _let_the_seat_lapse(run)
            # No pass is driven from here: the application's recovery task does it.
            await run.until(lambda: run.stored_status() != "running")
            await run.until(lambda: run.stored_terminal_events() != [])

            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
            assert sorted(_output_ids(run)) == ["1", "2", "3"]
    left = [entry for entry in logs if entry["event"] == "run_worker_failure_left_to_recovery"]
    assert [(entry["run_id"], entry["handed_to_engine"]) for entry in left] == [(run.run_id, True)]


@pytest.mark.integration
@_bounded
async def test_a_worker_that_cannot_read_the_audit_record_records_nothing_and_logs_its_own_error_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not only the engine's writes: the read that decides what the worker may record gets no answer either."""
    with structlog.testing.capture_logs() as logs:
        async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
            read, reached, go_on = service_module.read_audit_run_status, threading.Event(), threading.Event()

            def read_once_the_store_is_away(*args: Any) -> Any:
                reached.set()
                assert go_on.wait(60)
                return read(*args)

            monkeypatch.setattr(service_module, "read_audit_run_status", read_once_the_store_is_away)
            with _worker_without_a_connection():
                run.release.set()
                await run.until(reached.is_set)
            with _audit_store_not_openable(run):
                go_on.set()
                await run.until(run.thread_has_left_the_run)
            assert {
                "page": run.stored_status(),
                "audit record": run.audit_status(),
                "terminal writes": run.terminal_writes(),
                "terminal events": run.stored_terminal_events(),
                "output finalisations": run.output_finalisations,
            } == {"page": "running", "audit record": "running", "terminal writes": [], "terminal events": [], "output finalisations": []}
    told = [entry["event"] for entry in logs if "run_id" in entry and entry["run_id"] == run.run_id]
    assert [
        event
        for event in told
        if event in {"run_worker_ended_early", "run_pipeline_failed", "run_audit_record_not_read", "run_worker_failure_left_to_recovery"}
    ] == [
        "run_worker_ended_early",
        "run_audit_record_not_read",
        "run_worker_failure_left_to_recovery",
    ]
    assert [entry["unanswered"] for entry in logs if entry["event"] == "run_audit_record_not_read"] == [True]


@pytest.mark.integration
@_bounded
@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_worker_that_finds_its_runs_own_record_damaged_records_nothing_and_the_run_waits_for_the_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    """Until then its session takes no new run and a cancel is kept; after it the run goes on, or ends as its user asked."""

    def store_status(run: _HeldRun, status: str) -> None:
        with sqlite3.connect(_audit_path(run), timeout=30) as store:
            store.execute("PRAGMA ignore_check_constraints=ON")
            store.execute("UPDATE runs SET status = ? WHERE run_id = ?", (status, run.run_id))
        store.close()

    with structlog.testing.capture_logs() as logs:
        async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
            read, damaged = service_module.read_audit_run_status, threading.Event()

            def read_after_the_damage(*args: Any) -> Any:
                if not damaged.is_set():
                    store_status(run, "no such status")
                    damaged.set()
                return read(*args)

            # Every pass is the test's own: two coordinators would each tell the service which runs are damaged.
            monkeypatch.setattr(run.app.state.execution_service._early_recovery_passes, "request", lambda _run_id: None)
            monkeypatch.setattr(service_module, "read_audit_run_status", read_after_the_damage)
            with _worker_without_a_connection():
                held_until = asyncio.create_task(run.until(lambda: "run_worker_ended_early" in {entry["event"] for entry in logs}))
                run.release.set()
                await held_until
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: not _lease_is_held(run))
            coordinator = _coordinator(run)
            for _ in range(_PASSES):
                await coordinator.recover()
            session_id = (await run.app.state.session_service.get_run(UUID(run.run_id))).session_id
            again = await run.client.post(f"/api/sessions/{session_id}/execute", headers=run.headers)
            assert again.status_code == 409, again.text
            if cancelled:
                cancel = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
                assert cancel.status_code == 409, cancel.text
                assert "Your request to stop the run is kept" in cancel.json()["detail"]
                await coordinator.recover()
            assert (run.stored_status(), run.terminal_writes(), run.stored_terminal_events(), run.output_finalisations) == (
                "running",
                [],
                [],
                [],
            )
            assert run.app.state.execution_service.get_damaged_run_ids() == {run.run_id}

            store_status(run, "running")
            _let_the_seat_lapse(run)
            await coordinator.recover()
            await run.until(lambda: run.stored_status() != "running")
            assert (run.audit_status(), run.stored_status()) == (("interrupted", "cancelled") if cancelled else ("completed", "completed"))
    unread = [(entry["exc_class"], entry["unanswered"]) for entry in logs if entry["event"] == "run_audit_record_not_read"]
    assert unread == [("ValueError", False)]
    told_of_the_run = [entry["event"] for entry in logs if "run_id" in entry and entry["run_id"] == run.run_id]
    assert (told_of_the_run.count("run_worker_ended_early"), told_of_the_run.count("run_pipeline_failed")) == (1, 0)


@pytest.mark.integration
@pytest.mark.parametrize("left_open_before", [False, True], ids=["the first worker", "a later worker with the same error"])
@_bounded
async def test_a_worker_that_finds_the_audit_store_itself_damaged_records_its_run_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left_open_before: bool
) -> None:
    """A store that is no database any more is an answer: a run left on it would fail every recovery pass.

    Its own error is still told, once, and so is the run's failure: also when
    an earlier worker left the run open with the same error.
    """
    no_database = tmp_path / "no-database.db"
    no_database.write_bytes(b"this is not a database file" * 200)
    with structlog.testing.capture_logs() as logs:
        async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
            read = service_module.read_audit_run_status

            def read_a_damaged_store(settings: Any, run_id: str) -> Any:
                return read(settings.model_copy(update={"landscape_url": f"sqlite:///{no_database}"}), run_id)

            if left_open_before:
                # The first worker's error is told, and the run is left.
                await _leave_the_run_to_driven_passes(run, monkeypatch)
                assert len(_told(logs, run, "run_worker_ended_early")) == 1
            monkeypatch.setattr(service_module, "read_audit_run_status", read_a_damaged_store)
            with _worker_without_a_connection():
                if left_open_before:
                    # The takeover meets the same error, and this time the run has failed.
                    await _coordinator(run).recover()
                    await run.until(lambda: "run_audit_record_not_read" in {entry["event"] for entry in logs})
                else:
                    held_until = asyncio.create_task(run.until(lambda: "run_worker_ended_early" in {entry["event"] for entry in logs}))
                    run.release.set()
                    await held_until
            await run.until(lambda: run.stored_status() != "running")
            assert (run.stored_status(), run.output_finalisations) == ("failed", [False])
    told = [entry["event"] for entry in logs if "run_id" in entry and entry["run_id"] == run.run_id]
    (failed,) = _told(logs, run, "run_pipeline_failed")
    (ended_early,) = _told(logs, run, "run_worker_ended_early")
    # The error once, however many workers met it, and once more as the run's failure.
    assert failed["exc_class_chain"] == ended_early["exc_class_chain"]
    assert told.index("run_worker_ended_early") < told.index("run_audit_record_not_read") < told.index("run_pipeline_failed")
    assert [entry["unanswered"] for entry in logs if entry["event"] == "run_audit_record_not_read"] == [False]


@pytest.mark.integration
@_bounded
async def test_each_new_reason_that_ends_a_worker_of_one_run_early_is_told_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three workers leave the run, the last two for the same reason. The fourth completes it, so nothing says that it failed."""
    with structlog.testing.capture_logs() as logs:
        async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
            await _leave_the_run_to_driven_passes(run, monkeypatch)
            left: list[str] = []
            monkeypatch.setattr(run.app.state.execution_service, "_takeover_got_no_answer", left.append)
            coordinator = _coordinator(run)
            with _worker_without_a_connection(storage_away=tmp_path / "no such folder" / "audit.db"):
                for takeovers in (1, 2):
                    await coordinator.recover()
                    await run.until(lambda takeovers=takeovers: len(left) == takeovers)
                    await run.until(run.thread_has_left_the_run)
                    await run.until(lambda: not _lease_is_held(run))
            assert (run.audit_status(), run.stored_status()) == ("running", "running")
            await coordinator.recover()
            await run.until(lambda: run.stored_terminal_events() != [])
            assert (run.audit_status(), run.stored_status()) == ("completed", "completed")
    assert [entry["exc_class"] for entry in _told(logs, run, "run_worker_ended_early")] == ["TimeoutError", "OperationalError"]
    assert _told(logs, run, "run_pipeline_failed") == []


@pytest.mark.integration
@_bounded
async def test_a_run_that_completed_before_its_worker_failed_is_shown_completed_with_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit record says completed; the error comes from the engine's own cleanup after that."""
    real_delete = CheckpointManager.delete_checkpoints
    failed: list[str] = []

    def delete_that_fails_once(manager: CheckpointManager, **kwargs: Any) -> int:
        if not failed:
            failed.append("once")
            raise sqlite3.OperationalError("database is locked")
        return real_delete(manager, **kwargs)

    monkeypatch.setattr(CheckpointManager, "delete_checkpoints", delete_that_fails_once)
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: run.stored_status() != "running")
        await run.until(lambda: run.stored_terminal_events() != [])

        assert failed == ["once"]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert ("failed", "written") not in run.terminal_writes()
        assert False not in run.output_finalisations
        outputs = await run.client.get(f"/api/runs/{run.run_id}/outputs", headers=run.headers)
        assert outputs.status_code == 200, outputs.text
        assert [Path(artifact["path_or_uri"]).name for artifact in outputs.json()["artifacts"]] == ["result.csv"]
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_complete_run_whose_later_step_a_stop_cut_short_is_shown_completed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server stops while a step after the recorded end waits for a lock: the next pass tells the page the run's own outcome."""
    finished = RunCeremony.emit_run_finished
    cut: list[str] = []

    def cut_short(ceremony: RunCeremony, *, run_id: str, **options: Any) -> None:
        finished(ceremony, run_id=run_id, **options)
        cut.append(run_id)
        raise LockWaitStopped("a stop ended the wait")

    monkeypatch.setattr(RunCeremony, "emit_run_finished", cut_short)
    with structlog.testing.capture_logs() as logs:
        async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: not _lease_is_held(run))
            assert cut == [run.run_id]
            # The worker recorded no outcome of its own, neither cancelled nor failed.
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "running", [])
            assert run.output_finalisations == []

            await _coordinator(run).recover()
            await run.until(lambda: run.stored_terminal_events() != [])
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
            assert sorted(_output_ids(run)) == ["1", "2", "3"]
    assert len(_told(logs, run, "run_stopped_while_waiting_for_a_lock")) == 1
    assert _told(logs, run, "run_pipeline_failed") == []


@pytest.mark.integration
@pytest.mark.parametrize("last", [SessionStoreWaitEnded(), OutputStoreAway("away")], ids=lambda error: type(error).__name__)
@_bounded
async def test_a_cancelled_run_whose_last_look_at_its_storage_fails_is_shown_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: Exception
) -> None:
    """The measurement's error ends the worker, and the audit record says how the run ended. The page never says failed."""
    look = BlobServiceImpl._reconcile_run_output_storage
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        failed: list[str] = []

        def last_look_fails_once(service: BlobServiceImpl, run_id: UUID, **options: Any) -> None:
            # The first look was made before the run was held.
            if not failed:
                failed.append(str(run_id))
                raise last
            look(service, run_id, **options)

        monkeypatch.setattr(BlobServiceImpl, "_reconcile_run_output_storage", last_look_fails_once)
        requests = _early_requests(run, monkeypatch)
        cancelled = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancelled.status_code == 200, cancelled.text
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        # No pass is driven from here: the worker asked the application's recovery task for one.
        await run.until(lambda: run.stored_terminal_events() != [])

        assert failed == [run.run_id]
        assert run.run_id in requests
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("interrupted", "cancelled", ["cancelled"])
        assert "failed" not in {status for status, _ in run.terminal_writes()}


@pytest.mark.integration
@_bounded
async def test_a_completed_run_whose_last_event_finds_no_free_worker_is_shown_completed_by_the_early_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That event is written once, so the refusal ends the worker; the audit record already has the run's outcome."""
    refused: list[str] = []
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
        execution = run.app.state.execution_service
        append = execution._append_run_event

        def append_that_finds_no_worker_once(run_id: str, run_event: RunEvent, **options: Any) -> RunEventRecord:
            if run_event.event_type == "completed" and not refused:
                refused.append(run_id)
                raise AsyncWorkerAdmissionTimeoutError("async worker pool saturated")
            return append(run_id, run_event, **options)

        monkeypatch.setattr(execution, "_append_run_event", append_that_finds_no_worker_once)
        requests = _early_requests(run, monkeypatch)
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: run.stored_terminal_events() != [])

        assert refused == requests == [run.run_id]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


class _SetupThatFails:
    """The rate-limit registry a worker opens in its setup, on a state directory that refuses it ``times`` times."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, times: int | None, error: Exception | None = None) -> None:
        self.attempts = 0
        self.entered = threading.Event()
        self.go_on = threading.Event()
        real = rate_limit.RateLimitRegistry

        def open_registry(*args: Any, **kwargs: Any) -> Any:
            self.attempts += 1
            if times is not None and self.attempts > times:
                return real(*args, **kwargs)
            self.entered.set()
            assert self.go_on.wait(60)
            self.go_on.clear()
            raise OSError(28, "No space left on device") if error is None else error

        monkeypatch.setattr(rate_limit, "RateLimitRegistry", open_registry)

    async def one_failure(self, run: _HeldRun, while_it_is_live: Callable[[], Any]) -> None:
        """Let the worker now in its setup fail, after something was done while it held the run."""
        await run.until(self.entered.is_set)
        await while_it_is_live()
        self.entered.clear()
        self.go_on.set()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: not _lease_is_held(run))


def _content_that_is_gone() -> MissingPayloadError:
    binding = PayloadBinding(store_id="store", namespace="parent", root_id="root", root=Path("payloads"))
    return MissingPayloadError(
        PayloadObservation(
            binding=binding,
            sha256="0" * 64,
            incarnation=1,
            byte_receipt="receipt",
            attempt_id="attempt",
            temp_id=None,
            quarantine_ids=(),
            kind=MissKind.MISSING,
        )
    )


def _lease_is_held(run: _HeldRun) -> bool:
    return bool(run.app.state.execution_service.execution_lease_release_registry._pending)


@pytest.mark.integration
@_bounded
async def test_a_cancel_stored_for_a_run_whose_server_died_ends_it_before_any_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So its user can end a run whose set-up brings each new server down."""
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        await _leave_the_run_to_driven_passes(run, monkeypatch)
        setup = _SetupThatFails(monkeypatch, times=None)
        cancelled = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancelled.status_code == 200, cancelled.text
        assert run.stored_status() == "running"

        await _coordinator(run).recover()
        await run.until(lambda: run.stored_terminal_events() != [])

        assert (run.stored_status(), run.audit_status(), run.stored_terminal_events()) == ("cancelled", "interrupted", ["cancelled"])
        assert setup.attempts == 0


@pytest.mark.integration
@pytest.mark.parametrize("payload_is_gone", [False, True])
@_bounded
async def test_a_continuation_whose_setup_always_fails_is_settled_once_after_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload_is_gone: bool
) -> None:
    """Setup takes no engine seat, so only the pass's own count can end this; both records then say the same."""
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        requests = await _leave_the_run_to_driven_passes(run, monkeypatch)
        coordinator = _coordinator(run)
        monkeypatch.setattr(run.app.state.execution_service, "_takeover_got_no_answer", coordinator.takeover_got_no_answer)
        setup = _SetupThatFails(monkeypatch, times=None, error=_content_that_is_gone() if payload_is_gone else None)

        seen: list[tuple[str | None, str]] = []
        for _ in range(_PASSES):
            attempts = setup.attempts
            await coordinator.recover()
            if run.stored_status() == "running":
                # A pass that lands while the worker holds the run must not restart the count.
                await setup.one_failure(run, coordinator.recover)
                assert setup.attempts == attempts + 1
            seen.append((run.audit_status(), run.stored_status()))

        limit = recovery.HANDOVERS_AT_ONE_EPOCH_LIMIT
        assert limit == 3
        assert seen == [("running", "running")] * limit + [("interrupted", "cancelled")] * (_PASSES - limit)
        assert setup.attempts == limit
        record = _page_record(run)
        assert record["error"] == told(run, CONTINUATIONS_USED_UP.message)
        assert record["recovery_required_reason"] == "unknown"
        assert run.stored_terminal_events() == ["cancelled"]
        assert (await run.status())["settlement"] == "stopped_by_system"
        # A worker that never reached the engine asks for no early pass.
        assert requests == []


@pytest.mark.integration
@_bounded
async def test_a_takeover_waits_for_a_held_audit_store_and_later_passes_leave_it_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held write lock still lets a pass read the run and hand it over; the takeover then waits for the lock."""
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        await _leave_the_run_to_driven_passes(run, monkeypatch)
        execution = run.app.state.execution_service
        coordinator = _coordinator(run)
        refused: list[str] = []

        def refused_takeover(run_id: str) -> None:
            refused.append(run_id)
            coordinator.takeover_got_no_answer(run_id)

        monkeypatch.setattr(execution, "_takeover_got_no_answer", refused_takeover)
        passes = recovery.HANDOVERS_AT_ONE_EPOCH_LIMIT + 1
        with _audit_store_held(run):
            for _ in range(passes):
                await coordinator.recover()
                # Longer than the shortened time of a write that nobody waits for.
                await asyncio.sleep(1.5)
                assert not run.thread_has_left_the_run()
                assert _lease_is_held(run)
                assert (run.audit_status(), run.stored_status()) == ("running", "running")
        await run.until(lambda: run.stored_terminal_events() != [])

        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert refused == []
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_continuation_whose_setup_fails_once_goes_on_and_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        await _leave_the_run_to_driven_passes(run, monkeypatch)
        setup = _SetupThatFails(monkeypatch, times=1)
        coordinator = _coordinator(run)

        await coordinator.recover()
        await setup.one_failure(run, coordinator.recover)
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("running", "running", [])

        await coordinator.recover()
        await run.until(lambda: run.stored_status() != "running")
        await run.until(lambda: run.stored_terminal_events() != [])
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert _page_record(run)["recovery_required_reason"] is None
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_continuation_that_fails_before_it_opens_the_audit_store_leaves_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run has an audit record whether or not this worker had come to open it."""
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        await _leave_the_run_to_driven_passes(run, monkeypatch)
        opened = service_module.open_landscape_db
        refused: list[str] = []

        def refuse_the_first_open(*args: Any, **kwargs: Any) -> Any:
            if not refused:
                refused.append("once")
                raise OSError(28, "No space left on device")
            return opened(*args, **kwargs)

        monkeypatch.setattr(service_module, "open_landscape_db", refuse_the_first_open)
        coordinator = _coordinator(run)
        await coordinator.recover()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: not _lease_is_held(run))
        assert refused == ["once"]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("running", "running", [])

        await coordinator.recover()
        await run.until(lambda: run.stored_terminal_events() != [])
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_cancel_of_a_run_that_no_worker_holds_is_carried_out_without_waiting_for_the_periodic_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The application's own recovery task ends it; its interval is far longer than this test."""
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        # The worker's own request is swallowed, so that only the cancel's can cause a pass.
        early = run.app.state.execution_service._early_recovery_passes
        with monkeypatch.context() as unasked:
            unasked.setattr(early, "request", lambda run_id: None)
            await _leave_the_run_running(run)
            await run.until(lambda: not _lease_is_held(run))
        _let_the_seat_lapse(run)
        requests = _early_requests(run, monkeypatch)
        cancelled = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancelled.status_code == 200, cancelled.text
        await run.until(lambda: run.stored_terminal_events() != [])
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("interrupted", "cancelled", ["cancelled"])
        assert requests[0] == run.run_id

        asked = len(requests)
        await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert len(requests) == asked, "a cancel of an ended run asks for no pass"


def _continuations_cut_off(run: _HeldRun, monkeypatch: pytest.MonkeyPatch, *, times: int | None, error: Exception) -> list[str]:
    """Continuations that take the engine seat and end with no outcome recorded; after ``times`` of them the real one."""
    resumed: list[str] = []
    real_resume = service_module.Orchestrator.resume

    def resume(orchestrator: Any, resume_point: Any, *args: Any, **kwargs: Any) -> Any:
        if times is not None and len(resumed) >= times:
            return real_resume(orchestrator, resume_point, *args, **kwargs)
        run_id = resume_point.checkpoint.run_id
        coordination = RecorderFactory(orchestrator._db).run_coordination
        token = coordination.acquire_run_leadership(
            run_id=run_id,
            worker_id=mint_worker_id(run_id),
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            entry_point="resume",
            payload_binding=run.app.state.execution_service.recovery_payload_binding(orchestrator._db, run_id),
            resumed_by_admitting_service=kwargs["resumed_by_admitting_service"],
        )
        coordination.release_seat(token=token)
        resumed.append(run_id)
        raise error

    monkeypatch.setattr(service_module.Orchestrator, "resume", resume)
    return resumed


@pytest.mark.integration
@pytest.mark.parametrize(
    "each_time", ["repeats the same work", "meets damage in the engine", "takes its server down", "got one row further"]
)
@_bounded
async def test_only_a_run_that_does_not_advance_ends_at_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, each_time: str
) -> None:
    """Each of these continuations takes the seat, so the epoch reaches the ceiling either way.

    The epoch is in the audit record: neither damage, which the pass's own
    count leaves out, nor a new server, whose count is empty, starts it again.
    """
    advances = each_time == "got one row further"
    error = (
        AuditIntegrityError("damage")
        if each_time == "meets damage in the engine"
        else RuntimeError("cut off before any outcome was recorded")
    )
    ceiling = 4
    monkeypatch.setattr(recovery, "RESUME_LEADER_EPOCH_CEILING", ceiling)
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        requests = await _leave_the_run_to_driven_passes(run, monkeypatch)
        # The rows the first worker processed are the run's only advance: inside the last four leaderships, or before them.
        _date_the_first_leadership(run, seconds=-60 if advances else 60)
        resumed = _continuations_cut_off(run, monkeypatch, times=ceiling - 1 if advances else None, error=error)
        coordinator = _coordinator(run)
        for _ in range(_PASSES):
            if each_time == "takes its server down":
                coordinator = _coordinator(run)
            monkeypatch.setattr(run.app.state.execution_service, "_takeover_got_no_answer", coordinator.takeover_got_no_answer)
            await coordinator.recover()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: not _lease_is_held(run))

        # The first leader is epoch 1; the continuations that were cut off took 2, 3 and 4.
        assert len(resumed) == ceiling - 1
        # Each of those workers had reached the engine, so each asked for an early pass.
        assert requests == [run.run_id] * len(resumed)
        error = (await run.app.state.session_service.get_run(UUID(run.run_id))).error
        if advances:
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
            assert error is None
            assert sorted(_output_ids(run)) == ["1", "2", "3"]
        else:
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("interrupted", "cancelled", ["cancelled"])
            assert error == told(run, CONTINUATIONS_USED_UP.message)
