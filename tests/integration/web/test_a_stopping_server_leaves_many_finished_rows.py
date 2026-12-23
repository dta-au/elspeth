"""What a stopping server does with a live run that has many finished rows waiting for its output.

Through the real routes, execution service, engine, both stores and the
recovery of the next server. Writing those rows first can take longer than a
server has to stop, so the run is left as it is. Only the number of rows that
counts as many, the rows' own step, and which build the next server is are
test-made.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from elspeth.contracts.chat_parts import ChatMessage
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import run_workers_table, token_work_items_table
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.execution import recovery
from elspeth.web.execution import service as service_module
from elspeth.web.execution.settlement import BUILD_CHANGED_IMPLEMENTATION, CONTINUATIONS_USED_UP, NOTHING_WRITTEN
from elspeth.web.sessions.models import runs_table, token_usage_ledger_table
from tests.integration.web import test_execute_terminal_write_held as held_runs
from tests.integration.web.test_a_stopping_server_leaves_its_runs import (
    _STOPPED_IN_ORDER,
    _in_order,
    _next_server,
    _output_ids,
    _stored,
    _stored_error,
    deployment,
)
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.unit.plugins.clients.test_audited_llm_client import FakeOpenAIClient, provider_response

__all__ = ["deployment"]

_LEFT_AS_IT_IS = {**_STOPPED_IN_ORDER, "audit record": "running"}


class _StepThatLetsThrough:
    """Makes the ``passthrough`` step finish as many rows as it is given; the next one waits for the server's stop.

    A row that sees the stop is returned undecided, as a model step does.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: int, *, calls_a_model: bool = False) -> None:
        self.rows = rows
        self.waits = threading.Event()
        self.at_the_stop: Callable[[], None] | None = None
        self.model_calls = 0
        real_process = PassThrough.process

        def process(transform: PassThrough, row: Any, ctx: Any) -> Any:
            if self.rows == 0:
                self.waits.set()
                assert ctx.shutdown_event.wait(120)
                if self.at_the_stop is not None:
                    self.at_the_stop()
                return TransformResult.error({"reason": "shutdown_requested", "error": "stop seen while the call was out"}, retryable=False)
            self.rows -= 1
            if calls_a_model:
                with ThreadPoolExecutor(max_workers=1) as plugin_threads:
                    plugin_threads.submit(self._call_a_model, ctx).result()
            return real_process(transform, row, ctx)

        monkeypatch.setattr(PassThrough, "process", process)

    def _call_a_model(self, ctx: Any) -> None:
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
        self.model_calls += 1

    def let_through(self, rows: int) -> None:
        """Called while no server runs."""
        self.rows = rows
        self.waits.clear()


@pytest.fixture(autouse=True)
def _time_for_several_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held_runs, "_BOUND_SECONDS", 60.0)
    monkeypatch.setattr(held_runs, "_SCENARIO_BOUND_SECONDS", 240.0)


@pytest.fixture
def ten_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    source = tmp_path / "ten_rows.csv"
    source.write_text("id,name,value\n" + "".join(f"{n},row-{n},{n * 10}\n" for n in range(1, 11)))
    monkeypatch.setattr(held_runs, "TEST_CSV", source)
    return [str(n) for n in range(1, 11)]


def _started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, *, input_kept: bool = True) -> Any:
    return _run_with_a_held_write(
        tmp_path / "data",
        monkeypatch,
        hold="progress event",
        deployment=deployment,
        snapshot_for_resume=input_kept,
        through_a_transform=True,
    )


async def _stop_at_the_waiting_row(run: _HeldRun, step: _StepThatLetsThrough) -> None:
    run.release.set()
    await run.until(step.waits.is_set)
    await run.app_lifetime.aclose()


def _seat_is_free(run: _HeldRun) -> bool:
    with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db:
        return RecorderFactory(db).run_coordination.live_leader(run_id=run.run_id) is None


