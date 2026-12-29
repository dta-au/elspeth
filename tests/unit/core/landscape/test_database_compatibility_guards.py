"""Regression tests for LandscapeDB schema and journal compatibility guardrails."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateIndex, CreateTable

import elspeth.core.landscape.database as database_module
from elspeth.contracts.database_url import parse_database_url
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, metadata, runs_table, schema_identity_table, token_work_items_table
from elspeth.core.schema_identity import insert_schema_identity


def _make_instance(url: str) -> LandscapeDB:
    """Create a LandscapeDB instance without running constructor side effects."""
    instance = LandscapeDB.__new__(LandscapeDB)
    instance.connection_string = url
    instance._passphrase = None
    instance._journal = None
    instance._engine = create_engine(url, echo=False)
    instance._require_existing_schema = False
    return instance


def _stamp_current_landscape_identity(engine: Engine) -> None:
    with engine.begin() as connection:
        insert_schema_identity(
            connection,
            schema_identity_table,
            store_kind="landscape",
            schema_epoch=SQLITE_SCHEMA_EPOCH,
        )


class _InspectorFake:
    def __init__(
        self,
        *,
        table_names: list[str] | None = None,
        columns: dict[str, list[dict[str, object]]] | None = None,
        foreign_keys: list[dict[str, object]] | dict[str, list[dict[str, object]]] | None = None,
        check_constraints: list[dict[str, object]] | None = None,
        indexes: list[dict[str, object]] | None = None,
        get_table_names_error: Exception | None = None,
    ) -> None:
        self._table_names = table_names or []
        self._columns = columns or {}
        self._foreign_keys = foreign_keys or []
        self._check_constraints = check_constraints or []
        self._indexes = indexes or []
        self._get_table_names_error = get_table_names_error

    def get_table_names(self) -> list[str]:
        if self._get_table_names_error is not None:
            raise self._get_table_names_error
        return self._table_names

    def get_columns(self, table_name: str) -> list[dict[str, object]]:
        return self._columns[table_name]

    def get_foreign_keys(self, table_name: str) -> list[dict[str, object]]:
        if isinstance(self._foreign_keys, dict):
            return self._foreign_keys.get(table_name, [])
        return self._foreign_keys

    def get_check_constraints(self, _table_name: str) -> list[dict[str, object]]:
        return self._check_constraints

    def get_indexes(self, _table_name: str) -> list[dict[str, object]]:
        return self._indexes


class _CreateEngineFake:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        # Construction is lazy: no PostgreSQL connection is opened, but the
        # returned Engine supports the production event-listener contract.
        self.engine = create_engine("postgresql+psycopg://db.example/audit")

    def __call__(self, *args: object, **kwargs: object) -> Engine:
        self.calls.append((args, kwargs))
        return self.engine

    def assert_called_once_with(self, *args: object, **kwargs: object) -> None:
        assert self.calls == [(args, kwargs)]


class TestSyncSchemaEpochFutureGuard:
    """Coverage for _sync_sqlite_schema_epoch directional guard."""

    def test_sync_rejects_future_epoch(self, tmp_path: Path) -> None:
        """_sync_sqlite_schema_epoch must refuse to downgrade a future epoch.

        Regression: The method used != comparison, so a database from a
        newer ELSPETH version (epoch 2 when code expects 1) would be
        silently overwritten — destroying the newer epoch stamp.
        """
        db_path = tmp_path / "future_epoch.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH + 1}")
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError, match=r"newer.*epoch"):
            instance._sync_sqlite_schema_epoch()

        # Epoch must NOT have been downgraded
        with instance.engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        assert epoch == SQLITE_SCHEMA_EPOCH + 1
        instance.close()


class TestExplicitEngineKwargs:
    """Both Landscape construction paths must preserve explicit pool sizing."""

    def test_raw_constructor_forwards_engine_kwargs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _CreateEngineFake()
        monkeypatch.setattr(database_module, "create_engine", fake)
        monkeypatch.setattr(LandscapeDB, "_validate_schema", lambda self: None)
        monkeypatch.setattr(LandscapeDB, "_create_tables", lambda self: None)
        monkeypatch.setattr(LandscapeDB, "_create_additive_indexes", lambda self: None)
        monkeypatch.setattr(LandscapeDB, "_sync_schema_identity", lambda self: None)
        monkeypatch.setattr(LandscapeDB, "_sync_sqlite_schema_epoch", lambda self: None)

        LandscapeDB(
            "postgresql+psycopg://db.example/audit",
            pool_size=3,
            max_overflow=2,
            pool_pre_ping=True,
        )

        fake.assert_called_once_with(
            parse_database_url("postgresql+psycopg://db.example/audit"),
            echo=False,
            hide_parameters=True,
            pool_size=3,
            max_overflow=2,
            pool_pre_ping=True,
        )

    def test_from_url_forwards_engine_kwargs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _CreateEngineFake()
        monkeypatch.setattr(database_module, "create_engine", fake)
        monkeypatch.setattr(LandscapeDB, "_validate_schema", lambda self: None)

        LandscapeDB.from_url(
            "postgresql+psycopg://db.example/audit",
            create_tables=False,
            pool_size=3,
            max_overflow=2,
            pool_pre_ping=True,
        )

        fake.assert_called_once_with(
            parse_database_url("postgresql+psycopg://db.example/audit"),
            echo=False,
            hide_parameters=True,
            pool_size=3,
            max_overflow=2,
            pool_pre_ping=True,
        )

    def test_sqlcipher_rejects_engine_kwargs(self) -> None:
        with pytest.raises(ValueError, match="engine kwargs"):
            LandscapeDB("sqlite:///audit.db", passphrase="fake", pool_size=3)


@pytest.mark.parametrize("driver", ["sqlite", "sqlite+pysqlite"])
def test_sqlite_memory_admission_requires_a_memory_filename(driver: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    memory = f"{driver}:///:memory:?uri=true"
    with pytest.raises(ValueError, match="URI parameters"):
        LandscapeDB.from_url(f"{memory}&cache=shared").close()
    with pytest.raises(ValueError, match="URI parameters"):
        LandscapeDB(f"{memory}&mode=ro").close()
    with LandscapeDB.from_url(f"{memory}&timeout=3") as db, db.connection() as conn:
        main = conn.exec_driver_sql("PRAGMA database_list").first()
        assert main is not None and main[2] == ""
    assert not any(tmp_path.iterdir())


class TestSyncSchemaEpochDirectionalGuard:
    def test_populated_epoch_22_is_refused_before_create_all_and_left_unchanged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_path = tmp_path / "epoch_22_populated.db"
        url = f"sqlite:///{db_path}"
        engine = create_engine(url)
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE run_web_plugin_policy")
            conn.execute(
                runs_table.insert().values(
                    run_id="legacy-run",
                    started_at=datetime(2026, 7, 14, tzinfo=UTC),
                    config_hash="a" * 64,
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version="v1",
                    status="completed",
                    seeded_from_cache=False,
                    openrouter_catalog_sha256="b" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
            conn.exec_driver_sql("PRAGMA user_version = 22")
        engine.dispose()

        def unexpected_create_all(*_args: object, **_kwargs: object) -> None:
            pytest.fail("metadata.create_all must not mutate a populated epoch-22 database")

        monkeypatch.setattr(metadata, "create_all", unexpected_create_all)
        with pytest.raises(SchemaCompatibilityError, match=r"epoch|outdated"):
            LandscapeDB(url)

        check = create_engine(url)
        try:
            assert "run_web_plugin_policy" not in inspect(check).get_table_names()
            with check.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == 22
                assert conn.execute(text("SELECT count(*) FROM runs")).scalar_one() == 1
        finally:
            check.dispose()

    def test_sync_refuses_existing_epoch_zero(self, tmp_path: Path) -> None:
        """Existing unstamped databases must never be restamped in place."""
        db_path = tmp_path / "unstamped.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        with pytest.raises(SchemaCompatibilityError, match="Preserve this store unchanged"):
            instance._sync_sqlite_schema_epoch()

        with instance.engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        assert epoch == 0
        instance.close()

    def test_sync_noops_on_current_epoch(self, tmp_path: Path) -> None:
        """_sync_sqlite_schema_epoch is a no-op when epoch already matches."""
        db_path = tmp_path / "current_epoch.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        instance._sync_sqlite_schema_epoch()  # Should not raise

        with instance.engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        assert epoch == SQLITE_SCHEMA_EPOCH
        instance.close()


class TestSchemaCompatibilityGuards:
    """Coverage for fail-fast schema compatibility checks."""

    def test_phase5b_approved_prompt_artifact_hash_is_required_schema_contract(self) -> None:
        """Phase 5b call-hash anchor must participate in stale-DB detection.

        The Landscape metadata alone is not enough: existing SQLite audit DBs
        are validated against these required lists before runtime writes begin.
        """
        assert ("calls", "approved_prompt_artifact_hash") in database_module._REQUIRED_COLUMNS
        assert ("calls", "ix_calls_approved_prompt_artifact_hash") in database_module._REQUIRED_INDEXES

    def test_openrouter_catalog_source_check_is_required_schema_contract(self) -> None:
        """OpenRouter catalog source validity must participate in stale-DB detection."""
        assert ("runs", "openrouter_catalog_sha256") in database_module._REQUIRED_COLUMNS
        assert ("runs", "openrouter_catalog_source") in database_module._REQUIRED_COLUMNS
        assert ("runs", "ck_runs_openrouter_catalog_source") in database_module._REQUIRED_CHECK_CONSTRAINTS

    def test_from_url_rejects_runs_table_missing_openrouter_catalog_source_check(self, tmp_path: Path) -> None:
        """A stale runs table must fail before SQLite schema epoch stamping."""
        db_path = tmp_path / "stale_openrouter_catalog_check.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE runs")
            conn.execute(
                text(
                    """
                    CREATE TABLE runs (
                        run_id TEXT PRIMARY KEY,
                        source_schema_json TEXT,
                        source_field_resolution_json TEXT,
                        schema_contract_json TEXT,
                        schema_contract_hash TEXT,
                        runtime_val_manifest_json TEXT,
                        llm_call_count INTEGER,
                        seeded_from_cache BOOLEAN NOT NULL DEFAULT 0,
                        cache_key TEXT,
                        openrouter_catalog_sha256 TEXT NOT NULL,
                        openrouter_catalog_source TEXT NOT NULL
                    )
                    """
                )
            )
            conn.exec_driver_sql("PRAGMA user_version = 0")
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            LandscapeDB.from_url(f"sqlite:///{db_path}")

        msg = str(exc_info.value)
        assert "Missing check constraints:" in msg
        assert "runs.ck_runs_openrouter_catalog_source" in msg

        verify_engine = create_engine(f"sqlite:///{db_path}")
        with verify_engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        verify_engine.dispose()
        assert epoch == 0

    def test_collector_group_failure_reason_check_is_required_schema_contract(self) -> None:
        """The closed reason vocabulary folded into epoch 45 must participate in stale-DB detection."""
        assert ("collector_group_failures", "ck_collector_group_failures_failure_reason") in database_module._REQUIRED_CHECK_CONSTRAINTS

    def test_from_url_rejects_a_collector_group_failures_table_made_before_the_reason_check(self, tmp_path: Path) -> None:
        """A store created at the current epoch before the CHECK was folded in is refused, not silently opened.

        The fold carries no epoch bump (operator ruling 2026-09-25), so the
        epoch cannot tell such a store apart; the required CHECK does.
        """
        db_path = tmp_path / "pre_fold_collector_group_failures.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE collector_group_failures")
            conn.execute(
                text(
                    """
                    CREATE TABLE collector_group_failures (
                        run_id VARCHAR(64) NOT NULL,
                        group_id VARCHAR(64) NOT NULL,
                        collector_node_id VARCHAR(64) NOT NULL,
                        failure_reason VARCHAR(64) NOT NULL,
                        recorded_at DATETIME NOT NULL,
                        PRIMARY KEY (run_id, group_id),
                        FOREIGN KEY(run_id, group_id) REFERENCES group_records (run_id, group_id),
                        FOREIGN KEY(collector_node_id, run_id) REFERENCES nodes (node_id, run_id)
                    )
                    """
                )
            )
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            LandscapeDB.from_url(f"sqlite:///{db_path}")

        msg = str(exc_info.value)
        assert "Missing check constraints:" in msg
        assert "collector_group_failures.ck_collector_group_failures_failure_reason" in msg

    def test_from_url_rejects_a_scheduler_events_table_made_before_the_requeue_event_fold(self, tmp_path: Path) -> None:
        """A store created at epoch 46 before ``resume_requeue_failed`` joined the event_type CHECK is refused.

        The fold carries no epoch bump (lane ruling 2026-09-26: fold into 46 only
        if a pre-fold store is refused at open), so the epoch cannot tell such a
        store apart; startup shape validation of the CHECK does. The pre-fold
        table is today's DDL with exactly the new literal removed.
        """
        db_path = tmp_path / "pre_fold_scheduler_events.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        table = metadata.tables["scheduler_events"]
        current_ddl = str(CreateTable(table).compile(dialect=engine.dialect))
        pre_fold_ddl = current_ddl.replace(", 'resume_requeue_failed'", "")
        assert pre_fold_ddl != current_ddl  # the mutation really removed the literal
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE scheduler_events")
            conn.exec_driver_sql(pre_fold_ddl)
            for index in table.indexes:
                conn.exec_driver_sql(str(CreateIndex(index).compile(dialect=engine.dialect)))
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            LandscapeDB.from_url(f"sqlite:///{db_path}")

        msg = str(exc_info.value)
        assert "scheduler_events.ck_scheduler_events_event_type CHECK constraint SQL mismatch" in msg
        assert "Missing indexes" not in msg

    def test_from_url_rejects_a_sink_effect_streams_table_made_with_one_stream_per_role(self, tmp_path: Path) -> None:
        """An epoch-54 store from before streams lost their role is refused, not silently opened.

        The change carries no epoch bump, because no release had epoch 54, so
        the epoch cannot tell such a store apart; the required index does.
        """
        db_path = tmp_path / "stream_per_role.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        table = metadata.tables["sink_effect_streams"]
        ddl = str(CreateTable(table).compile(dialect=engine.dialect))
        earlier_ddl = ddl.replace(
            "requested_target_hash VARCHAR(64) NOT NULL",
            "role VARCHAR(16) NOT NULL CONSTRAINT ck_sink_effect_streams_role CHECK (role IN ('primary','failsink')), "
            "requested_target_hash VARCHAR(64) NOT NULL",
        )
        assert earlier_ddl != ddl
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE sink_effect_streams")
            conn.exec_driver_sql(earlier_ddl)
            conn.exec_driver_sql(
                "CREATE UNIQUE INDEX uq_sink_effect_stream_identity "
                "ON sink_effect_streams (run_id, sink_node_id, role, requested_target_hash)"
            )
        engine.dispose()
        before = db_path.read_bytes()

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            LandscapeDB.from_url(f"sqlite:///{db_path}")

        msg = str(exc_info.value)
        assert "Missing indexes" in msg
        assert "sink_effect_streams.uq_sink_effect_stream_output" in msg
        assert db_path.read_bytes() == before

    def test_checkpoint_sequence_uniqueness_is_required_schema_contract(self) -> None:
        """Per-run checkpoint ordering must be mechanically unique in fresh and stale DBs."""
        assert ("checkpoints", "ix_checkpoints_run_sequence_unique") in database_module._REQUIRED_INDEXES

    def test_run_sources_source_node_fk_is_required_schema_contract(self) -> None:
        """Per-source resume metadata must point at a registered source node in the same run."""
        assert (
            "run_sources",
            ("source_node_id", "run_id"),
            "nodes",
            ("node_id", "run_id"),
        ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS

    def test_token_work_items_run_scoped_fks_are_required_schema_contract(self) -> None:
        """Scheduler resume rows must point at token/node cursors owned by the same run."""
        assert (
            "token_work_items",
            ("token_id", "run_id"),
            "tokens",
            ("token_id", "run_id"),
        ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS
        assert (
            "token_work_items",
            ("row_id", "run_id"),
            "rows",
            ("row_id", "run_id"),
        ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS
        assert (
            "token_work_items",
            ("node_id", "run_id"),
            "nodes",
            ("node_id", "run_id"),
        ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS
        assert (
            "token_work_items",
            ("coalesce_node_id", "run_id"),
            "nodes",
            ("node_id", "run_id"),
        ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS

    def test_routing_events_run_scoped_fks_are_required_schema_contract(self) -> None:
        """Routing events must point at state and edge rows owned by the same run."""
        assert ("routing_events", "run_id") in database_module._REQUIRED_COLUMNS
        assert (
            "routing_events",
            ("state_id", "run_id"),
            "node_states",
            ("state_id", "run_id"),
        ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS
        assert (
            "routing_events",
            ("edge_id", "run_id"),
            "edges",
            ("edge_id", "run_id"),
        ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS

    def test_token_work_items_resume_identity_columns_are_required_schema_contract(self) -> None:
        """Scheduler resume fields must participate in stale-DB detection."""
        required_token_work_columns = {column for table, column in database_module._REQUIRED_COLUMNS if table == "token_work_items"}
        assert {
            "run_id",
            "token_id",
            "row_id",
            "node_id",
            "step_index",
            "ingest_sequence",
            "queue_key",
            "barrier_key",
            "on_success_sink",
            "pending_sink_name",
            "pending_outcome",
            "pending_path",
            "pending_error_hash",
            "pending_error_message",
            "join_group_id",
            "lineage_path_json",
            "coalesce_node_id",
            "coalesce_name",
            "attempt",
            "lease_owner",
            "lease_expires_at",
            "created_at",
            "updated_at",
        } <= required_token_work_columns
        assert {
            ("group_records", "ix_group_records_empty"),
            ("token_work_items", "ix_token_work_items_ready"),
            ("token_work_items", "ix_token_work_items_pending_sink"),
            ("token_work_items", "ix_token_work_items_intake"),
            ("token_work_items", "ix_token_work_items_lease"),
            ("token_work_items", "ix_token_work_items_recovery"),
            ("token_work_items", "ix_token_work_items_pending_sink_token"),
            ("token_work_items", "uq_token_work_items_terminal_identity"),
        } <= set(database_module._REQUIRED_INDEXES)
        assert (
            "token_work_items",
            "ck_token_work_items_lease_owner_required_when_leased",
        ) in database_module._REQUIRED_CHECK_CONSTRAINTS

    def test_pending_sink_terminalization_index_covers_token_callback_lookup(self) -> None:
        """Sink callback terminalization must be token-scoped, not run-scan shaped."""
        index = next(index for index in token_work_items_table.indexes if index.name == "ix_token_work_items_pending_sink_token")

        assert [column.name for column in index.columns] == [
            "run_id",
            "token_id",
            "status",
            "pending_sink_name",
        ]

    def test_terminal_scheduler_identity_index_is_partial_on_sqlite_and_postgresql(self) -> None:
        """Terminal identity uniqueness must not constrain ordinary node work."""
        index = next(index for index in token_work_items_table.indexes if index.name == "uq_token_work_items_terminal_identity")

        sqlite_ddl = str(CreateIndex(index).compile(dialect=sqlite.dialect()))
        postgres_ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))

        assert "WHERE node_id IS NULL" in sqlite_ddl
        assert "WHERE node_id IS NULL" in postgres_ddl
        assert "node_id" not in [column.name for column in index.columns]

    def test_validate_schema_rejects_missing_scheduler_resume_identity_column(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Epoch-12 scheduler resume identity columns must fail stale DBs early."""
        db_path = tmp_path / "missing_scheduler_resume_identity.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(
                text(
                    """
                    CREATE TABLE token_work_items (
                        work_item_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        available_at TEXT NOT NULL,
                        row_payload_json TEXT NOT NULL,
                        on_success_sink TEXT
                    )
                    """
                )
            )
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"token_work_items": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "token_work_items.lineage_path_json" in msg
        assert "Landscape database schema is outdated" in msg
        assert "Pre-1.0 schemas are not migrated in place" in msg
        instance.close()

    @pytest.mark.parametrize("column_name", ["token_id", "row_id", "ingest_sequence", "attempt"])
    def test_validate_schema_rejects_missing_scheduler_core_column(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        column_name: str,
    ) -> None:
        """Scheduler identity and ordering fields are part of the durable schema contract."""
        db_path = tmp_path / f"missing_scheduler_{column_name}.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(text("DROP TABLE token_work_items"))
            columns = [
                "work_item_id TEXT PRIMARY KEY",
                "run_id TEXT NOT NULL",
                "token_id TEXT NOT NULL",
                "row_id TEXT NOT NULL",
                "node_id TEXT",
                "step_index INTEGER NOT NULL",
                "ingest_sequence INTEGER NOT NULL",
                "row_payload_json TEXT NOT NULL",
                "status TEXT NOT NULL",
                "queue_key TEXT",
                "barrier_key TEXT",
                "on_success_sink TEXT",
                "branch_name TEXT",
                "fork_group_id TEXT",
                "join_group_id TEXT",
                "expand_group_id TEXT",
                "coalesce_node_id TEXT",
                "coalesce_name TEXT",
                "attempt INTEGER NOT NULL",
                "lease_owner TEXT",
                "lease_expires_at TEXT",
                "available_at TEXT NOT NULL",
                "created_at TEXT NOT NULL",
                "updated_at TEXT NOT NULL",
            ]
            conn.execute(text(f"CREATE TABLE token_work_items ({', '.join(c for c in columns if not c.startswith(column_name + ' '))})"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        assert f"token_work_items.{column_name}" in str(exc_info.value)
        instance.close()

    def test_validate_schema_rejects_missing_terminal_scheduler_uniqueness_index(self, tmp_path: Path) -> None:
        """Terminal scheduler identity uniqueness must fail stale DBs early."""
        db_path = tmp_path / "missing_terminal_scheduler_identity_index.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(text("DROP INDEX uq_token_work_items_terminal_identity"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "token_work_items.uq_token_work_items_terminal_identity" in msg
        assert "Landscape database schema is outdated" in msg
        instance.close()

    def test_validate_schema_rejects_missing_scheduler_recovery_index(self, tmp_path: Path) -> None:
        """Scheduler recovery index is required for stale-DB compatibility checks."""
        db_path = tmp_path / "missing_scheduler_recovery_index.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(text("DROP INDEX ix_token_work_items_recovery"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "token_work_items.ix_token_work_items_recovery" in msg
        assert "Landscape database schema is outdated" in msg
        instance.close()

    @pytest.mark.parametrize(
        ("table", "index"),
        [
            ("token_work_items", "ix_token_work_items_ready"),
            ("token_work_items", "ix_token_work_items_pending_sink"),
            ("token_work_items", "ix_token_work_items_intake"),
            ("group_records", "ix_group_records_empty"),
            ("group_losses", "ix_group_losses_unadopted"),
        ],
    )
    def test_a_store_without_an_index_of_the_work_queue_is_refused_on_open(self, tmp_path: Path, table: str, index: str) -> None:
        db_path = tmp_path / "no_queue_index.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(text(f"DROP INDEX {index}"))
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError, match=rf"{table}\.{index}"):
            LandscapeDB.from_url(f"sqlite:///{db_path}")

    def test_run_coordination_substrate_is_required_schema_contract(self) -> None:
        """Epoch-21 coordination tables must participate in stale-DB detection (ADR-030)."""
        assert ("token_work_items", "barrier_adopted_epoch") in database_module._REQUIRED_COLUMNS
        required_fks = set(database_module._REQUIRED_FOREIGN_KEYS)
        assert {
            ("run_coordination", "run_id", "runs"),
            ("run_workers", "run_id", "runs"),
            ("run_coordination_events", "run_id", "runs"),
            ("group_losses", "run_id", "runs"),
        } <= required_fks
        required_checks = set(database_module._REQUIRED_CHECK_CONSTRAINTS)
        assert {
            ("run_coordination", "ck_run_coordination_seat_liveness_paired"),
            ("run_workers", "ck_run_workers_role"),
            ("run_workers", "ck_run_workers_status"),
            ("run_workers", "ck_run_workers_evicted_at_paired"),
            ("run_coordination_events", "ck_run_coordination_events_event_type"),
        } <= required_checks
        required_indexes = set(database_module._REQUIRED_INDEXES)
        assert {
            ("run_workers", "ix_run_workers_liveness"),
            ("run_coordination_events", "uq_run_coordination_events_event_id"),
            ("run_coordination_events", "ix_run_coordination_events_run"),
            ("group_losses", "uq_group_losses_natural"),
        } <= required_indexes
        # Coordination tables are mandatory, never tolerated-as-absent.
        assert not {"run_coordination", "run_workers", "run_coordination_events", "group_losses"} & set(
            database_module._ADDITIVE_TABLE_NAMES
        )

    def test_validate_schema_rejects_token_work_items_missing_barrier_adopted_epoch(self, tmp_path: Path) -> None:
        """Epoch-21 adoption CAS marker must fail stale DBs early."""
        db_path = tmp_path / "missing_barrier_adopted_epoch.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            # SQLite refuses to drop a column that an index condition names.
            conn.execute(text("DROP INDEX ix_token_work_items_intake"))
            conn.exec_driver_sql("ALTER TABLE token_work_items DROP COLUMN barrier_adopted_epoch")
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        assert "token_work_items.barrier_adopted_epoch" in str(exc_info.value)
        instance.close()

    def test_validate_schema_rejects_missing_run_workers_liveness_index(self, tmp_path: Path) -> None:
        """The run_workers liveness/membership index must fail stale DBs early."""
        db_path = tmp_path / "missing_run_workers_liveness_index.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(text("DROP INDEX ix_run_workers_liveness"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "run_workers.ix_run_workers_liveness" in msg
        assert "Landscape database schema is outdated" in msg
        instance.close()

    def test_validate_schema_rejects_run_coordination_missing_seat_liveness_check(self, tmp_path: Path) -> None:
        """The vacant-seat ⇔ no-liveness-clock pairing CHECK must fail stale DBs early."""
        db_path = tmp_path / "missing_seat_liveness_check.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(text("DROP TABLE run_coordination"))
            conn.execute(
                text(
                    """
                    CREATE TABLE run_coordination (
                        run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
                        leader_worker_id TEXT,
                        leader_epoch INTEGER NOT NULL DEFAULT 0,
                        leader_heartbeat_expires_at TIMESTAMP,
                        updated_at TIMESTAMP NOT NULL
                    )
                    """
                )
            )
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "run_coordination.ck_run_coordination_seat_liveness_paired" in msg
        assert "Landscape database schema is outdated" in msg
        instance.close()

    def test_validate_schema_rejects_group_losses_missing_run_fk(self, tmp_path: Path) -> None:
        """The group-loss ledger must point at its owning run in stale DBs too."""
        db_path = tmp_path / "missing_group_losses_run_fk.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(text("DROP TABLE group_losses"))
            conn.execute(
                text(
                    """
                    CREATE TABLE group_losses (
                        loss_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        closer_name TEXT NOT NULL,
                        group_id TEXT NOT NULL,
                        member_key TEXT NOT NULL,
                        token_id TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        recorded_by TEXT NOT NULL,
                        recorded_at TIMESTAMP NOT NULL,
                        adopted_epoch INTEGER,
                        FOREIGN KEY (token_id, run_id) REFERENCES tokens (token_id, run_id)
                    )
                    """
                )
            )
            conn.execute(text("CREATE UNIQUE INDEX uq_group_losses_natural ON group_losses (run_id, closer_name, group_id, member_key)"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "group_losses.run_id → runs" in msg
        assert "Landscape database schema is outdated" in msg
        instance.close()

    def test_validate_schema_rejects_incompatible_schema_epoch(self, tmp_path: Path) -> None:
        """Stamped SQLite schema epochs enforce the pre-1.0 recreate boundary."""
        db_path = tmp_path / "wrong_epoch.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH + 1}")
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "schema epoch is incompatible" in msg
        assert f"Database epoch: {SQLITE_SCHEMA_EPOCH + 1}" in msg
        assert f"Current epoch: {SQLITE_SCHEMA_EPOCH}" in msg
        instance.close()

    def test_schema_managing_open_never_invokes_in_place_migration(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Before 1.0, startup creates fresh schemas but never transforms old ones."""

        def forbidden_migration(_self: LandscapeDB) -> None:
            raise AssertionError("pre-1.0 startup invoked an in-place schema migration")

        monkeypatch.setattr(LandscapeDB, "_migrate_sqlite_schema", forbidden_migration, raising=False)

        db = LandscapeDB(f"sqlite:///{tmp_path / 'fresh-only.db'}")
        db.close()

    def test_older_epoch_is_rejected_without_mutation(self, tmp_path: Path) -> None:
        """An older store is preserved and requires an explicitly new target."""
        db_path = tmp_path / "recreate-boundary.db"
        db = LandscapeDB(f"sqlite:///{db_path}")
        db.close()

        predecessor_epoch = SQLITE_SCHEMA_EPOCH - 1
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {predecessor_epoch}")
            conn.exec_driver_sql(
                "UPDATE elspeth_schema_identity SET schema_epoch = :epoch WHERE singleton_id = 1",
                {"epoch": predecessor_epoch},
            )
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError, match=r"schema epoch is incompatible|predates.*one-way schema boundary"):
            LandscapeDB(f"sqlite:///{db_path}")

        engine = create_engine(f"sqlite:///{db_path}")
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == predecessor_epoch
            assert conn.exec_driver_sql("SELECT schema_epoch FROM elspeth_schema_identity").scalar_one() == predecessor_epoch
        engine.dispose()

    def test_validate_schema_rejects_adr018_token_outcomes_shape(self, tmp_path: Path) -> None:
        """ADR-018 token_outcomes stores must fail with ADR-019 remediation text."""
        db_path = tmp_path / "adr018_audit.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA user_version = 6")
            conn.execute(
                text(
                    """
                    CREATE TABLE token_outcomes (
                        outcome_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        token_id TEXT NOT NULL,
                        outcome TEXT NOT NULL,
                        is_terminal INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL
                    )
                    """
                )
            )
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            LandscapeDB(f"sqlite:///{db_path}")

        msg = str(exc_info.value)
        assert "Landscape database schema is outdated." in msg
        assert "schema epoch is incompatible" in msg
        assert "token_outcomes.completed" in msg
        assert "token_outcomes.path" in msg
        assert "token_outcomes.is_terminal" in msg
        assert "docs/runbooks/staging-session-db-recreation.md#current-procedure" in msg

    def test_validate_schema_rejects_token_outcomes_outcome_not_nullable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ADR-019 requires nullable outcome for non-terminal BUFFERED rows."""
        db_path = tmp_path / "outcome_not_nullable.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(
                text(
                    """
                    CREATE TABLE token_outcomes (
                        outcome_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        token_id TEXT NOT NULL,
                        outcome TEXT NOT NULL,
                        path TEXT NOT NULL,
                        completed INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL
                    )
                    """
                )
            )
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"token_outcomes": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", (("token_outcomes", "completed"), ("token_outcomes", "path")))
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "token_outcomes.outcome nullable" in msg
        assert "docs/runbooks/staging-session-db-recreation.md#current-procedure" in msg
        instance.close()

    def test_validate_schema_rejects_partial_manual_schema_with_stale_is_terminal(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Adding completed/path manually is not enough if stale is_terminal remains."""
        db_path = tmp_path / "stale_is_terminal.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(
                text(
                    """
                    CREATE TABLE token_outcomes (
                        outcome_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        token_id TEXT NOT NULL,
                        outcome TEXT,
                        path TEXT NOT NULL,
                        completed INTEGER NOT NULL,
                        is_terminal INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL
                    )
                    """
                )
            )
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"token_outcomes": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", (("token_outcomes", "completed"), ("token_outcomes", "path")))
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "token_outcomes.is_terminal" in msg
        assert "docs/runbooks/staging-session-db-recreation.md#current-procedure" in msg
        instance.close()

    def test_validate_schema_rejects_stale_terminal_index_predicate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SQLite partial unique indexes must predicate on completed, not is_terminal."""
        db_path = tmp_path / "stale_index_predicate.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            conn.execute(
                text(
                    """
                    CREATE TABLE token_outcomes (
                        outcome_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        token_id TEXT NOT NULL,
                        outcome TEXT,
                        path TEXT NOT NULL,
                        completed INTEGER NOT NULL,
                        is_terminal INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL
                    )
                    """
                )
            )
            conn.execute(text("CREATE UNIQUE INDEX ix_token_outcomes_terminal_unique ON token_outcomes(token_id) WHERE is_terminal = 1"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"token_outcomes": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", (("token_outcomes", "completed"), ("token_outcomes", "path")))
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "stale terminal index predicate" in msg
        assert "is_terminal" in msg
        assert "docs/runbooks/staging-session-db-recreation.md#current-procedure" in msg
        instance.close()

    def test_validate_schema_rejects_adr018_postgres_shape(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Non-SQLite existing Landscape schemas get the same ADR-019 guard."""
        import sqlalchemy

        instance = _make_instance(f"sqlite:///{tmp_path / 'postgres_shape.db'}")
        instance.connection_string = "postgresql://user@host/db"

        inspector = _InspectorFake(
            table_names=["runs", "token_outcomes"],
            columns={
                "runs": [{"name": "run_id"}],
                "token_outcomes": [
                    {"name": "outcome_id", "nullable": False},
                    {"name": "run_id", "nullable": False},
                    {"name": "token_id", "nullable": False},
                    {"name": "outcome", "nullable": False},
                    {"name": "is_terminal", "nullable": False},
                    {"name": "recorded_at", "nullable": False},
                ],
            },
            foreign_keys=[],
            check_constraints=[],
            indexes=[],
        )
        monkeypatch.setattr(sqlalchemy, "inspect", lambda engine: inspector)
        monkeypatch.setattr(
            database_module,
            "metadata",
            SimpleNamespace(tables={"runs": object(), "token_outcomes": object()}),
        )
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", (("token_outcomes", "completed"), ("token_outcomes", "path")))
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "token_outcomes.completed" in msg
        assert "token_outcomes.path" in msg
        assert "token_outcomes.is_terminal" in msg
        assert "token_outcomes.outcome nullable" in msg
        assert "docs/runbooks/staging-session-db-recreation.md#current-procedure" in msg
        instance.close()

    def test_validate_schema_reports_missing_tables_with_actionable_guidance(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Existing partial Landscape DBs must fail with clear remediation text."""
        db_path = tmp_path / "partial_landscape.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            # "runs" is a known Landscape table, so this DB is recognized as partial.
            conn.execute(text("CREATE TABLE runs (run_id TEXT PRIMARY KEY)"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", [])
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", [])

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Landscape database schema is outdated." in msg
        assert "Missing tables:" in msg
        assert "Pre-1.0 schemas are not migrated in place" in msg
        assert "Preserve this store unchanged" in msg
        assert "configure an explicitly new Landscape database" in msg
        assert f"Database: sqlite:///{db_path}" in msg
        instance.close()

    def test_validate_schema_error_scrubs_database_url_credentials(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Compatibility errors must not echo credential-bearing database URLs."""
        import sqlalchemy

        instance = _make_instance(f"sqlite:///{tmp_path / 'safe_descriptor_shape.db'}")
        instance.connection_string = "postgresql://user:rawsecret@db.internal/audit?password=querysecret&sslmode=require"  # secret-scan: allow-this-line -- fake redaction-test sentinels

        instance.engine.url = parse_database_url(instance.connection_string)
        inspector = _InspectorFake(
            table_names=["runs"],
            columns={"runs": [{"name": "run_id"}]},
            foreign_keys=[],
            check_constraints=[],
            indexes=[],
        )
        monkeypatch.setattr(sqlalchemy, "inspect", lambda engine: inspector)
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"runs": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", (("runs", "source_schema_json"),))
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Database: postgresql://user@db.internal/audit?sslmode=require" in msg
        assert "rawsecret" not in msg
        assert "querysecret" not in msg
        assert "password=" not in msg
        instance.close()

    def test_validate_schema_passphrase_error_scrubs_database_url_query_credentials(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SQLCipher compatibility errors must not echo DSN query credentials."""
        import sqlalchemy
        from sqlalchemy.exc import OperationalError

        instance = _make_instance(f"sqlite:///{tmp_path / 'encrypted.db'}?password=querysecret&timeout=5")
        inspector = _InspectorFake(
            get_table_names_error=OperationalError(
                "SELECT name FROM sqlite_master",
                {},
                Exception("file is not a database"),
            )
        )
        monkeypatch.setattr(sqlalchemy, "inspect", lambda engine: inspector)

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "encrypted or passphrase is incorrect" in msg
        assert "querysecret" not in msg
        assert "password=" not in msg
        assert "timeout=5" in msg
        instance.close()

    def test_safe_database_descriptor_scrubs_repeated_odbc_password_values(self) -> None:
        """The shared compatibility-error descriptor also scrubs ODBC DSN secrets."""
        descriptor = database_module._safe_database_descriptor(
            "mssql+pyodbc:///?"
            "odbc_connect=PWD%3Dfirst-secret%3BUID%3Dsa"
            "&odbc_connect=DRIVER%3D%7BSQL+Server%7D%3BPassword%3Dsecond-secret%3BServer%3Dhost"
        )

        assert "first-secret" not in descriptor
        assert "second-secret" not in descriptor
        assert "PWD" not in descriptor
        assert "Password" not in descriptor
        assert descriptor == "<unparseable database URL redacted (unsupported_driver)>"

    def test_validate_schema_reports_missing_required_columns(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Missing required columns must be listed deterministically in the error."""
        db_path = tmp_path / "missing_columns.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE tokens (token_id TEXT PRIMARY KEY)"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"tokens": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", [("tokens", "expand_group_id")])
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", [])

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Missing columns: tokens.expand_group_id" in msg
        assert "Pre-1.0 schemas are not migrated in place" in msg
        instance.close()

    def test_validate_schema_reports_missing_required_foreign_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Missing required foreign keys must fail fast with table/column context."""
        db_path = tmp_path / "missing_fk.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE transform_errors (token_id TEXT, transform_id TEXT)"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"transform_errors": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", [])
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", [("transform_errors", "token_id", "tokens")])

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Missing foreign keys:" in msg
        assert "transform_errors.token_id" in msg
        assert "tokens" in msg
        assert "Pre-1.0 schemas are not migrated in place" in msg
        instance.close()

    def test_validate_schema_rejects_stale_single_column_foreign_keys_for_run_scoped_error_tables(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Run-scoped error tables must require exact composite FK shapes."""
        import sqlalchemy

        instance = _make_instance(f"sqlite:///{tmp_path / 'stale_fk_shapes.db'}")

        inspector = _InspectorFake(
            table_names=["transform_errors", "tokens", "nodes"],
            columns={
                table_name: [{"name": column_name} for column_name in column_names]
                for table_name, column_names in {
                    "transform_errors": ("run_id", "token_id", "transform_id"),
                    "tokens": ("token_id", "run_id"),
                    "nodes": ("node_id", "run_id"),
                }.items()
            },
            foreign_keys=[
                {
                    "constrained_columns": ["token_id"],
                    "referred_table": "tokens",
                    "referred_columns": ["token_id"],
                },
                {
                    "constrained_columns": ["transform_id"],
                    "referred_table": "nodes",
                    "referred_columns": ["node_id"],
                },
            ],
        )

        monkeypatch.setattr(sqlalchemy, "inspect", lambda engine: inspector)
        monkeypatch.setattr(
            database_module,
            "metadata",
            SimpleNamespace(
                tables={
                    "transform_errors": object(),
                    "tokens": object(),
                    "nodes": object(),
                }
            ),
        )
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Missing composite foreign keys:" in msg
        assert "transform_errors(token_id, run_id) → tokens(token_id, run_id)" in msg
        assert "transform_errors(transform_id, run_id) → nodes(node_id, run_id)" in msg
        instance.close()

    def test_validate_schema_rejects_stale_resume_checkpoint_marker_foreign_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """resume_checkpoint_id is marker-only and must not retain the old checkpoint FK."""
        import sqlalchemy

        instance = _make_instance(f"sqlite:///{tmp_path / 'stale_resume_checkpoint_fk.db'}")

        inspector = _InspectorFake(
            table_names=["node_states", "checkpoints"],
            columns={
                table_name: [{"name": column_name} for column_name in column_names]
                for table_name, column_names in {
                    "node_states": ("state_id", "resume_checkpoint_id"),
                    "checkpoints": ("checkpoint_id",),
                }.items()
            },
            foreign_keys={
                "node_states": [
                    {
                        "constrained_columns": ["resume_checkpoint_id"],
                        "referred_table": "checkpoints",
                        "referred_columns": ["checkpoint_id"],
                    }
                ],
                "checkpoints": [],
            },
        )

        monkeypatch.setattr(sqlalchemy, "inspect", lambda engine: inspector)
        monkeypatch.setattr(database_module, "metadata", SimpleNamespace(tables={"node_states": object(), "checkpoints": object()}))
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Forbidden foreign keys:" in msg
        assert "node_states(resume_checkpoint_id) → checkpoints(checkpoint_id)" in msg
        assert "marker-only" in msg
        instance.close()

    def test_validate_schema_rejects_missing_runtime_required_columns(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Runtime write paths must not pass compatibility checks without their physical columns."""
        db_path = tmp_path / "missing_runtime_required_columns.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE runs ("
                    "run_id TEXT PRIMARY KEY, "
                    "source_field_resolution_json TEXT, "
                    "schema_contract_json TEXT, "
                    "schema_contract_hash TEXT, "
                    "runtime_val_manifest_json TEXT)"
                )
            )
            conn.execute(text("CREATE TABLE checkpoints (checkpoint_id TEXT PRIMARY KEY, barrier_scalars_json TEXT)"))
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(
            database_module,
            "metadata",
            SimpleNamespace(tables={"runs": object(), "checkpoints": object()}),
        )
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Missing columns:" in msg
        assert "runs.source_schema_json" in msg
        assert "checkpoints.format_version" in msg
        instance.close()

    def test_missing_check_constraint_raises_compatibility_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Missing required check constraints must be listed in the error."""
        db_path = tmp_path / "missing_check.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(
            database_module,
            "_REQUIRED_CHECK_CONSTRAINTS",
            (("runs", "ck_nonexistent_constraint"),),
        )

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Missing check constraints:" in msg
        assert "runs.ck_nonexistent_constraint" in msg
        assert "Pre-1.0 schemas are not migrated in place" in msg
        instance.close()

    def test_missing_index_raises_compatibility_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Missing required indexes must be listed in the error."""
        db_path = tmp_path / "missing_index.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        monkeypatch.setattr(
            database_module,
            "_REQUIRED_INDEXES",
            (("runs", "ix_nonexistent_index"),),
        )

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "Missing indexes:" in msg
        assert "runs.ix_nonexistent_index" in msg
        assert "Pre-1.0 schemas are not migrated in place" in msg
        instance.close()

    def test_validate_schema_rejects_stale_preflight_results_shape(self, tmp_path: Path) -> None:
        """Runtime preflight result writes must fail fast on stale physical tables."""
        db_path = tmp_path / "stale_preflight_results.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE preflight_results"))
            conn.execute(
                text(
                    """
                    CREATE TABLE preflight_results (
                        result_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL REFERENCES runs(run_id),
                        result_type TEXT NOT NULL,
                        name TEXT NOT NULL,
                        created_at DATETIME NOT NULL,
                        CONSTRAINT ck_preflight_result_type
                            CHECK (result_type IN ('dependency_run', 'commencement_gate', 'readiness_check'))
                    )
                    """
                )
            )
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "preflight_results.result_json" in msg
        assert "preflight_results.ix_preflight_results_run" in msg
        instance.close()

    def test_non_sqlite_require_existing_schema_rejects_empty_database(self, tmp_path: Path) -> None:
        """Non-SQLite path must reject empty databases when _require_existing_schema is set."""
        db_path = tmp_path / "empty_non_sqlite.db"
        engine = create_engine(f"sqlite:///{db_path}")
        # Do NOT call metadata.create_all — database has no Landscape tables
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        # Override connection_string to trigger the non-SQLite path
        instance.connection_string = "postgresql://user@host/db"
        instance._require_existing_schema = True

        with pytest.raises(SchemaCompatibilityError) as exc_info:
            instance._validate_schema()

        msg = str(exc_info.value)
        assert "does not contain any Landscape tables" in msg
        instance.close()

    def test_validate_schema_translates_sqlcipher_error_on_get_table_names(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """SQLCipher passphrase errors during get_table_names() must produce SchemaCompatibilityError.

        Regression: The OperationalError guard only covered inspect(engine),
        but SQLAlchemy's inspect is lazy — the actual DB read happens on
        get_table_names(), where the same "file is not a database" error fires.
        """
        import sqlalchemy
        from sqlalchemy.exc import OperationalError

        instance = _make_instance(f"sqlite:///{tmp_path / 'encrypted.db'}")

        inspector = _InspectorFake(
            get_table_names_error=OperationalError(
                "SELECT name FROM sqlite_master",
                {},
                Exception("file is not a database"),
            )
        )

        monkeypatch.setattr(sqlalchemy, "inspect", lambda engine: inspector)

        with pytest.raises(SchemaCompatibilityError, match="encrypted or passphrase is incorrect"):
            instance._validate_schema()

        instance.close()


def _composite_fk_id(entry: tuple[str, tuple[str, ...], str, tuple[str, ...]]) -> str:
    table, cols, ref_table, ref_cols = entry
    return f"{table}.{'+'.join(cols)}__to__{ref_table}.{'+'.join(ref_cols)}"


class TestRequiredCompositeForeignKeysExhaustive:
    """Each declared composite-FK contract must individually trigger
    ``SchemaCompatibilityError`` when missing from the database.

    Audit U-CORE-1 (2026-05-06) found that of the 14 entries in
    ``_REQUIRED_COMPOSITE_FOREIGN_KEYS``, **zero** were exercised: the only
    existing test monkeypatched the tuple to ``()`` to test an unrelated
    shape error. A production database silently missing any one of these
    composite FKs would pass schema validation and admit cross-run audit
    contamination — e.g. a ``token_outcomes`` row referencing a
    ``token_id`` from run A but recorded under run B, undetectable via
    the audit trail. This is the canonical failure mode of attributability
    in a Tier-1 trust system.

    The parametrize binds at collection time, so each declared entry
    becomes its own selectable test case (``-k`` filterable by table
    name). Adding a new entry to the production tuple automatically
    surfaces a new test case; conversely, removing an entry removes its
    coverage signal — the test surface tracks the production contract
    one-for-one.
    """

    @pytest.mark.parametrize(
        "fk_entry",
        database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS,
        ids=_composite_fk_id,
    )
    def test_missing_composite_fk_entry_rejected(
        self,
        fk_entry: tuple[str, tuple[str, ...], str, tuple[str, ...]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        table_name, constrained_columns, referenced_table, referenced_columns = fk_entry

        # Each table needs a column declaration covering its role in the FK.
        # Self-referential FKs (e.g. batches.retry_of_batch_id → batches.batch_id)
        # collapse into a single CREATE TABLE with the union of columns.
        columns_per_table: dict[str, set[str]] = {}
        columns_per_table.setdefault(table_name, set()).update(constrained_columns)
        columns_per_table.setdefault(referenced_table, set()).update(referenced_columns)

        db_path = tmp_path / "missing_composite_fk.db"
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
            for tbl, cols in columns_per_table.items():
                cols_sql = ", ".join(f"{col} TEXT" for col in sorted(cols))
                conn.exec_driver_sql(f"CREATE TABLE {tbl} ({cols_sql})")
        engine.dispose()

        instance = _make_instance(f"sqlite:///{db_path}")
        # Restrict expected_tables to just the two we declared so missing-table
        # checks don't fire and obscure the FK signal. Suppress every other
        # required-element tuple so this test only asserts the composite-FK path.
        monkeypatch.setattr(
            database_module,
            "metadata",
            SimpleNamespace(tables={tbl: object() for tbl in columns_per_table}),
        )
        # The name-only ``tables`` sentinel above is not a SQLAlchemy ``MetaData``, so full
        # shape collection cannot run against it; this focused guard asserts the named
        # high-signal diagnostic instead.
        monkeypatch.setattr(database_module, "collect_metadata_shape_issues", lambda *_args, **_kwargs: ())
        monkeypatch.setattr(database_module, "_REQUIRED_COLUMNS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_FOREIGN_KEYS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_COMPOSITE_FOREIGN_KEYS", (fk_entry,))
        monkeypatch.setattr(database_module, "_REQUIRED_CHECK_CONSTRAINTS", ())
        monkeypatch.setattr(database_module, "_REQUIRED_INDEXES", ())

        expected_fk_str = f"{table_name}({', '.join(constrained_columns)}) → {referenced_table}({', '.join(referenced_columns)})"

        with pytest.raises(SchemaCompatibilityError, match=re.escape(expected_fk_str)):
            instance._validate_schema()
        instance.close()


class TestJournalPathGuards:
    """Coverage for from_url journal path derivation failure modes."""

    @pytest.mark.parametrize(
        ("missing_indexes", "statement_count"),
        [
            pytest.param(tuple(database_module._ADDITIVE_INDEX_OWNERS), 3, id="all-additive-indexes"),
            pytest.param(("ix_tokens_run_id",), 1, id="tokens-run-id-only"),
        ],
    )
    def test_from_url_admits_store_after_applying_additive_index_guidance(
        self, tmp_path: Path, missing_indexes: tuple[str, ...], statement_count: int
    ) -> None:
        url = f"sqlite:///{tmp_path / 'landscape.db'}"
        with LandscapeDB.from_url(url) as opened, opened.engine.begin() as conn:
            for name in missing_indexes:
                conn.exec_driver_sql(f"DROP INDEX {name}")

        with pytest.raises(SchemaCompatibilityError) as raised:
            LandscapeDB.from_url(url)
        statements = [line for line in str(raised.value).splitlines() if line.startswith("CREATE INDEX ") and line.endswith(";")]
        assert len(statements) == statement_count
        assert {statement.split()[2] for statement in statements} == set(missing_indexes)

        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                for statement in statements:
                    conn.exec_driver_sql(statement)
        finally:
            engine.dispose()

        with LandscapeDB.from_url(url) as opened:
            assert database_module.probe_schema_shape(opened.engine) is database_module.LandscapeSchemaShape.MATCHES

    def test_from_url_refuses_missing_tokens_run_id_index_for_existing_current_db(self, tmp_path: Path) -> None:
        """An existing incomplete store is refused before writable setup."""
        db_path = tmp_path / "missing_tokens_run_id_index.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP INDEX ix_tokens_run_id")
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
        engine.dispose()

        before = db_path.read_bytes()
        with pytest.raises(SchemaCompatibilityError) as raised:
            LandscapeDB.from_url(f"sqlite:///{db_path}")
        assert "CREATE INDEX ix_tokens_run_id ON tokens (run_id);" in str(raised.value)
        assert "0.8.21 upgrade notes in CHANGELOG.md" in str(raised.value)
        # Admission inspects an existing file through a read-only SQLite URI.
        assert str(raised.value).endswith(f"\n\nDatabase: sqlite:///file:{quote(str(db_path), safe='/:')}?mode=ro&uri=true")
        assert "configure an explicitly new Landscape database" not in str(raised.value)
        assert db_path.read_bytes() == before
        assert not Path(f"{db_path}-wal").exists()
        assert not Path(f"{db_path}-shm").exists()

        engine = create_engine(f"sqlite:///{db_path}")
        indexes = {idx["name"] for idx in inspect(engine).get_indexes("tokens")}
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert "ix_tokens_run_id" not in indexes
        assert epoch == SQLITE_SCHEMA_EPOCH

    def test_from_url_create_tables_false_refuses_missing_tokens_run_id_index_without_mutation(self, tmp_path: Path) -> None:
        """Disabling table creation does not admit an incomplete store."""
        db_path = tmp_path / "readonly_missing_tokens_run_id_index.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP INDEX ix_tokens_run_id")
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError) as raised:
            LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False)
        assert "CREATE INDEX ix_tokens_run_id ON tokens (run_id);" in str(raised.value)

        engine = create_engine(f"sqlite:///{db_path}")
        indexes = {idx["name"] for idx in inspect(engine).get_indexes("tokens")}
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert "ix_tokens_run_id" not in indexes
        assert epoch == SQLITE_SCHEMA_EPOCH

    @pytest.mark.parametrize(
        "missing_indexes",
        [
            ("ix_token_lineage_frames_group_member_token",),
            ("ix_token_lineage_frames_group_kind",),
            ("ix_token_lineage_frames_group_member_token", "ix_token_lineage_frames_group_kind"),
        ],
        ids=["member-token", "kind", "both"],
    )
    @pytest.mark.parametrize("mode", ["default", "no-create", "read-only"])
    def test_from_url_refuses_missing_lineage_frame_indexes_until_created_by_operator(
        self, tmp_path: Path, missing_indexes: tuple[str, ...], mode: str
    ) -> None:
        db_path = tmp_path / "landscape.db"
        url = f"sqlite:///{db_path}"
        old_index = "ix_token_lineage_frames_group"
        index_ddl = {
            "ix_token_lineage_frames_group_member_token": (
                "CREATE INDEX ix_token_lineage_frames_group_member_token ON token_lineage_frames (run_id, group_id, member_key, token_id)"
            ),
            "ix_token_lineage_frames_group_kind": (
                "CREATE INDEX ix_token_lineage_frames_group_kind ON token_lineage_frames (run_id, group_id, kind)"
            ),
        }
        engine = create_engine(url)
        try:
            metadata.create_all(engine)
            assert old_index not in {index["name"] for index in inspect(engine).get_indexes("token_lineage_frames")}
            _stamp_current_landscape_identity(engine)
            with engine.begin() as conn:
                conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
                conn.exec_driver_sql(f"CREATE INDEX {old_index} ON token_lineage_frames (run_id, group_id, member_key)")
                for name in missing_indexes:
                    conn.exec_driver_sql(f"DROP INDEX {name}")
            assert database_module.probe_schema_shape(engine) is database_module.LandscapeSchemaShape.INCOMPLETE

            original = db_path.read_bytes()
            with pytest.raises(SchemaCompatibilityError) as exc_info:
                if mode == "default":
                    LandscapeDB.from_url(url)
                else:
                    LandscapeDB.from_url(url, create_tables=False, read_only=mode == "read-only")
            lines = str(exc_info.value).splitlines()
            assert [line for line in lines if line.startswith("CREATE INDEX ")] == [
                f"{index_ddl[name]};" for name in sorted(missing_indexes)
            ]
            assert "See the 0.8.21 upgrade notes in CHANGELOG.md." in lines
            assert "configure an explicitly new Landscape database" not in str(exc_info.value)
            assert db_path.read_bytes() == original
            assert not db_path.with_suffix(".db-wal").exists()
            assert not db_path.with_suffix(".db-shm").exists()

            indexes = {item["name"] for item in inspect(engine).get_indexes("token_lineage_frames")}
            assert indexes.isdisjoint(missing_indexes)
            assert old_index in indexes
            with engine.begin() as conn:
                assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == SQLITE_SCHEMA_EPOCH
                for name in missing_indexes:
                    conn.exec_driver_sql(index_ddl[name])
        finally:
            engine.dispose()

        with LandscapeDB.from_url(url) as opened:
            assert database_module.probe_schema_shape(opened.engine) is database_module.LandscapeSchemaShape.MATCHES
        with LandscapeDB.from_url(url, create_tables=False, read_only=True) as opened:
            assert database_module.probe_schema_shape(opened.engine) is database_module.LandscapeSchemaShape.MATCHES
            indexes = {index["name"] for index in inspect(opened.engine).get_indexes("token_lineage_frames")}
            assert indexes == index_ddl.keys() | {old_index}
            with opened.read_only_connection() as conn:
                assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == SQLITE_SCHEMA_EPOCH

    @pytest.mark.parametrize(
        "other_drift",
        [
            pytest.param("ALTER TABLE tokens ADD COLUMN unexpected TEXT", id="column"),
            pytest.param("DROP TABLE auth_events", id="additive-table"),
            pytest.param("DROP TRIGGER trg_run_prompt_inputs_no_update", id="required-trigger"),
            pytest.param("UPDATE elspeth_schema_identity SET schema_epoch = 1", id="identity"),
            pytest.param("PRAGMA user_version = 1", id="epoch"),
            pytest.param("CREATE INDEX ix_tokens_run_id ON rows (row_id)", id="wrong-index-owner"),
            pytest.param("CREATE INDEX IX_TOKENS_RUN_ID ON rows (row_id)", id="nocase-index-owner"),
        ],
    )
    def test_missing_additive_index_with_other_drift_keeps_original_refusal(self, tmp_path: Path, other_drift: str) -> None:
        db_path = tmp_path / "other_drift.db"
        url = f"sqlite:///{db_path}"
        with LandscapeDB.from_url(url) as opened, opened.engine.begin() as conn:
            conn.exec_driver_sql("DROP INDEX ix_tokens_run_id")
            conn.exec_driver_sql(other_drift)

        before = db_path.read_bytes()
        with pytest.raises(SchemaCompatibilityError) as raised:
            LandscapeDB.from_url(url, create_tables=False, read_only=True)

        assert str(raised.value).endswith(
            "\n\nPre-1.0 schemas are not migrated in place. Preserve this store unchanged\n"
            "and configure an explicitly new Landscape database.\n\n"
            f"Database: sqlite:///file:{quote(str(db_path), safe='/:')}?mode=ro&uri=true"
        )
        assert "CREATE INDEX" not in str(raised.value)
        assert db_path.read_bytes() == before

    def test_from_url_preserves_missing_auth_events_table_for_existing_db(self, tmp_path: Path) -> None:
        """A partial existing store is refused before bootstrap or journal changes."""
        db_path = tmp_path / "missing_auth_events_table.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE auth_events")
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
        engine.dispose()

        original = db_path.read_bytes()
        with pytest.raises(SchemaCompatibilityError, match="Preserve this store unchanged"):
            LandscapeDB.from_url(f"sqlite:///{db_path}")
        assert db_path.read_bytes() == original

        engine = create_engine(f"sqlite:///{db_path}")
        tables = set(inspect(engine).get_table_names())
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert "auth_events" not in tables
        assert epoch == SQLITE_SCHEMA_EPOCH

    def test_from_url_create_tables_false_rejects_missing_auth_events_without_mutation(self, tmp_path: Path) -> None:
        """Read-only opens reject the missing auth-events table without repair."""
        db_path = tmp_path / "readonly_missing_auth_events_table.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE auth_events")
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError):
            LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False)

        engine = create_engine(f"sqlite:///{db_path}")
        tables = set(inspect(engine).get_table_names())
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert "auth_events" not in tables
        assert epoch == SQLITE_SCHEMA_EPOCH

    def test_from_url_preserves_missing_run_attributions_table_for_existing_db(self, tmp_path: Path) -> None:
        """A partial existing store is refused before bootstrap or journal changes."""
        db_path = tmp_path / "missing_run_attributions_table.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE run_attributions")
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
        engine.dispose()

        original = db_path.read_bytes()
        with pytest.raises(SchemaCompatibilityError, match="Preserve this store unchanged"):
            LandscapeDB.from_url(f"sqlite:///{db_path}")
        assert db_path.read_bytes() == original

        engine = create_engine(f"sqlite:///{db_path}")
        tables = set(inspect(engine).get_table_names())
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert "run_attributions" not in tables
        assert epoch == SQLITE_SCHEMA_EPOCH

    def test_from_url_create_tables_false_rejects_missing_run_attributions_without_mutation(self, tmp_path: Path) -> None:
        """Read-only opens reject the missing run-attributions table without repair."""
        db_path = tmp_path / "readonly_missing_run_attributions_table.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE run_attributions")
            conn.exec_driver_sql(f"PRAGMA user_version = {SQLITE_SCHEMA_EPOCH}")
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError):
            LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False)

        engine = create_engine(f"sqlite:///{db_path}")
        tables = set(inspect(engine).get_table_names())
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert "run_attributions" not in tables
        assert epoch == SQLITE_SCHEMA_EPOCH

    def test_from_url_stamps_schema_epoch_for_compatible_sqlite_db(self, tmp_path: Path) -> None:
        """Compatible unstamped SQLite databases receive the current epoch."""
        db_path = tmp_path / "epoch_stamp.db"

        db = LandscapeDB.from_url(f"sqlite:///{db_path}")
        db.close()

        engine = create_engine(f"sqlite:///{db_path}")
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert epoch == SQLITE_SCHEMA_EPOCH

    def test_from_url_create_tables_false_does_not_stamp_schema_epoch(self, tmp_path: Path) -> None:
        """Disabling creation must refuse, rather than stamp, an old target."""
        db_path = tmp_path / "readonly_epoch.db"
        engine = create_engine(f"sqlite:///{db_path}")
        metadata.create_all(engine)
        _stamp_current_landscape_identity(engine)
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError, match="Preserve this store unchanged"):
            LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False)

        engine = create_engine(f"sqlite:///{db_path}")
        with engine.connect() as conn:
            epoch = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        engine.dispose()

        assert epoch == 0

    def test_from_url_dump_to_jsonl_requires_explicit_path_for_non_sqlite(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Non-SQLite URLs must provide dump_to_jsonl_path explicitly."""
        create_engine_fake = _CreateEngineFake()
        monkeypatch.setattr(database_module, "create_engine", create_engine_fake)

        with pytest.raises(ValueError, match="dump_to_jsonl requires dump_to_jsonl_path for non-SQLite databases"):
            LandscapeDB.from_url("postgresql://user@host/db", dump_to_jsonl=True)

        create_engine_fake.assert_called_once_with(parse_database_url("postgresql://user@host/db"), echo=False, hide_parameters=True)

    def test_from_url_dump_to_jsonl_rejects_in_memory_sqlite_without_path(self) -> None:
        """In-memory SQLite has no file path, so automatic journal derivation must fail."""
        with pytest.raises(ValueError, match="dump_to_jsonl requires a file-backed SQLite database"):
            LandscapeDB.from_url("sqlite:///:memory:", dump_to_jsonl=True)

    def test_from_url_dump_to_jsonl_rejects_blank_path_for_non_sqlite(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Blank explicit non-SQLite paths preserve the old missing-path behavior."""
        create_engine_fake = _CreateEngineFake()
        monkeypatch.setattr(database_module, "create_engine", create_engine_fake)

        with pytest.raises(ValueError, match="dump_to_jsonl requires dump_to_jsonl_path for non-SQLite databases"):
            LandscapeDB.from_url("postgresql://user@host/db", dump_to_jsonl=True, dump_to_jsonl_path="")

        create_engine_fake.assert_called_once_with(parse_database_url("postgresql://user@host/db"), echo=False, hide_parameters=True)

    def test_from_url_dump_to_jsonl_rejects_explicit_path_outside_sqlite_db_dir(self, tmp_path: Path) -> None:
        """Explicit SQLite journal paths must not escape the database directory."""
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        db_path = db_dir / "landscape.db"
        outside_journal = tmp_path / "outside" / "leak.jsonl"

        with pytest.raises(ValueError, match="escapes allowed journal root"):
            LandscapeDB.from_url(
                f"sqlite:///{db_path}",
                dump_to_jsonl=True,
                dump_to_jsonl_path=str(outside_journal),
            )

    def test_from_url_dump_to_jsonl_resolves_relative_path_under_sqlite_db_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Relative explicit journal paths are rooted at the SQLite DB directory, not cwd."""
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        db_path = db_dir / "landscape.db"

        db = LandscapeDB.from_url(
            f"sqlite:///{db_path}",
            dump_to_jsonl=True,
            dump_to_jsonl_path="journals/audit.jsonl",
        )
        try:
            assert db._journal is not None
            assert db._journal._path == db_dir / "journals" / "audit.jsonl"
            assert not (cwd / "journals").exists()
        finally:
            db.close()

    def test_from_url_dump_to_jsonl_blank_path_uses_default_sqlite_journal_path(self, tmp_path: Path) -> None:
        """Blank explicit SQLite paths preserve the old default-path fallback."""
        db_path = tmp_path / "landscape.db"

        db = LandscapeDB.from_url(f"sqlite:///{db_path}", dump_to_jsonl=True, dump_to_jsonl_path="")
        try:
            assert db._journal is not None
            assert db._journal._path == tmp_path / "landscape.journal.jsonl"
        finally:
            db.close()


@pytest.mark.parametrize("allocation", ["missing", "empty"])
def test_no_create_open_preserves_an_uninitialized_sqlite_target(tmp_path: Path, allocation: str) -> None:
    path = tmp_path / "landscape.db"
    if allocation == "empty":
        path.touch()
    before = path.read_bytes() if path.exists() else None

    with pytest.raises(SchemaCompatibilityError, match="does not contain any Landscape tables"):
        LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False)

    assert (path.read_bytes() if path.exists() else None) == before
    assert not Path(f"{path}-wal").exists()
    assert not Path(f"{path}-shm").exists()
