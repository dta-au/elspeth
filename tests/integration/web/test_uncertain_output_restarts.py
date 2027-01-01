"""A Web worker reports an uncertain write once, including across server restarts."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import select

from elspeth.contracts.checkpoint import RESUME_NOTICE
from elspeth.contracts.sink_effects import SinkEffectReconcileResult
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import run_coordination_table, runs_table, sink_effect_attempts_table, sink_effects_table
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.web.coordination.contracts import RunSagaState
from elspeth.web.sessions.models import run_events_table, session_operation_fences_table
from tests.fixtures.landscape import expire_sink_effect_lease
from tests.helpers.recovered_run_app import _kill_at, ended, recovery_app, request


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_projection", [False, True])
async def test_uncertain_output_releases_the_worker_and_survives_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_projection: bool
) -> None:
    (run,) = await _kill_at(CSVSink, "commit_effect", monkeypatch, tmp_path, 1, with_step=False)
    server = recovery_app(tmp_path)
    url = server.state.settings.get_landscape_url()
    sessions = Path(server.state.session_engine.url.database)
    snapshot = tmp_path / "before-projection.db"
    if lost_projection:
        with closing(sqlite3.connect(sessions)) as live, closing(sqlite3.connect(snapshot)) as copy:
            live.backup(copy)
    with LandscapeDB.from_url(url, create_tables=False) as db:
        with db.read_only_connection() as conn:
            effect_id = conn.execute(select(sink_effects_table.c.effect_id)).scalar_one()
        expire_sink_effect_lease(db.engine, effect_id)

    checking, release = Event(), Event()

    def unknown(*args: object) -> SinkEffectReconcileResult:
        checking.set()
        assert release.wait(60)
        return SinkEffectReconcileResult.unknown(evidence={"classification": "divergent"})

    monkeypatch.setattr(CSVSink, "reconcile_effect", unknown)
    async with server.router.lifespan_context(server):
        try:
            assert await asyncio.to_thread(checking.wait, 60)
            (listed,) = (await request(server, "GET", f"/api/sessions/{run.session_id}/runs")).json()
            status = (await request(server, "GET", f"/api/runs/{run.id}")).json()
            for answer in (listed, status):
                assert answer["status"] == "running" and answer["resume_notice"] == RESUME_NOTICE
        finally:
            release.set()
        failed = await ended(server, run)
        assert failed.status == "failed"
        async with asyncio.timeout(60):
            while failed.saga_state is not RunSagaState.TERMINAL:
                await asyncio.sleep(0.05)
                failed = await server.state.session_service.get_run(run.id)

    def state() -> tuple[int, list[str]]:
        with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as conn:
            assert conn.execute(select(runs_table.c.status)).scalar_one() == "failed"
            epoch, leader = conn.execute(select(run_coordination_table.c.leader_epoch, run_coordination_table.c.leader_worker_id)).one()
            assert leader is None
            return epoch, sorted(conn.execute(select(sink_effect_attempts_table.c.attempt_id)).scalars())

    stopped = state()
    attempts = sink_effect_attempts_table.c
    with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as conn:
        lost = conn.execute(select(attempts.attempt_id).where(attempts.action == "commit", attempts.state == "response_lost")).scalar_one()
    if lost_projection:
        # The worker died after Landscape failed the run and before the
        # Sessions transaction. Repair that projection without another send.
        with closing(sqlite3.connect(snapshot)) as copy, closing(sqlite3.connect(sessions)) as live:
            copy.backup(live)
        repair = recovery_app(tmp_path)
        async with repair.router.lifespan_context(repair):
            failed = await ended(repair, run)
            assert failed.status == "failed"
        assert state()[1] == stopped[1]
        stopped = state()
    for _ in range(3):
        restarted = recovery_app(tmp_path)
        async with restarted.router.lifespan_context(restarted):
            assert await restarted.state.session_service.get_run(run.id) == failed
            (listed,) = (await request(restarted, "GET", f"/api/sessions/{run.session_id}/runs")).json()
            assert listed["resume_notice"] == RESUME_NOTICE
            with restarted.state.session_engine.connect() as conn:
                assert conn.execute(select(session_operation_fences_table.c.released_at)).scalar_one() is not None
                event = conn.execute(select(run_events_table.c.data).where(run_events_table.c.event_type == "failed")).scalar_one()
        assert state() == stopped
    assert failed.error is not None
    for text in (failed.error, event["detail"]):
        assert "Output 'primary'" in text and "output.csv" in text and "row 1" in text
        assert "sink_primary_" not in text and "get_sink_effect_history" not in text
        assert "person must check" in text and "run it again" not in text and "start a new run" not in text
        assert str(tmp_path) not in text
        assert f"attempt {lost}" in text
        assert text.endswith("For a separate repair run, include only the rows you verified are missing.")


def test_web_names_a_file_safely_and_points_to_a_person_for_a_long_list() -> None:
    from elspeth.contracts.results import ArtifactDescriptor
    from elspeth.contracts.sink_effects import UncertainWrite
    from elspeth.core.landscape.sink_effect_diagnostics import _uncertain_rows, uncertainty_message

    path = ArtifactDescriptor.for_file("/private/Überweisungen Mai\n.csv", "a" * 64, 1).path_or_uri
    rows = _uncertain_rows(range(0, 130, 2), whole=False)
    write = UncertainWrite("e" * 64, "out", path, rows)
    web = uncertainty_message([write], web=True)
    cli = uncertainty_message([write], web=False)
    for message in (web, cli):
        assert "Überweisungen Mai\\n.csv" in message and "\n" not in message
        assert "UNKNOWN" not in message and "row 1" in message
    assert "operator" in web and "get_sink_effect_history" not in web and "/private" not in web
    assert "/private" in cli and "get_sink_effect_history" in cli
    assert _uncertain_rows(range(0, 128, 2), whole=False).endswith(", 127")
    assert _uncertain_rows([5, 3, 1, 2, 4, 4, 0], whole=False) == "rows 1-6"


def test_web_keeps_the_uncertain_output_when_another_write_fails() -> None:
    from elspeth.contracts.sink_effects import UncertainWrite
    from elspeth.engine.executors.sink_effects import note_uncertain_outputs
    from elspeth.web.execution.service import _sanitize_error_for_client

    error = ValueError("provider detail")
    error.add_note("unrelated note")
    note_uncertain_outputs(error, [UncertainWrite("ref", "out", "file:///private/x.csv", "row 2")])
    message = _sanitize_error_for_client(error)
    assert "ValueError" in message and "Output 'out', file 'x.csv', row 2" in message
    assert "provider detail" not in message and "unrelated note" not in message and "/private" not in message
    assert "Independent writes finished" not in message
