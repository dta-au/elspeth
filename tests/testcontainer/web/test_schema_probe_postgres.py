"""PostgreSQL 16 proofs for schema classification and locked initialization."""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
import structlog
from sqlalchemy import Connection, Engine, create_engine, event, func, insert, inspect, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.pool import NullPool
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.identities import ensure_test_identity
from tests.fixtures.landscape import leader_coordination_token
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.architecture import test_digest_column_shape_checks as digest_gate
from tests.unit.core.test_schema_shape import _static_check_issues
from tests.unit.web.sessions.test_effect_receipt_session_delete import assert_private_replay_lookup

from elspeth.contracts import Artifact
from elspeth.contracts.enums import NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.landscape.database import _REQUIRED_TRIGGERS, LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction, fenced_member_transaction
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, audit_export_snapshot_chunks_table, run_prompt_inputs_table, runs_table
from elspeth.core.landscape.schema import metadata as landscape_metadata
from elspeth.core.landscape.schema import schema_identity_table as landscape_schema_identity_table
from elspeth.core.schema_identity import SCHEMA_IDENTITY_APPLICATION_ID
from elspeth.core.schema_shape import _text_builtin_identity_rows_on_connection, database_target_is_empty
from elspeth.web import schema_probe as schema_probe_module
from elspeth.web.preferences.models import UpdateComposerPreferencesRequest
from elspeth.web.preferences.service import PreferencesService, TutorialProgressConflict
from elspeth.web.schema_probe import (
    SchemaInitBusyError,
    SchemaState,
    _run_locked,
    init_landscape_schema,
    init_session_schema,
    probe_landscape_schema,
    probe_session_schema,
)
from elspeth.web.sessions.models import (
    SESSION_SCHEMA_EPOCH,
    blob_inline_resolutions_table,
    blob_replacement_cleanups_table,
    chat_messages_table,
    prompt_file_approvals_table,
    prompt_review_snapshots_table,
    session_operation_receipts_table,
    skill_markdown_history_table,
    user_preferences_table,
)
from elspeth.web.sessions.models import metadata as session_metadata
from elspeth.web.sessions.models import schema_identity_table as session_schema_identity_table
from elspeth.web.sessions.schema import SessionSchemaError, initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.skill_markdown_history import RepositorySkillMarkdownHistoryAuthority
from elspeth.web.sessions.telemetry import build_sessions_telemetry

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        yield postgres_url


@pytest.fixture
def postgres_engine(postgres_url: str) -> Iterator[Engine]:
    identifier = f"elspeth_schema_{uuid.uuid4().hex}"
    assert re.fullmatch(r"[a-z0-9_]+", identifier)
    admin = create_engine(postgres_url)
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{identifier}"')
    engine = create_engine(make_url(postgres_url).set(database=identifier))
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql(f'DROP DATABASE "{identifier}" WITH (FORCE)')
        admin.dispose()


@pytest.mark.asyncio
async def test_postgres_private_replay_lookup(postgres_engine: Engine) -> None:
    # Exercise planner statistics in an isolated database.
    init_session_schema(postgres_engine)
    await assert_private_replay_lookup(postgres_engine)


def test_postgres_refuses_writable_private_replay_key(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE chat_messages ALTER COLUMN private_payload_replay_key DROP EXPRESSION")
    with pytest.raises(SessionSchemaError, match="private_payload_replay_key"):
        initialize_session_schema(postgres_engine)


def test_postgres_prompt_approval_update_refused_and_blob_deletable(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)
    now = datetime.now(UTC)
    with postgres_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="prompt-owner")
        conn.execute(
            text(
                "INSERT INTO sessions (id, user_id, auth_provider_type, title, created_at, updated_at) "
                "VALUES ('prompt-session', 'prompt-owner', 'local', 'prompt', :now, :now)"
            ),
            {"now": now},
        )
        conn.execute(
            text(
                "INSERT INTO blobs (id, session_id, filename, mime_type, size_bytes, content_hash, storage_path, created_at, created_by, status) "
                "VALUES ('prompt-blob', 'prompt-session', 'prompt.txt', 'text/plain', 1, :hash, '/x/prompt.txt', :now, 'user', 'ready')"
            ),
            {"hash": "a" * 64, "now": now},
        )
        conn.execute(
            insert(prompt_file_approvals_table).values(
                id="approval",
                session_id="prompt-session",
                node_id="classify",
                field_path="prompt_template",
                blob_id="prompt-blob",
                content_sha256="a" * 64,
                review_anchor="a" * 64,
                actor_user_id="prompt-owner",
                trigger="editor_save",
                approved_at=now,
            )
        )
    with pytest.raises(IntegrityError, match="prompt_file_approvals is append-only"), postgres_engine.begin() as conn:
        conn.execute(update(prompt_file_approvals_table).values(content_sha256="b" * 64))
    with postgres_engine.begin() as conn:
        conn.execute(text("DELETE FROM blobs WHERE id = 'prompt-blob'"))
        assert conn.execute(select(prompt_file_approvals_table.c.blob_id)).scalar_one() == "prompt-blob"


def test_postgres_run_prompt_inputs_update_refused(postgres_engine: Engine) -> None:
    init_landscape_schema(postgres_engine)
    with pytest.raises(IntegrityError), postgres_engine.begin() as conn:
        conn.execute(
            insert(run_prompt_inputs_table).values(
                run_id="orphan-run",
                node_id="classify",
                field_path="prompt_template",
                blob_id="prompt-blob",
                content_sha256="a" * 64,
                review_anchor="a" * 64,
                admitted_at=datetime.now(UTC),
            )
        )
    with postgres_engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id="owned-run",
                started_at=datetime.now(UTC),
                config_hash="a" * 64,
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status="running",
                openrouter_catalog_sha256="a" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        conn.execute(
            insert(run_prompt_inputs_table).values(
                run_id="owned-run",
                node_id="classify",
                field_path="prompt_template",
                blob_id="prompt-blob",
                content_sha256="a" * 64,
                review_anchor="a" * 64,
                admitted_at=datetime.now(UTC),
            )
        )
    with pytest.raises(IntegrityError, match="run_prompt_inputs is append-only"), postgres_engine.begin() as conn:
        conn.execute(update(run_prompt_inputs_table).values(content_sha256="b" * 64))


@pytest.mark.parametrize("kind", ["session", "landscape"])
def test_fresh_create_reaches_current(postgres_engine: Engine, kind: str) -> None:
    if kind == "session":
        assert probe_session_schema(postgres_engine) is SchemaState.MISSING
        init_session_schema(postgres_engine)
        assert probe_session_schema(postgres_engine) is SchemaState.CURRENT
    else:
        assert probe_landscape_schema(postgres_engine) is SchemaState.MISSING
        init_landscape_schema(postgres_engine)
        assert probe_landscape_schema(postgres_engine) is SchemaState.CURRENT


def _inline_resolution_values(content_hash: str) -> dict[str, object]:
    return {
        "run_id": "absent-run",
        "attempt": 1,
        "field_path": "source:source.options.system_prompt",
        "blob_id": "blob",
        "content_hash": content_hash,
        "byte_length": 1,
        "mime_type": "text/plain",
        "encoding": "utf-8",
        "resolved_at": datetime.now(UTC),
    }


def _replacement_cleanup_values(column: str, value: str) -> dict[str, object]:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "blob_id": "blob",
        "replacement_id": "replacement",
        "session_id": "absent-session",
        "storage_path": "/data/blobs/a",
        "staging_path": "/data/blobs/a.staging",
        "backup_path": "/data/blobs/a.backup",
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
        "old_size_bytes": 1,
        "old_content_hash": "c" * 64,
        "replacement_size_bytes": 1,
        "replacement_content_hash": "d" * 64,
        "created_at": now,
        "updated_at": now,
    }
    values[column] = value
    return values


@pytest.mark.parametrize("bad_hash", ["A" * 64, "g" * 64, "a" * 63], ids=["uppercase-hex", "non-hex-letter", "too-short"])
def test_postgres_blob_evidence_hash_checks_require_lowercase_sha256(postgres_engine: Engine, bad_hash: str) -> None:
    # The PostgreSQL arm of ``_lower_sha256_constraints`` is a POSIX regex the
    # SQLite suite never executes. The parent rows are deliberately absent:
    # PostgreSQL evaluates a row's CHECKs before its foreign keys, so a bad hash
    # must fail on the named CHECK while a well-formed hash gets past every
    # CHECK and fails on the foreign key instead -- the positive control.
    init_session_schema(postgres_engine)
    cases = [
        (blob_inline_resolutions_table, _inline_resolution_values, "ck_blob_inline_resolutions_hash_format"),
        *(
            (
                blob_replacement_cleanups_table,
                lambda value, column=column: _replacement_cleanup_values(column, value),
                f"ck_blob_replacement_cleanups_{stem}_hash_format",
            )
            for column, stem in (
                ("old_blob_snapshot_hash", "old_snapshot"),
                ("replacement_blob_snapshot_hash", "replacement_snapshot"),
                ("old_content_hash", "old_content"),
                ("replacement_content_hash", "replacement_content"),
            )
        ),
    ]
    for table, build, constraint in cases:
        with pytest.raises(IntegrityError, match=constraint), postgres_engine.begin() as conn:
            conn.execute(insert(table).values(**build(bad_hash)))
        with pytest.raises(IntegrityError, match="violates foreign key constraint"), postgres_engine.begin() as conn:
            conn.execute(insert(table).values(**build("e" * 64)))


