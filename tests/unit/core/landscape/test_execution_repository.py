"""Direct unit tests for ExecutionRepository.

Tests exercise the repository directly (not through RecorderFactory delegation)
to verify audit integrity checks, edge cases, and crash paths that the delegation
tests don't cover.

The _make_repo() helper returns (LandscapeDB, ExecutionRepository, RecorderFactory)
— the factory is used for graph setup only (register_node, create_row, create_token),
while the repo is tested directly.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar

import pytest
from _pytest.mark import ParameterSet
from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import Select, Update

from elspeth.contracts import (
    BatchStatus,
    CallStatus,
    CallType,
    FrameKind,
    FrameworkBugError,
    NodeStateCompleted,
    NodeStateFailed,
    NodeStateOpen,
    NodeStatePending,
    NodeStateStatus,
    NodeType,
    RoutingMode,
    RoutingSpec,
    TriggerType,
)
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, NodeAttempt
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError, ConfigGateReason, ExecutionError, TransformSuccessReason
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB, run_coordination_repository
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.batches import add_batch_member_guarded
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.model_loaders import (
    ArtifactLoader,
    BatchLoader,
    BatchMemberLoader,
    CallLoader,
    NodeStateLoader,
    OperationLoader,
    RoutingEventLoader,
    SinkEffectLoader,
    SinkEffectMemberLoader,
    SinkEffectStreamLoader,
)
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction, verify_and_extend_leader_fence
from elspeth.core.landscape.scheduler.work_items import item_from_mapping
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    batch_members_table,
    node_states_table,
    payload_uses_table,
    routing_events_table,
    rows_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.testing import make_pipeline_row
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import (
    leader_coordination_token,
    leader_token_for,
    make_factory,
    make_landscape_db,
    make_recorder_with_run,
    register_test_node,
)
from tests.fixtures.run_payload_admission import active_run_payload
from tests.fixtures.stores import MockPayloadStore

_DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


def _leader_token(repo: ExecutionRepository) -> CoordinationToken:
    return leader_token_for(repo._db, "run-1")


def _work_item_for_state(repo: ExecutionRepository, state_id: str) -> TokenWorkItem:
    leader = _leader_token(repo)
    with repo._db.read_only_connection() as conn:
        state = conn.execute(select(node_states_table).where(node_states_table.c.state_id == state_id)).one()
        existing = conn.execute(
            select(token_work_items_table).where(
                token_work_items_table.c.run_id == leader.run_id,
                token_work_items_table.c.token_id == state.token_id,
                token_work_items_table.c.node_id == state.node_id,
            )
        ).one_or_none()
        if existing is not None:
            return item_from_mapping(existing._mapping)
        row = conn.execute(
            select(rows_table)
            .join(tokens_table, rows_table.c.row_id == tokens_table.c.row_id)
            .where(
                tokens_table.c.token_id == state.token_id,
            )
        ).one()
    return TokenSchedulerRepository(repo._db.engine).enqueue_ready_claimed(
        member_token=leader.membership,
        token_id=state.token_id,
        row_id=row.row_id,
        node_id=state.node_id,
        step_index=state.step_index,
        ingest_sequence=row.ingest_sequence,
        row_payload_json="{}",
        lease_owner=leader.worker_id,
        lease_seconds=300,
    )


def _work_item_for_token(factory: RecorderFactory, token_id: str) -> TokenWorkItem:
    leader = leader_coordination_token(factory, "run-1")
    with factory.execution._db.read_only_connection() as conn:
        row = conn.execute(
            select(rows_table).join(tokens_table, rows_table.c.row_id == tokens_table.c.row_id).where(tokens_table.c.token_id == token_id)
        ).one()
        existing = conn.execute(
            select(token_work_items_table).where(
                token_work_items_table.c.token_id == token_id,
                token_work_items_table.c.node_id.is_(None),
            )
        ).one_or_none()
        if existing is not None:
            return item_from_mapping(existing._mapping)
    return factory.scheduler.enqueue_ready_claimed(
        member_token=leader.membership,
        token_id=token_id,
        row_id=row.row_id,
        node_id=None,
        step_index=0,
        ingest_sequence=row.ingest_sequence,
        row_payload_json="{}",
        lease_owner=leader.worker_id,
        lease_seconds=300,
    )


def _register_artifact(repo: ExecutionRepository, *args: Any, **kwargs: Any) -> Any:
    with fenced_leader_transaction(repo._db.engine, token=_leader_token(repo), window_seconds=300, verb="test_artifact") as conn:
        return repo.artifacts.register_artifact(*args, **kwargs, conn=conn)


def _add_batch_member(repo: ExecutionRepository, batch_id: str, token_id: str, ordinal: int) -> Any:
    leader = _leader_token(repo)
    with fenced_leader_transaction(repo._db.engine, token=leader, window_seconds=300, verb="test_batch_member") as conn:
        return add_batch_member_guarded(conn, batch_id=batch_id, token_id=token_id, ordinal=ordinal, expected_run_id=leader.run_id)


def _complete_many(repo: ExecutionRepository, completions: Any, *, conn: Connection | None = None) -> None:
    if conn is not None:
        repo.node_states.complete_node_states_completed_many(completions, conn=conn)
        return
    leader = _leader_token(repo)
    with repo._db.write_connection() as active_conn:
        verify_and_extend_leader_fence(active_conn, token=leader, window_seconds=300, verb="test_complete_many")
        repo.node_states.complete_node_states_completed_many(completions, conn=active_conn)


@dataclass(frozen=True)
class _ReturnedRows:
    rows: list[Any]

    def all(self) -> list[Any]:
        return self.rows


@dataclass(frozen=True)
class _RowcountResult:
    rowcount: int


def _make_repo(
    *,
    run_id: str = "run-1",
    payload_store: MockPayloadStore | None = None,
) -> tuple[LandscapeDB, ExecutionRepository, RecorderFactory]:
    """Create an ExecutionRepository with supporting infrastructure.

    Returns (db, repo, factory) — factory is for graph setup only.
    """
    db = make_landscape_db()
    ops = DatabaseOps(db)
    repo = ExecutionRepository(
        db,
        ops,
        node_state_loader=NodeStateLoader(),
        routing_event_loader=RoutingEventLoader(),
        call_loader=CallLoader(),
        operation_loader=OperationLoader(),
        batch_loader=BatchLoader(),
        batch_member_loader=BatchMemberLoader(),
        artifact_loader=ArtifactLoader(),
        sink_effect_loader=SinkEffectLoader(),
        sink_effect_member_loader=SinkEffectMemberLoader(),
        sink_effect_stream_loader=SinkEffectStreamLoader(),
        payload_store=payload_store,
    )
    factory = make_factory(db)
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    factory.data_flow.register_node(
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=_DYNAMIC_SCHEMA,
        coordination_token=leader_coordination_token(factory, run_id),
    )
    factory.data_flow.register_node(
        plugin_name="transform",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={},
        node_id="transform-1",
        schema_config=_DYNAMIC_SCHEMA,
        coordination_token=leader_coordination_token(factory, run_id),
    )
    factory.data_flow.register_node(
        plugin_name="aggregator",
        node_type=NodeType.AGGREGATION,
        plugin_version="1.0",
        config={},
        node_id="agg-1",
        schema_config=_DYNAMIC_SCHEMA,
        coordination_token=leader_coordination_token(factory, run_id),
    )
    factory.data_flow.register_node(
        plugin_name="csv_sink",
        node_type=NodeType.SINK,
        plugin_version="1.0",
        config={},
        node_id="sink-0",
        schema_config=_DYNAMIC_SCHEMA,
        coordination_token=leader_coordination_token(factory, run_id),
    )
    return db, repo, factory


def _make_repo_with_token(
    *,
    run_id: str = "run-1",
    payload_store: MockPayloadStore | None = None,
) -> tuple[LandscapeDB, ExecutionRepository, RecorderFactory, str]:
    """Create repo with a token ready for processing."""
    db, repo, factory = _make_repo(run_id=run_id, payload_store=payload_store)
    factory.data_flow.create_row_with_token(
        "source-0",
        0,
        {"name": "test"},
        row_id="row-1",
        source_row_index=0,
        ingest_sequence=0,
        token_id="tok-1",
        coordination_token=leader_coordination_token(factory, run_id),
    )
    return db, repo, factory, "tok-1"


def _bound_execution(tmp_path: Path) -> tuple[ExecutionRepository, RunPayloadStore]:
    """Create the operation and call parents on a promoted RUN."""
    db = make_landscape_db()
    graph = ExecutionGraph()
    nodes = (
        ("source-0", NodeType.SOURCE, "csv"),
        ("transform-1", NodeType.TRANSFORM, "transform"),
        ("sink-0", NodeType.SINK, "csv_sink"),
    )
    for name, kind, plugin in nodes:
        graph.add_node(name, node_type=kind, plugin_name=plugin)
    graph.add_edge("source-0", "transform-1", label="continue")
    graph.add_edge("transform-1", "sink-0", label="continue")
    store = replace(active_run_payload(db, tmp_path / "payloads", "run-1"), dependencies=PayloadDependencyPlan.from_graph(graph))
    factory = RecorderFactory(db, payload_store=store)
    for name, kind, plugin in nodes:
        register_test_node(factory.data_flow, "run-1", name, node_type=kind, plugin_name=plugin)
    leader = _leader_token(factory.execution)
    row, token = factory.data_flow.create_row_with_token(
        "source-0",
        0,
        {"name": "test"},
        source_row_index=0,
        ingest_sequence=0,
        token_id="tok-1",
        coordination_token=leader,
    )
    factory.scheduler.enqueue_ready_claimed(
        member_token=leader.membership,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id="transform-1",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=TokenSchedulerRepository.serialize_row_payload(make_pipeline_row({"name": "test"})),
        lease_owner=leader.worker_id,
        lease_seconds=300,
    )
    return factory.execution, store


class _TrackingPayloadStore(MockPayloadStore):
    """Mock payload store that records store() side effects."""

    def __init__(self) -> None:
        super().__init__()
        self.store_calls: list[str] = []

    def store(self, content: bytes) -> str:
        content_hash = super().store(content)
        self.store_calls.append(content_hash)
        return content_hash


class _FailingPayloadStore(MockPayloadStore):
    """Payload store whose durable write always fails."""

    def store(self, content: bytes) -> str:
        del content
        raise OSError("injected reason-store failure")


# ---------------------------------------------------------------------------
# C1: begin_node_state quarantined=True repr_hash fallback
# ---------------------------------------------------------------------------


class TestBeginNodeStateQuarantined:
    """Tests for quarantined input_data handling in begin_node_state (C1)."""

    def test_nan_input_uses_repr_hash_when_quarantined(self) -> None:
        """NaN in input_data triggers repr_hash fallback when quarantined=True.

        stable_hash rejects NaN (non-canonical per RFC 8785). The quarantine
        path catches the ValueError and falls back to repr_hash.
        """
        _db, repo, _fac, tok = _make_repo_with_token()
        data_with_nan = {"value": float("nan")}
        state = repo.begin_node_state(tok, "transform-1", 1, data_with_nan, quarantined=True, member_token=_leader_token(repo).membership)
        assert isinstance(state, NodeStateOpen)
        assert state.input_hash is not None
        assert len(state.input_hash) > 0

    def test_canonical_input_uses_stable_hash_when_quarantined(self) -> None:
        """Normal input_data uses stable_hash even when quarantined=True.

        The repr_hash fallback only triggers when stable_hash raises.
        """
        _db, repo, _fac, tok = _make_repo_with_token()
        normal_data = {"value": 42}
        state = repo.begin_node_state(tok, "transform-1", 1, normal_data, quarantined=True, member_token=_leader_token(repo).membership)
        assert isinstance(state, NodeStateOpen)
        # Verify it used stable_hash (canonical) not repr_hash
        from elspeth.core.canonical import stable_hash

        expected_hash = stable_hash(normal_data)
        assert state.input_hash == expected_hash

    def test_nan_input_crashes_when_not_quarantined(self) -> None:
        """NaN in input_data raises ValueError when quarantined=False.

        Without the quarantine flag, NaN is a bug in our code (Tier 2 data
        should not contain non-canonical values).
        """
        _db, repo, _fac, tok = _make_repo_with_token()
        data_with_nan = {"value": float("nan")}
        with pytest.raises(ValueError, match=r"[Nn]a[Nn]"):
            repo.begin_node_state(tok, "transform-1", 1, data_with_nan, quarantined=False, member_token=_leader_token(repo).membership)


# ---------------------------------------------------------------------------
# C2: complete_node_state crash paths (post-update validation)
# ---------------------------------------------------------------------------


class TestCompleteNodeStateCrashPaths:
    """Tests for complete_node_state audit integrity checks (C2)."""

    def test_record_completed_node_state_inserts_terminal_state_atomically(self) -> None:
        """Immediate source-style completion should not require an OPEN row first."""
        db, repo, _fac, tok = _make_repo_with_token()

        state = repo.record_completed_node_state(
            token_id=tok,
            node_id="source-0",
            step_index=0,
            input_data={"name": "test"},
            output_data={"name": "test"},
            duration_ms=0,
            coordination_token=_leader_token(repo),
        )

        assert isinstance(state, NodeStateCompleted)
        assert state.token_id == tok
        assert state.node_id == "source-0"
        assert state.step_index == 0
        assert state.status is NodeStateStatus.COMPLETED
        assert state.input_hash == stable_hash({"name": "test"})
        assert state.output_hash == stable_hash({"name": "test"})
        assert state.duration_ms == 0

        with db.read_only_connection() as conn:
            rows = conn.execute(select(node_states_table).where(node_states_table.c.state_id == state.state_id)).mappings().all()

        assert len(rows) == 1
        assert rows[0]["status"] == NodeStateStatus.COMPLETED.value
        assert rows[0]["completed_at"] is not None

    def test_batch_begin_and_complete_success_states_preserves_per_token_rows(self) -> None:
        """Batch sink-state writes must still leave one auditable row per token."""
        db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_row_with_token(
            "source-0",
            1,
            {"name": "second"},
            row_id="row-2",
            source_row_index=1,
            ingest_sequence=1,
            token_id="tok-2",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        states = repo.begin_node_states_many(
            (
                (tok, "sink-0", 2, {"name": "test"}),
                ("tok-2", "sink-0", 2, {"name": "second"}),
            ),
            coordination_token=_leader_token(repo),
        )

        assert [state.token_id for state in states] == [tok, "tok-2"]
        assert all(isinstance(state, NodeStateOpen) for state in states)
        _complete_many(
            repo,
            (
                (states[0].state_id, {"row": {"name": "test"}, "artifact_path": "out.csv", "content_hash": fake_sha256("hash")}, 2.5),
                (states[1].state_id, {"row": {"name": "second"}, "artifact_path": "out.csv", "content_hash": fake_sha256("hash")}, 2.5),
            ),
        )

        with db.read_only_connection() as conn:
            rows = (
                conn.execute(select(node_states_table).where(node_states_table.c.state_id.in_([state.state_id for state in states])))
                .mappings()
                .all()
            )

        assert {row["token_id"] for row in rows} == {tok, "tok-2"}
        assert {row["status"] for row in rows} == {NodeStateStatus.COMPLETED.value}
        assert {row["output_hash"] for row in rows} == {
            stable_hash({"row": {"name": "test"}, "artifact_path": "out.csv", "content_hash": fake_sha256("hash")}),
            stable_hash({"row": {"name": "second"}, "artifact_path": "out.csv", "content_hash": fake_sha256("hash")}),
        }

    def test_batch_complete_chunks_validation_and_readback_state_id_selects(self) -> None:
        """Large batch validation/readback must stay below SQLite parameter ceilings."""
        _db, repo, fac, _tok = _make_repo_with_token()
        state_count = 501
        begin_entries: list[tuple[str, str, int, dict[str, object]]] = []
        for index in range(state_count):
            row_id = f"row-bulk-{index}"
            token_id = f"tok-bulk-{index}"
            fac.data_flow.create_row_with_token(
                "source-0",
                index + 1,
                {"name": f"bulk-{index}"},
                row_id=row_id,
                source_row_index=index + 1,
                ingest_sequence=index + 1,
                token_id=token_id,
                coordination_token=leader_coordination_token(fac, "run-1"),
            )
            begin_entries.append((token_id, "sink-0", 2, {"name": f"bulk-{index}"}))
        states = repo.begin_node_states_many(tuple(begin_entries), coordination_token=_leader_token(repo))

        original_connection = repo._db.write_connection
        observed_select_sizes: list[int] = []

        @contextmanager
        def bounded_state_select_connection():
            with original_connection() as conn:
                original_execute = conn.execute

                def patched_execute(stmt, *args: Any, **kwargs: Any):
                    if isinstance(stmt, Select):
                        compiled = stmt.compile(dialect=conn.dialect, compile_kwargs={"render_postcompile": True})
                        statement = str(compiled)
                        if "FROM node_states" in statement and "node_states.state_id IN" in statement:
                            state_id_param_count = sum(1 for name in compiled.params if name.startswith("state_id_"))
                            observed_select_sizes.append(state_id_param_count)
                            assert state_id_param_count <= 500
                    return original_execute(stmt, *args, **kwargs)

                conn.execute = patched_execute
                yield conn

        repo._db.write_connection = bounded_state_select_connection  # type: ignore[method-assign]

        _complete_many(repo, tuple((state.state_id, {"completed": index}, 1.0) for index, state in enumerate(states)))

        assert sorted(observed_select_sizes) == [1, 1, 500, 500]

    @pytest.mark.parametrize("caller_owns_connection", [False, True], ids=["repository-owned", "caller-owned"])
    def test_complete_node_states_completed_many_skips_prelock_on_sqlite(
        self,
        caller_owns_connection: bool,
    ) -> None:
        """SQLite bulk completion must not issue the no-op FOR UPDATE prelock.

        ``BEGIN IMMEDIATE`` already owns the file's write slot, so the prelock
        locks nothing there; batch atomicity (rowcount mismatch rolls the whole
        completion back) must hold without it.
        """
        db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_row_with_token(
            "source-0",
            1,
            {"name": "second"},
            row_id="row-2",
            source_row_index=1,
            ingest_sequence=1,
            token_id="tok-2",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        state_b = repo.begin_node_state(tok, "sink-0", 2, {"name": "test"}, state_id="state-b", member_token=_leader_token(repo).membership)
        state_a = repo.begin_node_state(
            "tok-2", "sink-0", 2, {"name": "second"}, state_id="state-a", member_token=_leader_token(repo).membership
        )
        completions = (
            (state_b.state_id, {"completed": "b"}, 1.0),
            (state_a.state_id, {"completed": "a"}, 1.0),
            (state_b.state_id, {"completed": "b-duplicate"}, 2.0),
        )
        events: list[tuple[str, str | None]] = []

        def observe_connection(conn: Any) -> None:
            original_execute = conn.execute

            def observed_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
                # Narrow on the concrete SQLAlchemy statement types this repository
                # issues; ``Select._for_update_arg`` is None unless with_for_update()
                # was applied, so the prelock is read directly off the narrowed type.
                if isinstance(stmt, Select) and "FROM node_states" in str(stmt):
                    if stmt._for_update_arg is not None:
                        events.append(("lock", None))
                    else:
                        events.append(("read", None))
                elif isinstance(stmt, Update) and stmt.table is node_states_table:
                    events.append(("update", None))
                return original_execute(stmt, *args, **kwargs)

            conn.execute = observed_execute

        if caller_owns_connection:
            with pytest.raises(LandscapeRecordError, match="affected 2 rows for 3 states"), db.write_connection() as conn:
                observe_connection(conn)
                _complete_many(repo, completions, conn=conn)
        else:
            original_connection = repo._db.write_connection

            @contextmanager
            def observed_write_connection():
                with original_connection() as conn:
                    observe_connection(conn)
                    yield conn

            repo._db.write_connection = observed_write_connection  # type: ignore[method-assign]
            with pytest.raises(LandscapeRecordError, match="affected 2 rows for 3 states"):
                _complete_many(repo, completions)

        assert ("lock", None) not in events
        assert events[0] == ("read", None)
        with db.read_only_connection() as conn:
            statuses = conn.execute(
                select(node_states_table.c.state_id, node_states_table.c.status)
                .where(node_states_table.c.state_id.in_((state_a.state_id, state_b.state_id)))
                .order_by(node_states_table.c.state_id)
            ).all()
        assert statuses == [
            ("state-a", NodeStateStatus.OPEN.value),
            ("state-b", NodeStateStatus.OPEN.value),
        ]

    def test_batch_begin_rowcount_mismatch_rolls_back_inserted_open_states(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A row that the database does not return must abort inside the write transaction."""
        db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_row_with_token(
            "source-0",
            1,
            {"name": "second"},
            row_id="row-2",
            source_row_index=1,
            ingest_sequence=1,
            token_id="tok-2",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        original_connection = run_coordination_repository.begin_write

        @contextmanager
        def one_row_missing_connection(engine):
            with original_connection(engine) as conn:
                original_execute = conn.execute

                def patched_execute(stmt, *args: Any, **kwargs: Any):
                    result = original_execute(stmt, *args, **kwargs)
                    if stmt.is_insert and stmt.table is node_states_table:
                        return _ReturnedRows(result.all()[:1])
                    return result

                conn.execute = patched_execute
                yield conn

        monkeypatch.setattr(run_coordination_repository, "begin_write", one_row_missing_connection)

        with pytest.raises(LandscapeRecordError, match="affected 1 rows for 2 states"):
            repo.begin_node_states_many(
                (
                    (tok, "sink-0", 2, {"name": "test"}),
                    ("tok-2", "sink-0", 2, {"name": "second"}),
                ),
                coordination_token=_leader_token(repo),
            )

        with db.read_only_connection() as conn:
            rows = conn.execute(select(node_states_table.c.token_id).where(node_states_table.c.token_id.in_((tok, "tok-2")))).all()
        assert rows == []

    def test_batch_complete_rejects_already_terminal_state(self) -> None:
        """Batch completion must preserve terminal-state immutability checks."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "sink-0", 2, {"a": 1}, member_token=_leader_token(repo).membership)
        repo.complete_node_state(
            state.state_id, NodeStateStatus.COMPLETED, output_data={"b": 2}, duration_ms=1.0, member_token=_leader_token(repo).membership
        )

        with pytest.raises(AuditIntegrityError, match="already terminal"):
            _complete_many(repo, ((state.state_id, {"b": 3}, 2.0),))

    def test_nonexistent_state_raises_audit_integrity(self) -> None:
        """Completing a nonexistent state must raise AuditIntegrityError.

        The rowcount check in the single-transaction UPDATE catches this.
        """
        _db, repo, _fac, _tok = _make_repo_with_token()
        with pytest.raises(AuditIntegrityError, match="zero rows affected"):
            repo.complete_node_state(
                "nonexistent-state",
                NodeStateStatus.COMPLETED,
                output_data={"result": "ok"},
                duration_ms=10.0,
                member_token=_leader_token(repo).membership,
            )

    def test_completed_node_state_rewrite_raises(self) -> None:
        """Cannot overwrite a COMPLETED node state.

        Regression test for elspeth-2c99c9a451: complete_node_state() lacked the
        terminal-state guard, allowing a completed node state to be silently
        rewritten to FAILED (audit immutability violation).
        """
        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(
            tok,
            "transform-1",
            1,
            {"a": 1},
            state_id="state-term-c",
            attempt=FIRST_NODE_ATTEMPT,
            member_token=_leader_token(repo).membership,
        )
        repo.complete_node_state(
            "state-term-c", NodeStateStatus.COMPLETED, output_data={"b": 2}, duration_ms=5.0, member_token=_leader_token(repo).membership
        )

        from elspeth.contracts.errors import ExecutionError

        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo.complete_node_state(
                "state-term-c",
                NodeStateStatus.FAILED,
                error=ExecutionError(exception="late failure", exception_type="RuntimeError"),
                duration_ms=1.0,
                member_token=_leader_token(repo).membership,
            )

    def test_failed_node_state_rewrite_raises(self) -> None:
        """Cannot overwrite a FAILED node state.

        Same invariant as test_completed_node_state_rewrite_raises but in the
        FAILED→COMPLETED direction.
        """
        from elspeth.contracts.errors import ExecutionError

        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(
            tok,
            "transform-1",
            1,
            {"a": 1},
            state_id="state-term-f",
            attempt=FIRST_NODE_ATTEMPT,
            member_token=_leader_token(repo).membership,
        )
        error = ExecutionError(exception="first failure", exception_type="ValueError")
        repo.complete_node_state(
            "state-term-f", NodeStateStatus.FAILED, error=error, duration_ms=1.0, member_token=_leader_token(repo).membership
        )

        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo.complete_node_state(
                "state-term-f",
                NodeStateStatus.COMPLETED,
                output_data={"b": 2},
                duration_ms=5.0,
                member_token=_leader_token(repo).membership,
            )

    def test_pending_node_state_can_be_completed(self) -> None:
        """PENDING is non-terminal — completing a PENDING state to COMPLETED must succeed."""
        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(
            tok, "transform-1", 1, {"a": 1}, state_id="state-pend", attempt=FIRST_NODE_ATTEMPT, member_token=_leader_token(repo).membership
        )
        repo.complete_node_state("state-pend", NodeStateStatus.PENDING, duration_ms=3.0, member_token=_leader_token(repo).membership)
        result = repo.complete_node_state(
            "state-pend", NodeStateStatus.COMPLETED, output_data={"b": 2}, duration_ms=5.0, member_token=_leader_token(repo).membership
        )
        assert isinstance(result, NodeStateCompleted)

    def test_complete_returns_typed_union(self) -> None:
        """complete_node_state returns the correct typed variant for each status."""
        _db, repo, _fac, tok = _make_repo_with_token()

        # COMPLETED (attempt=0)
        repo.begin_node_state(
            tok, "transform-1", 1, {"a": 1}, state_id="state-c", attempt=FIRST_NODE_ATTEMPT, member_token=_leader_token(repo).membership
        )
        result_c = repo.complete_node_state(
            "state-c", NodeStateStatus.COMPLETED, output_data={"b": 2}, duration_ms=5.0, member_token=_leader_token(repo).membership
        )
        assert isinstance(result_c, NodeStateCompleted)

        # PENDING (attempt=1 to avoid UNIQUE constraint)
        repo.begin_node_state(
            tok,
            "transform-1",
            2,
            {"a": 1},
            state_id="state-p",
            attempt=NodeAttempt(number=1, claim_first=0),
            member_token=_leader_token(repo).membership,
        )
        result_p = repo.complete_node_state(
            "state-p", NodeStateStatus.PENDING, duration_ms=3.0, member_token=_leader_token(repo).membership
        )
        assert isinstance(result_p, NodeStatePending)

        # FAILED (attempt=2 to avoid UNIQUE constraint)
        from elspeth.contracts.errors import ExecutionError

        repo.begin_node_state(
            tok,
            "transform-1",
            3,
            {"a": 1},
            state_id="state-f",
            attempt=NodeAttempt(number=2, claim_first=0),
            member_token=_leader_token(repo).membership,
        )
        error = ExecutionError(exception="test failure", exception_type="ValueError")
        result_f = repo.complete_node_state(
            "state-f", NodeStateStatus.FAILED, error=error, duration_ms=1.0, member_token=_leader_token(repo).membership
        )
        assert isinstance(result_f, NodeStateFailed)


class TestReleasedTokenLookup:
    """Released-only (status COMPLETED) token-scoped read for row_union restore.

    A FAILED closure has completed_at set too, so completion evidence alone
    cannot discriminate — a failure-closed row_union group is not a released
    one.
    """

    def test_find_released_node_state_token_ids_is_token_scoped(self) -> None:
        # The residual shape: two tokens share ONE row at the union node — the
        # released member closed COMPLETED, the late-arrival residual closed
        # FAILED. Row-scoped release evidence sees the row as released; the
        # token-scoped read must admit only the member.
        _db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_token("row-1", token_id="tok-late", coordination_token=leader_coordination_token(fac, "run-1"))

        member = repo.begin_node_state(tok, "transform-1", 1, {"name": "test"}, member_token=_leader_token(repo).membership)
        residual = repo.begin_node_state(
            "tok-late",
            "transform-1",
            1,
            {"name": "test"},
            attempt=NodeAttempt(number=1, claim_first=0),
            member_token=_leader_token(repo).membership,
        )
        repo.complete_node_state(
            member.state_id,
            NodeStateStatus.COMPLETED,
            output_data={"ok": True},
            duration_ms=1.0,
            member_token=_leader_token(repo).membership,
        )
        repo.complete_node_state(
            residual.state_id,
            NodeStateStatus.FAILED,
            error=ExecutionError(exception="late_arrival_after_release", exception_type="RowUnionFailure"),
            duration_ms=1.0,
            member_token=_leader_token(repo).membership,
        )

        reads = fac.barrier_restore
        assert reads.find_released_node_state_token_ids(
            "run-1",
            node_ids=["transform-1"],
            token_ids=["tok-1", "tok-late"],
        ) == frozenset({"tok-1"})
        # Scoped to the requested nodes and tokens; empty node list short-circuits.
        assert reads.find_released_node_state_token_ids("run-1", node_ids=["sink-0"], token_ids=["tok-1", "tok-late"]) == frozenset()
        assert reads.find_released_node_state_token_ids("run-1", node_ids=["transform-1"], token_ids=["tok-late"]) == frozenset()
        assert reads.find_released_node_state_token_ids("run-1", node_ids=[], token_ids=["tok-1"]) == frozenset()


class TestCompleteNodeStateForbiddenFields:
    """Regression tests for elspeth-22e2bca0c1: forbidden fields per status."""

    def test_pending_rejects_output_data(self) -> None:
        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, state_id="s-1", member_token=_leader_token(repo).membership)
        with pytest.raises(ValueError, match=r"PENDING.*must not have output_data"):
            repo.complete_node_state(
                "s-1", NodeStateStatus.PENDING, output_data={"x": 1}, duration_ms=5.0, member_token=_leader_token(repo).membership
            )

    def test_pending_rejects_error(self) -> None:
        from elspeth.contracts.errors import ExecutionError

        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, state_id="s-1", member_token=_leader_token(repo).membership)
        err = ExecutionError(exception="oops", exception_type="ValueError")
        with pytest.raises(ValueError, match=r"PENDING.*must not have error"):
            repo.complete_node_state(
                "s-1", NodeStateStatus.PENDING, error=err, duration_ms=5.0, member_token=_leader_token(repo).membership
            )

    def test_pending_rejects_success_reason(self) -> None:
        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, state_id="s-1", member_token=_leader_token(repo).membership)
        with pytest.raises(ValueError, match=r"PENDING.*must not have success_reason"):
            repo.complete_node_state(
                "s-1",
                NodeStateStatus.PENDING,
                success_reason={"reason": "ok"},
                duration_ms=5.0,
                member_token=_leader_token(repo).membership,
            )  # type: ignore[call-overload]  # intentionally invalid: testing rejection of success_reason with PENDING

    def test_completed_rejects_error(self) -> None:
        from elspeth.contracts.errors import ExecutionError

        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, state_id="s-1", member_token=_leader_token(repo).membership)
        err = ExecutionError(exception="oops", exception_type="ValueError")
        with pytest.raises(ValueError, match=r"COMPLETED.*must not have error"):
            repo.complete_node_state(
                "s-1",
                NodeStateStatus.COMPLETED,
                output_data={"x": 1},
                error=err,
                duration_ms=5.0,
                member_token=_leader_token(repo).membership,
            )

    def test_failed_rejects_success_reason(self) -> None:
        from elspeth.contracts.errors import ExecutionError

        _db, repo, _fac, tok = _make_repo_with_token()
        repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, state_id="s-1", member_token=_leader_token(repo).membership)
        err = ExecutionError(exception="oops", exception_type="ValueError")
        with pytest.raises(ValueError, match=r"FAILED.*must not have success_reason"):
            repo.complete_node_state(
                "s-1",
                NodeStateStatus.FAILED,
                error=err,
                success_reason={"reason": "ok"},
                duration_ms=5.0,
                member_token=_leader_token(repo).membership,
            )  # type: ignore[call-overload]  # intentionally invalid: testing rejection of success_reason with FAILED


# ---------------------------------------------------------------------------
# H5: record_routing_events rowcount=0 AuditIntegrityError
# ---------------------------------------------------------------------------


class TestRecordRoutingEventsRowcount:
    """Test that record_routing_events checks INSERT rowcount (H5)."""

    def test_zero_rowcount_raises_audit_integrity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fake zero rowcount on routing event INSERT raises AuditIntegrityError.

        This simulates a database anomaly where the INSERT succeeds but
        reports zero rows affected.
        """
        _db, repo, fac, tok = _make_repo_with_token()

        # Create a node state and edge so the routing event has valid references
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        routes = [RoutingSpec(edge_id="edge-1", mode=RoutingMode.MOVE)]

        # Fake the connection's execute to return rowcount=0 for INSERTs
        original_connection = run_coordination_repository.begin_write

        @contextmanager
        def mock_connection(engine, **options: Any):
            with original_connection(engine, **options) as conn:
                original_execute = conn.execute

                def patched_execute(stmt, *args: Any, **kwargs: Any):
                    result = original_execute(stmt, *args, **kwargs)
                    # Intercept this payload INSERT; setup and authority writes
                    # retain their real database results.
                    if stmt.is_insert and stmt.table is routing_events_table:
                        return _RowcountResult(rowcount=0)
                    return result

                conn.execute = patched_execute
                yield conn

        monkeypatch.setattr(run_coordination_repository, "begin_write", mock_connection)

        with pytest.raises(AuditIntegrityError, match="affected 0 of 1 rows"):
            repo.record_routing_events(
                state.state_id, routes, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
            )


# ---------------------------------------------------------------------------
# Happy path: begin + complete node state roundtrip
# ---------------------------------------------------------------------------


class TestBeginAndCompleteNodeState:
    """Happy path roundtrip for node state recording via repo."""

    def test_begin_and_complete_roundtrip(self) -> None:
        """Begin a node state, complete it, verify all fields."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)
        assert isinstance(state, NodeStateOpen)
        assert state.status == NodeStateStatus.OPEN
        assert state.token_id == tok

        completed = repo.complete_node_state(
            state.state_id, NodeStateStatus.COMPLETED, output_data={"y": 2}, duration_ms=42.0, member_token=_leader_token(repo).membership
        )
        assert isinstance(completed, NodeStateCompleted)
        assert completed.status == NodeStateStatus.COMPLETED
        assert completed.duration_ms == 42.0
        assert completed.output_hash is not None


# ---------------------------------------------------------------------------
# Call recording through repo
# ---------------------------------------------------------------------------


class TestRecordCall:
    """Basic call recording through ExecutionRepository."""

    def test_record_call_roundtrip(self) -> None:
        """Record a call and verify it's retrievable."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)

        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )
        assert idx == 0

        call = repo.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": "hello"}),
            RawCallPayload({"response": "world"}),
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )
        assert call.call_type == CallType.LLM
        assert call.status == CallStatus.SUCCESS


