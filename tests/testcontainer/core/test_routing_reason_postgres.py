"""PostgreSQL contention proofs for atomic routing decisions and reasons."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, select
from tests.fixtures.base_classes import create_observed_contract
from tests.fixtures.landscape import leader_coordination_token
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts import NodeType, PipelineRow, RoutingEvent, RoutingMode, RoutingSpec
from elspeth.contracts.advisory_locks import ELSPETH_ROUTING_GROUP_LOCK_CLASSID
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, ConfigGateReason
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import routing_events_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.runtime import RunPayloadStore

pytestmark = pytest.mark.testcontainer

_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


def _reason_sites(store: RunPayloadStore) -> set[tuple[str, str]]:
    from tests.helpers.payload_writes import owner_uses

    return {
        (site, digest) for _, _, _, _, site, digest in owner_uses(store.db, "RUN", store.run_id) if site.endswith(stable_hash("reason_ref"))
    }


def _admit_peer(store: RunPayloadStore) -> WorkerMembershipToken:
    return RunCoordinationRepository(store.db.engine).admit_follower(
        run_id=store.run_id,
        worker_id=f"{store.run_id}-peer",
        config_hash=stable_hash({}),
        window_seconds=60,
        payload_binding=store.binding,
    )


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        yield postgres_url


@pytest.fixture(scope="module")
def payload_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Share one registered root with this module's disposable Landscape."""
    return tmp_path_factory.mktemp("routing")


def _store(db: LandscapeDB, root: Path, suffix: str) -> RunPayloadStore:
    graph = ExecutionGraph()
    for plugin, node_type in (("source", NodeType.SOURCE), ("gate", NodeType.GATE), ("sink", NodeType.SINK)):
        graph.add_node(f"{plugin}-{suffix}", node_type=node_type, plugin_name=plugin)
    graph.add_edge(f"source-{suffix}", f"gate-{suffix}", label="continue")
    for label in ("accepted", "rejected"):
        graph.add_edge(f"gate-{suffix}", f"sink-{suffix}", label=label)
    store = active_run_payload(db, root, f"routing-reason-{suffix}")
    return replace(store, dependencies=PayloadDependencyPlan.from_graph(graph))


def _peer(db: LandscapeDB, store: RunPayloadStore, peer: WorkerMembershipToken) -> RecorderFactory:
    """Record as the run's second worker, over ``db``.

    The workers of a run are separate processes, and each opens the Landscape
    itself. Writers over one ``LandscapeDB`` also share its staged payloads.
    With the same reason, the second one then registers what the first one
    staged, waits for that worker's membership row, and reaches the routing
    group only after the first one has released it.
    """
    writer = member_payload_store(db, binding=store.binding, member_token=peer, dependencies=store.dependencies)
    return RecorderFactory(db, payload_store=writer)


def _seed_routing_state(factory: RecorderFactory, *, suffix: str) -> tuple[str, str, str]:
    run_id = f"routing-reason-{suffix}"
    source_id = f"source-{suffix}"
    gate_id = f"gate-{suffix}"
    sink_id = f"sink-{suffix}"
    state_id = f"state-{suffix}"
    coordination_token = leader_coordination_token(factory, run_id)
    factory.data_flow.register_node(
        coordination_token=coordination_token,
        plugin_name="source",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id=source_id,
        schema_config=_SCHEMA,
    )
    factory.data_flow.register_node(
        coordination_token=coordination_token,
        plugin_name="gate",
        node_type=NodeType.GATE,
        plugin_version="1.0",
        config={},
        node_id=gate_id,
        schema_config=_SCHEMA,
    )
    factory.data_flow.register_node(
        coordination_token=coordination_token,
        plugin_name="sink",
        node_type=NodeType.SINK,
        plugin_version="1.0",
        config={},
        node_id=sink_id,
        schema_config=_SCHEMA,
    )
    edge_ids: list[str] = []
    for label in ("accepted", "rejected"):
        edge_ids.append(
            factory.data_flow.register_edge(
                coordination_token=coordination_token,
                from_node_id=gate_id,
                to_node_id=sink_id,
                label=label,
                mode=RoutingMode.MOVE,
                edge_id=f"edge-{label}-{suffix}",
            ).edge_id
        )
    _row, token = factory.data_flow.create_row_with_token(
        source_id,
        0,
        {"route": "accepted"},
        row_id=f"row-{suffix}",
        source_row_index=0,
        ingest_sequence=0,
        token_id=f"token-{suffix}",
        coordination_token=coordination_token,
    )
    factory.execution.begin_node_state(
        token.token_id,
        gate_id,
        0,
        {"route": "accepted"},
        state_id=state_id,
        member_token=coordination_token.membership,
    )
    return state_id, edge_ids[0], edge_ids[1]


