"""Per-member prepare-time diversion for the vector index sinks, through the engine.

The sink-effect coordinator runs each sink against a real Landscape: an invalid
member must divert individually during preparation while valid siblings are
written, and a group with no valid member must finalize without writing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.sink_effects import (
    SinkEffectFinalizationMember,
    SinkEffectMemberCandidate,
    SinkEffectPipelineMembersInput,
    SinkEffectState,
)
from elspeth.core.landscape.execution.sink_effect_identity import (
    compute_pipeline_effect_identity,
    resolve_sink_effect_members,
)
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionRequest
from elspeth.plugins.sinks.local_vector_index_sink import LocalVectorIndexSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token, leader_token_for, make_factory, make_landscape_db, register_test_node
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_request
from tests.unit.plugins.sinks.test_azure_ai_search_index_sink import FakeIndex, _pinned_dns, _sink

__all__ = ["_pinned_dns"]  # the Azure fake pins DNS through this autouse fixture

# (sink, plugin name, ids the target now holds)
SinkUnderTest = tuple[Any, str, Callable[[], set[str]]]


def _local_index_sink(tmp_path: Path) -> Iterator[SinkUnderTest]:
    pytest.importorskip("sqlite_vec")
    config = {
        "collection": "diverting-members",
        "persist_directory": str(tmp_path / "store"),
        "embedding": {"provider": "hashing", "dimensions": 64},
        "field_mapping": {"id_field": "doc_id", "content_field": "body", "metadata_fields": ["topic"]},
        "schema": {"mode": "observed"},
    }
    sink = inject_write_failure(LocalVectorIndexSink(config))
    sink.on_start(make_context())
    yield sink, "sqlite_vec_index", lambda: _stored_local_ids(sink)
    sink.close()


def _stored_local_ids(sink: LocalVectorIndexSink) -> set[str]:
    store = sink._require_store()
    return {doc_id for doc_id in ("d0", "d1", "d2", "d3") if store.retrieve(doc_id) is not None}


def _azure_index_sink(tmp_path: Path) -> Iterator[SinkUnderTest]:
    del tmp_path
    index = FakeIndex()
    config = {"field_mapping": {"id_field": "doc_id", "content_field": "body", "metadata_fields": ["topic"]}, "field_title": None}
    yield _sink(index, **config), "azure_ai_search_index", lambda: set(index.documents)


@pytest.fixture(params=[_local_index_sink, _azure_index_sink], ids=["sqlite_vec_index", "azure_ai_search_index"])
def sink_under_test(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[SinkUnderTest]:
    yield from request.param(tmp_path)


def _build_request(
    factory: Any, run_id: str, source_id: str, sink_id: str, plugin: str, rows: list[dict[str, Any]]
) -> SinkEffectExecutionRequest:
    candidates: list[SinkEffectMemberCandidate] = []
    for ordinal, payload in enumerate(rows):
        _row, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id=source_id,
            row_index=ordinal,
            data=payload,
            source_row_index=ordinal,
            ingest_sequence=ordinal,
        )
        factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=sink_id,
            member_token=leader_coordination_token(factory, run_id).membership,
            step_index=0,
            input_data=payload,
        )
        candidates.append(SinkEffectMemberCandidate(token_id=token.token_id, row=payload))
    members = resolve_sink_effect_members(factory, candidates)
    reservation = _pipeline_request(run_id, sink_id, members)
    identity = compute_pipeline_effect_identity(
        run_id=run_id,
        sink_node_id=sink_id,
        role=reservation.role,
        sink_config={"name": plugin},
        target_config={"collection": "diverting-members"},
        members=tuple(replace(member, member_effect_id=None) for member in members),
    )
    return SinkEffectExecutionRequest(
        reservation=reservation,
        effect_input=SinkEffectPipelineMembersInput(identity.members, identity.members, len(identity.members)),
        finalization_members=tuple(
            SinkEffectFinalizationMember(
                ordinal=member.ordinal,
                output_data=dict(member.row),
                duration_ms=0,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name=plugin,
            )
            for member in identity.members
        ),
    )


def _execute(sink_under_test: SinkUnderTest, rows: list[dict[str, Any]]) -> tuple[Any, list[Any]]:
    sink, plugin, _stored = sink_under_test
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source_id = register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        sink_id = register_test_node(factory.data_flow, run.run_id, "sink", node_type=NodeType.SINK, plugin_name=plugin)
        request = _build_request(factory, run.run_id, source_id, sink_id, plugin, rows)
        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="worker-a",
            lease_ttl=timedelta(minutes=5),
            coordination_token=leader_token_for(db, run.run_id),
        ).execute(request, sink)
        return result, list(factory.execution.sink_effects.get_members(result.effect.effect_id))
    finally:
        db.close()


def test_invalid_member_diverts_during_preparation_while_valid_siblings_are_written(sink_under_test: SinkUnderTest) -> None:
    sink, _plugin, stored = sink_under_test
    rows: list[dict[str, Any]] = [
        {"doc_id": "d0", "body": "refunds take ten working days", "topic": "billing"},
        {"doc_id": "d1", "body": 123, "topic": "billing"},  # non-string content
        {"doc_id": "d2", "body": "passwords rotate quarterly", "topic": {"nested": True}},  # non-scalar metadata
        {"doc_id": "d3", "body": "invoices are issued monthly", "topic": "billing"},
    ]
    result, members = _execute(sink_under_test, rows)

    assert result.effect.state is SinkEffectState.FINALIZED
    assert stored() == {"d0", "d3"}
    assert [member.prepared_disposition for member in members] == ["accepted", "diverted", "diverted", "accepted"]
    assert all(member.member_state is SinkEffectState.FINALIZED for member in members)
    assert members[1].reason_hash is not None
    assert members[2].reason_hash is not None
    assert {item.row_index for item in sink._get_diversions()} == {1, 2}


def test_a_group_with_no_valid_member_finalizes_without_writing(sink_under_test: SinkUnderTest) -> None:
    _sink_obj, _plugin, stored = sink_under_test
    rows: list[dict[str, Any]] = [
        {"doc_id": "d0", "body": 1, "topic": "billing"},
        {"doc_id": 5, "body": "refunds take ten working days", "topic": "billing"},
    ]
    result, members = _execute(sink_under_test, rows)

    assert result.effect.state is SinkEffectState.FINALIZED
    assert stored() == set()
    assert [member.prepared_disposition for member in members] == ["diverted", "diverted"]
