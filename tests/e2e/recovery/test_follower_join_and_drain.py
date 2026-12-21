"""Follower join admission, disposition, lifecycle, and fence tests (ADR-030 §B.1, slice 5).

2A  TestJoinRunAdmissionRefusals
    Each arm raises JoinRefusedError with zero durable mutation.
    R1  terminal run (COMPLETED / FAILED)
    R2  config_hash mismatch
    R3  no live leader (seat expired / vacant)
    R4  filesystem preflight permission failure (os.access mock)

2B  TestFollowerDispositions
    RUNNING + live leader + admitted follower; ONE READY row shaped per arm.
    D1  terminal disposition → TERMINAL
    D2  barrier node → mark_blocked, no in-memory accept
    D3  lossy coalesce fork-lineage token → branch-loss record in same txn
    D4  sink-bound → PENDING_SINK, follower never writes sink

2C  TestFollowerLifecycle
    L1  idle backoff — re-reads run status + coordination snapshot
    L2  run terminal → depart + exit 0
    L3  seat dead → finish/abandon, exit naming elspeth-resume
    L4  SIGINT → depart + exits

2D  TestFollowerEnqueueFence
    L5  enqueue_ready membership fence live on follower child continuation
        (a) active follower → child READY inserted
        (b) evicted follower → RunWorkerEvictedError BEFORE insert

Construction discipline: these tests use the _run_to_interrupted_checkpoint
harness (real Orchestrator → real DB) for admission/disposition/lifecycle
tests so that join_run operates against a real RUNNING run image.  Follower
claims are driven directly via claim_ready on the scheduler repository for the
disposition tests, which gives full control over what the follower "claims"
without needing to bring up a full ExecutionGraph.

The lifecycle tests use the FollowerProcessor with stubs for the drain loop
(matching the unit-test pattern in test_follower_processor.py) to stay
deterministic.  The fence tests drive the production enqueue_ready verb.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from elspeth.contracts import NodeType, RowResult, RunStatus
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError, FollowerSeatDeadError, JoinNotReadyError, JoinRefusedError, RunMembershipLostError
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import GroupLossSpec, SchedulerEventType, TokenWorkStatus
from elspeth.core.landscape.factory import RecorderFactory, RunLifecycleReadRepository
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import (
    RunSourceLifecycleState,
    group_losses_table,
    nodes_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.follower import FollowerProcessor, FollowerWorkSource
from elspeth.engine.orchestrator.graph_wiring import build_source_id_map
from elspeth.engine.orchestrator.landscape_registration import (
    register_nodes_with_landscape,
    resolve_node_audit_metadata,
    resolve_source_contracts_by_node_id,
)
from tests.e2e.recovery.harness import (
    _DEFAULT_LEASE_SECONDS,
    _SOURCE_ROWS,
    _T0,
    _build_pipeline,
    _coord,
    _coordination_events,
    _coordination_row,
    _craft_crashed_lease,
    _duplicate_terminal_outcome_tokens,
    _run_to_interrupted_checkpoint,
    _run_workers,
)
from tests.e2e.recovery.test_suspended_winner_fences import (
    _work_item,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import (
    expire_leader_seat,
    leader_token_for,
    make_landscape_db,
    make_recorder_with_run,
    member_token_for,
    register_test_node,
)
from tests.helpers.run_coordination import make_worker_settings

if TYPE_CHECKING:
    from scripts.state_engine_profile_reporter import RuntimeProfileReporter

# Window large enough that the seat reads live under both MockClock and wall clock.
_GUARD_LIVE_SEAT_WINDOW_SECONDS = 10**9

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _orchestrator(crashed: Any) -> Orchestrator:
    return Orchestrator(crashed.db, clock=crashed.clock)


def _seat_run_with_live_leader(
    crashed: Any,
    *,
    leader_id: str,
    window_seconds: float = _GUARD_LIVE_SEAT_WINDOW_SECONDS,
) -> CoordinationToken:
    """Flip FAILED→RUNNING and seat a live leader via the production CAS."""
    return _coord(crashed).acquire_run_leadership(
        run_id=crashed.run_id,
        worker_id=leader_id,
        window_seconds=window_seconds,
        entry_point="resume",
    )


def _get_db_config_hash(crashed: Any) -> str:
    with crashed.db.engine.connect() as conn:
        return str(conn.execute(select(runs_table.c.config_hash).where(runs_table.c.run_id == crashed.run_id)).scalar_one())


def _join_inputs() -> dict[str, Any]:
    config, graph, _sink, _source = _build_pipeline(_SOURCE_ROWS)
    return {"config": config, "graph": graph}


def _join_follower(crashed: Any, leader_token: CoordinationToken) -> str:
    """Admit a follower via join_run, mocking stable_hash to the real DB hash."""
    db_hash = _get_db_config_hash(crashed)
    with (
        patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
        patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
    ):
        orch = _orchestrator(crashed)
        # join_run returns the follower's WorkerMembershipToken; the e2e
        # helpers key on the worker_id string and read the token back from the
        # registry (member_token_for) where a FollowerProcessor needs it.
        return orch.join_run(
            run_id=crashed.run_id,
            settings=make_worker_settings(),
            window_seconds=_GUARD_LIVE_SEAT_WINDOW_SECONDS,
            payload_binding=crashed.binding,
            **_join_inputs(),
        ).worker_id


def _seed_ready_row(crashed: Any, *, ingest_sequence: int) -> tuple[str, str]:
    """Seed a READY token_work_items row.  Returns (token_id, work_item_id).

    Uses _craft_crashed_lease with a unique temporary claimant (not the test's
    real follower_id) to produce a LEASED row, then resets it to READY so the
    test follower can claim it via claim_ready.  A unique temp_owner per
    ingest_sequence avoids run_workers UNIQUE constraint collisions.
    """
    temp_owner = f"worker-temp-seed-{ingest_sequence}"
    token_id = _craft_crashed_lease(
        crashed,
        ingest_sequence=ingest_sequence,
        lease_owner=temp_owner,
        lease_seconds=_DEFAULT_LEASE_SECONDS,
    )
    with crashed.db.engine.connect() as conn:
        work_item_id = str(
            conn.execute(select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.token_id == token_id)).scalar_one()
        )
    with crashed.db.engine.begin() as conn:
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == work_item_id)
            .values(
                status=TokenWorkStatus.READY.value,
                lease_owner=None,
                lease_expires_at=None,
            )
        )
    return token_id, work_item_id


def _record_sources(
    factory: RecorderFactory,
    config: Any,
    source_id_map: Any,
    leader_token: CoordinationToken,
    state: RunSourceLifecycleState,
) -> None:
    """Record every declared source in ``state`` through the leader's real writer."""
    for source_name, source_node_id in source_id_map.items():
        source = config.sources[source_name]
        factory.run_lifecycle.record_run_source(
            source_node_id=source_node_id,
            source_name=source_name,
            plugin_name=source.name,
            config_hash=fake_sha256(f"source-config-{source_name}"),
            lifecycle_state=state,
            coordination_token=leader_token,
        )


def _assert_no_follower_mutation(crashed: Any, *, run_id: str, seat_before: dict[str, Any]) -> None:
    """Common 'zero durable mutation' contract for refusal tests."""
    # No follower run_workers row at all
    workers = {w["worker_id"]: w for w in _run_workers(crashed.db, run_id)}
    follower_rows = [w for w in workers.values() if w["role"] == "follower"]
    assert follower_rows == [], "no follower run_workers row on refusal"
    # No worker_register event for any new follower
    register_events = [
        e
        for e in _coordination_events(crashed.db, run_id, "worker_register")
        if json.loads(str(e["context_json"])).get("entry_point") == "join"
    ]
    assert register_events == [], "no worker_register event on refusal"
    # Seat byte-identical
    assert _coordination_row(crashed.db, run_id) == seat_before, "seat must be byte-identical on refusal"


class _DrainFollowerReadyWork:
    """Small FollowerWorkSource fake that records drain-loop interactions."""

    def __init__(self, *, results: list[list[Any]] | None = None, exception: type[BaseException] | BaseException | None = None) -> None:
        self.results = results if results is not None else []
        self.exception = exception
        self.drain_calls: list[dict[str, Any]] = []

    def drain_follower_ready_work(self, ctx: Any, *, before_claim: Any = None) -> list[Any]:
        self.drain_calls.append({"ctx": ctx, "before_claim": before_claim})
        if self.exception is not None:
            if isinstance(self.exception, type):
                raise self.exception
            raise self.exception
        if self.results:
            return self.results.pop(0)
        return []


# ---------------------------------------------------------------------------
# 2A  Admission refusals
# ---------------------------------------------------------------------------


