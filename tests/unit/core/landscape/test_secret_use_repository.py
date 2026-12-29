"""Secret-resolution lifecycle recording."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, update
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.schema import secret_resolutions_table
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from tests.fixtures.landscape import make_landscape_db


def _activity(*, run_id: str | None = None) -> SecretAuditActivity:
    return SecretAuditActivity(occurrence_id="occ-1", occurrence_kind="validate", run_id=run_id)


def _declaration(*, source: str | None = "keyvault") -> SecretDeclaration:
    return SecretDeclaration(
        env_var_name="MODEL_KEY",
        source=source,
        vault_url="https://example.vault.azure.net" if source == "keyvault" else None,
        secret_name="model-key" if source == "keyvault" else None,
    )


def test_begin_is_visible_before_settlement_and_crash_stays_pending() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)

    resolution_id = repo.begin(_activity(), _declaration())

    rows = repo.get_for_occurrence("occ-1")
    assert [row.resolution_id for row in rows] == [resolution_id]
    assert rows[0].outcome == "pending"
    assert rows[0].settled_at is None


def test_begin_many_commits_every_pending_access_before_any_settlement() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    declarations = (
        _declaration(),
        SecretDeclaration(env_var_name="SECOND_MODEL_KEY", source="env"),
    )

    resolution_ids = repo.begin_many(_activity(), declarations)

    assert len(resolution_ids) == 2
    assert len(set(resolution_ids)) == 2
    rows = repo.get_for_occurrence("occ-1")
    assert [(row.env_var_name, row.outcome, row.settled_at) for row in rows] == [
        ("MODEL_KEY", "pending", None),
        ("SECOND_MODEL_KEY", "pending", None),
    ]
    assert rows[0].failure_class is None
    assert rows[0].fingerprint is None


def test_success_settles_exactly_once() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    resolution_id = repo.begin(_activity(), _declaration())

    repo.settle_success(resolution_id, source="keyvault", fingerprint="a" * 64, resolution_latency_ms=4.5)

    row = repo.get_for_occurrence("occ-1")[0]
    assert row.outcome == "success"
    assert row.settled_at is not None
    assert row.failure_class is None
    assert row.fingerprint == "a" * 64
    with pytest.raises(AuditIntegrityError, match="pending secret resolution"):
        repo.settle_failure(resolution_id, source="keyvault", failure_class="transport_error", resolution_latency_ms=5.0)


def test_failure_has_closed_class_and_no_value_derived_fact() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    resolution_id = repo.begin(_activity(), _declaration(source=None))

    repo.settle_failure(resolution_id, source=None, failure_class="not_found", resolution_latency_ms=0.25)

    row = repo.get_for_occurrence("occ-1")[0]
    assert row.outcome == "failure"
    assert row.failure_class == "not_found"
    assert row.fingerprint is None
    assert row.source is None


def test_occurrence_can_be_linked_to_a_run_after_run_creation() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    repo.begin(_activity(), _declaration())
    from elspeth.core.landscape.factory import RecorderFactory

    RecorderFactory(db).run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
    repo.link_occurrence_to_run("occ-1", "run-1")

    rows = repo.get_for_run("run-1")
    assert len(rows) == 1
    assert rows[0].occurrence_id == "occ-1"
    with pytest.raises(AuditIntegrityError, match="unlinked secret resolution"):
        repo.link_occurrence_to_run("occ-1", "run-1")


def test_two_workers_keep_distinct_access_records() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    first = repo.begin(SecretAuditActivity("worker-1", "join", None), _declaration(source="env"))
    second = repo.begin(SecretAuditActivity("worker-2", "join", None), _declaration(source="env"))

    assert first != second
    assert len(repo.get_for_occurrence("worker-1")) == 1
    assert len(repo.get_for_occurrence("worker-2")) == 1


def test_sqlite_guards_refuse_rewriting_or_deleting_access_evidence() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    resolution_id = repo.begin(_activity(), _declaration(source="env"))
    repo.settle_success(resolution_id, source="env", fingerprint=None, resolution_latency_ms=1.0)

    with pytest.raises(SQLAlchemyError, match="one settlement and one run link"), db.write_connection() as conn:
        conn.execute(
            update(secret_resolutions_table)
            .where(secret_resolutions_table.c.resolution_id == resolution_id)
            .values(env_var_name="OTHER_KEY")
        )
    with pytest.raises(SQLAlchemyError, match="immutable"), db.write_connection() as conn:
        conn.execute(delete(secret_resolutions_table).where(secret_resolutions_table.c.resolution_id == resolution_id))

    row = repo.get_for_occurrence("occ-1")[0]
    assert row.env_var_name == "MODEL_KEY"
    assert row.outcome == "success"


def test_link_before_settlement_preserves_both_transitions() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    resolution_id = repo.begin(_activity(), _declaration(source="env"))
    from elspeth.core.landscape.factory import RecorderFactory

    RecorderFactory(db).run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
    repo.link_occurrence_to_run("occ-1", "run-1")
    repo.settle_success(resolution_id, source="env", fingerprint=None, resolution_latency_ms=1.0)

    row = repo.get_for_run("run-1")[0]
    assert row.outcome == "success"
    assert row.settled_at is not None
