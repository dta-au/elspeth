"""Canonical durable-image assertions for state-engine tests."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import insert, update
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import landscape_database_now, leader_coordination_token, leader_token_for, member_token_for
from tests.fixtures.payload_grants import _COPY, _DIGEST, _FILES, _SNAPSHOT, decide_import, make_share
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.state_engine import (
    EXCLUDED_STATE_ENGINE_TABLES,
    STATE_ENGINE_TABLES,
    canonicalize_state_value,
    capture_state_engine_image,
)

from elspeth.contracts import NodeType, PipelineRow
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    metadata,
    payload_refusals_table,
    payload_uses_table,
    run_start_admissions_table,
    token_work_items_table,
)

_OBSERVED_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})
_CATALOG_SHA256 = "0" * 64


class _ExampleEnum(StrEnum):
    READY = "ready"


@dataclass(frozen=True)
class _SeededRun:
    db: LandscapeDB
    factory: RecorderFactory
    database_url: str
    run_id: str
    work_item_id: str
    worker_id: str
    now: datetime


@pytest.fixture
def seeded_run(tmp_path: Path) -> Generator[_SeededRun, None, None]:
    database_url = f"sqlite:///{tmp_path / 'state-engine-image.db'}"
    db = LandscapeDB(database_url)
    factory = RecorderFactory(db)
    worker_id = "worker:image:leader"
    run = factory.run_lifecycle.begin_run(
        config={"test": "state-engine-image"},
        canonical_version="v1",
        run_id="run-image",
        openrouter_catalog_sha256=_CATALOG_SHA256,
        openrouter_catalog_source="bundled",
        leader_worker_id=worker_id,
    )
    source = factory.data_flow.register_node(
        plugin_name="test_source",
        node_type=NodeType.SOURCE,
        plugin_version="1",
        config={},
        node_id="source",
        sequence=0,
        schema_config=_OBSERVED_SCHEMA,
        coordination_token=leader_token_for(factory.data_flow._db, run.run_id),
    )
    transform = factory.data_flow.register_node(
        plugin_name="test_transform",
        node_type=NodeType.TRANSFORM,
        plugin_version="1",
        config={},
        node_id="transform",
        sequence=1,
        schema_config=_OBSERVED_SCHEMA,
        coordination_token=leader_token_for(factory.data_flow._db, run.run_id),
    )
    factory.run_lifecycle.record_run_source(
        source_node_id=source.node_id,
        source_name="primary",
        plugin_name="test_source",
        config_hash=fake_sha256("source-config"),
        lifecycle_state="exhausted",
        coordination_token=leader_coordination_token(factory, run.run_id),
    )
    row, token = factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, run.run_id),
        source_node_id=source.node_id,
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"id": 1},
    )
    now = landscape_database_now(db.engine)
    item = factory.scheduler.enqueue_ready(
        token_id=token.token_id,
        row_id=row.row_id,
        node_id=transform.node_id,
        step_index=1,
        ingest_sequence=0,
        row_payload_json=factory.scheduler.serialize_row_payload(
            PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
        ),
        member_token=member_token_for(db.engine, worker_id=worker_id, run_id=run.run_id),
    )
    claimed = factory.scheduler.claim_ready(
        lease_owner=worker_id,
        lease_seconds=30,
        member_token=member_token_for(factory.scheduler._engine, worker_id=worker_id, run_id=run.run_id),
    )
    assert claimed is not None and claimed.work_item_id == item.work_item_id

    seeded = _SeededRun(
        db=db,
        factory=factory,
        database_url=database_url,
        run_id=run.run_id,
        work_item_id=item.work_item_id,
        worker_id=worker_id,
        now=now,
    )
    try:
        yield seeded
    finally:
        db.close()


def test_state_engine_table_inventory_covers_every_run_owned_table() -> None:
    assert set(EXCLUDED_STATE_ENGINE_TABLES) <= set(metadata.tables)
    assert set(STATE_ENGINE_TABLES) == set(metadata.tables) - set(EXCLUDED_STATE_ENGINE_TABLES)
    assert len(STATE_ENGINE_TABLES) == 61


def test_canonicalize_state_value_normalizes_temporal_enum_and_binary_values() -> None:
    value = {
        "binary": memoryview(b"durable bytes"),
        "enum": _ExampleEnum.READY,
        "timestamp": datetime(2026, 8, 12, 12, 30, 15, 123456, tzinfo=UTC),
    }

    assert canonicalize_state_value(value) == {
        "binary": "sha256:849e9d3592edcb72635d1e74af2b7ded2c07f6b79f4b27de7e4bc2e507169213",
        "enum": "ready",
        "timestamp": "2026-08-12T12:30:15.123456Z",
    }


def test_capture_is_exact_for_factory_database_and_explicit_url(seeded_run: _SeededRun) -> None:
    from_factory = capture_state_engine_image(seeded_run.factory, run_id=seeded_run.run_id)
    from_database = capture_state_engine_image(seeded_run.db, run_id=seeded_run.run_id)
    from_url = capture_state_engine_image(seeded_run.database_url, run_id=seeded_run.run_id)

    assert from_factory == from_database == from_url
    assert set(from_factory.tables) == set(STATE_ENGINE_TABLES)
    assert from_factory.tables["runs"][0]["run_id"] == seeded_run.run_id


def test_durable_image_reports_only_allowlisted_delta(seeded_run: _SeededRun) -> None:
    # Force a distinct timestamp so the diff cannot depend on whether claim
    # and heartbeat happen within the same SQLite database-clock second.
    with seeded_run.db.engine.begin() as conn:
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == seeded_run.work_item_id)
            .values(updated_at=seeded_run.now - timedelta(seconds=1))
        )
    before = capture_state_engine_image(seeded_run.factory, run_id=seeded_run.run_id)
    seeded_run.factory.scheduler.heartbeat_lease(
        member_token=member_token_for(seeded_run.db.engine, worker_id=seeded_run.worker_id, run_id=seeded_run.run_id),
        work_item_id=seeded_run.work_item_id,
        lease_owner=seeded_run.worker_id,
        lease_seconds=60,
    )
    after = capture_state_engine_image(seeded_run.factory, run_id=seeded_run.run_id)

    delta = before.diff(after)
    assert delta.changed_tables == {"token_work_items"}
    assert delta.changed_columns == {"token_work_items": {"lease_expires_at", "updated_at"}}
    delta.assert_only({"token_work_items": {"lease_expires_at", "updated_at"}})
    for incomplete_columns in ({"updated_at"}, {"lease_expires_at"}):
        with pytest.raises(AssertionError, match="unexpected durable image delta"):
            delta.assert_only({"token_work_items": incomplete_columns})


def _begin_foreign_run(seeded_run: _SeededRun) -> str:
    return seeded_run.factory.run_lifecycle.begin_run(
        config={"test": "foreign"},
        canonical_version="v1",
        run_id="run-foreign",
        openrouter_catalog_sha256=_CATALOG_SHA256,
        openrouter_catalog_source="bundled",
        leader_worker_id="worker:foreign:leader",
    ).run_id


def test_capture_excludes_rows_owned_by_another_run(seeded_run: _SeededRun) -> None:
    other_run_id = _begin_foreign_run(seeded_run)
    with seeded_run.db.engine.begin() as connection:
        connection.execute(
            insert(run_start_admissions_table),
            [
                {"run_id": run_id, "permit_id": f"permit:{run_id}", "permit_epoch": 1, "subject_hash": "a" * 64, "state": "prepared"}
                for run_id in (seeded_run.run_id, other_run_id)
            ],
        )
    image = capture_state_engine_image(seeded_run.factory, run_id=seeded_run.run_id)

    assert [row["run_id"] for row in image.tables["runs"]] == [seeded_run.run_id]
    assert [row["run_id"] for row in image.tables["run_start_admissions"]] == [seeded_run.run_id]
    with seeded_run.db.engine.begin() as connection:
        connection.execute(
            update(run_start_admissions_table).where(run_start_admissions_table.c.run_id == other_run_id).values(state="executing")
        )
    assert capture_state_engine_image(seeded_run.factory, run_id=seeded_run.run_id) == image
    with seeded_run.db.engine.begin() as connection:
        connection.execute(
            update(run_start_admissions_table).where(run_start_admissions_table.c.run_id == seeded_run.run_id).values(state="executing")
        )
    changed = capture_state_engine_image(seeded_run.factory, run_id=seeded_run.run_id)
    assert changed.tables["run_start_admissions"][0]["state"] == "executing"
    assert image.diff(changed).changed_columns == {"run_start_admissions": {"state"}}


@pytest.fixture
def image_db(tmp_path: Path) -> Generator[LandscapeDB, None, None]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'payload-image.db'}") as db:
        yield db


def test_run_and_shared_owners_are_partitioned(image_db: LandscapeDB, tmp_path: Path) -> None:
    db = image_db
    service, grant = make_share(db, tmp_path)
    with service.hold(grant, expires_at=grant.expires_at) as held:
        decision = decide_import(service, held, accept=True, destination_id="copy", manifest_hash=_COPY)
        assert decision is not None
    primary = active_run_payload(db, tmp_path / "payloads", grant.grant_id)
    other = active_run_payload(db, tmp_path / "payloads", "foreign")
    for store in (primary, other):
        assert store.store(_SNAPSHOT) == _DIGEST
    before = capture_state_engine_image(db, run_id=primary.run_id)
    assert {name for name in before.tables if name.startswith("payload_")} == {
        "payload_store_identity",
        "payload_namespaces",
        "payload_grants",
        "payload_imports",
        "payload_uses",
        "payload_refusals",
    }
    assert [row["grant_id"] for row in before.tables["payload_grants"]] == [grant.grant_id]
    assert [row["import_id"] for row in before.tables["payload_imports"]] == [decision.import_id]
    files = {sha256(data).hexdigest() for data in _FILES}
    shared = {(grant.namespace, "GRANT", grant.grant_id, "CONTENT", "", key) for key in files}
    shared.add((grant.namespace, "GRANT", grant.grant_id, "SNAPSHOT", "", _DIGEST))
    shared.update((grant.namespace, "IMPORT", decision.import_id, "CONTENT", "", key) for key in files | {_DIGEST})
    for store in (primary, other):
        image = capture_state_engine_image(db, run_id=store.run_id)
        observed = {tuple(row[col.name] for col in payload_uses_table.columns) for row in image.tables["payload_uses"]}
        assert observed == shared | {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", _DIGEST)}
    for store in (other, primary):
        with db.write_connection() as conn:
            conn.execute(
                payload_refusals_table.insert().values(
                    namespace=store.binding.namespace,
                    run_id=store.run_id,
                    row_id="row",
                    decision_key="a" * 64,
                    digest="b" * 64,
                    worker_id=store.authority.worker_id,
                    evidence_json="{}",
                )
            )
        after = capture_state_engine_image(db, run_id=primary.run_id)
        if store is other:
            assert before == after
        else:
            assert before.tables["payload_refusals"] == ()
            assert before != after
            assert [(row["run_id"], row["decision_key"], row["digest"]) for row in after.tables["payload_refusals"]] == [
                (primary.run_id, "a" * 64, "b" * 64)
            ]
