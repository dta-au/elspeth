"""PostgreSQL proof for declared secret-access lifecycle guards."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import secret_resolutions_table
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.command_accesses import CommandSecretAccesses

pytestmark = pytest.mark.testcontainer


def test_postgres_command_accesses_commit_finished_outcomes_together() -> None:
    with postgres_test_target(driver="psycopg") as url, LandscapeDB.from_url(url) as db:
        accesses = CommandSecretAccesses("validate")
        success = accesses.begin(SecretDeclaration(env_var_name="FIRST", source="env"))
        success.success(source="env")
        failure = accesses.begin(
            SecretDeclaration(
                env_var_name="SECOND",
                source="keyvault",
                vault_url="https://example.vault.azure.net",
                secret_name="second",
            )
        )
        failure.failure("not_found", source="keyvault")

        accesses.write(db)

        rows = SecretUseRepository(db).get_for_occurrence(accesses.activity.occurrence_id)
        assert [(row.env_var_name, row.outcome, row.failure_class) for row in rows] == [
            ("FIRST", "success", None),
            ("SECOND", "failure", "not_found"),
        ]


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


def test_postgres_secret_access_insert_guard_refuses_replacement_and_terminal_insert() -> None:
    with postgres_test_target(driver="psycopg") as url, LandscapeDB.from_url(url) as db:
        repository = SecretUseRepository(db)
        resolution_id = repository.begin(
            SecretAuditActivity("postgres-insert", "validate", None),
            SecretDeclaration(env_var_name="MODEL_KEY", source="env"),
        )
        repository.settle_success(resolution_id, source="env", fingerprint=None, resolution_latency_ms=1.0)
        with db.read_only_connection() as connection:
            stored = dict(
                connection.execute(select(secret_resolutions_table).where(secret_resolutions_table.c.resolution_id == resolution_id))
                .mappings()
                .one()
            )

        with pytest.raises(IntegrityError, match="begins as one new pending record"), db.engine.begin() as connection:
            connection.execute(
                insert(secret_resolutions_table).values(
                    {
                        **stored,
                        "outcome": "pending",
                        "settled_at": None,
                        "failure_class": None,
                        "fingerprint": None,
                        "resolution_latency_ms": None,
                    }
                )
            )
        with pytest.raises(IntegrityError, match="begins as one new pending record"), db.engine.begin() as connection:
            connection.execute(
                insert(secret_resolutions_table).values(
                    {**stored, "resolution_id": "terminal-at-insert", "occurrence_id": "postgres-terminal"}
                )
            )