def _seed_additional_state(factory: RecorderFactory, *, suffix: str) -> str:
    """Add another state in an existing seeded run for PK-collision proof."""
    run_id = f"routing-reason-{suffix}"
    coordination_token = leader_coordination_token(factory, run_id)
    _row, token = factory.data_flow.create_row_with_token(
        f"source-{suffix}",
        1,
        {"route": "accepted"},
        row_id=f"row-{suffix}-second",
        source_row_index=1,
        ingest_sequence=1,
        token_id=f"token-{suffix}-second",
        coordination_token=coordination_token,
    )
    return factory.execution.begin_node_state(
        token.token_id,
        f"gate-{suffix}",
        0,
        {"route": "accepted"},
        state_id=f"state-{suffix}-second",
        member_token=coordination_token.membership,
    ).state_id


def _physical_connection(conn: Any) -> tuple[int, int]:
    driver_connection = conn.connection.driver_connection
    return id(driver_connection), int(driver_connection.info.backend_pid)


def _assert_server_blocked(db: LandscapeDB, physical: dict[str, tuple[int, int]], *, winner_thread: str) -> None:
    assert len(physical) == 2
    winner_pid = physical[winner_thread][1]
    loser_pid = next(pid for name, (_identity, pid) in physical.items() if name != winner_thread)
    assert winner_pid != loser_pid
    with db.read_only_connection() as conn:
        for _ in range(200):
            waits_on = conn.exec_driver_sql(
                "SELECT wait_event_type, wait_event FROM pg_stat_activity WHERE pid = %s AND %s = ANY(pg_blocking_pids(pid))",
                (loser_pid, winner_pid),
            ).one_or_none()
            if waits_on is not None:
                break
            threading.Event().wait(0.01)
    assert waits_on is not None, "PostgreSQL did not report the contender waiting on routing authority"
    assert tuple(waits_on) == ("Lock", "advisory")


def _takes_group_authority(statement: str, parameters: Any) -> bool:
    """Other owners take advisory locks too, so the reserved class ID is part of the match."""
    return "PG_ADVISORY_XACT_LOCK" in statement.upper() and parameters[0] == ELSPETH_ROUTING_GROUP_LOCK_CLASSID


type _Hooks = tuple[tuple[Engine, ...], Any, Any]


