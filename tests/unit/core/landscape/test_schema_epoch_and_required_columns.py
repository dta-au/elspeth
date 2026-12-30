"""Schema epoch, required shape and provenance write guards."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import String, create_engine, inspect, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

from elspeth.contracts.scheduler import SchedulerEventType
from elspeth.core.landscape.database import (
    _REQUIRED_CHECK_CONSTRAINTS,
    _REQUIRED_COLUMNS,
    _REQUIRED_COMPOSITE_FOREIGN_KEYS,
    _REQUIRED_INDEXES,
    LandscapeDB,
    SchemaCompatibilityError,
)
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    aggregation_result_members_table,
    aggregation_result_outputs_table,
    aggregation_results_table,
    artifacts_table,
    batches_table,
    call_verifications_table,
    checkpoints_table,
    metadata,
    node_states_table,
    nodes_table,
    pending_sink_bundle_clause,
    routing_events_table,
    run_prompt_inputs_table,
    run_web_plugin_policy_table,
    schema_identity_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run


def test_current_epoch_and_required_landscape_shape() -> None:
    # Epoch 37 (elspeth-07cd19ba73, pluggable SSO) widened the auth provider
    # CHECKs. Epoch 38 (elspeth-2d436dd6e8, elspeth-5d66fc5ed1): scheduler_events
    # gains an AUTOINCREMENT ``seq`` primary key that every reader orders by,
    # and event_id becomes a non-unique content digest without recorded_at.
    # Database time ties inside a SQLite second and inside a PostgreSQL
    # transaction, so (recorded_at, event_id) replayed in hash order and two
    # identical same-second transitions collided on the old primary key.
    # Epoch 39 binds recoverable web starts to immutable permit subjects.
    # Epoch 40 adds nullable call usage and persisted admission policy evidence.
    # Epoch 41 renames the approved prompt artifact anchor.
    # Epoch 42 rejects stored v1 admission evidence; the reader requires v2.
    # Epoch 43 gives every digest column a shape CHECK (SQLite ignores VARCHAR width).
    # Epoch 44 adds replay/verify evidence. Epoch 45 records collector-group failures.
    # Epoch 46 stores each valid source row's exact contract.
    # Epoch 47 gives verification reads indexed run ordering and parent checks.
    # Epoch 48 gives source quarantine a durable PENDING_SINK handoff, deletes
    # source-row replay, and admits the resume_refused coordination event.
    # Epoch 49 adds the pending-identity purge event to the closed auth trail.
    # Epoch 50 retains provider-returned model attribution with call outcomes.
    # Epoch 51 adds exact admitted file prompt inputs.
    # Epoch 52 separates limiter wait from provider latency and records the run policy.
    # Epoch 53 adds the payload ledger and refuses stores with earlier digest guards.
    # Epoch 54 binds an error handoff to the decision that produced it.
    # Epoch 55 lets the end of a payload pin and of a RUN reservation move later.
    # Epoch 56 records a source that was not read to its end as cut_short.
    # Epoch 57 records immutable payload use/refusal and damaged file events.
    # Epoch 58 records insertion order. Epoch 59 records declared secret accesses and call settlement.
    # Epoch 60 records model refusals that a running row waits for.
    assert SQLITE_SCHEMA_EPOCH == 60
    assert {("calls", "settled_at"), ("calls", "effect_class")} <= set(_REQUIRED_COLUMNS)
    assert {("calls", "calls_settlement"), ("calls", "calls_effect_class")} <= set(_REQUIRED_CHECK_CONSTRAINTS)
    assert ("token_work_items", "creation_seq") in _REQUIRED_COLUMNS
    assert token_work_items_table.c.creation_seq.primary_key
    assert token_work_items_table.c.work_item_id.unique and not token_work_items_table.c.work_item_id.nullable
    assert ("runs", "rate_limit_policy_json") in set(_REQUIRED_COLUMNS)
    assert ("calls", "limiter_wait_ms") in set(_REQUIRED_COLUMNS)
    assert ("calls", "calls_limiter_wait_nonnegative") in set(_REQUIRED_CHECK_CONSTRAINTS)
    assert {
        ("payload_uses", "site"),
        ("payload_refusals", "decision_key"),
        ("runs", "payload_inputs_json"),
        ("runs", "payload_namespace"),
    } <= set(_REQUIRED_COLUMNS)
    assert ("payload_uses", "uq_payload_use_site") in _REQUIRED_INDEXES
    assert ("run_prompt_inputs", "content_sha256") in set(_REQUIRED_COLUMNS)
    assert ("calls", "returned_model") in set(_REQUIRED_COLUMNS)
    assert ("rows", "source_contract_json") in set(_REQUIRED_COLUMNS)
    assert ("node_states", "ix_node_states_run") in set(_REQUIRED_INDEXES)
    index = next(index for index in call_verifications_table.indexes if index.name == "ix_call_verifications_run")
    assert [column.name for column in index.columns] == ["current_run_id", "recorded_at", "current_call_id"]


def test_epoch_54_requires_pending_decision_shape() -> None:
    for name, width in (("pending_decision_kind", 32), ("pending_decision_ref", 64), ("pending_decision_state_id", 64)):
        assert ("token_work_items", name) in _REQUIRED_COLUMNS
        column = token_work_items_table.c[name]
        assert column.nullable and isinstance(column.type, String) and column.type.length == width
    check = "ck_token_work_items_pending_decision"
    assert ("token_work_items", check) in _REQUIRED_CHECK_CONSTRAINTS
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        ddl = str(CreateTable(token_work_items_table).compile(dialect=dialect))
        assert check in ddl
        for kind in ("transform_error", "transform_exception", "batch", "gate_divert", "expansion_refusal", "source_quarantine"):
            assert f"'{kind}'" in ddl


@pytest.mark.parametrize("prior", [54, 56, 57, 58, 59])
def test_epoch_60_refuses_prior_landscape_without_restamping(tmp_path: Path, prior: int) -> None:
    url = f"sqlite:///{tmp_path / 'prior.db'}"
    with LandscapeDB.from_url(url) as db, db.engine.begin() as conn:
        conn.execute(schema_identity_table.update().values(schema_epoch=prior))
        conn.exec_driver_sql(f"PRAGMA user_version = {prior}")
    with pytest.raises(SchemaCompatibilityError, match="epoch"):
        LandscapeDB.from_url(url).close()
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == prior
            assert conn.execute(select(schema_identity_table.c.schema_epoch)).scalar_one() == prior
    finally:
        engine.dispose()


def test_epoch_54_pending_decision_integrity() -> None:
    with LandscapeDB.in_memory() as db:
        _exercise_pending_decision_integrity(db)


def _exercise_pending_decision_integrity(db: LandscapeDB) -> None:
    setup = make_recorder_with_run(db=db)
    row, token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"value": 1}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
    )
    now = datetime.now(UTC)
    table = token_work_items_table
    with db.engine.begin() as conn:
        conn.execute(
            table.insert().values(
                work_item_id="pending-decision",
                run_id=setup.run_id,
                token_id=token.token_id,
                row_id=row.row_id,
                step_index=0,
                ingest_sequence=0,
                row_payload_json="{}",
                status="ready",
                attempt=1,
                available_at=now,
                created_at=now,
                updated_at=now,
                lineage_path_json="[]",
            )
        )
    change = table.update().where(table.c.work_item_id == "pending-decision")
    bundle = select(pending_sink_bundle_clause()).where(table.c.work_item_id == "pending-decision")
    with db.engine.begin() as conn:
        conn.execute(change.values(status="pending_sink", pending_sink_name="out", pending_outcome="success", pending_path="default_flow"))
        assert conn.execute(bundle).scalar_one()
    failure = {
        "status": "pending_sink",
        "pending_sink_name": "errors",
        "pending_path": "on_error_routed",
        "pending_outcome": "failure",
        "pending_error_hash": "a" * 16,
        "pending_error_message": "",
    }
    with pytest.raises(IntegrityError, match="ck_token_work_items_pending_decision"), db.engine.begin() as conn:
        conn.execute(change.values(**failure))
    for column in ("pending_decision_kind", "pending_decision_ref", "pending_decision_state_id"):
        with pytest.raises(IntegrityError, match="ck_token_work_items_pending_decision"), db.engine.begin() as conn:
            conn.execute(change.values({column: "batch"}))

    for kind, path, state in (
        ("transform_error", "on_error_routed", "state"),
        ("transform_exception", "on_error_routed", "state"),
        ("batch", "on_error_routed", None),
        ("gate_divert", "on_error_routed", None),
        ("expansion_refusal", "on_error_routed", None),
        ("source_quarantine", "quarantined_at_source", None),
    ):
        with db.engine.begin() as conn:
            conn.execute(
                change.values(**failure).values(
                    pending_path=path, pending_decision_kind=kind, pending_decision_ref="ref", pending_decision_state_id=state
                )
            )
            conn.execute(change.values(status="leased", lease_owner="worker"))
            conn.execute(change.values(status="terminal", lease_owner=None))
            assert conn.execute(bundle).scalar_one()
            if state:
                with pytest.raises(IntegrityError, match="ck_token_work_items_pending_decision"), conn.begin_nested():
                    conn.execute(change.values(pending_decision_ref="a" * 33))
        for invalid in (
            {"pending_decision_ref": None},
            {"pending_decision_ref": ""},
            {"pending_decision_ref": " "},
            {"pending_decision_kind": None},
            {"pending_decision_kind": "unknown"},
            {"pending_decision_state_id": None if state else "unexpected"},
            {"pending_decision_state_id": ""},
            {"pending_decision_state_id": " "},
            {"pending_path": "on_error_routed" if kind == "source_quarantine" else "quarantined_at_source"},
            {"pending_path": None},
            {"pending_outcome": None},
            {"pending_outcome": "success", "pending_path": "default_flow", "pending_error_hash": None, "pending_error_message": None},
        ):
            with pytest.raises(IntegrityError, match="ck_token_work_items_pending_decision"), db.engine.begin() as conn:
                conn.execute(change.values(**invalid))


def test_run_prompt_input_field_path_is_unbounded_like_the_session_store() -> None:
    """A mapping-form query name has no length cap, so neither may the path.

    ``queries.<name>.template`` for a name over 239 characters exceeded the
    former VARCHAR(256) and PostgreSQL refused begin_run; the session store's
    ``prompt_file_approvals.field_path`` already accepted it.
    """
    column_type = run_prompt_inputs_table.c.field_path.type
    assert type(column_type) is String
    assert column_type.length is None
    assert "field_path VARCHAR NOT NULL" in str(CreateTable(run_prompt_inputs_table).compile(dialect=postgresql.dialect()))


def test_epoch_45_collector_group_failure_reason_is_the_closed_vocabulary() -> None:
    """Folded into 45 (no bump): the verdict row's reason is a CollectorGroupFailureReason, enforced by a CHECK."""
    from elspeth.contracts.enums import CollectorGroupFailureReason
    from elspeth.core.landscape.schema import collector_group_failures_table

    [check] = [
        constraint
        for constraint in collector_group_failures_table.constraints
        if constraint.name == "ck_collector_group_failures_failure_reason"
    ]
    ddl = str(CreateTable(collector_group_failures_table).compile(dialect=sqlite.dialect()))
    for reason in CollectorGroupFailureReason:
        assert f"'{reason.value}'" in ddl, ddl
    assert check.name in ddl
    assert ("collector_group_failures", "ck_collector_group_failures_failure_reason") in set(_REQUIRED_CHECK_CONSTRAINTS)

    db = LandscapeDB.in_memory()
    row = {"run_id": "r", "group_id": "g", "collector_node_id": "n", "recorded_at": datetime(2026, 9, 25, tzinfo=UTC)}
    try:
        with (
            pytest.raises(IntegrityError, match="CHECK constraint failed: ck_collector_group_failures_failure_reason"),
            db.write_connection() as conn,
        ):
            conn.execute(collector_group_failures_table.insert().values(**row, failure_reason="plugin said so"))
        # Control: a vocabulary value passes the CHECK and stops only at the
        # foreign keys this bare row does not satisfy.
        with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"), db.write_connection() as conn:
            conn.execute(collector_group_failures_table.insert().values(**row, failure_reason=CollectorGroupFailureReason.EMPTY_EXPANSION))
    finally:
        db.close()


