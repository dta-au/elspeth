"""The audit store is away while the web works on a run: the run waits, or is left and continued, and does not end as failed.

A write lock that another connection holds is waited for. When the run's
worker gets no answer for another reason, the run is left to a recovery pass.
That holds from the moment the run's whole input is in the audit record, which
is where a kept input is before its first row is processed. A run without a
kept input reads while it works, so nothing could continue it: it ends as
failed.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.chat_parts import ChatMessage
from elspeth.core.landscape import database as landscape_database
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.coordination.lifecycle import SessionStoreWaitEnded
from elspeth.web.execution import recovery
from elspeth.web.execution import service as service_module
from elspeth.web.sessions.models import quota_provider_attempts_table
from tests.helpers.recovered_run_app import pass_often
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import (
    _audit_store_held,
    _coordinator,
    _early_requests,
    _lease_is_held,
    _leave_the_run_to_driven_passes,
    _let_the_seat_lapse,
    _output_ids,
    _record_worker_databases,
    _started_run_whose_input_is_read,
    _worker_without_a_connection,
)
from tests.unit.plugins.clients.test_audited_llm_client import FakeOpenAIClient, provider_response

#: Longer than one busy limit, so a statement fails and is asked again.
_AWAY_SECONDS = 7.0


@pytest.fixture(autouse=True)
def _wait_out_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    # The time that a write may take without a run that waits for it (80 s), shortened.
    monkeypatch.setattr(landscape_database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 1.0)
    monkeypatch.setattr(held, "_BOUND_SECONDS", 120.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 240.0)
    _record_worker_databases(monkeypatch)


@pytest.fixture
def deployment(tmp_path: Path) -> Iterator[ActivationTarget]:
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    (tmp_path / "data").mkdir(mode=0o700)
    yield ActivationTarget(control / "record", "web", 1)


def _hold_for_a_while(audit_file: Path) -> None:
    holder = sqlite3.connect(audit_file, isolation_level=None, check_same_thread=False, timeout=30)
    holder.execute("BEGIN IMMEDIATE")
    threading.Timer(_AWAY_SECONDS, holder.close).start()


def _calls_a_model_for_each_row(monkeypatch: pytest.MonkeyPatch, before_a_row: Callable[[], None]) -> list[int]:
    """The ``passthrough`` step calls a model for its row, through the product's own audited client; the rows paid for."""
    paid: list[int] = []
    real_process = PassThrough.process

    def process(transform: PassThrough, row: Any, ctx: Any) -> Any:
        before_a_row()
        provider = FakeOpenAIClient(response=provider_response(content="ok"))
        parent = LLMAuditParent.for_row(
            state_id=ctx.state_id, token_id=ctx.token.token_id, member_token=ctx.require_member_token(), work_item=ctx.require_work_item()
        )
        real_create = provider.chat.completions.create

        def create(**kwargs: Any) -> Any:
            paid.append(row["id"])
            return real_create(**kwargs)

        monkeypatch.setattr(provider.chat.completions, "create", create)
        AuditedLLMClient(
            execution=ctx.landscape,
            run_id=ctx.run_id,
            telemetry_emit=ctx.telemetry_emit,
            underlying_client=provider,
            llm_call_governance=ctx.llm_call_governance,
            **parent.client_kwargs(),
        ).chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])
        return real_process(transform, row, ctx)

    monkeypatch.setattr(PassThrough, "process", process)
    return paid


def _attempts(run: _HeldRun) -> tuple[int, int]:
    """Admitted model calls of the run's session, and how many of them are settled."""
    with run.session_engine.connect() as connection:
        settled = connection.execute(select(quota_provider_attempts_table.c.settled_at)).scalars().all()
    return len(settled), sum(at is not None for at in settled)


def _ending(run: _HeldRun) -> tuple[object, ...]:
    return run.audit_status(), run.stored_status(), run.stored_terminal_events()


