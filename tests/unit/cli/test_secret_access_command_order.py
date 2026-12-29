"""Command admission and store selection precede secret-access persistence."""

from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from elspeth.cli import _load_settings_with_secrets, _preflight_raw_settings_sink_effects
from elspeth.contracts.audit import BootstrapSecretAccess, SecretDeclaration, SecretResolutionOccurrenceKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import schema_identity_table
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose

_WRITABLE_LANDSCAPE_MESSAGE = "Secret access records require a writable Landscape"


def _settings(path: Path, *, sqlcipher: bool = False) -> Path:
    settings = path / "settings.yaml"
    backend = "\n  backend: sqlcipher" if sqlcipher else ""
    settings.write_text(
        f"""
landscape:
  url: ${{LANDSCAPE_ADDRESS}}{backend}
payload_store:
  backend: filesystem
  base_path: {path / "payloads"}
""",
        encoding="utf-8",
    )
    return settings


def test_writing_command_creates_new_landscape_parent_after_destination_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = tmp_path / "runs" / "audit.db"
    settings = _settings(tmp_path)
    monkeypatch.setenv("LANDSCAPE_ADDRESS", f"sqlite:///{selected}")
    admission_store_states: list[bool] = []
    from elspeth.cli import admit_pipeline_stores as real_admit_pipeline_stores

    def observe_admission(*args: object, **kwargs: object) -> None:
        admission_store_states.append(selected.exists())
        real_admit_pipeline_stores(*args, **kwargs)

    monkeypatch.setattr("elspeth.cli.admit_pipeline_stores", observe_admission)

    loaded = _load_settings_with_secrets(settings, occurrence_kind="run", requires_writable_landscape=True)

    assert admission_store_states == [False]
    assert selected.is_file()
    assert loaded.secret_occurrence_id is not None


def test_reading_command_uses_log_recorder_without_creating_a_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = tmp_path / "runs" / "audit.db"
    settings = _settings(tmp_path)
    monkeypatch.setenv("LANDSCAPE_ADDRESS", f"sqlite:///{selected}")

    loaded = _load_settings_with_secrets(settings, occurrence_kind="validate")

    assert loaded.secret_occurrence_id is None
    assert not selected.exists()
    assert not selected.parent.exists()


def test_reading_command_uses_log_recorder_for_another_epoch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = tmp_path / "audit.db"
    settings = _settings(tmp_path)
    monkeypatch.setenv("LANDSCAPE_ADDRESS", f"sqlite:///{selected}")
    with LandscapeDB.from_url(f"sqlite:///{selected}") as db, db.engine.begin() as connection:
        connection.execute(schema_identity_table.update().values(schema_epoch=58))
        connection.exec_driver_sql("PRAGMA user_version = 58")

    loaded = _load_settings_with_secrets(settings, occurrence_kind="validate")

    assert loaded.secret_occurrence_id is None


def test_writing_command_refuses_another_epoch_with_plain_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = tmp_path / "audit.db"
    settings = _settings(tmp_path)
    monkeypatch.setenv("LANDSCAPE_ADDRESS", f"sqlite:///{selected}")
    with LandscapeDB.from_url(f"sqlite:///{selected}") as db, db.engine.begin() as connection:
        connection.execute(schema_identity_table.update().values(schema_epoch=58))
        connection.exec_driver_sql("PRAGMA user_version = 58")

    with pytest.raises(ValueError, match=_WRITABLE_LANDSCAPE_MESSAGE):
        _load_settings_with_secrets(settings, occurrence_kind="run", requires_writable_landscape=True)


@pytest.mark.parametrize("occurrence_kind", ("explain", "resume", "abandon", "export_resume", "join"))
def test_sqlcipher_override_reads_declared_passphrase_before_store_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    occurrence_kind: str,
) -> None:
    settings = _settings(tmp_path, sqlcipher=True)
    settings.write_text(
        f"""
landscape:
  url: sqlite:///{tmp_path / "configured.db"}
  backend: sqlcipher
payload_store:
  backend: filesystem
  base_path: {tmp_path / "payloads"}
""",
        encoding="utf-8",
    )
    bootstrap = BootstrapSecretAccess(
        declaration=SecretDeclaration(env_var_name="ELSPETH_AUDIT_KEY", source="env"),
        value="private-material",
    )
    reader = Mock(return_value=bootstrap)
    monkeypatch.setattr("elspeth.cli.load_bootstrap_secret", reader)
    monkeypatch.setattr("elspeth.cli.admit_pipeline_stores", Mock(side_effect=RuntimeError("controlled admission")))

    with pytest.raises(RuntimeError, match="controlled admission"):
        _load_settings_with_secrets(
            settings,
            occurrence_kind=cast(SecretResolutionOccurrenceKind, occurrence_kind),
            landscape_url_override=f"sqlite:///{tmp_path / 'selected.db'}",
            requires_writable_landscape=occurrence_kind != "explain",
        )

    reader.assert_called_once()


def test_declared_sink_override_is_deferred_until_recorded_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        """
sinks:
  output:
    plugin: database
    options:
      url: sqlite:///literal.db
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ELSPETH_SINKS__OUTPUT__OPTIONS__URL", "${DATABASE_SINK_URL}")
    validate = Mock(return_value=None)
    monkeypatch.setattr(
        "elspeth.plugins.infrastructure.runtime_factory.validate_sink_effect_eligibility_from_raw_config",
        validate,
    )
    monkeypatch.setattr(
        "elspeth.plugins.infrastructure.runtime_factory.validate_landscape_export_settings_from_raw_config",
        Mock(return_value=Mock(enabled=False)),
    )

    _preflight_raw_settings_sink_effects(settings, purpose=SinkEffectExecutionPurpose.FRESH)

    assert "ELSPETH_SINKS__OUTPUT__OPTIONS__URL" in validate.call_args.kwargs["deferrable_env_vars"]


def test_declared_sink_override_and_nested_reference_are_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{selected}"):
        pass
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        f"""
landscape:
  url: sqlite:///{selected}
payload_store:
  backend: filesystem
  base_path: {tmp_path / "payloads"}
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      schema: {{mode: fixed, fields: ['value: str']}}
      on_validation_failure: discard
sinks:
  output:
    plugin: database
    on_write_failure: discard
    options:
      url: sqlite:///literal.db
      table: output
      schema: {{mode: fixed, fields: ['value: str']}}
      if_exists: append
""",
        encoding="utf-8",
    )
    (tmp_path / "input.csv").write_text("value\nexample\n", encoding="utf-8")
    monkeypatch.setenv("ELSPETH_SINKS__OUTPUT__OPTIONS__URL", "${DATABASE_SINK_URL}")
    monkeypatch.setenv("DATABASE_SINK_URL", f"sqlite:///{tmp_path / 'sink.db'}")

    loaded = _load_settings_with_secrets(settings, occurrence_kind="validate")

    assert loaded.secret_occurrence_id is not None
    with LandscapeDB.from_url(f"sqlite:///{selected}", create_tables=False) as db:
        rows = SecretUseRepository(db).get_for_occurrence(loaded.secret_occurrence_id)
    assert [(row.env_var_name, row.outcome) for row in rows] == [
        ("ELSPETH_SINKS__OUTPUT__OPTIONS__URL", "success"),
        ("DATABASE_SINK_URL", "success"),
    ]