def test_epoch_38_scheduler_events_seq_is_the_autoincrement_primary_key() -> None:
    from elspeth.core.landscape.schema import scheduler_events_table

    assert [c.name for c in scheduler_events_table.primary_key.columns] == ["seq"]
    assert ("scheduler_events", "seq") in set(_REQUIRED_COLUMNS)
    assert ("scheduler_events", "ix_scheduler_events_run_token_seq") in set(_REQUIRED_INDEXES)
    sqlite_ddl = str(CreateTable(scheduler_events_table).compile(dialect=sqlite.dialect()))
    assert "seq INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT" in sqlite_ddl, sqlite_ddl
    assert "event_id VARCHAR(64) NOT NULL" in sqlite_ddl, sqlite_ddl
    assert "UNIQUE (event_id)" not in sqlite_ddl, sqlite_ddl
    postgres_ddl = str(CreateTable(scheduler_events_table).compile(dialect=postgresql.dialect()))
    assert "seq SERIAL NOT NULL" in postgres_ddl, postgres_ddl
    assert "PRIMARY KEY (seq)" in postgres_ddl, postgres_ddl


def test_unified_lineage_tables_exist_with_exact_keys() -> None:
    from elspeth.core.landscape.schema import group_losses_table, group_records_table, token_lineage_frames_table

    assert [c.name for c in token_lineage_frames_table.primary_key.columns] == ["token_id", "run_id", "depth"]
    assert {c.name for c in token_lineage_frames_table.columns} == {"token_id", "run_id", "depth", "kind", "group_id", "member_key"}
    assert [c.name for c in group_records_table.primary_key.columns] == ["run_id", "group_id"]
    assert {c.name for c in group_records_table.columns} == {
        "run_id",
        "group_id",
        "kind",
        "opener_token_id",
        "member_count",
        "created_at",
        "closes_group_id",
    }
    # META-38: the written release fact is nullable (real openers leave it
    # NULL) and is a startup-verified required column at epoch 36.
    assert group_records_table.c.closes_group_id.nullable is True
    assert ("group_records", "closes_group_id") in set(_REQUIRED_COLUMNS)
    assert {c.name for c in group_losses_table.columns} == {
        "loss_id",
        "run_id",
        "closer_name",
        "group_id",
        "member_key",
        "token_id",
        "reason",
        "recorded_by",
        "recorded_at",
        "adopted_epoch",
    }
    # No defaulted getattr here — the whole-tree masquerade gate pins the exact
    # set of dynamic-attribute sites; every table index carries .name.
    # Named unique Index (not UniqueConstraint), matching the retired
    # coalesce_branch_losses precedent — required for _REQUIRED_INDEXES
    # verifiability (ruling 2026-08-24).
    natural = next(ix for ix in group_losses_table.indexes if ix.name == "uq_group_losses_natural")
    assert natural.unique
    assert [col.name for col in natural.columns] == ["run_id", "closer_name", "group_id", "member_key"]


