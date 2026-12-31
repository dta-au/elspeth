"""Crash, contention, and restore proofs for atomic routing reasons."""

from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from tests.fixtures.landscape import claim_test_work_item, leader_coordination_token, leader_token_for
from tests.fixtures.run_payload_admission import active_run_payload
from tests.fixtures.stores import MockPayloadStore

from elspeth.contracts import NodeType, RoutingMode, RoutingSpec, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, ConfigGateReason
from elspeth.contracts.payload_identity import PayloadUnregisteredError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.exporter import LandscapeExporter
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.work_items import item_from_mapping
from elspeth.core.landscape.schema import payload_uses_table, routing_events_table, token_work_items_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.testing import make_pipeline_row

RUN_ID = "routing-atomic-run"
SOURCE_ID = "source-0"
GATE_ID = "gate-0"
SINK_ID = "sink-0"
ROW_ID = "row-0"
TOKEN_ID = "token-0"
STATE_ID = "state-0"
STATE_B_ID = "state-1"
EDGE_ID = "edge-0"
EDGE_B_ID = "edge-1"
SHARED_GROUP_ID = "caller-shared-cross-state-group"
REASON: ConfigGateReason = {"condition": "row['route'] == 'accepted'", "result": "true"}
SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


def _close_routed_token(factory: RecorderFactory, member: WorkerMembershipToken) -> None:
    """Claim the gate's item, record the routed row's outcome, then close the item.

    The engine records a token's outcome before its item closes, and a run is
    never stamped successful while a token lacks one (QR-4).
    """
    claim = claim_test_work_item(factory, member_token=member, token_id=TOKEN_ID, node_id=GATE_ID)
    factory.data_flow.record_token_outcome(
        TokenRef(token_id=TOKEN_ID, run_id=RUN_ID),
        TerminalOutcome.SUCCESS,
        TerminalPath.GATE_ROUTED,
        member_token=member,
        work_item=claim,
        sink_name=SINK_ID,
    )
    factory.scheduler.mark_terminal(member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id)


def _plan() -> PayloadDependencyPlan:
    graph = ExecutionGraph()
    graph.add_node(SOURCE_ID, node_type=NodeType.SOURCE, plugin_name="source")
    graph.add_node(GATE_ID, node_type=NodeType.GATE, plugin_name="gate")
    graph.add_node(SINK_ID, node_type=NodeType.SINK, plugin_name="sink")
    graph.add_edge(SOURCE_ID, GATE_ID, label="continue")
    graph.add_edge(GATE_ID, SINK_ID, label="accepted")
    graph.add_edge(GATE_ID, SINK_ID, label="rejected")
    return PayloadDependencyPlan.from_graph(graph)


def _reason_sites(store: RunPayloadStore) -> set[tuple[str, str]]:
    from tests.helpers.payload_writes import owner_uses

    return {
        (site, digest) for _, _, _, _, site, digest in owner_uses(store.db, "RUN", store.run_id) if site.endswith(stable_hash("reason_ref"))
    }


def _resume(db: LandscapeDB, root: Path, *, policy: RunPayloadPolicy | None = None) -> RunPayloadStore:
    return RunPayloadStore.resume(
        db, binding=require_ready_payload_root(db, root), token=leader_token_for(db, RUN_ID), dependencies=_plan(), policy=policy
    )


def _seed_routing_state(db_url: str, root: Path | None = None) -> None:
    with LandscapeDB.from_url(db_url) as db:
        if root is None:
            factory = RecorderFactory(db)
            factory.run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=RUN_ID,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        else:
            store = replace(active_run_payload(db, root, RUN_ID), dependencies=_plan())
            factory = RecorderFactory(db, payload_store=store)
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, RUN_ID),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id=SOURCE_ID,
            schema_config=SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, RUN_ID),
            plugin_name="gate",
            node_type=NodeType.GATE,
            plugin_version="1.0",
            config={},
            node_id=GATE_ID,
            schema_config=SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, RUN_ID),
            plugin_name="sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id=SINK_ID,
            schema_config=SCHEMA,
        )
        factory.data_flow.register_edge(
            coordination_token=leader_coordination_token(factory, RUN_ID),
            from_node_id=GATE_ID,
            to_node_id=SINK_ID,
            label="accepted",
            mode=RoutingMode.MOVE,
            edge_id=EDGE_ID,
        )
        factory.data_flow.register_edge(
            coordination_token=leader_coordination_token(factory, RUN_ID),
            from_node_id=GATE_ID,
            to_node_id=SINK_ID,
            label="rejected",
            mode=RoutingMode.MOVE,
            edge_id=EDGE_B_ID,
        )
        factory.data_flow.create_row_with_token(
            SOURCE_ID,
            0,
            {"route": "accepted"},
            row_id=ROW_ID,
            token_id=TOKEN_ID,
            coordination_token=leader_coordination_token(factory, RUN_ID),
            source_row_index=0,
            ingest_sequence=0,
        )
        factory.execution.begin_node_state(
            TOKEN_ID,
            GATE_ID,
            0,
            {"route": "accepted"},
            state_id=STATE_ID,
            member_token=leader_coordination_token(factory, RUN_ID).membership,
        )
        member = leader_coordination_token(factory, RUN_ID).membership
        factory.scheduler.enqueue_ready_claimed(
            member_token=member,
            token_id=TOKEN_ID,
            row_id=ROW_ID,
            node_id=GATE_ID,
            step_index=0,
            ingest_sequence=0,
            row_payload_json=factory.scheduler.serialize_row_payload(make_pipeline_row({"route": "accepted"})),
            lease_owner=member.worker_id,
            lease_seconds=300,
        )