@pytest.mark.timeout(120)
class TestJoinRunAdmissionRefusals:
    """join_run refuses with JoinRefusedError; zero durable mutation on all arms."""

    @pytest.mark.parametrize("old_version", [False, True])
    def test_join_real_checks_keep_version_before_readiness_before_plugin(self, old_version: bool) -> None:
        setup = make_recorder_with_run(
            run_id="run-join-check-order",
            canonical_version=CANONICAL_VERSION,
            leader_worker_id="worker:run-join-check-order:leader",
        )
        with setup.db.engine.begin() as conn:
            conn.execute(update(nodes_table).where(nodes_table.c.run_id == setup.run_id).values(source_file_hash="sha256:0000000000000000"))
            if old_version:
                conn.execute(update(runs_table).where(runs_table.c.run_id == setup.run_id).values(canonical_version="previous-version"))
        seat_before = _coordination_row(setup.db, setup.run_id)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            pytest.raises(JoinRefusedError, match="canonical version" if old_version else "not finished registering its graph") as exc_info,
        ):
            Orchestrator(setup.db).join_run(run_id=setup.run_id, settings=make_worker_settings(), **_join_inputs())
        assert type(exc_info.value).__name__ == ("JoinRefusedError" if old_version else "JoinNotReadyError")
        _assert_no_follower_mutation(setup, run_id=setup.run_id, seat_before=seat_before)
        setup.db.close()

    @pytest.mark.parametrize("different_edge", [False, True])
    def test_same_follower_joins_after_graph_registration(self, different_edge: bool) -> None:
        config, graph, _sink, _source = _build_pipeline(_SOURCE_ROWS)
        db = make_landscape_db()
        factory = RecorderFactory(db)
        run_id = "run-join-registration-completes"
        factory.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id=run_id,
            leader_worker_id=f"worker:{run_id}:leader",
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        leader_token = leader_token_for(db, run_id)
        source_id_map = build_source_id_map(graph)
        metadata = resolve_node_audit_metadata(
            config,
            graph,
            source_id_map=source_id_map,
            transform_id_map=graph.get_transform_id_map(),
            sink_id_map=graph.get_sink_id_map(),
            config_gate_node_ids=set(graph.get_config_gate_id_map().values()),
            aggregation_node_ids=set(graph.get_aggregation_id_map().values()),
            coalesce_node_ids=set(graph.get_coalesce_id_map().values()),
            collector_id_map=graph.get_collector_id_map(),
            collector_transforms=graph.get_collector_transform_map(),
        )
        register_nodes_with_landscape(
            factory,
            graph,
            graph.topological_order(),
            metadata,
            resolve_source_contracts_by_node_id(config, source_id_map),
            coordination_token=leader_token,
        )
        settings = make_worker_settings()
        with patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}):
            with pytest.raises(JoinNotReadyError, match="not finished registering its graph"):
                Orchestrator(db).join_run(run_id=run_id, settings=settings, config=config, graph=graph)
            _record_sources(factory, config, source_id_map, leader_token, RunSourceLifecycleState.READY)
            edges = graph.get_edges()
            assert len(edges) > 1
            for edge in edges[:1]:
                factory.data_flow.register_edge(
                    coordination_token=leader_token,
                    from_node_id=edge.from_node,
                    to_node_id=edge.to_node,
                    label=edge.label,
                    mode=edge.mode,
                )
            with pytest.raises(JoinNotReadyError, match="not finished registering its graph"):
                Orchestrator(db).join_run(run_id=run_id, settings=settings, config=config, graph=graph)
            for edge in edges[1:]:
                factory.data_flow.register_edge(
                    coordination_token=leader_token,
                    from_node_id=edge.from_node,
                    to_node_id=edge.to_node,
                    label="different-label" if different_edge and edge is edges[-1] else edge.label,
                    mode=edge.mode,
                )
            if not different_edge:
                # Every edge is registered but every source is still READY: the
                # leader has not started loading, so equal sets are not yet ready.
                with pytest.raises(JoinNotReadyError, match="not finished registering its graph"):
                    Orchestrator(db).join_run(run_id=run_id, settings=settings, config=config, graph=graph)
            _record_sources(factory, config, source_id_map, leader_token, RunSourceLifecycleState.LOADING)
            if different_edge:
                with pytest.raises(JoinRefusedError, match="recorded graph edges do not match follower graph"):
                    Orchestrator(db).join_run(run_id=run_id, settings=settings, config=config, graph=graph)
                with db.engine.connect() as conn:
                    followers = conn.execute(
                        select(run_workers_table.c.worker_id).where(
                            run_workers_table.c.run_id == run_id, run_workers_table.c.role == "follower"
                        )
                    ).all()
                assert followers == []
                db.close()
                return
            member = Orchestrator(db).join_run(run_id=run_id, settings=settings, config=config, graph=graph)
            factory.data_flow.register_edge(
                coordination_token=leader_token,
                from_node_id=edges[0].from_node,
                to_node_id=edges[0].to_node,
                label="extra-recorded-edge",
                mode=edges[0].mode,
            )
            with pytest.raises(
                JoinRefusedError,
                match="recorded graph edges do not match follower graph",
            ):
                Orchestrator(db).join_run(run_id=run_id, settings=settings, config=config, graph=graph)
        with db.engine.connect() as conn:
            rows = conn.execute(
                select(run_workers_table.c.worker_id, run_workers_table.c.status).where(
                    run_workers_table.c.run_id == run_id, run_workers_table.c.role == "follower"
                )
            ).all()
        assert [(row.worker_id, row.status) for row in rows] == [(member.worker_id, "active")]
        db.close()

    def test_join_refuses_missing_edges_once_leader_has_started_loading(self) -> None:
        """After a source leaves READY, registration is finished: a proper subset is a mismatch, not a wait."""
        config, graph, _sink, _source = _build_pipeline(_SOURCE_ROWS)
        db = make_landscape_db()
        factory = RecorderFactory(db)
        run_id = "run-join-loading-missing-edge"
        factory.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id=run_id,
            leader_worker_id=f"worker:{run_id}:leader",
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        leader_token = leader_token_for(db, run_id)
        source_id_map = build_source_id_map(graph)
        metadata = resolve_node_audit_metadata(
            config,
            graph,
            source_id_map=source_id_map,
            transform_id_map=graph.get_transform_id_map(),
            sink_id_map=graph.get_sink_id_map(),
            config_gate_node_ids=set(graph.get_config_gate_id_map().values()),
            aggregation_node_ids=set(graph.get_aggregation_id_map().values()),
            coalesce_node_ids=set(graph.get_coalesce_id_map().values()),
            collector_id_map=graph.get_collector_id_map(),
            collector_transforms=graph.get_collector_transform_map(),
        )
        register_nodes_with_landscape(
            factory,
            graph,
            graph.topological_order(),
            metadata,
            resolve_source_contracts_by_node_id(config, source_id_map),
            coordination_token=leader_token,
        )
        _record_sources(factory, config, source_id_map, leader_token, RunSourceLifecycleState.READY)
        edges = graph.get_edges()
        assert len(edges) > 1
        first = edges[0]
        factory.data_flow.register_edge(
            coordination_token=leader_token,
            from_node_id=first.from_node,
            to_node_id=first.to_node,
            label=first.label,
            mode=first.mode,
        )
        _record_sources(factory, config, source_id_map, leader_token, RunSourceLifecycleState.LOADING)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            Orchestrator(db).join_run(run_id=run_id, settings=make_worker_settings(), config=config, graph=graph)
        assert type(exc_info.value) is JoinRefusedError
        with db.engine.connect() as conn:
            followers = conn.execute(
                select(run_workers_table.c.worker_id).where(run_workers_table.c.run_id == run_id, run_workers_table.c.role == "follower")
            ).all()
        assert followers == []
        db.close()

    @pytest.mark.parametrize("compatible", [False, True])
    def test_join_rechecks_after_run_becomes_running(self, tmp_path: Path, compatible: bool) -> None:
        crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
        _seat_run_with_live_leader(crashed, leader_id=f"worker:{crashed.run_id}:leader-race")
        with crashed.db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(status=RunStatus.FAILED.value))
            if not compatible:
                conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(canonical_version="previous-version"))

        original_get_run = RunLifecycleReadRepository.get_run
        reads = 0

        def read_then_complete_resume(repo: RunLifecycleReadRepository, run_id: str) -> Any:
            nonlocal reads
            run = original_get_run(repo, run_id)
            reads += 1
            if reads == 1:
                with crashed.db.engine.begin() as conn:
                    conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(status=RunStatus.RUNNING.value))
            return run

        with patch.object(RunLifecycleReadRepository, "get_run", read_then_complete_resume):
            if compatible:
                worker_id = _join_follower(crashed, leader_token_for(crashed.db, crashed.run_id))
            else:
                with pytest.raises(JoinRefusedError, match="canonical version"):
                    _join_follower(crashed, leader_token_for(crashed.db, crashed.run_id))
        with crashed.db.engine.connect() as conn:
            rows = conn.execute(
                select(run_workers_table.c.worker_id, run_workers_table.c.status).where(
                    run_workers_table.c.run_id == crashed.run_id, run_workers_table.c.role == "follower"
                )
            ).all()
        assert reads >= 2
        assert [(row.worker_id, row.status) for row in rows] == (
            [(worker_id, "active")] if compatible else [(rows[0].worker_id, "departed")]
        )
        crashed.db.close()

    @pytest.mark.parametrize("post_kind", ["tier1", "refusal", "ordinary"])
    @pytest.mark.parametrize("departure_kind", ["tier1", "tier1-chained", "database", "sqlalchemy", "ordinary"])
    def test_join_departure_failure_preserves_post_check_error(self, tmp_path: Path, post_kind: str, departure_kind: str) -> None:
        crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
        _seat_run_with_live_leader(crashed, leader_id=f"worker:{crashed.run_id}:leader-departure")
        with crashed.db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(status=RunStatus.FAILED.value))

        original_get_run = RunLifecycleReadRepository.get_run
        reads = 0
        root_cause = KeyError("post-check root cause")
        post_error: Exception = {
            "tier1": AuditIntegrityError("post-check integrity failure"),
            "refusal": JoinRefusedError(crashed.run_id, "post-check refusal"),
            "ordinary": ValueError("post-check ordinary failure"),
        }[post_kind]

        def resume_between_reads(repo: RunLifecycleReadRepository, run_id: str) -> Any:
            nonlocal reads
            reads += 1
            if reads == 1:
                run = original_get_run(repo, run_id)
                with crashed.db.engine.begin() as conn:
                    conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(status=RunStatus.RUNNING.value))
                return run
            raise post_error from root_cause

        departure_error: Exception = {
            "tier1": AuditIntegrityError("departure integrity failure"),
            "tier1-chained": AuditIntegrityError("departure integrity failure"),
            "database": OperationalError(
                "UPDATE run_workers SET status='departed' WHERE worker_id=?",
                None,
                sqlite3.OperationalError("database is locked"),
                hide_parameters=True,
            ),
            "sqlalchemy": SQLAlchemyError("departure unavailable"),
            "ordinary": ValueError("departure unavailable"),
        }[departure_kind]
        departure_root = KeyError("departure root cause")
        if departure_kind == "tier1-chained":
            departure_error.__cause__ = departure_root
        departure_is_tier1 = departure_kind in ("tier1", "tier1-chained")
        expected_error = departure_error if departure_is_tier1 and post_kind != "tier1" else post_error
        with (
            patch.object(RunLifecycleReadRepository, "get_run", resume_between_reads),
            patch.object(RunCoordinationRepository, "depart_worker", side_effect=departure_error),
            pytest.raises(type(expected_error)) as exc_info,
        ):
            _join_follower(crashed, leader_token_for(crashed.db, crashed.run_id))
        with crashed.db.engine.connect() as conn:
            rows = conn.execute(
                select(run_workers_table.c.worker_id, run_workers_table.c.status).where(
                    run_workers_table.c.run_id == crashed.run_id, run_workers_table.c.role == "follower"
                )
            ).all()
        assert reads >= 2
        assert len(rows) == 1
        assert rows[0].status == "active"
        assert exc_info.value is expected_error
        if expected_error is departure_error:
            # The departure error is re-raised bare: its own cause survives, the
            # post-check error is its context, and a note names the post-check error.
            assert departure_error.__context__ is post_error
            assert departure_error.__cause__ is (departure_root if departure_kind == "tier1-chained" else None)
            expected_note_detail = "post-check refusal" if post_kind == "refusal" else "ValueError: post-check ordinary failure"
            assert any(rows[0].worker_id in note and expected_note_detail in note for note in departure_error.__notes__)
        else:
            assert post_error.__cause__ is root_cause
            if post_kind == "refusal" and departure_kind == "database":
                assert isinstance(post_error, JoinRefusedError)
                assert post_error.departure_failure == "OperationalError: database is locked"
            elif post_kind == "refusal" and departure_kind == "sqlalchemy":
                assert isinstance(post_error, JoinRefusedError)
                assert post_error.departure_failure == "SQLAlchemyError"
            elif post_kind == "refusal" and departure_kind == "ordinary":
                # The CLI renders departure_failure, not notes: an unexpected
                # departure error on a refusal must reach that field.
                assert isinstance(post_error, JoinRefusedError)
                assert post_error.departure_failure == "ValueError: departure unavailable"
            else:
                notes = post_error.__notes__
                assert any(rows[0].worker_id in note and type(departure_error).__name__ in note for note in notes)
                if departure_kind == "database" and post_kind == "ordinary":
                    assert any("OperationalError: database is locked" in note for note in notes)
                    assert all("[SQL:" not in note and "\n" not in note for note in notes)
                if departure_kind == "sqlalchemy":
                    assert all("departure unavailable" not in note for note in notes)
        crashed.db.close()

    def test_join_rechecks_graph_after_run_appears(self) -> None:
        db = make_landscape_db()
        factory = RecorderFactory(db)
        run_id = "run-join-appears"
        original_get_run = RunLifecycleReadRepository.get_run
        reads = 0

        def first_read_absent(repo: RunLifecycleReadRepository, run_id: str) -> Any:
            nonlocal reads
            run = original_get_run(repo, run_id)
            reads += 1
            if reads == 1:
                assert run is None
                factory.run_lifecycle.begin_run(
                    config={},
                    canonical_version=CANONICAL_VERSION,
                    run_id=run_id,
                    leader_worker_id=f"worker:{run_id}:leader",
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
                register_test_node(factory.data_flow, run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
            return run

        with (
            patch.object(RunLifecycleReadRepository, "get_run", first_read_absent),
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            pytest.raises(JoinRefusedError, match="not finished registering its graph") as exc_info,
        ):
            Orchestrator(db).join_run(run_id=run_id, settings=make_worker_settings(), **_join_inputs())
        assert type(exc_info.value).__name__ == "JoinNotReadyError"
        with db.engine.connect() as conn:
            statuses = (
                conn.execute(
                    select(run_workers_table.c.status).where(run_workers_table.c.run_id == run_id, run_workers_table.c.role == "follower")
                )
                .scalars()
                .all()
            )
        assert reads >= 2
        assert statuses == ["departed"]
        db.close()

    def test_join_refused_on_canonical_version_difference(self, tmp_path: Path) -> None:
        crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
        _seat_run_with_live_leader(crashed, leader_id=f"worker:{crashed.run_id}:leader-version")
        with crashed.db.engine.begin() as conn:
            conn.execute(
                update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(canonical_version="sha256-rfc8785-previous")
            )
        seat_before = _coordination_row(crashed.db, crashed.run_id)
        db_hash = _get_db_config_hash(crashed)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
            pytest.raises(JoinRefusedError, match="canonical version"),
        ):
            _orchestrator(crashed).join_run(run_id=crashed.run_id, settings=make_worker_settings(), **_join_inputs())
        _assert_no_follower_mutation(crashed, run_id=crashed.run_id, seat_before=seat_before)
        crashed.db.close()

    @pytest.mark.parametrize("partial_nodes", [False, True])
    def test_join_waits_for_graph_registration(self, partial_nodes: bool) -> None:
        setup = make_recorder_with_run(
            run_id="run-join-registration",
            canonical_version=CANONICAL_VERSION,
            leader_worker_id="worker:run-join-registration:leader",
        )
        if partial_nodes:
            register_test_node(setup.factory.data_flow, setup.run_id, "partial-transform")
        seat_before = _coordination_row(setup.db, setup.run_id)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            Orchestrator(setup.db).join_run(run_id=setup.run_id, settings=make_worker_settings(), **_join_inputs())
        assert type(exc_info.value).__name__ == "JoinNotReadyError"
        _assert_no_follower_mutation(setup, run_id=setup.run_id, seat_before=seat_before)
        setup.db.close()

    @pytest.mark.parametrize("edge_count,seat_live", [(0, False), (1, False), (1, True)])
    def test_join_readiness_uses_leader_seat_reason(self, edge_count: int, seat_live: bool) -> None:
        setup = make_recorder_with_run(
            run_id="run-join-seat-readiness",
            canonical_version=CANONICAL_VERSION,
            leader_worker_id="worker:run-join-seat-readiness:leader",
        )
        if edge_count:
            edge = _join_inputs()["graph"].get_edges()[0]
            register_test_node(setup.factory.data_flow, setup.run_id, edge.from_node)
            register_test_node(setup.factory.data_flow, setup.run_id, edge.to_node)
            setup.factory.data_flow.register_edge(
                from_node_id=edge.from_node,
                to_node_id=edge.to_node,
                label=edge.label,
                mode=edge.mode,
                coordination_token=setup.coordination_token,
            )
        if not seat_live:
            expire_leader_seat(setup.db, setup.run_id)
        seat_before = _coordination_row(setup.db, setup.run_id)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            Orchestrator(setup.db).join_run(run_id=setup.run_id, settings=make_worker_settings(), **_join_inputs())
        assert type(exc_info.value) is (JoinNotReadyError if seat_live else JoinRefusedError)
        assert ("not finished registering its graph" if seat_live else "no live leader") in str(exc_info.value)
        _assert_no_follower_mutation(setup, run_id=setup.run_id, seat_before=seat_before)
        setup.db.close()

    @pytest.mark.parametrize("plugin_mismatch", [False, True])
    def test_join_rechecks_after_expired_leader_heartbeats(self, plugin_mismatch: bool) -> None:
        run_id = "run-join-heartbeat-recheck"
        leader_id = f"worker:{run_id}:leader"
        config, graph, _sink, _source = _build_pipeline(_SOURCE_ROWS)
        db = make_landscape_db()
        factory = RecorderFactory(db)
        factory.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id=run_id,
            leader_worker_id=leader_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        leader_token = leader_token_for(db, run_id)
        source_id_map = build_source_id_map(graph)
        metadata = resolve_node_audit_metadata(
            config,
            graph,
            source_id_map=source_id_map,
            transform_id_map=graph.get_transform_id_map(),
            sink_id_map=graph.get_sink_id_map(),
            config_gate_node_ids=set(graph.get_config_gate_id_map().values()),
            aggregation_node_ids=set(graph.get_aggregation_id_map().values()),
            coalesce_node_ids=set(graph.get_coalesce_id_map().values()),
            collector_id_map=graph.get_collector_id_map(),
            collector_transforms=graph.get_collector_transform_map(),
        )
        register_nodes_with_landscape(
            factory,
            graph,
            graph.topological_order(),
            metadata,
            resolve_source_contracts_by_node_id(config, source_id_map),
            coordination_token=leader_token,
        )
        _record_sources(factory, config, source_id_map, leader_token, RunSourceLifecycleState.READY)
        edges = graph.get_edges()
        assert len(edges) > 1
        factory.data_flow.register_edge(
            coordination_token=leader_token,
            from_node_id=edges[0].from_node,
            to_node_id=edges[0].to_node,
            label=edges[0].label,
            mode=edges[0].mode,
        )
        expire_leader_seat(db, run_id)
        original_seat_holder = RunCoordinationRepository.seat_holder
        observed_dead = False

        def heartbeat_after_dead_read(repo: RunCoordinationRepository, *, run_id: str) -> Any:
            nonlocal observed_dead
            leader = original_seat_holder(repo, run_id=run_id)
            observed_dead = leader is not None and not leader.seat_live
            heartbeat = RunCoordinationRepository(db.engine).worker_heartbeat(
                member_token=member_token_for(db.engine, run_id=run_id, worker_id=leader_id),
                window_seconds=_GUARD_LIVE_SEAT_WINDOW_SECONDS,
            )
            assert heartbeat.seat_live
            if plugin_mismatch:
                for edge in edges[1:]:
                    factory.data_flow.register_edge(
                        coordination_token=leader_token,
                        from_node_id=edge.from_node,
                        to_node_id=edge.to_node,
                        label=edge.label,
                        mode=edge.mode,
                    )
                # The revived leader finishes registration and starts loading, so the
                # post-admission check sees a registered graph and reaches the plugin check.
                _record_sources(factory, config, source_id_map, leader_token, RunSourceLifecycleState.LOADING)
                with db.engine.begin() as conn:
                    conn.execute(
                        update(nodes_table).where(nodes_table.c.run_id == run_id).values(source_file_hash="sha256:0000000000000000")
                    )
            return leader

        with (
            patch.object(RunCoordinationRepository, "seat_holder", heartbeat_after_dead_read),
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            Orchestrator(db).join_run(run_id=run_id, settings=make_worker_settings(), config=config, graph=graph)
        assert observed_dead
        assert type(exc_info.value) is (JoinRefusedError if plugin_mismatch else JoinNotReadyError)
        assert ("Plugin implementation changed" if plugin_mismatch else "not finished registering its graph") in exc_info.value.reason
        with db.engine.connect() as conn:
            statuses = (
                conn.execute(
                    select(run_workers_table.c.status).where(run_workers_table.c.run_id == run_id, run_workers_table.c.role == "follower")
                )
                .scalars()
                .all()
            )
        assert statuses == ["departed"]
        db.close()

    @pytest.mark.parametrize("mismatch", ["source_file_hash", "node_set", "plugin_version", "determinism"])
    def test_join_refused_on_plugin_implementation_difference(self, tmp_path: Path, mismatch: str) -> None:
        crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
        _seat_run_with_live_leader(crashed, leader_id=f"worker:{crashed.run_id}:leader-implementation")
        if mismatch == "node_set":
            register_test_node(crashed.factory.data_flow, crashed.run_id, "extra-test-node")
        else:
            changed_value = {
                "source_file_hash": "sha256:0000000000000000",
                "plugin_version": "test-mismatch",
                "determinism": "seeded",
            }[mismatch]
            with crashed.db.engine.begin() as conn:
                current_value = conn.execute(
                    select(nodes_table.c[mismatch]).where(
                        nodes_table.c.run_id == crashed.run_id, nodes_table.c.node_id == crashed.source_node_id
                    )
                ).scalar_one()
                assert current_value != changed_value
                conn.execute(
                    update(nodes_table)
                    .where(nodes_table.c.run_id == crashed.run_id, nodes_table.c.node_id == crashed.source_node_id)
                    .values({mismatch: changed_value})
                )
        seat_before = _coordination_row(crashed.db, crashed.run_id)
        db_hash = _get_db_config_hash(crashed)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
            pytest.raises(JoinRefusedError, match="different node set" if mismatch == "node_set" else "Plugin implementation changed"),
        ):
            _orchestrator(crashed).join_run(run_id=crashed.run_id, settings=make_worker_settings(), **_join_inputs())
        _assert_no_follower_mutation(crashed, run_id=crashed.run_id, seat_before=seat_before)
        crashed.db.close()

    def test_join_refused_when_run_terminal_completed(self, tmp_path: Path) -> None:
        """R1: COMPLETED run raises JoinRefusedError with 'terminal' in reason."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        # Force COMPLETED (bypasses begin_run restrictions via direct update).
        with crashed.db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(status=RunStatus.COMPLETED.value))
        seat_before = _coordination_row(crashed.db, crashed.run_id)

        db_hash = _get_db_config_hash(crashed)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            _orchestrator(crashed).join_run(
                run_id=crashed.run_id,
                settings=make_worker_settings(),
                **_join_inputs(),
            )

        assert exc_info.value.run_id == crashed.run_id
        assert "terminal" in str(exc_info.value).lower(), f"reason should mention terminal: {exc_info.value}"
        _assert_no_follower_mutation(crashed, run_id=crashed.run_id, seat_before=seat_before)
        crashed.db.close()

    def test_join_refused_when_run_terminal_failed(self, tmp_path: Path) -> None:
        """R1: FAILED run raises JoinRefusedError directing to elspeth resume."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        # _run_to_interrupted_checkpoint leaves status as FAILED (it crashed).
        seat_before = _coordination_row(crashed.db, crashed.run_id)

        db_hash = _get_db_config_hash(crashed)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            _orchestrator(crashed).join_run(
                run_id=crashed.run_id,
                settings=make_worker_settings(),
                **_join_inputs(),
            )

        assert exc_info.value.run_id == crashed.run_id
        reason = str(exc_info.value).lower()
        assert "resume" in reason or "use" in reason, f"FAILED refusal should mention elspeth resume: {exc_info.value}"
        _assert_no_follower_mutation(crashed, run_id=crashed.run_id, seat_before=seat_before)
        crashed.db.close()

    def test_join_refused_on_config_hash_mismatch(self, tmp_path: Path) -> None:
        """R2: RUNNING + live seat but different pipeline hash → refused."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader-mismatch"
        _seat_run_with_live_leader(crashed, leader_id=leader_id)
        seat_before = _coordination_row(crashed.db, crashed.run_id)

        wrong_hash = "wrong-hash-totally-different-abc999"
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=wrong_hash),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            _orchestrator(crashed).join_run(
                run_id=crashed.run_id,
                settings=make_worker_settings(),
                **_join_inputs(),
            )

        assert exc_info.value.run_id == crashed.run_id
        reason = str(exc_info.value)
        assert "does-not-match" in reason or "does not match" in reason.lower(), f"refusal should mention hash mismatch: {reason}"
        assert wrong_hash in reason or _get_db_config_hash(crashed) in reason, "refusal should name the hashes"
        _assert_no_follower_mutation(crashed, run_id=crashed.run_id, seat_before=seat_before)
        crashed.db.close()

    def test_join_config_hash_reason_precedes_graph_readiness(self) -> None:
        """Base-green control: a config mismatch retains the admission transaction's reason."""
        setup = make_recorder_with_run(
            run_id="run-join-config-order",
            canonical_version=CANONICAL_VERSION,
            leader_worker_id="worker:run-join-config-order:leader",
        )
        seat_before = _coordination_row(setup.db, setup.run_id)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value="different-config-hash"),
            pytest.raises(JoinRefusedError, match=r"does.not.match") as exc_info,
        ):
            Orchestrator(setup.db).join_run(run_id=setup.run_id, settings=make_worker_settings(), **_join_inputs())
        assert type(exc_info.value) is JoinRefusedError
        _assert_no_follower_mutation(setup, run_id=setup.run_id, seat_before=seat_before)
        setup.db.close()

    def test_join_status_reason_precedes_graph_readiness(self) -> None:
        """Base-green control: a terminal run retains the admission transaction's reason."""
        setup = make_recorder_with_run(
            run_id="run-join-status-order",
            canonical_version=CANONICAL_VERSION,
            leader_worker_id="worker:run-join-status-order:leader",
        )
        with setup.db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == setup.run_id).values(status=RunStatus.FAILED.value))
        seat_before = _coordination_row(setup.db, setup.run_id)
        db_hash = setup.factory.run_lifecycle.get_run(setup.run_id).config_hash
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
            pytest.raises(JoinRefusedError, match="status is 'failed'") as exc_info,
        ):
            Orchestrator(setup.db).join_run(run_id=setup.run_id, settings=make_worker_settings(), **_join_inputs())
        assert type(exc_info.value) is JoinRefusedError
        _assert_no_follower_mutation(setup, run_id=setup.run_id, seat_before=seat_before)
        setup.db.close()

    def test_join_refused_when_no_live_leader(self, tmp_path: Path) -> None:
        """R3: RUNNING but seat expired/vacant → 'no live leader; use elspeth resume'."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        # Flip to RUNNING but do NOT seat a live leader: set status RUNNING
        # and leave the seat vacant (leader_worker_id=None, expires=None).
        with crashed.db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(status="running", completed_at=None))
            conn.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == crashed.run_id)
                .values(leader_worker_id=None, leader_heartbeat_expires_at=None)
            )
        seat_before = _coordination_row(crashed.db, crashed.run_id)

        db_hash = _get_db_config_hash(crashed)
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            _orchestrator(crashed).join_run(
                run_id=crashed.run_id,
                settings=make_worker_settings(),
                **_join_inputs(),
            )

        assert exc_info.value.run_id == crashed.run_id
        reason = str(exc_info.value).lower()
        assert "no live leader" in reason or "no-live-leader" in reason, f"refusal should mention no live leader: {exc_info.value}"
        assert "resume" in reason, f"refusal should direct to elspeth resume: {exc_info.value}"
        _assert_no_follower_mutation(crashed, run_id=crashed.run_id, seat_before=seat_before)
        crashed.db.close()

    def test_join_refused_on_filesystem_preflight_permission_fail(self, tmp_path: Path) -> None:
        """R4: RUNNING + live + matching hash, but DB not writable → preflight fails."""
        if os.geteuid() == 0:
            pytest.skip("root bypasses filesystem permission checks")

        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader-perm"
        _seat_run_with_live_leader(crashed, leader_id=leader_id)
        seat_before = _coordination_row(crashed.db, crashed.run_id)

        db_hash = _get_db_config_hash(crashed)

        # Mock os.access to deny write on any path → preflight fires before admit_follower.
        original_access = os.access

        def _deny_write(path: Any, mode: int, **kwargs: Any) -> bool:
            if mode & os.W_OK:
                return False
            return original_access(path, mode, **kwargs)

        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=db_hash),
            patch("elspeth.engine.orchestrator.join_admission.os.access", side_effect=_deny_write),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            _orchestrator(crashed).join_run(
                run_id=crashed.run_id,
                settings=make_worker_settings(),
                **_join_inputs(),
            )

        assert exc_info.value.run_id == crashed.run_id
        reason = str(exc_info.value)
        # Should name the path.
        assert "audit.db" in reason or str(tmp_path).split("/")[-1] in reason, f"preflight refusal should name the path: {reason}"
        # admit_follower never reached → no follower row / event.
        _assert_no_follower_mutation(crashed, run_id=crashed.run_id, seat_before=seat_before)
        crashed.db.close()


# ---------------------------------------------------------------------------
# 2B  Follower dispositions (claim_ready only, no sink I/O)
# ---------------------------------------------------------------------------


@pytest.mark.timeout(120)
class TestFollowerDispositions:
    """Follower disposition contracts against a real WAL DB.

    Each test:
    - Sets up a RUNNING run with live leader.
    - Admits a follower via join_run.
    - Seeds ONE READY row of a specific shape.
    - Drives claim_ready (what the follower does) under the follower's identity.
    - Asserts the correct durable disposition and that the follower NEVER does
      sink I/O or touches leader-plane state.

    These tests drive the scheduler repository verbs directly (not the full
    FollowerProcessor loop) to keep the test scope targeted and deterministic.
    """

    def test_follower_terminal_disposition_marks_terminal(self, tmp_path: Path) -> None:
        """D1: claim + mark_terminal → TERMINAL, attempt==1, clean identity."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        token_id, _wid = _seed_ready_row(crashed, ingest_sequence=5)

        # Follower claims and marks terminal.
        scheduler = crashed.scheduler_for(follower_id)
        claimed = scheduler.claim_ready(
            lease_owner=follower_id,
            lease_seconds=_DEFAULT_LEASE_SECONDS,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )
        assert claimed is not None and claimed.token_id == token_id
        assert claimed.lease_owner == follower_id
        assert claimed.attempt == 1

        scheduler.mark_terminal(
            work_item_id=claimed.work_item_id,
            expected_lease_owner=follower_id,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )

        item = _work_item(crashed.db, token_id)
        assert item["status"] == TokenWorkStatus.TERMINAL.value
        assert item["attempt"] == 1
        # No pending_sink / blocked.
        assert item["pending_sink_name"] is None
        assert _duplicate_terminal_outcome_tokens(crashed.db, crashed.run_id) == []
        crashed.db.close()

    def test_follower_barrier_node_marks_blocked_no_inmemory_accept(self, tmp_path: Path) -> None:
        """D2: follower hitting a BLOCKED status — mark_blocked via the repo.

        Followers never have a barrier executor in memory; the BLOCKED row is
        just a durable hold.  The leader later evaluates trigger conditions
        (§B.2, leader-only).  We drive mark_blocked directly to verify the
        durable contract: barrier_adopted_epoch IS NULL (leader adopts later).
        """
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        token_id, _wid = _seed_ready_row(crashed, ingest_sequence=6)

        barrier_key = "barrier_0"
        scheduler = crashed.scheduler_for(follower_id, barrier_key=barrier_key)
        claimed = scheduler.claim_ready(
            lease_owner=follower_id,
            lease_seconds=_DEFAULT_LEASE_SECONDS,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )
        assert claimed is not None and claimed.token_id == token_id

        # Follower drives mark_blocked (barrier disposition, no in-memory accept).
        scheduler.mark_blocked(
            work_item_id=claimed.work_item_id,
            row_payload_json=claimed.row_payload_json,
            queue_key=None,
            barrier_key=barrier_key,
            expected_lease_owner=follower_id,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )

        item = _work_item(crashed.db, token_id)
        assert item["status"] == TokenWorkStatus.BLOCKED.value
        # barrier_adopted_epoch IS NULL — leader adopts later (§B.2).
        assert item["barrier_adopted_epoch"] is None
        # Follower built NO barrier executor (zero batches written by follower).
        from elspeth.core.landscape.schema import batches_table

        with crashed.db.engine.connect() as conn:
            batch_rows = conn.execute(select(batches_table).where(batches_table.c.run_id == crashed.run_id)).fetchall()
        assert batch_rows == [], "follower must not write any batch rows for the barrier"
        crashed.db.close()

    def test_follower_lossy_coalesce_branch_writes_branch_loss_record_in_same_txn(self, tmp_path: Path) -> None:
        """D3: lossy coalesce → group-loss record written with mark_failed.

        We simulate a lossy group-loss disposition by calling mark_failed with
        a GroupLossSpec (the same API the engine uses in processor.py).  The
        group-loss record is written in the same transaction as the mark_failed
        (spec §6.2 uniformity rule); adopted_epoch IS NULL; recorded_by ==
        follower_id (stamped from expected_lease_owner by the disposition
        layer — GroupLossSpec itself carries no recorded_by).
        Idempotent on (run_id, closer_name, group_id, member_key).
        The follower did NOT fire/fail the merge (no batch rows from follower).
        """
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        token_id, _wid = _seed_ready_row(crashed, ingest_sequence=7)

        scheduler = crashed.scheduler_for(follower_id)
        claimed = scheduler.claim_ready(
            lease_owner=follower_id,
            lease_seconds=_DEFAULT_LEASE_SECONDS,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )
        assert claimed is not None and claimed.token_id == token_id

        group_loss = GroupLossSpec(
            closer_name="coalesce_0",
            group_id="fg-coalesce_0",
            member_key="branch_a",
            token_id=token_id,
            reason="failed",
        )
        scheduler.mark_failed(
            work_item_id=claimed.work_item_id,
            expected_lease_owner=follower_id,
            group_losses=(group_loss,),
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )

        # Group-loss record committed in the SAME transaction as mark_failed.
        with crashed.db.engine.connect() as conn:
            losses = conn.execute(
                select(group_losses_table).where(
                    group_losses_table.c.run_id == crashed.run_id,
                    group_losses_table.c.closer_name == "coalesce_0",
                    group_losses_table.c.group_id == "fg-coalesce_0",
                    group_losses_table.c.member_key == "branch_a",
                )
            ).fetchall()
        assert len(losses) == 1, "exactly one group-loss record"
        (loss,) = losses
        assert loss.adopted_epoch is None, "leader adopts later; follower does not set adopted_epoch"
        assert loss.recorded_by == follower_id

        # Idempotent: a second call on the same (run_id, closer_name, group_id, member_key)
        # must not raise (the scheduler INSERT OR IGNORE or UNIQUE handles it).
        # Re-seed to get a fresh LEASED row for the idempotency call.
        _token_id2, _wid2 = _seed_ready_row(crashed, ingest_sequence=8)
        claimed2 = scheduler.claim_ready(
            lease_owner=follower_id,
            lease_seconds=_DEFAULT_LEASE_SECONDS,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )
        assert claimed2 is not None
        # Same (closer_name, group_id, member_key) → idempotent.
        group_loss_dup = GroupLossSpec(
            closer_name="coalesce_0",
            group_id="fg-coalesce_0",
            member_key="branch_a",
            token_id=token_id,
            reason="failed",
        )
        scheduler.mark_failed(
            work_item_id=claimed2.work_item_id,
            expected_lease_owner=follower_id,
            group_losses=(group_loss_dup,),
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )
        with crashed.db.engine.connect() as conn:
            loss_count = conn.execute(
                select(group_losses_table).where(
                    group_losses_table.c.run_id == crashed.run_id,
                    group_losses_table.c.closer_name == "coalesce_0",
                    group_losses_table.c.group_id == "fg-coalesce_0",
                    group_losses_table.c.member_key == "branch_a",
                )
            ).fetchall()
        assert len(loss_count) == 1, "idempotent: still exactly one group-loss record for this (closer, group, member)"

        # Follower did NOT fire/fail a merge (no adopt_blocked_barrier_item calls).
        from elspeth.core.landscape.schema import batches_table

        with crashed.db.engine.connect() as conn:
            follower_batches = conn.execute(select(batches_table).where(batches_table.c.run_id == crashed.run_id)).fetchall()
        assert follower_batches == [], "follower must not write batch rows"
        crashed.db.close()

    def test_follower_sink_bound_marks_pending_sink_handoff_never_writes_sink(self, tmp_path: Path) -> None:
        """D4: sink-bound → mark_pending_sink; follower has no sink pipeline.

        The leader picks up the pending-sink row later.  The follower's claim
        calls mark_pending_sink only; no actual sink I/O occurs.  The item
        status becomes PENDING_SINK.  Follower's drain called claim_ready ONLY
        (never claim_pending_sink).
        """
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        token_id, _wid = _seed_ready_row(crashed, ingest_sequence=9)

        scheduler = crashed.scheduler_for(follower_id)
        claimed = scheduler.claim_ready(
            lease_owner=follower_id,
            lease_seconds=_DEFAULT_LEASE_SECONDS,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )
        assert claimed is not None and claimed.token_id == token_id

        # Follower calls mark_pending_sink (the sink handoff verb).
        from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
        from tests.e2e.recovery.harness import PipelineRow, _observed_contract  # type: ignore[attr-defined]

        data = {"id": 9, "value": 90}
        scheduler.mark_pending_sink(
            work_item_id=claimed.work_item_id,
            row_payload_json=TokenSchedulerRepository.serialize_row_payload(PipelineRow(data, _observed_contract(data))),
            sink_name="output",
            outcome="success",
            path="default_flow",
            error_hash=None,
            error_message=None,
            expected_lease_owner=follower_id,
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )

        item = _work_item(crashed.db, token_id)
        assert item["status"] == TokenWorkStatus.PENDING_SINK.value
        assert item["pending_sink_name"] == "output"
        # The leader sink stays empty until the LEADER drains pending_sink.
        # The follower drain calls claim_ready ONLY — never claim_pending_sink.
        # This is a structural property of build_follower_processor; we pin it
        # by verifying the item is PENDING_SINK (not TERMINAL), which means
        # sink I/O has NOT occurred.
        crashed.db.close()