def test_postgres_digest_checks_enforce_every_inventoried_shape(postgres_engine: Engine) -> None:
    # The SQLite gate evaluates every digest column's CHECK behaviourally, but
    # each rule has a second, PostgreSQL-only arm (POSIX regex, ``::text``
    # casts, a quantifier instead of ``length()``) that SQLite never executes.
    # Evaluate the compiled PostgreSQL expression for every inventoried column
    # on a real server, against the same probe values. No tables are needed:
    # the expression runs over a one-row projection typed like the table.
    dialect = postgresql.dialect()
    failures: list[str] = []
    with postgres_engine.connect() as conn:
        for store, table_name, column, shape in digest_gate._entries():
            table = digest_gate._STORES[store].tables[table_name]
            context = digest_gate._CONTEXT.get((store, table_name, column), {})
            checks = digest_gate.shape_checks(table, column, dialect)
            if not checks:
                failures.append(f"{table_name}.{column}: no PostgreSQL CHECK constrains its value")
                continue
            names = [c.name for c in table.columns]
            # The probed column is projected as unbounded TEXT: an explicit
            # CAST to VARCHAR(64) silently TRUNCATES in PostgreSQL (only an
            # assignment raises "value too long"), which would hand the CHECK a
            # well-formed 64 characters in place of the over-long probe.
            projection = ", ".join(
                f'CAST(%s AS {"TEXT" if c.name == column else c.type.compile(dialect=dialect)}) AS "{c.name}"' for c in table.columns
            )

            def verdict(text: str, value: object, projection: str = projection, names: list[str] = names, context=context, column=column):
                row = {**context, column: value}
                sql = f"SELECT ({text.replace('%', '%%')}) FROM (SELECT {projection}) AS probe"
                return conn.exec_driver_sql(sql, tuple(row.get(name) for name in names)).scalar_one()

            good, bad = digest_gate._PROFILES[shape]
            known = {column, *context}
            decidable = [(n, t) for n, t in checks if digest_gate._referenced_columns(table, t) <= known]
            for value in good:
                failures.extend(
                    f"{table_name}.{column}: {n} rejects well-formed {value!r}" for n, t in decidable if verdict(t, value) is False
                )
            for value in bad:
                if not any(verdict(t, value) is False for _n, t in checks):
                    failures.append(f"{table_name}.{column}: admits malformed {value!r}")
    assert failures == []


def test_preferences_omitted_detail_level_uses_database_default(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="default-detail")
        conn.execute(insert(user_preferences_table).values(user_id="default-detail", updated_at=func.now()))
        assert conn.execute(select(user_preferences_table.c.show_advanced)).scalar_one() is False


@pytest.mark.parametrize(
    "diagnostics,accepted",
    [
        (None, True),
        (["settlement_failed"], True),
        (["cleanup_failed"] * 32, True),
        ([], False),
        ({}, False),
        ("diagnostic", False),
        (1, False),
        (True, False),
        (["diagnostic"] * 33, False),
    ],
)
def test_postgres_failure_diagnostics_shape_and_immutability(postgres_engine: Engine, diagnostics, accepted: bool) -> None:
    init_session_schema(postgres_engine)
    _seed_postgres_trigger_rows(postgres_engine, session_id="diagnostics", include_completion=False)
    statement = insert(session_operation_receipts_table).values(
        session_id="diagnostics",
        operation_id="diagnostic-failure",
        kind="session_fork",
        status="failed",
        request_hash="a" * 64,
        attempt=1,
        failure_code="integrity_error",
        failure_diagnostics=diagnostics,
        created_at=func.now(),
        updated_at=func.now(),
        settled_at=func.now(),
    )
    if not accepted:
        with pytest.raises(DBAPIError), postgres_engine.begin() as conn:
            conn.execute(statement)
        return
    with postgres_engine.begin() as conn:
        conn.execute(statement)
        assert (
            conn.execute(
                select(session_operation_receipts_table.c.failure_diagnostics).where(
                    session_operation_receipts_table.c.operation_id == "diagnostic-failure"
                )
            ).scalar_one()
            == diagnostics
        )
    with pytest.raises(DBAPIError, match="immutable"), postgres_engine.begin() as conn:
        conn.execute(
            update(session_operation_receipts_table)
            .where(session_operation_receipts_table.c.operation_id == "diagnostic-failure")
            .values(failure_diagnostics=["replacement"])
        )


@pytest.mark.parametrize("completed", [False, True])
def test_postgres_failure_diagnostics_rejects_nonfailed_residue(postgres_engine: Engine, completed: bool) -> None:
    init_session_schema(postgres_engine)
    _seed_postgres_trigger_rows(postgres_engine, session_id="diagnostics", include_completion=False)
    statement = insert(session_operation_receipts_table).values(
        session_id="diagnostics",
        operation_id="diagnostic-residue",
        kind="state_revert",
        status="completed" if completed else "in_progress",
        request_hash="a" * 64,
        attempt=1,
        failure_diagnostics=["settlement_failed"],
        created_at=func.now(),
        updated_at=func.now(),
        lease_token=None if completed else "lease",
        lease_expires_at=None if completed else func.now(),
        settled_at=func.now() if completed else None,
        result_state_id="diagnostics-state" if completed else None,
        response_hash="b" * 64 if completed else None,
    )
    with postgres_engine.begin() as conn:
        conn.execute(statement.values(operation_id="diagnostic-control", failure_diagnostics=None))
    with pytest.raises(DBAPIError, match="ck_session_operation_receipts_status_bundle"), postgres_engine.begin() as conn:
        conn.execute(statement)


def test_a_drifted_check_constraint_names_itself_on_postgresql(postgres_engine: Engine) -> None:
    """The message an operator actually gets, on the dialect that produced the
    defect (elspeth-d0e62aea41).

    The unit suite stages this drift on SQLite, which stores a CHECK verbatim.
    PostgreSQL rewrites it — and rewrites ``IN`` by ARITY, so the declared
    one-element form and the drifted two-element form come back in two
    DIFFERENT shapes (``= 'approver'::text`` versus ``= ANY(ARRAY[...])``).
    A message assembled from the reflected text rather than from the
    collector's comparison would read differently here, or not resolve at all.
    """
    init_session_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE identity_relationships DROP CONSTRAINT ck_identity_relationships_type")
        conn.exec_driver_sql(
            "ALTER TABLE identity_relationships ADD CONSTRAINT ck_identity_relationships_type "
            "CHECK (relationship_type IN ('approver', 'sponsor'))"
        )

    with pytest.raises(SessionSchemaError) as raised:
        init_session_schema(postgres_engine)

    message = str(raised.value)
    assert "identity_relationships.ck_identity_relationships_type" in message
    assert "CHECK constraint SQL mismatch" in message
    assert "sponsor" in message, "the FOUND side must survive the reflection round trip"
    assert "Preserve this store unchanged and configure an explicitly new session database" in message
    assert "did not produce the current schema" not in message


@pytest.mark.parametrize("kind", ["session", "landscape"])
def test_postgres_fresh_schema_stamps_cross_dialect_identity(postgres_engine: Engine, kind: str) -> None:
    if kind == "session":
        init_session_schema(postgres_engine)
        identity_table = session_schema_identity_table
        expected_epoch = SESSION_SCHEMA_EPOCH
    else:
        init_landscape_schema(postgres_engine)
        identity_table = landscape_schema_identity_table
        expected_epoch = SQLITE_SCHEMA_EPOCH

    with postgres_engine.connect() as conn:
        row = conn.execute(select(identity_table)).one()

    assert row.singleton_id == 1
    assert row.application_id == SCHEMA_IDENTITY_APPLICATION_ID
    assert row.store_kind == kind
    assert row.schema_epoch == expected_epoch


@pytest.mark.parametrize("web", [True, False])
def test_postgres_installation_state_survives_reopen(postgres_engine: Engine, web: bool) -> None:
    url = postgres_engine.url.render_as_string(hide_password=False)
    if web:
        init_landscape_schema(postgres_engine)
    else:
        LandscapeDB.from_url(url).close()
    state = landscape_metadata.tables["system_state"]
    init_landscape_schema(postgres_engine)
    with LandscapeDB.from_url(url) as db, db.connection() as conn:
        row = conn.execute(select(state)).one()
        assert (row.singleton_id, row.generation, row.closed_at) == (1, 0, None)
        assert row.changed_at.tzinfo is not None
    for field, value in (("generation", -1), ("maintenance_id", " \t"), ("changed_by", "\u2003"), ("note", "n" * 501)):
        with pytest.raises(DBAPIError) as raised, postgres_engine.begin() as conn:
            conn.execute(state.update().values({field: value}))
        assert raised.value.orig.sqlstate == ("22001" if field == "note" else "23514")
    with postgres_engine.connect() as conn:
        conn.exec_driver_sql("ALTER TABLE system_state DROP CONSTRAINT ck_system_state_generation")
        conn.exec_driver_sql("ALTER TABLE system_state ADD CONSTRAINT ck_system_state_generation CHECK (generation >= -1)")
        assert probe_landscape_schema(conn) is SchemaState.STALE
        conn.rollback()
    assert probe_landscape_schema(postgres_engine) is SchemaState.CURRENT
    with postgres_engine.begin() as conn:
        conn.execute(state.delete())
    assert probe_landscape_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SchemaCompatibilityError):
        init_landscape_schema(postgres_engine)
    with pytest.raises(SchemaCompatibilityError):
        LandscapeDB.from_url(url).close()
    with postgres_engine.connect() as conn:
        assert conn.execute(select(state)).all() == []


@pytest.mark.parametrize("construction", ["constructor", "from_url"])
def test_landscape_database_construction_stamps_postgres_identity(postgres_engine: Engine, construction: str) -> None:
    url = postgres_engine.url.render_as_string(hide_password=False)
    database = LandscapeDB(url) if construction == "constructor" else LandscapeDB.from_url(url)
    try:
        with database.engine.connect() as conn:
            row = conn.execute(select(landscape_schema_identity_table)).one()
    finally:
        database.close()

    assert row.application_id == SCHEMA_IDENTITY_APPLICATION_ID
    assert row.store_kind == "landscape"
    assert row.schema_epoch == SQLITE_SCHEMA_EPOCH


@pytest.mark.parametrize(
    ("kind", "column_name", "wrong_value"),
    [
        ("session", "application_id", "another-application"),
        ("session", "schema_epoch", SESSION_SCHEMA_EPOCH - 1),
        ("landscape", "store_kind", "session"),
        ("landscape", "schema_epoch", SQLITE_SCHEMA_EPOCH - 1),
    ],
)
def test_postgres_schema_identity_drift_is_stale_and_not_repaired(
    postgres_engine: Engine,
    kind: str,
    column_name: str,
    wrong_value: str | int,
) -> None:
    if kind == "session":
        init_session_schema(postgres_engine)
        identity_table = session_schema_identity_table
        probe = probe_session_schema
        initialize = init_session_schema
        error_type = SessionSchemaError
    else:
        init_landscape_schema(postgres_engine)
        identity_table = landscape_schema_identity_table
        probe = probe_landscape_schema
        initialize = init_landscape_schema
        error_type = SchemaCompatibilityError

    with postgres_engine.begin() as conn:
        conn.execute(update(identity_table).values({column_name: wrong_value}))

    assert probe(postgres_engine) is SchemaState.STALE
    with pytest.raises(error_type):
        initialize(postgres_engine)
    with postgres_engine.connect() as conn:
        assert conn.execute(select(identity_table.c[column_name])).scalar_one() == wrong_value