def _let_the_claims_of_ended_servers_lapse(run: _HeldRun) -> None:
    """A continued run claims its finished rows for the output; the next server gets such a row when that claim ends, 300 s at most."""
    now = datetime.now(UTC)
    with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db, db.write_connection() as conn:
        ended = select(run_workers_table.c.worker_id).where(run_workers_table.c.status == "departed")
        lapsed = conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.status == "leased", token_work_items_table.c.lease_owner.in_(ended))
            .values(lease_expires_at=now - timedelta(seconds=1))
        )
        assert lapsed.rowcount == 4


async def _ended(run: _HeldRun, app: Any) -> tuple[str, list[str]]:
    engine = app.state.session_engine
    await run.until(lambda: _stored(engine, run.run_id)[1] != [])
    return _stored(engine, run.run_id)


def _charged_calls(engine: Any) -> int:
    with engine.connect() as connection:
        return len(connection.execute(select(token_usage_ledger_table)).all())


@pytest.mark.integration
@pytest.mark.parametrize("counts_as_few", [2, 3])
@_bounded
async def test_a_run_is_left_as_it_is_only_when_more_rows_wait_than_a_stop_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str], counts_as_few: int
) -> None:
    """Three rows wait. Either way the engine seat is free at once and every row is in the output once, each call charged once."""
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", counts_as_few)
    step = _StepThatLetsThrough(monkeypatch, 3, calls_a_model=True)
    async with _started(tmp_path, monkeypatch, deployment) as run:
        await _stop_at_the_waiting_row(run, step)
        left = counts_as_few < 3
        assert _in_order(run) == (_LEFT_AS_IT_IS if left else _STOPPED_IN_ORDER)
        assert run.output_file.exists() is not left
        assert _seat_is_free(run)
        assert step.model_calls == 3

        step.let_through(len(ten_rows))
        async with _next_server(run.settings, deployment) as app:
            assert await _ended(run, app) == ("completed", ["completed"])
            assert run.audit_status() == "completed"
            assert sorted(_output_ids(run.output_file), key=int) == ten_rows
            assert (step.model_calls, _charged_calls(app.state.session_engine)) == (len(ten_rows), len(ten_rows))


@pytest.mark.integration
@_bounded
async def test_the_page_of_a_run_left_as_it_is_says_that_no_rows_were_written_when_another_build_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str]
) -> None:
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", 0)
    step = _StepThatLetsThrough(monkeypatch, 3)
    async with _started(tmp_path, monkeypatch, deployment) as run:
        await _stop_at_the_waiting_row(run, step)
        assert _in_order(run) == _LEFT_AS_IT_IS

        monkeypatch.setattr(service_module, "runtime_implementation_fingerprint", lambda _snapshot: "0" * 64)
        async with _next_server(run.settings, deployment) as app:
            assert await _ended(run, app) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"
            assert _stored_error(app.state.session_engine, run.run_id) == f"{BUILD_CHANGED_IMPLEMENTATION.message} {NOTHING_WRITTEN}"
            assert not run.output_file.exists()


@pytest.mark.integration
@pytest.mark.parametrize("why", ["its input was not kept", "the audit store gives no answer"])
@_bounded
async def test_a_run_with_many_rows_is_still_ended_in_order_when_it_is_not_known_to_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str], why: str
) -> None:
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", 0)
    input_kept = why != "its input was not kept"
    step = _StepThatLetsThrough(monkeypatch, 3)
    async with _started(tmp_path, monkeypatch, deployment, input_kept=input_kept) as run:
        if input_kept:

            def no_answer(*_args: Any) -> bool:
                raise OperationalError("SELECT", {}, sqlite3.OperationalError("database is locked"))

            monkeypatch.setattr(recovery, "leaves_it_to_the_next_server", no_answer)
        await _stop_at_the_waiting_row(run, step)
        assert _in_order(run) == _STOPPED_IN_ORDER
        assert _output_ids(run.output_file) == ["1", "2", "3"]