def test_epoch_33_resolves_run_scoped_per_token_outcome_reads_by_index_order() -> None:
    """Pin the PLAN, not the index's existence (elspeth-c675c8c2d9).

    ``ix_token_outcomes_run_token`` exists to make a run-scoped per-token read
    resolvable by one index covering both equality columns. Asserting the index
    is declared would pass even if SQLite kept choosing ``run_id`` alone, which
    is exactly the choice that cost 618s on a 60k-token run — so this reads the
    query plan instead. Streaming in (run_id, token_id) order also removes the
    grouping sort, which is the absence the second assertion pins.
    """
    db = LandscapeDB.in_memory()
    try:
        with db.read_only_connection() as conn:
            plan = "\n".join(
                str(row)
                for row in conn.execute(
                    text("EXPLAIN QUERY PLAN SELECT run_id, token_id FROM token_outcomes WHERE run_id = 'run-1' GROUP BY run_id, token_id")
                )
            )
        assert "ix_token_outcomes_run_token" in plan, plan
        assert "TEMP B-TREE" not in plan, plan
    finally:
        db.close()


def test_epoch_32_requires_normalized_aggregation_result_receipts() -> None:
    required_columns = set(_REQUIRED_COLUMNS)
    required_foreign_keys = set(_REQUIRED_COMPOSITE_FOREIGN_KEYS)
    required_checks = set(_REQUIRED_CHECK_CONSTRAINTS)
    required_indexes = set(_REQUIRED_INDEXES)

    for table in (aggregation_results_table, aggregation_result_outputs_table, aggregation_result_members_table):
        assert table.name in metadata.tables
        for column in table.columns:
            assert (table.name, column.name) in required_columns

    assert (
        "aggregation_results",
        ("batch_id", "run_id"),
        "batches",
        ("batch_id", "run_id"),
    ) in required_foreign_keys
    assert (
        "aggregation_results",
        ("aggregation_state_id", "run_id"),
        "node_states",
        ("state_id", "run_id"),
    ) in required_foreign_keys
    assert (
        "aggregation_result_members",
        ("token_id", "run_id"),
        "tokens",
        ("token_id", "run_id"),
    ) in required_foreign_keys
    assert ("aggregation_results", "ck_aggregation_results_output_hash_hex") in required_checks
    assert ("aggregation_results", "ck_aggregation_results_mode_shape_parent") in required_checks
    assert ("aggregation_result_outputs", "ck_aggregation_result_outputs_ref_hex") in required_checks
    assert ("aggregation_result_members", "ck_aggregation_result_members_action") in required_checks
    assert ("aggregation_results", "ix_aggregation_results_run") in required_indexes


