"""PostgreSQL proof for declared secret-access lifecycle guards."""

from __future__ import annotations

import time

import pytest
import yaml
from sqlalchemy import create_engine, delete, insert, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from tests.helpers.postgres_target import postgres_test_target
from typer.testing import CliRunner

from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import secret_resolutions_table
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.command_accesses import CommandSecretAccesses

pytestmark = pytest.mark.testcontainer


def test_postgres_validate_records_the_declared_landscape_access(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.cli import app

    with postgres_test_target(driver="psycopg") as url:
        source = tmp_path / "input.csv"
        source.write_text("id\n1\n", encoding="utf-8")
        settings = tmp_path / "settings.yaml"
        settings.write_text(
            yaml.safe_dump(
                {
                    "landscape": {"backend": "postgresql", "url": "${LANDSCAPE_ADDRESS}"},
                    "sources": {
                        "input": {
                            "plugin": "csv",
                            "on_success": "output",
                            "options": {
                                "path": str(source),
                                "on_validation_failure": "discard",
                                "schema": {"mode": "observed"},
                            },
                        }
                    },
                    "sinks": {
                        "output": {
                            "plugin": "json",
                            "on_write_failure": "discard",
                            "options": {"path": str(tmp_path / "output.jsonl"), "schema": {"mode": "observed"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("LANDSCAPE_ADDRESS", url)

        without_store = CliRunner().invoke(app, ["validate", "--settings", str(settings)])
        assert without_store.exit_code == 0, without_store.output
        engine = create_engine(url)
        assert inspect(engine).get_table_names() == []
        engine.dispose()

        with LandscapeDB.from_url(url):
            pass
        result = CliRunner().invoke(app, ["validate", "--settings", str(settings)])

        assert result.exit_code == 0, result.output
        with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as connection:
            rows = connection.execute(
                select(
                    secret_resolutions_table.c.occurrence_kind,
                    secret_resolutions_table.c.run_id,
                    secret_resolutions_table.c.env_var_name,
                    secret_resolutions_table.c.outcome,
                )
            ).all()
        assert rows == [("validate", None, "LANDSCAPE_ADDRESS", "success")]

        blocker = create_engine(url)
        with blocker.begin() as connection:
            connection.execute(text("LOCK TABLE secret_resolutions IN ACCESS EXCLUSIVE MODE"))
            started = time.monotonic()
            held = CliRunner().invoke(app, ["validate", "--settings", str(settings)])
            waited = time.monotonic() - started
        blocker.dispose()
        assert held.exit_code == 0, held.output
        assert waited < 30
        assert "secret_name=LANDSCAPE_ADDRESS" in held.output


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

        accesses.store_accesses(db)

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
        assert repository.link_occurrence_to_existing_run("postgres-access", "postgres-run")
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
