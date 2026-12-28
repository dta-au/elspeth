from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select

from elspeth.contracts import Call, CallStatus, CallType, Determinism, NodeType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    payload_uses_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import leader_coordination_token

_RUN = "run-calls"


@dataclass(frozen=True)
class _Run:
    db: LandscapeDB
    store: RunPayloadStore
    factory: RecorderFactory
    token: CoordinationToken
    operation_id: str
    journal: Path


@contextmanager
def _run(url: str, root: Path, *, alternate: bool = False, journal: bool = True, pdf: bool = False) -> Iterator[_Run]:
    journal_path = root / "journal.jsonl"
    with LandscapeDB.from_url(
        url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.2,
        dump_to_jsonl=journal,
        dump_to_jsonl_path=str(journal_path),
        dump_to_jsonl_include_payloads=journal,
        dump_to_jsonl_payload_base_path=str(root / ("alternate" if alternate else "payloads")),
        dump_to_jsonl_fail_on_error=True,
    ) as db:
        context = RunPayloadContext.stage(db, root=root / "payloads", run_id=_RUN)
        setup = RecorderFactory(db)
        setup.run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            run_id=_RUN,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
            leader_worker_id=mint_worker_id(_RUN),
            payload_admission=context.admission,
        )
        token = leader_coordination_token(setup, _RUN)
        graph = ExecutionGraph()
        graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="loader")
        if pdf:
            graph.add_node(
                "read",
                node_type=NodeType.TRANSFORM,
                plugin_name="pdf_rasterize",
                config={"page_number_field": "n", "page_blob_ref_field": "output"},
            )
            graph.add_edge("source", "read", label="continue")
        else:
            graph.add_node("transform", node_type=NodeType.TRANSFORM, plugin_name="transform")
            graph.add_edge("source", "transform", label="continue")
        store = context.activate(token=token, dependencies=PayloadDependencyPlan.from_graph(graph))
        setup.data_flow.register_node(
            plugin_name="loader",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source",
            determinism=Determinism.IO_READ,
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            coordination_token=token,
        )
        factory = RecorderFactory(db, payload_store=store)
        operation = factory.execution.begin_operation("source", "source_load", coordination_token=token)
        yield _Run(db, store, factory, token, operation.operation_id, journal_path)


_REQUEST = b'{"prompt":1}'


_RESPONSE = b'{"answer":2}'


def _existing_request(run: _Run) -> str:
    # A separate writer owns the original membership. This call must adopt the digest.
    producer = RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token)
    return producer.store(_REQUEST)


def recorded_call(run: _Run) -> Call:
    call = run.factory.execution.record_operation_call(
        run.operation_id,
        CallType.LLM,
        CallStatus.SUCCESS,
        RawCallPayload({"prompt": 1}),
        RawCallPayload({"answer": 2}),
        call_index=0,
        coordination_token=run.token,
    )
    prefix = stable_hash((run.store.run_id, "calls", call.call_id))
    expected = {
        (run.store.binding.namespace, "RUN", run.store.run_id, "CONTENT", prefix + stable_hash(field), sha256(data).hexdigest())
        for field, data in (("request_ref", _REQUEST), ("response_ref", _RESPONSE))
    }
    u = payload_uses_table.c
    with run.db.read_only_connection() as conn:
        actual = conn.execute(
            select(payload_uses_table).where(u.owner_kind == "RUN", u.owner_id == run.store.run_id, u.site.startswith(prefix))
        )
        assert set(actual.tuples()) == expected
    return call