def test_epoch_30_requires_row_union_name() -> None:
    assert "row_union_name" in token_work_items_table.c
    assert ("token_work_items", "row_union_name") in set(_REQUIRED_COLUMNS)


def test_epoch_29_requires_node_output_contract_hash() -> None:
    assert "output_contract_hash" in nodes_table.c
    assert ("nodes", "output_contract_hash") in set(_REQUIRED_COLUMNS)


def test_epoch_29_requires_batch_expansion_effect_claim() -> None:
    assert "expansion_group_id" in batches_table.c
    assert ("batches", "expansion_group_id") in set(_REQUIRED_COLUMNS)


def test_epoch_29_run_scopes_token_ancestry() -> None:
    assert "run_id" in token_parents_table.c
    assert ("token_parents", "run_id") in set(_REQUIRED_COLUMNS)
    required_foreign_keys = set(_REQUIRED_COMPOSITE_FOREIGN_KEYS)
    assert (
        "token_parents",
        ("token_id", "run_id"),
        "tokens",
        ("token_id", "run_id"),
    ) in required_foreign_keys
    assert (
        "token_parents",
        ("parent_token_id", "run_id"),
        "tokens",
        ("token_id", "run_id"),
    ) in required_foreign_keys


def test_epoch_25_artifact_idempotency_index_is_partial_and_cross_dialect() -> None:
    index = next(index for index in artifacts_table.indexes if index.name == "uq_artifacts_run_idempotency_key")

    assert index.unique is True
    assert [column.name for column in index.columns] == ["run_id", "idempotency_key"]
    sqlite_ddl = str(CreateIndex(index).compile(dialect=sqlite.dialect()))
    postgres_ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    assert "UNIQUE INDEX uq_artifacts_run_idempotency_key" in sqlite_ddl
    assert "WHERE idempotency_key IS NOT NULL" in sqlite_ddl
    assert "UNIQUE INDEX uq_artifacts_run_idempotency_key" in postgres_ddl
    assert "WHERE idempotency_key IS NOT NULL" in postgres_ddl