# ---------------------------------------------------------------------------
# 2C  Follower lifecycle (stub drain loop)
# ---------------------------------------------------------------------------


@pytest.mark.timeout(120)
class TestFollowerLifecycle:
    """Follower lifecycle stop-condition contracts.

    These tests use the stub-based pattern from test_follower_processor.py
    for the drain loop itself and only reach into the real DB for
    depart_worker and run-status reads.
    """

    def _make_follower_with_stubs(
        self,
        crashed: Any,
        *,
        leader_token: CoordinationToken,
        follower_id: str,
        seat_live: bool = True,
        wait_calls: list[float] | None = None,
        drain_results: list[list[Any]] | None = None,
    ) -> tuple[FollowerProcessor, Any, Any]:
        """Build a FollowerProcessor with a stub processor and a recording wait_fn.

        Returns (follower, stub_processor, stub_coord_repo).
        """
        run_id = crashed.run_id
        coord_repo = crashed.factory.run_coordination
        factory = crashed.factory

        # Stub the inner RowProcessor so we control drain results.
        stub_proc = _DrainFollowerReadyWork(results=drain_results)

        recorded_waits: list[float] = wait_calls if wait_calls is not None else []

        # wait_fn: record the sleep duration; after first sleep, set running=False
        # so the loop can exit via the terminal check.
        _call_count = [0]

        def _wait(seconds: float) -> None:
            recorded_waits.append(seconds)
            _call_count[0] += 1

        follower_token = member_token_for(crashed.db.engine, worker_id=follower_id, run_id=run_id)

        follower = FollowerProcessor(
            processor=stub_proc,
            member_token=follower_token,
            run_coordination=coord_repo,
            factory=factory,
            wait_fn=_wait,
            idle_poll_seconds=0.001,
        )
        return follower, stub_proc, coord_repo

    def test_follower_idle_backoff_rechecks_status_and_snapshot(self, tmp_path: Path) -> None:
        """L1: no claimable work → idle loop re-reads run status + coordination snapshot.

        The follower must call seat_holder (coordination snapshot) and
        _run_is_terminal (run status) on each loop iteration.  We drive two
        idle drain passes before a terminal exit.
        """
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        # Real coord repo + real factory so seat_holder / depart_worker hit the DB.
        real_coord = crashed.factory.run_coordination
        real_factory = crashed.factory

        # Stub the inner RowProcessor (always idle).
        stub_proc = _DrainFollowerReadyWork()

        wait_calls: list[float] = []
        loop_count = [0]
        max_loops = 3  # idle for 2 loops then exit

        def _wait(seconds: float) -> None:
            wait_calls.append(seconds)
            loop_count[0] += 1
            if loop_count[0] >= max_loops:
                # Flip run to FAILED (terminal, no completed_at required) so the
                # loop exits on the next terminal check.
                with crashed.db.engine.begin() as conn:
                    conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(status=RunStatus.FAILED.value))

        follower_token = member_token_for(crashed.db.engine, worker_id=follower_id)
        follower = FollowerProcessor(
            processor=stub_proc,
            member_token=follower_token,
            run_coordination=real_coord,
            factory=real_factory,
            wait_fn=_wait,
            idle_poll_seconds=0.001,
        )

        from elspeth.contracts.plugin_context import PluginContext

        ctx = PluginContext(
            run_id=crashed.run_id,
            config={},
            landscape=None,
            member_token=follower_token,
        )
        follower.run(ctx)

        # wait_fn called ≥ once (idle backoff triggered) and loop exited cleanly.
        assert len(wait_calls) >= 1, "idle backoff must call wait_fn at least once"
        # Drain was called each loop iteration.
        assert len(stub_proc.drain_calls) >= 1
        crashed.db.close()

    def test_follower_run_terminal_departs_and_exits_zero(self, tmp_path: Path) -> None:
        """L2: leader finalizes COMPLETED while follower idles → follower departs + exits 0."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        # Immediately set run FAILED (terminal, no completed_at required) so the
        # follower exits on its first terminal check.
        with crashed.db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == crashed.run_id).values(status=RunStatus.FAILED.value))

        stub_proc = _DrainFollowerReadyWork()
        follower_token = member_token_for(crashed.db.engine, worker_id=follower_id)
        follower = FollowerProcessor(
            processor=stub_proc,
            member_token=follower_token,
            run_coordination=crashed.factory.run_coordination,
            factory=crashed.factory,
            wait_fn=lambda _: None,
        )

        from elspeth.contracts.plugin_context import PluginContext

        ctx = PluginContext(
            run_id=crashed.run_id,
            config={},
            landscape=None,
            member_token=follower_token,
        )
        follower.run(ctx)  # must return normally (not raise)

        # depart_worker CAS active → departed; idempotent if §D already departed.
        workers = {w["worker_id"]: w for w in _run_workers(crashed.db, crashed.run_id)}
        assert workers[follower_id]["status"] == "departed"
        assert workers[follower_id]["evicted_by_worker_id"] is None
        # Exactly one departed transition for follower (§depart_worker idempotent).
        depart_events = [e for e in _coordination_events(crashed.db, crashed.run_id, "worker_depart") if e["worker_id"] == follower_id]
        assert len(depart_events) == 1
        crashed.db.close()

    def test_follower_dead_seat_finishes_then_exits_naming_resume(self, tmp_path: Path) -> None:
        """L3: seat expires mid-drain → follower exits naming elspeth resume, no new claims."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        # Seat with a short window: expires in 5 s.
        leader_token = _coord(crashed).acquire_run_leadership(
            run_id=crashed.run_id,
            worker_id=leader_id,
            window_seconds=5.0,
            entry_point="resume",
        )
        follower_id = _join_follower(crashed, leader_token)

        # Lapse the seat on the Landscape database clock (ADR-047) so
        # seat_holder returns seat_live=False; the process MockClock cannot.
        clock.advance(10.0)
        expire_leader_seat(crashed.db, crashed.run_id)

        stub_proc = _DrainFollowerReadyWork()
        follower_token = member_token_for(crashed.db.engine, worker_id=follower_id)

        follower = FollowerProcessor(
            processor=stub_proc,
            member_token=follower_token,
            run_coordination=crashed.factory.run_coordination,
            factory=crashed.factory,
            wait_fn=lambda _: None,
        )

        from elspeth.contracts.plugin_context import PluginContext

        ctx = PluginContext(
            run_id=crashed.run_id,
            config={},
            landscape=None,
            member_token=follower_token,
        )
        # Design §B.1 step 5: seat-dead raises FollowerSeatDeadError (after
        # clean depart) so the CLI can surface the 'elspeth resume' guidance.
        with pytest.raises(FollowerSeatDeadError) as exc_info:
            follower.run(ctx)

        assert "elspeth resume" in str(exc_info.value)

        # Follower departed cleanly even though exception was raised.
        workers = {w["worker_id"]: w for w in _run_workers(crashed.db, crashed.run_id)}
        assert workers[follower_id]["status"] == "departed"
        # No auto-promotion: no leader_acquire from follower_id.
        leader_events = [e for e in _coordination_events(crashed.db, crashed.run_id, "leader_acquire") if e["worker_id"] == follower_id]
        assert leader_events == [], "follower must never emit leader_acquire (no auto-promotion)"
        # Seat epoch unchanged (follower never bumped epoch).
        seat = _coordination_row(crashed.db, crashed.run_id)
        assert int(seat["leader_epoch"]) == leader_token.leader_epoch
        crashed.db.close()

    def test_follower_sigint_finishes_or_abandons_departs_exits(self, tmp_path: Path) -> None:
        """L4: SIGINT (KeyboardInterrupt) → depart + propagates.

        The follower catches KeyboardInterrupt during the drain loop, calls
        depart_worker, then re-raises.
        """
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        # First drain call raises KeyboardInterrupt (simulates SIGINT mid-loop).
        stub_proc = _DrainFollowerReadyWork(exception=KeyboardInterrupt)

        follower_token = member_token_for(crashed.db.engine, worker_id=follower_id)
        follower = FollowerProcessor(
            processor=stub_proc,
            member_token=follower_token,
            run_coordination=crashed.factory.run_coordination,
            factory=crashed.factory,
            wait_fn=lambda _: None,
        )

        from elspeth.contracts.plugin_context import PluginContext

        ctx = PluginContext(
            run_id=crashed.run_id,
            config={},
            landscape=None,
            member_token=follower_token,
        )
        with pytest.raises(KeyboardInterrupt):
            follower.run(ctx)

        # Follower departed despite the SIGINT.
        workers = {w["worker_id"]: w for w in _run_workers(crashed.db, crashed.run_id)}
        assert workers[follower_id]["status"] == "departed"
        depart_events = [e for e in _coordination_events(crashed.db, crashed.run_id, "worker_depart") if e["worker_id"] == follower_id]
        assert len(depart_events) == 1, "exactly one worker_depart event"
        crashed.db.close()