def test_landscape_tokens_bind_row_id_and_run_id_to_the_same_row(postgres_engine: Engine) -> None:
    """Fresh PostgreSQL schemas carry the epoch-24 ownership constraint."""
    init_landscape_schema(postgres_engine)

    foreign_keys = inspect(postgres_engine).get_foreign_keys("tokens")
    assert any(
        tuple(foreign_key["constrained_columns"]) == ("row_id", "run_id")
        and foreign_key["referred_table"] == "rows"
        and tuple(foreign_key["referred_columns"]) == ("row_id", "run_id")
        for foreign_key in foreign_keys
    )


def test_postgres_landscape_trigger_inventory_validates_and_unsealed_chunk_mutations_apply(postgres_engine: Engine) -> None:
    """Fresh PostgreSQL has the complete trigger contract and preserves row semantics."""
    init_landscape_schema(postgres_engine)

    with postgres_engine.connect() as conn:
        trigger_names = set(
            conn.exec_driver_sql("SELECT trigger_name FROM information_schema.triggers WHERE trigger_schema = current_schema()").scalars()
        )
    assert trigger_names >= set(_REQUIRED_TRIGGERS)

    url = postgres_engine.url.render_as_string(hide_password=False)
    validated = LandscapeDB.from_url(url, create_tables=False)
    validated.close()

    content_hash = "a" * 64
    with postgres_engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.execute(
                audit_export_snapshot_chunks_table.insert().values(
                    snapshot_id="unsealed-postgres-snapshot",
                    ordinal=0,
                    content_ref=f"sha256:{content_hash}",
                    content_hash=content_hash,
                    size_bytes=10,
                    record_count=1,
                    predecessor_seal_hash=None,
                    cumulative_records=1,
                    cumulative_bytes=10,
                    chunk_seal_hash="b" * 64,
                )
            )
            updated = conn.execute(
                update(audit_export_snapshot_chunks_table)
                .where(audit_export_snapshot_chunks_table.c.snapshot_id == "unsealed-postgres-snapshot")
                .values(size_bytes=11, cumulative_bytes=11)
            )
            assert updated.rowcount == 1
            assert conn.execute(
                select(
                    audit_export_snapshot_chunks_table.c.size_bytes,
                    audit_export_snapshot_chunks_table.c.cumulative_bytes,
                ).where(audit_export_snapshot_chunks_table.c.snapshot_id == "unsealed-postgres-snapshot")
            ).one() == (11, 11)

            deleted = conn.execute(
                audit_export_snapshot_chunks_table.delete().where(
                    audit_export_snapshot_chunks_table.c.snapshot_id == "unsealed-postgres-snapshot"
                )
            )
            assert deleted.rowcount == 1
            assert (
                conn.execute(
                    select(audit_export_snapshot_chunks_table.c.snapshot_id).where(
                        audit_export_snapshot_chunks_table.c.snapshot_id == "unsealed-postgres-snapshot"
                    )
                ).first()
                is None
            )
        finally:
            transaction.rollback()


def test_postgres_session_init_does_not_poison_later_sqlite_schema(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)

    sqlite_engine = create_engine("sqlite:///:memory:")
    initialize_session_schema(sqlite_engine)

    assert inspect(sqlite_engine).get_foreign_keys("chat_messages")


@pytest.mark.parametrize("postgres_creation", ["constructor", "from_url", "web_init"])
@pytest.mark.parametrize("sqlite_creation", ["constructor", "from_url", "in_memory"])
def test_postgres_landscape_creation_preserves_later_sqlite_schema(
    postgres_engine: Engine, tmp_path: Path, postgres_creation: str, sqlite_creation: str
) -> None:
    """PostgreSQL's deferred FK DDL must not suppress SQLite's inline FKs."""
    from elspeth.core.landscape.database import LandscapeSchemaShape, probe_schema_shape
    from elspeth.core.landscape.schema import metadata

    original_rules = [(constraint, constraint._create_rule) for table in metadata.tables.values() for constraint in table.constraints]
    try:
        postgres_url = postgres_engine.url.render_as_string(hide_password=False)
        if postgres_creation == "web_init":
            init_landscape_schema(postgres_engine)
        else:
            postgres_db = LandscapeDB(postgres_url) if postgres_creation == "constructor" else LandscapeDB.from_url(postgres_url)
            postgres_db.close()

        sqlite_url = f"sqlite:///{tmp_path / 'after-postgres.db'}"
        if sqlite_creation == "in_memory":
            sqlite_db = LandscapeDB.in_memory()
        else:
            sqlite_db = LandscapeDB(sqlite_url) if sqlite_creation == "constructor" else LandscapeDB.from_url(sqlite_url)
        with sqlite_db:
            sqlite_db._validate_schema()
            assert probe_schema_shape(sqlite_db.engine) is LandscapeSchemaShape.MATCHES
        if sqlite_creation != "in_memory":
            with LandscapeDB.from_url(sqlite_url, create_tables=False) as reopened:
                assert probe_schema_shape(reopened.engine) is LandscapeSchemaShape.MATCHES
        assert all(constraint._create_rule is rule for constraint, rule in original_rules)
    finally:
        # A failing regression must not contaminate later cases in this process.
        for constraint, rule in original_rules:
            constraint._create_rule = rule