# ---------------------------------------------------------------------------
# Batch lifecycle through repo
# ---------------------------------------------------------------------------


class TestBatchLifecycle:
    """Batch create → add member → complete lifecycle."""

    def test_batch_lifecycle(self) -> None:
        """Create batch, add members, complete it."""
        _db, repo, _fac, tok = _make_repo_with_token()

        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        assert batch.status == BatchStatus.DRAFT

        member = _add_batch_member(repo, batch.batch_id, tok, 0)
        assert member.ordinal == 0

        completed = repo.complete_batch(
            batch.batch_id,
            BatchStatus.COMPLETED,
            trigger_type=TriggerType.COUNT,
            trigger_reason="count=1",
            coordination_token=_leader_token(repo),
        )
        assert completed.status == BatchStatus.COMPLETED
        assert completed.trigger_type == TriggerType.COUNT


# ---------------------------------------------------------------------------
# H1: complete_operation output_data_ref rowcount check
# ---------------------------------------------------------------------------


class TestCompleteOperationRowcount:
    """Test completion through the single guarded operation UPDATE."""

    def test_complete_operation_basic(self) -> None:
        """A storeless operation can still complete."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        repo.complete_operation(op.operation_id, "completed", duration_ms=10.0, coordination_token=_leader_token(repo))
        result = repo.get_operation(op.operation_id)
        assert result is not None
        assert result.status == "completed"


# ---------------------------------------------------------------------------
# complete_operation with payload store
# ---------------------------------------------------------------------------


class TestCompleteOperationWithPayloadStore:
    """Tests for complete_operation with and without payload store."""

    def test_complete_operation_with_output_data_no_payload_store(self) -> None:
        """complete_operation with output_data but no payload_store stores hash only."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        repo.complete_operation(
            op.operation_id, "completed", output_data={"rows_loaded": 100}, duration_ms=50.0, coordination_token=_leader_token(repo)
        )
        result = repo.get_operation(op.operation_id)
        assert result is not None
        assert result.status == "completed"
        assert result.output_data_hash is not None
        # No payload store means no output_data_ref
        assert result.output_data_ref is None

    def test_complete_operation_with_payload_store(self, tmp_path: Path) -> None:
        """complete_operation with payload_store persists output_data to store."""
        repo, store = _bound_execution(tmp_path)
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        repo.complete_operation(
            op.operation_id, "completed", output_data={"rows_loaded": 42}, duration_ms=15.0, coordination_token=_leader_token(repo)
        )
        result = repo.get_operation(op.operation_id)
        assert result is not None
        assert result.status == "completed"
        assert result.output_data_hash is not None
        assert result.output_data_ref is not None
        # Verify the payload was actually stored
        payload_bytes = store.retrieve(result.output_data_ref)
        assert b"rows_loaded" in payload_bytes

    def test_complete_operation_failed_status(self) -> None:
        """complete_operation with failed status records error message."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        repo.complete_operation(
            op.operation_id, "failed", error="Connection refused", duration_ms=100.0, coordination_token=_leader_token(repo)
        )
        result = repo.get_operation(op.operation_id)
        assert result is not None
        assert result.status == "failed"
        assert result.error_message == "Connection refused"

    def test_complete_operation_failed_status_rejects_empty_error_message(self) -> None:
        """complete_operation must reject blank error strings for failed operations."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        with pytest.raises(FrameworkBugError, match="error must not be empty"):
            repo.complete_operation(op.operation_id, "failed", error="", duration_ms=100.0, coordination_token=_leader_token(repo))

    @pytest.mark.parametrize("invalid_status", ["open", "bogus", "pending"])
    def test_complete_operation_rejects_invalid_runtime_statuses(self, invalid_status: str) -> None:
        """complete_operation must reject runtime status strings outside the terminal allowlist."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        with pytest.raises(FrameworkBugError, match="unsupported status"):
            repo.complete_operation(
                op.operation_id,
                invalid_status,  # type: ignore[arg-type]  # Intentional runtime-boundary test
                duration_ms=5.0,
                coordination_token=_leader_token(repo),
            )

    def test_complete_nonexistent_operation_raises_framework_bug(self) -> None:
        """Completing a nonexistent operation raises FrameworkBugError."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        with pytest.raises(FrameworkBugError, match="non-existent"):
            repo.complete_operation("op_doesnotexist", "completed", duration_ms=10.0, coordination_token=_leader_token(repo))

    def test_complete_already_completed_operation_raises_framework_bug(self) -> None:
        """Completing an already-completed operation raises FrameworkBugError."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        repo.complete_operation(op.operation_id, "completed", duration_ms=10.0, coordination_token=_leader_token(repo))
        with pytest.raises(FrameworkBugError, match="already-completed"):
            repo.complete_operation(op.operation_id, "completed", duration_ms=10.0, coordination_token=_leader_token(repo))

    def test_begin_operation_with_input_data_and_payload_store(self, tmp_path: Path) -> None:
        """begin_operation with input_data and payload_store persists input."""
        repo, store = _bound_execution(tmp_path)
        op = repo.begin_operation(
            "source-0", "source_load", input_data={"source_path": "/data/input.csv"}, coordination_token=_leader_token(repo)
        )
        assert op.input_data_hash is not None
        assert op.input_data_ref is not None
        assert store.retrieve(op.input_data_ref) == b'{"source_path":"/data/input.csv"}'

    def test_begin_operation_with_input_data_no_payload_store(self) -> None:
        """begin_operation with input_data but no payload_store stores hash only."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation(
            "source-0", "source_load", input_data={"source_path": "/data/input.csv"}, coordination_token=_leader_token(repo)
        )
        assert op.input_data_hash is not None
        assert op.input_data_ref is None


