"""Shared SQLite and PostgreSQL cases for the Landscape payload ledger."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint, Delete, Insert, Table, Update, inspect, select
from sqlalchemy.exc import DataError, IntegrityError

from elspeth.core.landscape.database import LandscapeDB, LandscapeSchemaShape, SchemaCompatibilityError, probe_schema_shape
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, PayloadProvisioningState, metadata, schema_identity_table
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_imports_table as imports
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import payload_refusals_table as refusals
from elspeth.core.landscape.schema import payload_store_identity_table as stores
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.schema_shape import collect_metadata_shape_issues
from tests.fixtures.run_payload_admission import active_run_payload
from tests.fixtures.schema_mutations import copy_metadata_for_mutation

_SHA256 = "0123456789abcdef" * 4
_NOW = datetime(2026, 12, 16, tzinfo=UTC)
_STORE = stores.insert().values(singleton_id=1, store_id="store")
_NAMESPACE = namespaces.insert().values(
    namespace="ns", root_id="root", store_id="store", state=PayloadProvisioningState.PENDING, schema_epoch=SQLITE_SCHEMA_EPOCH
)
_GRANT = grants.insert().values(
    grant_id="grant", namespace="ns", scope="import", grant_hash=_SHA256, opened_at=_NOW, expires_at=_NOW + timedelta(hours=1)
)
_IMPORT = imports.insert().values(
    import_id="copy", grant_id="grant", destination_id="dest", manifest_hash="e" * 64, decided_at=_NOW, accepted=True
)
_USE = uses.insert().values(namespace="ns", owner_kind="GRANT", owner_id="grant", purpose="SNAPSHOT", site="", digest=_SHA256)


def _register(db: LandscapeDB) -> None:
    with db.write_connection() as conn:
        conn.execute(_STORE)
        conn.execute(_NAMESPACE)
        conn.execute(namespaces.update().values(state=PayloadProvisioningState.READY))


def _reject(db: LandscapeDB, statement: Insert | Update | Delete, reason: str, *, width: bool = False) -> None:
    """Require the intended refusal and unchanged rows after rollback."""
    table = statement.table
    assert isinstance(table, Table)
    rows = select(table).order_by(*table.primary_key.columns)
    with db.connection() as conn:
        before = conn.execute(rows).all()
    if width and db.engine.dialect.name == "postgresql":
        # VARCHAR assignment precedes CHECK evaluation.
        from psycopg.errors import StringDataRightTruncation

        with pytest.raises(DataError) as failure, db.write_connection() as conn:
            conn.execute(statement)
        assert type(failure.value) is DataError
        assert type(failure.value.orig) is StringDataRightTruncation
    else:
        with pytest.raises(IntegrityError) as error, db.write_connection() as conn:
            conn.execute(statement)
        assert type(error.value) is IntegrityError
        if db.engine.dialect.name == "sqlite":
            expected = f"CHECK constraint failed: {reason}" if reason.startswith("ck_") else reason
            assert str(error.value.orig) == expected
        elif reason.endswith("transition refused"):
            assert str(error.value.orig).splitlines()[0] == reason
        else:
            from psycopg import IntegrityError as PostgresIntegrityError

            assert isinstance(error.value.orig, PostgresIntegrityError)
            assert error.value.orig.diag.constraint_name == reason
    with db.connection() as conn:
        assert conn.execute(rows).all() == before


def _duplicate(db: LandscapeDB, statement: Insert, constraint: str) -> None:
    reason = f"{statement.table.name} already registered" if db.engine.dialect.name == "sqlite" else constraint
    _reject(db, statement, reason)


def _insert_at_limit(db: LandscapeDB, statement: Insert, **fields: str) -> None:
    valid = statement.values(fields)
    for field, value in fields.items():
        _reject(db, valid.values({field: value + "x"}), f"ck_payload_{field}_storage", width=True)
    with db.write_connection() as conn:
        conn.execute(valid)
    with db.connection() as conn:
        row = conn.execute(select(statement.table)).mappings().one()
        for field, value in fields.items():
            assert row[field] == value


def _wrong_owner(db: LandscapeDB, statement: Insert) -> None:
    reason = "payload_uses already registered" if db.engine.dialect.name == "sqlite" else "payload_uses transition refused"
    _reject(db, statement, reason)


def _assert_refused(db: LandscapeDB, expected: LandscapeSchemaShape = LandscapeSchemaShape.DIVERGENT) -> None:
    assert probe_schema_shape(db.engine) is expected
    with pytest.raises(SchemaCompatibilityError) as error:
        LandscapeDB.from_url(db.connection_string)
    assert type(error.value) is SchemaCompatibilityError
    assert "CREATE INDEX" not in str(error.value)
    assert probe_schema_shape(db.engine) is expected


class PayloadLedgerSchemaCases:
    """Each case receives a fresh, independently reopenable Landscape."""

    def test_payload_schema(self, ledger_db: LandscapeDB) -> None:
        inspector = inspect(ledger_db.engine)
        assert {name for name in inspector.get_table_names() if name.startswith("payload_")} == {
            "payload_namespaces",
            "payload_store_identity",
            "payload_uses",
            "payload_refusals",
            "payload_grants",
            "payload_imports",
        }
        assert inspector.get_pk_constraint("payload_uses")["constrained_columns"] == [
            "namespace",
            "owner_kind",
            "owner_id",
            "purpose",
            "site",
            "digest",
        ]
        for table, name, columns, unique in (
            ("payload_uses", "ix_payload_use_digest", ["namespace", "digest"], False),
            ("payload_uses", "uq_payload_use_site", ["namespace", "owner_kind", "owner_id", "site"], True),
            ("payload_refusals", "ix_payload_refusal_row", ["run_id", "row_id", "digest"], False),
            ("payload_grants", "ix_payload_grant_expiry", ["namespace", "expires_at", "grant_id"], False),
        ):
            (index,) = (item for item in inspector.get_indexes(table) if item["name"] == name)
            assert index["column_names"] == columns and bool(index["unique"]) is unique

    def test_run_evidence(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        db = ledger_db
        store = active_run_payload(db, tmp_path / "payload", "writer")
        use = _USE.values(namespace=store.binding.namespace, owner_kind="RUN", owner_id=store.run_id, purpose="CONTENT")
        refusal = refusals.insert().values(
            namespace=store.binding.namespace,
            run_id=store.run_id,
            decision_key="b" * 64,
            row_id="row",
            digest=_SHA256,
            worker_id=store.authority.worker_id,
            evidence_json='{"step":null}',
        )
        _wrong_owner(db, use.values(owner_id="absent"))
        _wrong_owner(db, use.values(namespace="other"))
        _wrong_owner(db, use.values(purpose="SUPPLIED"))
        _reject(db, use.values(purpose="SNAPSHOT"), "ck_payload_use_owner")
        _reject(db, use.values(site="a" * 127), "ck_payload_site")
        _reject(db, use.values(site="g" * 128), "ck_payload_site")
        _reject(db, use.values(digest="g" * 64), "ck_payload_uses_digest_hex")
        _reject(db, refusal.values(digest="a" * 63), "ck_payload_refusals_digest_hex")
        _reject(db, refusal.values(decision_key="g" * 64), "ck_payload_refusals_decision_key_hex")
        _reject(
            db,
            refusal.values(namespace="other"),
            "FOREIGN KEY constraint failed" if db.engine.dialect.name == "sqlite" else "fk_payload_refusal_run",
        )
        located = use.values(site="a" * 128)
        with db.write_connection() as conn:
            conn.execute(use)
            conn.execute(use.values(digest="b" * 64))
            conn.execute(located)
            conn.execute(use.values(site="b" * 128))
            conn.execute(refusal)
            conn.execute(refusal.values(decision_key="c" * 64, digest=None))
        _duplicate(db, use, "payload_uses_pkey")
        _duplicate(db, located.values(digest="d" * 64), "uq_payload_use_site")
        _duplicate(db, refusal.values(row_id="different"), "payload_refusals_pkey")
        for mutation in (
            uses.update().values(digest="d" * 64),
            uses.delete(),
            refusals.update().values(worker_id="other"),
            refusals.delete(),
        ):
            assert isinstance(mutation.table, Table)
            _reject(db, mutation, f"{mutation.table.name} transition refused")
        if db.engine.dialect.name == "sqlite":
            _reject(db, located.values(digest="d" * 64).prefix_with("OR REPLACE"), "payload_uses already registered")

    def test_grant_closure_and_import_decisions(self, ledger_db: LandscapeDB) -> None:
        db = ledger_db
        _register(db)
        _reject(db, _GRANT.values(scope="other"), "ck_payload_grant_scope")
        _reject(db, _GRANT.values(expires_at=_NOW), "ck_payload_grant_window")
        _reject(db, _GRANT.values(grant_hash="0"), "ck_payload_grants_grant_hash_hex")
        _wrong_owner(db, _USE)
        with db.write_connection() as conn:
            conn.execute(_GRANT)
            conn.execute(_USE)
            conn.execute(_USE.values(purpose="CONTENT"))
        _wrong_owner(db, _USE.values(digest="b" * 64))
        _reject(db, _USE.values(site="a" * 128), "ck_payload_use_owner")
        accepted = _USE.values(owner_kind="IMPORT", owner_id="copy", purpose="CONTENT")
        _wrong_owner(db, accepted)
        _reject(db, _IMPORT.values(manifest_hash="0"), "ck_payload_imports_manifest_hash_hex")
        with db.write_connection() as conn:
            conn.execute(_IMPORT)
            conn.execute(accepted)
            conn.execute(_IMPORT.values(import_id="released", destination_id="elsewhere", accepted=False))
        _wrong_owner(db, accepted.values(owner_id="released"))
        _duplicate(db, _IMPORT.values(import_id="another"), "uq_payload_import_destination")
        _duplicate(db, _IMPORT.values(destination_id="new"), "payload_imports_pkey")
        close = grants.update().values(closed_at=_NOW + timedelta(minutes=1))
        _reject(db, close.values(scope="inspect"), "payload_grants transition refused")
        with db.write_connection() as conn:
            conn.execute(close)
        _wrong_owner(db, _USE.values(purpose="CONTENT", digest="b" * 64))
        for mutation in (close, grants.delete(), imports.update().values(accepted=False), imports.delete()):
            assert isinstance(mutation.table, Table)
            _reject(db, mutation, f"{mutation.table.name} transition refused")
        if db.engine.dialect.name == "sqlite":
            _reject(db, _IMPORT.values(import_id="retry").prefix_with("OR REPLACE"), "payload_imports already registered")

    def test_committed_sidecar_offsets_are_retained_per_destination(self, ledger_db: LandscapeDB) -> None:
        from elspeth.core.landscape.schema import sidecar_journal_receipts_table as receipts

        receipt = receipts.insert().values(
            journal_owner="a" * 64, sequence=1, batch_id="b" * 32, start_offset=0, end_offset=48, payload_sha256="e" * 64
        )
        _reject(ledger_db, receipt.values(end_offset=0), "ck_sidecar_receipt_offsets")
        _reject(ledger_db, receipt.values(start_offset=-1), "ck_sidecar_receipt_offsets")
        _reject(ledger_db, receipt.values(sequence=0), "ck_sidecar_receipt_sequence")
        with ledger_db.write_connection() as conn:
            conn.execute(receipt)
            conn.execute(receipt.values(journal_owner="c" * 64))
        _reject(ledger_db, receipts.update().values(end_offset=80), "sidecar_journal_receipts transition refused")
        _reject(ledger_db, receipts.delete(), "sidecar_journal_receipts transition refused")
        if ledger_db.engine.dialect.name == "sqlite":
            _reject(ledger_db, receipt.values(sequence=2).prefix_with("OR REPLACE"), "sidecar_journal_receipts already registered")
        else:
            _reject(ledger_db, receipt.values(sequence=2), "uq_sidecar_receipt_batch")

    @pytest.mark.parametrize("offset", [-1, 1], ids=["older", "newer"])
    def test_supported_schema_wall_on_both_dialects(self, ledger_db: LandscapeDB, offset: int) -> None:
        db = ledger_db
        assert probe_schema_shape(db.engine) is LandscapeSchemaShape.MATCHES, collect_metadata_shape_issues(
            inspect(db.engine), metadata, dialect=db.engine.dialect, present_tables=set(metadata.tables)
        )
        with LandscapeDB.from_url(db.connection_string, create_tables=False) as reopened, reopened.connection() as conn:
            assert conn.scalar(select(schema_identity_table.c.schema_epoch)) == SQLITE_SCHEMA_EPOCH
        epoch = SQLITE_SCHEMA_EPOCH + offset
        with db.write_connection() as conn:
            conn.execute(schema_identity_table.update().values(schema_epoch=epoch))
            if conn.dialect.name == "sqlite":
                conn.exec_driver_sql(f"PRAGMA user_version = {epoch}")
        _assert_refused(db)
        with db.connection() as conn:
            assert conn.execute(select(schema_identity_table.c.schema_epoch)).scalar_one() == epoch
            if conn.dialect.name == "sqlite":
                assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == epoch

    def test_missing_payload_table(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            refusals.drop(conn)
        _assert_refused(ledger_db)
        assert refusals.name not in inspect(ledger_db.engine).get_table_names()

    def test_additional_table(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql("CREATE TABLE extra_ledger_table (id INTEGER PRIMARY KEY)")
        _assert_refused(ledger_db, LandscapeSchemaShape.FOREIGN)
        assert "extra_ledger_table" in inspect(ledger_db.engine).get_table_names()

    @pytest.mark.parametrize("name", ["ix_payload_use_digest", "uq_payload_use_site", "ix_payload_refusal_row"])
    def test_missing_index(self, ledger_db: LandscapeDB, name: str) -> None:
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(f"DROP INDEX {name}")
        _assert_refused(ledger_db)

    @pytest.mark.parametrize("table", ["payload_uses", "payload_refusals", "payload_grants", "payload_imports"])
    @pytest.mark.parametrize("action", ["update", "delete"])
    def test_missing_guard(self, ledger_db: LandscapeDB, table: str, action: str) -> None:
        with ledger_db.write_connection() as conn:
            suffix = f" ON {table}" if conn.dialect.name == "postgresql" else ""
            conn.exec_driver_sql(f"DROP TRIGGER trg_{table}_{action}{suffix}")
        _assert_refused(ledger_db)

    def test_wrong_site_predicate(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql("DROP INDEX uq_payload_use_site")
            conn.exec_driver_sql(
                "CREATE UNIQUE INDEX uq_payload_use_site ON payload_uses (namespace, owner_kind, owner_id, site) WHERE site = ''"
            )
        _assert_refused(ledger_db)

    def test_changed_required_check(self, ledger_db: LandscapeDB) -> None:
        name = "ck_payload_use_owner"
        with ledger_db.write_connection() as conn:
            if conn.dialect.name == "sqlite":
                changed = copy_metadata_for_mutation(metadata).tables[uses.name]
                changed.constraints.remove(next(c for c in changed.constraints if c.name == name))
                changed.append_constraint(CheckConstraint("length(owner_kind) > 0", name=name))
                uses.drop(conn)
                changed.create(conn)
            else:
                conn.exec_driver_sql(f"ALTER TABLE payload_uses DROP CONSTRAINT {name}")
                conn.exec_driver_sql(f"ALTER TABLE payload_uses ADD CONSTRAINT {name} CHECK (length(owner_kind) > 0)")
        _assert_refused(ledger_db)

    def test_store_and_namespace_insert_checks(self, ledger_db: LandscapeDB) -> None:
        for key in (-1, 0, 2):
            _reject(ledger_db, _STORE.values(singleton_id=key), "ck_payload_store_singleton")
        _reject(ledger_db, _STORE.values(store_id=""), "ck_payload_store_id")
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
        for invalid, check in (
            (_NAMESPACE.values(namespace=""), "ck_payload_namespace_identity"),
            (_NAMESPACE.values(root_id=""), "ck_payload_namespace_identity"),
            (_NAMESPACE.values(state="OTHER"), "ck_payload_namespace_state"),
            (_NAMESPACE.values(schema_epoch=SQLITE_SCHEMA_EPOCH - 1), "ck_payload_namespace_epoch"),
            (_NAMESPACE.values(schema_epoch=SQLITE_SCHEMA_EPOCH + 1), "ck_payload_namespace_epoch"),
        ):
            _reject(ledger_db, invalid, check)
        with ledger_db.write_connection() as conn:
            conn.execute(_NAMESPACE)
            conn.execute(_NAMESPACE.values(namespace="other", root_id="root2", state="READY"))
        with ledger_db.connection() as conn:
            assert conn.scalars(select(namespaces.c.state).order_by(namespaces.c.namespace)).all() == ["PENDING", "READY"]

    def test_store_retention_before_registration(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
        _reject(ledger_db, stores.update().values(store_id="other"), "payload_store_identity transition refused")
        _reject(ledger_db, stores.delete(), "payload_store_identity transition refused")

    def test_identity_and_root_binding(self, ledger_db: LandscapeDB) -> None:
        unique = inspect(ledger_db.engine).get_unique_constraints(namespaces.name)
        assert [item["column_names"] for item in unique].count(["root_id"]) == 1
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
            conn.execute(_NAMESPACE)
        ready = namespaces.update().values(state="READY")
        for statement in (
            namespaces.update().values(state="PENDING"),
            ready.values(namespace="other"),
            ready.values(store_id="other"),
            ready.values(root_id="other"),
            ready.values(schema_epoch=SQLITE_SCHEMA_EPOCH + 1),
        ):
            _reject(ledger_db, statement, "payload_namespaces transition refused")
        with ledger_db.write_connection() as conn:
            conn.execute(ready)
        for mutation in (ready, namespaces.update().values(state="PENDING"), namespaces.delete()):
            _reject(ledger_db, mutation, "payload_namespaces transition refused")
        _duplicate(ledger_db, _NAMESPACE.values(namespace="other"), "payload_namespaces_root_id_key")
        _duplicate(ledger_db, _NAMESPACE.values(root_id="other"), "payload_namespaces_pkey")
        with ledger_db.connection() as conn:
            assert conn.execute(select(namespaces)).one() == ("ns", "store", "root", "READY", SQLITE_SCHEMA_EPOCH)

    def test_identifier_widths(self, ledger_db: LandscapeDB) -> None:
        key = "é" * 64
        _insert_at_limit(ledger_db, _STORE, store_id=key)
        _insert_at_limit(ledger_db, _NAMESPACE, namespace=key, store_id=key, root_id=key)
        _insert_at_limit(ledger_db, _GRANT, namespace=key, grant_id=key)
        _insert_at_limit(ledger_db, _IMPORT.values(grant_id=key), import_id=key, destination_id="é" * 128)
