"""Command secret accesses stay value-free and settle in one late write."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event
from structlog.testing import capture_logs

from elspeth.contracts.audit import SecretDeclaration
from elspeth.core.config import SecretsConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.command_accesses import CommandSecretAccess, CommandSecretAccesses, command_accesses
from elspeth.core.security.config_secrets import load_secrets_from_config
from elspeth.core.security.secret_audit import record_secret_access_without_landscape


def _open_existing(path: Path) -> LandscapeDB:
    return LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False)


def test_finished_accesses_are_recorded_in_one_transaction(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    db = LandscapeDB.from_url(f"sqlite:///{path}")
    commits = 0

    @event.listens_for(db.engine, "commit")
    def count_commit(_connection: object) -> None:
        nonlocal commits
        commits += 1

    accesses = CommandSecretAccesses("validate")
    first = accesses.begin(SecretDeclaration("FIRST", "env"))
    first.success(source="env")
    second = accesses.begin(SecretDeclaration("SECOND", "keyvault", "https://example.vault.azure.net", "second"))
    second.failure("not_found", source="keyvault")

    accesses.store_accesses(db)

    assert commits == 1
    rows = SecretUseRepository(db).get_for_occurrence(accesses.occurrence_id)
    assert [(row.env_var_name, row.source, row.outcome, row.failure_class) for row in rows] == [
        ("FIRST", "env", "success", None),
        ("SECOND", "keyvault", "failure", "not_found"),
    ]
    db.close()


def test_environment_access_keeps_no_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    material = "ordinary invented material 4711"
    monkeypatch.setenv("DECLARED_SETTING", material)
    accesses = CommandSecretAccesses("validate")

    assert accesses.environment("DECLARED_SETTING") == material

    assert material not in repr(accesses)
    assert "value" not in {field.name for field in fields(CommandSecretAccess)}


def test_declared_material_is_absent_from_rows_and_fallback_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    material = "ordinary invented material 6382"
    monkeypatch.setenv("DECLARED_SETTING", material)
    path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{path}") as db:
        stored = CommandSecretAccesses("validate")
        assert stored.environment("DECLARED_SETTING") == material
        stored.store_accesses(db)
        rows = SecretUseRepository(db).get_for_occurrence(stored.occurrence_id)

    logged = CommandSecretAccesses("validate")
    assert logged.environment("DECLARED_SETTING") == material
    logged.set_store_opener(lambda: None)
    with capture_logs() as logs:
        logged.finish()

    assert material not in repr(rows)
    assert material not in repr(logs)


@pytest.mark.parametrize("stored", [True, False], ids=["in-the-store", "in-the-log"])
def test_an_interrupted_access_stays_pending(tmp_path: Path, stored: bool) -> None:
    path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{path}"):
        pass

    with capture_logs() as logs, pytest.raises(KeyboardInterrupt), command_accesses("validate") as accesses:
        accesses.set_store_opener(lambda: _open_existing(path) if stored else None)
        accesses.begin(SecretDeclaration("DECLARED_SETTING", "env"))
        raise KeyboardInterrupt

    with _open_existing(path) as db:
        rows = SecretUseRepository(db).get_for_occurrence(accesses.activity.occurrence_id)
    expected = [("DECLARED_SETTING", "pending")]
    assert [(row.env_var_name, row.outcome) for row in rows] == (expected if stored else [])
    assert [(entry["secret_name"], entry["outcome"]) for entry in logs] == ([] if stored else expected)


def test_context_exit_writes_after_keyboard_interrupt(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{path}"):
        pass

    with pytest.raises(KeyboardInterrupt), command_accesses("validate") as accesses:
        accesses.set_store_opener(lambda: _open_existing(path))
        attempt = accesses.begin(SecretDeclaration("DECLARED_SETTING", "env"))
        attempt.success(source="env")
        raise KeyboardInterrupt

    with _open_existing(path) as db:
        rows = SecretUseRepository(db).get_for_occurrence(accesses.activity.occurrence_id)
    assert [(row.env_var_name, row.outcome) for row in rows] == [("DECLARED_SETTING", "success")]


def _two_finished_accesses() -> CommandSecretAccesses:
    accesses = CommandSecretAccesses("validate")
    first = accesses.begin(SecretDeclaration("FIRST", "env"))
    first.success(source="env")
    second = accesses.begin(SecretDeclaration("SECOND", "env"))
    second.success(source="env")
    return accesses


def test_finish_logs_all_waiting_accesses_before_rethrowing_open_interrupt() -> None:
    accesses = _two_finished_accesses()

    def interrupt_open() -> LandscapeDB:
        raise KeyboardInterrupt

    accesses.set_store_opener(interrupt_open)
    with capture_logs() as logs, pytest.raises(KeyboardInterrupt):
        accesses.finish()

    assert [(entry["secret_name"], entry["outcome"]) for entry in logs] == [
        ("FIRST", "success"),
        ("SECOND", "success"),
    ]
    assert accesses.waiting_accesses == ()


def test_finish_logs_all_waiting_accesses_before_rethrowing_write_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{path}"):
        pass
    accesses = _two_finished_accesses()
    accesses.set_store_opener(lambda: _open_existing(path))

    def interrupt_write(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(SecretUseRepository, "record_command", interrupt_write)
    with capture_logs() as logs, pytest.raises(KeyboardInterrupt):
        accesses.finish()

    assert [(entry["secret_name"], entry["outcome"]) for entry in logs] == [
        ("FIRST", "success"),
        ("SECOND", "success"),
    ]
    assert accesses.waiting_accesses == ()


def test_refused_midcommand_write_stays_waiting_until_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{path}"):
        pass
    accesses = _two_finished_accesses()
    writes = 0

    def refuse(*_args: object, **_kwargs: object) -> None:
        nonlocal writes
        writes += 1
        raise RuntimeError("controlled refusal")

    monkeypatch.setattr(SecretUseRepository, "record_command", refuse)
    with _open_existing(path) as db, capture_logs() as early_logs:
        accesses.store_accesses(db, no_wait=True)

    assert early_logs == [{"event": "secret_access_not_stored", "error_type": "RuntimeError", "log_level": "info"}]
    assert [item.declaration.env_var_name for item in accesses.waiting_accesses] == ["FIRST", "SECOND"]

    accesses.set_store_opener(lambda: _open_existing(path))
    with capture_logs() as final_logs:
        accesses.finish()

    assert writes == 2
    assert [(entry["secret_name"], entry["outcome"]) for entry in final_logs if entry["event"] == "secret_access"] == [
        ("FIRST", "success"),
        ("SECOND", "success"),
    ]


def test_logging_interrupt_does_not_skip_later_access_or_drop_unwritten_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accesses = _two_finished_accesses()
    from elspeth.core.security import command_accesses as command_accesses_module

    real_log = record_secret_access_without_landscape
    calls = 0

    def interrupt_first(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KeyboardInterrupt
        real_log(*args, **kwargs)

    monkeypatch.setattr(command_accesses_module, "record_secret_access_without_landscape", interrupt_first)
    with capture_logs() as logs, pytest.raises(KeyboardInterrupt):
        accesses.finish()

    assert [(entry["secret_name"], entry["outcome"]) for entry in logs] == [("SECOND", "success")]
    assert [item.declaration.env_var_name for item in accesses.waiting_accesses] == ["FIRST"]


def test_interrupt_after_commit_is_not_recorded_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{path}"):
        pass
    accesses = _two_finished_accesses()
    accesses.set_store_opener(lambda: _open_existing(path))
    real_record = SecretUseRepository.record_command
    calls = 0

    def interrupt_after_commit(self: SecretUseRepository, *args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        real_record(self, *args, **kwargs)
        if calls == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(SecretUseRepository, "record_command", interrupt_after_commit)
    with capture_logs() as logs, pytest.raises(KeyboardInterrupt):
        accesses.finish()

    with _open_existing(path) as db:
        rows = SecretUseRepository(db).get_for_occurrence(accesses.activity.occurrence_id)
    assert [(row.env_var_name, row.outcome) for row in rows] == [
        ("FIRST", "success"),
        ("SECOND", "success"),
    ]
    assert logs == []
    assert accesses.waiting_accesses == ()


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
def test_interrupt_in_a_second_write_is_told_apart_from_the_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    committed: bool,
) -> None:
    path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{path}"):
        pass
    accesses = _two_finished_accesses()
    accesses.set_store_opener(lambda: _open_existing(path))
    with _open_existing(path) as db:
        accesses.store_accesses(db)
    for name in ("THIRD", "FOURTH"):
        accesses.begin(SecretDeclaration(name, "env")).success(source="env")
    real_record = SecretUseRepository.record_command

    def interrupt(self: SecretUseRepository, *args: Any, **kwargs: Any) -> None:
        if committed:
            real_record(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(SecretUseRepository, "record_command", interrupt)
    with capture_logs() as logs, pytest.raises(KeyboardInterrupt):
        accesses.finish()

    with _open_existing(path) as db:
        rows = SecretUseRepository(db).get_for_occurrence(accesses.activity.occurrence_id)
    second = ["THIRD", "FOURTH"]
    assert [row.env_var_name for row in rows] == ["FIRST", "SECOND", *(second if committed else [])]
    assert [entry["secret_name"] for entry in logs] == ([] if committed else second)
    assert accesses.waiting_accesses == ()


def test_finish_does_not_create_a_missing_store_and_logs_each_outcome(tmp_path: Path) -> None:
    path = tmp_path / "missing" / "audit.db"
    accesses = CommandSecretAccesses("explain")
    accesses.set_store_opener(lambda: None)
    success = accesses.begin(SecretDeclaration("FIRST", "env"))
    success.success(source="env")
    failure = accesses.begin(SecretDeclaration("SECOND", "env"))
    failure.failure("not_found", source="env")

    with capture_logs() as logs:
        accesses.finish()

    assert not path.exists()
    assert [(entry["secret_name"], entry["outcome"]) for entry in logs] == [
        ("FIRST", "success"),
        ("SECOND", "failure"),
    ]


def test_audit_write_failure_falls_back_to_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    accesses = CommandSecretAccesses("validate")
    access = accesses.begin(SecretDeclaration("DECLARED_SETTING", "env"))
    access.success(source="env")

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("controlled write refusal")

    monkeypatch.setattr(SecretUseRepository, "record_command", refuse)
    with LandscapeDB.from_url("sqlite:///:memory:") as db, capture_logs() as early_logs:
        accesses.store_accesses(db)

    assert early_logs == [{"event": "secret_access_not_stored", "error_type": "RuntimeError", "log_level": "info"}]
    assert len(accesses.waiting_accesses) == 1

    with capture_logs() as logs:
        accesses.finish()

    assert [(entry["secret_name"], entry["outcome"]) for entry in logs] == [("DECLARED_SETTING", "success")]


def test_keyvault_call_logs_its_begin_before_an_interruption(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fingerprint material")
    config = SecretsConfig(
        source="keyvault",
        vault_url="https://example.vault.azure.net",
        mapping={"DECLARED_SETTING": "declared-setting"},
    )
    accesses = CommandSecretAccesses("validate")

    def interrupt(_self: object, _name: str) -> tuple[object, object]:
        raise KeyboardInterrupt

    monkeypatch.setattr("elspeth.core.security.secret_loader.KeyVaultSecretLoader.get_secret", interrupt)
    with capture_logs() as logs, pytest.raises(KeyboardInterrupt):
        load_secrets_from_config(config, recorder=accesses)

    assert [(entry["event"], entry["secret_name"], entry["outcome"]) for entry in logs] == [
        ("secret_access_begin", "DECLARED_SETTING", "pending"),
    ]
    [access] = [access for access in accesses.waiting_accesses if access.declaration.env_var_name == "DECLARED_SETTING"]
    assert access.failure_class is None
    assert access.settled_at is None

    with LandscapeDB.from_url("sqlite:///:memory:") as db:
        accesses.store_accesses(db)
        rows = SecretUseRepository(db).get_for_occurrence(accesses.activity.occurrence_id)
    assert [(row.env_var_name, row.outcome) for row in rows] == [
        ("ELSPETH_FINGERPRINT_KEY", "success"),
        ("DECLARED_SETTING", "pending"),
    ]