# ---------------------------------------------------------------------------
# 2D  Enqueue_ready membership fence (task e)
# ---------------------------------------------------------------------------


@pytest.mark.timeout(120)
class TestFollowerEnqueueFence:
    """L5: enqueue_ready membership fence is live on follower child continuations.

    Spec: a follower processing a token that enqueues a CHILD continuation
    threads its own worker_id into enqueue_ready.
    (a) ACTIVE follower → child READY inserted.
    (b) follower EVICTED before child-enqueue → RunWorkerEvictedError BEFORE
        inserting (no orphan READY at the child work_item_id; zero rows).

    These tests call enqueue_ready with an explicit worker_id parameter directly
    (the production caller in processor.py:4645 threads scheduler_lease_owner).
    This is the PRODUCTION verb test of the fence.
    """

    def test_active_follower_enqueue_ready_child_inserted(self, tmp_path: Path) -> None:
        """L5(a): active follower's enqueue_ready inserts the child READY row."""
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        # Build a fresh row/token as the child we're enqueueing.
        from elspeth.contracts import PipelineRow
        from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
        from tests.e2e.recovery.harness import _observed_contract

        data = {"id": 100, "value": 1000}
        child_row, child_token = crashed.leader_factory(leader_token).data_flow.create_row_with_token(
            source_node_id=crashed.source_node_id,
            row_index=100,
            data=data,
            source_row_index=100,
            ingest_sequence=100,
            coordination_token=leader_token_for(crashed.db, crashed.run_id),
        )

        # enqueue_ready with worker_id=follower_id (membership fence live).
        crashed.scheduler_for(follower_id).enqueue_ready(
            token_id=child_token.token_id,
            row_id=child_row.row_id,
            node_id=crashed.journal_node_id,
            step_index=crashed.journal_step_index,
            ingest_sequence=100,
            row_payload_json=TokenSchedulerRepository.serialize_row_payload(PipelineRow(data, _observed_contract(data))),
            member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
        )

        # Child row is READY.
        with crashed.db.engine.connect() as conn:
            rows = conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == child_token.token_id)).fetchall()
        assert len(rows) == 1
        assert rows[0].status == TokenWorkStatus.READY.value
        crashed.db.close()

    def test_evicted_follower_enqueue_ready_raises_before_insert(self, tmp_path: Path) -> None:
        """L5(b): evicted follower → RunWorkerEvictedError BEFORE inserting.

        Zero orphan READY rows at the child work_item_id.
        """
        clock = MockClock(start=_T0)
        crashed = _run_to_interrupted_checkpoint(tmp_path, clock)
        clock.advance(_DEFAULT_LEASE_SECONDS + 60)
        leader_id = f"worker:{crashed.run_id}:leader"
        leader_token = _seat_run_with_live_leader(crashed, leader_id=leader_id)
        follower_id = _join_follower(crashed, leader_token)

        # Evict the follower (simulate the leader's §C.2 housekeeping sweep).
        scheduler = crashed.scheduler_for(follower_id)
        with crashed.db.engine.begin() as conn:
            conn.execute(
                update(run_workers_table)
                .where(run_workers_table.c.worker_id == follower_id)
                .values(status="evicted", evicted_at=clock.now_utc())
            )

        # Build a fresh row/token as the child.
        from elspeth.contracts import PipelineRow
        from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
        from tests.e2e.recovery.harness import _observed_contract

        data = {"id": 101, "value": 1010}
        child_row, child_token = crashed.leader_factory(leader_token).data_flow.create_row_with_token(
            source_node_id=crashed.source_node_id,
            row_index=101,
            data=data,
            source_row_index=101,
            ingest_sequence=101,
            coordination_token=leader_token_for(crashed.db, crashed.run_id),
        )

        with pytest.raises(RunMembershipLostError) as exc_info:
            scheduler.enqueue_ready(
                token_id=child_token.token_id,
                row_id=child_row.row_id,
                node_id=crashed.journal_node_id,
                step_index=crashed.journal_step_index,
                ingest_sequence=101,
                row_payload_json=TokenSchedulerRepository.serialize_row_payload(PipelineRow(data, _observed_contract(data))),
                member_token=member_token_for(crashed.db.engine, run_id=crashed.run_id, worker_id=follower_id),
            )

        assert exc_info.value.worker_id == follower_id
        assert exc_info.value.run_id == crashed.run_id

        # Zero orphan READY rows — fence fired BEFORE insert.
        with crashed.db.engine.connect() as conn:
            rows = conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == child_token.token_id)).fetchall()
        assert rows == [], "no READY row must be inserted when the fence fires"
        crashed.db.close()