# ---------------------------------------------------------------------------
# find_call_by_request_hash
# ---------------------------------------------------------------------------


class TestFindCallByRequestHash:
    """Tests for find_call_by_request_hash (replay mode lookup)."""

    def test_find_call_found(self) -> None:
        """Find a previously recorded call by its request hash."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        request_data = RawCallPayload({"prompt": "classify this"})
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )
        recorded_call = repo.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data,
            RawCallPayload({"result": "positive"}),
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )

        found = repo.find_call_by_request_hash(
            "run-1",
            CallType.LLM,
            recorded_call.request_hash,
        )
        assert found is not None
        assert found.call_id == recorded_call.call_id
        assert found.request_hash == recorded_call.request_hash

    def test_find_call_not_found(self) -> None:
        """Return None when no call matches the request hash."""
        _db, repo, _fac, tok = _make_repo_with_token()
        # Create a state so the run has node_states, but no calls
        repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)

        result = repo.find_call_by_request_hash(
            "run-1",
            CallType.LLM,
            "nonexistent_hash_0000000000000000000000000000000000000000000000000000",
        )
        assert result is None

    def test_find_call_wrong_type_not_found(self) -> None:
        """Return None when call type doesn't match even if hash matches."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        request_data = RawCallPayload({"url": "https://api.example.com"})
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )
        recorded = repo.record_call(
            state.state_id,
            idx,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data,
            RawCallPayload({"status": 200}),
            effect_class=CallEffect.READS,
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )

        # Search with LLM type but HTTP hash
        result = repo.find_call_by_request_hash(
            "run-1",
            CallType.LLM,
            recorded.request_hash,
        )
        assert result is None

    def test_find_call_sequence_index_for_duplicates(self) -> None:
        """sequence_index disambiguates duplicate request hashes (retries)."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        request_data = RawCallPayload({"prompt": "same request"})

        # Record same request 3 times with different responses
        call_ids = []
        for i in range(3):
            idx = repo.allocate_call_index(
                state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
            )
            call = repo.record_call(
                state.state_id,
                idx,
                CallType.LLM,
                CallStatus.SUCCESS,
                request_data,
                RawCallPayload({"response": f"response-{i}"}),
                member_token=_leader_token(repo).membership,
                work_item=_work_item_for_state(repo, state.state_id),
            )
            call_ids.append(call.call_id)

        request_hash = stable_hash(request_data.to_dict())

        # sequence_index=0 gets the first
        first = repo.find_call_by_request_hash("run-1", CallType.LLM, request_hash, sequence_index=0)
        assert first is not None
        assert first.call_id == call_ids[0]

        # sequence_index=1 gets the second
        second = repo.find_call_by_request_hash("run-1", CallType.LLM, request_hash, sequence_index=1)
        assert second is not None
        assert second.call_id == call_ids[1]

        # sequence_index=2 gets the third
        third = repo.find_call_by_request_hash("run-1", CallType.LLM, request_hash, sequence_index=2)
        assert third is not None
        assert third.call_id == call_ids[2]

        # sequence_index=3 returns None (no 4th occurrence)
        fourth = repo.find_call_by_request_hash("run-1", CallType.LLM, request_hash, sequence_index=3)
        assert fourth is None


# ---------------------------------------------------------------------------
# retry_batch
# ---------------------------------------------------------------------------


class TestRetryBatch:
    """Tests for retry_batch mechanics."""

    def test_retry_failed_batch_creates_new_draft(self) -> None:
        """Retrying a failed batch creates a new draft batch with incremented attempt."""
        _db, repo, _fac, tok = _make_repo_with_token()

        # Create and fail a batch
        batch = repo.create_batch("agg-1", batch_id="batch-orig", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)
        repo.complete_batch(
            batch.batch_id, BatchStatus.FAILED, trigger_type=TriggerType.COUNT, trigger_reason="err", coordination_token=_leader_token(repo)
        )

        # Retry
        retry = repo.retry_batch(batch.batch_id, coordination_token=_leader_token(repo))
        assert retry.batch_id != batch.batch_id
        assert retry.status == BatchStatus.DRAFT
        assert retry.attempt == 1  # original was 0, retry is 1
        assert retry.aggregation_node_id == "agg-1"
        assert retry.run_id == "run-1"

    def test_retry_batch_copies_members(self) -> None:
        """retry_batch copies all members from the original batch."""
        _db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_token("row-1", token_id="tok-2", coordination_token=leader_coordination_token(fac, "run-1"))

        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)
        _add_batch_member(repo, batch.batch_id, "tok-2", 1)
        repo.complete_batch(
            batch.batch_id, BatchStatus.FAILED, trigger_type=TriggerType.COUNT, trigger_reason="err", coordination_token=_leader_token(repo)
        )

        retry = repo.retry_batch(batch.batch_id, coordination_token=_leader_token(repo))
        members = repo.get_batch_members(retry.batch_id)
        assert len(members) == 2
        assert members[0].token_id == tok
        assert members[0].ordinal == 0
        assert members[1].token_id == "tok-2"
        assert members[1].ordinal == 1

    def test_retry_batch_that_lacks_a_member_leaves_no_batch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A member that the database does not return ends the retry inside its transaction."""
        db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_token("row-1", token_id="tok-2", coordination_token=leader_coordination_token(fac, "run-1"))
        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)
        _add_batch_member(repo, batch.batch_id, "tok-2", 1)
        repo.complete_batch(
            batch.batch_id, BatchStatus.FAILED, trigger_type=TriggerType.COUNT, trigger_reason="err", coordination_token=_leader_token(repo)
        )
        begin_write = run_coordination_repository.begin_write

        @contextmanager
        def one_member_missing(engine: Engine) -> Iterator[Connection]:
            with begin_write(engine) as conn:
                execute = conn.execute

                def patched_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
                    result = execute(stmt, *args, **kwargs)
                    if stmt.is_insert and stmt.table is batch_members_table:
                        return _ReturnedRows(result.all()[:1])
                    return result

                monkeypatch.setattr(conn, "execute", patched_execute)
                yield conn

        monkeypatch.setattr(run_coordination_repository, "begin_write", one_member_missing)

        with pytest.raises(AuditIntegrityError, match="member INSERT affected 1 rows for 2 members"):
            repo.retry_batch(batch.batch_id, coordination_token=_leader_token(repo))

        with db.read_only_connection() as conn:
            assert conn.execute(select(batch_members_table.c.batch_id).distinct()).scalars().all() == [batch.batch_id]

    def test_retry_batch_idempotent(self) -> None:
        """Calling retry_batch twice returns the same retry batch (no duplicates)."""
        _db, repo, _fac, tok = _make_repo_with_token()

        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)
        repo.complete_batch(
            batch.batch_id, BatchStatus.FAILED, trigger_type=TriggerType.COUNT, trigger_reason="err", coordination_token=_leader_token(repo)
        )

        retry1 = repo.retry_batch(batch.batch_id, coordination_token=_leader_token(repo))
        retry2 = repo.retry_batch(batch.batch_id, coordination_token=_leader_token(repo))
        assert retry1.batch_id == retry2.batch_id
        assert retry1.attempt == retry2.attempt

    def test_retry_batch_keeps_lineages_distinct_for_multiple_failed_batches(self) -> None:
        """Failed batches on the same aggregation node must not share one retry row."""
        _db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_row_with_token(
            "source-0",
            1,
            {"name": "second"},
            row_id="row-2",
            source_row_index=1,
            ingest_sequence=1,
            token_id="tok-2",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        batch_a = repo.create_batch("agg-1", batch_id="batch-a", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch_a.batch_id, tok, 0)
        repo.complete_batch(
            batch_a.batch_id,
            BatchStatus.FAILED,
            trigger_type=TriggerType.COUNT,
            trigger_reason="fail-a",
            coordination_token=_leader_token(repo),
        )
        retry_a = repo.retry_batch(batch_a.batch_id, coordination_token=_leader_token(repo))

        batch_b = repo.create_batch("agg-1", batch_id="batch-b", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch_b.batch_id, "tok-2", 0)
        repo.complete_batch(
            batch_b.batch_id,
            BatchStatus.FAILED,
            trigger_type=TriggerType.COUNT,
            trigger_reason="fail-b",
            coordination_token=_leader_token(repo),
        )
        retry_b = repo.retry_batch(batch_b.batch_id, coordination_token=_leader_token(repo))

        assert retry_b.batch_id != retry_a.batch_id
        assert [member.token_id for member in repo.get_batch_members(retry_b.batch_id)] == ["tok-2"]

    def test_retry_non_failed_batch_raises_audit_integrity_error(self) -> None:
        """Cannot retry a batch that isn't in FAILED status."""
        _db, repo, _fac, tok = _make_repo_with_token()

        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)
        # Batch is still DRAFT, not FAILED
        with pytest.raises(AuditIntegrityError, match="can only retry failed batches"):
            repo.retry_batch(batch.batch_id, coordination_token=_leader_token(repo))

    def test_retry_nonexistent_batch_raises_audit_integrity_error(self) -> None:
        """Retrying a nonexistent batch raises AuditIntegrityError."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        with pytest.raises(AuditIntegrityError, match="not found"):
            repo.retry_batch("nonexistent-batch", coordination_token=_leader_token(repo))


# ---------------------------------------------------------------------------
# Operation call recording
# ---------------------------------------------------------------------------


class TestRecordOperationCall:
    """Tests for record_operation_call and allocate_operation_call_index."""

    def test_record_operation_call_basic(self) -> None:
        """Record an external call attributed to an operation (not a node state)."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        call = repo.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"url": "https://api.example.com/data"}),
            RawCallPayload({"status": 200, "body": "ok"}),
            effect_class=CallEffect.READS,
            latency_ms=150.0,
            coordination_token=_leader_token(repo),
        )
        assert call.call_type == CallType.HTTP
        assert call.status == CallStatus.SUCCESS
        assert call.state_id is None  # Operation call, not state call
        assert call.operation_id == op.operation_id
        assert call.latency_ms == 150.0

    def test_operation_call_index_sequential(self) -> None:
        """Operation call indices are allocated sequentially starting at 0."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        idx0 = repo.allocate_operation_call_index(op.operation_id, coordination_token=_leader_token(repo))
        idx1 = repo.allocate_operation_call_index(op.operation_id, coordination_token=_leader_token(repo))
        idx2 = repo.allocate_operation_call_index(op.operation_id, coordination_token=_leader_token(repo))

        assert idx0 == 0
        assert idx1 == 1
        assert idx2 == 2

    def test_operation_call_independent_indices(self) -> None:
        """Different operations have independent call index sequences."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op1 = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        op2 = repo.begin_operation("sink-0", "sink_write", coordination_token=_leader_token(repo))

        idx_op1_0 = repo.allocate_operation_call_index(op1.operation_id, coordination_token=_leader_token(repo))
        idx_op2_0 = repo.allocate_operation_call_index(op2.operation_id, coordination_token=_leader_token(repo))
        idx_op1_1 = repo.allocate_operation_call_index(op1.operation_id, coordination_token=_leader_token(repo))

        assert idx_op1_0 == 0
        assert idx_op2_0 == 0
        assert idx_op1_1 == 1

    def test_record_operation_call_with_error(self) -> None:
        """Record an operation call with error status and error payload."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        call = repo.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.ERROR,
            RawCallPayload({"url": "https://api.example.com/data"}),
            effect_class=CallEffect.READS,
            error=RawCallPayload({"error": "connection_refused", "code": 503}),
            latency_ms=5000.0,
            coordination_token=_leader_token(repo),
        )
        assert call.status == CallStatus.ERROR
        assert call.error_json is not None
        assert "connection_refused" in call.error_json
        # No response for error calls
        assert call.response_hash is None

    def test_get_operation_calls_returns_ordered_list(self) -> None:
        """get_operation_calls returns calls ordered by call_index."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        for i in range(3):
            repo.record_operation_call(
                op.operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                RawCallPayload({"request": i}),
                RawCallPayload({"response": i}),
                effect_class=CallEffect.READS,
                coordination_token=_leader_token(repo),
            )

        calls = repo.get_operation_calls(op.operation_id)
        assert len(calls) == 3
        assert [c.call_index for c in calls] == [0, 1, 2]

    def test_record_operation_call_with_payload_store(self, tmp_path: Path) -> None:
        """Operation calls auto-persist request/response to payload store."""
        repo, store = _bound_execution(tmp_path)
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        call = repo.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"url": "https://example.com"}),
            RawCallPayload({"body": "response data"}),
            effect_class=CallEffect.READS,
            coordination_token=_leader_token(repo),
        )
        # Both refs should be set when payload store is available
        assert call.request_ref is not None
        assert call.response_ref is not None
        assert store.retrieve(call.request_ref) == b'{"url":"https://example.com"}'
        assert store.retrieve(call.response_ref) == b'{"body":"response data"}'