def _seed_postgres_trigger_rows(postgres_engine: Engine, *, session_id: str, include_completion: bool) -> None:
    with postgres_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="trigger-user")
        conn.execute(
            text(
                """
                INSERT INTO sessions (
                    id, user_id, auth_provider_type, title, trust_mode,
                    density_default, created_at, updated_at,
                    interpretation_review_disabled
                ) VALUES (
                    :session_id, 'trigger-user', 'local', 'Trigger proof',
                    'auto_commit', 'high', CURRENT_TIMESTAMP,
                    CURRENT_TIMESTAMP, false
                )
                """
            ),
            {"session_id": session_id},
        )
        conn.execute(
            text(
                """
                INSERT INTO composition_states (
                    id, session_id, version, is_valid, created_at, provenance
                ) VALUES (
                    :state_id, :session_id, 1, false, CURRENT_TIMESTAMP,
                    'session_seed'
                )
                """
            ),
            {"state_id": f"{session_id}-state", "session_id": session_id},
        )
        conn.execute(
            text(
                """
                INSERT INTO chat_messages (
                    id, session_id, role, content, sequence_no,
                    writer_principal, created_at
                ) VALUES (
                    :message_id, :session_id, 'user', 'original', 1,
                    'route_user_message', CURRENT_TIMESTAMP
                )
                """
            ),
            {"message_id": f"{session_id}-message", "session_id": session_id},
        )
        conn.execute(
            text(
                """
                INSERT INTO interpretation_events (
                    id, session_id, choice, created_at, resolved_at, actor,
                    interpretation_source
                ) VALUES (
                    :event_id, :session_id, 'opted_out', CURRENT_TIMESTAMP,
                    CURRENT_TIMESTAMP, 'trigger-user',
                    'auto_interpreted_opt_out'
                )
                """
            ),
            {"event_id": f"{session_id}-interpretation", "session_id": session_id},
        )
        conn.execute(
            text(
                """
                INSERT INTO session_operation_receipts (
                    session_id, operation_id, kind, status, request_hash,
                    lease_token, lease_expires_at, attempt, created_at, updated_at
                ) VALUES (
                    :session_id, :operation_id, 'state_revert', 'in_progress',
                    :request_hash, 'lease-token', CURRENT_TIMESTAMP + INTERVAL '1 minute',
                    1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            ),
            {"session_id": session_id, "operation_id": f"{session_id}-operation", "request_hash": "a" * 64},
        )
        conn.execute(
            text(
                """
                INSERT INTO session_operation_receipt_events (
                    session_id, operation_id, sequence, event_kind, actor,
                    attempt, request_hash, lease_expires_at, occurred_at
                ) VALUES (
                    :session_id, :operation_id, 1, 'claimed', 'worker-a',
                    1, :request_hash, CURRENT_TIMESTAMP + INTERVAL '1 minute',
                    CURRENT_TIMESTAMP
                )
                """
            ),
            {"session_id": session_id, "operation_id": f"{session_id}-operation", "request_hash": "a" * 64},
        )
        if include_completion:
            conn.execute(
                text(
                    """
                    INSERT INTO composer_completion_events (
                        id, session_id, composition_state_id, event_type,
                        actor, created_at
                    ) VALUES (
                        :event_id, :session_id, :state_id, 'export_yaml',
                        'trigger-user', CURRENT_TIMESTAMP
                    )
                    """
                ),
                {
                    "event_id": f"{session_id}-completion",
                    "session_id": session_id,
                    "state_id": f"{session_id}-state",
                },
            )


def test_postgres_session_audit_triggers_are_installed_and_enforced(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)

    with postgres_engine.connect() as conn:
        names = {
            str(row[0])
            for row in conn.execute(
                text(
                    """
                    SELECT trigger.tgname
                    FROM pg_catalog.pg_trigger AS trigger
                    JOIN pg_catalog.pg_class AS relation
                      ON relation.oid = trigger.tgrelid
                    JOIN pg_catalog.pg_namespace AS namespace
                      ON namespace.oid = relation.relnamespace
                    WHERE NOT trigger.tgisinternal
                      AND namespace.nspname = current_schema()
                    """
                )
            )
        }
    assert names == {
        "trg_composer_async_operations_transition_guard",
        "trg_composer_async_operations_no_delete_live",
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
    }

    protected_session = "trigger-protected"
    _seed_postgres_trigger_rows(postgres_engine, session_id=protected_session, include_completion=True)
    with postgres_engine.begin() as conn:
        conn.execute(
            insert(prompt_review_snapshots_table).values(
                event_id=f"{protected_session}-interpretation",
                session_id=protected_session,
                anchor="a" * 64,
                snapshot_json={},
                created_at=datetime.now(UTC),
            )
        )

    # The first in-progress -> completed settlement is legal. Any later update
    # must be refused by the terminal immutability trigger.
    with postgres_engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE session_operation_receipts
                SET status = 'completed', lease_token = NULL,
                    lease_expires_at = NULL,
                    result_state_id = :state_id, response_hash = :response_hash,
                    settled_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE session_id = :session_id AND operation_id = :operation_id
                """
            ),
            {
                "session_id": protected_session,
                "operation_id": f"{protected_session}-operation",
                "state_id": f"{protected_session}-state",
                "response_hash": "b" * 64,
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO session_operation_receipts (
                    session_id, operation_id, kind, status, request_hash,
                    attempt, failure_code, created_at, updated_at, settled_at
                ) VALUES (
                    :session_id, :operation_id, 'state_revert', 'failed',
                    :request_hash, 1, 'operation_failed', CURRENT_TIMESTAMP,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            ),
            {
                "session_id": protected_session,
                "operation_id": f"{protected_session}-failed-operation",
                "request_hash": "9" * 64,
            },
        )

    blocked_mutations = (
        ("UPDATE interpretation_events SET actor = 'attacker' WHERE id = :row_id", f"{protected_session}-interpretation"),
        ("UPDATE prompt_review_snapshots SET anchor = :replacement WHERE event_id = :row_id", f"{protected_session}-interpretation"),
        ("DELETE FROM interpretation_events WHERE id = :row_id", f"{protected_session}-interpretation"),
        ("UPDATE composer_completion_events SET actor = 'attacker' WHERE id = :row_id", f"{protected_session}-completion"),
        ("DELETE FROM composer_completion_events WHERE id = :row_id", f"{protected_session}-completion"),
        ("UPDATE chat_messages SET content = 'tampered' WHERE id = :row_id", f"{protected_session}-message"),
        ("DELETE FROM chat_messages WHERE id = :row_id", f"{protected_session}-message"),
        (
            "UPDATE session_operation_receipts SET response_hash = :replacement WHERE operation_id = :row_id",
            f"{protected_session}-operation",
        ),
        (
            "UPDATE session_operation_receipts SET failure_code = 'custody_error' WHERE operation_id = :row_id",
            f"{protected_session}-failed-operation",
        ),
        ("UPDATE session_operation_receipt_events SET actor = 'attacker' WHERE operation_id = :row_id", f"{protected_session}-operation"),
        ("DELETE FROM session_operation_receipt_events WHERE operation_id = :row_id", f"{protected_session}-operation"),
    )
    for statement, row_id in blocked_mutations:
        with pytest.raises(DBAPIError, match=r"append-only|immutable"), postgres_engine.begin() as conn:
            conn.execute(text(statement), {"row_id": row_id, "replacement": "c" * 64})

    with pytest.raises(DBAPIError, match="append-only"), postgres_engine.begin() as conn:
        conn.execute(text("DELETE FROM sessions WHERE id = :session_id"), {"session_id": protected_session})

    with postgres_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO interpretation_events (
                    id, session_id, composition_state_id, affected_node_id,
                    tool_call_id, user_term, kind, llm_draft, choice,
                    created_at, actor, model_identifier, model_version,
                    provider, composer_skill_hash, interpretation_source,
                    surface_origin
                ) VALUES (
                    :event_id, :session_id, :state_id, 'llm-node',
                    'pending-tool-call', 'term', 'vague_term', 'draft',
                    'pending', CURRENT_TIMESTAMP, 'trigger-user', 'model-id',
                    'model-version', 'provider', :skill_hash, 'user_approved',
                    'composer_llm'
                )
                """
            ),
            {
                "event_id": f"{protected_session}-pending",
                "session_id": protected_session,
                "state_id": f"{protected_session}-state",
                "skill_hash": "0" * 64,
            },
        )
        conn.execute(
            text("DELETE FROM interpretation_events WHERE id = :event_id"),
            {"event_id": f"{protected_session}-pending"},
        )

    cascade_session = "trigger-cascade"
    _seed_postgres_trigger_rows(postgres_engine, session_id=cascade_session, include_completion=False)
    with postgres_engine.begin() as conn:
        conn.execute(
            insert(prompt_review_snapshots_table).values(
                event_id=f"{cascade_session}-interpretation",
                session_id=cascade_session,
                anchor="a" * 64,
                snapshot_json={},
                created_at=datetime.now(UTC),
            )
        )
        conn.execute(text("DELETE FROM sessions WHERE id = :session_id"), {"session_id": cascade_session})
        assert (
            conn.execute(
                select(prompt_review_snapshots_table.c.event_id).where(prompt_review_snapshots_table.c.session_id == cascade_session)
            ).all()
            == []
        )
        assert (
            conn.execute(
                text("SELECT count(*) FROM interpretation_events WHERE session_id = :session_id"),
                {"session_id": cascade_session},
            ).scalar_one()
            == 0
        )
        assert (
            conn.execute(
                text("SELECT count(*) FROM chat_messages WHERE session_id = :session_id"),
                {"session_id": cascade_session},
            ).scalar_one()
            == 0
        )
        assert (
            conn.execute(
                text("SELECT count(*) FROM session_operation_receipt_events WHERE session_id = :session_id"),
                {"session_id": cascade_session},
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize(
    "trigger_mutation",
    [
        "DROP TRIGGER trg_composer_async_operations_transition_guard ON composer_async_operations",
        "ALTER TABLE composer_async_operations DISABLE TRIGGER trg_composer_async_operations_transition_guard",
        "DROP TRIGGER trg_composer_async_operations_no_delete_live ON composer_async_operations",
        "ALTER TABLE composer_async_operations DISABLE TRIGGER trg_composer_async_operations_no_delete_live",
        "DROP TRIGGER trg_chat_messages_no_delete ON chat_messages",
        "ALTER TABLE chat_messages DISABLE TRIGGER trg_chat_messages_no_delete",
        "DROP TRIGGER trg_message_ingress_receipts_no_update ON message_ingress_receipts",
        "ALTER TABLE message_ingress_receipts DISABLE TRIGGER trg_message_ingress_receipts_no_update",
        "DROP TRIGGER trg_message_ingress_receipts_no_delete ON message_ingress_receipts",
        "ALTER TABLE message_ingress_receipts DISABLE TRIGGER trg_message_ingress_receipts_no_delete",
        "DROP TRIGGER trg_session_operation_receipts_terminal_immutable ON session_operation_receipts",
        "ALTER TABLE session_operation_receipts DISABLE TRIGGER trg_session_operation_receipts_terminal_immutable",
        "DROP TRIGGER trg_session_operation_receipt_events_no_update ON session_operation_receipt_events",
        "ALTER TABLE session_operation_receipt_events DISABLE TRIGGER trg_session_operation_receipt_events_no_update",
        "DROP TRIGGER trg_session_operation_receipt_events_no_delete ON session_operation_receipt_events",
        "ALTER TABLE session_operation_receipt_events DISABLE TRIGGER trg_session_operation_receipt_events_no_delete",
    ],
)
def test_missing_or_disabled_postgres_audit_trigger_marks_session_schema_stale(
    postgres_engine: Engine,
    trigger_mutation: str,
) -> None:
    init_session_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql(trigger_mutation)

    assert probe_session_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SessionSchemaError, match="trigger"):
        initialize_session_schema(postgres_engine)


def test_postgres_operation_receipt_locators_reject_wrong_kind_and_cross_session_state(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)
    session_a = "locator-session-a"
    session_b = "locator-session-b"
    _seed_postgres_trigger_rows(postgres_engine, session_id=session_a, include_completion=False)
    _seed_postgres_trigger_rows(postgres_engine, session_id=session_b, include_completion=False)

    completed_insert = insert(session_operation_receipts_table).values(
        session_id=session_a,
        status="completed",
        attempt=1,
        created_at=func.now(),
        updated_at=func.now(),
        settled_at=func.now(),
        response_hash="b" * 64,
    )
    invalid_rows = (
        (
            {"operation_id": "invalid-kind", "kind": "arbitrary", "request_hash": "a" * 64, "result_state_id": f"{session_a}-state"},
            "ck_session_operation_receipts_kind",
        ),
        (
            {
                "operation_id": "wrong-kind-locator",
                "kind": "session_fork",
                "request_hash": "c" * 64,
                "result_state_id": f"{session_a}-state",
            },
            "ck_session_operation_receipts_result_locator",
        ),
        (
            {
                "operation_id": "cross-session-state",
                "kind": "state_revert",
                "request_hash": "d" * 64,
                "result_state_id": f"{session_b}-state",
            },
            "fk_session_operation_receipts_result_state_session",
        ),
    )
    for values, constraint_name in invalid_rows:
        with pytest.raises(DBAPIError, match=constraint_name), postgres_engine.begin() as conn:
            conn.execute(completed_insert.values(**values))

    with pytest.raises(DBAPIError, match="fk_session_operation_receipts_originating_message_session"), postgres_engine.begin() as conn:
        conn.execute(
            insert(session_operation_receipts_table).values(
                session_id=session_a,
                operation_id="cross-session-message",
                kind="session_fork",
                status="in_progress",
                request_hash="e" * 64,
                lease_token="lease-token",
                lease_expires_at=func.now(),
                attempt=1,
                originating_message_id=f"{session_b}-message",
                created_at=func.now(),
                updated_at=func.now(),
            )
        )


def test_preferences_upsert_round_trips_on_postgres(postgres_engine: Engine) -> None:
    """The account preferences write path must use PostgreSQL's upsert builder."""
    init_session_schema(postgres_engine)
    service = PreferencesService(postgres_engine)
    with postgres_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="postgres-preferences-user")

    transition = asyncio.run(
        service.update_composer_preferences(
            "postgres-preferences-user",
            UpdateComposerPreferencesRequest(tutorial_completed_at=None),
        )
    )

    # No row existed, and on PostgreSQL the prior read is a READ COMMITTED
    # snapshot (plain BEGIN, no advisory lock), never a serialised read
    # (elspeth-d336060892).
    assert transition.prior.value is None
    assert transition.prior.serialised is False
    assert transition.current.tutorial_completed_at is None
    assert asyncio.run(service.get_composer_preferences("postgres-preferences-user")) == transition.current