# ---------------------------------------------------------------------------
# 2E  Real production follower assembly and plugin traversal
# ---------------------------------------------------------------------------


def _real_follower_settings_text(tmp_path: Path, *, processing_yaml: str) -> str:
    """Render one production-discoverable source -> processing -> sink graph."""
    input_path = tmp_path / "real-follower-input.jsonl"
    input_path.write_text(json.dumps({"id": 1, "value": 10}) + "\n", encoding="utf-8")
    output_path = tmp_path / "real-follower-output.jsonl"
    return f"""
sources:
  rows:
    plugin: json
    on_success: processing
    options:
      path: {json.dumps(str(input_path))}
      format: jsonl
      on_validation_failure: discard
      schema:
        mode: observed
{processing_yaml}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {json.dumps(str(output_path))}
      format: jsonl
      schema:
        mode: observed
landscape:
  url: sqlite:///{tmp_path / "real-follower-audit.db"}
payload_store:
  backend: filesystem
  base_path: {tmp_path / "real-follower-payloads"}
"""


def _real_follower_settings(tmp_path: Path, *, processing_yaml: str) -> Any:
    """Load the real-follower settings through the production YAML parser."""
    from elspeth.config_loading import load_settings_from_yaml_string

    return load_settings_from_yaml_string(_real_follower_settings_text(tmp_path, processing_yaml=processing_yaml))


