"""Inspect a source fact from a separate process after the writer dies."""

from __future__ import annotations

import multiprocessing
import signal
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import Insert, Update, event, select

from elspeth.contracts import ContractAuditRecord, RunStatus
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.plugin_protocols import SourceProtocol
from elspeth.contracts.types import NodeID
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    node_states_table,
    nodes_table,
    rows_table,
    run_coordination_table,
    run_sources_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.engine.orchestrator.ports import TelemetryManagerProtocol
from elspeth.engine.orchestrator.source_iteration import SourceIterationDriver
from elspeth.engine.orchestrator.source_replay import AuditedSource
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_recorder_with_run
from tests.fixtures.plugins import ListSource
from tests.unit.core.landscape.test_run_source_integrity import _record_end
from tests.unit.engine.test_processor import _make_contract, _make_processor, _make_source_row

CONTRACT_STOPS = ("run_sources", "nodes", "commit_run_sources", "commit_nodes")

FAILURE_STOPS = (
    "rows",
    "tokens",
    "token_outcomes",
    "node_states",
    "before_commit",
    "commit_tokens",
    "commit_token_outcomes",
    "commit_node_states",
    "before_notification",
    "notified",
)


def _writer(url: str, run_id: str, stop: str, pipe: Connection, replay: bool) -> None:
    def observe(point: str) -> None:
        if point == stop:
            pipe.send(point)
            pipe.recv()

    db = LandscapeDB.from_url(url, create_tables=False)
    factory = make_factory(db)
    leader = leader_coordination_token(factory, run_id)
    ctx = make_context(run_id=run_id, landscape=factory.plugin_audit_writer(), coordination_token=leader)
    writes: list[str] = []

    def written(conn: Any, clause: Any, *args: Any) -> None:
        if isinstance(clause, (Insert, Update)):
            name = clause.table.name
            if name in {"rows", "tokens", "token_outcomes", "node_states", "run_sources", "nodes"}:
                writes.append(name)
                observe(name)

    commit = db.engine.dialect.do_commit

    def committing(connection: Any) -> None:
        if writes:
            observe("before_commit")
        commit(connection)
        for name in writes:
            observe(f"commit_{name}")
        writes.clear()

    event.listen(db.engine, "after_execute", written)
    if stop in CONTRACT_STOPS:
        candidate = _make_contract()
        source = Mock(spec=SourceProtocol)
        source.get_schema_contract.return_value = candidate
        audited = AuditedSource("orders", "source-0", (), candidate, "{}", None, None) if replay else None
        with patch.object(db.engine.dialect, "do_commit", committing):
            SourceIterationDriver._record_source_contract(factory, NodeID("source-0"), ctx, source, audited, leader)
        raise AssertionError("contract publication returned before barrier")
    telemetry = Mock(spec=TelemetryManagerProtocol)
    processor = _make_processor(factory, run_id=run_id, source_plugin=ListSource([]), telemetry_manager=telemetry)
    notify = processor._emit_token_completed

    def notifying(*args: Any, **kwargs: Any) -> None:
        observe("before_notification")
        notify(*args, **kwargs)
        telemetry.handle_event.assert_called_once()
        observe("notified")

    with (
        patch.object(db.engine.dialect, "do_commit", committing),
        patch.object(processor, "_emit_token_completed", notifying),
        patch("elspeth.engine.processor.run_boundary_checks", side_effect=FrameworkBugError("source check")),
    ):
        processor.process_row(0, _make_source_row(), [], ctx, source_row_index=7, ingest_sequence=9)


def kill_writer(url: str, run_id: str, stop: str, *, replay: bool = False) -> None:
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_writer, args=(url, run_id, stop, child, replay))
    _kill_at_barrier(process, parent, child, stop)


def _kill_at_barrier(process: multiprocessing.process.BaseProcess, parent: Connection, child: Connection, stop: str) -> None:
    process.start()
    child.close()
    try:
        assert parent.poll(90), (stop, process.exitcode)
        assert parent.recv() == stop
        assert process.is_alive()
    finally:
        if process.is_alive():
            process.kill()
        process.join(30)
        parent.close()
    assert process.exitcode == -signal.SIGKILL