@pytest.mark.parametrize("existing_progress", [False, True])
def test_late_tutorial_progress_cannot_overwrite_committed_completion(postgres_engine: Engine, existing_progress: bool) -> None:
    """The upsert must recheck completion after its READ COMMITTED prior read."""
    init_session_schema(postgres_engine)
    service = PreferencesService(postgres_engine)
    user_id = "postgres-tutorial-race"
    with postgres_engine.begin() as conn:
        ensure_test_identity(conn, identity_id=user_id)
    if existing_progress:
        asyncio.run(
            service.update_composer_preferences(
                user_id,
                UpdateComposerPreferencesRequest(tutorial_stage="build", tutorial_session_id="tutorial-session"),
            )
        )

    progress_engine = create_engine(postgres_engine.url)
    progress_service = PreferencesService(progress_engine)
    prior_read_finished = threading.Event()
    release_progress = threading.Event()

    def _pause_progress_insert(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.startswith("INSERT INTO user_preferences"):
            prior_read_finished.set()
            assert release_progress.wait(timeout=15), "Completion did not release the late progress writer"

    event.listen(progress_engine, "before_cursor_execute", _pause_progress_insert)

    def _write_progress() -> None:
        asyncio.run(
            progress_service.update_composer_preferences(
                user_id,
                UpdateComposerPreferencesRequest(
                    tutorial_stage="audit",
                    tutorial_session_id="tutorial-session",
                    tutorial_run_id="tutorial-run",
                    tutorial_source_data_hash="tutorial-source-hash",
                ),
            )
        )

    completed_at = datetime(2026, 9, 20, tzinfo=UTC)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            progress = executor.submit(_write_progress)
            try:
                assert prior_read_finished.wait(timeout=15), "Progress writer did not reach its upsert"
                completed = asyncio.run(
                    service.update_composer_preferences(
                        user_id,
                        UpdateComposerPreferencesRequest(tutorial_completed_at=completed_at, tutorial_completed_via="exit"),
                    )
                )
                assert completed.current.tutorial_completed_at == completed_at
            finally:
                release_progress.set()
            with pytest.raises(TutorialProgressConflict):
                progress.result(timeout=15)
    finally:
        event.remove(progress_engine, "before_cursor_execute", _pause_progress_insert)
        progress_engine.dispose()

    current = asyncio.run(service.get_composer_preferences(user_id))
    assert current.tutorial_completed_at == completed_at
    assert current.tutorial_stage is None
    assert current.tutorial_session_id is None
    assert current.tutorial_run_id is None
    assert current.tutorial_source_data_hash is None


def test_skill_markdown_history_upsert_round_trips_on_postgres(postgres_engine: Engine, tmp_path: Path) -> None:
    """Composer startup history writes must use PostgreSQL's upsert builder."""
    init_session_schema(postgres_engine)
    service = SessionServiceImpl(
        postgres_engine,
        data_dir=tmp_path,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )

    content = "# Composer skill"
    skill_hash = hashlib.sha256(content.encode()).hexdigest()
    first_inserted = asyncio.run(
        service.upsert_skill_markdown_history(
            skill_hash=skill_hash,
            filename="pipeline_composer.md",
            content=content,
        )
    )
    duplicate_inserted = asyncio.run(
        service.upsert_skill_markdown_history(
            skill_hash=skill_hash,
            filename="pipeline_composer.md",
            content=content,
        )
    )

    with postgres_engine.connect() as conn:
        rows = conn.execute(select(skill_markdown_history_table)).fetchall()
    assert first_inserted is True
    assert duplicate_inserted is False
    assert len(rows) == 1


def test_skill_markdown_history_duplicate_race_across_independent_postgres_engines(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)
    second_engine = create_engine(postgres_engine.url)
    first = RepositorySkillMarkdownHistoryAuthority(postgres_engine)
    second = RepositorySkillMarkdownHistoryAuthority(second_engine)
    content = "# Concurrent Composer skill"
    skill_hash = hashlib.sha256(content.encode()).hexdigest()
    barrier = threading.Barrier(2)

    def upsert(authority: RepositorySkillMarkdownHistoryAuthority) -> bool:
        barrier.wait()
        return authority.upsert_exact(skill_hash=skill_hash, filename="pipeline_composer.md", content=content)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result() for future in (pool.submit(upsert, first), pool.submit(upsert, second))]
    finally:
        second_engine.dispose()

    assert set(results) == {True, False}
    with postgres_engine.connect() as conn:
        assert conn.execute(select(skill_markdown_history_table.c.hash).where(skill_markdown_history_table.c.hash == skill_hash)).all() == [
            (skill_hash,)
        ]