# ---------------------------------------------------------------------------
# complete_node_state success / failure transitions
# ---------------------------------------------------------------------------


class TestCompleteNodeStateSuccessFailure:
    """Tests for complete_node_state_success and failure transitions."""

    def test_complete_with_success_reason(self) -> None:
        """complete_node_state with success_reason serializes it to JSON."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)

        success_reason: TransformSuccessReason = {"action": "classified", "fields_modified": ["category"]}
        completed = repo.complete_node_state(
            state.state_id,
            NodeStateStatus.COMPLETED,
            output_data={"x": 1, "category": "A"},
            duration_ms=10.0,
            success_reason=success_reason,
            member_token=_leader_token(repo).membership,
        )
        assert isinstance(completed, NodeStateCompleted)
        assert completed.success_reason_json is not None
        assert "classified" in completed.success_reason_json

    def test_complete_rejects_success_reason_without_action(self) -> None:
        """Tier 1 success_reason writes require an action string."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)

        with pytest.raises(ValueError, match=r"success_reason.*action"):
            repo.complete_node_state(
                state.state_id,
                NodeStateStatus.COMPLETED,
                output_data={"x": 1},
                duration_ms=10.0,
                success_reason={"fields_added": ["x"]},  # type: ignore[typeddict-item]
                member_token=_leader_token(repo).membership,
            )

    def test_complete_rejects_success_reason_with_non_string_action(self) -> None:
        """Tier 1 success_reason action must be a string."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)

        with pytest.raises(ValueError, match=r"success_reason.*action.*str"):
            repo.complete_node_state(
                state.state_id,
                NodeStateStatus.COMPLETED,
                output_data={"x": 1},
                duration_ms=10.0,
                success_reason={"action": 123},  # type: ignore[typeddict-item]
                member_token=_leader_token(repo).membership,
            )

    def test_complete_failed_requires_error(self) -> None:
        """FAILED status without error raises ValueError."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)
        with pytest.raises(ValueError, match="FAILED node state requires error details"):
            repo.complete_node_state(state.state_id, NodeStateStatus.FAILED, duration_ms=5.0, member_token=_leader_token(repo).membership)

    def test_complete_completed_requires_output_data(self) -> None:
        """COMPLETED status without output_data raises ValueError."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)
        with pytest.raises(ValueError, match="COMPLETED node state requires output_data"):
            repo.complete_node_state(
                state.state_id, NodeStateStatus.COMPLETED, duration_ms=5.0, member_token=_leader_token(repo).membership
            )

    def test_complete_with_open_status_raises(self) -> None:
        """Cannot complete a node state with OPEN status."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)
        with pytest.raises(ValueError, match="Cannot complete a node state with status OPEN"):
            repo.complete_node_state(
                state.state_id,
                NodeStateStatus.OPEN,  # type: ignore[call-overload]  # Intentionally testing invalid status
                duration_ms=5.0,
                member_token=_leader_token(repo).membership,
            )

    def test_complete_requires_duration_ms(self) -> None:
        """duration_ms is required when completing a node state."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)
        with pytest.raises(ValueError, match="duration_ms is required"):
            repo.complete_node_state(
                state.state_id, NodeStateStatus.COMPLETED, output_data={"y": 2}, member_token=_leader_token(repo).membership
            )

    def test_complete_failed_with_execution_error(self) -> None:
        """complete_node_state with FAILED status and ExecutionError records error JSON."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)
        error = ExecutionError(exception="division by zero", exception_type="ZeroDivisionError")
        result = repo.complete_node_state(
            state.state_id, NodeStateStatus.FAILED, error=error, duration_ms=2.0, member_token=_leader_token(repo).membership
        )
        assert isinstance(result, NodeStateFailed)
        assert result.error_json is not None
        assert "division by zero" in result.error_json

    def test_get_node_state_returns_none_for_missing(self) -> None:
        """get_node_state returns None for a nonexistent state_id."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        result = repo.get_node_state("nonexistent-state")
        assert result is None

    def test_get_node_state_returns_open_state(self) -> None:
        """get_node_state returns the correct NodeStateOpen for an open state."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"x": 1}, member_token=_leader_token(repo).membership)
        fetched = repo.get_node_state(state.state_id)
        assert fetched is not None
        assert isinstance(fetched, NodeStateOpen)
        assert fetched.state_id == state.state_id


# ---------------------------------------------------------------------------
# record_routing_event
# ---------------------------------------------------------------------------