def _seed_additional_routing_state(db_url: str) -> None:
    """Add a second state in the seeded run for cross-state ownership races."""
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        factory = RecorderFactory(db)
        factory.data_flow.create_row_with_token(
            SOURCE_ID,
            1,
            {"route": "accepted"},
            row_id="row-1",
            token_id="token-1",
            coordination_token=leader_coordination_token(factory, RUN_ID),
            source_row_index=1,
            ingest_sequence=1,
        )
        factory.execution.begin_node_state(
            "token-1",
            GATE_ID,
            0,
            {"route": "accepted"},
            state_id=STATE_B_ID,
            member_token=leader_coordination_token(factory, RUN_ID).membership,
        )
        claim_test_work_item(
            factory, member_token=leader_coordination_token(factory, RUN_ID).membership, token_id="token-1", node_id=GATE_ID
        )


def _crash_between_reason_store_and_event_insert(db_url: str, payload_dir: str) -> None:
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        factory = RecorderFactory(db, payload_store=_resume(db, Path(payload_dir)))

        def crash_before_insert(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if statement.lstrip().upper().startswith("INSERT INTO ROUTING_EVENTS"):
                os._exit(73)

        sqlalchemy_event.listen(db.engine, "before_cursor_execute", crash_before_insert)
        factory.execution.record_routing_event(
            STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(db, RUN_ID).membership
        )
    os._exit(74)


def _record_concurrently(db_url: str, payload_dir: str, barrier: Any, results: Any, policy: RunPayloadPolicy | None) -> None:
    try:
        with LandscapeDB.from_url(db_url, create_tables=False) as db:
            store = _resume(db, Path(payload_dir), policy=policy)
            factory = RecorderFactory(db, payload_store=store)
            barrier.wait(timeout=30)
            event = factory.execution.record_routing_event(
                STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(db, RUN_ID).membership
            )
            results.put(
                (
                    "ok",
                    event.event_id,
                    event.routing_group_id,
                    event.reason_hash,
                    event.reason_ref,
                )
            )
    except BaseException as exc:
        results.put(("error", type(exc).__name__, str(exc)))
        raise


def _record_decision_with_sqlite_lock_pause(
    db_url: str,
    decision_kind: str,
    pause_after_lock: bool,
    begin_attempted: Any,
    write_lock_acquired: Any,
    release_lock: Any,
    result_ready: Any,
    results: Any,
    state_id: str = STATE_ID,
    routing_group_id: str | None = None,
    ordinal: int = 0,
    event_id: str | None = None,
) -> None:
    """Record one single/group decision, optionally pausing with write authority."""
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        # This probe targets the decision's BEGIN IMMEDIATE. Keep independent
        # payload acquisition transactions outside its lock observation.
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        member = leader_coordination_token(factory, RUN_ID).membership
        state = factory.execution.get_node_state(state_id)
        assert state is not None
        # Read the claim seeded before contention; the writer itself must acquire
        # and validate authority under the observed lock, not a fixture preflight.
        with db.read_only_connection() as conn:
            claim = item_from_mapping(
                conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == state.token_id)).mappings().one()
            )

        def observe_begin_attempt(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if statement.strip().upper() == "BEGIN IMMEDIATE":
                begin_attempted.set()

        def observe_lock_acquired(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if statement.strip().upper() == "BEGIN IMMEDIATE":
                write_lock_acquired.set()
                if pause_after_lock and not release_lock.wait(timeout=30):
                    raise TimeoutError("test did not release SQLite routing authority")

        sqlalchemy_event.listen(db.engine, "before_cursor_execute", observe_begin_attempt)
        sqlalchemy_event.listen(db.engine, "after_cursor_execute", observe_lock_acquired)

        try:
            if decision_kind == "group":
                recorded = factory.execution.record_routing_events(
                    state_id,
                    [
                        RoutingSpec(edge_id=EDGE_ID, mode=RoutingMode.MOVE),
                        RoutingSpec(edge_id=EDGE_B_ID, mode=RoutingMode.MOVE),
                    ],
                    reason=REASON,
                    member_token=member,
                    work_item=claim,
                )
            else:
                recorded = [
                    factory.execution.record_routing_event(
                        state_id,
                        EDGE_ID,
                        RoutingMode.MOVE,
                        reason=REASON,
                        member_token=member,
                        event_id=event_id,
                        routing_group_id=routing_group_id,
                        ordinal=ordinal,
                    )
                ]
        except BaseException as exc:
            results.put((decision_kind, "error", os.getpid(), type(exc).__name__, str(exc)))
        else:
            results.put((decision_kind, "ok", os.getpid(), len(recorded), tuple(event.event_id for event in recorded)))
        finally:
            result_ready.set()


def _insert_legacy_routing_group(
    db_url: str,
    *,
    group_id: str,
    event_prefix: str,
    edge_ids: tuple[str, ...],
    reason_hash: str,
    reason_ref: str | None,
) -> None:
    """Insert the pre-change random-ID row shape directly."""
    with LandscapeDB.from_url(db_url, create_tables=False) as db, db.write_connection() as conn:
        for ordinal, edge_id in enumerate(edge_ids):
            conn.execute(
                routing_events_table.insert().values(
                    event_id=f"{event_prefix}-{ordinal}",
                    state_id=STATE_ID,
                    edge_id=edge_id,
                    run_id=RUN_ID,
                    routing_group_id=group_id,
                    ordinal=ordinal,
                    mode=RoutingMode.MOVE,
                    reason_hash=reason_hash,
                    reason_ref=reason_ref,
                    created_at=datetime(2026, 7, 1, tzinfo=UTC),
                )
            )


def test_crash_after_reason_store_restarts_to_exact_event(tmp_path: Path) -> None:
    """A hard process loss after fsync leaves no event and retry converges."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    payload_dir = tmp_path / "payloads"
    _seed_routing_state(db_url, payload_dir)

    process = multiprocessing.get_context("spawn").Process(
        target=_crash_between_reason_store_and_event_insert,
        args=(db_url, str(payload_dir)),
    )
    process.start()
    process.join(timeout=30)
    assert not process.is_alive()
    assert process.exitcode == 73

    expected_ref = stable_hash(REASON)
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        store = _resume(db, payload_dir)
        # The bytes reached the disk, but the decision that would have recorded them never committed.
        assert (store.binding.root / expected_ref[:2] / expected_ref).is_file()
        with pytest.raises(PayloadUnregisteredError):
            store.verify((expected_ref,))
        with db.read_only_connection() as conn:
            assert conn.execute(select(routing_events_table.c.event_id)).all() == []
            assert conn.scalar(select(payload_uses_table.c.digest).where(payload_uses_table.c.digest == stable_hash(REASON))) is None

        restarted = RecorderFactory(db, payload_store=store)
        event = restarted.execution.record_routing_event(
            STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(db, RUN_ID).membership
        )
        assert event.reason_hash == expected_ref
        assert event.reason_ref == expected_ref
        assert _reason_sites(store) == {(stable_hash((RUN_ID, "routing_events", event.event_id)) + stable_hash("reason_ref"), expected_ref)}
        assert store.retrieve(expected_ref) == b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}'

        with db.read_only_connection() as conn:
            rows = conn.execute(select(routing_events_table)).all()
        assert len(rows) == 1
        assert rows[0].reason_hash == expected_ref
        assert rows[0].reason_ref == expected_ref


def test_busy_payload_writer_refuses_before_publishing_then_retries(tmp_path: Path) -> None:
    """A deliberately exhausted writer budget cannot publish an unverified decision."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    root = tmp_path / "payloads"
    _seed_routing_state(db_url, root)
    policy = RunPayloadPolicy(limits=replace(RunPayloadPolicy().limits, lock_timeout_ms=10), operation_seconds=1)
    with LandscapeDB.from_url(db_url, create_tables=False) as db, LandscapeDB.from_url(db_url, create_tables=False) as blocker:
        writer = _resume(db, root, policy=policy)
        member = leader_token_for(db, RUN_ID).membership
        recorder = RecorderFactory(db, payload_store=writer).execution
        # The payload is registered in the decision's own transaction, so a busy database refuses the two together.
        with blocker.write_connection(), pytest.raises(OperationalError, match="database is locked"):
            recorder.record_routing_event(STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=member)
        with db.read_only_connection() as conn:
            assert conn.scalar(select(routing_events_table.c.event_id)) is None
            assert conn.scalar(select(payload_uses_table.c.digest).where(payload_uses_table.c.digest == stable_hash(REASON))) is None
        event = recorder.record_routing_event(STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=member)
        assert event.reason_ref == stable_hash(REASON)


@pytest.mark.parametrize("lock_ms", [None, 1500], ids=["default", "bounded"])
def test_spawned_identical_writers_converge_and_export_exact_reason(tmp_path: Path, lock_ms: int | None) -> None:
    """Independent engines and stores converge on one authoritative event."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    payload_dir = tmp_path / "payloads"
    _seed_routing_state(db_url, payload_dir)

    context = multiprocessing.get_context("spawn")
    writer_count = 4
    barrier = context.Barrier(writer_count)
    results = context.Queue()
    policy = None if lock_ms is None else RunPayloadPolicy(limits=replace(RunPayloadPolicy().limits, lock_timeout_ms=lock_ms))
    processes = [
        context.Process(target=_record_concurrently, args=(db_url, str(payload_dir), barrier, results, policy)) for _ in range(writer_count)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=45)
        assert not process.is_alive()
        assert process.exitcode == 0

    worker_results = [results.get(timeout=60) for _ in range(writer_count)]
    assert all(result[0] == "ok" for result in worker_results)
    assert len(set(worker_results)) == 1

    expected_ref = stable_hash(REASON)
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        store = _resume(db, payload_dir)
        with db.read_only_connection() as conn:
            rows = conn.execute(select(routing_events_table)).all()
        assert _reason_sites(store) == {
            (stable_hash((RUN_ID, "routing_events", rows[0].event_id)) + stable_hash("reason_ref"), expected_ref)
        }
        assert len(rows) == 1
        assert rows[0].reason_hash == expected_ref
        assert rows[0].reason_ref == expected_ref
        assert store.retrieve(rows[0].reason_ref) == b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}'

        factory = RecorderFactory(db, payload_store=store)
        _close_routed_token(factory, leader_coordination_token(factory, RUN_ID).membership)
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(RecorderFactory(db), RUN_ID))
        routing_exports = [
            record
            for record in LandscapeExporter(db, compartment_id="test-compartment").export_run(RUN_ID)
            if record["record_type"] == "routing_event"
        ]
        assert len(routing_exports) == 1
        assert routing_exports[0]["event_id"] == rows[0].event_id
        assert routing_exports[0]["reason_hash"] == expected_ref
        assert routing_exports[0]["reason_ref"] == expected_ref


def test_record_routing_events_persists_stable_reason_hash_for_each_route(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        factory = RecorderFactory(db)
        member = leader_token_for(db, RUN_ID).membership
        factory.execution.record_routing_events(
            STATE_ID,
            [
                RoutingSpec(edge_id=EDGE_ID, mode=RoutingMode.MOVE),
                RoutingSpec(edge_id=EDGE_B_ID, mode=RoutingMode.MOVE),
            ],
            reason=REASON,
            member_token=member,
            work_item=claim_test_work_item(factory, member_token=member, token_id=TOKEN_ID, node_id=GATE_ID),
        )
        with db.read_only_connection() as conn:
            statement = select(routing_events_table.c.reason_hash).where(routing_events_table.c.state_id == STATE_ID)
            hashes = conn.execute(statement).scalars().all()

    expected = stable_hash(REASON)
    assert hashes == [expected, expected]


def test_multi_then_single_is_refused_without_shrinking_decision(tmp_path: Path) -> None:
    """A complete two-route decision cannot be retried as one route."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    payload_dir = tmp_path / "payloads"
    _seed_routing_state(db_url, payload_dir)
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        factory = RecorderFactory(db, payload_store=_resume(db, payload_dir))
        routes = [
            RoutingSpec(edge_id=EDGE_ID, mode=RoutingMode.MOVE),
            RoutingSpec(edge_id=EDGE_B_ID, mode=RoutingMode.MOVE),
        ]
        original = factory.execution.record_routing_events(
            STATE_ID,
            routes,
            reason=REASON,
            member_token=leader_token_for(db, RUN_ID).membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_token_for(db, RUN_ID).membership, token_id=TOKEN_ID, node_id=GATE_ID
            ),
        )

        with pytest.raises(AuditIntegrityError, match="complete routing decision"):
            factory.execution.record_routing_event(
                STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(db, RUN_ID).membership
            )

        assert factory.query.get_routing_events(STATE_ID) == original


def test_single_then_multi_is_refused_without_extending_decision(tmp_path: Path) -> None:
    """A complete one-route decision cannot be extended by a fork retry."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    payload_dir = tmp_path / "payloads"
    _seed_routing_state(db_url, payload_dir)
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        factory = RecorderFactory(db, payload_store=_resume(db, payload_dir))
        original = factory.execution.record_routing_event(
            STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(db, RUN_ID).membership
        )

        with pytest.raises(AuditIntegrityError, match="complete routing decision"):
            factory.execution.record_routing_events(
                STATE_ID,
                [
                    RoutingSpec(edge_id=EDGE_ID, mode=RoutingMode.MOVE),
                    RoutingSpec(edge_id=EDGE_B_ID, mode=RoutingMode.MOVE),
                ],
                reason=REASON,
                member_token=leader_token_for(db, RUN_ID).membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_token_for(db, RUN_ID).membership, token_id=TOKEN_ID, node_id=GATE_ID
                ),
            )

        assert factory.query.get_routing_events(STATE_ID) == [original]


@pytest.mark.parametrize("winner_kind", ["single", "group"])
def test_spawned_single_group_race_has_one_complete_winner(tmp_path: Path, winner_kind: str) -> None:
    """SQLite write authority makes either preselected decision win wholly."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    loser_kind = "group" if winner_kind == "single" else "single"
    context = multiprocessing.get_context("spawn")
    winner_begin_attempted = context.Event()
    winner_write_lock_acquired = context.Event()
    release_winner = context.Event()
    winner_result_ready = context.Event()
    loser_begin_attempted = context.Event()
    loser_write_lock_acquired = context.Event()
    release_loser = context.Event()
    loser_result_ready = context.Event()
    results = context.Queue()
    winner = context.Process(
        target=_record_decision_with_sqlite_lock_pause,
        args=(
            db_url,
            winner_kind,
            True,
            winner_begin_attempted,
            winner_write_lock_acquired,
            release_winner,
            winner_result_ready,
            results,
        ),
    )
    loser = context.Process(
        target=_record_decision_with_sqlite_lock_pause,
        args=(
            db_url,
            loser_kind,
            False,
            loser_begin_attempted,
            loser_write_lock_acquired,
            release_loser,
            loser_result_ready,
            results,
        ),
    )
    try:
        winner.start()
        assert winner_begin_attempted.wait(timeout=15)
        assert winner_write_lock_acquired.wait(timeout=15)
        assert not winner_result_ready.is_set()

        loser.start()
        assert loser_begin_attempted.wait(timeout=15)
        assert not loser_write_lock_acquired.wait(timeout=1)
        assert not loser_result_ready.is_set()
        assert not winner_result_ready.is_set()

        release_winner.set()
        assert winner_result_ready.wait(timeout=15)
        assert loser_write_lock_acquired.wait(timeout=15)
        assert loser_result_ready.wait(timeout=15)
    finally:
        release_winner.set()
        release_loser.set()
        for process in (winner, loser):
            if process.pid is not None:
                process.join(timeout=45)
                assert not process.is_alive()
                assert process.exitcode == 0

    outcomes = {result[0]: result[1:] for result in (results.get(timeout=10), results.get(timeout=10))}
    assert outcomes[winner_kind][0] == "ok"
    assert outcomes[loser_kind][0] == "error"
    assert outcomes[loser_kind][2] == "AuditIntegrityError"
    assert outcomes[winner_kind][1] == winner.pid
    assert outcomes[loser_kind][1] == loser.pid
    assert winner.pid != loser.pid
    assert os.getpid() not in {winner.pid, loser.pid}
    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        durable = RecorderFactory(db).query.get_routing_events(STATE_ID)
    assert len(durable) == (1 if winner_kind == "single" else 2)
    assert len({event.routing_group_id for event in durable}) == 1


def test_spawned_cross_state_shared_group_has_one_durable_owner(tmp_path: Path) -> None:
    """SQLite write authority serializes ownership of an absent shared group."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    _seed_additional_routing_state(db_url)
    context = multiprocessing.get_context("spawn")
    winner_begin_attempted = context.Event()
    winner_write_lock_acquired = context.Event()
    release_winner = context.Event()
    winner_result_ready = context.Event()
    loser_begin_attempted = context.Event()
    loser_write_lock_acquired = context.Event()
    release_loser = context.Event()
    loser_result_ready = context.Event()
    results = context.Queue()
    winner = context.Process(
        target=_record_decision_with_sqlite_lock_pause,
        args=(
            db_url,
            "state-first",
            True,
            winner_begin_attempted,
            winner_write_lock_acquired,
            release_winner,
            winner_result_ready,
            results,
            STATE_ID,
            SHARED_GROUP_ID,
            0,
            "cross-state-event-0",
        ),
    )
    loser = context.Process(
        target=_record_decision_with_sqlite_lock_pause,
        args=(
            db_url,
            "state-second",
            False,
            loser_begin_attempted,
            loser_write_lock_acquired,
            release_loser,
            loser_result_ready,
            results,
            STATE_B_ID,
            SHARED_GROUP_ID,
            1,
            "cross-state-event-1",
        ),
    )
    try:
        winner.start()
        assert winner_begin_attempted.wait(timeout=15)
        assert winner_write_lock_acquired.wait(timeout=15)
        assert not winner_result_ready.is_set()

        loser.start()
        assert loser_begin_attempted.wait(timeout=15)
        assert not loser_write_lock_acquired.wait(timeout=1)
        assert not loser_result_ready.is_set()
        assert not winner_result_ready.is_set()

        release_winner.set()
        assert winner_result_ready.wait(timeout=15)
        assert loser_write_lock_acquired.wait(timeout=15)
        assert loser_result_ready.wait(timeout=15)
    finally:
        release_winner.set()
        release_loser.set()
        for process in (winner, loser):
            if process.pid is not None:
                process.join(timeout=45)
                assert not process.is_alive()
                assert process.exitcode == 0

    outcomes = {result[0]: result[1:] for result in (results.get(timeout=10), results.get(timeout=10))}
    assert outcomes["state-first"][0] == "ok"
    assert outcomes["state-second"][0] == "error"
    assert outcomes["state-second"][2] == "AuditIntegrityError"
    assert outcomes["state-first"][1] == winner.pid
    assert outcomes["state-second"][1] == loser.pid
    assert winner.pid != loser.pid
    assert os.getpid() not in {winner.pid, loser.pid}

    with LandscapeDB.from_url(db_url, create_tables=False) as db, db.read_only_connection() as conn:
        durable = list(
            conn.execute(
                select(
                    routing_events_table.c.event_id,
                    routing_events_table.c.state_id,
                    routing_events_table.c.ordinal,
                ).where(routing_events_table.c.routing_group_id == SHARED_GROUP_ID)
            ).fetchall()
        )
    assert len(durable) == 1
    assert durable[0].state_id == STATE_ID
    assert durable[0].ordinal == 0


def test_legacy_single_default_retry_returns_random_id_row(tmp_path: Path) -> None:
    """A pre-change single decision is retried without appending new IDs."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    store = MockPayloadStore()
    reason_ref = store.store(b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}')
    _insert_legacy_routing_group(
        db_url,
        group_id="legacy-random-single-group",
        event_prefix="legacy-random-single-event",
        edge_ids=(EDGE_ID,),
        reason_hash=stable_hash(REASON),
        reason_ref=reason_ref,
    )

    with LandscapeDB.from_url(db_url, create_tables=False) as reopened:
        factory = RecorderFactory(reopened, payload_store=store)
        retried = factory.execution.record_routing_event(
            STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(reopened, RUN_ID).membership
        )
        assert retried.event_id == "legacy-random-single-event-0"
        assert retried.routing_group_id == "legacy-random-single-group"
        assert factory.query.get_routing_events(STATE_ID) == [retried]


def test_legacy_group_only_retry_returns_random_event_id_without_append(tmp_path: Path) -> None:
    """A caller-stable legacy group does not imply a deterministic event ID."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    store = MockPayloadStore()
    reason_ref = store.store(b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}')
    _insert_legacy_routing_group(
        db_url,
        group_id="caller-stable-legacy-group",
        event_prefix="legacy-random-event",
        edge_ids=(EDGE_ID,),
        reason_hash=stable_hash(REASON),
        reason_ref=reason_ref,
    )

    with LandscapeDB.from_url(db_url, create_tables=False) as reopened:
        factory = RecorderFactory(reopened, payload_store=store)
        retried = factory.execution.record_routing_event(
            STATE_ID,
            EDGE_ID,
            RoutingMode.MOVE,
            reason=REASON,
            member_token=leader_token_for(reopened, RUN_ID).membership,
            routing_group_id="caller-stable-legacy-group",
        )
        assert retried.event_id == "legacy-random-event-0"
        assert retried.routing_group_id == "caller-stable-legacy-group"
        assert factory.query.get_routing_events(STATE_ID) == [retried]


def test_default_retry_rejects_random_event_id_in_current_deterministic_group(tmp_path: Path) -> None:
    """A current deterministic group cannot silently bless a corrupt event ID."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    store = MockPayloadStore()
    reason_ref = store.store(b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}')
    deterministic_group_id = stable_hash({"kind": "routing_group", "state_id": STATE_ID})
    _insert_legacy_routing_group(
        db_url,
        group_id=deterministic_group_id,
        event_prefix="random-event-in-current-group",
        edge_ids=(EDGE_ID,),
        reason_hash=stable_hash(REASON),
        reason_ref=reason_ref,
    )

    with LandscapeDB.from_url(db_url, create_tables=False) as reopened:
        factory = RecorderFactory(reopened, payload_store=store)
        with pytest.raises(AuditIntegrityError, match="durable event differs"):
            factory.execution.record_routing_event(
                STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(reopened, RUN_ID).membership
            )
        durable = factory.query.get_routing_events(STATE_ID)
        assert len(durable) == 1
        assert durable[0].event_id == "random-event-in-current-group-0"


def test_legacy_retry_with_explicit_event_id_remains_strict(tmp_path: Path) -> None:
    """An explicit event identity cannot alias a different durable legacy ID."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    store = MockPayloadStore()
    reason_ref = store.store(b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}')
    _insert_legacy_routing_group(
        db_url,
        group_id="caller-stable-strict-group",
        event_prefix="legacy-durable-event",
        edge_ids=(EDGE_ID,),
        reason_hash=stable_hash(REASON),
        reason_ref=reason_ref,
    )

    with LandscapeDB.from_url(db_url, create_tables=False) as reopened:
        factory = RecorderFactory(reopened, payload_store=store)
        with pytest.raises(AuditIntegrityError, match="durable event differs"):
            factory.execution.record_routing_event(
                STATE_ID,
                EDGE_ID,
                RoutingMode.MOVE,
                reason=REASON,
                member_token=leader_token_for(reopened, RUN_ID).membership,
                event_id="explicit-different-event-id",
                routing_group_id="caller-stable-strict-group",
            )
        durable = factory.query.get_routing_events(STATE_ID)
        assert len(durable) == 1
        assert durable[0].event_id == "legacy-durable-event-0"


def test_legacy_multi_default_retry_returns_random_id_group(tmp_path: Path) -> None:
    """A pre-change fork is retried without appending deterministic IDs."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    store = MockPayloadStore()
    reason_ref = store.store(b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}')
    _insert_legacy_routing_group(
        db_url,
        group_id="legacy-random-multi-group",
        event_prefix="legacy-random-multi-event",
        edge_ids=(EDGE_ID, EDGE_B_ID),
        reason_hash=stable_hash(REASON),
        reason_ref=reason_ref,
    )

    with LandscapeDB.from_url(db_url, create_tables=False) as reopened:
        factory = RecorderFactory(reopened, payload_store=store)
        retried = factory.execution.record_routing_events(
            STATE_ID,
            [
                RoutingSpec(edge_id=EDGE_ID, mode=RoutingMode.MOVE),
                RoutingSpec(edge_id=EDGE_B_ID, mode=RoutingMode.MOVE),
            ],
            reason=REASON,
            member_token=leader_token_for(reopened, RUN_ID).membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_token_for(reopened, RUN_ID).membership, token_id=TOKEN_ID, node_id=GATE_ID
            ),
        )
        assert [event.event_id for event in retried] == ["legacy-random-multi-event-0", "legacy-random-multi-event-1"]
        assert {event.routing_group_id for event in retried} == {"legacy-random-multi-group"}
        assert factory.query.get_routing_events(STATE_ID) == retried