def test_landscape_server_default_is_false(postgres_engine: Engine) -> None:
    init_landscape_schema(postgres_engine)
    values = {
        "run_id": "server-default-run",
        "config_hash": "0" * 64,
        "settings_json": "{}",
        "rate_limit_policy_json": NO_RATE_LIMIT_REGISTRY.to_json(),
        "canonical_version": "test-v1",
        "status": "running",
        "openrouter_catalog_sha256": "0" * 64,
        "openrouter_catalog_source": "live",
    }
    with postgres_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO runs (
                    run_id, started_at, config_hash, settings_json, rate_limit_policy_json,
                    canonical_version, status, openrouter_catalog_sha256,
                    openrouter_catalog_source, payload_mode
                ) VALUES (
                    :run_id, CURRENT_TIMESTAMP, :config_hash, :settings_json, :rate_limit_policy_json,
                    :canonical_version, :status, :openrouter_catalog_sha256,
                    :openrouter_catalog_source, 'AUDIT_ONLY'
                )
                """
            ),
            values,
        )
        assert conn.execute(text("SELECT seeded_from_cache FROM runs WHERE run_id='server-default-run'")).scalar_one() is False


def test_run_source_contract_hash_column_fits_runtime_hash(postgres_engine: Engine) -> None:
    init_landscape_schema(postgres_engine)
    runtime_hash = SchemaContract(mode="OBSERVED", fields=(), locked=True).version_hash()

    with postgres_engine.connect() as conn:
        column_width = conn.execute(
            text(
                """
                SELECT character_maximum_length
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'run_sources'
                  AND column_name = 'schema_contract_hash'
                """
            )
        ).scalar_one()

    assert column_width == len(runtime_hash)


def test_artifact_idempotency_index_and_behavior(postgres_engine: Engine) -> None:
    init_landscape_schema(postgres_engine)
    indexes = {entry["name"]: entry for entry in inspect(postgres_engine).get_indexes("artifacts")}
    idempotency_index = indexes["uq_artifacts_run_idempotency_key"]
    assert idempotency_index["unique"] is True
    assert idempotency_index["column_names"] == ["run_id", "idempotency_key"]
    assert "idempotency_key IS NOT NULL" in str(idempotency_index["dialect_options"]["postgresql_where"])

    db_url = postgres_engine.url.render_as_string(hide_password=False)
    db = LandscapeDB.from_url(db_url, create_tables=False)
    try:
        factory = RecorderFactory(db)
        run = factory.run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            run_id="postgres-artifact-idempotency",
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        leader = leader_coordination_token(factory, run.run_id)
        schema = SchemaConfig.from_dict({"mode": "observed"})
        factory.data_flow.register_node(
            coordination_token=leader,
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="postgres-artifact-source",
            schema_config=schema,
        )
        factory.data_flow.register_node(
            coordination_token=leader,
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="postgres-artifact-sink",
            schema_config=schema,
        )
        _row, token = factory.data_flow.create_row_with_token(
            coordination_token=leader,
            source_node_id="postgres-artifact-source",
            row_index=0,
            data={"value": 1},
            row_id="postgres-artifact-row",
            token_id="postgres-artifact-token",
            source_row_index=0,
            ingest_sequence=0,
        )
        state = factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id="postgres-artifact-sink",
            member_token=leader.membership,
            step_index=0,
            input_data={"value": 1},
            state_id="postgres-artifact-state",
        )
        values = {
            "run_id": run.run_id,
            "state_id": state.state_id,
            "sink_node_id": "postgres-artifact-sink",
            "artifact_type": "csv",
            "path": "/output/postgres.csv",
            "content_hash": fake_sha256("postgres"),
            "size_bytes": 128,
            "idempotency_key": "postgres-artifact-row:csv_sink",
        }

        with fenced_leader_transaction(db.engine, token=leader, window_seconds=300, verb="test_artifact") as conn:
            first = factory.execution.artifacts.register_artifact(**values, artifact_id="postgres-artifact-first", conn=conn)
        with fenced_leader_transaction(db.engine, token=leader, window_seconds=300, verb="test_artifact") as conn:
            retried = factory.execution.artifacts.register_artifact(**values, artifact_id="postgres-artifact-retry", conn=conn)
        assert retried == first

        with (
            pytest.raises(AuditIntegrityError, match="content_hash"),
            fenced_leader_transaction(db.engine, token=leader, window_seconds=300, verb="test_artifact") as conn,
        ):
            factory.execution.artifacts.register_artifact(**(values | {"content_hash": fake_sha256("divergent")}), conn=conn)

        with fenced_leader_transaction(db.engine, token=leader, window_seconds=300, verb="test_artifact") as conn:
            null_first = factory.execution.artifacts.register_artifact(**(values | {"idempotency_key": None}), conn=conn)
        with fenced_leader_transaction(db.engine, token=leader, window_seconds=300, verb="test_artifact") as conn:
            null_second = factory.execution.artifacts.register_artifact(**(values | {"idempotency_key": None}), conn=conn)
        assert null_first.artifact_id != null_second.artifact_id
        assert len(factory.execution.get_artifacts(run.run_id)) == 3
    finally:
        db.close()


@pytest.mark.parametrize("divergent", [False, True], ids=["identical", "divergent"])
def test_artifact_idempotency_contenders_use_independent_postgres_connections(
    postgres_engine: Engine,
    divergent: bool,
) -> None:
    init_landscape_schema(postgres_engine)
    db_url = postgres_engine.url.render_as_string(hide_password=False)
    db = LandscapeDB.from_url(db_url, create_tables=False, pool_size=2, max_overflow=0, pool_timeout=5)
    try:
        factory = RecorderFactory(db)
        run = factory.run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            run_id="postgres-artifact-contention",
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        leader = leader_coordination_token(factory, run.run_id)
        schema = SchemaConfig.from_dict({"mode": "observed"})
        factory.data_flow.register_node(
            coordination_token=leader,
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="postgres-artifact-contention-source",
            schema_config=schema,
        )
        factory.data_flow.register_node(
            coordination_token=leader,
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="postgres-artifact-contention-sink",
            schema_config=schema,
        )
        _row, token = factory.data_flow.create_row_with_token(
            coordination_token=leader,
            source_node_id="postgres-artifact-contention-source",
            row_index=0,
            data={"value": 1},
            row_id="postgres-artifact-contention-row",
            token_id="postgres-artifact-contention-token",
            source_row_index=0,
            ingest_sequence=0,
        )
        state = factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id="postgres-artifact-contention-sink",
            member_token=leader.membership,
            step_index=0,
            input_data={"value": 1},
            state_id="postgres-artifact-contention-state",
        )
        values = {
            "run_id": run.run_id,
            "state_id": state.state_id,
            "sink_node_id": "postgres-artifact-contention-sink",
            "artifact_type": "csv",
            "path": "/output/postgres-contention.csv",
            "size_bytes": 128,
            "idempotency_key": "postgres-artifact-contention-row:csv_sink",
        }
        # Separate registered memberships retain concurrent artifact writes:
        # one shared leader fence would serialize before the unique-index race.
        members = [
            factory.run_coordination.admit_follower(
                run_id=run.run_id,
                worker_id=f"postgres-artifact-contender-{ordinal}",
                config_hash=run.config_hash,
                window_seconds=300,
            )
            for ordinal in range(2)
        ]

        transaction_barrier = threading.Barrier(2)
        physical_connections: set[int] = set()
        connection_guard = threading.Lock()

        def _synchronize_contender_transactions(conn: Connection) -> None:
            if not threading.current_thread().name.startswith("postgres-artifact-contender"):
                return
            with connection_guard:
                physical_connections.add(id(conn.connection.driver_connection))
            transaction_barrier.wait(timeout=15)

        event.listen(db.engine, "begin", _synchronize_contender_transactions)

        def _contend(ordinal: int) -> Artifact | AuditIntegrityError:
            content_hash = fake_sha256("postgres-contention")
            if divergent and ordinal == 1:
                content_hash = fake_sha256("postgres-divergent")
            contender = RecorderFactory(db)
            try:
                with fenced_member_transaction(db.engine, member_token=members[ordinal], verb="test_artifact") as conn:
                    return contender.execution.artifacts.register_artifact(
                        **values,
                        content_hash=content_hash,
                        artifact_id=f"postgres-artifact-proposal-{ordinal}",
                        conn=conn,
                    )
            except AuditIntegrityError as exc:
                return exc

        try:
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="postgres-artifact-contender") as executor:
                futures = [executor.submit(_contend, ordinal) for ordinal in range(2)]
                outcomes = [future.result(timeout=30) for future in futures]
        finally:
            event.remove(db.engine, "begin", _synchronize_contender_transactions)

        assert len(physical_connections) == 2
        successful = [outcome for outcome in outcomes if isinstance(outcome, Artifact)]
        failures = [outcome for outcome in outcomes if isinstance(outcome, AuditIntegrityError)]
        if divergent:
            assert len(successful) == 1
            assert len(failures) == 1
            assert "content_hash" in str(failures[0])
        else:
            assert len(successful) == 2
            assert failures == []
            winning_ids = {artifact.artifact_id for artifact in successful}
            assert len(winning_ids) == 1
            assert winning_ids <= {"postgres-artifact-proposal-0", "postgres-artifact-proposal-1"}
            assert len({artifact.created_at for artifact in successful}) == 1

        durable = factory.execution.get_artifacts(run.run_id)
        assert len(durable) == 1
        assert durable[0] == successful[0]
    finally:
        db.close()


@pytest.mark.parametrize("object_name", ["auth_events", "run_attributions", "ix_tokens_run_id"])
def test_missing_object_is_preserved(postgres_engine: Engine, object_name: str) -> None:
    init_landscape_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        if object_name.startswith("ix_"):
            conn.exec_driver_sql(f"DROP INDEX {object_name}")
        else:
            conn.exec_driver_sql(f"DROP TABLE {object_name}")
    assert probe_landscape_schema(postgres_engine) is SchemaState.STALE
    before_tables = inspect(postgres_engine).get_table_names()
    before_indexes = inspect(postgres_engine).get_indexes("tokens")
    with pytest.raises(SchemaCompatibilityError, match="Preserve this store unchanged"):
        init_landscape_schema(postgres_engine)
    assert probe_landscape_schema(postgres_engine) is SchemaState.STALE
    assert inspect(postgres_engine).get_table_names() == before_tables
    assert inspect(postgres_engine).get_indexes("tokens") == before_indexes


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE VIEW retained AS SELECT 1 AS value",
        "CREATE TYPE retained AS ENUM ('kept')",
        "CREATE SEQUENCE retained",
        "CREATE FUNCTION retained() RETURNS integer LANGUAGE SQL AS 'SELECT 1'",
        "CREATE TEXT SEARCH CONFIGURATION retained (COPY = pg_catalog.simple)",
    ],
)
@pytest.mark.parametrize("store", ["session", "landscape"])
def test_tableless_postgres_objects_refuse_initialization(postgres_engine: Engine, ddl: str, store: str) -> None:
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql(ddl)
    probe, initialize, error = (
        (probe_session_schema, init_session_schema, SessionSchemaError)
        if store == "session"
        else (probe_landscape_schema, init_landscape_schema, SchemaCompatibilityError)
    )
    assert probe(postgres_engine) is SchemaState.STALE
    with pytest.raises(error):
        initialize(postgres_engine)
    assert inspect(postgres_engine).get_table_names() == []


@pytest.mark.parametrize("schema", ["public", "Mixed Case"])
@pytest.mark.parametrize("store", ["session", "landscape"])
def test_empty_postgres_target_accepts_and_preserves_bootstrap_default_privileges(postgres_engine: Engine, schema: str, store: str):
    acl_query = text("SELECT oid, defaclrole, defaclnamespace, defaclobjtype, defaclacl::text FROM pg_catalog.pg_default_acl ORDER BY oid")
    with postgres_engine.begin() as conn:
        if schema != "public":
            conn.exec_driver_sql('CREATE SCHEMA "Mixed Case"')
        conn.exec_driver_sql(f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" GRANT SELECT ON TABLES TO PUBLIC')
        before = conn.execute(acl_query).all()
        assert before
    target = create_engine(postgres_engine.url)

    @event.listens_for(target, "connect")
    def select_schema(dbapi_connection, _connection_record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
        dbapi_connection.commit()

    try:
        assert database_target_is_empty(target)
        if store == "session":
            init_session_schema(target)
        else:
            init_landscape_schema(target)
        with target.connect() as conn:
            assert conn.execute(acl_query).all() == before
            assert not database_target_is_empty(conn)
    finally:
        target.dispose()


@pytest.mark.parametrize("schema", ["pg_catalog", "information_schema", "missing_application_schema"])
def test_system_or_missing_postgres_target_is_not_empty(postgres_engine: Engine, schema: str):
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql(f'SET search_path TO "{schema}"')
        assert not database_target_is_empty(conn)


def test_quoted_postgres_target_with_existing_object_is_not_empty(postgres_engine: Engine):
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql('CREATE SCHEMA "Mixed Case"')
        conn.exec_driver_sql('SET search_path TO "Mixed Case"')
        assert database_target_is_empty(conn)
        conn.exec_driver_sql("CREATE TEXT SEARCH CONFIGURATION retained (COPY = pg_catalog.simple)")
        assert not database_target_is_empty(conn)


@pytest.mark.parametrize("violation", [None, "mixed_first", "mixed_last", "wrong_role", "wrong_writer", "unlocated"])
def test_private_transcript_sql_on_postgres_preserves_custody_without_hydration(postgres_engine: Engine, violation, monkeypatch):
    init_session_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="reader")
    service = SessionServiceImpl(postgres_engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = asyncio.run(service.create_session("reader", "Private transcript", "local"))
    public_id, private_id = str(uuid.uuid4()), str(uuid.uuid4())
    calls = [{"_kind": "composer_diagnostic_evidence", "damaged_body": "x" * (1024 * 1024)}]
    if violation in {"mixed_first", "mixed_last"}:
        calls.insert(0 if violation == "mixed_last" else 1, {"_kind": "llm_call_audit"})
    with postgres_engine.begin() as conn:
        for message_id, sequence, role, writer, tool_calls in [
            (public_id, 1, "user", "route_user_message", None),
            (
                private_id,
                2,
                "assistant" if violation == "wrong_role" else "audit",
                "route_user_message" if violation == "wrong_writer" else "compose_loop",
                calls,
            ),
        ]:
            message = insert(chat_messages_table).values(
                id=message_id,
                session_id=str(session.id),
                sequence_no=sequence,
                role=role,
                writer_principal=writer,
                content="retained",
                tool_calls=tool_calls,
                created_at=datetime.now(UTC),
            )
            # Wrong-role and wrong-writer rows reach the read only unlocated.
            # The custody CHECK rejects both if they carry a locator.
            if message_id == private_id and violation in {None, "mixed_first", "mixed_last"}:
                message = message.values(
                    private_call_operation_id=str(uuid.uuid4()),
                    private_call_operation_epoch=1,
                    private_call_tool_call_id="private-call",
                )
            conn.execute(message)
    convert = service._row_to_chat_message_record

    def reject_private_hydration(row, *, operation_id=None, for_listing=False):
        assert row.id != private_id
        return convert(row, operation_id=operation_id, for_listing=for_listing)

    monkeypatch.setattr(service, "_row_to_chat_message_record", reject_private_hydration)
    if violation is None:
        transcript = asyncio.run(service.get_messages(session.id, limit=None, include_private_evidence=False))
        assert [str(row.id) for row in transcript] == [public_id]
    else:
        with pytest.raises(AuditIntegrityError, match="dedicated Composer audit row"):
            asyncio.run(service.get_messages(session.id, limit=None, include_private_evidence=False))


def test_missing_core_landscape_table_is_stale_and_not_repaired(postgres_engine: Engine) -> None:
    init_landscape_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE validation_errors CASCADE")
    assert probe_landscape_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SchemaCompatibilityError):
        init_landscape_schema(postgres_engine)
    assert "validation_errors" not in inspect(postgres_engine).get_table_names()


def test_populated_pre_epoch_23_landscape_missing_policy_table_is_stale_without_catalog_mutation(
    postgres_engine: Engine,
) -> None:
    init_landscape_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO runs (
                    run_id, started_at, config_hash, settings_json, rate_limit_policy_json,
                    canonical_version, status, openrouter_catalog_sha256,
                    openrouter_catalog_source, payload_mode
                ) VALUES (
                    'pre-epoch-23', CURRENT_TIMESTAMP, :config_hash, '{}', :rate_limit_policy_json,
                    'v1', 'completed', :catalog_hash, 'bundled', 'AUDIT_ONLY'
                )
                """
            ),
            {"config_hash": "a" * 64, "catalog_hash": "b" * 64, "rate_limit_policy_json": NO_RATE_LIMIT_REGISTRY.to_json()},
        )
        conn.exec_driver_sql("DROP TABLE run_web_plugin_policy")
    before_tables = inspect(postgres_engine).get_table_names()

    assert probe_landscape_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SchemaCompatibilityError):
        init_landscape_schema(postgres_engine)

    assert inspect(postgres_engine).get_table_names() == before_tables
    with postgres_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM runs WHERE run_id='pre-epoch-23'")).scalar_one() == 1


