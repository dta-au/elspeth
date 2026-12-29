"""Command secret accesses stay value-free and settle in one late write."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

import pytest
from sqlalchemy import event
from structlog.testing import capture_logs

from elspeth.contracts.audit import SecretDeclaration
from elspeth.core.config import SecretsConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.command_accesses import CommandSecretAccess, CommandSecretAccesses, command_accesses
from elspeth.core.security.config_secrets import load_secrets_from_config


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

    accesses.write(db)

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
        stored.write(db)
        rows = SecretUseRepository(db).get_for_occurrence(stored.occurrence_id)

    logged = CommandSecretAccesses("validate")
    assert logged.environment("DECLARED_SETTING") == material
    logged.set_store_opener(lambda: None)
    with capture_logs() as logs:
        logged.finish()

    assert material not in repr(rows)
    assert material not in repr(logs)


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
    with LandscapeDB.from_url("sqlite:///:memory:") as db, capture_logs() as logs:
        accesses.write(db)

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
    assert access.failure_class == "invalid_response"
