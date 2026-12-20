"""Only a fresh PostgreSQL authority may start a local enrollment."""

from pathlib import Path

import pytest
from sqlalchemy import make_url
from tests.helpers.postgres_target import postgres_test_target

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget, BackupSet
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer


def test_postgres_cold_enrollment_binds_one_empty_target_but_cannot_attest_restores(tmp_path: Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    target = ActivationTarget(control / "record", "pg", 1)
    root = tmp_path / "payloads"
    with postgres_test_target(driver="psycopg") as url:
        with target.provision(url, root) as cold, LandscapeDB.from_url(url) as db:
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
