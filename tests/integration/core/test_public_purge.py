"""Retention through the managed CLI and PurgeManager, with real recovery points."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, CursorResult, Delete, Insert, Update, event, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import Determinism, NodeType, RunStatus
from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.sink_effects import SinkEffectMemberCandidate
from elspeth.core.checkpoint.recovery import NonResumableRunError, check_run_status_resumable
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import rows_table as rows
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.schema import sink_effect_members_table as sink_members
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.retention.purge import PurgeManager
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.public_purge import PublicPurgeDeployment, enrolled_deployment
from tests.fixtures.retention import RetentionRun
from tests.fixtures.run_payload_admission import active_run_payload
from tests.integration.core._purge_recovery import failed_pipeline

type _Entry = Literal["cli", "manager"]
type _Reference = Literal["source_data_ref", "blob_ref", "payload_hash"]


@pytest.fixture
def landscape_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'landscape.db'}"


def _purge(case: PublicPurgeDeployment, entry: _Entry, expected: int) -> None:
    if entry == "manager":
        result = PurgeManager(case.db, case.store).purge_payloads(target=case.target, actor_id="operator", retention_days=90)
        assert result.complete and result.exit_code == 0
        assert result.physical_removals == expected
        assert result.absent == result.logical_completions == 0
        return
    assert entry == "cli"
    command = CliRunner().invoke(
        app,
        ["--managed", "purge", "--settings", str(case.settings), "--yes", "--retention-days", "90"],
        env=case.env,
    )
    assert command.exit_code == 0, (command.output, command.exception)


def _failed_run_refs(case: PublicPurgeDeployment, run_id: str, *, eof_batch: bool) -> set[str]:
    """Build the deletion oracle from recorded rows and source data, independently of the ledger."""
    with case.db.read_only_connection() as conn:
        refs = set(conn.scalars(select(rows.c.source_data_ref).where(rows.c.run_id == run_id)))
        assert len(refs) == (3 if eof_batch else 2)
        source_input, metadata = conn.execute(
            select(operations.c.input_data_ref, operations.c.output_data_ref).where(
                operations.c.run_id == run_id, operations.c.operation_type == "source_load"
            )
        ).one()
        published = set(conn.scalars(select(obligations.c.sha256).where(obligations.c.holder_id == run_id)))
    assert source_input is not None
    refs.add(source_input)
    if eof_batch:
        assert metadata is None
    else:
        assert metadata is not None
        reader = DiagnosticPayloadStore(case.db, case.binding.root, run_id=run_id)
        child = json.loads(reader.retrieve(metadata))["source_snapshot_ref"]
        assert reader.retrieve(child)
        refs.update((metadata, child))
    assert len(refs) == (4 if eof_batch else 5)
    assert refs == published
    return refs


def _observe_purge(case: PublicPurgeDeployment, entry: _Entry, removals: dict[str, tuple[str, Grade | None]]) -> None:
    """Read committed state from a separate connection immediately before each real unlink."""
    assert removals
    seen: set[str] = set()
    marks: dict[str, datetime] = {}
    before = {run_id: case.header(run_id) for run_id, _ in set(removals.values())}
    assert all(header.payloads_purged_at is None for header in before.values())
    unlink = os.unlink

    def observe(path: str, *, dir_fd: int) -> None:
        assert path in removals and path not in seen
        run_id, expected_grade = removals[path]
        shard = case.binding.root / path[:2]
        assert os.path.samestat(os.fstat(dir_fd), shard.stat())
        assert sha256((shard / path).read_bytes()).hexdigest() == path
        with observer.begin():
            header = observer.execute(select(runs).where(runs.c.run_id == run_id)).one()
            assert header.payloads_purged_at is not None
            assert marks.setdefault(run_id, header.payloads_purged_at) == header.payloads_purged_at
            assert header.reproducibility_grade == expected_grade
            assert header.completed_at == before[run_id].completed_at
            assert header.status == before[run_id].status
            assert observer.execute(select(permits.c.state).where(permits.c.sha256 == path)).scalar_one() == "ISSUING"
            assert observer.execute(select(digests.c.state).where(digests.c.sha256 == path)).scalar_one() == "DELETING"
            owner = select(retirements.c.holder_id).where(retirements.c.sha256 == path)
            assert observer.execute(owner).scalar_one() == run_id
        seen.add(path)
        unlink(path, dir_fd=dir_fd)

    with case.db.engine.connect() as observer, patch.object(os, "unlink", observe):
        _purge(case, entry, len(removals))
    assert seen == removals.keys()
    for key in seen:
        assert not (case.binding.root / key[:2] / key).exists()
    for run_id, expected_grade in set(removals.values()):
        after = case.header(run_id)
        assert after.payloads_purged_at == marks[run_id] and after.reproducibility_grade == expected_grade
        assert (after.completed_at, after.status) == (before[run_id].completed_at, before[run_id].status)
    with case.db.read_only_connection() as conn:
        assert set(conn.execute(select(permits.c.sha256, permits.c.state))) == {(key, "REMOVED") for key in removals}
        assert set(conn.scalars(select(digests.c.sha256).where(digests.c.state == "DELETED"))) == seen


def _member_run(case: PublicPurgeDeployment, run_id: str, reference: _Reference) -> RetentionRun:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    if reference == "blob_ref":
        graph.add_node("read", node_type=NodeType.TRANSFORM, plugin_name="blob_text_expand", config={"blob_ref_field": "blob_ref"})
        graph.add_edge("source", "read", label="continue")
    if reference == "payload_hash":
        graph.add_node("sink", node_type=NodeType.SINK, plugin_name="json")
        graph.add_edge("source", "sink", label="continue")
    store = active_run_payload(case.db, case.binding.root, run_id, dependencies=PayloadDependencyPlan.from_graph(graph))
    leader = store.authority.token
    assert leader is not None
    factory = make_factory(case.db, payload_store=store)
    factory.data_flow.register_node(
        "csv",
        NodeType.SOURCE,
        "1.0",
        {},
        node_id="source",
        determinism=Determinism.IO_READ,
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        coordination_token=leader,
    )
    if reference == "blob_ref":
        register_test_node(factory.data_flow, run_id, "read", plugin_name="blob_text_expand")
    if reference == "payload_hash":
        register_test_node(factory.data_flow, run_id, "sink", node_type=NodeType.SINK, plugin_name="json")
    return RetentionRun(store, factory, leader)


def _publish_sink_member(run: RetentionRun, data: dict[str, str]) -> str:
    """Keep the source envelope distinct from the bytes supplied to the sink."""
    from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request

    leader = run.leader
    row, token = run.factory.data_flow.create_row_with_token(
        "source", 0, {"row": "retained only"}, source_row_index=0, ingest_sequence=0, coordination_token=leader
    )
    assert row.source_data_ref is not None
    run.factory.execution.begin_node_state(token.token_id, "sink", 1, data, member_token=leader.membership)
    members = resolve_sink_effect_members(run.factory, [SinkEffectMemberCandidate(token_id=token.token_id, row=data)])
    coordinator = SinkEffectCoordinator(factory=run.factory, worker_id=leader.worker_id, coordination_token=leader)
    target = _CumulativeTarget()
    coordinator.execute(_execution_request(leader.run_id, "sink", members), _CumulativeObservableSink(target))
    assert target.published_rows == [[data]]
    return row.source_data_ref


def _age_completed(case: PublicPurgeDeployment, run_id: str, days: int) -> None:
    with case.db.write_connection() as conn:
        completed = read_landscape_decision_time(conn) - timedelta(days=days)
        updated = conn.execute(
            runs.update()
            .where(runs.c.run_id == run_id, runs.c.status == RunStatus.COMPLETED)
            .values(started_at=completed - timedelta(seconds=1), completed_at=completed)
        )
        assert updated.rowcount == 1


class PublicPurgeCases:
    @pytest.fixture
    def deployment(self, landscape_url: str, tmp_path: Path) -> Iterator[PublicPurgeDeployment]:
        with enrolled_deployment(landscape_url, tmp_path) as case:
            yield case

    @pytest.mark.parametrize("entry", ["manager", "cli"])
    @pytest.mark.parametrize("eof_batch", [False, True], ids=["snapshot", "eof-batch"])
    def test_public_purge_mark_and_refuse_revival(
        self, deployment: PublicPurgeDeployment, tmp_path: Path, entry: _Entry, eof_batch: bool
    ) -> None:
        case = deployment
        run = failed_pipeline(case.db, case.store, tmp_path, eof_batch=eof_batch)
        initial = case.header(run.run_id)
        assert initial.reproducibility_grade == (Grade.FULL_REPRODUCIBLE if eof_batch else Grade.REPLAY_REPRODUCIBLE)
        assert initial.payloads_purged_at is None
        refs = _failed_run_refs(case, run.run_id, eof_batch=eof_batch)
        expected = Grade.FULL_REPRODUCIBLE if eof_batch else Grade.ATTRIBUTABLE_ONLY
        _observe_purge(case, entry, dict.fromkeys(refs, (run.run_id, expected)))

        before, seat = case.header(run.run_id), case.seat(run.run_id)
        mutations: list[str] = []

        def record(conn: Connection, statement: object, params: object, options: object, execution: object, result: object) -> None:
            if isinstance(statement, (Insert, Update, Delete)):
                mutations.append(str(statement))

        event.listen(case.db.engine, "after_execute", record)
        try:
            with patch.object(files, "read_held", side_effect=AssertionError("marked resume attempted hydration")):
                check = run.recovery.can_resume(run.run_id, run.graph)
                assert not check.can_resume and check.cause is ResumeRefusalCause.PAYLOADS_PURGED
                with pytest.raises(NonResumableRunError) as denied:
                    run.recovery.get_resume_point(run.run_id, run.graph)
                assert denied.value.cause is ResumeRefusalCause.PAYLOADS_PURGED
                with pytest.raises(NonResumableRunError) as stale:
                    run.resume()
                assert stale.value.cause is ResumeRefusalCause.PAYLOADS_PURGED
                with pytest.raises(NonResumableRunError) as early:
                    RunCoordinationRepository(case.db.engine).acquire_run_leadership(
                        run_id=run.run_id,
                        worker_id=mint_worker_id(run.run_id),
                        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                        entry_point="resume",
                        payload_binding=case.binding,
                    )
                assert early.value.cause is ResumeRefusalCause.PAYLOADS_PURGED
        finally:
            event.remove(case.db.engine, "after_execute", record)
        assert not mutations
        assert (case.header(run.run_id), case.seat(run.run_id)) == (before, seat)
        assert not run.sink.results

    @pytest.mark.parametrize("entry", ["manager", "cli"])
    def test_public_purge_marks_ledger_only_inputs_and_preserves_shared_bytes(
        self, deployment: PublicPurgeDeployment, entry: _Entry
    ) -> None:
        case = deployment
        case.published_run("expired", b"old", b"shared", grade=Grade.REPLAY_REPRODUCIBLE, critical=True)
        case.published_run("noncritical", b"ancillary", grade=Grade.REPLAY_REPRODUCIBLE, critical=False)
        case.published_run("ungraded", b"ungraded", grade=None, critical=True)
        case.published_run("retained", b"shared", b"recent", grade=Grade.REPLAY_REPRODUCIBLE, critical=True, age_days=None)
        retained = case.header("retained")
        _, immutable = check_run_status_resumable(case.db, "expired")
        assert not immutable.can_resume and immutable.cause is ResumeRefusalCause.RUN_TERMINAL
        _observe_purge(
            case,
            entry,
            {
                sha256(b"old").hexdigest(): ("expired", Grade.ATTRIBUTABLE_ONLY),
                sha256(b"ancillary").hexdigest(): ("noncritical", Grade.REPLAY_REPRODUCIBLE),
                sha256(b"ungraded").hexdigest(): ("ungraded", None),
            },
        )
        _, still_terminal = check_run_status_resumable(case.db, "expired")
        assert still_terminal == immutable
        assert case.header("retained") == retained
        reader = DiagnosticPayloadStore(case.db, case.binding.root, run_id="retained")
        for data in (b"shared", b"recent"):
            assert reader.retrieve(sha256(data).hexdigest()) == data
        with case.db.read_only_connection() as conn:
            owners = select(obligations.c.holder_id, obligations.c.retirement_id.is_not(None)).where(
                obligations.c.sha256 == sha256(b"shared").hexdigest()
            )
            assert set(conn.execute(owners)) == {("expired", True), ("retained", False)}

    @pytest.mark.parametrize("entry", ["manager", "cli"])
    @pytest.mark.parametrize("reference", ["source_data_ref", "blob_ref", "payload_hash"])
    def test_public_purge_preserves_the_last_recorded_reference(
        self, deployment: PublicPurgeDeployment, entry: _Entry, reference: _Reference
    ) -> None:
        case = deployment
        data = {"row": "shared bytes"}
        shared_bytes = b'{"row":"shared bytes"}'
        expired = _member_run(case, "expired", "source_data_ref")
        shared = expired.row(0, data)
        assert shared == sha256(shared_bytes).hexdigest()
        private = expired.row(1, {"row": "expired only"})
        expired.finish(grade=Grade.REPLAY_REPRODUCIBLE)
        _age_completed(case, "expired", 100)

        retained = _member_run(case, "retained", reference)
        if reference == "payload_hash":
            envelope = _publish_sink_member(retained, data)
            with case.db.read_only_connection() as conn:
                assert conn.scalars(select(sink_members.c.payload_hash).where(sink_members.c.run_id == "retained")).one() == shared
            owner = ("sink_effect_members", "payload_hash")
        elif reference == "blob_ref":
            envelope = retained.row(0, {"blob_ref": shared})
            owner = ("rows", '["scalar","read","blob_ref",null]')
        else:
            envelope = retained.row(0, data)
            owner = ("rows", "source_data_ref")
        retained.finish(grade=Grade.REPLAY_REPRODUCIBLE)
        _age_completed(case, "retained", 1)
        before = case.header("retained")
        assert before.payloads_purged_at is None and before.reproducibility_grade == Grade.REPLAY_REPRODUCIBLE
        assert (envelope == shared) is (reference == "source_data_ref")
        with case.db.read_only_connection() as conn:
            assert conn.scalars(select(rows.c.source_data_ref).where(rows.c.run_id == "retained")).one() == envelope
            # An additional association could mask loss of the one under test.
            links = (
                select(publications.c.owner_table, associations.c.field_name)
                .join_from(publications, associations, publications.c.publication_id == associations.c.publication_id)
                .where(publications.c.holder_id == "retained", associations.c.sha256 == shared)
            )
            assert conn.execute(links).one() == owner
        assert case.store.exists(private) and case.store.exists(shared)
        _observe_purge(case, entry, {private: ("expired", Grade.ATTRIBUTABLE_ONLY)})
        assert case.store.exists(shared)
        reader = DiagnosticPayloadStore(case.db, case.binding.root, run_id="retained")
        assert reader.retrieve(shared) == shared_bytes
        if reference == "blob_ref":
            assert json.loads(reader.retrieve(envelope)) == {"blob_ref": shared}
        assert case.header("retained") == before
        with case.db.read_only_connection() as conn:
            holders = select(obligations.c.holder_id, obligations.c.retirement_id.is_not(None)).where(obligations.c.sha256 == shared)
            assert sorted(conn.execute(holders).tuples()) == [("expired", True), ("retained", False)]

        _age_completed(case, "retained", 100)
        _purge(case, entry, len({shared, envelope}))
        assert case.header("retained").payloads_purged_at is not None
        assert not case.store.exists(shared) and not case.store.exists(envelope)
        with case.db.read_only_connection() as conn:
            assert sorted(conn.execute(holders).tuples()) == [("expired", True), ("retained", True)]
            assert conn.scalars(select(permits.c.state).where(permits.c.sha256 == shared)).one() == "REMOVED"

    @pytest.mark.parametrize("eof_batch", [False, True], ids=["snapshot", "eof-batch"])
    def test_resume_guard_rechecks_a_crossing_mark_and_intact_retry_completes(
        self, deployment: PublicPurgeDeployment, tmp_path: Path, eof_batch: bool
    ) -> None:
        """Force the crossing inside the locked transaction, then prove rollback and real recovery."""
        case = deployment
        run = failed_pipeline(case.db, case.store, tmp_path, eof_batch=eof_batch)
        before, seat = case.header(run.run_id), case.seat(run.run_id)
        updates: list[tuple[str, int]] = []

        def cross(
            conn: Connection, statement: object, params: object, options: object, execution: object, result: CursorResult[Any]
        ) -> None:
            if isinstance(statement, Update) and statement.table in (runs, seats):
                updates.append((statement.table.name, result.rowcount))
                if statement.table is seats:
                    conn.execute(
                        runs.update().where(runs.c.run_id == run.run_id).values(payloads_purged_at=read_landscape_decision_time(conn))
                    )

        event.listen(case.db.engine, "after_execute", cross)
        try:
            with pytest.raises(NonResumableRunError) as crossed:
                run.resume()
        finally:
            event.remove(case.db.engine, "after_execute", cross)
        assert crossed.value.cause is ResumeRefusalCause.PAYLOADS_PURGED
        assert updates == [(seats.name, 1), (runs.name, 1), (runs.name, 0)]
        assert (case.header(run.run_id), case.seat(run.run_id)) == (before, seat)
        with patch.object(files, "read_held", wraps=files.read_held) as hydrate:
            assert run.resume().status is RunStatus.COMPLETED
        if not eof_batch:
            hydrate.assert_called()
        assert case.header(run.run_id).status == RunStatus.COMPLETED
        assert run.sink.results == ([{"value": 60, "count": 3}] if eof_batch else [{"q": value} for value in "ABCD"])


class TestPublicPurge(PublicPurgeCases):
    """File-backed SQLite."""
