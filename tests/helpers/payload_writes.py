"""Owner writes with expected uses derived from the test's inputs."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from sqlalchemy import Connection, select

from elspeth.contracts import Determinism, NodeType
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.payload_identity import PayloadAssociation
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import make_factory
from tests.fixtures.run_payload_admission import _RUN, promoted, staged


def _leader(db: LandscapeDB, tmp_path: Path, *, run_id: str = _RUN) -> tuple[RunPayloadStore, CoordinationToken]:
    context = staged(db, tmp_path, run_id=run_id)
    token = promoted(context)
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    return context.activate(token=token, dependencies=PayloadDependencyPlan.from_graph(graph)), token


@contextmanager
def _leading(store: RunPayloadStore, token: CoordinationToken) -> Iterator[Connection]:
    with fenced_leader_transaction(store.db.engine, token=token, window_seconds=300, verb="payload_test") as conn:
        yield conn


@contextmanager
def _another_process(db: LandscapeDB) -> Iterator[LandscapeDB]:
    """A second engine on the same database shares nothing in memory with the first, as another process would."""
    with LandscapeDB.from_url(db.engine.url.render_as_string(hide_password=False), create_tables=False) as other:
        yield other


def owner_uses(db: LandscapeDB, kind: str, owner_id: str) -> set[tuple[str, str, str, str, str, str]]:
    u = payload_uses_table.c
    with db.read_only_connection() as conn:
        rows = conn.execute(select(payload_uses_table).where(u.owner_kind == kind, u.owner_id == owner_id))
        return {(r.namespace, r.owner_kind, r.owner_id, r.purpose, r.site, r.digest) for r in rows}


def expected_sites(
    store: RunPayloadStore, table: str, key: str, roles: Iterable[PayloadAssociation]
) -> set[tuple[str, str, str, str, str, str]]:
    """Admission retains criticality. A site identifies the accepted field or exact nested occurrence."""
    prefix = stable_hash((store.run_id, table, key))
    return {(store.binding.namespace, "RUN", store.run_id, "CONTENT", prefix + stable_hash(role.field_name), role.sha256) for role in roles}


def _source(writer: RunPayloadStore, determinism: Determinism = Determinism.IO_READ) -> None:
    token = writer.authority.token
    assert token is not None
    make_factory(writer.db, payload_store=writer).data_flow.register_node(
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source",
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        determinism=determinism,
        coordination_token=token,
    )


def _row(store: RunPayloadStore, name: str, data: dict[str, object], *, index: int = 0) -> str:
    token = store.authority.token
    assert token is not None
    row, _ = make_factory(store.db, payload_store=store).data_flow.create_row_with_token(
        "source", index, data, row_id=name, source_row_index=index, ingest_sequence=index, coordination_token=token
    )
    assert row.source_data_ref == stable_hash(data)
    return row.source_data_ref


def source_snapshot(store: RunPayloadStore, data: bytes) -> tuple[str, tuple[PayloadAssociation, ...]]:
    """Write an actual operation with three independently named fields."""
    leader = store.authority.token
    assert leader is not None
    repo = make_factory(store.db, payload_store=store).execution
    inputs = {"source_plugin": "csv", "snapshot_for_resume": True}
    operation = repo.begin_operation("source", "source_load", coordination_token=leader, input_data=inputs)
    child = sha256(data).hexdigest()
    assert store.for_operation(operation.operation_id).store(data) == child
    output = {"source_snapshot_version": 3, "source_snapshot_ref": child}
    repo.complete_operation(operation.operation_id, "completed", coordination_token=leader, output_data=output, duration_ms=1)
    roles = (
        PayloadAssociation("input_data_ref", stable_hash(inputs), False),
        PayloadAssociation("output_data_ref", stable_hash(output), True),
        PayloadAssociation("source_snapshot_ref", child, True),
    )
    return operation.operation_id, roles