def test_epoch_25_artifact_idempotency_index_is_required_at_startup() -> None:
    assert ("artifacts", "uq_artifacts_run_idempotency_key") in _REQUIRED_INDEXES


def test_fresh_sqlite_schema_reflects_artifact_idempotency_index() -> None:
    db = LandscapeDB.in_memory()
    try:
        indexes = {entry["name"]: entry for entry in inspect(db.engine).get_indexes("artifacts")}
    finally:
        db.close()

    reflected = indexes["uq_artifacts_run_idempotency_key"]
    assert reflected["unique"] == 1
    assert reflected["column_names"] == ["run_id", "idempotency_key"]
    assert "idempotency_key IS NOT NULL" in str(reflected["dialect_options"]["sqlite_where"])


def test_epoch_23_web_plugin_policy_table_is_one_to_one_with_runs() -> None:
    assert "run_web_plugin_policy" in metadata.tables
    assert run_web_plugin_policy_table.primary_key.columns.keys() == ["run_id"]
    assert {column.name for column in run_web_plugin_policy_table.columns} == {
        "run_id",
        "schema_version",
        "policy_hash",
        "snapshot_hash",
        "authorized_plugin_ids_json",
        "available_plugin_ids_json",
        "control_modes_json",
        "selected_implementations_json",
        "selected_profile_aliases_json",
        "plugin_code_identities_json",
        "binding_generation_fingerprint",
        "decision_codes_json",
        "admission_decision_json",
        "admission_decision_hash",
    }


