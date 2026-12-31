"""Real fenced routing and node-completion payload publication."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select

from elspeth.contracts import Determinism, NodeStateStatus, NodeType, RoutingMode, RoutingSpec
from elspeth.contracts.audit import NodeAttempt, TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, ConfigGateReason, TransformSuccessReason
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.node_states import serialize_completion_metadata
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_member_transaction
from elspeth.core.landscape.schema import (
    node_states_table,
    routing_events_table,
)
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import for_member
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.replay_payload_store import collect_source_payload_refs
from tests.fixtures.landscape import make_factory, make_recorder_with_run, register_test_node
from tests.fixtures.run_payload_admission import finish_run, promoted, staged
from tests.helpers.payload_writes import owner_uses
from tests.unit.core.landscape.test_quarantine_ingest import _Harness, _ingest

_REASON: ConfigGateReason = {"condition": "x", "result": "true"}
_BYTES = b'{"condition":"x","result":"true"}'
_REF = sha256(_BYTES).hexdigest()


@pytest.fixture
def node_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'nodes.db'}"


@dataclass(frozen=True)
class _Run:
    store: RunPayloadStore
    factory: RecorderFactory
    leader: CoordinationToken
    graph: ExecutionGraph

    def fresh(self) -> RunPayloadStore:
        return RunPayloadStore.resume(self.store.db, binding=self.store.binding, token=self.leader, dependencies=self.store.dependencies)

    def begin(self, node: str) -> str:
        self.factory.data_flow.create_row_with_token(
            "source", 0, {"x": 1}, row_id="row", token_id="token", source_row_index=0, ingest_sequence=0, coordination_token=self.leader
        )
        return self.factory.execution.begin_node_state("token", node, 1, {"x": 1}, member_token=self.leader.membership).state_id

    def roles(self) -> set[tuple[str, str]]:
        source = stable_hash((self.store.run_id, "rows", "row"))
        with self.store.db.read_only_connection() as conn:
            from elspeth.core.landscape.schema import rows_table

            sources = {source, *(stable_hash((self.store.run_id, "rows", row)) for row in conn.scalars(select(rows_table.c.row_id)))}
        return {
            (site, ref)
            for _, _, _, purpose, site, ref in owner_uses(self.store.db, "RUN", self.store.run_id)
            if purpose == "CONTENT" and site and site[:64] not in sources
        }

    def site(self, table: str, key: str, role: str) -> str:
        return stable_hash((self.store.run_id, table, key)) + stable_hash(role)


class NodePublicationCases:
    @pytest.fixture
    def run(self, node_url: str, tmp_path: Path) -> Iterator[_Run]:
        # The SQLite coordination repository independently verifies connection pragmas during setup.
        with LandscapeDB.from_url(node_url, pool_size=2 if node_url.startswith("sqlite") else 1, max_overflow=0, pool_timeout=0.2) as db:
            nodes = (
                ("source", NodeType.SOURCE, "csv"),
                ("gate", NodeType.GATE, "route"),
                ("blob", NodeType.TRANSFORM, "blob_fetch"),
                ("web", NodeType.TRANSFORM, "web_scrape"),
                ("plain", NodeType.TRANSFORM, "identity"),
                ("sink_bad", NodeType.SINK, "json"),
            )
            graph = ExecutionGraph()
            for name, kind, plugin in nodes:
                graph.add_node(name, node_type=kind, plugin_name=plugin)
            graph.add_edge("source", "gate", label="continue")
            graph.add_edge("source", "sink_bad", label="__quarantine__", mode=RoutingMode.DIVERT)
            graph.add_edge("gate", "plain", label="left", mode=RoutingMode.COPY)
            graph.add_edge("gate", "sink_bad", label="right", mode=RoutingMode.COPY)
            stage = staged(db, tmp_path)
            leader = promoted(stage)
            store = stage.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(graph))
            factory = make_factory(db, payload_store=store)
            for name, kind, plugin in nodes:
                factory.data_flow.register_node(
                    plugin,
                    kind,
                    "1.0",
                    {},
                    node_id=name,
                    determinism=Determinism.IO_READ if name in ("blob", "web") else Determinism.DETERMINISTIC,
                    schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                    coordination_token=leader,
                )
            for edge, dest in (("left", "plain"), ("right", "sink_bad")):
                factory.data_flow.register_edge("gate", dest, edge, RoutingMode.COPY, edge_id=edge, coordination_token=leader)
            yield _Run(store, factory, leader, graph)

    @pytest.mark.parametrize("chosen_keys", [False, True])
    def test_route_publishes_one_owner_and_cold_retry_keeps_original_site(self, run: _Run, chosen_keys: bool) -> None:
        state = run.begin("gate")
        event = run.factory.execution.record_routing_event(
            state,
            "left",
            RoutingMode.COPY,
            _REASON,
            member_token=run.leader.membership,
            event_id="chosen-event" if chosen_keys else None,
            routing_group_id="chosen-group" if chosen_keys else None,
        )
        assert event.reason_ref == _REF
        original = run.roles()
        assert original == {(run.site("routing_events", event.event_id, "reason_ref"), _REF)}
        replay = make_factory(run.store.db, payload_store=run.fresh()).execution
        retry = replay.record_routing_event(state, "left", RoutingMode.COPY, _REASON, member_token=run.leader.membership)
        assert retry == event
        assert run.roles() == original

    def test_supplied_reason_is_adopted_by_current_writer(self, run: _Run) -> None:
        state = run.begin("gate")
        assert run.fresh().store(_BYTES) == _REF
        writer = for_member(run.store, member_token=run.leader.membership)
        event = make_factory(run.store.db, payload_store=writer).execution.record_routing_event(
            state, "left", RoutingMode.COPY, _REASON, member_token=run.leader.membership, reason_ref=_REF
        )
        assert run.roles() == {(run.site("routing_events", event.event_id, "reason_ref"), _REF)}
        assert writer.retrieve(_REF) == _BYTES

    def test_existing_event_missing_publication_is_not_repaired_by_a_retry(self, run: _Run) -> None:
        state = run.begin("gate")
        repo = run.factory.execution.node_states
        prepared = repo.prepare_routing_event(state, "left", RoutingMode.COPY, _REASON, owner="test", member_token=run.leader.membership)
        with run.store.db.write_connection() as conn:
            conn.execute(routing_events_table.insert().values(**repo._routing_event_values(prepared.event, run_id=run.store.run_id)))
        with pytest.raises(AuditIntegrityError, match="site"):
            repo.record_routing_event(state, "left", RoutingMode.COPY, _REASON, member_token=run.leader.membership)
        assert not run.roles()

    @pytest.mark.parametrize("node", ["gate", "blob"])
    def test_publication_failure_rolls_back_owner(self, run: _Run, node: str) -> None:
        state = run.begin(node)
        value = run.fresh().store(_BYTES)

        def fail_after_publication(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if statement.lstrip().lower().startswith("insert into payload_uses"):
                raise RuntimeError("injected association failure")

        sql_event.listen(run.store.db.engine, "after_cursor_execute", fail_after_publication)
        try:
            with pytest.raises(RuntimeError, match="injected association failure"):
                if node == "gate":
                    run.factory.execution.record_routing_event(state, "left", RoutingMode.COPY, _REASON, member_token=run.leader.membership)
                else:
                    run.factory.execution.complete_node_state(
                        state,
                        NodeStateStatus.COMPLETED,
                        member_token=run.leader.membership,
                        output_data={},
                        duration_ms=1.0,
                        success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": value}},
                    )
        finally:
            sql_event.remove(run.store.db.engine, "after_cursor_execute", fail_after_publication)
        with run.store.db.read_only_connection() as conn:
            assert conn.scalar(select(node_states_table.c.status)) == NodeStateStatus.OPEN
            assert conn.scalar(select(routing_events_table.c.event_id)) is None
        assert not run.roles()

    def test_preparation_refuses_nested_before_another_checkout(self, run: _Run) -> None:
        state = run.begin("gate")
        with run.store.db.write_connection(), pytest.raises(NestedAcquisitionError):
            run.factory.execution.record_routing_event(state, "left", RoutingMode.COPY, _REASON, member_token=run.leader.membership)
        assert not run.roles()

    def test_fork_keeps_one_site_per_event(self, run: _Run) -> None:
        state = run.begin("gate")
        member = run.leader.membership
        scheduler = run.factory.scheduler
        item = scheduler.enqueue_ready_claimed(
            member_token=member,
            token_id="token",
            row_id="row",
            node_id="gate",
            step_index=1,
            ingest_sequence=0,
            row_payload_json=scheduler.serialize_row_payload(
                PipelineRow({"x": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
            ),
            lease_owner=member.worker_id,
            lease_seconds=60,
        )
        events = run.factory.execution.record_routing_events(
            state,
            [RoutingSpec(edge_id=edge, mode=RoutingMode.COPY) for edge in ("left", "right")],
            _REASON,
            member_token=member,
            work_item=item,
        )
        assert len(events) == 2
        assert run.roles() == {(run.site("routing_events", e.event_id, "reason_ref"), _REF) for e in events}

    def test_new_quarantine_state_publishes_its_divert_reason(self, run: _Run) -> None:
        edge = run.factory.data_flow.register_edge(
            "source", "sink_bad", "__quarantine__", RoutingMode.DIVERT, coordination_token=run.leader
        )
        _ingest(_Harness(run.store.db, run.factory, run.leader, edge.edge_id), {"x": 1})
        with run.store.db.read_only_connection() as conn:
            route = conn.execute(select(routing_events_table)).one()
        assert run.roles() == {(run.site("routing_events", route.event_id, "reason_ref"), route.reason_ref)}

    @pytest.mark.parametrize(
        ("node", "field", "location"),
        [
            ("blob", "fetch_payload_hash", '["fetch","blob","fetch_payload_hash",null]'),
            ("web", "fetch_response_processed_hash", '["processed","web","fetch_response_processed_hash",null]'),
        ],
    )
    @pytest.mark.parametrize("serialized", [False, True])
    def test_completion_publishes_the_typed_fetch_output(self, run: _Run, node: str, field: str, location: str, serialized: bool) -> None:
        state = run.begin(node)
        ref = run.fresh().store(b"fetch result")
        reason: TransformSuccessReason = {"action": "enriched", "metadata": {field: ref, "fetch_request_hash": "0" * 64}}
        metadata = serialize_completion_metadata(success_reason=reason, context_after=None)
        writer = for_member(run.store, member_token=run.leader.membership)
        finished = make_factory(run.store.db, payload_store=writer).execution.complete_node_state(
            state,
            NodeStateStatus.COMPLETED,
            member_token=run.leader.membership,
            output_data={"ok": True},
            duration_ms=1.0,
            success_reason=None if serialized else reason,
            serialized_metadata=metadata if serialized else None,
        )
        assert finished.success_reason_json == metadata.success_reason_json
        assert run.roles() == {(run.site("node_states", state, location), ref)}
        assert writer.retrieve(ref) == b"fetch result"

    def test_replay_rejects_exchanged_fetch_metadata_before_reading_either_blob(self, run: _Run, tmp_path: Path) -> None:
        from unittest.mock import patch

        member = run.leader.membership
        refs = [run.store.store(payload) for payload in (b"first", b"second")]
        states = []
        for index, ref in enumerate(refs):
            _, token = run.factory.data_flow.create_row_with_token(
                "source", index, {"x": index}, source_row_index=index, ingest_sequence=index, coordination_token=run.leader
            )
            state = run.factory.execution.begin_node_state(token.token_id, "blob", 1, {"x": index}, member_token=member)
            states.append(
                run.factory.execution.complete_node_state(
                    state.state_id,
                    NodeStateStatus.COMPLETED,
                    member_token=member,
                    output_data={"ok": True},
                    duration_ms=1.0,
                    success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": ref, "fetch_request_hash": "0" * 64}},
                )
            )
            run.factory.data_flow.record_token_outcome_leader(
                TokenRef(token_id=token.token_id, run_id=run.leader.run_id),
                TerminalOutcome.SUCCESS,
                TerminalPath.DEFAULT_FLOW,
                sink_name="sink_bad",
                coordination_token=run.leader,
            )
        origin = run.store.run_id
        finish_run(run.store)
        replay = staged(run.store.db, tmp_path, run_id="replay", source_run_id=origin).store
        reader = make_factory(run.store.db, payload_store=replay)
        accepted = collect_source_payload_refs(reader, origin, source_store=replay, graph=run.graph)
        assert accepted.input_refs == accepted.output_refs == frozenset(refs)
        with run.store.db.write_connection() as conn:
            for target, other in zip(states, reversed(states), strict=True):
                assert (
                    conn.execute(
                        node_states_table.update()
                        .where(node_states_table.c.state_id == target.state_id)
                        .values(success_reason_json=other.success_reason_json)
                    ).rowcount
                    == 1
                )
        with patch.object(RunPayloadStore, "retrieve", autospec=True, side_effect=RunPayloadStore.retrieve) as reads:
            with pytest.raises(AuditIntegrityError, match="site"):
                collect_source_payload_refs(reader, origin, source_store=replay, graph=run.graph)
            assert not {call.args[1] for call in reads.call_args_list}.intersection(refs)

    def test_lookalike_metadata_on_unrelated_node_has_no_payload_meaning(self, run: _Run) -> None:
        state = run.begin("plain")
        run.factory.execution.complete_node_state(
            state,
            NodeStateStatus.COMPLETED,
            member_token=run.leader.membership,
            duration_ms=1.0,
            output_data={},
            success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": "ordinary"}},
        )
        assert not run.roles()

    @pytest.mark.parametrize("immediate", [False, True])
    def test_invalid_output_is_refused_before_a_payload_acquisition(self, run: _Run, immediate: bool) -> None:
        state = run.begin("blob")
        ref = run.fresh().store(_BYTES)
        reason: TransformSuccessReason = {"action": "enriched", "metadata": {"fetch_payload_hash": ref}}
        before = owner_uses(run.store.db, "RUN", run.store.run_id)
        assert (run.store.binding.namespace, "RUN", run.store.run_id, "CONTENT", "", ref) in before
        with pytest.raises(ValueError):
            if immediate:
                run.factory.execution.record_completed_node_state(
                    "token",
                    "blob",
                    2,
                    {},
                    {"bad": float("nan")},
                    1.0,
                    coordination_token=run.leader,
                    success_reason=reason,
                    attempt=NodeAttempt(number=1, claim_first=0),
                )
            else:
                run.factory.execution.complete_node_state(
                    state,
                    NodeStateStatus.COMPLETED,
                    member_token=run.leader.membership,
                    output_data={"bad": float("nan")},
                    duration_ms=1.0,
                    success_reason=reason,
                )
        assert owner_uses(run.store.db, "RUN", run.store.run_id) == before
        assert not run.roles()

    def test_immediate_completion_publishes_the_actual_fetch_state(self, run: _Run) -> None:
        run.begin("gate")
        ref = run.fresh().store(_BYTES)
        state = run.factory.execution.record_completed_node_state(
            "token",
            "blob",
            2,
            {},
            {},
            1.0,
            coordination_token=run.leader,
            success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": ref}},
        )
        assert run.roles() == {(run.site("node_states", state.state_id, '["fetch","blob","fetch_payload_hash",null]'), ref)}

    def test_composed_source_renews_its_leader_fence_outside_the_savepoint(self, run: _Run) -> None:
        run.begin("gate")
        ref = run.fresh().store(_BYTES)
        repo = run.factory.execution
        with run.store.db.write_connection() as conn:
            source = repo.record_completed_node_state_on(
                conn,
                "token",
                "source",
                0,
                {"x": 1},
                {"x": 1},
                1.0,
                coordination_token=run.leader,
            )
            with pytest.raises(AuditIntegrityError, match="prepared fetch evidence"):
                repo.record_completed_node_state_on(
                    conn,
                    "token",
                    "blob",
                    2,
                    {},
                    {},
                    1.0,
                    coordination_token=run.leader,
                    success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": ref}},
                )
        with run.store.db.read_only_connection() as conn:
            assert conn.execute(
                select(node_states_table.c.state_id).where(node_states_table.c.status == NodeStateStatus.COMPLETED)
            ).scalars().all() == [source.state_id]
        assert not run.roles()

    def test_wrong_compiled_fetch_producer_cannot_change_the_recorded_role(self, run: _Run) -> None:
        state = run.begin("blob")
        ref = run.fresh().store(_BYTES)
        graph = ExecutionGraph()
        graph.add_node("blob", node_type=NodeType.TRANSFORM, plugin_name="web_scrape")
        wrong = replace(run.store, dependencies=PayloadDependencyPlan.from_graph(graph))
        with pytest.raises(AuditIntegrityError):
            make_factory(run.store.db, payload_store=wrong).execution.complete_node_state(
                state,
                NodeStateStatus.COMPLETED,
                member_token=run.leader.membership,
                output_data={},
                duration_ms=1.0,
                success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": ref, "fetch_response_processed_hash": ref}},
            )
        assert not run.roles()

    def test_composed_fetch_without_prepared_evidence_cannot_leave_a_completed_owner(self, run: _Run) -> None:
        state = run.begin("blob")
        ref = run.fresh().store(_BYTES)
        with fenced_member_transaction(run.store.db.engine, member_token=run.leader.membership, verb="test") as conn:
            with pytest.raises(AuditIntegrityError):
                run.factory.execution.node_states.complete_node_state_on(
                    state,
                    NodeStateStatus.COMPLETED,
                    conn=conn,
                    run_id=run.store.run_id,
                    output_data={},
                    duration_ms=1.0,
                    success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": ref}},
                )
            assert conn.scalar(select(node_states_table.c.status)) == NodeStateStatus.OPEN
        with run.store.db.read_only_connection() as conn:
            assert conn.scalar(select(node_states_table.c.status)) == NodeStateStatus.OPEN
        assert not run.roles()

    @pytest.mark.parametrize("reason", [None, {"action": "enriched", "metadata": {"fetch_payload_hash": "ordinary"}}])
    def test_missing_or_invalid_fetch_ref_never_completes(self, run: _Run, reason: TransformSuccessReason | None) -> None:
        state = run.begin("blob")
        with pytest.raises(AuditIntegrityError):
            run.factory.execution.complete_node_state(
                state,
                NodeStateStatus.COMPLETED,
                member_token=run.leader.membership,
                duration_ms=1.0,
                output_data={},
                success_reason=reason,
            )
        with run.store.db.read_only_connection() as conn:
            assert conn.scalar(select(node_states_table.c.status)) == NodeStateStatus.OPEN
        assert not run.roles()

    @pytest.mark.parametrize("node", ["blob", "plain"])
    @pytest.mark.parametrize("remembered", [False, True])
    def test_a_closed_state_is_refused_by_name(self, run: _Run, node: str, remembered: bool) -> None:
        """Whether or not the node is read before the transaction, the transaction names the closed state."""
        state = run.begin(node)
        ref = run.fresh().store(b"fetch result")
        reason: TransformSuccessReason = {"action": "enriched", "metadata": {"fetch_payload_hash": ref, "fetch_request_hash": "0" * 64}}

        def complete() -> None:
            run.factory.execution.complete_node_state(
                state,
                NodeStateStatus.COMPLETED,
                member_token=run.leader.membership,
                duration_ms=1.0,
                output_data={},
                success_reason=reason,
            )

        complete()
        before = run.roles()
        if remembered:
            run.factory.execution.node_states._fetches_in_run = (run.store.run_id, False)
        with pytest.raises(
            LandscapeRecordError, match=f"Cannot complete node state {state}: current status 'completed' is already terminal"
        ):
            complete()
        assert run.roles() == before

    def test_a_run_taken_for_one_without_fetches_still_never_completes_a_fetch_without_evidence(self, run: _Run) -> None:
        state = run.begin("blob")
        ref = run.fresh().store(b"fetch result")
        run.factory.execution.node_states._fetches_in_run = (run.store.run_id, False)
        with pytest.raises(AuditIntegrityError, match="lacks its exact prepared fetch evidence"):
            run.factory.execution.complete_node_state(
                state,
                NodeStateStatus.COMPLETED,
                member_token=run.leader.membership,
                duration_ms=1.0,
                output_data={},
                success_reason={"action": "enriched", "metadata": {"fetch_payload_hash": ref}},
            )
        with run.store.db.read_only_connection() as conn:
            assert conn.scalar(select(node_states_table.c.status)) == NodeStateStatus.OPEN
        assert not run.roles()

    def test_wrong_writer_is_refused_before_it_can_materialize_reason(self, run: _Run, tmp_path: Path) -> None:
        state = run.begin("gate")
        raw = FilesystemPayloadStore(tmp_path / "unbound")
        with pytest.raises(AuditIntegrityError):
            make_factory(run.store.db, payload_store=raw).execution.record_routing_event(
                state, "left", RoutingMode.COPY, _REASON, member_token=run.leader.membership
            )
        assert not raw.exists(_REF)
        with run.store.db.read_only_connection() as conn:
            assert conn.scalar(select(routing_events_table.c.event_id)) is None


class TestNodePublication(NodePublicationCases):
    """SQLite owner and publication atomicity."""


@pytest.mark.parametrize("fetches", (False, True), ids=("without_fetch_nodes", "with_a_fetch_node"))
def test_a_run_is_asked_for_its_fetch_nodes_once(fetches: bool) -> None:
    setup = make_recorder_with_run()
    if fetches:
        register_test_node(setup.factory.data_flow, setup.run_id, "blob", plugin_name="blob_fetch")
    states = setup.factory.execution.node_states
    with patch.object(states._ops, "execute_fetchone", wraps=states._ops.execute_fetchone) as reads:
        for index in range(3):
            setup.factory.data_flow.create_row_with_token(
                setup.source_node_id,
                index,
                {"x": index},
                row_id=f"row-{index}",
                token_id=f"token-{index}",
                source_row_index=index,
                ingest_sequence=index,
                coordination_token=setup.coordination_token,
            )
            member = setup.coordination_token.membership
            state = setup.factory.execution.begin_node_state(f"token-{index}", setup.source_node_id, 0, {"x": index}, member_token=member)
            reads.reset_mock()
            setup.factory.execution.complete_node_state(
                state.state_id,
                NodeStateStatus.COMPLETED,
                member_token=member,
                duration_ms=1.0,
                output_data={},
                success_reason={"action": "enriched"},
            )
            # In a run with such a node, each completion also reads its own state and node.
            assert reads.call_count == (index == 0) + fetches