def _install_group_authority_pause(
    *dbs: LandscapeDB,
    winner_thread: str,
) -> tuple[threading.Event, threading.Event, threading.Event, threading.Event, dict[str, tuple[int, int]], _Hooks]:
    winner_has_authority = threading.Event()
    loser_reached_lock = threading.Event()
    loser_has_authority = threading.Event()
    release_winner = threading.Event()
    physical: dict[str, tuple[int, int]] = {}
    lock = threading.Lock()

    def synchronize(conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        if _takes_group_authority(statement, parameters):
            thread_name = threading.current_thread().name
            with lock:
                physical.setdefault(thread_name, _physical_connection(conn))
            if thread_name != winner_thread:
                loser_reached_lock.set()

    def pause_winner(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        thread_name = threading.current_thread().name
        if not _takes_group_authority(statement, parameters):
            return
        if thread_name != winner_thread:
            loser_has_authority.set()
        elif not winner_has_authority.is_set():
            winner_has_authority.set()
            if not release_winner.wait(timeout=30):
                raise TimeoutError("test did not release PostgreSQL routing authority")

    engines = tuple(db.engine for db in dbs)
    for engine in engines:
        event.listen(engine, "before_cursor_execute", synchronize)
        event.listen(engine, "after_cursor_execute", pause_winner)
    return (
        winner_has_authority,
        loser_reached_lock,
        loser_has_authority,
        release_winner,
        physical,
        (engines, synchronize, pause_winner),
    )


def _remove_group_authority_pause(hooks: _Hooks) -> None:
    engines, synchronize, pause_winner = hooks
    for engine in engines:
        event.remove(engine, "before_cursor_execute", synchronize)
        event.remove(engine, "after_cursor_execute", pause_winner)


@pytest.mark.timeout(120)
def test_postgres_identical_writers_return_one_exact_event(postgres_url: str, payload_root: Path) -> None:
    """Distinct PostgreSQL backends converge through ON CONFLICT readback."""
    db = LandscapeDB.from_url(postgres_url)
    store_a = _store(db, payload_root, "identical")
    first = RecorderFactory(db, payload_store=store_a)
    state_id, edge_id, _ = _seed_routing_state(first, suffix="identical")
    member_token = leader_coordination_token(first, "routing-reason-identical").membership
    peer_token = _admit_peer(store_a)
    peer_db = LandscapeDB.from_url(postgres_url)
    second = _peer(peer_db, store_a, peer_token)
    reason: ConfigGateReason = {"condition": "route == accepted", "result": "true"}
    winner_has_authority, loser_reached_lock, _loser_has_authority, release_winner, physical, hooks = _install_group_authority_pause(
        db,
        peer_db,
        winner_thread="routing-first",
    )
    outcomes: dict[str, RoutingEvent | BaseException] = {}
    outcomes_lock = threading.Lock()

    def worker(name: str, factory: RecorderFactory) -> None:
        try:
            result: RoutingEvent | BaseException = factory.execution.record_routing_event(
                state_id, edge_id, RoutingMode.MOVE, reason=reason, member_token=member_token if name == "first" else peer_token
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            result = exc
        with outcomes_lock:
            outcomes[name] = result

    threads = [
        threading.Thread(target=worker, name="routing-first", args=("first", first)),
        threading.Thread(target=worker, name="routing-second", args=("second", second)),
    ]
    try:
        threads[0].start()
        assert winner_has_authority.wait(timeout=10)
        threads[1].start()
        assert loser_reached_lock.wait(timeout=10)
        _assert_server_blocked(db, physical, winner_thread="routing-first")
        release_winner.set()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive()

        assert set(outcomes) == {"first", "second"}
        assert all(isinstance(result, RoutingEvent) for result in outcomes.values())
        first_event = outcomes["first"]
        second_event = outcomes["second"]
        assert isinstance(first_event, RoutingEvent)
        assert isinstance(second_event, RoutingEvent)
        assert first_event == second_event
        assert set(physical) == {"routing-first", "routing-second"}
        first_connection, second_connection = physical.values()
        assert first_connection[0] != second_connection[0]
        assert first_connection[1] != second_connection[1]

        durable = first.query.get_routing_events(state_id)
        assert durable == [first_event]
        assert first_event.reason_hash == stable_hash(reason)
        assert first_event.reason_ref == first_event.reason_hash
        assert _reason_sites(store_a) == {
            (stable_hash((store_a.run_id, "routing_events", first_event.event_id)) + stable_hash("reason_ref"), stable_hash(reason))
        }
        assert store_a.retrieve(first_event.reason_ref) == canonical_json(reason).encode("utf-8")
    finally:
        release_winner.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=30)
        _remove_group_authority_pause(hooks)
        peer_db.close()
        db.close()


@pytest.mark.timeout(120)
def test_postgres_divergent_contender_fails_closed_without_mixed_group(postgres_url: str, payload_root: Path) -> None:
    """One divergent contender loses without adding or mutating a route."""
    db = LandscapeDB.from_url(postgres_url)
    store_a = _store(db, payload_root, "divergent")
    first = RecorderFactory(db, payload_store=store_a)
    state_id, accepted_edge, rejected_edge = _seed_routing_state(first, suffix="divergent")
    member_token = leader_coordination_token(first, "routing-reason-divergent").membership
    peer_token = _admit_peer(store_a)
    second = _peer(db, store_a, peer_token)
    accepted_reason: ConfigGateReason = {"condition": "route == accepted", "result": "true"}
    rejected_reason: ConfigGateReason = {"condition": "route == rejected", "result": "true"}
    winner_has_authority, loser_reached_lock, _loser_has_authority, release_winner, physical, hooks = _install_group_authority_pause(
        db,
        winner_thread="routing-accepted",
    )
    outcomes: dict[str, RoutingEvent | BaseException] = {}
    outcomes_lock = threading.Lock()

    def worker(name: str, factory: RecorderFactory, edge_id: str, reason: ConfigGateReason) -> None:
        try:
            result: RoutingEvent | BaseException = factory.execution.record_routing_event(
                state_id, edge_id, RoutingMode.MOVE, reason=reason, member_token=member_token if name == "accepted" else peer_token
            )
        except BaseException as exc:
            result = exc
        with outcomes_lock:
            outcomes[name] = result

    threads = [
        threading.Thread(
            target=worker,
            name="routing-accepted",
            args=("accepted", first, accepted_edge, accepted_reason),
        ),
        threading.Thread(
            target=worker,
            name="routing-rejected",
            args=("rejected", second, rejected_edge, rejected_reason),
        ),
    ]
    try:
        threads[0].start()
        assert winner_has_authority.wait(timeout=10)
        threads[1].start()
        assert loser_reached_lock.wait(timeout=10)
        _assert_server_blocked(db, physical, winner_thread="routing-accepted")
        release_winner.set()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive()

        winners = [result for result in outcomes.values() if isinstance(result, RoutingEvent)]
        losers = [result for result in outcomes.values() if isinstance(result, AuditIntegrityError)]
        assert len(winners) == 1
        assert len(losers) == 1
        assert "durable event differs" in str(losers[0])
        assert set(physical) == {"routing-accepted", "routing-rejected"}
        first_connection, second_connection = physical.values()
        assert first_connection[0] != second_connection[0]
        assert first_connection[1] != second_connection[1]

        durable = first.query.get_routing_events(state_id)
        assert durable == winners
        assert len({event.routing_group_id for event in durable}) == 1
        winner = winners[0]
        expected_reason = accepted_reason if winner.edge_id == accepted_edge else rejected_reason
        assert winner.reason_hash == stable_hash(expected_reason)
        assert winner.reason_ref == winner.reason_hash
        assert _reason_sites(store_a) == {
            (stable_hash((store_a.run_id, "routing_events", winner.event_id)) + stable_hash("reason_ref"), stable_hash(expected_reason))
        }
        assert store_a.retrieve(winner.reason_ref) == canonical_json(expected_reason).encode()
        assert not store_a.exists(stable_hash(rejected_reason if winner.edge_id == accepted_edge else accepted_reason))
    finally:
        release_winner.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=30)
        _remove_group_authority_pause(hooks)
        db.close()


@pytest.mark.parametrize("winner_kind", ["single", "group"])
@pytest.mark.timeout(120)
def test_postgres_single_group_race_has_one_complete_winner(
    postgres_url: str,
    payload_root: Path,
    winner_kind: str,
) -> None:
    """Parent-row authority prevents partial extension in either lock order."""
    suffix = f"cardinality-{winner_kind}"
    db = LandscapeDB.from_url(postgres_url)
    store = _store(db, payload_root, suffix)
    first = RecorderFactory(db, payload_store=store)
    state_id, accepted_edge, rejected_edge = _seed_routing_state(first, suffix=suffix)
    member_token = leader_coordination_token(first, f"routing-reason-{suffix}").membership
    peer_token = _admit_peer(store)
    peer_db = LandscapeDB.from_url(postgres_url)
    second = _peer(peer_db, store, peer_token)
    data = {"route": "accepted"}
    work_item = first.scheduler.enqueue_ready_claimed(
        member_token=member_token,
        token_id=f"token-{suffix}",
        row_id=f"row-{suffix}",
        node_id=f"gate-{suffix}",
        step_index=0,
        ingest_sequence=0,
        row_payload_json=first.scheduler.serialize_row_payload(PipelineRow(data, create_observed_contract(data))),
        lease_owner=member_token.worker_id,
        lease_seconds=60,
    )
    loser_kind = "group" if winner_kind == "single" else "single"
    winner_thread_name = f"routing-{winner_kind}"
    winner_has_authority, loser_reached_lock, _loser_has_authority, release_winner, physical, hooks = _install_group_authority_pause(
        db,
        peer_db,
        winner_thread=winner_thread_name,
    )
    outcomes: dict[str, list[RoutingEvent] | BaseException] = {}
    outcomes_lock = threading.Lock()

    def worker(name: str, factory: RecorderFactory) -> None:
        try:
            if name == "single":
                result: list[RoutingEvent] | BaseException = [
                    factory.execution.record_routing_event(
                        state_id,
                        accepted_edge,
                        RoutingMode.MOVE,
                        reason={"condition": "route chosen", "result": "true"},
                        member_token=peer_token,
                    )
                ]
            else:
                result = factory.execution.record_routing_events(
                    state_id,
                    [
                        RoutingSpec(edge_id=accepted_edge, mode=RoutingMode.MOVE),
                        RoutingSpec(edge_id=rejected_edge, mode=RoutingMode.MOVE),
                    ],
                    reason={"condition": "route chosen", "result": "true"},
                    member_token=member_token,
                    work_item=work_item,
                )
        except BaseException as exc:
            result = exc
        with outcomes_lock:
            outcomes[name] = result

    recorders = {"group": first, "single": second}
    threads = [
        threading.Thread(target=worker, name=winner_thread_name, args=(winner_kind, recorders[winner_kind])),
        threading.Thread(target=worker, name=f"routing-{loser_kind}", args=(loser_kind, recorders[loser_kind])),
    ]
    try:
        threads[0].start()
        assert winner_has_authority.wait(timeout=10)
        threads[1].start()
        assert loser_reached_lock.wait(timeout=10)
        _assert_server_blocked(db, physical, winner_thread=winner_thread_name)
        release_winner.set()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive()

        assert isinstance(outcomes[winner_kind], list)
        assert isinstance(outcomes[loser_kind], AuditIntegrityError)
        assert len(outcomes[winner_kind]) == (1 if winner_kind == "single" else 2)  # type: ignore[arg-type]
        assert set(physical) == {winner_thread_name, f"routing-{loser_kind}"}
        connection_a, connection_b = physical.values()
        assert connection_a[0] != connection_b[0]
        assert connection_a[1] != connection_b[1]
        durable = first.query.get_routing_events(state_id)
        assert _reason_sites(store) == {
            (stable_hash((store.run_id, "routing_events", e.event_id)) + stable_hash("reason_ref"), e.reason_hash) for e in durable
        }
        assert len(durable) == (1 if winner_kind == "single" else 2)
        assert len({event.routing_group_id for event in durable}) == 1
    finally:
        release_winner.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=30)
        _remove_group_authority_pause(hooks)
        peer_db.close()
        db.close()


