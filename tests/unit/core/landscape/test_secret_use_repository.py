"""Secret-resolution lifecycle recording."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, insert, select, update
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


def test_log_fallback_repository_attempts_sqlite_write_once() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db, no_wait=True)

    assert repo._sqlite_busy_timeout_ms() == 1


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
    assert repo.run_exists("run-1")
    assert repo.link_occurrence_to_existing_run("occ-1", "run-1")

    rows = repo.get_for_run("run-1")
    assert len(rows) == 1
    assert rows[0].occurrence_id == "occ-1"
    with pytest.raises(AuditIntegrityError, match="unlinked secret resolution"):
        repo.link_occurrence_to_existing_run("occ-1", "run-1")


def test_existing_run_id_is_present_on_worker_begin_before_outcome() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    from elspeth.core.landscape.factory import RecorderFactory

    RecorderFactory(db).run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
    resolution_id = repo.begin(
        SecretAuditActivity("worker-first-access", "web_worker", "run-1"),
        _declaration(source="env"),
    )

    [row] = repo.get_for_occurrence("worker-first-access")
    assert row.resolution_id == resolution_id
    assert row.run_id == "run-1"
    assert row.outcome == "pending"


def test_two_workers_keep_distinct_access_records() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    first = repo.begin(SecretAuditActivity("worker-1", "join", None), _declaration(source="env"))
    second = repo.begin(SecretAuditActivity("worker-2", "join", None), _declaration(source="env"))

    assert first != second
    assert len(repo.get_for_occurrence("worker-1")) == 1
    assert len(repo.get_for_occurrence("worker-2")) == 1


def test_user_secret_access_keeps_the_authenticated_principal() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    repo.begin(
        SecretAuditActivity("web-user-access", "web_validate", None),
        SecretDeclaration(env_var_name="MODEL_KEY", source="user", principal_id="user-17"),
    )

    row = repo.get_for_occurrence("web-user-access")[0]
    assert row.principal_id == "user-17"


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


def test_sqlite_insert_guard_refuses_replacement_and_terminal_insert() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    resolution_id = repo.begin(_activity(), _declaration(source="env"))
    repo.settle_success(resolution_id, source="env", fingerprint=None, resolution_latency_ms=1.0)
    with db.read_only_connection() as conn:
        stored = dict(
            conn.execute(select(secret_resolutions_table).where(secret_resolutions_table.c.resolution_id == resolution_id)).mappings().one()
        )

    replacement = {
        **stored,
        "outcome": "pending",
        "settled_at": None,
        "failure_class": None,
        "fingerprint": None,
        "resolution_latency_ms": None,
    }
    with pytest.raises(SQLAlchemyError, match="begins as one new pending record"), db.write_connection() as conn:
        conn.execute(insert(secret_resolutions_table).prefix_with("OR REPLACE").values(replacement))

    terminal = {
        **stored,
        "resolution_id": "terminal-at-insert",
        "occurrence_id": "occ-terminal",
        "outcome": "success",
        "failure_class": None,
    }
    with pytest.raises(SQLAlchemyError, match="begins as one new pending record"), db.write_connection() as conn:
        conn.execute(insert(secret_resolutions_table).values(terminal))


def test_recorder_starts_each_lookup_when_that_lookup_begins(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.security.secret_audit import SecretAccessRecorder

    db = make_landscape_db()
    repo = SecretUseRepository(db)
    recorder = SecretAccessRecorder(repo, _activity())
    readings = iter((0.0, 10.0, 20.0, 30.0))
    monkeypatch.setattr("elspeth.core.security.secret_audit.time.perf_counter", lambda: next(readings))

    first = recorder.begin(SecretDeclaration(env_var_name="FIRST", source="env"))
    second = recorder.begin(SecretDeclaration(env_var_name="SECOND", source="env"))
    first.success(source="env")
    second.success(source="env")

    rows = repo.get_for_occurrence("occ-1")
    assert [row.resolution_latency_ms for row in rows] == [20_000.0, 20_000.0]


def test_link_before_settlement_preserves_both_transitions() -> None:
    db = make_landscape_db()
    repo = SecretUseRepository(db)
    resolution_id = repo.begin(_activity(), _declaration(source="env"))
    from elspeth.core.landscape.factory import RecorderFactory

    RecorderFactory(db).run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
    assert repo.link_occurrence_to_existing_run("occ-1", "run-1")
    repo.settle_success(resolution_id, source="env", fingerprint=None, resolution_latency_ms=1.0)

    row = repo.get_for_run("run-1")[0]
    assert row.outcome == "success"
    assert row.settled_at is not None