class TestRecordRoutingEvent:
    """Tests for single routing event recording."""

    def test_record_routing_event_rejects_edge_from_different_run(self) -> None:
        """A routing event must not connect a node state to another run's edge."""
        db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        fac.data_flow.register_node(
            plugin_name="transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="transform-1",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(fac, "run-2"),
        )
        fac.data_flow.register_node(
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="sink-0",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(fac, "run-2"),
        )
        edge = fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="wrong-run",
            mode=RoutingMode.MOVE,
            edge_id="edge-run-2",
            coordination_token=leader_coordination_token(fac, "run-2"),
        )

        with pytest.raises(LandscapeRecordError, match="same run"):
            repo.record_routing_event(state.state_id, edge.edge_id, RoutingMode.MOVE, member_token=_leader_token(repo).membership)

        with db.connection() as conn:
            rows = conn.execute(select(routing_events_table.c.event_id)).all()

        assert rows == []

    def test_routing_events_schema_rejects_cross_run_direct_insert(self) -> None:
        """The routing_events table must enforce same-run state/edge ownership."""
        db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        fac.data_flow.register_node(
            plugin_name="transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="transform-1",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(fac, "run-2"),
        )
        fac.data_flow.register_node(
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="sink-0",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(fac, "run-2"),
        )
        edge = fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="wrong-run",
            mode=RoutingMode.MOVE,
            edge_id="edge-run-2",
            coordination_token=leader_coordination_token(fac, "run-2"),
        )

        with pytest.raises(IntegrityError), db.write_connection() as conn:
            conn.execute(
                routing_events_table.insert().values(
                    event_id="event-cross-run",
                    state_id=state.state_id,
                    edge_id=edge.edge_id,
                    run_id="run-1",
                    routing_group_id="group-cross-run",
                    ordinal=0,
                    mode=RoutingMode.MOVE,
                    created_at=state.started_at,
                )
            )

        with db.connection() as conn:
            rows = conn.execute(select(routing_events_table.c.event_id)).all()

        assert rows == []

    def test_record_routing_event_basic(self) -> None:
        """Record a single routing event and verify all fields."""
        _db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        event = repo.record_routing_event(state.state_id, "edge-1", RoutingMode.MOVE, member_token=_leader_token(repo).membership)
        assert event.state_id == state.state_id
        assert event.edge_id == "edge-1"
        assert event.mode == RoutingMode.MOVE
        assert event.ordinal == 0
        assert event.event_id is not None
        assert event.routing_group_id is not None

    def test_record_routing_event_with_reason(self) -> None:
        """Routing event with reason stores reason_hash."""
        _db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        reason: ConfigGateReason = {"condition": "row['x'] > 0", "result": "true"}
        event = repo.record_routing_event(
            state.state_id, "edge-1", RoutingMode.MOVE, reason=reason, member_token=_leader_token(repo).membership
        )
        assert event.reason_hash is not None

    def test_record_routing_event_with_payload_store(self, tmp_path: Path) -> None:
        """Routing event with payload store persists reason to store."""
        repo, store = _bound_execution(tmp_path)
        fac = RecorderFactory(store.db, payload_store=store)
        state = repo.begin_node_state("tok-1", "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        reason: ConfigGateReason = {"condition": "row['x'] > 0", "result": "true"}
        event = repo.record_routing_event(
            state.state_id, "edge-1", RoutingMode.MOVE, reason=reason, member_token=_leader_token(repo).membership
        )
        assert event.reason_ref is not None
        with store.db.read_only_connection() as conn:
            u = payload_uses_table.c
            site = stable_hash((store.run_id, "routing_events", event.event_id)) + stable_hash("reason_ref")
            assert conn.execute(select(u.digest).where(u.site == site)).scalar_one() == event.reason_ref
        payload_bytes = store.retrieve(event.reason_ref)
        assert b"row['x'] > 0" in payload_bytes

    def test_supplied_reason_ref_must_resolve_to_exact_reason(self) -> None:
        """A caller cannot attach a missing or mismatched blob to an event."""
        store = _TrackingPayloadStore()
        db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        with pytest.raises(AuditIntegrityError, match="does not match the SHA-256 hash of the recorded bytes"):
            repo.record_routing_event(
                state.state_id,
                "edge-1",
                RoutingMode.MOVE,
                reason={"condition": "x", "result": "true"},
                reason_ref="0" * 64,
                member_token=_leader_token(repo).membership,
            )

        with db.connection() as conn:
            assert conn.execute(select(routing_events_table.c.event_id)).all() == []

        exact_ref = store.store(b'{"condition":"x","result":"true"}')
        event = repo.record_routing_event(
            state.state_id,
            "edge-1",
            RoutingMode.MOVE,
            reason={"condition": "x", "result": "true"},
            reason_ref=exact_ref,
            member_token=_leader_token(repo).membership,
        )
        assert event.reason_hash == exact_ref
        assert event.reason_ref == exact_ref

    def test_supplied_reason_ref_requires_verifying_payload_store(self) -> None:
        """A ref cannot claim materialization when no backend can verify it."""
        db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        reason: ConfigGateReason = {"condition": "x", "result": "true"}

        with pytest.raises(AuditIntegrityError, match="requires a configured payload store"):
            repo.record_routing_event(
                state.state_id,
                "edge-1",
                RoutingMode.MOVE,
                reason=reason,
                reason_ref=stable_hash(reason),
                member_token=_leader_token(repo).membership,
            )

        with db.connection() as conn:
            assert conn.execute(select(routing_events_table.c.event_id)).all() == []

    def test_supplied_reason_ref_requires_reason_bytes(self) -> None:
        """An unhashable opaque ref is not authoritative routing evidence."""
        store = _TrackingPayloadStore()
        db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        with pytest.raises(AuditIntegrityError, match="requires recorded reason bytes"):
            repo.record_routing_event(
                state.state_id, "edge-1", RoutingMode.MOVE, reason_ref="0" * 64, member_token=_leader_token(repo).membership
            )

        with db.connection() as conn:
            assert conn.execute(select(routing_events_table.c.event_id)).all() == []

    def test_reason_store_failure_creates_no_routing_event(self) -> None:
        """A reason must be durable before its authoritative event can exist."""
        store = _FailingPayloadStore()
        db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        with pytest.raises(LandscapeRecordError, match="reason materialization failed"):
            repo.record_routing_event(
                state.state_id,
                "edge-1",
                RoutingMode.MOVE,
                reason={"condition": "x", "result": "true"},
                member_token=_leader_token(repo).membership,
            )

        with db.connection() as conn:
            assert conn.execute(select(routing_events_table.c.event_id)).all() == []

    def test_event_insert_failure_leaves_reusable_deduplicated_reason(self) -> None:
        """Store-first may orphan a blob, but retry must reuse its exact ref."""
        store = _TrackingPayloadStore()
        db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        fac.data_flow.create_row_with_token(
            "source-0",
            1,
            {"name": "occupied"},
            row_id="row-occupied",
            source_row_index=1,
            ingest_sequence=1,
            token_id="tok-occupied",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        occupied_state = repo.begin_node_state(
            "tok-occupied", "transform-1", 1, {"name": "occupied"}, member_token=_leader_token(repo).membership
        )
        repo.record_routing_event(
            occupied_state.state_id,
            "edge-1",
            RoutingMode.MOVE,
            event_id="occupied-event-id",
            routing_group_id="occupied-group",
            member_token=_leader_token(repo).membership,
        )
        reason: ConfigGateReason = {"condition": "x", "result": "true"}
        expected_ref = stable_hash(reason)

        with pytest.raises(LandscapeRecordError, match="database rejected audit write"):
            repo.record_routing_event(
                state.state_id,
                "edge-1",
                RoutingMode.MOVE,
                reason=reason,
                event_id="occupied-event-id",
                routing_group_id="retry-group",
                member_token=_leader_token(repo).membership,
            )

        assert store.exists(expected_ref)
        with db.write_connection() as conn:
            conn.execute(routing_events_table.delete().where(routing_events_table.c.event_id == "occupied-event-id"))

        retried = repo.record_routing_event(
            state.state_id,
            "edge-1",
            RoutingMode.MOVE,
            reason=reason,
            event_id="occupied-event-id",
            routing_group_id="retry-group",
            member_token=_leader_token(repo).membership,
        )

        assert retried.reason_ref == expected_ref
        assert store.store_calls == [expected_ref, expected_ref]

    def test_response_loss_retry_returns_one_identical_routing_event(self) -> None:
        """Repeating one decision must read back the durable event, not append."""
        store = _TrackingPayloadStore()
        db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        reason: ConfigGateReason = {"condition": "x", "result": "true"}

        first = repo.record_routing_event(
            state.state_id, "edge-1", RoutingMode.MOVE, reason=reason, member_token=_leader_token(repo).membership
        )
        retried = repo.record_routing_event(
            state.state_id, "edge-1", RoutingMode.MOVE, reason=reason, member_token=_leader_token(repo).membership
        )

        assert retried == first
        with db.connection() as conn:
            rows = conn.execute(select(routing_events_table)).all()
        assert len(rows) == 1
        assert store.store_calls == [first.reason_ref, first.reason_ref]

    def test_divergent_retry_fails_closed_and_preserves_first_decision(self) -> None:
        """The stable retry identity must never alias two routing decisions."""
        store = _TrackingPayloadStore()
        db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        for edge_id in ("edge-a", "edge-b"):
            fac.data_flow.register_edge(
                from_node_id="transform-1",
                to_node_id="sink-0",
                label=edge_id,
                mode=RoutingMode.MOVE,
                edge_id=edge_id,
                coordination_token=leader_coordination_token(fac, "run-1"),
            )
        first_reason: ConfigGateReason = {"condition": "x", "result": "true"}
        divergent_reason: ConfigGateReason = {"condition": "y", "result": "true"}
        first = repo.record_routing_event(
            state.state_id, "edge-a", RoutingMode.MOVE, reason=first_reason, member_token=_leader_token(repo).membership
        )

        with pytest.raises(AuditIntegrityError, match="durable event differs"):
            repo.record_routing_event(
                state.state_id, "edge-b", RoutingMode.MOVE, reason=divergent_reason, member_token=_leader_token(repo).membership
            )

        with db.connection() as conn:
            rows = conn.execute(select(routing_events_table)).all()
        assert len(rows) == 1
        assert rows[0].event_id == first.event_id
        assert rows[0].edge_id == "edge-a"
        assert rows[0].reason_ref == stable_hash(first_reason)

    def test_record_routing_events_multiple(self) -> None:
        """record_routing_events records multiple routes with shared group ID."""
        _db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="path_a",
            mode=RoutingMode.COPY,
            edge_id="edge-a",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="path_b",
            mode=RoutingMode.COPY,
            edge_id="edge-b",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        routes = [
            RoutingSpec(edge_id="edge-a", mode=RoutingMode.COPY),
            RoutingSpec(edge_id="edge-b", mode=RoutingMode.COPY),
        ]
        events = repo.record_routing_events(
            state.state_id, routes, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )
        assert len(events) == 2
        assert events[0].ordinal == 0
        assert events[1].ordinal == 1
        # All events in a fork share the same routing_group_id
        assert events[0].routing_group_id == events[1].routing_group_id

    def test_response_loss_retry_returns_one_identical_routing_group(self) -> None:
        """A retried fork must converge on the original ordered event set."""
        store = _TrackingPayloadStore()
        db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        for edge_id in ("edge-a", "edge-b"):
            fac.data_flow.register_edge(
                from_node_id="transform-1",
                to_node_id="sink-0",
                label=edge_id,
                mode=RoutingMode.COPY,
                edge_id=edge_id,
                coordination_token=leader_coordination_token(fac, "run-1"),
            )
        routes = [
            RoutingSpec(edge_id="edge-a", mode=RoutingMode.COPY),
            RoutingSpec(edge_id="edge-b", mode=RoutingMode.COPY),
        ]
        reason: ConfigGateReason = {"condition": "fork", "result": "true"}

        first = repo.record_routing_events(
            state.state_id,
            routes,
            reason=reason,
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )
        retried = repo.record_routing_events(
            state.state_id,
            routes,
            reason=reason,
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )

        assert retried == first
        with db.connection() as conn:
            rows = conn.execute(select(routing_events_table)).all()
        assert len(rows) == 2
        assert store.store_calls == [first[0].reason_ref, first[0].reason_ref]

    def test_record_routing_events_rejects_edge_from_different_run(self) -> None:
        """Batch routing writes must roll back when any route targets another run."""
        db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="right-run",
            mode=RoutingMode.COPY,
            edge_id="edge-run-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        fac.data_flow.register_node(
            plugin_name="transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="transform-1",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(fac, "run-2"),
        )
        fac.data_flow.register_node(
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="sink-0",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(fac, "run-2"),
        )
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="wrong-run",
            mode=RoutingMode.COPY,
            edge_id="edge-run-2",
            coordination_token=leader_coordination_token(fac, "run-2"),
        )

        with pytest.raises(LandscapeRecordError, match="same run"):
            repo.record_routing_events(
                state.state_id,
                [
                    RoutingSpec(edge_id="edge-run-1", mode=RoutingMode.COPY),
                    RoutingSpec(edge_id="edge-run-2", mode=RoutingMode.COPY),
                ],
                member_token=_leader_token(repo).membership,
                work_item=_work_item_for_state(repo, state.state_id),
            )

        with db.connection() as conn:
            rows = conn.execute(select(routing_events_table.c.event_id)).all()

        assert rows == []

    def test_record_routing_events_empty_list_returns_empty(self) -> None:
        """record_routing_events with empty routes list returns empty list."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        events = repo.record_routing_events(
            state.state_id, [], member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )
        assert events == []

    def test_record_routing_event_without_reason_reads_run_id_only_in_transaction(self) -> None:
        """A reason-free routing event has nothing to guard pre-transaction.

        The write transaction resolves the state/edge run pairing
        authoritatively under the state lock, so any pre-transaction read is a
        redundant round trip.
        """
        _db, repo, fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        edge = fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            edge_id="edge-1",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )
        pre_transaction_reads: list[str] = []
        original_fetchone = repo._ops.execute_fetchone
        original_fetchall = repo._ops.execute_fetchall

        def spy_fetchone(query: Any) -> Any:
            pre_transaction_reads.append("fetchone")
            return original_fetchone(query)

        def spy_fetchall(query: Any) -> Any:
            pre_transaction_reads.append("fetchall")
            return original_fetchall(query)

        repo._ops.execute_fetchone = spy_fetchone  # type: ignore[method-assign]
        repo._ops.execute_fetchall = spy_fetchall  # type: ignore[method-assign]
        try:
            event = repo.record_routing_event(state.state_id, edge.edge_id, RoutingMode.MOVE, member_token=_leader_token(repo).membership)
        finally:
            repo._ops.execute_fetchone = original_fetchone  # type: ignore[method-assign]
            repo._ops.execute_fetchall = original_fetchall  # type: ignore[method-assign]

        assert pre_transaction_reads == []
        assert event.state_id == state.state_id
        assert event.edge_id == edge.edge_id

    def test_record_routing_events_with_reason_validates_targets_in_one_pre_read(self) -> None:
        """A reason-bearing fork validates all its edges with one query.

        The pre-transaction read exists only to keep a doomed decision's
        reason bytes out of the payload store; one batched query covers every
        route, replacing the old one-read-per-edge loop.
        """
        store = _TrackingPayloadStore()
        _db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        for label in ("path-a", "path-b"):
            fac.data_flow.register_edge(
                from_node_id="transform-1",
                to_node_id="sink-0",
                label=label,
                mode=RoutingMode.COPY,
                edge_id=f"edge-{label}",
                coordination_token=leader_coordination_token(fac, "run-1"),
            )
        pre_transaction_reads: list[str] = []
        original_fetchone = repo._ops.execute_fetchone
        original_fetchall = repo._ops.execute_fetchall

        def spy_fetchone(query: Any) -> Any:
            pre_transaction_reads.append("fetchone")
            return original_fetchone(query)

        def spy_fetchall(query: Any) -> Any:
            pre_transaction_reads.append("fetchall")
            return original_fetchall(query)

        repo._ops.execute_fetchone = spy_fetchone  # type: ignore[method-assign]
        repo._ops.execute_fetchall = spy_fetchall  # type: ignore[method-assign]
        try:
            events = repo.record_routing_events(
                state.state_id,
                [
                    RoutingSpec(edge_id="edge-path-a", mode=RoutingMode.COPY),
                    RoutingSpec(edge_id="edge-path-b", mode=RoutingMode.COPY),
                ],
                reason={"condition": "fork", "result": "true"},
                member_token=_leader_token(repo).membership,
                work_item=_work_item_for_state(repo, state.state_id),
            )
        finally:
            repo._ops.execute_fetchone = original_fetchone  # type: ignore[method-assign]
            repo._ops.execute_fetchall = original_fetchall  # type: ignore[method-assign]

        assert pre_transaction_reads == ["fetchall"]
        assert [event.edge_id for event in events] == ["edge-path-a", "edge-path-b"]
        assert len(store.store_calls) == 1


# ---------------------------------------------------------------------------
# register_artifact
# ---------------------------------------------------------------------------


class TestRegisterArtifact:
    """Tests for artifact registration and retrieval."""

    def test_register_artifact_roundtrip(self) -> None:
        """Register an artifact and retrieve it via get_artifacts."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "sink-0", 2, {"x": 1}, member_token=_leader_token(repo).membership)

        artifact = _register_artifact(
            repo,
            run_id="run-1",
            state_id=state.state_id,
            sink_node_id="sink-0",
            artifact_type="csv",
            path="/output/results.csv",
            content_hash=fake_sha256("abc123def456"),
            size_bytes=1024,
        )
        assert artifact.artifact_type == "csv"
        assert artifact.path_or_uri == "/output/results.csv"
        assert artifact.content_hash == fake_sha256("abc123def456")
        assert artifact.size_bytes == 1024

        # Retrieve via get_artifacts
        artifacts = repo.get_artifacts("run-1")
        assert len(artifacts) == 1
        assert artifacts[0].artifact_id == artifact.artifact_id

    def test_register_artifact_with_idempotency_key(self) -> None:
        """Artifact with idempotency_key stores it for deduplication."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "sink-0", 2, {"x": 1}, member_token=_leader_token(repo).membership)

        artifact = _register_artifact(
            repo,
            run_id="run-1",
            state_id=state.state_id,
            sink_node_id="sink-0",
            artifact_type="json",
            path="/output/data.json",
            content_hash=fake_sha256("hash123"),
            size_bytes=512,
            idempotency_key="sink-0:row-1:attempt-0",
        )
        assert artifact.idempotency_key == "sink-0:row-1:attempt-0"

    @pytest.mark.parametrize(
        ("path_or_uri", "match"),
        [
            (
                "db://audit@postgresql://user:secret@db.example.test/audit",  # secret-scan: allow-this-line
                "raw URL credentials",
            ),
            ("https://api.example.test/hook?token=raw-secret", "sensitive query parameters"),
            (
                "https://hooks.slack.com/services/T00000000/B00000000/opaque_path_segment_value",
                "known webhook path secrets",
            ),
        ],
    )
    def test_register_artifact_rejects_raw_credential_bearing_uris(self, path_or_uri: str, match: str) -> None:
        """Artifact registration must enforce the ArtifactDescriptor URI secret guard."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "sink-0", 2, {"x": 1}, member_token=_leader_token(repo).membership)

        with pytest.raises(ValueError, match=match):
            _register_artifact(
                repo,
                run_id="run-1",
                state_id=state.state_id,
                sink_node_id="sink-0",
                artifact_type="webhook",
                path=path_or_uri,
                content_hash=fake_sha256("abc123def456"),
                size_bytes=1024,
            )

        assert repo.get_artifacts("run-1") == []

    def test_get_artifacts_filtered_by_sink(self) -> None:
        """get_artifacts with sink_node_id filter returns only matching artifacts."""
        _db, repo, fac, tok = _make_repo_with_token()
        # Register a second sink
        fac.data_flow.register_node(
            plugin_name="json_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="sink-1",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        state0 = repo.begin_node_state(tok, "sink-0", 2, {"x": 1}, member_token=_leader_token(repo).membership)
        state1 = repo.begin_node_state(
            tok,
            "sink-1",
            3,
            {"x": 1},
            state_id="state-s1",
            attempt=NodeAttempt(number=1, claim_first=0),
            member_token=_leader_token(repo).membership,
        )

        _register_artifact(
            repo,
            run_id="run-1",
            state_id=state0.state_id,
            sink_node_id="sink-0",
            artifact_type="csv",
            path="/out/a.csv",
            content_hash=fake_sha256("h1"),
            size_bytes=100,
        )
        _register_artifact(
            repo,
            run_id="run-1",
            state_id=state1.state_id,
            sink_node_id="sink-1",
            artifact_type="json",
            path="/out/b.json",
            content_hash=fake_sha256("h2"),
            size_bytes=200,
        )

        csv_only = repo.get_artifacts("run-1", sink_node_id="sink-0")
        assert len(csv_only) == 1
        assert csv_only[0].artifact_type == "csv"

        json_only = repo.get_artifacts("run-1", sink_node_id="sink-1")
        assert len(json_only) == 1
        assert json_only[0].artifact_type == "json"

    def test_get_artifacts_empty_run(self) -> None:
        """get_artifacts for a run with no artifacts returns empty list."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        artifacts = repo.get_artifacts("run-1")
        assert artifacts == []


# ---------------------------------------------------------------------------
# Full batch lifecycle (extended)
# ---------------------------------------------------------------------------


class TestBatchLifecycleExtended:
    """Extended batch lifecycle tests: multi-member, status transitions, queries."""

    def test_complete_batch_with_non_terminal_status_raises(self) -> None:
        """complete_batch with non-terminal status raises AuditIntegrityError."""
        _db, repo, _fac, tok = _make_repo_with_token()
        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)

        with pytest.raises(AuditIntegrityError, match="terminal status"):
            repo.complete_batch(batch.batch_id, BatchStatus.DRAFT, coordination_token=_leader_token(repo))

    def test_complete_batch_nonexistent_raises(self) -> None:
        """complete_batch for nonexistent batch raises AuditIntegrityError."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        with pytest.raises(AuditIntegrityError, match="zero rows affected"):
            repo.complete_batch("nonexistent-batch", BatchStatus.COMPLETED, coordination_token=_leader_token(repo))

    def test_complete_batch_already_terminal_raises(self) -> None:
        """Cannot overwrite a terminal batch via complete_batch().

        Regression test for elspeth-28e747cb1e: complete_batch() lacked the
        terminal-state guard that update_batch_status() had, allowing a
        completed batch to be silently rewritten (audit immutability violation).
        """
        _db, repo, _fac, tok = _make_repo_with_token()
        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)
        repo.complete_batch(
            batch.batch_id,
            BatchStatus.COMPLETED,
            trigger_type=TriggerType.COUNT,
            trigger_reason="c=1",
            coordination_token=_leader_token(repo),
        )

        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo.complete_batch(
                batch.batch_id,
                BatchStatus.FAILED,
                trigger_type=TriggerType.TIMEOUT,
                trigger_reason="t=5",
                coordination_token=_leader_token(repo),
            )

    def test_update_batch_status_basic(self) -> None:
        """update_batch_status transitions from DRAFT to EXECUTING."""
        _db, repo, _fac, tok = _make_repo_with_token()
        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)

        repo.update_batch_status(batch.batch_id, BatchStatus.EXECUTING, coordination_token=_leader_token(repo))
        updated = repo.get_batch(batch.batch_id)
        assert updated is not None
        assert updated.status == BatchStatus.EXECUTING

    def test_update_batch_status_terminal_raises(self) -> None:
        """Cannot update a batch that's already in terminal status."""
        _db, repo, _fac, tok = _make_repo_with_token()
        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, tok, 0)
        repo.complete_batch(
            batch.batch_id,
            BatchStatus.COMPLETED,
            trigger_type=TriggerType.COUNT,
            trigger_reason="c=1",
            coordination_token=_leader_token(repo),
        )

        with pytest.raises(AuditIntegrityError, match="terminal status"):
            repo.update_batch_status(batch.batch_id, BatchStatus.EXECUTING, coordination_token=_leader_token(repo))

    def test_update_batch_status_nonexistent_raises(self) -> None:
        """Updating a nonexistent batch raises AuditIntegrityError."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        with pytest.raises(AuditIntegrityError, match="not found"):
            repo.update_batch_status("nonexistent-batch", BatchStatus.EXECUTING, coordination_token=_leader_token(repo))

    def test_get_batches_with_filters(self) -> None:
        """get_batches filters by status and node_id."""
        _db, repo, _fac, tok = _make_repo_with_token()

        # Create batches for two different nodes
        b1 = repo.create_batch("agg-1", batch_id="batch-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, b1.batch_id, tok, 0)
        repo.complete_batch(
            b1.batch_id, BatchStatus.COMPLETED, trigger_type=TriggerType.COUNT, trigger_reason="c=1", coordination_token=_leader_token(repo)
        )

        b2 = repo.create_batch("agg-1", batch_id="batch-2", coordination_token=_leader_token(repo))

        # All batches for agg-1
        all_batches = repo.get_batches("run-1", node_id="agg-1")
        assert len(all_batches) == 2

        # Only completed
        completed = repo.get_batches("run-1", status=BatchStatus.COMPLETED)
        assert len(completed) == 1
        assert completed[0].batch_id == b1.batch_id

        # Only draft
        draft = repo.get_batches("run-1", status=BatchStatus.DRAFT)
        assert len(draft) == 1
        assert draft[0].batch_id == b2.batch_id

    def test_get_incomplete_batches(self) -> None:
        """get_incomplete_batches returns draft, executing, and failed batches."""
        _db, repo, _fac, tok = _make_repo_with_token()

        b_draft = repo.create_batch("agg-1", batch_id="batch-draft", coordination_token=_leader_token(repo))
        b_completed = repo.create_batch("agg-1", batch_id="batch-done", coordination_token=_leader_token(repo))
        _add_batch_member(repo, b_completed.batch_id, tok, 0)
        repo.complete_batch(
            b_completed.batch_id,
            BatchStatus.COMPLETED,
            trigger_type=TriggerType.COUNT,
            trigger_reason="c=1",
            coordination_token=_leader_token(repo),
        )

        incomplete = repo.get_incomplete_batches("run-1")
        assert len(incomplete) == 1
        assert incomplete[0].batch_id == b_draft.batch_id

    def test_get_batch_members_ordered_by_ordinal(self) -> None:
        """get_batch_members returns members ordered by ordinal."""
        _db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_token("row-1", token_id="tok-2", coordination_token=leader_coordination_token(fac, "run-1"))
        fac.data_flow.create_token("row-1", token_id="tok-3", coordination_token=leader_coordination_token(fac, "run-1"))

        batch = repo.create_batch("agg-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, batch.batch_id, "tok-3", 2)
        _add_batch_member(repo, batch.batch_id, tok, 0)
        _add_batch_member(repo, batch.batch_id, "tok-2", 1)

        members = repo.get_batch_members(batch.batch_id)
        assert len(members) == 3
        assert [m.ordinal for m in members] == [0, 1, 2]
        assert [m.token_id for m in members] == [tok, "tok-2", "tok-3"]

    def test_get_all_batch_members_for_run(self) -> None:
        """get_all_batch_members_for_run fetches members across all batches."""
        _db, repo, fac, tok = _make_repo_with_token()
        fac.data_flow.create_token("row-1", token_id="tok-2", coordination_token=leader_coordination_token(fac, "run-1"))

        b1 = repo.create_batch("agg-1", batch_id="batch-1", coordination_token=_leader_token(repo))
        _add_batch_member(repo, b1.batch_id, tok, 0)

        b2 = repo.create_batch("agg-1", batch_id="batch-2", coordination_token=_leader_token(repo))
        _add_batch_member(repo, b2.batch_id, "tok-2", 0)

        all_members = repo.get_all_batch_members_for_run("run-1")
        assert len(all_members) == 2

    def test_get_batch_returns_none_for_missing(self) -> None:
        """get_batch returns None for a nonexistent batch_id."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        assert repo.get_batch("nonexistent") is None

    def test_create_batch_with_explicit_attempt(self) -> None:
        """create_batch with explicit attempt number uses it."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        batch = repo.create_batch("agg-1", attempt=5, coordination_token=_leader_token(repo))
        assert batch.attempt == 5


# ---------------------------------------------------------------------------
# Operations queries
# ---------------------------------------------------------------------------


class TestOperationQueries:
    """Tests for operation query methods."""

    def test_get_operations_for_run(self) -> None:
        """get_operations_for_run returns all operations ordered by started_at."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op1 = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        op2 = repo.begin_operation("sink-0", "sink_write", coordination_token=_leader_token(repo))

        ops = repo.get_operations_for_run("run-1")
        assert len(ops) == 2
        assert ops[0].operation_id == op1.operation_id
        assert ops[1].operation_id == op2.operation_id

    def test_get_all_operation_calls_for_run(self) -> None:
        """get_all_operation_calls_for_run returns all operation-parented calls."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        op1 = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))
        op2 = repo.begin_operation("sink-0", "sink_write", coordination_token=_leader_token(repo))

        repo.record_operation_call(
            op1.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"url": "a"}),
            RawCallPayload({"resp": "a"}),
            effect_class=CallEffect.READS,
            coordination_token=_leader_token(repo),
        )
        repo.record_operation_call(
            op2.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"url": "b"}),
            RawCallPayload({"resp": "b"}),
            effect_class=CallEffect.READS,
            coordination_token=_leader_token(repo),
        )

        all_calls = repo.get_all_operation_calls_for_run("run-1")
        assert len(all_calls) == 2

    def test_get_operation_returns_none_for_missing(self) -> None:
        """get_operation returns None for nonexistent operation_id."""
        _db, repo, _fac, _tok = _make_repo_with_token()
        assert repo.get_operation("nonexistent-op") is None


# ---------------------------------------------------------------------------
# Call recording with payload store
# ---------------------------------------------------------------------------


class TestCallRecordingWithPayloadStore:
    """Tests for record_call with payload store auto-persistence."""

    def test_record_call_auto_persists_to_payload_store(self, tmp_path: Path) -> None:
        """record_call auto-persists request and response to payload store."""
        repo, store = _bound_execution(tmp_path)
        state = repo.begin_node_state("tok-1", "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )

        call = repo.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": "test"}),
            RawCallPayload({"response": "classified"}),
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )
        assert call.request_ref is not None
        assert call.response_ref is not None

        # Verify stored data is retrievable
        assert repo.get_call_request_data(call.call_id).data == {"prompt": "test"}
        assert repo.get_call_response_data(call.call_id).data == {"response": "classified"}
        req_bytes = store.retrieve(call.request_ref)
        assert b"prompt" in req_bytes
        resp_bytes = store.retrieve(call.response_ref)
        assert b"classified" in resp_bytes

    def test_record_call_explicit_refs_skip_auto_persist(self, tmp_path: Path) -> None:
        """record_call with explicit request_ref/response_ref skips auto-persist."""
        repo, store = _bound_execution(tmp_path)
        request_ref = store.store(b'{"prompt":"test"}')
        response_ref = store.store(b'{"response":"result"}')
        state = repo.begin_node_state("tok-1", "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )

        call = repo.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": "test"}),
            RawCallPayload({"response": "result"}),
            request_ref=request_ref,
            response_ref=response_ref,
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )
        assert call.request_ref == request_ref
        assert call.response_ref == response_ref
        u = payload_uses_table.c
        prefix = stable_hash((store.run_id, "calls", call.call_id))
        with store.db.read_only_connection() as conn:
            members = conn.execute(
                select(u.purpose, u.site, u.digest).where(u.owner_id == store.run_id, u.digest.in_((request_ref, response_ref)))
            )
            assert set(members) == {
                ("CONTENT", site, digest)
                for field, digest in (("request_ref", request_ref), ("response_ref", response_ref))
                for site in ("", prefix + stable_hash(field))
            }

    def test_record_call_error_without_response(self) -> None:
        """record_call with error status and no response data."""
        _db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )

        call = repo.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.ERROR,
            RawCallPayload({"prompt": "test"}),
            error=RawCallPayload({"error": "timeout"}),
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )
        assert call.status == CallStatus.ERROR
        assert call.response_hash is None
        assert call.error_json is not None

    def test_record_call_failed_insert_does_not_store_payloads(self) -> None:
        """Failed call inserts must not leak request/response payload blobs."""
        store = _TrackingPayloadStore()
        _db, repo, _fac, _tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(_tok, "transform-1", 1, {}, member_token=_leader_token(repo).membership)
        work_item = _work_item_for_state(repo, state.state_id)

        with pytest.raises(AuditIntegrityError, match="call parent state does not belong"):
            repo.record_call(
                "missing-state",
                0,
                CallType.LLM,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": "bad"}),
                RawCallPayload({"response": "bad"}),
                member_token=_leader_token(repo).membership,
                work_item=work_item,
            )

        assert store.store_calls == []

    def test_record_operation_call_failed_insert_does_not_store_payloads(self) -> None:
        """Failed operation-call inserts must not leak request/response payload blobs."""
        store = _TrackingPayloadStore()
        _db, repo, _fac, _tok = _make_repo_with_token(payload_store=store)

        with pytest.raises(AuditIntegrityError, match="call parent operation does not belong"):
            repo.record_operation_call(
                "missing-operation",
                CallType.HTTP,
                CallStatus.SUCCESS,
                RawCallPayload({"url": "https://example.com"}),
                RawCallPayload({"status": 200}),
                effect_class=CallEffect.READS,
                coordination_token=_leader_token(repo),
            )

        assert store.store_calls == []

    def test_record_routing_event_failed_insert_does_not_store_reason(self) -> None:
        """Failed routing-event inserts must not leak reason payloads."""
        store = _TrackingPayloadStore()
        _db, repo, _fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)

        with pytest.raises(LandscapeRecordError, match=r"requires existing state_id=.*missing-edge"):
            repo.record_routing_event(
                state.state_id,
                "missing-edge",
                RoutingMode.MOVE,
                reason={"condition": "x", "result": "true"},
                member_token=_leader_token(repo).membership,
            )

        assert store.store_calls == []

    def test_record_routing_events_failed_insert_does_not_store_shared_reason(self) -> None:
        """Failed multi-routing inserts must not materialize the shared reason blob."""
        store = _TrackingPayloadStore()
        _db, repo, fac, tok = _make_repo_with_token(payload_store=store)
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        fac.data_flow.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="path-a",
            mode=RoutingMode.COPY,
            edge_id="edge-a",
            coordination_token=leader_coordination_token(fac, "run-1"),
        )

        with pytest.raises(LandscapeRecordError, match=r"requires existing state_id=.*missing-edge"):
            repo.record_routing_events(
                state.state_id,
                [
                    RoutingSpec(edge_id="edge-a", mode=RoutingMode.COPY),
                    RoutingSpec(edge_id="missing-edge", mode=RoutingMode.COPY),
                ],
                reason={"condition": "fork", "result": "true"},
                member_token=_leader_token(repo).membership,
                work_item=_work_item_for_state(repo, state.state_id),
            )

        assert store.store_calls == []


# ---------------------------------------------------------------------------
# WS3 Task 6 fix round 2 (Ruling 42): resolve_group_member_token
# ---------------------------------------------------------------------------


class TestResolveGroupMemberToken:
    """Direct coverage for `resolve_group_member_token` (Ruling 42): the
    honest identity for an escalated group loss is the token whose OWN
    lineage path terminates at the resolved frame — not a descendant that
    also carries the same frame as an ancestor."""

    def _mint(self, factory: RecorderFactory, *, run_id: str, row_id: str, token_id: str, frames: list[tuple[str, str]]) -> None:
        from elspeth.contracts.identity import LineageFrame

        factory.data_flow.create_token(
            row_id,
            token_id=token_id,
            lineage_path=tuple(LineageFrame(kind=FrameKind.FORK, group_id=g, member_key=m) for g, m in frames),
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

    def test_resolves_the_token_whose_own_path_terminates_at_the_frame(self) -> None:
        setup = make_recorder_with_run(run_id="run-1")
        factory = setup.factory
        factory.data_flow.create_row_with_token(
            source_node_id=setup.source_node_id,
            row_index=0,
            source_row_index=0,
            ingest_sequence=0,
            row_id="row-1",
            data={},
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        # outer_a-only token: the frame IS its own terminal frame.
        self._mint(factory, run_id="run-1", row_id="row-1", token_id="tok-outer-a", frames=[("fg-outer", "outer_a")])
        # A descendant that forked further: the SAME frame appears as its
        # ancestor, but it has a deeper frame of its own — must be excluded.
        self._mint(
            factory,
            run_id="run-1",
            row_id="row-1",
            token_id="tok-inner-a1",
            frames=[("fg-outer", "outer_a"), ("fg-inner", "inner_a1")],
        )

        resolved = factory.execution.resolve_group_member_token(
            run_id="run-1", kind=FrameKind.FORK, group_id="fg-outer", member_key="outer_a"
        )

        assert resolved == "tok-outer-a"

    def test_raises_when_no_token_terminates_at_the_frame(self) -> None:
        setup = make_recorder_with_run(run_id="run-1")
        factory = setup.factory

        with pytest.raises(AuditIntegrityError, match="expected exactly one live token"):
            factory.execution.resolve_group_member_token(
                run_id="run-1", kind=FrameKind.FORK, group_id="fg-nonexistent", member_key="outer_a"
            )

    def test_raises_when_only_a_descendant_carries_the_frame(self) -> None:
        """A frame that exists ONLY as an ancestor of deeper tokens (the
        outer_a-only token itself was never minted, e.g. audit corruption or
        a test fixture that skipped it) must not silently resolve to a
        descendant."""
        setup = make_recorder_with_run(run_id="run-1")
        factory = setup.factory
        factory.data_flow.create_row_with_token(
            source_node_id=setup.source_node_id,
            row_index=0,
            source_row_index=0,
            ingest_sequence=0,
            row_id="row-1",
            data={},
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        self._mint(
            factory,
            run_id="run-1",
            row_id="row-1",
            token_id="tok-inner-a1",
            frames=[("fg-outer", "outer_a"), ("fg-inner", "inner_a1")],
        )

        with pytest.raises(AuditIntegrityError, match="expected exactly one live token"):
            factory.execution.resolve_group_member_token(run_id="run-1", kind=FrameKind.FORK, group_id="fg-outer", member_key="outer_a")

    def _row(self, setup) -> str:
        setup.factory.data_flow.create_row_with_token(
            source_node_id=setup.source_node_id,
            row_index=0,
            source_row_index=0,
            ingest_sequence=0,
            row_id="row-1",
            data={},
            coordination_token=leader_coordination_token(setup.factory, "run-1"),
        )
        return "row-1"

    def _merge(self, factory: RecorderFactory, children, row_id: str, *, step: int):
        from elspeth.contracts.audit import TokenRef
        from elspeth.contracts.schema_contract import SchemaContract

        return factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=step,
            parent_refs=[TokenRef(token_id=child.token_id, run_id="run-1") for child in children],
            row_id=row_id,
            merged_payload={"merged": True},
            merged_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

    def test_successful_inner_merge_supersedes_the_consumed_branch_token(self) -> None:
        """Final review F1: after an inner closer MERGES, both the original
        branch token and the merged token terminate at the outer frame. The
        merged token is a `token_parents` descendant of the branch token —
        the closer's own record of the succession — so it is the live
        member; the consumed branch token is superseded, never a second
        candidate. A sequential fork→merge→fork→merge chain resolves to the
        LATEST merged token by the same rule."""
        from elspeth.contracts.audit import TokenRef

        setup = make_recorder_with_run(run_id="run-1")
        factory = setup.factory
        row_id = self._row(setup)
        root = factory.data_flow.create_token(row_id, coordination_token=leader_coordination_token(factory, "run-1"))
        (branch_a, branch_b), outer_group = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=root.token_id, run_id="run-1"),
            row_id=row_id,
            branches=["a", "b"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_work_item_for_token(factory, (TokenRef(token_id=root.token_id, run_id="run-1")).token_id),
        )
        inner_children, _ = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=branch_b.token_id, run_id="run-1"),
            row_id=row_id,
            branches=["b1", "b2"],
            parent_lineage_path=branch_b.lineage_path,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_work_item_for_token(factory, (TokenRef(token_id=branch_b.token_id, run_id="run-1")).token_id),
        )
        merged_1 = self._merge(factory, inner_children, row_id, step=2)

        resolve = lambda: factory.execution.resolve_group_member_token(  # noqa: E731
            run_id="run-1", kind=FrameKind.FORK, group_id=outer_group, member_key="b"
        )
        assert resolve() == merged_1.token_id
        # The untouched sibling branch still resolves to its own token.
        assert (
            factory.execution.resolve_group_member_token(run_id="run-1", kind=FrameKind.FORK, group_id=outer_group, member_key="a")
            == branch_a.token_id
        )

        # Sequential nesting: fork the merged token again and merge again.
        second_children, _ = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=merged_1.token_id, run_id="run-1"),
            row_id=row_id,
            branches=["c1", "c2"],
            parent_lineage_path=merged_1.lineage_path,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_work_item_for_token(factory, (TokenRef(token_id=merged_1.token_id, run_id="run-1")).token_id),
        )
        merged_2 = self._merge(factory, second_children, row_id, step=4)
        assert resolve() == merged_2.token_id

    def test_two_unrelated_tokens_at_one_frame_still_fail_closed(self) -> None:
        """Supersession is structural, not positional: two tokens that
        terminate at the same frame with NO `token_parents` ancestry between
        them are genuinely ambiguous and must still raise, not pick one."""
        setup = make_recorder_with_run(run_id="run-1")
        factory = setup.factory
        self._row(setup)
        self._mint(factory, run_id="run-1", row_id="row-1", token_id="tok-outer-a", frames=[("fg-outer", "outer_a")])
        self._mint(factory, run_id="run-1", row_id="row-1", token_id="tok-outer-a-twin", frames=[("fg-outer", "outer_a")])

        with pytest.raises(AuditIntegrityError, match=r"expected exactly one live token .* found 2"):
            factory.execution.resolve_group_member_token(run_id="run-1", kind=FrameKind.FORK, group_id="fg-outer", member_key="outer_a")


# ---------------------------------------------------------------------------
# M4: Delegation signature alignment test
# ---------------------------------------------------------------------------


class TestDelegationSignatureAlignment:
    """Verify RecorderFactory.execution exposes all ExecutionRepository methods.

    This test verifies that every method on ExecutionRepository is accessible
    through the factory's execution property, ensuring the factory doesn't
    drift from the repository.
    """

    # Every public ExecutionRepository method, paired with an explicit accessor for
    # the factory side and the unbound repository function. Written out (rather
    # than resolved by name) so a factory that stopped exposing a method raises
    # AttributeError here; the coverage assertion below keeps the table pinned to
    # the live class, so a newly added repository method fails until it is listed.
    _DELEGATED_METHODS: ClassVar[tuple[ParameterSet, ...]] = (
        pytest.param(
            "begin_node_state", lambda execution: execution.begin_node_state, ExecutionRepository.begin_node_state, id="begin_node_state"
        ),
        pytest.param(
            "complete_node_state",
            lambda execution: execution.complete_node_state,
            ExecutionRepository.complete_node_state,
            id="complete_node_state",
        ),
        pytest.param("get_node_state", lambda execution: execution.get_node_state, ExecutionRepository.get_node_state, id="get_node_state"),
        pytest.param(
            "source_state_id_for_current_state",
            lambda execution: execution.source_state_id_for_current_state,
            ExecutionRepository.source_state_id_for_current_state,
            id="source_state_id_for_current_state",
        ),
        pytest.param(
            "record_routing_event",
            lambda execution: execution.record_routing_event,
            ExecutionRepository.record_routing_event,
            id="record_routing_event",
        ),
        pytest.param(
            "record_routing_events",
            lambda execution: execution.record_routing_events,
            ExecutionRepository.record_routing_events,
            id="record_routing_events",
        ),
        pytest.param(
            "allocate_call_index",
            lambda execution: execution.allocate_call_index,
            ExecutionRepository.allocate_call_index,
            id="allocate_call_index",
        ),
        pytest.param("begin_call", lambda execution: execution.begin_call, ExecutionRepository.begin_call, id="begin_call"),
        pytest.param("record_call", lambda execution: execution.record_call, ExecutionRepository.record_call, id="record_call"),
        pytest.param(
            "record_verification_decision",
            lambda execution: execution.record_verification_decision,
            ExecutionRepository.record_verification_decision,
            id="record_verification_decision",
        ),
        pytest.param(
            "get_verification_decision",
            lambda execution: execution.get_verification_decision,
            ExecutionRepository.get_verification_decision,
            id="get_verification_decision",
        ),
        pytest.param(
            "get_verification_decisions_for_run",
            lambda execution: execution.get_verification_decisions_for_run,
            ExecutionRepository.get_verification_decisions_for_run,
            id="get_verification_decisions_for_run",
        ),
        pytest.param(
            "get_verification_decisions_for_calls",
            lambda execution: execution.get_verification_decisions_for_calls,
            ExecutionRepository.get_verification_decisions_for_calls,
            id="get_verification_decisions_for_calls",
        ),
        pytest.param(
            "iter_verification_decisions_for_run",
            lambda execution: execution.iter_verification_decisions_for_run,
            ExecutionRepository.iter_verification_decisions_for_run,
            id="iter_verification_decisions_for_run",
        ),
        pytest.param(
            "get_all_calls_for_run",
            lambda execution: execution.get_all_calls_for_run,
            ExecutionRepository.get_all_calls_for_run,
            id="get_all_calls_for_run",
        ),
        pytest.param(
            "find_call_for_current_parent",
            lambda execution: execution.find_call_for_current_parent,
            ExecutionRepository.find_call_for_current_parent,
            id="find_call_for_current_parent",
        ),
        pytest.param(
            "list_source_calls_for_current_parent",
            lambda execution: execution.list_source_calls_for_current_parent,
            ExecutionRepository.list_source_calls_for_current_parent,
            id="list_source_calls_for_current_parent",
        ),
        pytest.param(
            "get_call_request_data",
            lambda execution: execution.get_call_request_data,
            ExecutionRepository.get_call_request_data,
            id="get_call_request_data",
        ),
        pytest.param(
            "begin_operation", lambda execution: execution.begin_operation, ExecutionRepository.begin_operation, id="begin_operation"
        ),
        pytest.param(
            "complete_operation",
            lambda execution: execution.complete_operation,
            ExecutionRepository.complete_operation,
            id="complete_operation",
        ),
        pytest.param(
            "allocate_operation_call_index",
            lambda execution: execution.allocate_operation_call_index,
            ExecutionRepository.allocate_operation_call_index,
            id="allocate_operation_call_index",
        ),
        pytest.param(
            "record_operation_call",
            lambda execution: execution.record_operation_call,
            ExecutionRepository.record_operation_call,
            id="record_operation_call",
        ),
        pytest.param("get_operation", lambda execution: execution.get_operation, ExecutionRepository.get_operation, id="get_operation"),
        pytest.param(
            "get_operation_calls",
            lambda execution: execution.get_operation_calls,
            ExecutionRepository.get_operation_calls,
            id="get_operation_calls",
        ),
        pytest.param(
            "get_operations_for_run",
            lambda execution: execution.get_operations_for_run,
            ExecutionRepository.get_operations_for_run,
            id="get_operations_for_run",
        ),
        pytest.param(
            "get_all_operation_calls_for_run",
            lambda execution: execution.get_all_operation_calls_for_run,
            ExecutionRepository.get_all_operation_calls_for_run,
            id="get_all_operation_calls_for_run",
        ),
        pytest.param(
            "find_call_by_request_hash",
            lambda execution: execution.find_call_by_request_hash,
            ExecutionRepository.find_call_by_request_hash,
            id="find_call_by_request_hash",
        ),
        pytest.param(
            "get_call_response_data",
            lambda execution: execution.get_call_response_data,
            ExecutionRepository.get_call_response_data,
            id="get_call_response_data",
        ),
        pytest.param("create_batch", lambda execution: execution.create_batch, ExecutionRepository.create_batch, id="create_batch"),
        pytest.param(
            "update_batch_status",
            lambda execution: execution.update_batch_status,
            ExecutionRepository.update_batch_status,
            id="update_batch_status",
        ),
        pytest.param("complete_batch", lambda execution: execution.complete_batch, ExecutionRepository.complete_batch, id="complete_batch"),
        pytest.param("get_batch", lambda execution: execution.get_batch, ExecutionRepository.get_batch, id="get_batch"),
        pytest.param("get_batches", lambda execution: execution.get_batches, ExecutionRepository.get_batches, id="get_batches"),
        pytest.param(
            "get_incomplete_batches",
            lambda execution: execution.get_incomplete_batches,
            ExecutionRepository.get_incomplete_batches,
            id="get_incomplete_batches",
        ),
        pytest.param(
            "get_batch_members",
            lambda execution: execution.get_batch_members,
            ExecutionRepository.get_batch_members,
            id="get_batch_members",
        ),
        pytest.param(
            "get_all_batch_members_for_run",
            lambda execution: execution.get_all_batch_members_for_run,
            ExecutionRepository.get_all_batch_members_for_run,
            id="get_all_batch_members_for_run",
        ),
        pytest.param("retry_batch", lambda execution: execution.retry_batch, ExecutionRepository.retry_batch, id="retry_batch"),
        pytest.param("get_artifacts", lambda execution: execution.get_artifacts, ExecutionRepository.get_artifacts, id="get_artifacts"),
        pytest.param(
            "begin_node_states_many",
            lambda execution: execution.begin_node_states_many,
            ExecutionRepository.begin_node_states_many,
            id="begin_node_states_many",
        ),
        pytest.param(
            "complete_aggregation_result",
            lambda execution: execution.complete_aggregation_result,
            ExecutionRepository.complete_aggregation_result,
            id="complete_aggregation_result",
        ),
        pytest.param(
            "complete_aggregation_failure",
            lambda execution: execution.complete_aggregation_failure,
            ExecutionRepository.complete_aggregation_failure,
            id="complete_aggregation_failure",
        ),
        pytest.param(
            "complete_coalesce_failure",
            lambda execution: execution.complete_coalesce_failure,
            ExecutionRepository.complete_coalesce_failure,
            id="complete_coalesce_failure",
        ),
        pytest.param(
            "complete_collector_failure",
            lambda execution: execution.complete_collector_failure,
            ExecutionRepository.complete_collector_failure,
            id="complete_collector_failure",
        ),
        pytest.param(
            "get_max_node_state_attempts",
            lambda execution: execution.get_max_node_state_attempts,
            ExecutionRepository.get_max_node_state_attempts,
            id="get_max_node_state_attempts",
        ),
        pytest.param(
            "get_open_node_state_ids",
            lambda execution: execution.get_open_node_state_ids,
            ExecutionRepository.get_open_node_state_ids,
            id="get_open_node_state_ids",
        ),
        pytest.param(
            "row_id_for_token",
            lambda execution: execution.row_id_for_token,
            ExecutionRepository.row_id_for_token,
            id="row_id_for_token",
        ),
        pytest.param(
            "resolve_group_member_token",
            lambda execution: execution.resolve_group_member_token,
            ExecutionRepository.resolve_group_member_token,
            id="resolve_group_member_token",
        ),
        pytest.param(
            "reconcile_source_completions_from_scheduler",
            lambda execution: execution.reconcile_source_completions_from_scheduler,
            ExecutionRepository.reconcile_source_completions_from_scheduler,
            id="reconcile_source_completions_from_scheduler",
        ),
        pytest.param(
            "record_completed_node_state",
            lambda execution: execution.record_completed_node_state,
            ExecutionRepository.record_completed_node_state,
            id="record_completed_node_state",
        ),
        pytest.param(
            "record_completed_node_state_on",
            lambda execution: execution.record_completed_node_state_on,
            ExecutionRepository.record_completed_node_state_on,
            id="record_completed_node_state_on",
        ),
        pytest.param(
            "get_group_record",
            lambda execution: execution.get_group_record,
            ExecutionRepository.get_group_record,
            id="get_group_record",
        ),
        pytest.param(
            "get_collector_group_failures_for_run",
            lambda execution: execution.get_collector_group_failures_for_run,
            ExecutionRepository.get_collector_group_failures_for_run,
            id="get_collector_group_failures_for_run",
        ),
        pytest.param(
            "any_member_token_for_group",
            lambda execution: execution.any_member_token_for_group,
            ExecutionRepository.any_member_token_for_group,
            id="any_member_token_for_group",
        ),
        pytest.param(
            "member_keys_for_group",
            lambda execution: execution.member_keys_for_group,
            ExecutionRepository.member_keys_for_group,
            id="member_keys_for_group",
        ),
        pytest.param(
            "superseded_call_ids",
            lambda execution: execution.superseded_call_ids,
            ExecutionRepository.superseded_call_ids,
            id="superseded_call_ids",
        ),
    )

    def test_delegation_table_covers_every_public_repository_method(self) -> None:
        """The table above must name exactly ExecutionRepository's public methods."""
        listed = {str(param.id) for param in self._DELEGATED_METHODS}
        public = {name for name, value in vars(ExecutionRepository).items() if not name.startswith("_") and callable(value)}
        assert listed == public, f"delegation table drifted: missing={public - listed}, extra={listed - public}"

    @pytest.mark.parametrize(("method_name", "read_factory_method", "repo_method"), _DELEGATED_METHODS)
    def test_signature_alignment(
        self,
        method_name: str,
        read_factory_method: Callable[[ExecutionRepository], object],
        repo_method: object,
    ) -> None:
        """Method must exist on RecorderFactory.execution with correct signature."""
        factory = make_factory()
        factory_method = read_factory_method(factory.execution)

        factory_sig = inspect.signature(factory_method)
        repo_sig = inspect.signature(repo_method)

        factory_params = [(name, p.kind, p.default) for name, p in factory_sig.parameters.items() if name != "self"]
        repo_params = [(name, p.kind, p.default) for name, p in repo_sig.parameters.items() if name != "self"]

        assert factory_params == repo_params, (
            f"Signature mismatch for {method_name}:\n  Factory:  {factory_params}\n  Repo:     {repo_params}"
        )