@pytest.mark.integration
@pytest.mark.parametrize("step_of_the_write", ["inspect_effect", "commit_effect"], ids=["its preparation", "its publication"])
@_bounded
async def test_a_run_whose_output_write_has_begun_is_not_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str], step_of_the_write: str
) -> None:
    """The next server would have to wait until that write's lease ends."""
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", 0)
    step = _StepThatLetsThrough(monkeypatch, len(ten_rows))
    writing, go_on = threading.Event(), threading.Event()
    real_step = {"inspect_effect": CSVSink.inspect_effect, "commit_effect": CSVSink.commit_effect}[step_of_the_write]

    def held_step(sink: CSVSink, *args: Any, **kwargs: Any) -> Any:
        writing.set()
        assert go_on.wait(60)
        return real_step(sink, *args, **kwargs)

    def left(run: _HeldRun) -> bool:
        with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db:
            return recovery.leaves_it_to_the_next_server(db, run.run_id)

    async with _started(tmp_path, monkeypatch, deployment) as run:
        assert left(run)
        monkeypatch.setattr(CSVSink, step_of_the_write, held_step)
        run.release.set()
        await run.until(writing.is_set)
        try:
            assert not left(run)
        finally:
            go_on.set()
        await run.until(lambda: run.stored_terminal_events() == ["completed"])
        assert step.rows == 0


@pytest.mark.integration
@_bounded
async def test_a_cancel_stored_while_the_server_leaves_a_run_ends_it_on_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str]
) -> None:
    """Another server took the cancel, too late for this one to read it."""
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", 0)
    step = _StepThatLetsThrough(monkeypatch, 3)
    async with _started(tmp_path, monkeypatch, deployment) as run:

        def store_the_cancel() -> None:
            with run.session_engine.begin() as connection:
                connection.execute(update(runs_table).where(runs_table.c.id == run.run_id).values(cancel_requested_at=datetime.now(UTC)))

        step.at_the_stop = store_the_cancel
        await _stop_at_the_waiting_row(run, step)
        assert _in_order(run) == _LEFT_AS_IT_IS

        step.let_through(len(ten_rows))
        async with _next_server(run.settings, deployment) as app:
            assert await _ended(run, app) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"
            assert step.rows == len(ten_rows)


@pytest.mark.integration
@pytest.mark.parametrize("rows_for_each_server", [1, 0], ids=["gets further each time", "repeats the same row"])
@_bounded
async def test_only_a_run_that_stops_getting_further_ends_after_many_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, ten_rows: list[str], rows_for_each_server: int
) -> None:
    """Five stops in a row, more than the ceiling. A run that gets further each time is completed by the sixth server.

    From the second stop on, the run is left with rows that a server had claimed for the output.
    """
    monkeypatch.setattr(recovery, "ROWS_WRITTEN_AT_A_STOP", 0)
    monkeypatch.setattr(recovery, "RESUME_LEADER_EPOCH_CEILING", 3)
    step = _StepThatLetsThrough(monkeypatch, 1)
    async with _started(tmp_path, monkeypatch, deployment) as run:
        await _stop_at_the_waiting_row(run, step)
        assert _in_order(run) == _LEFT_AS_IT_IS

        further_stops = 0
        while further_stops < 4:
            step.let_through(rows_for_each_server)
            async with _next_server(run.settings, deployment):
                await run.until(lambda: step.waits.is_set() or _stored(run.session_engine, run.run_id)[1] != [])
                if _stored(run.session_engine, run.run_id)[1] != []:
                    break
            further_stops += 1

        if rows_for_each_server == 0:
            assert further_stops < 4
            assert _stored(run.session_engine, run.run_id) == ("cancelled", ["cancelled"])
            assert _stored_error(run.session_engine, run.run_id) == f"{CONTINUATIONS_USED_UP.message} {NOTHING_WRITTEN}"
            assert not run.output_file.exists()
            return
        assert further_stops == 4
        assert _in_order(run) == _LEFT_AS_IT_IS
        step.let_through(len(ten_rows))
        async with _next_server(run.settings, deployment) as app:
            await run.until(lambda: step.rows == 5)
            _let_the_claims_of_ended_servers_lapse(run)
            assert await _ended(run, app) == ("completed", ["completed"])
            assert sorted(_output_ids(run.output_file), key=int) == ten_rows