@pytest.mark.integration
@pytest.mark.parametrize(
    "outages",
    [1, 2, recovery.HANDOVERS_AT_ONE_EPOCH_LIMIT + 2],
    ids=["in the run", "in the run and in its continuation", "in the run and in more continuations than the limit"],
)
@_bounded
async def test_a_worker_without_an_answer_from_the_audit_store_leaves_its_run_to_a_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, outages: int
) -> None:
    """Each later outage comes at the first row of a continuation, so none of those gets the run any further."""
    if outages > 1:
        # An early pass continues a run once between two periodic passes; the next outage in that time waits for the periodic one.
        pass_often(monkeypatch)
    requests: list[str] = []
    away: list[int] = []
    refused_thread: list[int] = []
    released = threading.Event()

    def refused_once() -> bool:
        # The next request of this worker. Its heartbeat goes on, and so does the end of its leadership.
        if refused_thread != [threading.get_ident()]:
            return False
        refused_thread.clear()
        return True

    with ExitStack() as outage:

        def before_a_row() -> None:
            if released.is_set() and len(requests) == len(away) < outages:
                away.append(len(requests))
                outage.enter_context(_worker_without_a_connection(refused_once))
                refused_thread.append(threading.get_ident())

        paid = _calls_a_model_for_each_row(monkeypatch, before_a_row)
        with structlog.testing.capture_logs() as logs:
            async with _run_with_a_held_write(
                tmp_path / "data",
                monkeypatch,
                hold="progress event",
                deployment=deployment,
                snapshot_for_resume=True,
                through_a_transform=True,
            ) as run:
                requests = _early_requests(run, monkeypatch)  # read by before_a_row
                released.set()
                run.release.set()
                # No pass is driven from here: the application's recovery task continues the run.
                await run.until(lambda: run.stored_terminal_events() != [])
                ended, written = _ending(run), sorted(_output_ids(run))
                attempts = _attempts(run)
    assert ended == ("completed", "completed", ["completed"])
    assert written == ["1", "2", "3"]
    assert (len(away), refused_thread) == (outages, [])
    # Nothing failed, so no line says so, and the store's own error is told by its class, not with its text.
    assert not [entry for entry in logs if entry["event"] == "run_pipeline_failed"]
    ended_early = [entry for entry in logs if entry["event"] == "run_worker_ended_early"]
    assert [(entry["log_level"], entry["exc_class"], entry["exc_message"]) for entry in ended_early] == [("warning", "TimeoutError", None)]
    assert ended_early[0]["traceback_frames"]
    left = [entry for entry in logs if entry["event"] == "run_worker_failure_left_to_recovery"]
    # Left once for each outage, and said once: the same cause is not logged again.
    assert requests == [run.run_id] * outages
    assert [(entry["run_id"], entry["handed_to_engine"]) for entry in left] == [(run.run_id, True)]
    # Every call that was paid for is admitted and settled, and an outage repeats at most the call of the row in work.
    assert attempts == (len(paid), len(paid))
    assert set(paid) == {1, 2, 3} and len(paid) <= 3 + outages


@pytest.mark.integration
@_bounded
async def test_an_audit_store_held_in_the_middle_of_a_run_costs_it_only_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """The worker waits: no pass is asked for, and no call is paid for twice."""
    held_at: list[int] = []

    def before_a_row() -> None:
        held_at.append(len(held_at))
        if len(held_at) == 2:
            _hold_for_a_while(tmp_path / "data" / "runs" / "audit.db")

    paid = _calls_a_model_for_each_row(monkeypatch, before_a_row)
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(
            tmp_path / "data",
            monkeypatch,
            hold="progress event",
            deployment=deployment,
            snapshot_for_resume=True,
            through_a_transform=True,
        ) as run:
            requests = _early_requests(run, monkeypatch)
            run.release.set()
            await run.until(lambda: run.stored_terminal_events() != [])
            ended, written = _ending(run), sorted(_output_ids(run))
            attempts = _attempts(run)
    assert ended == ("completed", "completed", ["completed"])
    assert written == ["1", "2", "3"]
    assert (paid, attempts) == ([1, 2, 3], (3, 3))
    assert requests == []
    left_or_failed = {"run_worker_failure_left_to_recovery", "run_worker_ended_early", "run_pipeline_failed"}
    assert [entry["event"] for entry in logs if entry["event"] in left_or_failed] == []


@pytest.mark.integration
@_bounded
async def test_a_cancel_during_a_short_outage_of_the_audit_store_ends_the_run_as_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        with _audit_store_held(run):
            run.release.set()
            answer = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
            assert answer.status_code == 200, answer.text
            await asyncio.sleep(_AWAY_SECONDS)
        # No pass is driven from here.
        await run.until(lambda: run.stored_terminal_events() != [])
        ended = _ending(run)
    assert ended == ("interrupted", "cancelled", ["cancelled"])