class TestResolvedPromptTemplateHashAnchor:
    """A bad approved_prompt_artifact_hash must leave zero `calls` rows.

    Regression for elspeth-a94e626a36: the hash anchor was inserted into `calls`
    before Call.__post_init__ validated it, so a non-LLM or malformed hash
    committed an audit row and only then raised — a Tier-1 violation. The
    invariant is now validated BEFORE any insert at both write sites.
    """

    @staticmethod
    def _calls_row_count(db: LandscapeDB) -> int:
        from sqlalchemy import func, select

        from elspeth.core.landscape.schema import calls_table

        with db.connection() as conn:
            return int(conn.execute(select(func.count()).select_from(calls_table)).scalar_one())

    def test_state_call_non_llm_hash_leaves_no_row(self) -> None:
        db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )

        # Non-LLM call carrying a (well-formed) hash violates the LLM-only rule.
        with pytest.raises(ValueError, match="only for CallType"):
            repo.record_call(
                state.state_id,
                idx,
                CallType.HTTP,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": "hello"}),
                effect_class=CallEffect.READS,
                approved_prompt_artifact_hash="a" * 64,
                member_token=_leader_token(repo).membership,
                work_item=_work_item_for_state(repo, state.state_id),
            )
        assert self._calls_row_count(db) == 0

    def test_state_call_malformed_hash_leaves_no_row(self) -> None:
        db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )

        with pytest.raises(ValueError, match="64-character lowercase hex"):
            repo.record_call(
                state.state_id,
                idx,
                CallType.LLM,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": "hello"}),
                approved_prompt_artifact_hash="not-a-valid-sha256",
                member_token=_leader_token(repo).membership,
                work_item=_work_item_for_state(repo, state.state_id),
            )
        assert self._calls_row_count(db) == 0

    def test_operation_call_non_llm_hash_leaves_no_row(self) -> None:
        db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        with pytest.raises(ValueError, match="only for CallType"):
            repo.record_operation_call(
                op.operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": "hello"}),
                effect_class=CallEffect.READS,
                approved_prompt_artifact_hash="a" * 64,
                coordination_token=_leader_token(repo),
            )
        assert self._calls_row_count(db) == 0

    def test_operation_call_malformed_hash_leaves_no_row(self) -> None:
        db, repo, _fac, _tok = _make_repo_with_token()
        op = repo.begin_operation("source-0", "source_load", coordination_token=_leader_token(repo))

        with pytest.raises(ValueError, match="64-character lowercase hex"):
            repo.record_operation_call(
                op.operation_id,
                CallType.LLM,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": "hello"}),
                approved_prompt_artifact_hash="ABC",
                coordination_token=_leader_token(repo),
            )
        assert self._calls_row_count(db) == 0

    def test_valid_llm_hash_still_records(self) -> None:
        """A well-formed LLM hash records exactly one row (fix must not over-reject)."""
        db, repo, _fac, tok = _make_repo_with_token()
        state = repo.begin_node_state(tok, "transform-1", 1, {"a": 1}, member_token=_leader_token(repo).membership)
        idx = repo.allocate_call_index(
            state.state_id, member_token=_leader_token(repo).membership, work_item=_work_item_for_state(repo, state.state_id)
        )

        call = repo.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": "hello"}),
            approved_prompt_artifact_hash="a" * 64,
            member_token=_leader_token(repo).membership,
            work_item=_work_item_for_state(repo, state.state_id),
        )
        assert call.approved_prompt_artifact_hash == "a" * 64
        assert self._calls_row_count(db) == 1