def _delivery_fault(root: Path, pipe: Connection) -> None:
    from tests.integration.pipeline.test_cut_short_source_resume import _Pipeline

    pipeline = _Pipeline(root, "csv", "discard")
    run_id = pipeline.interrupt()

    def before_stamp(_policy, error: BaseException, _sources, **kwargs) -> None:
        assert isinstance(error, FrameworkBugError)
        pipe.send("before_stamp")
        pipe.recv()

    with (
        patch("elspeth.engine.processor.run_boundary_checks", side_effect=FrameworkBugError("delivery fault")),
        patch("elspeth.engine.orchestrator.resume.leaves_run_for_successor", before_stamp),
    ):
        pipeline.resume(run_id)


@pytest.mark.timing_sensitive
def test_cut_short_delivery_fault_before_run_stamp(tmp_path: Path) -> None:
    from elspeth.core.checkpoint.recovery import check_source_lifecycle_resumable
    from elspeth.core.landscape.schema import runs_table, validation_errors_table
    from elspeth.web.execution.accounting import load_run_accounting_from_db

    root = tmp_path / "run"
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    _kill_at_barrier(context.Process(target=_delivery_fault, args=(root, child)), parent, child, "before_stamp")
    with LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False) as db:
        with db.connection() as conn:
            run_id, status = conn.execute(select(runs_table.c.run_id, runs_table.c.status)).one()
            assert status == RunStatus.RUNNING.value
            refusal = conn.execute(select(validation_errors_table)).one()
            assert conn.scalar(select(run_sources_table.c.cut_short_error_id)) == refusal.error_id
        assert check_source_lifecycle_resumable(db, run_id).incomplete_sources == {"primary": "interrupted"}
        (stop,) = make_factory(db).run_status_projection.sources_cut_short(run_id)
        assert stop.reason == refusal.error
        assert load_run_accounting_from_db(db, landscape_run_id=run_id).sources_cut_short == [stop.sentence]


def check_failure_death(url: str, stop: str) -> None:
    with LandscapeDB.from_url(url) as db:
        setup = make_recorder_with_run(db=db, source_node_id="source-0")
        _record_end(setup, "exhausted", None)
        run_id = setup.run_id
    kill_writer(url, run_id, stop)
    with LandscapeDB.from_url(url, create_tables=False) as db, db.write_connection() as conn:
        seat = run_coordination_table.c
        assert conn.execute(select(seat.run_id).where(seat.run_id == run_id).with_for_update()).scalar_one() == run_id
        rows, tokens, outcomes, states, work = (
            conn.execute(select(table).where(table.c.run_id == run_id)).all()
            for table in (rows_table, tokens_table, token_outcomes_table, node_states_table, token_work_items_table)
        )
        assert not work
        lifecycle = conn.execute(select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)).scalar_one()
        if stop in {"rows", "tokens", "token_outcomes", "node_states", "before_commit"}:
            assert lifecycle == "exhausted"
            assert (rows, tokens, outcomes, states) == ([], [], [], [])
        else:
            assert lifecycle == "interrupted"
            [row], [token], [outcome], [state] = rows, tokens, outcomes, states
            assert row.row_id == token.row_id
            assert token.token_id == state.token_id == outcome.token_id
            assert (state.status, state.step_index, state.node_id) == ("failed", 0, row.source_node_id)
            assert (outcome.completed, outcome.outcome, outcome.path) == (1, "failure", "unrouted")


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("stop", FAILURE_STOPS)
def test_failed_source_is_one_fact(tmp_path: Path, stop: str) -> None:
    check_failure_death(f"sqlite:///{tmp_path / 'audit.db'}", stop)


