# tests/cli/test_secrets_loading.py
"""Tests for CLI secret loading integration."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from azure.core.exceptions import HttpResponseError
from typer.testing import CliRunner

from elspeth.contracts.configured_address import CONFIGURED_ADDRESS_ERROR
from elspeth.core.security.secret_loader import SecretRef

runner = CliRunner()


@pytest.fixture(autouse=True)
def _restore_secret_environment() -> Iterator[None]:
    """Restore environment writes made by the real CLI secret loader."""
    with patch.dict("os.environ"):
        yield


class _GetSecretRecorder:
    def __init__(self, *, value: tuple[str, SecretRef] | None = None, error: Exception | None = None) -> None:
        self._value = value
        self._error = error
        self.calls: list[str] = []

    def __call__(self, name: str) -> tuple[str, SecretRef]:
        self.calls.append(name)
        if self._error is not None:
            raise self._error
        assert self._value is not None
        return self._value

    def assert_called_once_with(self, name: str) -> None:
        assert self.calls == [name]


class _KeyVaultLoaderFake:
    def __init__(self, get_secret: _GetSecretRecorder) -> None:
        self.get_secret = get_secret


class TestCLISecretsLoading:
    """Tests for secret loading in CLI run command."""

    def test_run_with_keyvault_secrets_loads_before_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Secrets should be loaded before config resolution."""
        from elspeth.cli import app

        # Set fingerprint key required for Key Vault secret loading
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")

        # Create a settings file that references a secret
        # NOTE: vault_url must be literal per P1-6
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(f"""
secrets:
  source: keyvault
  vault_url: https://test-vault.vault.azure.net
  mapping:
    TEST_SECRET: test-secret

sources:
  primary:
    plugin: null
    options:
      on_success: output

sinks:
  output:
    plugin: null

landscape:
  url: sqlite:///{tmp_path / "audit.db"}

""")

        with patch("elspeth.core.security.secret_loader.KeyVaultSecretLoader") as MockLoader:
            loader = _KeyVaultLoaderFake(
                _GetSecretRecorder(
                    value=(
                        "loaded-from-keyvault",
                        SecretRef(name="test-secret", fingerprint="", source="keyvault"),
                    )
                )
            )
            MockLoader.return_value = loader

            # Run with --dry-run to avoid full execution
            runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

            # Verify secret was loaded
            loader.get_secret.assert_called_once_with("test-secret")

    def test_run_with_keyvault_failure_exits_with_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Key Vault failure should exit with clear error message."""
        from elspeth.cli import app
        from elspeth.core.security.secret_loader import SecretNotFoundError

        # Set fingerprint key required for Key Vault secret loading
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(f"""
secrets:
  source: keyvault
  vault_url: https://test-vault.vault.azure.net
  mapping:
    MISSING_SECRET: nonexistent-secret

sources:
  primary:
    plugin: null
    options:
      on_success: output

sinks:
  output:
    plugin: null

landscape:
  url: sqlite:///{tmp_path / "audit.db"}

""")

        with patch("elspeth.core.security.secret_loader.KeyVaultSecretLoader") as MockLoader:
            loader = _KeyVaultLoaderFake(_GetSecretRecorder(error=SecretNotFoundError("Not found")))
            MockLoader.return_value = loader

            result = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

            assert result.exit_code == 1
            assert "nonexistent-secret" in result.output or "Secret" in result.output

    def test_run_with_keyvault_redirect_uses_the_owned_operator_message(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.cli import app

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(f"""
secrets:
  source: keyvault
  vault_url: https://test-vault.vault.azure.net
  mapping:
    TEST_SECRET: test-secret
sources:
  primary:
    plugin: null
    options:
      on_success: output
sinks:
  output:
    plugin: null
landscape:
  url: sqlite:///{tmp_path / "audit.db"}
""")
        failure = HttpResponseError("provider-controlled text")
        failure.status_code = 307
        with patch("elspeth.core.security.secret_loader.KeyVaultSecretLoader") as loader_class:
            loader_class.return_value = _KeyVaultLoaderFake(_GetSecretRecorder(error=failure))
            result = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

        assert result.exit_code == 1
        assert f"Error loading secrets: {CONFIGURED_ADDRESS_ERROR}\n" in result.output
        assert "provider-controlled text" not in result.output

    def test_run_with_env_source_skips_keyvault(self, tmp_path: Path) -> None:
        """source: env should not attempt Key Vault connection."""
        from elspeth.cli import app

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets:
  source: env

sources:
  primary:
    plugin: null
    options:
      on_success: output

sinks:
  output:
    plugin: null

""")

        with patch("elspeth.core.security.secret_loader.KeyVaultSecretLoader") as MockLoader:
            runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

            # Key Vault client should NOT be called
            MockLoader.assert_not_called()

    def test_run_with_secrets_validation_error_shows_friendly_message(self, tmp_path: Path) -> None:
        """Invalid secrets config should show user-friendly error."""
        from elspeth.cli import app

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets:
  source: keyvault
  vault_url: http://not-https.vault.azure.net
  mapping:
    KEY: secret

sources:
  primary:
    plugin: null
    options:
      on_success: output

sinks:
  output:
    plugin: null

""")

        result = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

        assert result.exit_code == 1
        assert "HTTPS" in result.output or "secrets" in result.output.lower()

    def test_run_with_missing_vault_url_shows_error(self, tmp_path: Path) -> None:
        """Missing vault_url when source is keyvault should show error."""
        from elspeth.cli import app

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets:
  source: keyvault
  mapping:
    KEY: secret

sources:
  primary:
    plugin: null
    options:
      on_success: output

sinks:
  output:
    plugin: null

""")

        result = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

        assert result.exit_code == 1
        assert "vault_url" in result.output.lower() or "secrets" in result.output.lower()

    def test_run_with_default_env_source_no_secrets_section(self, tmp_path: Path) -> None:
        """Omitting secrets section should default to env source."""
        from elspeth.cli import app

        # No secrets section at all - should default to source: env
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
sources:
  primary:
    plugin: null
    options:
      on_success: output

sinks:
  output:
    plugin: null

""")

        with patch("elspeth.core.security.secret_loader.KeyVaultSecretLoader") as MockLoader:
            runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

            # Key Vault client should NOT be called (env is default)
            MockLoader.assert_not_called()
            # Should at least not fail on secrets loading
            # (may fail elsewhere, but that's fine for this test)

    def test_run_with_env_var_in_vault_url_rejected(self, tmp_path: Path) -> None:
        """Environment variable reference in vault_url should be rejected."""
        from elspeth.cli import app

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets:
  source: keyvault
  vault_url: ${AZURE_KEYVAULT_URL}
  mapping:
    KEY: secret

sources:
  primary:
    plugin: null
    options:
      on_success: output

sinks:
  output:
    plugin: null

""")

        result = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_file), "--dry-run"])

        assert result.exit_code == 1
        # Should mention that ${VAR} is not allowed
        assert "${" in result.output or "VAR" in result.output or "variable" in result.output.lower()
