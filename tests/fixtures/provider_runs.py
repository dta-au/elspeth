"""Managed provider runs with real publication and replay ownership."""

from pathlib import Path

from sqlalchemy import select

from elspeth.contracts import NodeType, RunMode
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import RecorderSetup, leader_token_for, make_factory, make_landscape_db, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload, promoted


def _setup(store: RunPayloadStore, node_id: str) -> RecorderSetup:
    factory = make_factory(store.db, payload_store=store)
    register_test_node(factory.data_flow, store.run_id, node_id, node_type=NodeType.SOURCE, plugin_name="source")
    return RecorderSetup(store.db, factory, store.run_id, node_id, leader_token_for(store.db, store.run_id))


def make_provider_run(root: Path, *, run_id: str = "source") -> RecorderSetup:
    """Create a live recorder. Close its database after all comparisons."""
    db = make_landscape_db()
    return _setup(active_run_payload(db, root, run_id), "source-node")


def make_comparison_run(source: RecorderSetup, mode: RunMode, *, run_id: str = "current") -> RecorderSetup:
    """Inherit a finalized live run's published payloads into a new replay or verification run."""
    db = source.db
    store = source.factory.payload_store
    assert isinstance(store, RunPayloadStore)
    stage = RunPayloadContext.stage(db, root=store.binding.root, run_id=run_id, source_run_id=source.run_id)
    token = promoted(stage, mode=mode)
    u = payload_uses_table.c
    with db.read_only_connection() as conn:
        uses = select(u.namespace, u.purpose, u.site, u.digest).where(u.owner_kind == "RUN")
        expected = {
            (ns, "CONTENT", "", digest)
            for ns, purpose, _, digest in conn.execute(uses.where(u.owner_id == source.run_id))
            if purpose == "CONTENT"
        }
        assert set(conn.execute(uses.where(u.owner_id == run_id)).tuples()) == expected
    current = stage.activate(token=token, dependencies=store.dependencies)
    return _setup(current, source.source_node_id)