def test_multiple_legacy_groups_fail_closed_without_append(tmp_path: Path) -> None:
    """Ambiguous pre-change decision groups cannot be guessed or merged."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    store = MockPayloadStore()
    reason_ref = store.store(b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}')
    for index, edge_id in enumerate((EDGE_ID, EDGE_B_ID)):
        _insert_legacy_routing_group(
            db_url,
            group_id=f"legacy-ambiguous-group-{index}",
            event_prefix=f"legacy-ambiguous-event-{index}",
            edge_ids=(edge_id,),
            reason_hash=stable_hash(REASON),
            reason_ref=reason_ref,
        )

    with LandscapeDB.from_url(db_url, create_tables=False) as reopened:
        factory = RecorderFactory(reopened, payload_store=store)
        with pytest.raises(AuditIntegrityError, match="multiple durable routing groups"):
            factory.execution.record_routing_event(
                STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(reopened, RUN_ID).membership
            )
        assert len(factory.query.get_routing_events(STATE_ID)) == 2


def test_mismatched_legacy_reason_ref_is_rejected_without_append(tmp_path: Path) -> None:
    """Store-first retry never bypasses a dangling legacy explanation ref."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)
    store = MockPayloadStore()
    _insert_legacy_routing_group(
        db_url,
        group_id="legacy-dangling-group",
        event_prefix="legacy-dangling-event",
        edge_ids=(EDGE_ID,),
        reason_hash=stable_hash(REASON),
        reason_ref="f" * 64,
    )

    with LandscapeDB.from_url(db_url, create_tables=False) as reopened:
        factory = RecorderFactory(reopened, payload_store=store)
        with pytest.raises(AuditIntegrityError, match="durable event differs"):
            factory.execution.record_routing_event(
                STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(reopened, RUN_ID).membership
            )
        durable = factory.query.get_routing_events(STATE_ID)
        assert len(durable) == 1
        assert durable[0].event_id == "legacy-dangling-event-0"
        assert durable[0].reason_ref == "f" * 64


