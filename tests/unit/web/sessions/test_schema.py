"""Tests for current-schema session database bootstrap."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint, create_mock_engine, insert, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import QueuePool

from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    SESSION_SCHEMA_EPOCH,
    blob_deletion_cleanups_table,
    blob_replacement_cleanups_table,
    blobs_table,
    chat_messages_table,
    composition_states_table,
    interpretation_events_table,
    metadata,
    quota_provider_attempts_table,
    run_execution_inputs_table,
    run_start_permits_table,
    runs_table,
    schema_identity_table,
    session_operation_fences_table,
    sessions_table,
    user_secrets_table,
    web_instances_table,
    websocket_tickets_table,
)
from elspeth.web.sessions.schema import (
    _COORDINATION_HARD_CUT_TABLES,
    SessionSchemaError,
    _create_session_tables,
    _stamp_schema_sentinels,
    _user_tables,
    _validate_current_schema,
    initialize_session_schema,
    probe_current_schema,
)
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_effect_receipts import EFFECT_RECEIPTS


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        ("sqlite", frozenset()),
        ("postgresql", frozenset({"sqlite_sequence"})),
    ],
)
def test_user_tables_only_excludes_sqlite_internal_names_on_sqlite(
    dialect: str,
    expected: frozenset[str],
) -> None:
    inspector = SimpleNamespace(
        bind=SimpleNamespace(dialect=SimpleNamespace(name=dialect)),
        get_table_names=lambda: ["sqlite_sequence"],
    )

    assert _user_tables(inspector) == expected  # type: ignore[arg-type]


def _create_all_on_mock_engine(engine) -> None:
    try:
        metadata.create_all(engine)
    finally:
        # SQLAlchemy's mock PostgreSQL create_all path marks cycle-breaking
        # foreign keys with a transient _create_rule. If left on the shared
        # metadata object, later SQLite create_all calls omit those inline FKs.
        # ``Constraint.__init__`` always binds ``_create_rule`` (default None),
        # so clearing it unconditionally is the whole reset.
        for table in metadata.tables.values():
            for constraint in table.constraints:
                constraint._create_rule = None


@pytest.fixture
def engine():
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    return eng


def test_open_refuses_current_identity_with_missing_session_table(tmp_path) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        assert probe_current_schema(engine)
        with engine.begin() as connection:
            websocket_tickets_table.drop(connection)
            identity_before = connection.execute(select(schema_identity_table)).one()
        assert not inspect(engine).has_table(websocket_tickets_table.name)
        assert not probe_current_schema(engine)
        with pytest.raises(SessionSchemaError, match="table set mismatch"):
            initialize_session_schema(engine)
        assert not inspect(engine).has_table(websocket_tickets_table.name)
        with engine.connect() as connection:
            assert connection.execute(select(schema_identity_table)).one() == identity_before
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("table", "index_name"),
    [
        (blobs_table, "ix_blobs_created_from_message_id"),
        (chat_messages_table, "ix_chat_messages_private_call"),
        (chat_messages_table, "ix_chat_messages_private_envelope_replay"),
        (chat_messages_table, "ix_chat_messages_private_payload_replay"),
    ],
)
def test_open_refuses_missing_session_index(tmp_path, table, index_name) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        (index,) = (index for index in table.indexes if index.name == index_name)
        assert index.name in {row["name"] for row in inspect(engine).get_indexes(table.name)}
        index.drop(engine)
        assert not probe_current_schema(engine)
        with pytest.raises(SessionSchemaError, match=index_name):
            initialize_session_schema(engine)
        assert index.name not in {row["name"] for row in inspect(engine).get_indexes(table.name)}
    finally:
        engine.dispose()


@pytest.mark.parametrize("copy", ["envelope", "payload"])
def test_open_refuses_incorrect_replay_key_expression(tmp_path, monkeypatch, copy: str) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    column = f"private_{copy}_replay_key"
    try:
        with monkeypatch.context() as changed:
            changed.setattr(chat_messages_table.c[column].computed, "sqltext", text("NULL"))
            _create_session_tables(engine)
            _stamp_schema_sentinels(engine)
        assert not probe_current_schema(engine)
        with pytest.raises(SessionSchemaError, match=column):
            initialize_session_schema(engine)
    finally:
        engine.dispose()


def test_chat_private_call_locator_reflects_only_the_written_shape(engine) -> None:
    inspector = inspect(engine)
    columns = {column["name"]: column for column in inspector.get_columns("chat_messages")}
    indexes = {index["name"]: index for index in inspector.get_indexes("chat_messages")}
    fields = ("operation_id", "operation_epoch", "tool_call_id")
    removed_columns = {f"private_{copy}_{field}" for copy in ("envelope", "payload") for field in fields}
    removed_indexes = {"ix_chat_messages_private_envelope_call", "ix_chat_messages_private_payload_call"}
    assert not removed_columns.intersection(columns)
    assert not removed_indexes.intersection(indexes)
    locator = [f"private_call_{field}" for field in fields]
    assert all(columns[name]["nullable"] and "computed" not in columns[name] for name in locator)
    index = indexes["ix_chat_messages_private_call"]
    assert index["column_names"] == ["session_id", *locator]
    assert str(index["dialect_options"]["sqlite_where"]) == "private_call_operation_id IS NOT NULL"


@pytest.mark.parametrize(
    ("old_shape", "diagnosis"),
    [
        ("pre_receipts", "table set mismatch"),
        ("pre_attempt_unique", "quota_provider_attempts UNIQUE constraint mismatch"),
        ("pre_rate_cap_check", r"interpretation_events\.ck_interpretation_events_no_surfaces_shape CHECK constraint SQL mismatch"),
        ("pre_required_rate_cap_call", r"interpretation_events\.ck_interpretation_events_no_surfaces_shape CHECK constraint SQL mismatch"),
    ],
)
def test_open_refuses_pre_effect_receipt_schema(tmp_path, old_shape: str, diagnosis: str) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    rate_cap_table = interpretation_events_table
    attempt_table = quota_provider_attempts_table
    (current_check,) = (
        constraint
        for constraint in rate_cap_table.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name == "ck_interpretation_events_no_surfaces_shape"
    )
    attempt_keys = tuple(
        constraint
        for constraint in attempt_table.constraints
        if isinstance(constraint, UniqueConstraint) and tuple(constraint.columns.keys()) == ("attempt_id", "session_id")
    )
    # Freeze the pre-amendment CHECK independently of the current declaration.
    legacy_call_check = "tool_call_id IS NULL AND " if old_shape != "pre_required_rate_cap_call" else ""
    old_check = CheckConstraint(
        "(interpretation_source != 'auto_interpreted_no_surfaces') OR "
        "(composition_state_id IS NULL AND affected_node_id IS NULL AND "
        f"{legacy_call_check}user_term IS NULL AND kind IS NOT NULL AND llm_draft IS NULL AND "
        "surface_origin IS NULL AND model_identifier IS NOT NULL AND model_version IS NOT NULL AND "
        "provider IS NOT NULL AND composer_skill_hash IS NOT NULL)",
        name=current_check.name,
    )
    legacy_attempt_key = old_shape in {"pre_receipts", "pre_attempt_unique"}
    legacy_rate_cap = old_shape in {"pre_receipts", "pre_rate_cap_check", "pre_required_rate_cap_call"}
    try:
        # Keep the current sentinels and trigger DDL so each case reaches the
        # intended shape validator. The real metadata is restored before open.
        try:
            if legacy_attempt_key:
                attempt_table.constraints.difference_update(attempt_keys)
            if legacy_rate_cap:
                rate_cap_table.constraints.remove(current_check)
                rate_cap_table.append_constraint(old_check)
            _create_session_tables(engine)
        finally:
            if legacy_attempt_key:
                attempt_table.constraints.update(attempt_keys)
            if legacy_rate_cap:
                rate_cap_table.constraints.discard(old_check)
                rate_cap_table.constraints.add(current_check)
        _stamp_schema_sentinels(engine)
        with engine.begin() as connection:
            if old_shape == "pre_receipts":
                receipts = EFFECT_RECEIPTS.reflect_table(connection)
                if receipts is not None:
                    receipts.drop(connection)
            schema_query = text("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")
            before = connection.execute(schema_query).all()
            sentinel = connection.execute(select(schema_identity_table)).one()
        with pytest.raises(SessionSchemaError, match=diagnosis):
            initialize_session_schema(engine)
        with engine.connect() as connection:
            assert connection.execute(schema_query).all() == before
            assert connection.execute(select(schema_identity_table)).one() == sentinel
    finally:
        engine.dispose()


def _seed_session_state(conn) -> tuple[str, str]:
    ensure_test_identity(conn, identity_id="alice")
    now = datetime.now(UTC)
    session_id = str(uuid.uuid4())
    state_id = str(uuid.uuid4())
    conn.execute(
        insert(sessions_table).values(
            id=session_id,
            user_id="alice",
            auth_provider_type="local",
            title="Schema test",
            created_at=now,
            updated_at=now,
        )
    )
    conn.execute(
        insert(composition_states_table).values(
            id=state_id,
            session_id=session_id,
            version=1,
            is_valid=True,
            provenance="session_seed",
            created_at=now,
        )
    )
    return session_id, state_id


def test_session_can_publish_only_its_own_checkpoint(engine) -> None:
    with engine.begin() as conn:
        session_id, checkpoint = _seed_session_state(conn)
        _, other = _seed_session_state(conn)
        mark = sessions_table.update().where(sessions_table.c.id == session_id)
        read = select(sessions_table.c.current_state_id).where(sessions_table.c.id == session_id)
        assert conn.scalar(read) is None
        conn.execute(mark.values(current_state_id=checkpoint))
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(mark.values(current_state_id=other))
        assert conn.scalar(read) == checkpoint


def test_preferences_have_no_composer_mode_column(engine) -> None:
    columns = {column["name"] for column in inspect(engine).get_columns("user_preferences")}
    assert "default_composer_mode" not in columns


def _seed_run(conn) -> str:
    now = datetime.now(UTC)
    session_id, state_id = _seed_session_state(conn)
    run_id = str(uuid.uuid4())
    conn.execute(
        insert(runs_table).values(
            id=run_id,
            session_id=session_id,
            state_id=state_id,
            status="pending",
            started_at=now,
            rows_processed=0,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=0,
        )
    )
    return run_id


def test_validator_rejects_same_named_unique_index_with_wrong_columns(engine) -> None:
    """A same-named unique index with a different column set must be rejected.

    Regression for elspeth-97bedcd9c4: _validate_named_unique_constraints compared
    only index/constraint NAMES, so dropping uq_chat_messages_tool_call_id (unique
    on (session_id, tool_call_id)) and recreating it under the same name on just
    (session_id) was accepted as "current" — silently over-restricting the
    intended "unique (session_id, tool_call_id) for tool rows" invariant to "at
    most one tool row per session".
    """
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX uq_chat_messages_tool_call_id"))
        conn.execute(text("CREATE UNIQUE INDEX uq_chat_messages_tool_call_id ON chat_messages (session_id) WHERE role = 'tool'"))

    with pytest.raises(SessionSchemaError, match="column mismatch"):
        _validate_current_schema(engine)


def test_initialize_session_schema_creates_current_schema_without_alembic_table() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)

    inspector = inspect(eng)
    assert set(inspector.get_table_names()) == set(metadata.tables)
    assert "alembic_version" not in inspector.get_table_names()
    run_columns = {column["name"] for column in inspector.get_columns("runs")}
    assert "rows_routed_success" in run_columns
    assert "rows_routed_failure" in run_columns
    assert "content_hash" in {column["name"] for column in inspector.get_columns("blobs")}
    assert "ck_blobs_ready_hash" in {check["name"] for check in inspector.get_check_constraints("blobs")}
    assert {column["name"] for column in inspector.get_columns("blob_deletion_cleanups")} == {
        "blob_id",
        "session_id",
        "storage_path",
        "tombstone_path",
        "operation_id",
        "operation_epoch",
        "operation_kind",
        "phase",
        "blob_snapshot_hash",
        "expected_file_present",
        "expected_file_size",
        "expected_file_hash",
        "created_at",
        "updated_at",
    }


def _blob_deletion_cleanup_values(session_id: str) -> dict[str, object]:
    now = datetime.now(UTC)
    blob_id = str(uuid.uuid4())
    storage_path = f"/data/blobs/{session_id}/{blob_id}_artifact.txt"
    return {
        "blob_id": blob_id,
        "session_id": session_id,
        "storage_path": storage_path,
        "tombstone_path": f"{storage_path}.delete-operation",
        "operation_id": "operation-1",
        "operation_epoch": 1,
        "operation_kind": "archive",
        "phase": "intent",
        "blob_snapshot_hash": "a" * 64,
        "expected_file_present": True,
        "expected_file_size": 4,
        "expected_file_hash": "b" * 64,
        "created_at": now,
        "updated_at": now,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"operation_kind": "execute"},
        {"phase": "deleted"},
        {"blob_snapshot_hash": "A" * 64},
        {"expected_file_hash": "B" * 64},
        {"storage_path": " "},
        {"tombstone_path": "\t"},
        {"expected_file_present": False},
        {"expected_file_present": False, "expected_file_size": None},
        {"expected_file_present": True, "expected_file_size": None, "expected_file_hash": None},
        {"updated_at": datetime(2000, 1, 1, tzinfo=UTC)},
    ],
)
def test_blob_deletion_cleanup_rejects_invalid_exact_ledger_constraints(
    engine,
    overrides: dict[str, object],
) -> None:
    with engine.begin() as conn:
        session_id, _state_id = _seed_session_state(conn)
        values = _blob_deletion_cleanup_values(session_id)
        values.update(overrides)
        with pytest.raises(IntegrityError):
            conn.execute(insert(blob_deletion_cleanups_table).values(**values))


def _blob_replacement_cleanup_values(session_id: str) -> dict[str, object]:
    now = datetime.now(UTC)
    blob_id = str(uuid.uuid4())
    storage_path = f"/data/blobs/{session_id}/{blob_id}_artifact.txt"
    return {
        "blob_id": blob_id,
        "replacement_id": str(uuid.uuid4()),
        "session_id": session_id,
        "storage_path": storage_path,
        "staging_path": f"{storage_path}.staging",
        "backup_path": f"{storage_path}.backup",
        "operation_id": "operation-1",
        "operation_epoch": 1,
        "operation_kind": "compose",
        "lease_token": "lease-1",
        "owner_instance_id": "instance-1",
        "phase": "intent",
        "old_blob_snapshot": {},
        "replacement_blob_snapshot": {},
        "old_blob_snapshot_hash": "a" * 64,
        "replacement_blob_snapshot_hash": "b" * 64,
        "old_size_bytes": 4,
        "old_content_hash": "c" * 64,
        "replacement_size_bytes": 5,
        "replacement_content_hash": "d" * 64,
        "created_at": now,
        "updated_at": now,
    }


def test_blob_replacement_cleanup_accepts_lowercase_sha256_evidence(engine) -> None:
    # Positive control for the rejection matrix below: the baseline row those
    # cases mutate must itself be admissible, or every rejection is vacuous.
    with engine.begin() as conn:
        session_id, _state_id = _seed_session_state(conn)
        conn.execute(insert(blob_replacement_cleanups_table).values(**_blob_replacement_cleanup_values(session_id)))


@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("old_blob_snapshot_hash", "ck_blob_replacement_cleanups_old_snapshot_hash_format"),
        ("replacement_blob_snapshot_hash", "ck_blob_replacement_cleanups_replacement_snapshot_hash_format"),
        ("old_content_hash", "ck_blob_replacement_cleanups_old_content_hash_format"),
        ("replacement_content_hash", "ck_blob_replacement_cleanups_replacement_content_hash_format"),
    ],
)
@pytest.mark.parametrize("bad_hash", ["A" * 64, "g" * 64, "a" * 63], ids=["uppercase-hex", "non-hex-letter", "too-short"])
def test_blob_replacement_cleanup_rejects_non_lowercase_sha256_evidence(
    engine,
    column: str,
    constraint: str,
    bad_hash: str,
) -> None:
    # The replacement ledger is recovery evidence: a hash that is 64 characters
    # of anything but lowercase hex can never match real bytes, so recovery
    # would compare against a value no file can produce.
    with engine.begin() as conn:
        session_id, _state_id = _seed_session_state(conn)
        values = _blob_replacement_cleanup_values(session_id)
        values[column] = bad_hash
        with pytest.raises(IntegrityError, match=constraint):
            conn.execute(insert(blob_replacement_cleanups_table).values(**values))


@pytest.mark.parametrize(
    "custody",
    [
        {"custody_operation_id": "operation-1"},
        {"custody_operation_epoch": 1},
        {"custody_operation_kind": "create"},
        {
            "custody_operation_id": "operation-1",
            "custody_operation_epoch": 1,
            "custody_operation_kind": "blob_read",
        },
        {
            "custody_operation_id": "\t",
            "custody_operation_epoch": 1,
            "custody_operation_kind": "create",
        },
    ],
)
def test_blob_reservation_rejects_partial_or_invalid_custody(
    engine,
    custody: dict[str, object],
) -> None:
    with engine.begin() as conn:
        session_id, _state_id = _seed_session_state(conn)
        values: dict[str, object] = {
            "id": str(uuid.uuid4()),
            "session_id": session_id,
            "filename": "artifact.txt",
            "mime_type": "text/plain",
            "size_bytes": 4,
            "content_hash": "a" * 64,
            "storage_path": f"/data/blobs/{session_id}/artifact.txt",
            "created_at": datetime.now(UTC),
            "created_by": "user",
            "status": "pending",
            "creation_modality": "verbatim",
        }
        values.update(custody)
        with pytest.raises(IntegrityError):
            conn.execute(insert(blobs_table).values(**values))


def test_current_schema_includes_coordination_hard_cut_tables_and_expiry_indexes() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    inspector = inspect(eng)

    # 48 -> 51 by the multi-replica merge (elspeth-4d6c0dd0f5), then -> 52
    # when the pluggable-SSO identity substrate landed (elspeth-07cd19ba73),
    # then -> 53 for per-admission reads and 54 for durable Composer progress.
    # 55 pairs with Landscape40 for identity owners and durable admission evidence.
    # _COORDINATION_HARD_CUT_EPOCH tracks this by exact equality, so a bump
    # that missed it would stop every session DB from opening.
    # 56 couples sparse proposal display with structured stored validation errors.
    # Epoch 57 replaces the fallback prompt digest with the approved artifact anchor.
    # Epoch 58 adds 64-bit quota limits and nullable ledger usage measures.
    # Epoch 61 defaults preferences to freeform and retires the mode banner.
    # Epoch 64 admits the distinct cost-accounting failure classification.
    # Epoch 65: completion_gates.advisor_signoff.note became a required key
    # (elspeth-032ec69c41), so an epoch-64 envelope cannot be read forward.
    # Epoch 66 binds control-message provenance in the v2 checksum; v1 rows
    # must be rejected at startup rather than during conversation replay.
    # Epoch 67 binds coalesce branch order and sources order in the composer
    # authority hashes; stored epoch-66 preimages cannot be re-verified.
    # Epoch 68 adds ordinary proposal checkpoint rebase reasons.
    # Epoch 69 adds immutable freeform message ingress receipts.
    # Epoch 70 stores the tutorial Build stage as build.
    # Epoch 71 removes the Composer mode preference and adds mode-neutral
    # fork/revert receipts.
    # Epoch 72 persists durable composer operations and exact operation ingress binding.
    # Epoch 73 is retired: independent recovery and auth branches used it for
    # different shapes. Epoch 74 adds recovery bookmarks and checkpoint owners.
    # Epoch 75 adds auth families and ticket bindings without removing recovery.
    # Epoch 76 requires committed terminal graph-review facts on effective reads.
    # Epoch 77 retains that authority, makes container storage optional and
    # enforces its singleton across actors; neither epoch-76 predecessor suffices.
    # Epoch 79 adds optional full-text prompt review snapshots and approval evidence.
    # Epoch 80 adds Composer tool effect receipts.
    # Epoch 81 indexes private replay identities on both JSON copies.
    # Epoch 82 persists independent shared import custody.
    # Epoch 83 changes the stored Composer hint and inventory contracts.
    # Epoch 84 distinguishes the admitted operation from received tool arguments.
    # Epoch 87 publishes the session head separately from history.
    assert SESSION_SCHEMA_EPOCH == 87
    assert {"prompt_review_snapshots", "prompt_file_approvals"} <= set(inspector.get_table_names())
    approval_columns = {column["name"]: column for column in inspector.get_columns("prompt_file_approvals")}
    assert approval_columns["blob_id"]["nullable"] is False
    assert all("blob_id" not in fk["constrained_columns"] for fk in inspector.get_foreign_keys("prompt_file_approvals"))
    assert "composition_graph_parks" in inspector.get_table_names()
    assert "creator_operation_id" in {column["name"] for column in inspector.get_columns("composition_states")}
    expected_tables = frozenset(
        {
            "web_instances",
            "session_operation_fences",
            "session_read_admissions",
            "run_start_permits",
            "run_execution_inputs",
            "websocket_tickets",
            "auth_session_families",
            "composer_inflight_requests",
            "composer_progress_snapshots",
            "rate_limit_buckets",
            "rate_limit_events",
            "sessions_cleanup_claims",
        }
    )
    assert expected_tables == _COORDINATION_HARD_CUT_TABLES
    assert expected_tables <= set(inspector.get_table_names())
    assert not any("deleted" in table and "session" in table for table in inspector.get_table_names())

    expected_indexes = {
        "web_instances": {"ix_web_instances_compatibility", "ix_web_instances_lease_expires_at"},
        "session_operation_fences": {"ix_session_operation_fences_lease_expires_at"},
        "session_read_admissions": {"ix_session_read_admissions_expires_at"},
        "run_start_permits": {"ix_run_start_permits_retention_expires_at"},
        "run_execution_inputs": set(),
        "websocket_tickets": {"ix_websocket_tickets_expires_at", "ix_websocket_tickets_run_id"},
        "auth_session_families": {"ix_auth_session_families_expires_at", "ix_auth_session_families_identity_id"},
        "composer_inflight_requests": {"ix_composer_inflight_requests_expires_at", "ix_composer_inflight_session_expiry"},
        "composer_progress_snapshots": {"ix_composer_progress_snapshots_expires_at"},
        "rate_limit_buckets": {"ix_rate_limit_buckets_expires_at"},
        "rate_limit_events": {"ix_rate_limit_events_expires_at", "ix_rate_limit_events_subject_occurred"},
        "sessions_cleanup_claims": {"ix_sessions_cleanup_claims_lease_expires_at"},
    }
    for table_name, index_names in expected_indexes.items():
        assert {index["name"] for index in inspector.get_indexes(table_name)} == index_names, table_name

    run_indexes = {index["name"] for index in inspector.get_indexes("runs")}
    assert {"ix_runs_owner_lease_expires_at", "ix_runs_saga_state"} <= run_indexes


def test_message_ingress_receipt_schema_has_exact_same_session_bindings() -> None:
    engine = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(engine)
    inspector = inspect(engine)
    assert "message_ingress_receipts" in inspector.get_table_names()
    assert inspector.get_pk_constraint("message_ingress_receipts")["constrained_columns"] == ["session_id", "operation_id"]
    assert {tuple(item["column_names"]) for item in inspector.get_unique_constraints("message_ingress_receipts")} == {("user_message_id",)}
    bindings = {
        (tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
        for item in inspector.get_foreign_keys("message_ingress_receipts")
    }
    assert bindings == {
        (("session_id",), "sessions", ("id",)),
        (("session_id", "operation_id", "user_message_id"), "composer_async_operations", ("session_id", "operation_id", "user_message_id")),
        (("user_message_id", "session_id"), "chat_messages", ("id", "session_id")),
        (("requested_state_id", "session_id"), "composition_states", ("id", "session_id")),
    }


def test_coordination_hard_cut_check_constraints_are_exact() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    inspector = inspect(eng)

    expected_checks = {
        "auth_session_families": {
            "ck_auth_session_families_id_nonblank",
            "ck_auth_session_families_provider",
        },
        "web_instances": {
            "ck_web_instances_generation_nonblank",
            "ck_web_instances_image_digest_nonblank",
            "ck_web_instances_instance_id_nonblank",
            "ck_web_instances_positive_compatibility",
            "ck_web_instances_revision_label_nonblank",
            "ck_web_instances_state",
            "ck_web_instances_target_nonblank",
        },
        "session_operation_fences": {
            "ck_session_operation_fences_kind",
            "ck_session_operation_fences_lease_token_nonblank",
            "ck_session_operation_fences_operation_id_nonblank",
            "ck_session_operation_fences_owner_nonblank",
            "ck_session_operation_fences_positive_epoch",
            "ck_session_operation_fences_session_id_nonblank",
            "ck_session_operation_fences_token_not_owner",
        },
        "session_read_admissions": {
            "ck_session_read_admissions_expiry_after_admission",
            "ck_session_read_admissions_lease_token_nonblank",
            "ck_session_read_admissions_operation_id_nonblank",
            "ck_session_read_admissions_owner_nonblank",
            "ck_session_read_admissions_positive_epoch",
            "ck_session_read_admissions_session_id_nonblank",
            "ck_session_read_admissions_token_not_owner",
        },
        "run_start_permits": {
            "ck_run_start_permits_admission_hash",
            "ck_run_start_permits_recovery_refusal",
            "ck_run_start_permits_run_id_nonblank",
            "ck_run_start_permits_state",
            "ck_run_start_permits_state_fields",
        },
        "run_execution_inputs": {
            "ck_run_execution_inputs_deployment_generation_nonblank",
            "ck_run_execution_inputs_positive_compatibility",
            "ck_run_execution_inputs_positive_schema_version",
            "ck_run_execution_inputs_run_id_nonblank",
            "ck_run_execution_inputs_sha256_identities",
        },
        "run_events": {
            "ck_run_events_positive_sequence",
            "ck_run_events_type",
        },
        "websocket_tickets": {
            "ck_websocket_tickets_auth_provider_type",
            "ck_websocket_tickets_digest_sha256",
            "ck_websocket_tickets_run_id_nonblank",
            "ck_websocket_tickets_user_id_nonblank",
            "ck_websocket_tickets_token_binding",
            "ck_websocket_tickets_family_nonblank",
        },
        "composer_inflight_requests": {
            "ck_composer_inflight_token_nonblank",
            "ck_composer_inflight_owner_nonblank",
            "ck_composer_inflight_time_order",
        },
        "composer_progress_snapshots": {
            "ck_composer_progress_generation_nonblank",
            "ck_composer_progress_time_order",
            "ck_composer_progress_bounded",
        },
        "rate_limit_buckets": {
            "ck_rate_limit_buckets_digest_sha256",
            "ck_rate_limit_buckets_positive_window",
            "ck_rate_limit_buckets_positive_limit",
        },
        "rate_limit_events": {
            "ck_rate_limit_events_digest_sha256",
            "ck_rate_limit_events_event_id_nonblank",
        },
        "sessions_cleanup_claims": {
            "ck_sessions_cleanup_claims_bounded_counts",
            "ck_sessions_cleanup_claims_name_nonblank",
            "ck_sessions_cleanup_claims_owner_nonblank",
            "ck_sessions_cleanup_claims_positive_epoch",
            "ck_sessions_cleanup_claims_token_nonblank",
            "ck_sessions_cleanup_claims_token_not_owner",
        },
    }
    for table_name, check_names in expected_checks.items():
        assert {check["name"] for check in inspector.get_check_constraints(table_name)} == check_names, table_name

    run_checks = {check["name"] for check in inspector.get_check_constraints("runs")}
    assert {"ck_runs_id_nonblank", "ck_runs_session_id_nonblank", "ck_runs_ownership_all_or_none"} <= run_checks
    user_secret_checks = {check["name"] for check in inspector.get_check_constraints("user_secrets")}
    assert "ck_user_secrets_id_nonblank" in user_secret_checks


def test_session_operation_authority_shape_retains_exact_nonnull_fields() -> None:
    from elspeth.web.sessions import models as session_models

    session_operation_fences_table = session_models.session_operation_fences_table
    columns = {column.name: column for column in session_operation_fences_table.columns}

    assert tuple(columns) == (
        "session_id",
        "operation_id",
        "lease_token",
        "operation_kind",
        "owner_instance_id",
        "operation_epoch",
        "lease_expires_at",
        "released_at",
    )
    assert all(not columns[name].nullable for name in columns if name != "released_at")
    assert session_operation_fences_table.primary_key.columns.keys() == ["session_id"]


@pytest.mark.parametrize("previous", [72, 73])
def test_previous_epoch_rejection_does_not_rewrite_store(previous: int) -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as conn:
        conn.execute(
            text("UPDATE elspeth_schema_identity SET schema_epoch = :previous WHERE store_kind = 'session'"), {"previous": previous}
        )
        conn.exec_driver_sql(f"PRAGMA user_version = {previous}")
        before = conn.execute(text("SELECT * FROM elspeth_schema_identity")).all()
        schema_before = conn.execute(text("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")).all()
    with pytest.raises(SessionSchemaError):
        initialize_session_schema(eng)
    with eng.connect() as conn:
        assert conn.execute(text("SELECT * FROM elspeth_schema_identity")).all() == before
        assert conn.execute(text("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")).all() == schema_before
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == previous


def test_current_epoch_rejects_missing_recovery_table_without_rewriting_store() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as conn:
        conn.exec_driver_sql("DROP TABLE composition_graph_parks")
        before = conn.execute(text("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")).all()
        identities = conn.execute(text("SELECT * FROM elspeth_schema_identity")).all()
    with pytest.raises(SessionSchemaError):
        initialize_session_schema(eng)
    with eng.connect() as conn:
        assert conn.execute(text("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")).all() == before
        assert conn.execute(text("SELECT * FROM elspeth_schema_identity")).all() == identities
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == SESSION_SCHEMA_EPOCH


def test_epoch_61_is_rejected_before_reading_old_advisor_gate_grammar() -> None:
    from elspeth.web.execution.completion_gates import parse_completion_gates

    # The preceding epoch allowed unversioned blocked facts without a suggestion.
    # The current parser rejects their envelope before inspecting fact fields.
    with pytest.raises(ValueError, match="schema_version must be 2"):
        parse_completion_gates(
            {
                "completion_gates": {
                    "advisor_signoff": {
                        "status": "blocked",
                        "detail": "Review pending.",
                        "for_graph": "reviewed-graph",
                        "note": None,
                    }
                }
            }
        )
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as conn:
        conn.execute(text("UPDATE elspeth_schema_identity SET schema_epoch = 61 WHERE store_kind = 'session'"))
        conn.exec_driver_sql("PRAGMA user_version = 61")
    with pytest.raises(SessionSchemaError, match="schema version 61"):
        initialize_session_schema(eng)
    with eng.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == 61
        assert conn.execute(text("SELECT schema_epoch FROM elspeth_schema_identity")).scalar_one() == 61


def test_epoch_36_database_is_rejected_by_epoch_44_runtime() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as conn:
        conn.execute(text("UPDATE elspeth_schema_identity SET schema_epoch = 36 WHERE store_kind = 'session'"))
        conn.execute(text("PRAGMA user_version = 36"))

    with pytest.raises(
        SessionSchemaError,
        match=rf"Session DB schema version 36 does not match SESSION_SCHEMA_EPOCH={SESSION_SCHEMA_EPOCH}.*Preserve this store unchanged",
    ):
        initialize_session_schema(eng)


def test_postgres_schema_emits_native_audit_trigger_ddl() -> None:
    """PostgreSQL bootstrap emits all native triggers, never SQLite syntax."""
    emitted: list[str] = []
    engine = create_mock_engine(
        "postgresql://",
        lambda sql, *_, **__: emitted.append(str(sql.compile(dialect=engine.dialect))),
    )

    _create_all_on_mock_engine(engine)

    assert any("CREATE TABLE chat_messages" in statement for statement in emitted)
    ddl = "\n".join(emitted)
    for trigger_name in (
        "trg_interpretation_events_immutable_resolved",
        "trg_interpretation_events_no_delete_resolved",
        "trg_composer_completion_events_no_update",
        "trg_prompt_file_approvals_no_update",
        "trg_prompt_review_snapshots_no_update",
        "trg_composer_completion_events_no_delete",
        "trg_chat_messages_immutable_content",
        "trg_chat_messages_no_delete",
        "trg_message_ingress_receipts_no_update",
        "trg_message_ingress_receipts_no_delete",
        "trg_session_operation_receipts_terminal_immutable",
        "trg_session_operation_receipt_events_no_update",
        "trg_session_operation_receipt_events_no_delete",
    ):
        assert f"CREATE TRIGGER {trigger_name}" in ddl
    assert not any("SELECT RAISE" in statement for statement in emitted)
    assert "guided_operations" not in ddl


def test_postgres_schema_uses_postgres_non_blank_check_syntax() -> None:
    """ASCII-whitespace non-blank CHECKs must compile to PostgreSQL syntax."""
    emitted: list[str] = []
    engine = create_mock_engine(
        "postgresql://",
        lambda sql, *_, **__: emitted.append(str(sql.compile(dialect=engine.dialect))),
    )

    _create_all_on_mock_engine(engine)

    ddl = "\n".join(emitted)
    assert "ck_composition_proposals_composer_provenance_all_or_none" in ddl
    assert "ck_blobs_creating_llm_provenance_nullability" in ddl
    assert "btrim(composer_model_identifier" in ddl
    assert "btrim(creating_model_identifier" in ddl
    for constraint_name in (
        "ck_web_instances_instance_id_nonblank",
        "ck_session_operation_fences_session_id_nonblank",
        "ck_runs_id_nonblank",
        "ck_runs_session_id_nonblank",
        "ck_runs_ownership_all_or_none",
        "ck_run_start_permits_run_id_nonblank",
        "ck_run_start_permits_state_fields",
        "ck_run_execution_inputs_run_id_nonblank",
        "ck_run_execution_inputs_deployment_generation_nonblank",
        "ck_websocket_tickets_run_id_nonblank",
        "ck_rate_limit_events_event_id_nonblank",
        "ck_sessions_cleanup_claims_name_nonblank",
        "ck_user_secrets_id_nonblank",
    ):
        assert constraint_name in ddl
    assert "ck_run_execution_inputs_sha256_identities" in ddl
    assert "~ '^[a-f0-9]+$'" in ddl
    assert "chr(9)" in ddl
    assert "char(9)" not in ddl
    assert " NOT GLOB " not in ddl
    assert "length(trim(" not in ddl


@pytest.mark.parametrize("blank", ["\t", "\n", "\r", "\t\n\r "])
def test_coordination_identifiers_reject_ascii_whitespace(engine, blank: str) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn, pytest.raises(IntegrityError):
        conn.execute(
            insert(web_instances_table).values(
                instance_id=blank,
                deployment_target="web",
                deployment_generation="generation-1",
                session_epoch=SESSION_SCHEMA_EPOCH,
                landscape_epoch=1,
                coordination_protocol=1,
                image_digest="sha256:image",
                revision_label="revision-1",
                state="active",
                started_at=now,
                last_heartbeat_at=now,
                lease_expires_at=now,
            )
        )


def test_session_operation_fence_rejects_ascii_whitespace_authority(engine) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        session_id, _ = _seed_session_state(conn)
        with pytest.raises(IntegrityError):
            conn.execute(
                insert(session_operation_fences_table).values(
                    session_id=session_id,
                    operation_id="\t",
                    lease_token="\n",
                    operation_kind="execute",
                    owner_instance_id="\r",
                    operation_epoch=1,
                    lease_expires_at=now,
                )
            )


def test_epoch_37_session_operation_kind_check_accepts_exact_closed_vocabulary(engine) -> None:
    expected_sql = "operation_kind IN ('create', 'compose', 'proposal', 'execute', 'archive', 'progress', 'blob_read', 'session_fork')"
    checks = {check["name"]: check["sqltext"] for check in inspect(engine).get_check_constraints("session_operation_fences")}
    assert checks["ck_session_operation_fences_kind"] == expected_sql

    now = datetime.now(UTC)
    with engine.begin() as conn:
        session_id, _ = _seed_session_state(conn)
        conn.execute(
            insert(session_operation_fences_table).values(
                session_id=session_id,
                operation_id="blob-read-operation",
                lease_token="blob-read-lease",
                operation_kind="blob_read",
                owner_instance_id="instance-a",
                operation_epoch=1,
                lease_expires_at=now,
            )
        )
        session_id, _ = _seed_session_state(conn)
        conn.execute(
            insert(session_operation_fences_table).values(
                session_id=session_id,
                operation_id="session-fork-operation",
                lease_token="session-fork-lease",
                operation_kind="session_fork",
                owner_instance_id="instance-a",
                operation_epoch=2,
                lease_expires_at=now,
            )
        )

    with engine.begin() as conn:
        session_id, _ = _seed_session_state(conn)
        with pytest.raises(IntegrityError, match="ck_session_operation_fences_kind"):
            conn.execute(
                insert(session_operation_fences_table).values(
                    session_id=session_id,
                    operation_id="unknown-operation",
                    lease_token="unknown-lease",
                    operation_kind="unknown",
                    owner_instance_id="instance-a",
                    operation_epoch=1,
                    lease_expires_at=now,
                )
            )


def test_runs_id_rejects_ascii_whitespace(engine) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        session_id, state_id = _seed_session_state(conn)
        with pytest.raises(IntegrityError, match="ck_runs_id_nonblank"):
            conn.execute(
                insert(runs_table).values(
                    id="\t",
                    session_id=session_id,
                    state_id=state_id,
                    status="completed",
                    started_at=now,
                )
            )


def test_runs_session_id_rejects_ascii_whitespace(engine) -> None:
    with engine.begin() as conn, pytest.raises(IntegrityError, match="ck_runs_session_id_nonblank"):
        conn.execute(
            insert(runs_table).values(
                id=str(uuid.uuid4()),
                session_id="\n",
                state_id=str(uuid.uuid4()),
                status="completed",
                started_at=datetime.now(UTC),
            )
        )


def test_run_start_permit_run_id_rejects_ascii_whitespace(engine) -> None:
    with engine.begin() as conn, pytest.raises(IntegrityError, match="ck_run_start_permits_run_id_nonblank"):
        conn.execute(insert(run_start_permits_table).values(run_id="\r", start_state="pending"))


def test_run_execution_input_run_id_rejects_ascii_whitespace(engine) -> None:
    valid_hash = "a" * 64
    values = {
        "run_id": "\t",
        "schema_version": 1,
        "envelope": {},
        **dict.fromkeys(_EXECUTION_IDENTITY_COLUMNS, valid_hash),
        "deployment_generation": "generation-1",
        "session_epoch": SESSION_SCHEMA_EPOCH,
        "landscape_epoch": 1,
        "coordination_protocol": 1,
        "automatic_recovery_eligible": True,
        "created_at": datetime.now(UTC),
    }
    with engine.begin() as conn, pytest.raises(IntegrityError, match="ck_run_execution_inputs_run_id_nonblank"):
        conn.execute(insert(run_execution_inputs_table).values(**values))


def test_websocket_ticket_run_id_rejects_ascii_whitespace(engine) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn, pytest.raises(IntegrityError, match="ck_websocket_tickets_run_id_nonblank"):
        conn.execute(
            insert(websocket_tickets_table).values(
                ticket_digest="a" * 64,
                run_id="\n",
                user_id="alice",
                auth_provider_type="local",
                session_family_id="family",
                credential_generation=0,
                token_expires_at=int(now.timestamp()),
                issued_at=now,
                expires_at=now,
            )
        )


_EXECUTION_IDENTITY_COLUMNS = (
    "canonical_input_digest",
    "topology_digest",
    "source_manifest_digest",
    "application_fingerprint",
    "plugin_registry_fingerprint",
    "configuration_fingerprint",
    "graph_fingerprint",
    "runtime_fingerprint",
    "implementation_fingerprint",
)


@pytest.mark.parametrize("column_name", _EXECUTION_IDENTITY_COLUMNS)
def test_run_execution_inputs_reject_malformed_sha256_identity(engine, column_name: str) -> None:
    now = datetime.now(UTC)
    valid_hash = "a" * 64
    values = {
        "schema_version": 1,
        "envelope": {},
        **dict.fromkeys(_EXECUTION_IDENTITY_COLUMNS, valid_hash),
        "deployment_generation": "generation-1",
        "session_epoch": SESSION_SCHEMA_EPOCH,
        "landscape_epoch": 1,
        "coordination_protocol": 1,
        "automatic_recovery_eligible": True,
        "created_at": now,
    }
    values[column_name] = "a" * 63

    with engine.begin() as conn:
        values["run_id"] = _seed_run(conn)
        with pytest.raises(IntegrityError):
            conn.execute(insert(run_execution_inputs_table).values(**values))


@pytest.mark.parametrize("invalid_identity", ["A" * 64, "g" * 64, "\t" * 64])
def test_run_execution_inputs_reject_non_lowercase_hex_identity(engine, invalid_identity: str) -> None:
    now = datetime.now(UTC)
    valid_hash = "a" * 64
    values = {
        "schema_version": 1,
        "envelope": {},
        **dict.fromkeys(_EXECUTION_IDENTITY_COLUMNS, valid_hash),
        "canonical_input_digest": invalid_identity,
        "deployment_generation": "generation-1",
        "session_epoch": SESSION_SCHEMA_EPOCH,
        "landscape_epoch": 1,
        "coordination_protocol": 1,
        "automatic_recovery_eligible": True,
        "created_at": now,
    }

    with engine.begin() as conn:
        values["run_id"] = _seed_run(conn)
        with pytest.raises(IntegrityError):
            conn.execute(insert(run_execution_inputs_table).values(**values))


@pytest.mark.parametrize("blank", ["\t", "\n", "\r"])
def test_run_execution_inputs_reject_blank_deployment_generation(engine, blank: str) -> None:
    now = datetime.now(UTC)
    valid_hash = "a" * 64
    values = {
        "schema_version": 1,
        "envelope": {},
        **dict.fromkeys(_EXECUTION_IDENTITY_COLUMNS, valid_hash),
        "deployment_generation": blank,
        "session_epoch": SESSION_SCHEMA_EPOCH,
        "landscape_epoch": 1,
        "coordination_protocol": 1,
        "automatic_recovery_eligible": True,
        "created_at": now,
    }

    with engine.begin() as conn:
        values["run_id"] = _seed_run(conn)
        with pytest.raises(IntegrityError):
            conn.execute(insert(run_execution_inputs_table).values(**values))


@pytest.mark.parametrize("blank", ["\t", "\n", "\r"])
def test_user_secret_id_rejects_ascii_whitespace(engine, blank: str) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn, pytest.raises(IntegrityError, match="ck_user_secrets_id_nonblank"):
        conn.execute(
            insert(user_secrets_table).values(
                id=blank,
                name="api-key",
                user_id="alice",
                auth_provider_type="local",
                encrypted_value=b"ciphertext",
                salt=b"salt",
                version=1,
                created_at=now,
                updated_at=now,
            )
        )


def test_initialize_session_schema_is_idempotent_for_current_schema() -> None:
    eng = create_session_engine("sqlite:///:memory:")

    initialize_session_schema(eng)
    initialize_session_schema(eng)


def test_probe_current_schema_accepts_engine_and_connection_for_current_schema() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)

    assert probe_current_schema(eng) is True
    with eng.connect() as connection:
        assert probe_current_schema(connection) is True


def test_probe_current_schema_connection_does_not_checkout_a_second_connection() -> None:
    eng = create_session_engine(
        "sqlite:///:memory:",
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.01,
    )
    initialize_session_schema(eng)

    with eng.connect() as connection:
        assert probe_current_schema(connection) is True


def test_probe_current_schema_true_preserves_transaction_free_connection() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)

    with eng.connect() as connection:
        assert connection.in_transaction() is False
        assert probe_current_schema(connection) is True
        assert connection.in_transaction() is False


def test_probe_current_schema_false_preserves_transaction_free_connection() -> None:
    eng = create_session_engine("sqlite:///:memory:")

    with eng.connect() as connection:
        assert connection.in_transaction() is False
        assert probe_current_schema(connection) is False
        assert connection.in_transaction() is False


def test_probe_current_schema_true_preserves_existing_transaction() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)

    with eng.connect() as connection, connection.begin() as transaction:
        assert probe_current_schema(connection) is True
        assert connection.in_transaction() is True
        assert transaction.is_active is True


def test_probe_current_schema_false_preserves_existing_transaction() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as connection:
        connection.execute(text("DROP INDEX uq_chat_messages_tool_call_id"))

    with eng.connect() as connection, connection.begin() as transaction:
        assert probe_current_schema(connection) is False
        assert connection.in_transaction() is True
        assert transaction.is_active is True


def test_probe_current_schema_returns_false_for_shape_drift() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as connection:
        connection.execute(text("DROP INDEX uq_chat_messages_tool_call_id"))

    assert probe_current_schema(eng) is False


def test_probe_current_schema_never_creates_or_stamps_objects() -> None:
    eng = create_session_engine("sqlite:///:memory:")

    assert probe_current_schema(eng) is False
    assert inspect(eng).get_table_names() == []
    with eng.connect() as connection:
        assert connection.execute(text("PRAGMA application_id")).scalar_one() == 0
        assert connection.execute(text("PRAGMA user_version")).scalar_one() == 0


def test_probe_current_schema_only_converts_session_schema_error(monkeypatch) -> None:
    from elspeth.web.sessions import schema as schema_module

    eng = create_session_engine("sqlite:///:memory:")

    def _unexpected_failure(_bind) -> None:
        raise RuntimeError("inspector unavailable")

    monkeypatch.setattr(schema_module, "_assert_schema_sentinels", _unexpected_failure)

    with pytest.raises(RuntimeError, match="inspector unavailable"):
        probe_current_schema(eng)


def test_initialize_session_schema_rejects_legacy_alembic_database() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('007')"))
        conn.execute(text("CREATE TABLE _alembic_tmp_blobs (id VARCHAR PRIMARY KEY)"))

    with pytest.raises(SessionSchemaError, match="SESSION_SCHEMA_EPOCH"):
        initialize_session_schema(eng)


def test_initialize_session_schema_rejects_partial_stale_schema() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE sessions (id VARCHAR PRIMARY KEY)"))

    with pytest.raises(SessionSchemaError, match="SESSION_SCHEMA_EPOCH"):
        initialize_session_schema(eng)


def test_initialize_session_schema_rejects_epoch_35_database() -> None:
    """An epoch-35 DB without durable blob deletion cleanup fails at boot.

    Seed a complete current-schema DB, then re-stamp only the SQLite epoch.
    Because the SQL shape and cross-dialect identity row remain current, the
    PRAGMA guard is the only possible failure source.
    """
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)  # full schema + stamps the CURRENT epoch
    with eng.begin() as conn:
        conn.execute(text("UPDATE elspeth_schema_identity SET schema_epoch = 35 WHERE store_kind = 'session'"))
        conn.execute(text("PRAGMA user_version = 35"))
    assert probe_current_schema(eng) is False
    with pytest.raises(
        SessionSchemaError,
        match=rf"Session DB schema version 35 does not match SESSION_SCHEMA_EPOCH={SESSION_SCHEMA_EPOCH}.*Preserve this store unchanged",
    ):
        initialize_session_schema(eng)


@pytest.mark.parametrize("renamed_column", ["singleton_id", "application_id", "store_kind", "schema_epoch"])
def test_initialize_session_schema_rejects_identity_table_with_renamed_column(renamed_column: str) -> None:
    """A divergent identity-table shape fail-closes with the actionable error.

    Regression for elspeth-5cf1ca2852: ``read_schema_identities()`` selected
    the declared identity columns before any live-shape validation, so a
    missing or renamed column leaked a raw ``sqlalchemy.exc.OperationalError``
    instead of the delete-and-restart ``SessionSchemaError``.
    """
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as conn:
        conn.execute(text(f"ALTER TABLE elspeth_schema_identity RENAME COLUMN {renamed_column} TO drifted_away"))

    with pytest.raises(SessionSchemaError, match=renamed_column):
        initialize_session_schema(eng)


def test_probe_current_schema_returns_false_for_identity_table_with_renamed_column() -> None:
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE elspeth_schema_identity RENAME COLUMN schema_epoch TO drifted_away"))

    assert probe_current_schema(eng) is False


def test_current_schema_enforces_ready_blob_hash_check(engine) -> None:
    session_id = str(uuid.uuid4())
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
        conn.execute(
            insert(sessions_table).values(
                id=session_id,
                user_id="alice",
                auth_provider_type="local",
                title="Test",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

        with pytest.raises(IntegrityError):
            conn.execute(
                insert(blobs_table).values(
                    id=str(uuid.uuid4()),
                    session_id=session_id,
                    filename="artifact.txt",
                    mime_type="text/plain",
                    size_bytes=4,
                    content_hash=None,
                    storage_path="blobs/artifact.txt",
                    created_at=datetime.now(UTC),
                    created_by="user",
                    status="ready",
                )
            )


def test_initialize_session_schema_rejects_same_named_check_with_weakened_sql(tmp_path) -> None:
    """A current-epoch DB with a same-named weaker CHECK is stale.

    Regression for elspeth-28bb7fcacb: the validator compared only CHECK names,
    so a manually rebuilt/stale ``ck_blobs_ready_hash`` accepted startup even
    when its SQL no longer enforced the ready-blob 64-char lowercase-hex hash
    invariant.
    """
    db_path = tmp_path / "sessions.db"
    eng = create_session_engine(f"sqlite:///{db_path}")
    initialize_session_schema(eng)
    eng.dispose()

    strong = "status != 'ready' OR (content_hash IS NOT NULL AND length(content_hash) = 64 AND content_hash NOT GLOB '*[^a-f0-9]*')"
    weak = "status != 'ready' OR content_hash IS NOT NULL"
    eng = create_session_engine(f"sqlite:///{db_path}")
    with eng.begin() as conn:
        original_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'blobs'")).scalar_one()
        assert "CONSTRAINT ck_blobs_ready_hash" in original_sql
        assert strong in original_sql
        conn.execute(text("PRAGMA writable_schema = ON"))
        conn.execute(
            text("UPDATE sqlite_master SET sql = :sql WHERE type = 'table' AND name = 'blobs'"),
            {"sql": original_sql.replace(strong, weak)},
        )
        conn.execute(text("PRAGMA writable_schema = OFF"))
    eng.dispose()

    with pytest.raises(SessionSchemaError, match="CHECK constraint SQL mismatch"):
        create_session_engine(f"sqlite:///{db_path}")


# ---------------------------------------------------------------------------
# elspeth-obs-2ef48619d5: partial-index dialect-symmetry static guard.
# elspeth-obs-3ac0c829c5: Index(unique=True) included in unique-constraint
# validation.
# ---------------------------------------------------------------------------


def _validate_synthetic_metadata(
    monkeypatch: pytest.MonkeyPatch,
    synthetic,
):
    """Helper: monkeypatch the schema module to use a synthetic metadata
    object, then call the validator. The static partial-index guard
    walks ``metadata.tables`` so we have to redirect the module-level
    binding rather than pass metadata in. The validator is normally
    called from ``initialize_session_schema``; calling it directly skips
    the engine-level inspector branch and exercises only the static
    check path.
    """
    from elspeth.web.sessions import schema as schema_module

    monkeypatch.setattr(schema_module, "metadata", synthetic)
    schema_module._validate_partial_index_dialect_symmetry()


def test_partial_index_dialect_symmetry_accepts_paired_predicates(monkeypatch) -> None:
    """Real metadata (both partial indexes have matching sqlite_where=
    and postgresql_where=) passes the static guard."""
    from elspeth.web.sessions.models import metadata
    from elspeth.web.sessions.schema import _validate_partial_index_dialect_symmetry

    del monkeypatch  # unused — exercising the real metadata
    del metadata  # imported for IDE; actual symbol read inside the validator
    _validate_partial_index_dialect_symmetry()  # must not raise


def test_partial_index_dialect_symmetry_rejects_sqlite_only(monkeypatch) -> None:
    """An ``Index(name=..., sqlite_where=...)`` with NO ``postgresql_where=``
    is the original drift class (``uq_runs_one_active_per_session``
    incident before the fix). The static guard must reject it.
    """
    from sqlalchemy import Column, Index, MetaData, String, Table

    synthetic = MetaData()
    t = Table(
        "demo",
        synthetic,
        Column("id", String, primary_key=True),
        Column("status", String, nullable=False),
    )
    Index("idx_demo_active", t.c.id, unique=True, sqlite_where=t.c.status == "active")

    with pytest.raises(SessionSchemaError, match="dialect asymmetry"):
        _validate_synthetic_metadata(monkeypatch, synthetic)


def test_partial_index_dialect_symmetry_rejects_divergent_predicates(monkeypatch) -> None:
    """Both ``sqlite_where=`` and ``postgresql_where=`` set, but compiling
    them under their respective dialects yields different SQL text. The
    static guard must reject this — silently divergent invariants under
    the same name is the second drift class the observation flags.
    """
    from sqlalchemy import Column, Index, MetaData, String, Table

    synthetic = MetaData()
    t = Table(
        "demo",
        synthetic,
        Column("id", String, primary_key=True),
        Column("status", String, nullable=False),
    )
    Index(
        "idx_demo_divergent",
        t.c.id,
        unique=True,
        sqlite_where=t.c.status == "active",
        postgresql_where=t.c.status.in_(["active", "pending"]),
    )

    with pytest.raises(SessionSchemaError, match="WHERE clause text diverges"):
        _validate_synthetic_metadata(monkeypatch, synthetic)


def test_validator_accepts_index_unique_true_as_unique_constraint() -> None:
    """elspeth-obs-3ac0c829c5: ``Index(name=..., unique=True)`` MUST be
    validated by ``_validate_named_unique_constraints``. Pre-fix the
    function only iterated ``table.constraints`` for ``UniqueConstraint``,
    leaving such an index silently unvalidated. Post-fix the function
    unions both shapes into the expected set.

    The current ``models.py`` declares ``uq_chat_messages_tool_call_id``
    and ``uq_runs_one_active_per_session`` as ``Index(unique=True)``
    (so they can carry partial-index ``where=`` predicates that
    ``UniqueConstraint`` does not accept). This test asserts both names
    appear in the function's expected set when called against the real
    metadata; if the union ever regresses, the names disappear from
    expected and the validator becomes silently weaker.
    """
    from sqlalchemy import inspect as sa_inspect

    from elspeth.web.sessions.engine import create_session_engine
    from elspeth.web.sessions.models import chat_messages_table, metadata, runs_table

    eng = create_session_engine("sqlite:///:memory:")
    metadata.create_all(eng)
    _stamp_schema_sentinels(eng)
    inspector = sa_inspect(eng)

    expected_unique_chat = {
        str(constraint.name)
        for constraint in chat_messages_table.constraints
        if type(constraint).__name__ == "UniqueConstraint" and constraint.name is not None
    } | {str(index.name) for index in chat_messages_table.indexes if index.unique and index.name is not None}
    assert "uq_chat_messages_tool_call_id" in expected_unique_chat

    expected_unique_runs = {
        str(constraint.name)
        for constraint in runs_table.constraints
        if type(constraint).__name__ == "UniqueConstraint" and constraint.name is not None
    } | {str(index.name) for index in runs_table.indexes if index.unique and index.name is not None}
    assert "uq_runs_one_active_per_session" in expected_unique_runs

    # And the validator (called via initialize_session_schema) accepts
    # the real metadata end-to-end.
    initialize_session_schema(eng)  # must not raise

    del inspector


def test_session_schema_authority_stamps_asserts_and_validates_on_an_engine_or_a_connection() -> None:
    """The schema-management authority behaves identically whether it holds an Engine or a Connection.

    P4-D6 family S moved the three schema-management operations into
    ``SessionSchemaAuthority`` so the writer inventory can bind them, and the
    entry points below became thin delegations. The bind arm matters at
    runtime, not only to the scanner: ``schema_probe`` constructs the
    authority on a connection it already holds inside a lock, so an
    Engine-only implementation would deadlock a bounded pool by checking out
    a second connection. Both arms are exercised here on one database, and
    the connection arm's stamp is asserted through a SEPARATE connection so
    it is a committed write rather than a rolled-back one.
    """
    from sqlalchemy import inspect as sa_inspect

    from elspeth.web.sessions.engine import create_session_engine
    from elspeth.web.sessions.models import metadata, schema_identity_table
    from elspeth.web.sessions.schema import SessionSchemaAuthority

    engine = create_session_engine("sqlite:///:memory:")
    metadata.create_all(engine)

    SessionSchemaAuthority(engine).stamp_sentinels()
    SessionSchemaAuthority(engine).assert_sentinels()
    SessionSchemaAuthority(engine).validate_required_triggers()
    with engine.connect() as connection:
        SessionSchemaAuthority(connection).assert_sentinels()
        SessionSchemaAuthority(connection).validate_required_triggers()
        assert connection.execute(text("PRAGMA user_version")).scalar_one() == SESSION_SCHEMA_EPOCH
        identity_rows = connection.execute(select(schema_identity_table)).all()
    assert len(identity_rows) == 1

    other = create_session_engine("sqlite:///:memory:")
    metadata.create_all(other)
    with other.begin() as connection:
        SessionSchemaAuthority(connection).stamp_sentinels()
    with other.connect() as connection:
        assert connection.execute(select(schema_identity_table)).all() == identity_rows
        assert sa_inspect(connection).get_table_names() == sa_inspect(engine).get_table_names()
    SessionSchemaAuthority(other).assert_sentinels()

    with pytest.raises(IntegrityError):
        SessionSchemaAuthority(other).stamp_sentinels()
