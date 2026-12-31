"""Independent roles, separate namespaces and accepted private copies."""

from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import operations_table
from elspeth.core.payload_ledger.admission import load_admission_on
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.payload_grants import _COPY, _DIGEST, _FILES, _SNAPSHOT, decide_import, make_share
from tests.fixtures.run_payload_admission import active_run_payload, promoted, staged
from tests.helpers.payload_writes import _leader, _source, owner_uses


class RetainedUseCases:
    @pytest.mark.parametrize("critical_first", [True, False])
    def test_repeated_digest_keeps_independent_input_roles(self, ledger_db: LandscapeDB, tmp_path: Path, critical_first: bool) -> None:
        stage = staged(ledger_db, tmp_path)
        ref = sha256(b"same").hexdigest()
        for name, critical in (("first", critical_first), ("second", not critical_first)):
            assert stage.store.store_as(b"same", field_name=name, critical=critical) == ref
        store = stage.activate(token=promoted(stage))
        with ledger_db.read_only_connection() as conn:
            admission = load_admission_on(conn, store.binding, store.run_id)
            assert admission.input_roles == (("first", ref, critical_first), ("second", ref, not critical_first))
        assert owner_uses(ledger_db, "RUN", store.run_id) == {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", ref)}

    def test_missing_field_rolls_back_completion(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        _source(store)
        repo = make_factory(ledger_db, payload_store=store).execution
        op = repo.begin_operation("source", "source_load", input_data={"snapshot_for_resume": True}, coordination_token=token)
        child = store.for_operation(op.operation_id).store(b"child")
        before = owner_uses(ledger_db, "RUN", store.run_id)
        with ledger_db.write_connection() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("CREATE FUNCTION omit_field() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
                conn.exec_driver_sql(
                    f"CREATE TRIGGER omit_child BEFORE INSERT ON payload_uses FOR EACH ROW WHEN (NEW.digest='{child}') EXECUTE FUNCTION omit_field()"
                )
            else:
                conn.exec_driver_sql(
                    f"CREATE TRIGGER omit_child BEFORE INSERT ON payload_uses WHEN NEW.digest='{child}' BEGIN SELECT RAISE(IGNORE); END"
                )
        with pytest.raises(AuditIntegrityError, match="sites"):
            repo.complete_operation(
                op.operation_id,
                "completed",
                coordination_token=token,
                duration_ms=1,
                output_data={"source_snapshot_version": 3, "source_snapshot_ref": child},
            )
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(operations_table.c.status, operations_table.c.output_data_ref)).one() == ("open", None)
        assert owner_uses(ledger_db, "RUN", store.run_id) == before

    def test_equal_bytes_keep_run_grant_and_import_independent(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        service, grant = make_share(ledger_db, tmp_path)
        store = active_run_payload(ledger_db, tmp_path / "payloads", "consumer")
        assert store.binding.namespace != grant.namespace
        assert not store.exists(_DIGEST)
        assert store.store(_SNAPSHOT) == _DIGEST
        files = {sha256(blob).hexdigest() for blob in _FILES}
        expected = {(grant.namespace, "GRANT", grant.grant_id, "CONTENT", "", d) for d in files}
        expected.add((grant.namespace, "GRANT", grant.grant_id, "SNAPSHOT", "", _DIGEST))
        assert owner_uses(ledger_db, "GRANT", grant.grant_id) == expected
        with service.hold(grant, expires_at=grant.expires_at) as held:
            assert held.retrieve(_DIGEST) == _SNAPSHOT
            for blob in _FILES:
                assert held.retrieve(sha256(blob).hexdigest()) == blob
            decision = decide_import(service, held, accept=True, destination_id="destination", manifest_hash=_COPY)
            assert decision is not None
        service.close(grant)
        assert service.resolve_import(grant, import_id=held.import_id, destination_id="destination", manifest_hash=_COPY) == decision
        assert owner_uses(ledger_db, "IMPORT", held.import_id) == {
            (grant.namespace, "IMPORT", held.import_id, "CONTENT", "", d) for d in files | {_DIGEST}
        }
        assert owner_uses(ledger_db, "GRANT", grant.grant_id) == expected
        assert owner_uses(ledger_db, "RUN", store.run_id) == {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", _DIGEST)}


class TestSQLiteRetainedUses(RetainedUseCases):
    """Real issue and private copy on SQLite."""
