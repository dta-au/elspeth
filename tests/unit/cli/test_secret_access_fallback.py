"""Secret accesses remain visible when the configured Landscape cannot open."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from structlog.testing import capture_logs

from elspeth.cli import LoadedCLISettings, _load_settings_with_secrets
from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
from elspeth.core.config import ElspethSettings
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.secret_audit import SecretAccessRecorder
from tests.fixtures.landscape import make_landscape_db


def test_cli_logs_each_store_opening_secret_when_landscape_open_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        """
landscape:
  url: ${LANDSCAPE_ADDRESS}
payload_store:
  backend: filesystem
  base_path: payloads
"""
    )
    monkeypatch.setenv("LANDSCAPE_ADDRESS", f"sqlite:///{tmp_path / 'audit.db'}")

    def refuse_open(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("controlled open refusal")

    monkeypatch.setattr("elspeth.core.landscape.LandscapeDB.from_url", refuse_open)
    with capture_logs() as logs:
        loaded = _load_settings_with_secrets(settings, occurrence_kind="validate")

    assert loaded.settings.landscape.url.endswith("audit.db")

    assert logs == [
        {
            "event": "secret_access",
            "secret_name": "LANDSCAPE_ADDRESS",
            "principal_id": None,
            "occurrence_kind": "validate",
            "outcome": "success",
            "log_level": "info",
        }
    ]


def test_loaded_cli_settings_repr_omits_landscape_passphrase() -> None:
    loaded = LoadedCLISettings(
        settings=cast(ElspethSettings, object()),
        secret_occurrence_id=None,
        landscape_passphrase="private-material",
    )

    assert "private-material" not in repr(loaded)


def test_reading_command_logs_outcome_when_settlement_write_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = SecretUseRepository(make_landscape_db(), no_wait=True)
    recorder = SecretAccessRecorder(
        repository,
        SecretAuditActivity("read-command", "validate", None),
        log_on_write_failure=True,
    )
    attempt = recorder.begin(SecretDeclaration("DECLARED_VALUE", "env"))
    monkeypatch.setattr(repository, "settle_success", lambda *_args, **_kwargs: (_ for _ in ()).throw(LandscapeRecordError("busy")))

    with capture_logs() as logs:
        attempt.success(source="env")

    assert logs == [
        {
            "event": "secret_access",
            "secret_name": "DECLARED_VALUE",
            "principal_id": None,
            "occurrence_kind": "validate",
            "outcome": "success",
            "log_level": "info",
        }
    ]