def test_required_columns_include_epoch_23_web_plugin_policy_evidence() -> None:
    required = set(_REQUIRED_COLUMNS)
    for column in run_web_plugin_policy_table.columns:
        assert ("run_web_plugin_policy", column.name) in required


def test_token_work_items_has_barrier_blocked_at() -> None:
    assert "barrier_blocked_at" in token_work_items_table.c


def test_token_work_items_has_barrier_adopted_epoch() -> None:
    """Epoch 21: adoption CAS marker (§C.4 row 6a) — written only by the
    slice-3 fenced adoption verb; NULL = intake-pending."""
    assert "barrier_adopted_epoch" in token_work_items_table.c
    assert token_work_items_table.c.barrier_adopted_epoch.nullable


def test_epoch_21_coordination_tables_are_defined() -> None:
    """Epoch 21 (ADR-030 slice 2): the four coordination tables exist in metadata.

    The fourth table was ``coalesce_branch_losses`` through epoch 34; WS3
    retires it in favor of the unified ``group_losses`` ledger (spec §6.2).
    """
    assert "run_coordination" in metadata.tables
    assert "run_workers" in metadata.tables
    assert "run_coordination_events" in metadata.tables
    assert "group_losses" in metadata.tables


def test_checkpoints_have_barrier_scalars_column() -> None:
    assert "barrier_scalars_json" in checkpoints_table.c


def test_tokens_has_token_data_ref_column() -> None:
    assert "token_data_ref" in tokens_table.c


def test_node_states_has_resume_checkpoint_id_column() -> None:
    assert "resume_checkpoint_id" in node_states_table.c


def test_routing_events_has_run_id_column() -> None:
    assert "run_id" in routing_events_table.c


def test_required_columns_include_new_columns_and_openrouter() -> None:
    required = set(_REQUIRED_COLUMNS)
    assert ("tokens", "token_data_ref") in required
    assert ("node_states", "resume_checkpoint_id") in required
    # F3 co-fix: the openrouter catalog columns (added at epoch 10) were never
    # added to the Postgres staleness backstop.
    assert ("runs", "openrouter_catalog_sha256") in required
    assert ("runs", "openrouter_catalog_source") in required
    # Epoch 20: F1 durability unification (additive half).
    assert ("token_work_items", "barrier_blocked_at") in required
    assert ("checkpoints", "barrier_scalars_json") in required


