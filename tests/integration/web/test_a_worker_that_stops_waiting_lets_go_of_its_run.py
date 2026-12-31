"""A worker that stops waiting for its session store leaves its run running, and the same server goes on with it.

Through the real routes, execution service, engine, both stores and the
recovery task the application starts. The store is back at once, so nothing
but the worker's own decision keeps the run from being recorded as failed.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.chat_parts import ChatMessage
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.schemas import RunEvent
from elspeth.web.sessions import service as session_service_module
from elspeth.web.sessions.models import quota_provider_attempts_table, token_usage_ledger_table
from elspeth.web.sessions.protocol import RunEventRecord
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import _output_ids, _started_run_whose_input_is_read
from tests.integration.web.test_run_outlasts_a_session_store_outage import _ModelCallAdmissions
from tests.unit.plugins.clients.test_audited_llm_client import FakeOpenAIClient, provider_response


def _records_when_left(run: _HeldRun, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """What both records say each time a worker leaves the run to the recovery pass."""
    seen: list[tuple[Any, ...]] = []
    early = run.app.state.execution_service._early_recovery_passes
    ask = early.request

    def request(run_id: str) -> None:
        seen.append((run.audit_status(), run.stored_status(), run.stored_terminal_events()))
        ask(run_id)

    monkeypatch.setattr(early, "request", request)
    return seen


@pytest.mark.integration
@_bounded
async def test_a_progress_event_whose_wait_ended_leaves_the_run_and_it_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    refused: list[str] = []
    ended: list[str] = []
    real_left = SessionOperationLease.seconds_left

    def seconds_left(lease: SessionOperationLease) -> float | None:
        # Only the waiting worker sees the lease at its end; the renewal does not.
        if refused and not ended and threading.get_ident() != loop_thread:
            ended.append("once")
            return 0.0
        return real_left(lease)

    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        execution = run.app.state.execution_service
        append = execution._append_run_event

        def append_with_no_answer_once(run_id: str, run_event: RunEvent, **options: Any) -> RunEventRecord:
            if not refused:
                refused.append(run_event.event_type)
                raise OperationalError("INSERT INTO run_events", {}, sqlite3.OperationalError("database is locked"))
            return append(run_id, run_event, **options)

        monkeypatch.setattr(execution, "_append_run_event", append_with_no_answer_once)
        monkeypatch.setattr(SessionOperationLease, "seconds_left", seconds_left)
        left = _records_when_left(run, monkeypatch)
        run.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])

        assert (refused, ended) == (["progress"], ["once"])
        assert left == [("running", "running", [])]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_connection_cut_at_the_commit_of_an_admitted_model_call_leaves_the_run_and_it_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _ModelCallAdmissions(monkeypatch)
    armed = threading.Event()
    written_on: list[Any] = []
    cut: list[Any] = []
    real_begin = session_service_module.begin_provider_attempt_on_connection

    def begin(connection: Any, **kwargs: Any) -> Any:
        attempt = real_begin(connection, **kwargs)
        if armed.is_set():
            written_on.append(connection.connection.dbapi_connection)
        return attempt

    monkeypatch.setattr(session_service_module, "begin_provider_attempt_on_connection", begin)
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    async with _run_with_a_held_write(
        data,
        monkeypatch,
        hold="progress event",
        through_a_transform=True,
        deployment=ActivationTarget(control / "record", "web", 1),
        snapshot_for_resume=True,
    ) as run:
        dialect = run.session_engine.dialect
        real_commit = dialect.do_commit

        def commit_whose_reply_is_lost(connection: Any) -> None:
            real_commit(connection)
            if not cut and written_on and connection.dbapi_connection is written_on[0]:
                cut.append(written_on[0])
                raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(dialect, "do_commit", commit_whose_reply_is_lost)
        left = _records_when_left(run, monkeypatch)
        armed.set()
        run.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])
        await asyncio.sleep(0)

        with run.session_engine.connect() as connection:
            attempts = connection.execute(select(quota_provider_attempts_table)).all()
        print("MEASURED attempts stored", len(attempts), "asked", calls.asked, "unsettled", sum(a.settled_at is None for a in attempts))
        assert len(cut) == 1
        assert left == [("running", "running", [])]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


def _every_row_asks_a_model(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[int]]:
    """Through the real audited client. Returns the row of each request that reached the provider, and the tokens of each answer."""
    asked: list[str] = []
    spent: list[int] = []
    real_process = PassThrough.process

    def process(transform: PassThrough, row: Any, ctx: Any) -> Any:
        provider = FakeOpenAIClient(response=provider_response(content="ok"))
        create = provider.chat.completions.create

        def answer(**request: Any) -> Any:
            asked.append(str(row["id"]))
            reply = create(**request)
            spent.append(reply.usage.prompt_tokens + reply.usage.completion_tokens)
            return reply

        monkeypatch.setattr(provider.chat.completions, "create", answer)
        parent = LLMAuditParent.for_row(
            state_id=ctx.state_id, token_id=ctx.token.token_id, member_token=ctx.require_member_token(), work_item=ctx.require_work_item()
        )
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
    return asked, spent


@pytest.mark.integration
@pytest.mark.parametrize("reply_lost", [True, False])
@_bounded
async def test_a_lost_reply_to_a_settled_model_call_asks_one_row_again_and_charges_every_answer_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply_lost: bool
) -> None:
    """The settlement is stored, only its reply is lost: the row in work is asked again, and no charge is missing or doubled."""
    asked, spent = _every_row_asks_a_model(monkeypatch)
    armed = threading.Event()
    written_on: list[Any] = []
    cut: list[Any] = []
    real_settle = session_service_module.settle_provider_attempt_on_connection

    def settle(connection: Any, **kwargs: Any) -> Any:
        settled = real_settle(connection, **kwargs)
        if armed.is_set():
            written_on.append(connection.connection.dbapi_connection)
        return settled

    monkeypatch.setattr(session_service_module, "settle_provider_attempt_on_connection", settle)
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    async with _run_with_a_held_write(
        data,
        monkeypatch,
        hold="progress event",
        through_a_transform=True,
        deployment=ActivationTarget(control / "record", "web", 1),
        snapshot_for_resume=True,
    ) as run:
        dialect = run.session_engine.dialect
        real_commit = dialect.do_commit

        def commit_whose_reply_is_lost(connection: Any) -> None:
            real_commit(connection)
            if reply_lost and not cut and written_on and connection.dbapi_connection is written_on[0]:
                cut.append(written_on[0])
                raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(dialect, "do_commit", commit_whose_reply_is_lost)
        left = _records_when_left(run, monkeypatch)
        armed.set()
        run.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])

        with run.session_engine.connect() as connection:
            attempts = connection.execute(select(quota_provider_attempts_table)).all()
            ledger = connection.execute(select(token_usage_ledger_table)).all()
        assert len(cut) == int(reply_lost)
        assert left == ([("running", "running", [])] if reply_lost else [])
        assert len(asked) == 3 + int(reply_lost)
        assert set(asked) == {"1", "2", "3"}
        assert len(attempts) == len(ledger) == len(asked)
        assert all(attempt.settled_at is not None for attempt in attempts)
        assert {attempt.ledger_entry_id for attempt in attempts} == {entry.entry_id for entry in ledger}
        assert sum(entry.prompt_tokens + entry.completion_tokens for entry in ledger) == sum(spent)
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert sorted(_output_ids(run)) == ["1", "2", "3"]