def test_landscape_runtime_role_has_dml_but_no_ddl(postgres_engine: Engine) -> None:
    init_landscape_schema(postgres_engine)
    role = f"elspeth_runtime_{uuid.uuid4().hex}"
    password = f"runtime-{uuid.uuid4().hex}"
    database_name = postgres_engine.url.database
    assert database_name is not None and re.fullmatch(r"[a-z0-9_]+", database_name)
    assert re.fullmatch(r"[a-z0-9_]+", role)
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{password}'")
        # The cleanup's DROP OWNED BY needs the role's own privileges. A superuser
        # (the testcontainers admin) has them implicitly; a provisioned server's
        # non-superuser admin (Flexible Server, RDS master) holds only ADMIN
        # OPTION on a role it creates, so it grants itself membership explicitly.
        conn.exec_driver_sql(f'GRANT "{role}" TO CURRENT_USER')
        conn.exec_driver_sql(f'GRANT CONNECT ON DATABASE "{database_name}" TO "{role}"')
        conn.exec_driver_sql(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        conn.exec_driver_sql(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}"')
        conn.exec_driver_sql(f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"')

    runtime = create_engine(postgres_engine.url.set(username=role, password=password))
    try:
        with runtime.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM runs")).scalar_one() == 0
        with pytest.raises(SQLAlchemyError), runtime.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE runtime_must_not_create (id integer primary key)")
    finally:
        runtime.dispose()
        with postgres_engine.begin() as conn:
            conn.exec_driver_sql(f'DROP OWNED BY "{role}"')
            conn.exec_driver_sql(f'DROP ROLE "{role}"')


@pytest.mark.parametrize(
    "mutation",
    [
        "ALTER TABLE runs ALTER COLUMN config_hash TYPE text",
        "ALTER TABLE runs ALTER COLUMN config_hash DROP NOT NULL",
        "ALTER TABLE runs ALTER COLUMN config_hash SET DEFAULT 'changed'",
        "DELETE FROM elspeth_schema_identity",
        "ALTER TABLE rows DROP COLUMN source_read_ordinal",
        "ALTER TABLE rows ALTER COLUMN source_read_ordinal DROP NOT NULL",
        "ALTER TABLE rows DROP CONSTRAINT ck_rows_source_read_ordinal",
        "ALTER TABLE rows DROP CONSTRAINT ck_rows_source_read_ordinal; ALTER TABLE rows ADD CONSTRAINT ck_rows_source_read_ordinal CHECK (source_read_ordinal > 0)",
        "ALTER TABLE validation_errors ALTER COLUMN node_id DROP NOT NULL",
        "ALTER TABLE validation_errors DROP COLUMN source_error_ordinal",
        "ALTER TABLE validation_errors DROP CONSTRAINT ck_validation_errors_source_error_ordinal",
        "DROP INDEX uq_validation_errors_source_ordinal",
        "DROP INDEX uq_validation_errors_source_ordinal; CREATE INDEX uq_validation_errors_source_ordinal ON validation_errors (node_id)",
        "ALTER TABLE run_sources DROP COLUMN input_content_hash",
        "ALTER TABLE run_sources DROP CONSTRAINT ck_run_sources_input_content_hash_hex",
        "ALTER TABLE token_outcomes ALTER COLUMN outcome SET NOT NULL",
        "ALTER TABLE token_outcomes ADD COLUMN is_terminal INTEGER",
        "ALTER TABLE token_outcomes DROP COLUMN completed CASCADE",
        "ALTER TABLE token_outcomes DROP COLUMN path CASCADE",
        "DROP INDEX ix_tokens_run_id; CREATE INDEX ix_tokens_run_id ON tokens (row_id)",
        "ALTER TABLE runs DROP CONSTRAINT ck_runs_openrouter_catalog_source",
        "ALTER TABLE calls DROP CONSTRAINT calls_limiter_wait_nonnegative; "
        "ALTER TABLE calls ADD CONSTRAINT calls_limiter_wait_nonnegative CHECK (limiter_wait_ms IS NULL OR limiter_wait_ms > 0)",
        "DROP INDEX ix_token_outcomes_terminal_unique; CREATE UNIQUE INDEX ix_token_outcomes_terminal_unique ON token_outcomes (token_id) WHERE completed = 0",
    ],
)
def test_landscape_reflection_drift_is_stale_and_not_repaired(postgres_engine: Engine, mutation: str) -> None:
    init_landscape_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        for statement in mutation.split(";"):
            conn.exec_driver_sql(statement)
    assert probe_landscape_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SchemaCompatibilityError):
        init_landscape_schema(postgres_engine)


@pytest.mark.parametrize("constraint_type", ["u", "f"])
def test_landscape_missing_unique_or_fk_is_stale(postgres_engine: Engine, constraint_type: str) -> None:
    init_landscape_schema(postgres_engine)
    table_name = "run_sources" if constraint_type == "u" else "tokens"
    with postgres_engine.begin() as conn:
        constraint_name = conn.execute(
            text(
                """
                SELECT conname FROM pg_constraint
                WHERE conrelid = CAST(:table_name AS regclass) AND contype = :constraint_type
                ORDER BY conname LIMIT 1
                """
            ),
            {"table_name": table_name, "constraint_type": constraint_type},
        ).scalar_one()
        assert re.fullmatch(r"[a-z0-9_]+", constraint_name)
        conn.exec_driver_sql(f'ALTER TABLE "{table_name}" DROP CONSTRAINT "{constraint_name}"')
    assert probe_landscape_schema(postgres_engine) is SchemaState.STALE


@pytest.mark.parametrize("kind", ["session", "landscape"])
def test_foreign_target_is_stale_and_nonmutating(postgres_engine: Engine, kind: str) -> None:
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE unrelated (id integer primary key)")
    if kind == "session":
        assert probe_session_schema(postgres_engine) is SchemaState.STALE
        with pytest.raises(SessionSchemaError):
            init_session_schema(postgres_engine)
    else:
        assert probe_landscape_schema(postgres_engine) is SchemaState.STALE
        with pytest.raises(SchemaCompatibilityError):
            init_landscape_schema(postgres_engine)
    assert inspect(postgres_engine).get_table_names() == ["unrelated"]


def test_postgres_sqlite_sequence_is_foreign_and_nonmutating(postgres_engine: Engine) -> None:
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE sqlite_sequence (name text)")
    before = inspect(postgres_engine).get_table_names()

    assert probe_session_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SessionSchemaError):
        initialize_session_schema(postgres_engine)
    assert inspect(postgres_engine).get_table_names() == before
    with pytest.raises(SessionSchemaError):
        init_session_schema(postgres_engine)
    assert inspect(postgres_engine).get_table_names() == before


def test_session_partial_schema_is_stale_and_nonmutating(postgres_engine: Engine) -> None:
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE sessions (id VARCHAR PRIMARY KEY)")
    before = inspect(postgres_engine).get_table_names()
    assert probe_session_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SessionSchemaError):
        init_session_schema(postgres_engine)
    assert inspect(postgres_engine).get_table_names() == before


def test_session_wrong_shape_is_stale_and_nonmutating(postgres_engine: Engine) -> None:
    init_session_schema(postgres_engine)
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE sessions ALTER COLUMN title TYPE text")
    assert probe_session_schema(postgres_engine) is SchemaState.STALE
    with pytest.raises(SessionSchemaError):
        init_session_schema(postgres_engine)