@pytest.mark.timeout(120)
def test_postgres_cross_state_shared_group_has_one_durable_owner(
    postgres_url: str,
    payload_root: Path,
) -> None:
    """Different states cannot commit disjoint ordinals into one absent group."""
    db = LandscapeDB.from_url(postgres_url)
    store = _store(db, payload_root, "cross-state-group")
    first = RecorderFactory(db, payload_store=store)
    first_state, edge_id, _ = _seed_routing_state(first, suffix="cross-state-group")
    member_token = leader_coordination_token(first, "routing-reason-cross-state-group").membership
    peer_token = _admit_peer(store)
    peer_db = LandscapeDB.from_url(postgres_url)
    second = _peer(peer_db, store, peer_token)
    second_state = _seed_additional_state(first, suffix="cross-state-group")
    routing_group_id = "caller-shared-cross-state-group"
    winner_has_authority, loser_reached_lock, loser_has_authority, release_winner, physical, hooks = _install_group_authority_pause(
        db,
        peer_db,
        winner_thread="routing-state-first",
    )
    outcomes: dict[str, RoutingEvent | BaseException] = {}
    outcomes_lock = threading.Lock()

    def worker(name: str, factory: RecorderFactory, state_id: str, ordinal: int) -> None:
        try:
            result: RoutingEvent | BaseException = factory.execution.record_routing_event(
                state_id,
                edge_id,
                RoutingMode.MOVE,
                reason={"condition": "shared group", "result": "true"},
                event_id=f"cross-state-event-{ordinal}",
                routing_group_id=routing_group_id,
                ordinal=ordinal,
                member_token=member_token if name == "first" else peer_token,
            )
        except BaseException as exc:
            result = exc
        with outcomes_lock:
            outcomes[name] = result

    threads = [
        threading.Thread(target=worker, name="routing-state-first", args=("first", first, first_state, 0)),
        threading.Thread(target=worker, name="routing-state-second", args=("second", second, second_state, 1)),
    ]
    try:
        threads[0].start()
        assert winner_has_authority.wait(timeout=10)
        threads[1].start()
        assert loser_reached_lock.wait(timeout=10)
        _assert_server_blocked(db, physical, winner_thread="routing-state-first")
        with outcomes_lock:
            assert "second" not in outcomes
        assert threads[1].is_alive()
        assert not loser_has_authority.is_set()
        assert set(physical) == {"routing-state-first", "routing-state-second"}
        connection_a, connection_b = physical.values()
        assert connection_a[0] != connection_b[0]
        assert connection_a[1] != connection_b[1]

        release_winner.set()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive()

        assert isinstance(outcomes["first"], RoutingEvent)
        assert isinstance(outcomes["second"], AuditIntegrityError)
        assert "mixed state ownership" in str(outcomes["second"])
        assert loser_has_authority.is_set()

        with db.connection() as conn:
            durable = list(
                conn.execute(
                    select(
                        routing_events_table.c.event_id,
                        routing_events_table.c.state_id,
                        routing_events_table.c.ordinal,
                    ).where(routing_events_table.c.routing_group_id == routing_group_id)
                ).fetchall()
            )
        assert len(durable) == 1
        assert len({str(row.state_id) for row in durable}) == 1
        assert durable[0].event_id == outcomes["first"].event_id
        assert _reason_sites(store) == {
            (stable_hash((store.run_id, "routing_events", durable[0].event_id)) + stable_hash("reason_ref"), outcomes["first"].reason_hash)
        }
    finally:
        release_winner.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=30)
        _remove_group_authority_pause(hooks)
        peer_db.close()
        db.close()


