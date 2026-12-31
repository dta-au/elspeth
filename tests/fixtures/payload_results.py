from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from elspeth.contracts import (
    AggregationResultMember,
    AggregationResultReceipt,
    BatchStatus,
    Determinism,
    NodeType,
    OutputMode,
    TriggerType,
)
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import AggregationMemberAction
from elspeth.contracts.node_state_context import AggregationFlushContext
from elspeth.contracts.payload_identity import PayloadAssociation
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.sink_effects import (
    SinkEffectMember,
    SinkEffectMemberCandidate,
)
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.data_flow.outcomes import record_buffered_outcome_guarded
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.batches import add_batch_member_guarded
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import make_factory
from tests.fixtures.run_payload_admission import promoted, staged
from tests.helpers.payload_writes import expected_sites

_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)


_BATCH = "batch-1"


@dataclass(frozen=True)
class _Writer:
    db: LandscapeDB
    factory: RecorderFactory
    store: RunPayloadStore
    leader: CoordinationToken

    def resume(self) -> RecorderFactory:
        fresh = RunPayloadStore.resume(self.db, binding=self.store.binding, token=self.leader, dependencies=self.store.dependencies)
        return make_factory(self.db, payload_store=fresh)

    def sink_members(self, *, count: int = 2, same_payload: bool = False) -> tuple[SinkEffectMember, ...]:
        candidates = []
        for i in range(count):
            data = {"ordinal": 0 if same_payload else i}
            if i >= 2:
                self.factory.data_flow.create_row_with_token(
                    "source",
                    i,
                    {"source": i},
                    row_id=f"row-{i}",
                    token_id=f"tok-{i}",
                    source_row_index=i,
                    ingest_sequence=i,
                    coordination_token=self.leader,
                )
            self.factory.execution.begin_node_state(
                f"tok-{i}",
                "sink",
                3,
                data,
                state_id=f"sink-{i}",
                member_token=self.leader.membership,
            )
            candidates.append(SinkEffectMemberCandidate(token_id=f"tok-{i}", row=data))
        return resolve_sink_effect_members(self.factory, candidates)

    def expected_sink_uses(self, effect_id: str, digests: Sequence[str]) -> set[tuple[str, str, str, str, str, str]]:
        return {
            use
            for ordinal, digest in enumerate(digests)
            for use in expected_sites(
                self.store, "sink_effect_members", canonical_json((effect_id, ordinal)), (PayloadAssociation("payload_hash", digest, True),)
            )
        }

    def expected_outputs(self, refs: Sequence[str], blob_ref: str) -> set[tuple[str, str, str, str, str, str]]:
        reader = canonical_json(["scalar", "reader", "blob_ref", None])
        return {
            use
            for ordinal, ref in enumerate(refs)
            for use in expected_sites(
                self.store,
                "aggregation_result_outputs",
                canonical_json((_BATCH, ordinal)),
                (PayloadAssociation("token_data_ref", ref, True), PayloadAssociation(reader, blob_ref, True)),
            )
        }

    def start_batch(self) -> None:
        execution = self.factory.execution
        execution.begin_node_state("tok-0", "aggregate", 1, {"value": 1}, state_id="flush", member_token=self.leader.membership)
        execution.create_batch("aggregate", batch_id=_BATCH, coordination_token=self.leader)
        with fenced_leader_transaction(self.db.engine, token=self.leader, window_seconds=300, verb="test_result_membership") as conn:
            for i in range(2):
                add_batch_member_guarded(conn, batch_id=_BATCH, token_id=f"tok-{i}", ordinal=i, expected_run_id=self.leader.run_id)
                record_buffered_outcome_guarded(
                    conn, run_id=self.leader.run_id, token_id=f"tok-{i}", batch_id=_BATCH, recorded_at=datetime.now(UTC)
                )
        execution.update_batch_status(_BATCH, BatchStatus.EXECUTING, state_id="flush", coordination_token=self.leader)

    def complete(self, factory: RecorderFactory, ref: str) -> AggregationResultReceipt:
        rows = tuple(PipelineRow({"blob_ref": ref, "ordinal": i}, _CONTRACT) for i in range(2))
        return factory.execution.complete_aggregation_result(
            batch_id=_BATCH,
            aggregation_node_id="aggregate",
            state_id="flush",
            coordination_token=self.leader,
            trigger_type=TriggerType.END_OF_SOURCE,
            output_mode=OutputMode.TRANSFORM,
            output_rows=rows,
            output_shape="multi",
            output_hash=stable_hash([row.to_dict() for row in rows]),
            members=tuple(
                AggregationResultMember(
                    member_ref=TokenRef(token_id=f"tok-{i}", run_id=self.leader.run_id),
                    action=AggregationMemberAction.CONSUME_BATCH,
                    error_hash=None,
                )
                for i in range(2)
            ),
            expansion_parent_token_id="tok-0",
            duration_ms=1.0,
            success_reason_json=None,
            context_after=AggregationFlushContext(
                trigger_type=TriggerType.END_OF_SOURCE.value,
                buffer_size=2,
                batch_id=_BATCH,
                flush_index=1,
                rows_seen_total=2,
                row_start=1,
                row_end=2,
                is_end_of_source=True,
            ),
        )


@pytest.fixture(name="writer")
def result_writer(ledger_db: LandscapeDB, tmp_path: Path) -> _Writer:
    graph = ExecutionGraph()
    nodes = (
        ("source", NodeType.SOURCE, "csv"),
        ("aggregate", NodeType.AGGREGATION, "count_agg"),
        ("reader", NodeType.TRANSFORM, "blob_text_expand"),
        ("sink", NodeType.SINK, "json"),
    )
    for name, kind, plugin in nodes:
        graph.add_node(name, node_type=kind, plugin_name=plugin, config={"blob_ref_field": "blob_ref"} if name == "reader" else {})
    for source, target in (("source", "aggregate"), ("aggregate", "reader"), ("reader", "sink")):
        graph.add_edge(source, target, label="continue")
    context = staged(ledger_db, tmp_path)
    leader = promoted(context)
    store = context.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(graph))
    factory = make_factory(ledger_db, payload_store=store)
    for name, kind, plugin in nodes:
        factory.data_flow.register_node(
            plugin,
            kind,
            "1.0",
            {},
            node_id=name,
            determinism=Determinism.DETERMINISTIC,
            schema_config=_SCHEMA,
            coordination_token=leader,
        )
    ref = store.store(b"source")
    for i in range(2):
        factory.data_flow.create_row_with_token(
            "source",
            i,
            {"blob_ref": ref, "source": i},
            row_id=f"row-{i}",
            token_id=f"tok-{i}",
            source_row_index=i,
            ingest_sequence=i,
            coordination_token=leader,
        )
    return _Writer(ledger_db, factory, store, leader)