@pytest.mark.integration
@pytest.mark.parametrize("lock", [False, True], ids=["no answer", "held"])
@_bounded
async def test_an_audit_store_away_while_a_run_still_reads_its_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, lock: bool
) -> None:
    """Nobody can read the rest of the input for the run, so without an answer it ends as failed and is not left. A held lock it waits for."""
    away = threading.Event()
    reader: list[int] = []
    outage = ExitStack()
    real_load = CSVSource.load

    def load(source: CSVSource, ctx: Any) -> Iterator[Any]:
        for number, row in enumerate(real_load(source, ctx), start=1):
            if number == 2:
                if lock:
                    _hold_for_a_while(tmp_path / "data" / "runs" / "audit.db")
                else:
                    reader.append(threading.get_ident())
                    outage.enter_context(_worker_without_a_connection(lambda: reader == [threading.get_ident()] and reader.clear() is None))
                away.set()
            yield row

    monkeypatch.setattr(CSVSource, "load", load)
    # Held at the write of its end, so the run must have ended itself to get here.
    with outage:
        async with _run_with_a_held_write(
            tmp_path / "data", monkeypatch, hold="terminal status", deployment=deployment, snapshot_for_resume=False
        ) as run:
            run.release.set()
            await run.until(lambda: run.stored_terminal_events() != [])
            ended = _ending(run)
            written = sorted(_output_ids(run)) if run.output_file.exists() else []
    assert away.is_set()
    assert reader == []
    if lock:
        assert (ended, written) == (("completed", "completed", ["completed"]), ["1", "2", "3"])
    else:
        assert ended == ("failed", "failed", ["failed"])


@pytest.mark.integration
@pytest.mark.parametrize("cancelled", [False, True], ids=["nobody cancels", "the user cancels meanwhile"])
@_bounded
async def test_an_audit_store_away_past_the_end_of_the_runs_seat_leaves_the_run_to_the_next_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    """The seat cannot be given up in a store that does not answer: it ends by itself, and one pass then finishes the run."""
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        # The passes are made by hand below, so that the order of things is the test's own.
        requests: list[str] = []
        monkeypatch.setattr(run.app.state.execution_service._early_recovery_passes, "request", requests.append)
        with _worker_without_a_connection():
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: not _lease_is_held(run))
            if cancelled:
                answer = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
                assert answer.status_code == 200, answer.text
        assert _ending(run) == ("running", "running", [])
        assert run.terminal_writes() == []
        _let_the_seat_lapse(run)
        await _coordinator(run).recover()
        await run.until(lambda: run.stored_terminal_events() != [])
        ended = _ending(run)
        written = sorted(_output_ids(run)) if run.output_file.exists() else []
    if cancelled:
        assert ended == ("interrupted", "cancelled", ["cancelled"])
        assert len(written) == len(set(written))
    else:
        assert ended == ("completed", "completed", ["completed"])
        assert written == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_an_error_beside_a_healthy_audit_store_still_ends_the_run_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    def broken(_transform: PassThrough, _row: Any, _ctx: Any) -> Any:
        raise RuntimeError("the step is broken")

    monkeypatch.setattr(PassThrough, "process", broken)
    async with _run_with_a_held_write(
        tmp_path / "data",
        monkeypatch,
        hold="terminal status",
        deployment=deployment,
        snapshot_for_resume=True,
        through_a_transform=True,
    ) as run:
        run.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])
        ended = _ending(run)
    assert ended == ("failed", "failed", ["failed"])


def _audit_store_cannot_be_opened(folder: Path) -> None:
    try:
        sqlite3.connect(folder / "no such folder" / "audit.db").close()
    except sqlite3.OperationalError as unopened:
        raise OperationalError("BEGIN IMMEDIATE", {}, unopened) from unopened


def _session_store_is_waited_for_in_vain(_folder: Path) -> None:
    raise SessionStoreWaitEnded


@pytest.mark.integration
@pytest.mark.parametrize("no_answer", [_audit_store_cannot_be_opened, _session_store_is_waited_for_in_vain], ids=["audit", "session"])
@_bounded
async def test_a_store_that_is_away_at_more_takeovers_than_the_limit_does_not_use_up_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_answer: Callable[[Path], None]
) -> None:
    """Each pass can read the run and hands it over; the store is gone by the time the worker asks for the seat."""
    real_resume = service_module.Orchestrator.resume
    away: list[bool] = []
    passes = recovery.HANDOVERS_AT_ONE_EPOCH_LIMIT + 1

    def resume(orchestrator: Any, *args: Any, **kwargs: Any) -> Any:
        if len(away) == passes:
            return real_resume(orchestrator, *args, **kwargs)
        away.append(True)
        no_answer(tmp_path)
        raise AssertionError("the store answered")

    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        await _leave_the_run_to_driven_passes(run, monkeypatch)
        monkeypatch.setattr(service_module.Orchestrator, "resume", resume)
        coordinator = _coordinator(run)
        monkeypatch.setattr(run.app.state.execution_service, "_takeover_got_no_answer", coordinator.takeover_got_no_answer)
        for made in range(1, passes + 1):
            await coordinator.recover()
            await run.until(lambda made=made: len(away) == made)
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: not _lease_is_held(run))
            assert _ending(run) == ("running", "running", [])
        await coordinator.recover()
        await run.until(lambda: run.stored_terminal_events() != [])
        ended, written = _ending(run), sorted(_output_ids(run))
    assert ended == ("completed", "completed", ["completed"])
    assert written == ["1", "2", "3"]
