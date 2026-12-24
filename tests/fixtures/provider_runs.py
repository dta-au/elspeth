"""Managed provider runs with real publication and replay ownership."""

from pathlib import Path

from elspeth.contracts import NodeType, RunMode
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.core.payload_ledger.inheritance import prepare_source_pin, release_source_pin
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import RecorderSetup, leader_token_for, make_factory, make_landscape_db, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload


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
    stage = RunPayloadContext.stage(db, root=store.binding.root, run_id=run_id)
    pin = prepare_source_pin(db, admission=stage.admission, source_run_id=source.run_id, mode=mode)
    assert pin is not None
    copied = stage.inherit(pin)
    source.run_lifecycle.begin_run(
        config={},
        canonical_version=CANONICAL_VERSION,
        run_id=run_id,
        run_mode=mode,
        replay_from_run_id=source.run_id,
        payload_admission=copied.admission,
        payload_associations=copied.associations,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )
    current = copied.activate(token=leader_token_for(db, run_id), dependencies=store.dependencies)
    release_source_pin(db, admission=stage.admission, pin=pin)
    return _setup(current, source.source_node_id)