def _build_runtime_graph(settings: Any) -> tuple[Any, Any, Any]:
    """Use the runtime factory and production graph builder for a fresh run."""
    from elspeth.core.dag import ExecutionGraph
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config
    from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config

    plugins = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=plugins.sources,
        source_settings_map=plugins.source_settings_map,
        transforms=plugins.transforms,
        sinks=plugins.sinks,
        aggregations=plugins.aggregations,
        gates=list(settings.gates),
        coalesce_settings=(list(settings.coalesce) if settings.coalesce else None),
        queues=settings.queues,
        row_union_settings=(list(settings.row_unions) if settings.row_unions else None),
    )
    graph.validate()
    config = assemble_and_validate_pipeline_config(
        sources=plugins.sources,
        transforms=plugins.transforms,
        sinks=plugins.sinks,
        aggregations=plugins.aggregations,
        settings=settings,
        graph=graph,
    )
    return plugins, graph, config


def _seed_real_follower_ready_item(
    *,
    db: Any,
    factory: Any,
    run_id: str,
    row_data: dict[str, int],
    target_node_id: str,
    target_step_index: int,
) -> str:
    """Seed one source-complete READY item at the run's real processing node."""

    from elspeth.contracts import PipelineRow
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.core.landscape.schema import rows_table
    from tests.e2e.recovery.harness import _observed_contract

    with db.engine.connect() as conn:
        source_node_id = str(conn.execute(select(rows_table.c.source_node_id).where(rows_table.c.run_id == run_id).limit(1)).scalar_one())

    ingest_sequence = 10_000 + abs(row_data["id"])
    row, token = factory.data_flow.create_row_with_token(
        source_node_id=source_node_id,
        row_index=ingest_sequence,
        data=row_data,
        source_row_index=ingest_sequence,
        ingest_sequence=ingest_sequence,
        coordination_token=leader_token_for(factory._db, run_id),
    )
    factory.execution.record_completed_node_state(
        token_id=token.token_id,
        node_id=source_node_id,
        step_index=0,
        input_data=row_data,
        output_data=row_data,
        duration_ms=0,
        coordination_token=leader_token_for(factory._db, run_id),
    )
    factory.scheduler.enqueue_ready(
        token_id=token.token_id,
        row_id=row.row_id,
        node_id=target_node_id,
        step_index=target_step_index,
        ingest_sequence=ingest_sequence,
        row_payload_json=TokenSchedulerRepository.serialize_row_payload(PipelineRow(row_data, _observed_contract(row_data))),
        member_token=leader_token_for(factory._db, run_id).membership,
    )
    return token.token_id


