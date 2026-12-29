"""PostgreSQL proof for declared secret-access lifecycle guards."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import secret_resolutions_table
from elspeth.core.landscape.secret_use_repository import SecretUseRepository

pytestmark = pytest.mark.testcontainer


def test_postgres_secret_access_lifecycle_and_immutable_guards() -> None:
    with postgres_test_target(driver="psycopg") as url, LandscapeDB.from_url(url) as db:
        repository = SecretUseRepository(db)
        resolution_id = repository.begin(
            SecretAuditActivity("postgres-access", "validate", None),
            SecretDeclaration(env_var_name="MODEL_KEY", source="env"),
        )
        assert repository.get_for_occurrence("postgres-access")[0].outcome == "pending"

        RecorderFactory(db).run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="postgres-run")
        repository.link_occurrence_to_run("postgres-access", "postgres-run")
        repository.settle_success(resolution_id, source="env", fingerprint=None, resolution_latency_ms=1.0)

        with pytest.raises(IntegrityError, match="one settlement and one run link"), db.engine.begin() as connection:
            connection.execute(
                update(secret_resolutions_table)
                .where(secret_resolutions_table.c.resolution_id == resolution_id)
                .values(env_var_name="OTHER_KEY")
            )
        with pytest.raises(IntegrityError, match="immutable"), db.engine.begin() as connection:
            connection.execute(delete(secret_resolutions_table).where(secret_resolutions_table.c.resolution_id == resolution_id))

        row = repository.get_for_run("postgres-run")[0]
        assert row.env_var_name == "MODEL_KEY"
        assert row.outcome == "success"
