"""Caller-owned containers must not change prepared publication or read decisions."""

from collections.abc import Mapping, MutableMapping
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import cast

import pytest

from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.payload_dependencies import DependencyKind, PayloadDependency
from elspeth.contracts.sink_effects import SinkEffectMember
from elspeth.contracts.types import CollectorName, NodeID
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.result_payloads import SinkPayloads
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan, _Projection
from tests.fixtures.run_payload_admission import promoted, staged
from tests.helpers.payload_writes import owner_uses
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_request


def _assert_read_only[K, V](mapping: Mapping[K, V]) -> None:
    key, value = next(iter(mapping.items()))
    with pytest.raises(TypeError):
        cast(MutableMapping[K, V], mapping)[key] = value


def test_plan_detaches_nodes_barriers_and_collectors() -> None:
    nodes = {"input": _Projection((), (), {}, {}, None, None)}
    barriers = {"merge": "input"}
    collectors = {CollectorName("parts"): NodeID("input")}
    steps = {NodeID("input"): 1}
    plan = PayloadDependencyPlan(MappingProxyType(nodes), barriers, collectors, steps)
    steps.clear()
    assert plan.producer_at(1) == "input"
    _assert_read_only(plan._steps)
    nodes.clear()
    barriers["merge"] = "other"
    collectors.clear()
    assert plan.source_dependencies("input").entries == ()
    assert plan.barrier_node_id("merge") == "input"
    assert plan.barrier_node_id(collector_barrier_key("parts", "group")) == "input"
    _assert_read_only(plan._nodes)
    _assert_read_only(plan._barriers)
    _assert_read_only(plan._collectors)


def test_projection_detaches_route_and_source_maps_but_preserves_dependencies() -> None:
    dependency = PayloadDependency("a" * 64, "input", "blobs.payload_ref", DependencyKind.SOURCE, 0)
    sources = {"blob": dependency}
    routes = {"out": ()}
    projection = _Projection((), (), routes, MappingProxyType(sources), None, None)
    plan = PayloadDependencyPlan({"input": projection}, {}, {}, {})
    sources.clear()
    routes.clear()
    row = {"blob_id": "blob", "blob_ref": "a" * 64}
    assert plan.classify(row, node_id="input", route_label="out").entries[0] is dependency
    assert projection.source is not None
    _assert_read_only(projection.source)
    _assert_read_only(projection.routes)


def test_duplicate_sink_members_keep_their_frozen_rows(tmp_path: Path) -> None:
    digest = sha256(b"{}").hexdigest()
    row: dict[str, int] = {}
    members = tuple(SinkEffectMember(i, f"token-{i}", f"row-{i}", i, "[]", sha256(b"[]").hexdigest(), digest, row) for i in range(2))
    row["changed"] = 1
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        context = staged(db, tmp_path)
        token = promoted(context)
        store = context.activate(token=token)
        request = _pipeline_request(context.run_id, "sink", members)
        acquired = SinkPayloads.acquire(db, store, token, request, existing=frozenset())
        assert acquired is not None
        assert acquired.digests == frozenset({digest}) and acquired.supplied == ()
        assert [member.row for member in request.members] == [{}, {}]
        assert (store.binding.root / digest[:2] / digest).read_bytes() == b"{}"
        assert not owner_uses(db, "RUN", store.run_id)


def test_detached_call_and_output_evidence() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract

    values = {"nested": [1]}
    call = RawCallPayload(values)
    output = PipelineRow(values, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    values["nested"].append(2)
    assert call.to_dict() == {"nested": [1]}
    assert tuple(output["nested"]) == (1,)
