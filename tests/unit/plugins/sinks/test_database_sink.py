"""Tests for database sink plugin."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import MetaData, Table, create_engine, select

from elspeth.contracts import ArtifactDescriptor, Determinism
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import ResolvedSinkEffectMode, SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.engine.orchestrator.preflight import SinkEffectCapabilityError, validate_sink_effect_capability
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks import database_sink
from elspeth.plugins.sinks.database_sink import DatabaseSink, DatabaseSinkConfig
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.factories import make_operation_context
from tests.fixtures.sqlite_sync import PlantedSQLiteConnections, assert_planted
from tests.fixtures.sqlite_sync import plant_sqlite_normal_sync as plant_sqlite_normal_sync

# Strict schema config for tests - DataPluginConfig now requires schema
# DatabaseSink requires fixed-column structure, so we use strict mode
# Tests that need specific fields define their own schema
STRICT_SCHEMA = {"mode": "fixed", "fields": ["id: int", "name: str"]}
EFFECT_LEDGER = {
    "table": "_elspeth_sink_effects",
    "schema_version": 1,
    "permissions": ["select", "insert"],
}


def test_database_sink_artifact_location(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")  # secret-scan: allow-this-line
    url = "postgresql://role:prefix/SyntheticTailQ729@host/db"  # secret-scan: allow-this-line
    sink = DatabaseSink({"url": url, "table": "output", "schema": STRICT_SCHEMA, "effect_ledger": EFFECT_LEDGER})
    descriptor = ArtifactDescriptor.for_database(
        url=sink._sanitized_url, table=sink._table_name, content_hash="a" * 64, payload_size=1, row_count=1
    )
    assert "SyntheticTailQ729" not in descriptor.path_or_uri
    assert descriptor.path_or_uri == "db://output@postgresql://role@host/db"
    assert "SyntheticTailQ729" not in sink._descriptor_json(descriptor)
    assert sink._engine is None


class TestDatabaseSinkEffectCapability:
    @pytest.mark.parametrize("driver", ["sqlite", "sqlite+pysqlite"])
    @pytest.mark.parametrize(
        "query",
        ["uri=true&cache=shared", "uri=true&cache=private", "uri=true&mode=ro", "uri=1&vfs=unix", "uri=true&timeout=3&other=sample"],
    )
    def test_sqlite_plain_filename_refuses_uri_suffix(self, driver: str, query: str, tmp_path: Path) -> None:
        url = f"{driver}:///{tmp_path / 'out.db'}?{query}"
        options = {"url": url, "table": "output", "schema": STRICT_SCHEMA, "effect_ledger": EFFECT_LEDGER}
        with pytest.raises(PluginConfigError, match="file:") as caught:
            DatabaseSink(options)
        with pytest.raises(PluginConfigError, match="file:") as preflight:
            DatabaseSink._resolve_sink_effect_mode(options, purpose=SinkEffectExecutionPurpose.FRESH)
        for error in (caught.value, preflight.value):
            assert error.field == "url"
            assert "out.db" not in str(error)
            assert query.split("&")[-1] not in str(error)
        assert not any(tmp_path.iterdir())

    @pytest.mark.parametrize("driver", ["sqlite", "sqlite+pysqlite"])
    @pytest.mark.parametrize(
        ("prefix", "query", "recorded"),
        [
            ("", "uri=true", "uri=true"),
            ("", "uri=true&timeout=3", "timeout=3.0&uri=true"),
            ("", "uri=false&cache=private", "uri=false"),
            ("file:", "uri=true&cache=shared", "cache=shared&uri=true"),
            ("file:", "uri=true&mode=ro", "mode=ro&uri=true"),
        ],
    )
    def test_sqlite_sink_records_applied_options(self, driver: str, prefix: str, query: str, recorded: str, tmp_path: Path) -> None:
        target = tmp_path / "out.db"
        target.touch()
        url = f"{driver}:///{prefix}{target}"
        options = {"url": f"{url}?{query}", "table": "output", "schema": STRICT_SCHEMA, "effect_ledger": EFFECT_LEDGER}
        assert DatabaseSink._resolve_sink_effect_mode(options, purpose=SinkEffectExecutionPurpose.FRESH) == ResolvedSinkEffectMode("append")
        sink = DatabaseSink(options)
        try:
            sink._ensure_engine_and_metadata_initialized()
            assert sink._engine is not None
            with sink._engine.connect() as connection:
                assert Path(connection.exec_driver_sql("PRAGMA database_list").one()[2]) == target
            descriptor = ArtifactDescriptor.for_database(
                url=sink._sanitized_url, table="output", content_hash="a" * 64, payload_size=1, row_count=1
            )
            assert descriptor.path_or_uri == f"db://output@{url}?{recorded}"
        finally:
            sink.close()

    def test_raw_mode_resolution_rejects_missing_ledger_without_construction(self, tmp_path: Path) -> None:
        with pytest.raises(SinkEffectCapabilityError, match="target-side effect ledger"):
            DatabaseSink._resolve_sink_effect_mode(
                {"url": f"sqlite:///{tmp_path / 'target.db'}", "table": "output", "schema": STRICT_SCHEMA},
                purpose=SinkEffectExecutionPurpose.FRESH,
            )

    @pytest.mark.parametrize("purpose", [SinkEffectExecutionPurpose.FRESH, SinkEffectExecutionPurpose.RESUME])
    @pytest.mark.parametrize("marker", [{"secret_ref": "OUTPUT_URL"}, {"secret_ref": "OUTPUT_URL", "secret_scope": "server"}])
    def test_raw_mode_resolution_takes_a_url_that_names_a_secret(self, purpose: SinkEffectExecutionPurpose, marker: dict[str, str]) -> None:
        options = {"url": marker, "table": "output", "schema": STRICT_SCHEMA, "effect_ledger": EFFECT_LEDGER}
        assert DatabaseSink._resolve_sink_effect_mode(options, purpose=purpose) == ResolvedSinkEffectMode("append")
        assert options["url"] == marker

    @pytest.mark.parametrize(
        ("changed", "refusal"),
        [
            ({"url": {"secret_ref": "OUTPUT_URL", "other": "x"}}, "url: Input should be a valid string"),
            ({"url": {"secret_ref": 3}}, "url: Input should be a valid string"),
            ({"url": ["OUTPUT_URL"]}, "url: Input should be a valid string"),
            ({"if_exists": "replace"}, "if_exists"),
            ({"table": " "}, "table name must not be empty"),
            ({"effect_ledger": None}, "target-side effect ledger"),
        ],
        ids=["more_than_a_marker", "no_name", "list", "mode", "table", "ledger"],
    )
    def test_raw_mode_resolution_still_reads_the_rest(self, changed: dict[str, object], refusal: str) -> None:
        options = {"url": {"secret_ref": "OUTPUT_URL"}, "table": "output", "schema": STRICT_SCHEMA, "effect_ledger": EFFECT_LEDGER}
        with pytest.raises((PluginConfigError, SinkEffectCapabilityError), match=refusal):
            DatabaseSink._resolve_sink_effect_mode({**options, **changed}, purpose=SinkEffectExecutionPurpose.FRESH)

    def test_raw_mode_resolution_accepts_declared_append_contract(self, tmp_path: Path) -> None:
        mode = DatabaseSink._resolve_sink_effect_mode(
            {
                "url": f"sqlite:///{tmp_path / 'target.db'}",
                "table": "output",
                "schema": STRICT_SCHEMA,
                "effect_ledger": EFFECT_LEDGER,
            },
            purpose=SinkEffectExecutionPurpose.FRESH,
        )

        assert mode == ResolvedSinkEffectMode("append")

    def test_effect_capability_requires_operator_declared_target_ledger(self, tmp_path: Path) -> None:
        target_path = tmp_path / "target.db"
        sink = DatabaseSink({"url": f"sqlite:///{target_path}", "table": "output", "schema": STRICT_SCHEMA})

        with pytest.raises(SinkEffectCapabilityError, match="target-side effect ledger"):
            validate_sink_effect_capability(sink, "append", SinkEffectInputKind.PIPELINE_MEMBERS)
        assert not target_path.exists()

    def test_config_refuses_replace_before_target_io(self, tmp_path: Path) -> None:
        target_path = tmp_path / "target.db"
        with pytest.raises(PluginConfigError, match="if_exists"):
            DatabaseSink(
                {
                    "url": f"sqlite:///{target_path}",
                    "table": "output",
                    "schema": STRICT_SCHEMA,
                    "if_exists": "replace",
                    "effect_ledger": EFFECT_LEDGER,
                }
            )
        assert not target_path.exists()

    @pytest.mark.parametrize(
        "driver", ["mssql", "mysql+pymysql", "oracle", "third_party", "sqlite+aiosqlite", "postgresql+asyncpg", "postgresql+pg8000"]
    )
    def test_effect_capability_rejects_unsupported_dialect_before_target_io(self, driver: str, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.contracts.database_url import DatabaseURLRejection
        from elspeth.contracts.url import SanitizedDatabaseUrl

        created: list[str] = []
        validate = SanitizedDatabaseUrl.__post_init__

        def track_record(record: SanitizedDatabaseUrl) -> None:
            created.append(record.sanitized_url)
            validate(record)

        monkeypatch.setattr(SanitizedDatabaseUrl, "__post_init__", track_record)
        options = {"table": "output", "schema": STRICT_SCHEMA, "effect_ledger": EFFECT_LEDGER}
        with pytest.raises(PluginConfigError) as caught:
            DatabaseSink({**options, "url": f"{driver}://localhost/example"})
        assert caught.value.cause == DatabaseURLRejection.UNSUPPORTED_DRIVER.value
        assert created == []
        DatabaseSink({**options, "url": "sqlite:///:memory:"})
        assert created == ["sqlite:///:memory:"]

    def test_config_schema_advertises_target_ledger_contract(self) -> None:
        schema = DatabaseSink.get_config_schema()

        ledger = schema["$defs"]["DatabaseEffectLedgerConfig"]
        assert schema["properties"]["effect_ledger"]["anyOf"][0]["$ref"].endswith("DatabaseEffectLedgerConfig")
        assert ledger["required"] == ["table", "permissions"]
        assert ledger["properties"]["schema_version"]["const"] == 1


class TestDatabaseSink:
    """Tests for DatabaseSink plugin."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        """Create a plugin context with real landscape and operation records."""
        return make_operation_context(
            node_id="sink",
            plugin_name="database_sink",
            node_type="SINK",
            operation_type="sink_write",
        )

    @pytest.fixture
    def db_url(self, tmp_path: Path) -> str:
        """Create a SQLite database URL."""
        return f"sqlite:///{tmp_path / 'test.db'}"

    def test_sqlite_connection_has_full_sync(self, db_url: str, sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
        def assert_full_sync(connection: sqlite3.Connection) -> None:
            assert connection.execute("PRAGMA synchronous").fetchone() == (2,)

        sink = DatabaseSink({"url": db_url, "table": "output", "schema": STRICT_SCHEMA})
        try:
            sink._ensure_engine_and_metadata_initialized()
            assert sink._engine is not None
            with sink._engine.connect() as connection:
                raw = connection.connection.driver_connection
                assert isinstance(raw, sqlite3.Connection)
                assert_planted(sqlite_starts_at_normal_sync, raw)
                assert_full_sync(raw)
                raw.execute("PRAGMA synchronous=NORMAL")
                with pytest.raises(AssertionError):
                    assert_full_sync(raw)
        finally:
            sink.close()

    def test_postgresql_engine_has_no_sqlite_listener(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pytest.importorskip("psycopg")
        url = "postgresql+psycopg://unused.invalid/output"

        def unexpected_connect() -> None:
            pytest.fail("engine setup must not connect or issue SQL")

        engine = create_engine(url, creator=unexpected_connect)
        listeners = tuple(engine.pool.dispatch.connect)

        def create_postgresql_engine(db_url: object, *, hide_parameters: bool) -> Any:
            assert db_url == engine.url
            assert hide_parameters is True
            return engine

        monkeypatch.setattr(database_sink, "create_engine", create_postgresql_engine)

        sink = DatabaseSink({"url": url, "table": "output", "schema": STRICT_SCHEMA})
        try:
            sink._ensure_engine_and_metadata_initialized()
            assert sink._engine is engine
            assert tuple(engine.pool.dispatch.connect) == listeners
        finally:
            sink.close()

    @pytest.mark.parametrize("table_name", ["<OPERATOR_REQUIRED>", "operator required", "operator_required"])
    def test_config_rejects_placeholder_table_name(self, table_name: str) -> None:
        with pytest.raises(PluginConfigError, match="placeholder"):
            DatabaseSinkConfig.from_dict(
                {
                    "url": "sqlite:///:memory:",
                    "table": table_name,
                    "schema": STRICT_SCHEMA,
                },
                plugin_name="database",
            )

    @pytest.mark.parametrize("table_name", ["todo", "unknown", "unset", "required"])
    def test_config_accepts_plain_placeholder_words_as_table_names(self, table_name: str) -> None:
        cfg = DatabaseSinkConfig.from_dict(
            {
                "url": "sqlite:///:memory:",
                "table": table_name,
                "schema": STRICT_SCHEMA,
            },
            plugin_name="database",
        )
        assert cfg.table == table_name

    def test_has_plugin_version(self) -> None:
        """DatabaseSink has plugin_version attribute."""
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        sink = inject_write_failure(DatabaseSink({"url": "sqlite:///:memory:", "table": "test", "schema": STRICT_SCHEMA}))
        assert sink.plugin_version == "1.0.0"

    def test_has_determinism(self) -> None:
        """DatabaseSink has determinism attribute."""
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        sink = inject_write_failure(DatabaseSink({"url": "sqlite:///:memory:", "table": "test", "schema": STRICT_SCHEMA}))
        assert sink.determinism == Determinism.IO_WRITE


class TestDatabaseSinkSecretHandling:
    """Tests for DatabaseSink secret sanitization behavior.

    These tests verify that DatabaseSink honors the ELSPETH_ALLOW_RAW_SECRETS
    environment variable consistently with other parts of the codebase.
    """

    def test_url_with_password_honors_dev_mode_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """DatabaseSink honors ELSPETH_ALLOW_RAW_SECRETS in dev environments.

        When ELSPETH_ALLOW_RAW_SECRETS=true is set but ELSPETH_FINGERPRINT_KEY
        is not set, the sink should initialize successfully by sanitizing the
        URL without requiring a fingerprint.
        """
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        # Simulate dev environment: no fingerprint key, but allow raw secrets
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")

        # Should not raise - dev mode allows sanitization without fingerprint
        sink = inject_write_failure(
            DatabaseSink(
                {
                    "url": "postgresql://user:secret@localhost/db",  # secret-scan: allow-this-line
                    "table": "test",
                    "schema": STRICT_SCHEMA,
                }
            )
        )

        # Verify URL was sanitized (password removed)
        assert "secret" not in sink._sanitized_url.sanitized_url
        # No fingerprint in dev mode
        assert sink._sanitized_url.fingerprint is None

    def test_url_with_password_fails_without_key_in_production_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """DatabaseSink raises error when password present but no key in production.

        When ELSPETH_ALLOW_RAW_SECRETS is not set (production mode) and no
        fingerprint key is available, initialization should fail.
        """
        from elspeth.core.config import SecretFingerprintError
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        # Should raise in production mode
        with pytest.raises(SecretFingerprintError, match="ELSPETH_FINGERPRINT_KEY"):
            DatabaseSink(
                {
                    "url": "postgresql://user:secret@localhost/db",  # secret-scan: allow-this-line
                    "table": "test",
                    "schema": STRICT_SCHEMA,
                }
            )

    def test_url_without_password_works_without_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """DatabaseSink works without key when URL has no password."""
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)

        # Should work - no password, no key needed
        sink = inject_write_failure(
            DatabaseSink(
                {
                    "url": "postgresql://user@localhost/db",
                    "table": "test",
                    "schema": STRICT_SCHEMA,
                }
            )
        )

        assert sink._sanitized_url.fingerprint is None


class TestDatabaseSinkCanonicalHashing:
    """Tests for canonical JSON hashing in DatabaseSink.

    Bug: P1-2026-01-21-databasesink-noncanonical-hash
    DatabaseSink uses json.dumps instead of canonical_json, causing:
    - Different hashes for unicode (RFC 8785 vs json.dumps escaping)
    - Crashes with numpy/pandas types
    - Invalid JSON output with NaN/Infinity (silently)

    The contract (docs/contracts/plugin-protocol.md:685) requires:
    "SHA-256 of canonical JSON payload BEFORE insert"
    """

    @pytest.fixture
    def ctx(self) -> PluginContext:
        """Create a plugin context with real landscape and operation records."""
        return make_operation_context(
            node_id="sink",
            plugin_name="database_sink",
            node_type="SINK",
            operation_type="sink_write",
        )

    @pytest.fixture
    def db_url(self, tmp_path: Path) -> str:
        """Create a SQLite database URL."""
        return f"sqlite:///{tmp_path / 'test.db'}"


class TestDatabaseSinkSchemaValidation:
    """Tests for DatabaseSink schema modes using infer-and-lock pattern.

    DatabaseSink supports all schema modes:
    - strict: columns from config, extras rejected at insert time
    - free: declared columns + extras from first row, then locked
    - dynamic: columns from first row, then locked

    Table schema is created on first write; subsequent rows must match.
    """

    @pytest.fixture
    def db_url(self, tmp_path: Path) -> str:
        """Create a SQLite database URL."""
        return f"sqlite:///{tmp_path / 'test.db'}"

    def test_accepts_strict_mode_schema(self, db_url: str) -> None:
        """DatabaseSink accepts strict mode - columns from config."""
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        strict_schema = {"mode": "fixed", "fields": ["id: int", "name: str"]}

        sink = inject_write_failure(DatabaseSink({"url": db_url, "table": "output", "schema": strict_schema}))
        assert sink is not None

    def test_accepts_free_mode_schema(self, db_url: str) -> None:
        """DatabaseSink accepts free mode - declared + first-row extras, then locked."""
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        free_schema = {"mode": "flexible", "fields": ["id: int"]}

        sink = inject_write_failure(DatabaseSink({"url": db_url, "table": "output", "schema": free_schema}))
        assert sink is not None

    def test_accepts_dynamic_schema(self, db_url: str) -> None:
        """DatabaseSink accepts dynamic mode - columns from first row, then locked."""
        from elspeth.plugins.sinks.database_sink import DatabaseSink

        dynamic_schema = {"mode": "observed"}

        sink = inject_write_failure(DatabaseSink({"url": db_url, "table": "output", "schema": dynamic_schema}))
        assert sink is not None


class TestPerRowConstraintDiversion:
    """Per-row diversion for per-row-attributable constraint failures.

    A bulk INSERT cannot say WHICH row violated a UNIQUE/NOT-NULL/CHECK/FK
    constraint. The sink attempts the batch inside a SAVEPOINT; on
    IntegrityError it rolls the savepoint back and re-executes the batch
    row-by-row (each in its own SAVEPOINT) so the offending row(s) can be
    diverted via _divert_row while the good rows commit. The whole sequence
    runs inside one outer engine.begin() transaction: nothing is durable
    until the outer commit, so a connection/operational failure mid-fallback
    rolls back EVERYTHING and is re-raised — never leaving committed-but-
    unrecorded rows.

    Connection/operational/programming errors are NOT per-row attributable
    and still raise (batch integrity).
    """

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_operation_context(
            node_id="sink-0",
            plugin_name="database",
            node_type="SINK",
            operation_type="sink_write",
        )

    def _read_rows(self, db_url: str, table: str) -> list[dict[str, Any]]:
        engine = create_engine(db_url)
        metadata = MetaData()
        tbl = Table(table, metadata, autoload_with=engine)
        with engine.connect() as conn:
            result = [dict(r._mapping) for r in conn.execute(select(tbl))]
        engine.dispose()
        return result


class _Diagnostics:
    """Models the PostgreSQL drivers' ``diag`` object: the server's structured error fields."""

    def __init__(self, constraint_name: object) -> None:
        self.constraint_name = constraint_name


class UniqueViolation(Exception):
    """Models a psycopg/psycopg2 per-SQLSTATE error class (named after the SQLSTATE condition)."""

    def __init__(self, message: str, constraint_name: object) -> None:
        super().__init__(message)
        self.diag = _Diagnostics(constraint_name)


class InvalidTextRepresentation(Exception):
    """A driver error without a ``diag`` attribute (a driver that exposes no structured fields)."""


_ROW_SENTINEL = "SNTL_ROW_VALUE_M2"


@pytest.mark.parametrize(
    ("constraint_name", "expected_suffix"),
    [
        ("orders_email_key", " on constraint orders_email_key"),
        # A quoted identifier is not printed: only a plain SQL identifier is.
        (f'odd "{_ROW_SENTINEL}" name', ""),
        (None, ""),
        (7, ""),
    ],
    ids=["plain-identifier", "quoted-identifier-omitted", "absent", "non-str"],
)
def test_constraint_failure_reason_names_the_constraint_never_the_message(constraint_name: object, expected_suffix: str) -> None:
    """review-codexfix-handoffs-r1 M2: the reason carries the constraint name the driver reports as a field."""
    from sqlalchemy.exc import IntegrityError

    from elspeth.plugins.sinks.database_sink import _constraint_failure_reason

    driver_error = UniqueViolation(f"Key (email)=({_ROW_SENTINEL}) already exists", constraint_name)
    reason = _constraint_failure_reason(IntegrityError("INSERT ...", {"email": _ROW_SENTINEL}, driver_error))

    assert reason == "Constraint violation: unique_violation (UniqueViolation)" + expected_suffix
    assert _ROW_SENTINEL not in reason


def test_constraint_failure_reason_without_driver_diagnostics() -> None:
    from sqlalchemy.exc import DataError

    from elspeth.plugins.sinks.database_sink import _constraint_failure_reason

    driver_error = InvalidTextRepresentation(f'invalid input syntax for type integer: "{_ROW_SENTINEL}"')
    reason = _constraint_failure_reason(DataError("INSERT ...", {}, driver_error))

    assert reason == "Constraint violation: data_error (InvalidTextRepresentation)"