@pytest.mark.timeout(120)
def test_postgres_unrelated_event_id_collision_remains_landscape_record_error(
    postgres_url: str,
    payload_root: Path,
) -> None:
    """Natural-key retry handling must not swallow primary-key violations."""
    db = LandscapeDB.from_url(postgres_url)
    store = _store(db, payload_root, "event-pk")
    factory = RecorderFactory(db, payload_store=store)
    first_state, edge_id, _ = _seed_routing_state(factory, suffix="event-pk")
    member_token = leader_coordination_token(factory, "routing-reason-event-pk").membership
    second_state = _seed_additional_state(factory, suffix="event-pk")
    factory.execution.record_routing_event(
        first_state,
        edge_id,
        RoutingMode.MOVE,
        reason={"condition": "first", "result": "true"},
        event_id="supplied-event-id-collision",
        routing_group_id="supplied-first-group",
        member_token=member_token,
    )

    try:
        with pytest.raises(LandscapeRecordError, match="database rejected audit write: IntegrityError"):
            factory.execution.record_routing_event(
                second_state,
                edge_id,
                RoutingMode.MOVE,
                reason={"condition": "second", "result": "true"},
                event_id="supplied-event-id-collision",
                routing_group_id="supplied-second-group",
                member_token=member_token,
            )
        assert factory.query.get_routing_events(second_state) == []
    finally:
        db.close()


@pytest.mark.timeout(120)
def test_postgres_foreign_key_violation_remains_landscape_record_error(
    postgres_url: str,
    payload_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Natural-key retry handling must not swallow foreign-key violations."""
    db = LandscapeDB.from_url(postgres_url)
    factory = RecorderFactory(db, payload_store=_store(db, payload_root, "event-fk"))
    state_id, edge_id, _ = _seed_routing_state(factory, suffix="event-fk")
    member_token = leader_coordination_token(factory, "routing-reason-event-fk").membership
    original_values = factory.execution.node_states._routing_event_values

    def values_with_missing_edge(routing_event: RoutingEvent, *, run_id: str) -> dict[str, object]:
        values = original_values(routing_event, run_id=run_id)
        values["edge_id"] = "missing-edge-injected-after-validation"
        return values

    monkeypatch.setattr(factory.execution.node_states, "_routing_event_values", values_with_missing_edge)
    try:
        with pytest.raises(LandscapeRecordError, match="database rejected audit write: IntegrityError"):
            factory.execution.record_routing_event(
                state_id, edge_id, RoutingMode.MOVE, reason={"condition": "foreign key", "result": "true"}, member_token=member_token
            )
        assert factory.query.get_routing_events(state_id) == []
    finally:
        db.close()