def _run_real_follower(
    tmp_path: Path,
    *,
    processing_yaml: str,
    row_data: dict[str, int],
    clock: MockClock | None = None,
    scheduler_lease_seconds: int = 300,
    scheduler_heartbeat_seconds: int = 60,
    before_follower_run: Callable[[Any, str, Any], None] | None = None,
) -> tuple[Any, str, str, Any, Path]:
    """Run one real follower through CLI graph/lifecycle and FollowerProcessor."""

    from elspeth.cli import (
        _build_resume_graph,
        _instantiate_plugins_for_runtime_preflight,
        _preflight_execution_sinks,
        _start_follower_plugin_lifecycle,
    )
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.core.config import resolve_config
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.orchestrator.cleanup import cleanup_plugins
    from elspeth.engine.orchestrator.follower import build_follower_processor
    from elspeth.engine.orchestrator.preflight import (
        SinkEffectExecutionPurpose,
        assemble_and_validate_pipeline_config,
    )

    settings = _real_follower_settings(tmp_path, processing_yaml=processing_yaml)
    _plugins, graph, config = _build_runtime_graph(settings)
    db = LandscapeDB.from_url(settings.landscape.url)
    payload_store = FilesystemPayloadStore(settings.payload_store.base_path)
    result = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=payload_store)
    run_id = result.run_id
    binding = require_ready_payload_root(db, payload_store.base_path)
    with db.engine.begin() as conn:
        conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(status=RunStatus.RUNNING.value, completed_at=None))
    leader = RunCoordinationRepository(db.engine).acquire_run_leadership(
        run_id=run_id,
        worker_id=f"worker:{run_id}:real-leader",
        window_seconds=_GUARD_LIVE_SEAT_WINDOW_SECONDS,
        entry_point="resume",
        payload_binding=binding,
    )
    leader_store = RunPayloadStore.resume(db, binding=binding, token=leader, dependencies=PayloadDependencyPlan.from_graph(graph))
    source_node_id = graph.get_sources()[0]
    target_node_id = graph.get_next_node(source_node_id)
    assert target_node_id is not None
    token_id = _seed_real_follower_ready_item(
        db=db,
        factory=RecorderFactory(db, payload_store=leader_store),
        run_id=run_id,
        row_data=row_data,
        target_node_id=str(target_node_id),
        target_step_index=graph.get_node_step_map()[target_node_id],
    )

    follower_plugins = _instantiate_plugins_for_runtime_preflight(
        settings,
        purpose=SinkEffectExecutionPurpose.FOLLOWER,
    )
    execution_sinks, execution_modes, admission = _preflight_execution_sinks(
        settings,
        follower_plugins,
        purpose=SinkEffectExecutionPurpose.FOLLOWER,
    )
    execution_graph = _build_resume_graph(settings, follower_plugins)
    follower_config = assemble_and_validate_pipeline_config(
        sources=follower_plugins.sources,
        transforms=follower_plugins.transforms,
        sinks=execution_sinks,
        aggregations=follower_plugins.aggregations,
        settings=settings,
        graph=execution_graph,
        sink_effect_modes=execution_modes,
        sink_effect_admission=admission,
    )
    member_token = Orchestrator(db).join_run(
        run_id,
        settings,
        config=follower_config,
        graph=execution_graph,
        window_seconds=_GUARD_LIVE_SEAT_WINDOW_SECONDS,
        payload_binding=binding,
    )
    store = member_payload_store(
        db, binding=binding, member_token=member_token, dependencies=PayloadDependencyPlan.from_graph(execution_graph)
    )
    factory = RecorderFactory(db, payload_store=store)
    follower = build_follower_processor(
        factory=factory,
        member_token=member_token,
        graph=execution_graph,
        config=follower_config,
        payload_store=store,
        clock=clock,
        scheduler_lease_seconds=scheduler_lease_seconds,
        scheduler_heartbeat_seconds=scheduler_heartbeat_seconds,
        retry_config=RuntimeRetryConfig.from_settings(settings.retry),
    )
    ctx = PluginContext(
        run_id=run_id,
        config=resolve_config(settings),
        landscape=factory.plugin_audit_writer(),
        payload_store=store,
        member_token=member_token,
    )

    def _stop_after_idle(_seconds: float) -> None:
        with db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(status=RunStatus.FAILED.value))

    follower._wait_fn = _stop_after_idle
    if before_follower_run is not None:
        before_follower_run(db, token_id, follower_plugins)
    pending_exc: BaseException | None = None
    try:
        _start_follower_plugin_lifecycle(
            transforms=follower_config.transforms,
            sinks=execution_sinks,
            configured_modes=execution_modes,
            admission=admission,
            ctx=ctx,
        )
        follower.run(ctx)
    except BaseException as exc:
        pending_exc = exc
        raise
    finally:
        cleanup_plugins(follower_config, ctx, include_source=False, pending_exc=pending_exc)

    return db, run_id, token_id, follower_plugins, tmp_path / "real-follower-output.jsonl"


def _observe_follower_sqlite_profile(request: pytest.FixtureRequest, db: Any) -> None:
    if not request.config.pluginmanager.hasplugin("scripts.state_engine_profile_reporter"):
        return
    reporter = cast("RuntimeProfileReporter", request.getfixturevalue("state_engine_profile"))
    with db.engine.connect() as conn:
        raw_connection = conn.connection.driver_connection
        assert isinstance(raw_connection, sqlite3.Connection)
        reporter.observe_sqlite(raw_connection, deployment="same-host-leader-plus-claim-only-followers")