def test_journal_captures_final_reason_ref_on_insert_without_update(tmp_path: Path) -> None:
    """Backup journal sees one self-contained event write, never a repair UPDATE."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    journal_path = tmp_path / "journal.jsonl"
    payload_dir = tmp_path / "payloads"
    _seed_routing_state(db_url, payload_dir)

    with LandscapeDB.from_url(
        db_url,
        create_tables=False,
        dump_to_jsonl=True,
        dump_to_jsonl_path=str(journal_path),
    ) as db:
        factory = RecorderFactory(db, payload_store=_resume(db, payload_dir))
        event = factory.execution.record_routing_event(
            STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(db, RUN_ID).membership
        )

    records = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
    routing_writes = [record for record in records if "ROUTING_EVENTS" in record["statement"].upper()]
    assert len(routing_writes) == 1
    assert routing_writes[0]["statement"].lstrip().upper().startswith("INSERT INTO ROUTING_EVENTS")
    assert not any(record["statement"].lstrip().upper().startswith("UPDATE ROUTING_EVENTS") for record in records)
    assert event.reason_ref is not None
    assert event.reason_ref in json.dumps(routing_writes[0]["parameters"])


def test_sqlite_backup_restore_preserves_exported_reason_and_retry_identity(tmp_path: Path) -> None:
    """A real database+payload restore preserves exact evidence and idempotency."""
    source_db_path = tmp_path / "source.db"
    source_payload_dir = tmp_path / "source-payloads"
    db_url = f"sqlite:///{source_db_path}"
    _seed_routing_state(db_url, source_payload_dir)
    backup_path = tmp_path / "audit.backup.db"
    restored_payload_dir = tmp_path / "restored-payloads"

    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        factory = RecorderFactory(db, payload_store=_resume(db, source_payload_dir))
        event = factory.execution.record_routing_event(
            STATE_ID,
            EDGE_ID,
            RoutingMode.MOVE,
            reason=REASON,
            member_token=leader_token_for(db, RUN_ID).membership,
        )
        # A retry needs a live seat. Capture the matching DB and root before
        # closing that seat, then compare exports after both runs finish.
        with sqlite3.connect(source_db_path) as source, sqlite3.connect(backup_path) as backup:
            source.backup(backup)
        shutil.copytree(source_payload_dir, restored_payload_dir)
        _close_routed_token(factory, leader_coordination_token(factory, RUN_ID).membership)
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(RecorderFactory(db), RUN_ID))
        source_export = [
            record
            for record in LandscapeExporter(db, compartment_id="test-compartment").export_run(RUN_ID)
            if record["record_type"] == "routing_event"
        ]

    restored_db_path = tmp_path / "restored.db"
    shutil.copy2(backup_path, restored_db_path)

    with LandscapeDB.from_url(f"sqlite:///{restored_db_path}", create_tables=False) as restored_db:
        restored_store = _resume(restored_db, restored_payload_dir)
        restored = RecorderFactory(restored_db, payload_store=restored_store)
        assert event.reason_ref is not None
        assert _reason_sites(restored_store) == {
            (stable_hash((RUN_ID, "routing_events", event.event_id)) + stable_hash("reason_ref"), event.reason_ref)
        }
        assert restored_store.retrieve(event.reason_ref) == b'{"condition":"row[\'route\'] == \'accepted\'","result":"true"}'

        retried = restored.execution.record_routing_event(
            STATE_ID,
            EDGE_ID,
            RoutingMode.MOVE,
            reason=REASON,
            member_token=leader_token_for(restored_db, RUN_ID).membership,
        )
        assert retried.event_id == event.event_id
        assert retried.reason_ref == event.reason_ref
        with restored_db.read_only_connection() as conn:
            assert len(conn.execute(select(routing_events_table)).all()) == 1
        leader = leader_coordination_token(restored, RUN_ID)
        _close_routed_token(restored, leader.membership)
        restored.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader)
        restored_export = [
            record
            for record in LandscapeExporter(restored_db, compartment_id="test-compartment").export_run(RUN_ID)
            if record["record_type"] == "routing_event"
        ]
        assert restored_export == source_export


def test_without_payload_store_records_hash_only(tmp_path: Path) -> None:
    """No payload backend is represented honestly as hash-only evidence."""
    db_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_routing_state(db_url)

    with LandscapeDB.from_url(db_url, create_tables=False) as db:
        event = RecorderFactory(db).execution.record_routing_event(
            STATE_ID, EDGE_ID, RoutingMode.MOVE, reason=REASON, member_token=leader_token_for(db, RUN_ID).membership
        )
        assert event.reason_hash == stable_hash(REASON)
        assert event.reason_ref is None
