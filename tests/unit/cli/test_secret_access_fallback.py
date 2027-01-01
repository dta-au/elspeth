"""Command secret outcomes remain visible when the selected Landscape cannot open."""

from __future__ import annotations

from pathlib import Path

import pytest
from structlog.testing import capture_logs

from elspeth.cli import _load_settings_with_secrets
from elspeth.core.security.command_accesses import command_accesses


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
sources:
  input:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      on_validation_failure: discard
      schema: {mode: observed}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: output.jsonl
      schema: {mode: observed}
"""
    )
    monkeypatch.setenv("LANDSCAPE_ADDRESS", f"sqlite:///{tmp_path / 'audit.db'}")

    def refuse_open(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("controlled open refusal")

    monkeypatch.setattr("elspeth.core.landscape.LandscapeDB.from_url", refuse_open)
    with capture_logs() as logs, command_accesses("validate"):
        loaded = _load_settings_with_secrets(settings)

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
