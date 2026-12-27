"""Canonical durable-image assertions for state-engine tests."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from time import monotonic

import pytest
from sqlalchemy import insert, select, update
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import landscape_database_now, leader_coordination_token, leader_token_for, member_token_for
from tests.fixtures.run_payload_admission import reserve_run_payload
from tests.helpers.payload_pins import issue_source_pin_on
from tests.helpers.state_engine import (
    EXCLUDED_STATE_ENGINE_TABLES,
    STATE_ENGINE_TABLES,
    canonicalize_state_value,
    capture_state_engine_image,
)
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_retirement import _retire
from tests.unit.core.payload_ledger.test_store import _POLICY

from elspeth.contracts import NodeType, PipelineRow
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_admission import ClaimRequest, RunPayloadAdmission, SealedAttempt
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadBinding, PayloadHolderKind, PinMember, ShareGrant
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.schema import (
    PayloadAuditEventKind,
    PayloadDigestState,
    metadata,
    payload_audit_events_table,
    payload_digests_table,
    payload_holders_table,
    payload_quarantine_table,
    run_start_admissions_table,
    sidecar_journal_receipts_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.admission import resolve_run_authority_on
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.authority import reserve_holder_on, retire_staging_on
from elspeth.core.payload_ledger.pins import (
    activate_share_on,
    close_grant_on,
    issue_share_pin_on,
    matches_release_on,
    release_pin_on,
)
from elspeth.core.payload_ledger.publication import SourceLoadDeclaration
from elspeth.core.payload_ledger.retirement import matches_retirement_on, retire_on, retirement_page_on
from elspeth.core.payload_ledger.store import LedgerStore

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


def _begin_payload_run(db: LandscapeDB, admission: RunPayloadAdmission) -> _Writer:
    run_id = admission.staging.holder.holder_id
    factory = RecorderFactory(db)
    factory.run_lifecycle.begin_run(
        config={"test": "payload-image"},
        canonical_version="v1",
        run_id=run_id,
        openrouter_catalog_sha256=_CATALOG_SHA256,
        openrouter_catalog_source="bundled",
        leader_worker_id=mint_worker_id(run_id),
        payload_admission=admission,
    )
    token = leader_coordination_token(factory, run_id)
    with fenced_leader_transaction(db.engine, token=token, window_seconds=80, verb="publish") as conn:
        authority = resolve_run_authority_on(conn, admission.binding, token=token)
    return _Writer(db, admission.binding, authority)


def _stage_share(db: LandscapeDB, binding: PayloadBinding, run_id: str) -> _Writer:
    with db.write_connection() as conn:
        authority = reserve_holder_on(
            conn,
            binding,
            kind=PayloadHolderKind.SHARE,
            holder_id=run_id,
            owner_id="issuer",
            request_id="share",
            expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
        )
    return _Writer(db, binding, authority)


def test_capture_follows_run_attempts_across_generations_and_shared_digests(image_db: LandscapeDB, tmp_path: Path) -> None:
    """RUN and SHARE can use the same ID and every attempt can claim the same digest."""
    db, run_id, root = image_db, "run-image", tmp_path / "payloads"
    first = reserve_run_payload(db, root, run_id)
    binding = first.binding
    digest = fake_sha256("shared")
    members = (ClaimRequest(digest, supplied=True),)
    with db.write_connection() as conn:
        conn.execute(
            insert(payload_digests_table).values(
                namespace=binding.namespace, sha256=digest, state=PayloadDigestState.ACTIVE, incarnation=1, protection_hint=0
            )
        )
        conn.execute(
            insert(payload_audit_events_table).values(
                namespace=binding.namespace,
                sha256=digest,
                event_id="discrepancy",
                event_kind=PayloadAuditEventKind.DISCREPANCY,
                operation_id="verify",
                actor_id=first.staging.worker_id,
                recorded_at=read_landscape_decision_time(conn),
                evidence_json="{}",
            )
        )
        conn.execute(insert(payload_quarantine_table).values(namespace=binding.namespace, sha256=digest, original_event_id="discrepancy"))
        claim_on(conn, binding, first.staging, attempt_id="a" * 32, members=members)
        retire_staging_on(conn, binding, first.staging, retirement_id="retired")

    # Historical staging belongs before the run header. The capture API requires
    # that header, so check both generations before and after admission.
    second = reserve_run_payload(db, root, run_id)
    h = payload_holders_table.c
    with db.read_only_connection() as conn:
        assert conn.execute(select(h.kind, h.holder_id, h.generation, h.state).order_by(h.generation)).all() == [
            ("RUN", run_id, 1, "RETIRED"),
            ("RUN", run_id, 2, "STAGING"),
        ]
    target = _begin_payload_run(db, second)
    before = capture_state_engine_image(db, run_id=run_id)
    share = _stage_share(db, binding, run_id)
    with db.write_connection() as conn:
        conn.execute(
            insert(sidecar_journal_receipts_table).values(
                journal_owner=fake_sha256("journal"), sequence=1, batch_id="a" * 32, start_offset=0, end_offset=48, payload_sha256=digest
            )
        )
        claim_on(conn, binding, share.authority, attempt_id="c" * 32, members=members)
    other = _begin_payload_run(db, reserve_run_payload(db, root, "run-foreign"))
    with other.transaction() as conn:
        claim_on(conn, binding, other.authority, attempt_id="d" * 32, members=members)
    assert capture_state_engine_image(db, run_id=run_id) == before

    with target.transaction() as conn:
        claim_on(conn, binding, target.authority, attempt_id="b" * 32, members=members)
    after = capture_state_engine_image(db, run_id=run_id)
    attempt_tables = {
        "payload_attempts",
        "payload_manifest_members",
        "payload_acquisitions",
        "payload_acquisition_quarantines",
        "payload_claims",
    }
    delta = before.diff(after)
    assert delta.changed_tables == {"run_coordination", *attempt_tables}
    assert delta.changed_columns["run_coordination"] == {"leader_heartbeat_expires_at", "updated_at"}
    assert [(r["kind"], r["holder_id"], r["generation"], r["state"]) for r in after.tables["payload_holders"]] == [
        ("RUN", run_id, 1, "RETIRED"),
        ("RUN", run_id, 2, "ACTIVE"),
    ]
    for table in attempt_tables:
        assert [row["attempt_id"] for row in before.tables[table]] == ["a" * 32], table
        assert [row["attempt_id"] for row in after.tables[table]] == ["a" * 32, "b" * 32], table
    for table in ("payload_claims", "payload_acquisitions"):
        assert [row["protection_ended_by"] for row in after.tables[table]] == ["retired", None]
    assert [row["original_event_id"] for row in after.tables["payload_acquisition_quarantines"]] == ["discrepancy", "discrepancy"]


def _seal(writer: _Writer, contents: tuple[bytes, ...]) -> SealedAttempt:
    store = LedgerStore(writer.db, writer.binding, writer.authority, limits=limits(), reopen_policy=_POLICY, max_members=len(contents))
    return store.acquire_many(supplied=contents, adopt=(), deadline=monotonic() + 10)


def _publish_shared(
    db: LandscapeDB,
    root: Path,
    run_id: str,
    contents: tuple[bytes, ...],
    fields: tuple[PayloadAssociation, ...],
    source: SourceLoadDeclaration | None = None,
) -> tuple[ShareGrant, dict[str, tuple[_Writer, SealedAttempt]]]:
    """Publish identical bytes under one operation name for two runs and a same-ID share."""
    target = _begin_payload_run(db, reserve_run_payload(db, root, run_id))
    other = _begin_payload_run(db, reserve_run_payload(db, root, "run-foreign"))
    share = _stage_share(db, target.binding, run_id)
    sealed = _seal(share, contents)
    with db.write_connection() as conn:
        activation = activate_share_on(
            conn,
            share.binding,
            share.authority,
            scope="review",
            grant_hash=fake_sha256("grant"),
            expires_at=read_landscape_decision_time(conn) + timedelta(minutes=30),
            publication_id="share",
            operation_id="load",
            owner_table="payload_grants",
            owner_key=run_id,
            seals=(sealed,),
            associations=fields,
        )
    runs = {}
    for name, writer in (("other", other), ("target", target)):
        sealed = _seal(writer, contents)
        with writer.transaction() as conn:
            writer.publish(conn, (sealed,), fields, publication_id=name, source=source)
        runs[name] = (writer, sealed)
    return activation.grant, runs


def test_capture_follows_publication_identity_through_retirement(image_db: LandscapeDB, tmp_path: Path) -> None:
    db, run_id = image_db, "run-image"
    metadata_ref, child_ref = fake_sha256("metadata"), fake_sha256("child")
    grant, runs = _publish_shared(
        db,
        tmp_path / "payloads",
        run_id,
        (b"metadata", b"child"),
        (PayloadAssociation("output_data_ref", metadata_ref, True), PayloadAssociation("source_snapshot_ref", child_ref, True)),
        SourceLoadDeclaration(metadata_ref, child_ref),
    )
    binding = runs["target"][0].binding
    for writer, _ in runs.values():
        token = writer.authority.token
        assert token is not None
        RecorderFactory(db).run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=token)
        RunCoordinationRepository(db.engine).release_seat(token=token)
    with db.write_connection() as conn:
        close_grant_on(conn, binding, grant, retirement_id="close-share")
    with db.write_connection() as conn:
        page = retirement_page_on(conn, binding, cutoff=read_landscape_decision_time(conn))
    candidates = {c.holder: c for c in page if c.sha256 == metadata_ref}
    assert set(candidates) == {grant.holder, *(writer.authority.holder for writer, _ in runs.values())}
    with db.write_connection() as conn:
        receipt = retire_on(conn, binding, candidates[grant.holder], retirement_id="retire-share", actor_id="planner")
    with db.read_only_connection() as conn:
        assert matches_retirement_on(conn, receipt)
    for name, (writer, _) in runs.items():
        _retire(writer, candidates[writer.authority.holder], retirement_id=f"retire-{name}")

    image = capture_state_engine_image(db, run_id=run_id)
    header_id = stable_hash(("run-header", runs["target"][0].authority.reservation_id))
    assert [(r["publication_id"], r["owner_table"], r["owner_key"], r["member_count"]) for r in image.tables["payload_publications"]] == [
        (header_id, "runs", run_id, 0),
        ("target", "operations", "load", 2),
    ]
    assert [
        (r["publication_id"], r["kind"], r["edge_count"], r["snapshot_child_sha256"]) for r in image.tables["payload_declarations"]
    ] == [
        (header_id, "PLAIN", 0, None),
        ("target", "SOURCE_LOAD", 1, child_ref),
    ]
    for table in ("payload_obligations", "payload_associations"):
        assert len(image.tables[table]) == 2
        assert {(row["publication_id"], row["sha256"], row["retirement_id"]) for row in image.tables[table]} == {
            ("target", metadata_ref, "retire-target"),
            ("target", child_ref, None),
        }, table
    assert [row["retirement_id"] for row in image.tables["payload_retirements"]] == ["retire-target"]
    assert [(r["publication_id"], r["retirement_id"]) for r in image.tables["payload_edges"]] == [("target", "retire-target")]


def test_capture_follows_pin_identity_after_release(image_db: LandscapeDB, tmp_path: Path) -> None:
    db, run_id = image_db, "run-image"
    digest = fake_sha256("pinned")
    grant, runs = _publish_shared(db, tmp_path / "payloads", run_id, (b"pinned",), (PayloadAssociation("snapshot", digest, True),))
    binding = runs["target"][0].binding
    duration = timedelta(minutes=5)
    with db.write_connection() as conn:
        share = issue_share_pin_on(conn, binding, grant, pin_id="share", owner_id="reader", duration=duration)
    pins = {}
    for name, (writer, sealed) in runs.items():
        (member,) = sealed.members
        with db.write_connection() as conn:
            pins[name] = issue_source_pin_on(
                conn,
                binding,
                source=writer.authority.holder,
                members=(PinMember(digest, member.incarnation, sealed.attempt_id),),
                pin_id=name,
                owner_id="reader",
                duration=duration,
            )
    before = capture_state_engine_image(db, run_id=run_id)
    assert [row["pin_id"] for row in before.tables["payload_pins"]] == ["target"]
    assert [(row["pin_id"], row["attempt_id"]) for row in before.tables["payload_pin_members"]] == [
        ("target", runs["target"][1].attempt_id)
    ]
    for unrelated in (share, pins["other"]):
        with db.write_connection() as conn:
            release_pin_on(conn, binding, unrelated)
        assert capture_state_engine_image(db, run_id=run_id) == before
    with db.write_connection() as conn:
        release_pin_on(conn, binding, pins["target"])
    with db.read_only_connection() as conn:
        assert matches_release_on(conn, pins["target"])
    after = capture_state_engine_image(db, run_id=run_id)
    assert before.diff(after).changed_columns == {"payload_pins": {"released_at"}, "payload_pin_members": {"released_at"}}
    assert after.tables["payload_pin_members"][0]["released_at"] == after.tables["payload_pins"][0]["released_at"]