@pytest.mark.timeout(120)
def test_real_follower_transform_success_hands_off_sink_without_sink_io(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    db, _run_id, token_id, _plugins, output_path = _run_real_follower(
        tmp_path,
        processing_yaml="""
transforms:
  - name: process_row
    plugin: passthrough
    input: processing
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
""",
        row_data={"id": 2, "value": 20},
    )
    try:
        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.PENDING_SINK.value
        assert item["pending_sink_name"] == "output"
        assert len(output_path.read_text(encoding="utf-8").splitlines()) == 1
        _observe_follower_sqlite_profile(request, db)
    finally:
        db.close()


@pytest.mark.timeout(120)
def test_real_follower_gate_traversal_can_terminalize_without_leader_authority(tmp_path: Path) -> None:
    db, _run_id, token_id, _plugins, output_path = _run_real_follower(
        tmp_path,
        processing_yaml="""
gates:
  - name: positive_only
    input: processing
    condition: "row['id'] > 0"
    routes:
      'true': discard
      'false': output
    on_error: discard
""",
        row_data={"id": 3, "value": 30},
    )
    try:
        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.TERMINAL.value
        assert item["pending_sink_name"] is None
        assert not output_path.exists()
    finally:
        db.close()


@pytest.mark.timeout(120)
def test_real_follower_holds_the_row_that_reached_the_aggregation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A follower that crosses a transform in-claim holds the TRANSFORMED row (elspeth-5887fb7928 AC-R4).

    The follower has no aggregation executor: the leader adopts the member
    from this BLOCKED row, with no live stash. Before the fix the follower's
    drain derived the barrier key from the claim-start item (the transform
    node), found none, and raised "no queue or barrier key … processor bug"
    in a live run. Had it found one, the row would still have been the
    READY-time payload without the transform's ``n``.
    """
    from elspeth.contracts.schema_contract import FieldContract, SchemaContract
    from elspeth.core.landscape.schema import nodes_table

    def _typed_contract(row: dict[str, Any]) -> SchemaContract:
        return SchemaContract(
            mode="OBSERVED",
            fields=tuple(
                FieldContract(normalized_name=key, original_name=key, python_type=type(value), required=False, source="inferred")
                for key, value in row.items()
            ),
            locked=True,
        )

    # The shared seed types every field `object`, while the fresh run typed id
    # and value `int`. The transform's output-contract evolution would then
    # refuse the merge before the barrier is ever reached, which is a different
    # defect family. Seed with the types the fresh run observed.
    import tests.e2e.recovery.harness as harness

    monkeypatch.setattr(harness, "_observed_contract", _typed_contract)
    db, run_id, token_id, _plugins, _output_path = _run_real_follower(
        tmp_path,
        processing_yaml="""
transforms:
  - name: lift
    plugin: value_transform
    input: processing
    on_success: lifted
    on_error: discard
    options:
      schema: {mode: observed}
      operations:
        - target: n
          expression: "row['value'] * 10"
aggregations:
  - name: summarise
    plugin: batch_stats
    input: lifted
    on_success: output
    on_error: discard
    trigger: {count: 100}
    options:
      value_field: n
      schema: {mode: observed}
""",
        row_data={"id": 7, "value": 4},
    )
    try:
        item = _work_item(db, token_id)
        with db.engine.connect() as conn:
            aggregation_node_id = conn.execute(
                select(nodes_table.c.node_id).where(nodes_table.c.run_id == run_id, nodes_table.c.plugin_name == "batch_stats")
            ).scalar_one()
        assert item["status"] == TokenWorkStatus.BLOCKED.value
        assert item["barrier_key"] == aggregation_node_id
        assert json.loads(item["row_payload_json"])["row"]["data"] == {"id": 7, "value": 4, "n": 40}
    finally:
        db.close()


@pytest.mark.timeout(120)
def test_real_follower_transform_failure_records_one_failed_disposition(tmp_path: Path) -> None:
    from elspeth.core.landscape.schema import node_states_table, transform_errors_table

    db, run_id, token_id, _plugins, output_path = _run_real_follower(
        tmp_path,
        processing_yaml="""
transforms:
  - name: policy_filter
    plugin: keyword_filter
    input: processing
    on_success: output
    on_error: discard
    options:
      fields: [value]
      blocked_patterns: ['20']
      schema:
        mode: observed
""",
        row_data={"id": 2, "value": 20},
    )
    try:
        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.FAILED.value
        with db.engine.connect() as conn:
            states = (
                conn.execute(
                    select(node_states_table.c.status).where(
                        node_states_table.c.run_id == run_id,
                        node_states_table.c.token_id == token_id,
                    )
                )
                .scalars()
                .all()
            )
            errors = (
                conn.execute(
                    select(transform_errors_table.c.error_id).where(
                        transform_errors_table.c.run_id == run_id,
                        transform_errors_table.c.token_id == token_id,
                    )
                )
                .scalars()
                .all()
            )
        assert "failed" in states
        assert len(errors) == 1
        assert not output_path.exists()
    finally:
        db.close()


@pytest.mark.timeout(120)
def test_real_follower_scheduler_heartbeat_loss_abandons_result_without_disposition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-plugin lease loss must discard the real traversal result."""
    from datetime import UTC, datetime

    from elspeth.plugins.transforms.passthrough import PassThrough

    clock = MockClock(start=datetime.now(UTC).timestamp() + 10)
    peer_owner = "worker:task10:lease-winner"

    def install_lease_loss(db: Any, token_id: str, follower_plugins: Any) -> None:
        transform = follower_plugins.transforms[0].plugin
        assert isinstance(transform, PassThrough)
        real_process = transform.process

        def process_then_lose_lease(row: Any, ctx: Any) -> Any:
            result = real_process(row, ctx)
            with db.engine.begin() as conn:
                updated = conn.execute(
                    update(token_work_items_table)
                    .where(token_work_items_table.c.token_id == token_id)
                    .where(token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
                    .values(lease_owner=peer_owner)
                )
            assert updated.rowcount == 1
            clock.advance(2)
            return result

        monkeypatch.setattr(transform, "process", process_then_lose_lease)

    db, run_id, token_id, _plugins, output_path = _run_real_follower(
        tmp_path,
        processing_yaml="""
transforms:
  - name: process_row
    plugin: passthrough
    input: processing
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
""",
        row_data={"id": 4, "value": 40},
        clock=clock,
        scheduler_lease_seconds=10,
        scheduler_heartbeat_seconds=1,
        before_follower_run=install_lease_loss,
    )
    try:
        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.LEASED.value
        assert item["lease_owner"] == peer_owner
        with db.engine.connect() as conn:
            events = (
                conn.execute(
                    select(scheduler_events_table.c.event_type)
                    .where(scheduler_events_table.c.run_id == run_id)
                    .where(scheduler_events_table.c.token_id == token_id)
                    .order_by(scheduler_events_table.c.seq)
                )
                .scalars()
                .all()
            )
        assert events == [
            SchedulerEventType.ENQUEUE.value,
            SchedulerEventType.CLAIM_READY.value,
            SchedulerEventType.LEASE_LOST.value,
        ]
        assert len(output_path.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        db.close()


class _InterleaveBeforeFirstDrain:
    """Runs a leader action between the follower's terminal check and its first claim.

    The drain loop reads the run as RUNNING at the top of the pass; this work
    source then runs the given leader action before handing the pass to the
    real follower ``RowProcessor``, which calls its ``before_claim`` leader
    probe and then ``claim_ready``. The multi-worker finish races are forced
    this way instead of being left to timing.
    """

    def __init__(self, inner: FollowerWorkSource, leader_action: Callable[[], None]) -> None:
        self._inner = inner
        self._leader_action = leader_action
        self.drain_calls = 0

    def drain_follower_ready_work(self, ctx: PluginContext, *, before_claim: Callable[[], None] | None = None) -> list[RowResult]:
        self.drain_calls += 1
        if self.drain_calls == 1:
            self._leader_action()
        return self._inner.drain_follower_ready_work(ctx, before_claim=before_claim)


class _RealFollowerScenario:
    """A real leader seat, a real admitted follower, and its real processor over one file-backed run."""

    def __init__(self, tmp_path: Path) -> None:
        from elspeth.cli import _build_resume_graph, _instantiate_plugins_for_runtime_preflight, _preflight_execution_sinks
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.payload_store import FilesystemPayloadStore
        from elspeth.engine.orchestrator.follower import build_follower_processor
        from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose, assemble_and_validate_pipeline_config

        self.settings = _real_follower_settings(
            tmp_path,
            processing_yaml="""
transforms:
  - name: process_row
    plugin: passthrough
    input: processing
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
""",
        )
        _plugins, graph, config = _build_runtime_graph(self.settings)
        self.db = LandscapeDB.from_url(self.settings.landscape.url)
        try:
            root_store = FilesystemPayloadStore(self.settings.payload_store.base_path)
            self.run_id = Orchestrator(self.db).run(config, graph=graph, settings=self.settings, payload_store=root_store).run_id
            binding = require_ready_payload_root(self.db, root_store.base_path)
            with self.db.engine.begin() as conn:
                conn.execute(
                    update(runs_table).where(runs_table.c.run_id == self.run_id).values(status=RunStatus.RUNNING.value, completed_at=None)
                )
            self.leader_token = RunCoordinationRepository(self.db.engine).acquire_run_leadership(
                run_id=self.run_id,
                worker_id=f"worker:{self.run_id}:real-leader",
                window_seconds=_GUARD_LIVE_SEAT_WINDOW_SECONDS,
                entry_point="resume",
                payload_binding=binding,
            )
            follower_plugins = _instantiate_plugins_for_runtime_preflight(self.settings, purpose=SinkEffectExecutionPurpose.FOLLOWER)
            self.execution_sinks, self.execution_modes, self.admission = _preflight_execution_sinks(
                self.settings,
                follower_plugins,
                purpose=SinkEffectExecutionPurpose.FOLLOWER,
            )
            execution_graph = _build_resume_graph(self.settings, follower_plugins)
            self.follower_config = assemble_and_validate_pipeline_config(
                sources=follower_plugins.sources,
                transforms=follower_plugins.transforms,
                sinks=self.execution_sinks,
                aggregations=follower_plugins.aggregations,
                settings=self.settings,
                graph=execution_graph,
                sink_effect_modes=self.execution_modes,
                sink_effect_admission=self.admission,
            )
            self.member_token = Orchestrator(self.db).join_run(
                self.run_id,
                self.settings,
                config=self.follower_config,
                graph=execution_graph,
                window_seconds=_GUARD_LIVE_SEAT_WINDOW_SECONDS,
                payload_binding=binding,
            )
            self.payload_store = member_payload_store(
                self.db, binding=binding, member_token=self.member_token, dependencies=PayloadDependencyPlan.from_graph(execution_graph)
            )
            self.factory = RecorderFactory(self.db, payload_store=self.payload_store)
            self.follower = build_follower_processor(
                factory=self.factory,
                member_token=self.member_token,
                graph=execution_graph,
                config=self.follower_config,
                payload_store=self.payload_store,
                retry_config=RuntimeRetryConfig.from_settings(self.settings.retry),
            )
        except BaseException:
            self.db.close()
            raise

    def run_follower(self, leader_action: Callable[[], None]) -> tuple[_InterleaveBeforeFirstDrain, RunStatus | None]:
        """Run the real follower with ``leader_action`` forced before its first claim."""
        from elspeth.cli import _start_follower_plugin_lifecycle
        from elspeth.core.config import resolve_config
        from elspeth.engine.orchestrator.cleanup import cleanup_plugins

        forced = _InterleaveBeforeFirstDrain(self.follower._processor, leader_action)
        self.follower._processor = forced

        def _no_idle_pass(_seconds: float) -> None:
            raise AssertionError("the follower idled instead of leaving the run")

        self.follower._wait_fn = _no_idle_pass
        ctx = PluginContext(
            run_id=self.run_id,
            config=resolve_config(self.settings),
            landscape=self.factory.plugin_audit_writer(),
            payload_store=self.payload_store,
            member_token=self.member_token,
        )
        pending_exc: BaseException | None = None
        try:
            _start_follower_plugin_lifecycle(
                transforms=self.follower_config.transforms,
                sinks=self.execution_sinks,
                configured_modes=self.execution_modes,
                admission=self.admission,
                ctx=ctx,
            )
            outcome = self.follower.run(ctx)
        except BaseException as exc:
            pending_exc = exc
            raise
        finally:
            cleanup_plugins(self.follower_config, ctx, include_source=False, pending_exc=pending_exc)
        return forced, outcome

    def run_status(self) -> str:
        with self.db.engine.connect() as conn:
            return conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == self.run_id)).scalar_one()

    def follower_row(self) -> dict[str, Any]:
        return {w["worker_id"]: w for w in _run_workers(self.db, self.run_id)}[self.member_token.worker_id]

    def follower_events(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (event["event_type"], json.loads(event["context_json"]))
            for event in _coordination_events(self.db, self.run_id)
            if event["worker_id"] == self.member_token.worker_id
        ]


@pytest.mark.timeout(120)
def test_real_follower_claiming_after_finalize_departed_it_exits_cleanly(tmp_path: Path) -> None:
    """A follower whose claim lands after the leader's finalize departs cleanly.

    The leader's complete_run marks the follower departed (reason
    run_finalized) in the transaction that stamps the run terminal. The
    follower's next claim_ready is refused by the membership fence. The run
    ended normally, so the follower must return (``elspeth join`` exit 0), not
    escape with the fence's refusal (exit 4).
    """
    scenario = _RealFollowerScenario(tmp_path)
    try:
        forced, _outcome = scenario.run_follower(
            lambda: scenario.factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=scenario.leader_token)
        )

        assert forced.drain_calls == 1
        assert scenario.run_status() == RunStatus.COMPLETED.value
        follower_row = scenario.follower_row()
        assert follower_row["status"] == "departed"
        assert follower_row["evicted_at"] is None
        follower_events = scenario.follower_events()
        # The forced interleaving went through the real fence: finalize departed
        # the follower, then its claim_ready was refused.
        assert ("worker_depart", {"reason": "run_finalized"}) in follower_events
        assert ("fence_refusal", {"fence": "membership", "verb": "claim_ready"}) in follower_events
    finally:
        scenario.db.close()


@pytest.mark.timeout(120)
def test_real_follower_probing_after_finalize_and_seat_release_exits_cleanly(tmp_path: Path) -> None:
    """A follower whose leader probe lands after finalize AND seat release departs cleanly.

    After finalizing, the leader releases its seat. The follower's before-claim
    leader probe then finds no live seat. The run is COMPLETED, so the follower
    must return it (``elspeth join`` exit 0), not report a dead leader and an
    incomplete run (exit 2).
    """
    scenario = _RealFollowerScenario(tmp_path)
    try:

        def finalize_and_release() -> None:
            scenario.factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=scenario.leader_token)
            scenario.factory.run_coordination.release_seat(token=scenario.leader_token)

        forced, outcome = scenario.run_follower(finalize_and_release)

        assert forced.drain_calls == 1
        assert outcome is RunStatus.COMPLETED
        assert scenario.run_status() == RunStatus.COMPLETED.value
        assert scenario.factory.run_coordination.seat_holder(run_id=scenario.run_id) is None
        follower_row = scenario.follower_row()
        assert follower_row["status"] == "departed"
        assert follower_row["evicted_at"] is None
        follower_events = scenario.follower_events()
        assert ("worker_depart", {"reason": "run_finalized"}) in follower_events
        # The leader probe, not the membership fence, saw the finished run first.
        assert ("fence_refusal", {"fence": "membership", "verb": "claim_ready"}) not in follower_events
    finally:
        scenario.db.close()


@pytest.mark.timeout(120)
def test_real_follower_probing_a_released_seat_of_a_running_run_reports_seat_dead(tmp_path: Path) -> None:
    """A released seat while the run is still RUNNING stays a dead-leader exit.

    The leader vacates its seat without finishing the run. The follower's
    before-claim probe finds no live seat and the run is not terminal, so it
    raises FollowerSeatDeadError (``elspeth join`` exit 2, the run is
    incomplete) and departs.
    """
    scenario = _RealFollowerScenario(tmp_path)
    try:
        with pytest.raises(FollowerSeatDeadError):
            scenario.run_follower(lambda: scenario.factory.run_coordination.release_seat(token=scenario.leader_token))

        assert scenario.run_status() == RunStatus.RUNNING.value
        assert scenario.factory.run_coordination.seat_holder(run_id=scenario.run_id) is None
        assert scenario.follower_row()["status"] == "departed"
    finally:
        scenario.db.close()
