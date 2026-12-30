"""Only a fresh PostgreSQL authority may start a local enrollment."""

from pathlib import Path

import pytest
from sqlalchemy import create_engine, make_url, select
from tests.helpers.postgres_target import postgres_test_target

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import schema_identity_table
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget, BackupSet
from elspeth.core.payload_ledger.durability import PayloadDurabilityError
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer


def test_postgres_checks_local_durability_before_publishing_cold_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "pg", 1)
    root = tmp_path / "payloads"
    with postgres_test_target(driver="psycopg") as url:
        with monkeypatch.context() as environment:
            environment.setenv("PGOPTIONS", "-c synchronous_commit=off")
            engine = create_engine(url)
            try:
                with engine.connect() as conn:
                    assert conn.exec_driver_sql("SHOW synchronous_commit").scalar_one() == "off"
            finally:
                engine.dispose()
            with pytest.raises(PayloadDurabilityError), target.provision(url, root, fresh_only=True):
                pytest.fail("admitted an unqualified target")
            assert not target.record_path.exists()
            assert not root.exists()
        with target.provision(url, root, fresh_only=True) as deployment:
            assert deployment.cold


def test_postgres_cold_enrollment_binds_one_empty_target_but_cannot_attest_restores(tmp_path: Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "pg", 1)
    root = tmp_path / "payloads"
    with postgres_test_target(driver="psycopg") as url:
        with target.provision(url, root) as cold, LandscapeDB.from_url(url) as db:
            with db.read_only_connection() as conn:
                assert conn.scalar(select(schema_identity_table.c.schema_epoch)) == 59
            binding = provision_payload_root(db, root)
            cold.bind(binding)
        with target.launch() as active:
            active.require_binding(binding)
            active.require_landscape(url)
            active.verify_existing(landscape_url=url)
            with pytest.raises(ActivationError):
                active.verify_existing()
            with pytest.raises(ActivationError):
                active.require_landscape(make_url(url).set(database="other").render_as_string(hide_password=False))
            with pytest.raises(ActivationError):
                active.require_landscape(make_url(url).update_query_dict({"host": "other"}).render_as_string(hide_password=False))
        with (
            pytest.raises(ActivationError, match="PostgreSQL restore"),
            target.restore(BackupSet(backup_id="snapshot", landscape="1" * 64, payloads="2" * 64)),
        ):
            pytest.fail("unverified PostgreSQL snapshot")
        target.require_active()
        target.record_path.rename(control / "preserved")
        with pytest.raises(ActivationError), target.provision(url, tmp_path / "empty"):
            pytest.fail("admitted an established Landscape with missing activation")
