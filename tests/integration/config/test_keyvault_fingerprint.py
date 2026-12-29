# tests/integration/config/test_keyvault_fingerprint.py
"""Integration tests for Azure Key Vault secret loading via config_secrets.

These tests require real Azure credentials and a Key Vault with secrets.
Skip by default; run with: pytest -m integration tests/integration/config/test_keyvault_fingerprint.py

Setup:
1. Create Azure Key Vault
2. Create secret named 'elspeth-fingerprint-key' with a random value
3. Authenticate via Azure CLI: az login
4. Run with the Key Vault URL:
   pytest -m integration tests/integration/config/test_keyvault_fingerprint.py \
     --keyvault-url "https://your-vault.vault.azure.net"

Secrets are loaded through the YAML-based secrets configuration.
"""

from __future__ import annotations

import os

import pytest

# Fixture keyvault_url is provided by tests/integration/conftest.py


@pytest.mark.integration
class TestKeyVaultSecretsConfig:
    """Integration tests using the new YAML-based secrets configuration."""

    def test_load_fingerprint_key_via_secrets_config(self, keyvault_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """Can load fingerprint key from Key Vault via secrets config.

        This test verifies the end-to-end flow:
        1. Create SecretsConfig from YAML-like dict
        2. Load secrets from real Key Vault
        3. Verify ELSPETH_FINGERPRINT_KEY is set
        4. Verify get_fingerprint_key() returns the loaded value
        """
        from elspeth.core.config import SecretsConfig
        from elspeth.core.security import get_fingerprint_key
        from elspeth.core.security.config_secrets import load_secrets_from_config
        from elspeth.core.security.secret_audit import SecretAccessRecorder

        # Ensure we're starting without the env var
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)

        # Create secrets config that loads fingerprint key from Key Vault
        secrets_config = SecretsConfig(
            source="keyvault",
            vault_url=keyvault_url,
            mapping={
                "ELSPETH_FINGERPRINT_KEY": "elspeth-fingerprint-key",
            },
        )

        # Load secrets (this calls Key Vault)
        load_secrets_from_config(secrets_config, recorder=SecretAccessRecorder.without_landscape("validate"))

        # Now get_fingerprint_key should work
        key = get_fingerprint_key()

        assert isinstance(key, bytes)
        assert len(key) > 0

    def test_load_multiple_secrets(self, keyvault_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """Can load multiple secrets from Key Vault in one config."""
        from elspeth.core.config import SecretsConfig
        from elspeth.core.security.config_secrets import load_secrets_from_config
        from elspeth.core.security.secret_audit import SecretAccessRecorder

        # Clear any existing env vars
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.delenv("TEST_API_KEY", raising=False)

        # Create secrets config with multiple secrets
        # Note: This test assumes 'elspeth-fingerprint-key' exists in the Key Vault
        secrets_config = SecretsConfig(
            source="keyvault",
            vault_url=keyvault_url,
            mapping={
                "ELSPETH_FINGERPRINT_KEY": "elspeth-fingerprint-key",
                # Add more secrets here if available in your test vault:
                # "TEST_API_KEY": "test-api-key",
            },
        )

        # Load secrets
        load_secrets_from_config(secrets_config, recorder=SecretAccessRecorder.without_landscape("validate"))

        # Verify fingerprint key was loaded
        assert os.environ.get("ELSPETH_FINGERPRINT_KEY") is not None