class TestAggregationReceiptProbeOutcome:
    """Post-failure idempotency probe: declared outcomes, integrity signal propagates.

    Pins the mechanism of the elspeth-ca0a7e71b1 fix: the probe's handler
    catches ONLY SQLAlchemyError (store unreadable → PROBE_UNAVAILABLE);
    an AuditIntegrityError raised by receipt comparison is a detected Tier-1
    divergence and must propagate, never be reclassified.
    """

    @staticmethod
    def _bare_probe_self(db: object) -> ExecutionRepository:
        probe_self = ExecutionRepository.__new__(ExecutionRepository)
        probe_self._db = db  # type: ignore[attr-defined]
        return probe_self

    @staticmethod
    def _stub_db(execute_result: object = None, raise_on_execute: Exception | None = None) -> object:
        class _StubResult:
            def one_or_none(self) -> object:
                return execute_result

        class _StubConn:
            def execute(self, *_args: object, **_kwargs: object) -> _StubResult:
                if raise_on_execute is not None:
                    raise raise_on_execute
                return _StubResult()

        class _StubDB:
            @contextmanager
            def read_only_connection(self):  # type: ignore[no-untyped-def]
                yield _StubConn()

        return _StubDB()

    def test_probe_unavailable_when_store_unreadable(self) -> None:
        from sqlalchemy.exc import OperationalError

        from elspeth.core.landscape.execution_repository import _ReceiptProbeOutcome

        repo = self._bare_probe_self(self._stub_db(raise_on_execute=OperationalError("stmt", {}, Exception("down"))))
        outcome = repo._probe_existing_aggregation_receipt(
            state_id="s",
            batch_id="b",
            receipt_is_exact=lambda *_a, **_k: True,
        )
        assert outcome is _ReceiptProbeOutcome.PROBE_UNAVAILABLE

    def test_no_match_when_rows_absent(self) -> None:
        from elspeth.core.landscape.execution_repository import _ReceiptProbeOutcome

        repo = self._bare_probe_self(self._stub_db(execute_result=None))
        outcome = repo._probe_existing_aggregation_receipt(
            state_id="s",
            batch_id="b",
            receipt_is_exact=lambda *_a, **_k: True,
        )
        assert outcome is _ReceiptProbeOutcome.NO_MATCH

    def test_match_when_receipt_exact(self) -> None:
        from elspeth.core.landscape.execution_repository import _ReceiptProbeOutcome

        repo = self._bare_probe_self(self._stub_db(execute_result=object()))
        outcome = repo._probe_existing_aggregation_receipt(
            state_id="s",
            batch_id="b",
            receipt_is_exact=lambda *_a, **_k: True,
        )
        assert outcome is _ReceiptProbeOutcome.MATCH

    def test_audit_integrity_error_propagates(self) -> None:
        def diverged(*_a: object, **_k: object) -> bool:
            raise AuditIntegrityError("aggregation receipt diverged")

        repo = self._bare_probe_self(self._stub_db(execute_result=object()))
        with pytest.raises(AuditIntegrityError, match="diverged"):
            repo._probe_existing_aggregation_receipt(state_id="s", batch_id="b", receipt_is_exact=diverged)