def check_contract_death(url: str, stop: str, replay: bool, preloaded: bool) -> None:
    candidate = _make_contract()
    expected = (ContractAuditRecord.from_contract(candidate).to_json(), candidate.version_hash())
    with LandscapeDB.from_url(url) as db:
        setup = make_recorder_with_run(db=db, source_node_id="source-0")
        run_id = setup.run_id
        setup.run_lifecycle.record_run_source(
            source_node_id=setup.source_node_id,
            source_name="orders",
            plugin_name="source",
            config_hash=fake_sha256("source"),
            lifecycle_state="loading",
            schema_contract=candidate if preloaded else None,
            coordination_token=setup.coordination_token,
        )
    kill_writer(url, run_id, stop, replay=replay)
    with LandscapeDB.from_url(url, create_tables=False) as db, db.write_connection() as conn:
        seat, source, node = run_coordination_table.c, run_sources_table.c, nodes_table.c
        assert conn.execute(select(seat.run_id).where(seat.run_id == run_id).with_for_update()).scalar_one() == run_id
        saved = conn.execute(select(source.schema_contract_json, source.schema_contract_hash).where(source.run_id == run_id)).one()
        output = conn.execute(select(node.output_contract_json, node.output_contract_hash).where(node.run_id == run_id)).one()
        if stop in {"commit_run_sources", "commit_nodes"}:
            assert saved == output == expected
        else:
            assert saved == (expected if preloaded else (None, None))
            assert output == (None, None)


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("stop", CONTRACT_STOPS)
@pytest.mark.parametrize("replay,preloaded", [(False, False), (True, False), (True, True)])
def test_first_source_contract_is_one_fact(tmp_path: Path, stop: str, replay: bool, preloaded: bool) -> None:
    check_contract_death(f"sqlite:///{tmp_path / 'audit.db'}", stop, replay, preloaded)


def check_intake_transactions(url: str, fact: str) -> None:
    """Count successful commits containing the writes of one intake decision."""
    with LandscapeDB.from_url(url) as db:
        setup = make_recorder_with_run(db=db, source_node_id="source-0")
        leader, factory = setup.coordination_token, setup.factory
        ctx = make_context(run_id=setup.run_id, landscape=factory.plugin_audit_writer(), coordination_token=leader)
        _record_end(setup, "exhausted" if fact == "stamp" else "loading", None)
        source = ListSource([])
        processor = _make_processor(factory, run_id=setup.run_id, source_plugin=source)
        expected = {
            "stamp": {"runs"},
            "failure": {"rows", "tokens", "token_outcomes", "node_states", "run_sources"},
            "contract": {"run_sources", "nodes"},
        }[fact]
        writes: list[str] = []
        committed: list[tuple[str, ...]] = []
        statements = 0
        commit = db.engine.dialect.do_commit

        @event.listens_for(db.engine, "after_cursor_execute")
        def counted(*args: Any) -> None:
            nonlocal statements
            statements += 1

        @event.listens_for(db.engine, "after_execute")
        def written(conn: Any, clause: Any, *args: Any) -> None:
            if isinstance(clause, (Insert, Update)) and clause.table.name in expected:
                writes.append(clause.table.name)

        def committing(connection: Any) -> None:
            commit(connection)
            committed.append(tuple(writes))
            writes.clear()

        with patch.object(db.engine.dialect, "do_commit", committing):
            if fact == "stamp":
                factory.run_lifecycle.complete_run(RunStatus.EMPTY, coordination_token=leader)
            elif fact == "failure":
                with (
                    patch("elspeth.engine.processor.run_boundary_checks", side_effect=FrameworkBugError("source check")),
                    patch("elspeth.core.landscape.execution.node_states.canonical_or_recorded_hash") as fallback,
                    patch("elspeth.core.landscape.data_flow.tokens.canonical_or_recorded_hash") as row_fallback,
                    pytest.raises(FrameworkBugError, match="source check"),
                ):
                    processor.process_row(0, _make_source_row(), [], ctx, source_row_index=0, ingest_sequence=0)
                fallback.assert_not_called()
                row_fallback.assert_not_called()
            else:
                with patch.object(source, "get_schema_contract", return_value=_make_contract()):
                    assert SourceIterationDriver._record_source_contract(factory, NodeID(setup.source_node_id), ctx, source, None, leader)
        print(db.engine.dialect.name, fact, "statements", statements, "commits", committed)
        assert statements > 0
        assert not writes
        assert [set(group) for group in committed if group] == [expected]


@pytest.mark.parametrize("fact", ["stamp", "failure", "contract"])
def test_intake_transactions(tmp_path: Path, fact: str) -> None:
    check_intake_transactions(f"sqlite:///{tmp_path / 'audit.db'}", fact)
