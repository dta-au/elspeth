"""Refused maintenance on enrolled deployments and real recovery points."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, NodeType, RunStatus
from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.sink_effects import SinkEffectMemberCandidate
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.checkpoint.recovery import check_run_status_resumable
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import rows_table as rows
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.schema import sink_effect_members_table as sink_members
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.public_purge import PublicPurgeDeployment, enrolled_deployment
from tests.fixtures.retention import RetentionRun
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_writes import owner_uses
from tests.integration.core._purge_recovery import failed_pipeline

type _Reference = Literal["source_data_ref", "blob_ref", "payload_hash"]


@pytest.fixture
def landscape_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'landscape.db'}"


def _refuse(case: PublicPurgeDeployment) -> None:
    for args in (("--dry-run",), ("--yes",), ("--yes",)):
        case.assert_unchanged("purge", "--retention-days", "90", *args)
    case.assert_unchanged("reconcile-payloads", "--delete", "--yes", "--database-is-current")


def _failed_run_refs(case: PublicPurgeDeployment, run_id: str, *, eof_batch: bool) -> set[str]:
    """Derive expected content from recorded rows and source data, independently of the ledger."""
    with case.db.read_only_connection() as conn:
        refs = set(conn.scalars(select(rows.c.source_data_ref).where(rows.c.run_id == run_id)))
        assert len(refs) == (3 if eof_batch else 2)
        source_input, metadata = conn.execute(
            select(operations.c.input_data_ref, operations.c.output_data_ref).where(
                operations.c.run_id == run_id, operations.c.operation_type == "source_load"
            )
        ).one()
    published = {digest for _, _, _, purpose, _, digest in owner_uses(case.db, "RUN", run_id) if purpose == "CONTENT"}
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

    @pytest.mark.parametrize("eof_batch", [False, True], ids=["snapshot", "eof-batch"])
    def test_refusal_preserves_recovery_point(self, deployment: PublicPurgeDeployment, tmp_path: Path, eof_batch: bool) -> None:
        case = deployment
        run = failed_pipeline(case.db, case.store, tmp_path, eof_batch=eof_batch)
        initial = case.header(run.run_id)
        assert initial.reproducibility_grade == (Grade.FULL_REPRODUCIBLE if eof_batch else Grade.REPLAY_REPRODUCIBLE)
        refs = _failed_run_refs(case, run.run_id, eof_batch=eof_batch)
        assert run.recovery.can_resume(run.run_id, run.graph).can_resume
        _refuse(case)
        assert case.header(run.run_id) == initial
        assert _failed_run_refs(case, run.run_id, eof_batch=eof_batch) == refs
        assert run.recovery.can_resume(run.run_id, run.graph).can_resume
        assert run.recovery.get_resume_point(run.run_id, run.graph) == run.point
        assert not run.sink.results
        with patch.object(files, "read", wraps=files.read) as hydrate:
            assert run.resume().status is RunStatus.COMPLETED
        if not eof_batch:
            hydrate.assert_called()
        assert case.header(run.run_id).status == RunStatus.COMPLETED
        assert run.sink.results == ([{"value": 60, "count": 3}] if eof_batch else [{"q": value} for value in "ABCD"])

    def test_refusal_preserves_admitted_inputs_and_shared_bytes(self, deployment: PublicPurgeDeployment) -> None:
        case = deployment
        case.published_run("expired", b"old", b"shared", grade=Grade.REPLAY_REPRODUCIBLE, critical=True)
        case.published_run("noncritical", b"ancillary", grade=Grade.REPLAY_REPRODUCIBLE, critical=False)
        case.published_run("ungraded", b"ungraded", grade=None, critical=True)
        case.published_run("retained", b"shared", b"recent", grade=Grade.REPLAY_REPRODUCIBLE, critical=True, age_days=None)
        retained = case.header("retained")
        _, immutable = check_run_status_resumable(case.db, "expired")
        assert not immutable.can_resume and immutable.cause is ResumeRefusalCause.RUN_TERMINAL
        _refuse(case)
        for data in (b"old", b"ancillary", b"ungraded"):
            assert case.store.retrieve(sha256(data).hexdigest()) == data
        _, still_terminal = check_run_status_resumable(case.db, "expired")
        assert still_terminal == immutable
        assert case.header("retained") == retained
        reader = DiagnosticPayloadStore(case.db, case.binding.root, run_id="retained")
        for data in (b"shared", b"recent"):
            assert reader.retrieve(sha256(data).hexdigest()) == data
        for run_id in ("expired", "retained"):
            assert (case.binding.namespace, "RUN", run_id, "CONTENT", "", sha256(b"shared").hexdigest()) in owner_uses(
                case.db, "RUN", run_id
            )

    @pytest.mark.parametrize("reference", ["source_data_ref", "blob_ref", "payload_hash"])
    def test_public_purge_preserves_the_last_recorded_reference(self, deployment: PublicPurgeDeployment, reference: _Reference) -> None:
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
        assert before.reproducibility_grade == Grade.REPLAY_REPRODUCIBLE
        assert (envelope == shared) is (reference == "source_data_ref")
        with case.db.read_only_connection() as conn:
            assert conn.scalars(select(rows.c.source_data_ref).where(rows.c.run_id == "retained")).one() == envelope
            if reference == "payload_hash":
                effect, ordinal = conn.execute(select(sink_members.c.effect_id, sink_members.c.ordinal)).one()
                key = canonical_json((effect, ordinal))
            else:
                key = conn.scalars(select(rows.c.row_id).where(rows.c.run_id == "retained")).one()
        site = stable_hash(("retained", owner[0], key)) + stable_hash(owner[1])
        assert {use for use in owner_uses(case.db, "RUN", "retained") if use[-1] == shared} == {
            (case.binding.namespace, "RUN", "retained", "CONTENT", site, shared)
        }
        assert case.store.exists(private) and case.store.exists(shared)
        _refuse(case)
        assert case.header("retained") == before
        _age_completed(case, "retained", 100)
        _refuse(case)
        reader = DiagnosticPayloadStore(case.db, case.binding.root, run_id="retained")
        assert reader.retrieve(shared) == shared_bytes
        if reference == "blob_ref":
            assert json.loads(reader.retrieve(envelope)) == {"blob_ref": shared}
        assert case.store.exists(private) and case.store.exists(envelope)


class TestPublicPurge(PublicPurgeCases):
    """File-backed SQLite."""