def test_required_columns_include_epoch_21_coordination_substrate() -> None:
    """Epoch 21 columns must participate in the Postgres staleness backstop."""
    required = set(_REQUIRED_COLUMNS)
    assert ("token_work_items", "barrier_adopted_epoch") in required
    for column in ("run_id", "leader_worker_id", "leader_epoch", "leader_heartbeat_expires_at", "updated_at"):
        assert ("run_coordination", column) in required
    for column in (
        "worker_id",
        "run_id",
        "role",
        "status",
        "registered_at",
        "heartbeat_expires_at",
        "departed_at",
        "evicted_at",
        "evicted_by_worker_id",
        "pid",
        "hostname",
        "entry_point",
    ):
        assert ("run_workers", column) in required
    for column in ("seq", "event_id", "run_id", "event_type", "worker_id", "leader_epoch", "recorded_at", "context_json"):
        assert ("run_coordination_events", column) in required
    for column in (
        "loss_id",
        "run_id",
        "closer_name",
        "group_id",
        "member_key",
        "token_id",
        "reason",
        "recorded_by",
        "recorded_at",
        "adopted_epoch",
    ):
        assert ("group_losses", column) in required


def test_required_columns_include_epoch_22_routing_event_run_scope() -> None:
    """Epoch 22 routing event run ownership must trip stale-DB detection."""
    assert ("routing_events", "run_id") in set(_REQUIRED_COLUMNS)


def test_checkpoint_blob_columns_are_gone() -> None:
    """Epoch 20 (subtractive half): the barrier buffer blob columns are deleted."""
    assert "aggregation_state_json" not in checkpoints_table.c
    assert "coalesce_state_json" not in checkpoints_table.c


def test_restore_blocked_event_type_is_gone() -> None:
    """Epoch 20 (subtractive half): the blob-restore scheduler event type is deleted."""
    assert "restore_blocked" not in {e.value for e in SchedulerEventType}


def test_begin_node_state_writes_resume_checkpoint_id() -> None:
    """Provenance column round-trips: written by begin_node_state, readable from DB.

    FK enforcement is ON (PRAGMA foreign_keys=ON in _configure_sqlite_pragmas).
    We must insert a real checkpoints row before writing the node_state with
    a non-NULL resume_checkpoint_id.  We insert it directly via
    checkpoints_table.insert() to avoid the full CheckpointManager / ExecutionGraph
    setup — CheckpointManager is not what we are testing here.
    """
    setup = make_recorder_with_run(run_id="provenance-run", source_node_id="src-node")
    db = setup.db
    factory = setup.factory

    # Create a row and token so the FK chain for node_states is satisfied
    _row, token = factory.data_flow.create_row_with_token(
        "src-node",
        row_index=0,
        data={"x": 1},
        row_id="prov-row-1",
        source_row_index=0,
        ingest_sequence=0,
        token_id="prov-tok-1",
        coordination_token=leader_coordination_token(factory, "provenance-run"),
    )

    # Insert a minimal checkpoint row directly
    ck_id = "ck-prov-1"
    with db.engine.begin() as conn:
        conn.execute(
            checkpoints_table.insert().values(
                checkpoint_id=ck_id,
                run_id="provenance-run",
                sequence_number=1,
                created_at=datetime.now(UTC),
                upstream_topology_hash="a" * 64,
                format_version=4,
            )
        )

    # Call begin_node_state with the new keyword argument
    ns = factory.execution.begin_node_state(
        token_id=token.token_id,
        node_id="src-node",
        step_index=0,
        input_data={"x": 1},
        resume_checkpoint_id=ck_id,
        member_token=leader_coordination_token(factory, "provenance-run").membership,
    )

    # Read the row back and verify the column was persisted
    with db.engine.connect() as conn:
        row_back = conn.execute(select(node_states_table).where(node_states_table.c.state_id == ns.state_id)).fetchone()

    assert row_back is not None, "begin_node_state did not persist a node_states row"
    assert row_back.resume_checkpoint_id == ck_id