@pytest.mark.parametrize("kind", ["session", "landscape"])
def test_concurrent_initializers_serialize_to_one_create_all(
    postgres_engine: Engine,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = session_metadata if kind == "session" else landscape_metadata
    initializer = init_session_schema if kind == "session" else init_landscape_schema
    original_create_all = metadata.create_all
    holder_entered = threading.Event()
    release_holder = threading.Event()
    call_count = 0
    count_lock = threading.Lock()

    def held_create_all(*args: object, **kwargs: object) -> None:
        nonlocal call_count
        with count_lock:
            call_count += 1
        holder_entered.set()
        assert release_holder.wait(timeout=10)
        original_create_all(*args, **kwargs)

    monkeypatch.setattr(metadata, "create_all", held_create_all)
    # This test proves the order of the two, not how fast the first one creates the tables.
    # test_lock_timeout_maps_to_redacted_busy_error proves the limit. In PostgreSQL 0 means no limit.
    monkeypatch.setattr(schema_probe_module, "_LOCK_TIMEOUT", "0")
    failures: list[BaseException] = []

    def worker() -> None:
        try:
            initializer(postgres_engine)
        except BaseException as exc:
            failures.append(exc)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(worker)
        assert holder_entered.wait(timeout=10)
        second = executor.submit(worker)
        deadline = time.monotonic() + 10
        observed_waiter = False
        try:
            while time.monotonic() < deadline:
                with postgres_engine.connect() as observer:
                    rows = (
                        observer.execute(
                            text(
                                """
                            SELECT granted FROM pg_locks
                            WHERE locktype='advisory' AND classid=:classid
                              AND objid = hashtext('elspeth_schema_init')::oid
                            """
                            ),
                            {"classid": schema_probe_module.ELSPETH_SCHEMA_INIT_LOCK_CLASSID},
                        )
                        .scalars()
                        .all()
                    )
                if rows.count(True) == 1 and rows.count(False) == 1:
                    observed_waiter = True
                    break
                time.sleep(0.05)
            assert observed_waiter
        finally:
            release_holder.set()
            first.result(timeout=15)
            second.result(timeout=15)
    assert failures == []
    assert call_count == 1
    assert (probe_session_schema if kind == "session" else probe_landscape_schema)(postgres_engine) is SchemaState.CURRENT


def test_lock_timeout_maps_to_redacted_busy_error(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(schema_probe_module, "_LOCK_TIMEOUT", "250ms")
    holder = postgres_engine.connect()
    holder.execute(
        text("SELECT pg_advisory_lock(:classid, hashtext('elspeth_schema_init'))"),
        {"classid": schema_probe_module.ELSPETH_SCHEMA_INIT_LOCK_CLASSID},
    )
    try:
        with pytest.raises(SchemaInitBusyError) as exc_info:
            init_session_schema(postgres_engine)
        assert isinstance(exc_info.value.__cause__, OperationalError)
        assert "postgresql" not in str(exc_info.value).lower()
        assert inspect(postgres_engine).get_table_names() == []
    finally:
        holder.execute(
            text("SELECT pg_advisory_unlock(:classid, hashtext('elspeth_schema_init'))"),
            {"classid": schema_probe_module.ELSPETH_SCHEMA_INIT_LOCK_CLASSID},
        )
        holder.close()


def test_schema_init_lock_functions_cannot_be_shadowed(postgres_engine: Engine) -> None:
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("CREATE SCHEMA lock_shadow")
        conn.exec_driver_sql("CREATE TABLE lock_shadow.calls (name text NOT NULL)")
        conn.exec_driver_sql(
            """
            CREATE FUNCTION lock_shadow.set_config(name text, new_value text, local_value boolean)
            RETURNS text LANGUAGE plpgsql VOLATILE AS $$
            BEGIN
                INSERT INTO lock_shadow.calls VALUES ('set_config');
                RETURN new_value;
            END
            $$
            """
        )
        conn.exec_driver_sql(
            """
            CREATE FUNCTION lock_shadow.hashtext(value text)
            RETURNS integer LANGUAGE plpgsql VOLATILE AS $$
            BEGIN
                INSERT INTO lock_shadow.calls VALUES ('hashtext');
                RETURN 7;
            END
            $$
            """
        )
        conn.exec_driver_sql(
            """
            CREATE FUNCTION lock_shadow.pg_advisory_lock(class_id integer, object_id integer)
            RETURNS void LANGUAGE plpgsql VOLATILE AS $$
            BEGIN
                INSERT INTO lock_shadow.calls VALUES ('lock');
                RETURN;
            END
            $$
            """
        )
        conn.exec_driver_sql(
            """
            CREATE FUNCTION lock_shadow.pg_advisory_unlock(class_id integer, object_id integer)
            RETURNS boolean LANGUAGE plpgsql VOLATILE AS $$
            BEGIN
                INSERT INTO lock_shadow.calls VALUES ('unlock');
                RETURN true;
            END
            $$
            """
        )

    shadowed = create_engine(
        postgres_engine.url,
        connect_args={"options": "-csearch_path=lock_shadow,pg_catalog,public"},
    )
    observed: list[tuple[list[str], int]] = []

    def body(conn: Connection) -> None:
        calls = list(conn.execute(text("SELECT name FROM lock_shadow.calls ORDER BY name")).scalars())
        lock_count = conn.execute(
            text("SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype = 'advisory' AND pid = pg_catalog.pg_backend_pid()")
        ).scalar_one()
        observed.append((calls, lock_count))

    try:
        _run_locked(shadowed, target="shadow-proof", body=body, verify=lambda _conn: None)
    finally:
        shadowed.dispose()

    assert observed == [([], 1)]


class _CustomBaseException(BaseException):
    pass


@pytest.mark.parametrize("outcome", ["success", "sqlstate_22012", "base_exception"])
def test_lock_is_released_after_body_outcome(postgres_engine: Engine, outcome: str) -> None:
    owner_pids: list[int] = []

    def body(conn: Connection) -> None:
        owner_pids.append(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
        if outcome == "sqlstate_22012":
            conn.exec_driver_sql("SELECT 1 / 0")
        if outcome == "base_exception":
            raise _CustomBaseException

    observer_engine = create_engine(postgres_engine.url, poolclass=NullPool)
    try:
        with observer_engine.connect() as observer:
            observer_pid = observer.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            if outcome == "success":
                _run_locked(
                    postgres_engine,
                    target="elspeth_schema_init",
                    body=body,
                    verify=lambda _conn: None,
                )
            else:
                expected = SQLAlchemyError if outcome == "sqlstate_22012" else _CustomBaseException
                with pytest.raises(expected):
                    _run_locked(
                        postgres_engine,
                        target="elspeth_schema_init",
                        body=body,
                        verify=lambda _conn: pytest.fail("verify must not run after body failure"),
                    )

            assert len(owner_pids) == 1
            assert observer_pid != owner_pids[0]
            acquired = observer.execute(
                text("SELECT pg_try_advisory_lock(:classid, hashtext('elspeth_schema_init'))"),
                {"classid": schema_probe_module.ELSPETH_SCHEMA_INIT_LOCK_CLASSID},
            ).scalar_one()
            try:
                assert acquired is True
            finally:
                if acquired:
                    assert (
                        observer.execute(
                            text("SELECT pg_advisory_unlock(:classid, hashtext('elspeth_schema_init'))"),
                            {"classid": schema_probe_module.ELSPETH_SCHEMA_INIT_LOCK_CLASSID},
                        ).scalar_one()
                        is True
                    )
    finally:
        observer_engine.dispose()


@pytest.mark.parametrize("kind", ["session", "landscape"])
def test_size_one_pool_initializer_reaches_current(postgres_url: str, kind: str) -> None:
    identifier = f"elspeth_schema_{uuid.uuid4().hex}"
    assert re.fullmatch(r"[a-z0-9_]+", identifier)
    admin = create_engine(postgres_url)
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{identifier}"')
    engine = create_engine(make_url(postgres_url).set(database=identifier), pool_size=1, max_overflow=0)
    try:
        if kind == "session":
            init_session_schema(engine)
            assert probe_session_schema(engine) is SchemaState.CURRENT
        else:
            init_landscape_schema(engine)
            assert probe_landscape_schema(engine) is SchemaState.CURRENT
    finally:
        engine.dispose()
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql(f'DROP DATABASE "{identifier}" WITH (FORCE)')
        admin.dispose()


def test_catalog_proof_resists_shadowed_oid_equality(postgres_engine: Engine) -> None:
    with postgres_engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA equality_shadow"))
        connection.execute(
            text(
                "CREATE FUNCTION equality_shadow.always_equal(left_oid oid, right_oid oid) RETURNS boolean LANGUAGE sql IMMUTABLE AS 'SELECT true'"
            )
        )
        connection.execute(
            text("CREATE OPERATOR equality_shadow.= (FUNCTION = equality_shadow.always_equal, LEFTARG = oid, RIGHTARG = oid)")
        )
        connection.execute(
            text("CREATE FUNCTION equality_shadow.chr(codepoint integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT codepoint'")
        )
        connection.execute(text("SET LOCAL search_path = equality_shadow, pg_catalog, public"))
        rows = _text_builtin_identity_rows_on_connection(connection)
        assert ("text_result", "chr", 1, "int4") not in rows
        issues = _static_check_issues(
            "btrim(value_text, chr(49)) IS NOT NULL",
            "btrim(value_text::text, chr(49)) IS NOT NULL",
            builtin_connection=connection,
        )
    assert any(issue.subject.endswith("CHECK constraint SQL mismatch") for issue in issues)


def test_catalog_proof_resists_shadowed_text_concatenation(postgres_engine: Engine) -> None:
    with postgres_engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA concat_shadow"))
        connection.execute(
            text(
                "CREATE FUNCTION concat_shadow.text_text(left_value text, right_value text) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT 0'"
            )
        )
        connection.execute(text("CREATE OPERATOR concat_shadow.|| (FUNCTION = concat_shadow.text_text, LEFTARG = text, RIGHTARG = text)"))
        connection.execute(
            text(
                "CREATE FUNCTION concat_shadow.integer_text(left_value integer, right_value text) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT ''text,text''::text'"
            )
        )
        connection.execute(
            text("CREATE OPERATOR concat_shadow.|| (FUNCTION = concat_shadow.integer_text, LEFTARG = integer, RIGHTARG = text)")
        )
        connection.execute(
            text(
                "CREATE FUNCTION concat_shadow.text_varchar(left_value text, right_value varchar) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT left_value'"
            )
        )
        connection.execute(
            text("CREATE OPERATOR concat_shadow.|| (FUNCTION = concat_shadow.text_varchar, LEFTARG = text, RIGHTARG = varchar)")
        )
        connection.execute(text("SET LOCAL search_path = concat_shadow, pg_catalog, public"))
        rows = _text_builtin_identity_rows_on_connection(connection)
        assert ("operator_text_result", "||", 2, "text,text") not in rows
        issues = _static_check_issues(
            "btrim(value_text, chr(49) || chr(50)) IS NOT NULL",
            "btrim(value_text::text, chr(49) || chr(50)) IS NOT NULL",
            builtin_connection=connection,
        )
    assert any(issue.subject.endswith("CHECK constraint SQL mismatch") for issue in issues)