def test_begin_node_state_resume_checkpoint_id_defaults_to_none() -> None:
    """Existing callers (no resume_checkpoint_id kwarg) produce NULL in the column.

    Preserves the run-1 contract: NULL = original run, not a resume re-drive.
    """
    setup = make_recorder_with_run(run_id="default-run", source_node_id="src-node")
    db = setup.db
    factory = setup.factory

    _row, token = factory.data_flow.create_row_with_token(
        "src-node",
        row_index=0,
        data={"x": 1},
        row_id="def-row-1",
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=leader_coordination_token(factory, "default-run"),
        token_id="def-tok-1",
    )

    ns = factory.execution.begin_node_state(
        token_id=token.token_id,
        node_id="src-node",
        step_index=0,
        input_data={"x": 1},
        member_token=leader_coordination_token(factory, "default-run").membership,
    )

    with db.engine.connect() as conn:
        row_back = conn.execute(select(node_states_table).where(node_states_table.c.state_id == ns.state_id)).fetchone()

    assert row_back is not None
    assert row_back.resume_checkpoint_id is None


def test_token_work_items_barrier_blocked_at_defaults_to_none() -> None:
    """A freshly created token_work_items row has barrier_blocked_at IS NULL.

    Epoch 20 (additive half): nothing writes the column yet — Task 1.3 adds the
    repo verb that stamps it when a token blocks at a barrier. NULL = the work
    item never blocked at a barrier.
    """
    setup = make_recorder_with_run(run_id="barrier-run", source_node_id="src-node")
    db = setup.db
    factory = setup.factory

    # Satisfy the (token_id, run_id) / (row_id, run_id) FK chain
    row, token = factory.data_flow.create_row_with_token(
        "src-node",
        row_index=0,
        data={"x": 1},
        row_id="bar-row-1",
        source_row_index=0,
        ingest_sequence=0,
        token_id="bar-tok-1",
        coordination_token=leader_coordination_token(factory, "barrier-run"),
    )

    # Insert a minimal work item directly — existing call-site shape, no barrier_blocked_at
    now = datetime.now(UTC)
    with db.engine.begin() as conn:
        conn.execute(
            token_work_items_table.insert().values(
                work_item_id="bar-wi-1",
                run_id="barrier-run",
                token_id=token.token_id,
                row_id=row.row_id,
                step_index=0,
                ingest_sequence=0,
                row_payload_json="{}",
                status="ready",
                attempt=0,
                available_at=now,
                created_at=now,
                updated_at=now,
                lineage_path_json="[]",
            )
        )

    with db.engine.connect() as conn:
        row_back = conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == "bar-wi-1")).fetchone()

    assert row_back is not None
    assert row_back.barrier_blocked_at is None


def test_checkpoints_barrier_scalars_json_defaults_to_none() -> None:
    """A freshly created checkpoint row has barrier_scalars_json IS NULL.

    Epoch 20 (additive half): nothing writes the column yet — Task 1.2 shrinks
    the checkpoint row to carry scalar barrier metadata here.
    """
    setup = make_recorder_with_run(run_id="ck-null-run", source_node_id="src-node")
    db = setup.db

    ck_id = "ck-null-1"
    with db.engine.begin() as conn:
        conn.execute(
            checkpoints_table.insert().values(
                checkpoint_id=ck_id,
                run_id="ck-null-run",
                sequence_number=1,
                created_at=datetime.now(UTC),
                upstream_topology_hash="a" * 64,
                format_version=4,
            )
        )

    with db.engine.connect() as conn:
        row_back = conn.execute(select(checkpoints_table).where(checkpoints_table.c.checkpoint_id == ck_id)).fetchone()

    assert row_back is not None
    assert row_back.barrier_scalars_json is None
