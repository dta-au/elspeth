# tests/core/security/test_config_secrets.py
"""Tests for config-based secret loading from Azure Key Vault.

This module tests:
1. load_secrets_from_config() for both "env" and "keyvault" sources
2. Immediate resolution lifecycle records
3. Error handling with clear, actionable messages
4. Environment variable injection behavior
5. Edge cases: unicode, newlines, very long secrets
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from unittest.mock import patch

import pytest

from elspeth.contracts.audit import SecretAuditActivity, SecretResolution
from elspeth.contracts.configured_address import CONFIGURED_ADDRESS_ERROR
from elspeth.core.config import SecretsConfig
from elspeth.core.ids import generate_id
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.config_secrets import SecretLoadError
from elspeth.core.security.config_secrets import load_secrets_from_config as _load_secrets_from_config
from elspeth.core.security.secret_audit import SecretAccessRecorder


def load_secrets_from_config(config: SecretsConfig) -> list[SecretResolution]:
    """Test adapter installed by the audit fixture before every loader call."""
    raise AssertionError(f"audit fixture not installed for {config.source}")


@pytest.fixture(autouse=True)
def _restore_secret_environment() -> Iterator[None]:
    """Restore all mapped secrets after each real secret-injection test."""
    with patch.dict("os.environ"):
        yield


@pytest.fixture(autouse=True)
def _record_config_secret_accesses(monkeypatch: pytest.MonkeyPatch) -> Iterator[SecretAccessRecorder]:
    """Run each loader call through a real occurrence-scoped repository."""
    db = LandscapeDB.from_url("sqlite:///:memory:")
    repository = SecretUseRepository(db)
    recorder = SecretAccessRecorder(
        repository,
        SecretAuditActivity(occurrence_id=generate_id(), occurrence_kind="validate", run_id=None),
    )
    implementation = _load_secrets_from_config

    def audited(config: SecretsConfig) -> list[SecretResolution]:
        before = {row.resolution_id for row in repository.get_for_occurrence(recorder.activity.occurrence_id)}
        implementation(config, recorder=recorder)
        return [
            row
            for row in repository.get_for_occurrence(recorder.activity.occurrence_id)
            if row.resolution_id not in before and row.env_var_name in config.mapping
        ]

    monkeypatch.setitem(globals(), "load_secrets_from_config", audited)
    try:
        yield recorder
    finally:
        db.close()


class _RecordedCall:
    def __init__(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.args = args
        self.kwargs = kwargs


class _CallRecorder:
    def __init__(self, *, return_value: Any = None, side_effect: Any = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.call_args_list: list[_RecordedCall] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_args_list.append(_RecordedCall(args, dict(kwargs)))
        if self.side_effect is None:
            return self.return_value
        effect = self.side_effect
        if isinstance(effect, BaseException):
            raise effect
        if isinstance(effect, type) and issubclass(effect, BaseException):
            raise effect()
        if callable(effect):
            return effect(*args, **kwargs)
        return effect

    @property
    def call_count(self) -> int:
        return len(self.call_args_list)

    def assert_called_once_with(self, *args: Any, **kwargs: Any) -> None:
        assert self.call_count == 1
        call = self.call_args_list[0]
        assert call.args == args
        assert call.kwargs == dict(kwargs)


class _KeyVaultSecretDouble:
    def __init__(self, value: str | None) -> None:
        self.value = value


class _KeyVaultClientDouble:
    def __init__(self, *, return_value: Any = None, side_effect: Any = None) -> None:
        self.get_secret = _CallRecorder(return_value=return_value, side_effect=side_effect)


def _install_fake_azure_exceptions(monkeypatch: pytest.MonkeyPatch) -> dict[str, type[Exception]]:
    """Install minimal Azure exception classes for optional-dependency-free tests."""
    azure_module = ModuleType("azure")
    core_module = ModuleType("azure.core")
    exceptions_module = ModuleType("azure.core.exceptions")

    class ResourceNotFoundError(Exception):
        pass

    class ClientAuthenticationError(Exception):
        pass

    class HttpResponseError(Exception):
        pass

    class ServiceRequestError(Exception):
        pass

    exceptions_module.ResourceNotFoundError = ResourceNotFoundError  # type: ignore[attr-defined]
    exceptions_module.ClientAuthenticationError = ClientAuthenticationError  # type: ignore[attr-defined]
    exceptions_module.HttpResponseError = HttpResponseError  # type: ignore[attr-defined]
    exceptions_module.ServiceRequestError = ServiceRequestError  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "azure", azure_module)
    monkeypatch.setitem(sys.modules, "azure.core", core_module)
    monkeypatch.setitem(sys.modules, "azure.core.exceptions", exceptions_module)
    return {
        "ResourceNotFoundError": ResourceNotFoundError,
        "ClientAuthenticationError": ClientAuthenticationError,
        "HttpResponseError": HttpResponseError,
        "ServiceRequestError": ServiceRequestError,
    }


class TestEnvSource:
    """Test behavior when source is 'env'."""

    def test_env_source_returns_empty_list(self) -> None:
        """When source is 'env', load_secrets_from_config returns empty list."""
        config = SecretsConfig(source="env")

        result = load_secrets_from_config(config)

        assert result == []

    def test_env_source_does_not_modify_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When source is 'env', no environment variables are modified."""
        monkeypatch.setenv("EXISTING_VAR", "original-value")

        config = SecretsConfig(source="env")
        load_secrets_from_config(config)

        assert os.environ["EXISTING_VAR"] == "original-value"


class TestKeyVaultSource:
    """Test behavior when source is 'keyvault'."""

    def test_successful_lookup_with_failed_settlement_stays_pending(
        self,
        monkeypatch: pytest.MonkeyPatch,
        _record_config_secret_accesses: SecretAccessRecorder,
    ) -> None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("provider-material"))
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"MODEL_KEY": "model-key"},
        )
        settle_success = SecretUseRepository.settle_success

        def refuse_provider_settlement(
            repository: SecretUseRepository,
            resolution_id: str,
            *,
            source: str,
            fingerprint: str | None,
            resolution_latency_ms: float,
        ) -> None:
            if source == "keyvault":
                raise RuntimeError("controlled settlement refusal")
            settle_success(
                repository,
                resolution_id,
                source=source,
                fingerprint=fingerprint,
                resolution_latency_ms=resolution_latency_ms,
            )

        with (
            patch("elspeth.core.security.secret_loader._get_keyvault_client", return_value=client),
            patch.object(SecretUseRepository, "settle_success", refuse_provider_settlement),
            pytest.raises(RuntimeError, match="controlled settlement refusal"),
        ):
            load_secrets_from_config(config)

        rows = _record_config_secret_accesses.repository.get_for_occurrence(_record_config_secret_accesses.activity.occurrence_id)
        assert rows[-1].env_var_name == "MODEL_KEY"
        assert rows[-1].outcome == "pending"

    def test_keyvault_loads_mapped_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Key Vault secrets are loaded and injected into environment."""
        # Clean up any existing env var
        monkeypatch.delenv("AZURE_OPENAI_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("secret-api-key-123"))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"AZURE_OPENAI_KEY": "azure-openai-key"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            load_secrets_from_config(config)

        assert os.environ["AZURE_OPENAI_KEY"] == "secret-api-key-123"
        client.get_secret.assert_called_once_with("azure-openai-key")

    def test_fingerprint_key_environment_access_is_recorded(
        self,
        monkeypatch: pytest.MonkeyPatch,
        _record_config_secret_accesses: SecretAccessRecorder,
    ) -> None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("secret-api-key-123"))
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"AZURE_OPENAI_KEY": "azure-openai-key"},
        )
        with patch("elspeth.core.security.secret_loader._get_keyvault_client", return_value=client):
            load_secrets_from_config(config)

        rows = _record_config_secret_accesses.repository.get_for_occurrence(_record_config_secret_accesses.activity.occurrence_id)
        assert [(row.env_var_name, row.source, row.outcome) for row in rows] == [
            ("ELSPETH_FINGERPRINT_KEY", "env", "success"),
            ("AZURE_OPENAI_KEY", "keyvault", "success"),
        ]

    def test_keyvault_returns_resolution_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Resolution records contain all required audit fields."""
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("test-secret-value"))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://my-vault.vault.azure.net",
            mapping={"MY_API_KEY": "my-api-key-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        assert len(resolutions) == 1
        record = resolutions[0]

        # Verify typed lifecycle record fields.
        assert record.env_var_name == "MY_API_KEY"
        assert record.source == "keyvault"
        assert record.vault_url == "https://my-vault.vault.azure.net"
        assert record.secret_name == "my-api-key-secret"
        assert isinstance(record.timestamp, float)
        assert isinstance(record.resolution_latency_ms, float)

        # Verify fingerprint is present (not plaintext value)
        assert len(record.fingerprint) == 64  # SHA256 hex digest

        # Verify timestamp is reasonable
        import time

        assert record.timestamp <= time.time()
        assert record.timestamp > time.time() - 60  # Within last minute

        # Verify latency is non-negative
        assert record.resolution_latency_ms >= 0

    def test_keyvault_loads_multiple_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Multiple secrets are loaded in a single call."""
        monkeypatch.delenv("API_KEY_1", raising=False)
        monkeypatch.delenv("API_KEY_2", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        def mock_get_secret(name: str) -> _KeyVaultSecretDouble:
            return _KeyVaultSecretDouble(f"value-for-{name}")

        client = _KeyVaultClientDouble(side_effect=mock_get_secret)

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={
                "API_KEY_1": "secret-1",
                "API_KEY_2": "secret-2",
            },
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        assert len(resolutions) == 2
        assert os.environ["API_KEY_1"] == "value-for-secret-1"
        assert os.environ["API_KEY_2"] == "value-for-secret-2"

    def test_keyvault_overrides_existing_env_vars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Key Vault values override existing environment variables."""
        monkeypatch.setenv("OVERRIDE_ME", "original-dev-value")
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("production-keyvault-value"))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"OVERRIDE_ME": "prod-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            load_secrets_from_config(config)

        assert os.environ["OVERRIDE_ME"] == "production-keyvault-value"


class TestErrorHandling:
    """Test error handling with clear, actionable messages."""

    @pytest.mark.parametrize("empty_value", [None, ""])
    def test_keyvault_empty_secret_fails_atomically(
        self,
        monkeypatch: pytest.MonkeyPatch,
        _record_config_secret_accesses: SecretAccessRecorder,
        empty_value: str | None,
    ) -> None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
        monkeypatch.setenv("EMPTY_TARGET", "unchanged")

        def answer(name: str) -> _KeyVaultSecretDouble:
            return _KeyVaultSecretDouble("good") if name == "good-secret" else _KeyVaultSecretDouble(empty_value)

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"EARLIER_GOOD": "good-secret", "EMPTY_TARGET": "empty-secret"},
        )
        with (
            patch("elspeth.core.security.secret_loader._get_keyvault_client", return_value=_KeyVaultClientDouble(side_effect=answer)),
            pytest.raises(SecretLoadError) as caught,
        ):
            load_secrets_from_config(config)

        assert str(caught.value) == (
            "Secret 'empty-secret' in Key Vault (https://test-vault.vault.azure.net) is empty\nMapped from: EMPTY_TARGET"
        )
        assert "EARLIER_GOOD" not in os.environ
        assert os.environ["EMPTY_TARGET"] == "unchanged"
        rows = _record_config_secret_accesses.repository.get_for_occurrence(_record_config_secret_accesses.activity.occurrence_id)
        assert [(row.env_var_name, row.outcome, row.failure_class) for row in rows[-2:]] == [
            ("EARLIER_GOOD", "success", None),
            ("EMPTY_TARGET", "failure", "not_found"),
        ]

    def test_empty_fingerprint_key_from_keyvault_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"ELSPETH_FINGERPRINT_KEY": "fingerprint-secret"},
        )
        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble(""))

        with (
            patch("elspeth.core.security.secret_loader._get_keyvault_client", return_value=client),
            pytest.raises(SecretLoadError) as caught,
        ):
            load_secrets_from_config(config)

        assert "fingerprint-secret" in str(caught.value)
        assert "ELSPETH_FINGERPRINT_KEY" in str(caught.value)
        assert "is empty" in str(caught.value)
        assert "ELSPETH_FINGERPRINT_KEY" not in os.environ

    def test_keyvault_missing_secret_fails_fast(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SecretNotFoundError is wrapped in SecretLoadError with clear message."""
        azure_errors = _install_fake_azure_exceptions(monkeypatch)

        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(side_effect=azure_errors["ResourceNotFoundError"]("Secret not found"))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"MY_KEY": "nonexistent-secret"},
        )

        with (
            patch(
                "elspeth.core.security.secret_loader._get_keyvault_client",
                return_value=client,
            ),
            pytest.raises(SecretLoadError) as exc_info,
        ):
            load_secrets_from_config(config)

        error_msg = str(exc_info.value)
        assert error_msg == (
            "Secret 'nonexistent-secret' not found in Key Vault (https://test-vault.vault.azure.net)\n"
            "Mapped from: MY_KEY\n"
            "Verify the secret exists: az keyvault secret show --vault-name <vault> --name nonexistent-secret"
        )

    def test_keyvault_auth_failure_fails_fast(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Auth errors produce clear messages with remediation guidance."""
        azure_errors = _install_fake_azure_exceptions(monkeypatch)

        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(side_effect=azure_errors["ClientAuthenticationError"]("DefaultAzureCredential failed"))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://prod-vault.vault.azure.net",
            mapping={"API_KEY": "api-secret"},
        )

        with (
            patch(
                "elspeth.core.security.secret_loader._get_keyvault_client",
                return_value=client,
            ),
            pytest.raises(SecretLoadError) as exc_info,
        ):
            load_secrets_from_config(config)

        error_msg = str(exc_info.value)
        assert "authenticate" in error_msg.lower()
        expected_host = ".".join(("prod-vault", "vault", "azure", "net"))
        assert expected_host in error_msg
        assert "DefaultAzureCredential" in error_msg

    def test_error_message_includes_vault_url_and_secret_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Error messages include vault URL and secret name for debugging."""
        azure_errors = _install_fake_azure_exceptions(monkeypatch)

        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        error = azure_errors["HttpResponseError"]("Service unavailable")
        cast(Any, error).status_code = 503
        client = _KeyVaultClientDouble(side_effect=error)

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://debug-vault.vault.azure.net",
            mapping={"DEBUG_KEY": "debug-secret-name"},
        )

        with (
            patch(
                "elspeth.core.security.secret_loader._get_keyvault_client",
                return_value=client,
            ),
            pytest.raises(SecretLoadError) as exc_info,
        ):
            load_secrets_from_config(config)

        error_msg = str(exc_info.value)
        expected_host = ".".join(("debug-vault", "vault", "azure", "net"))
        assert expected_host in error_msg
        assert "debug-secret-name" in error_msg
        assert "DEBUG_KEY" in error_msg

    def test_redirect_uses_the_owned_operator_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        azure_errors = _install_fake_azure_exceptions(monkeypatch)
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
        failure = azure_errors["HttpResponseError"]("provider-controlled text")
        cast(Any, failure).status_code = 307
        client = _KeyVaultClientDouble(side_effect=failure)
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://debug-vault.vault.azure.net",
            mapping={"DEBUG_KEY": "debug-secret-name"},
        )

        with (
            patch("elspeth.core.security.secret_loader._get_keyvault_client", return_value=client),
            pytest.raises(SecretLoadError) as caught,
        ):
            load_secrets_from_config(config)

        assert str(caught.value) == CONFIGURED_ADDRESS_ERROR

    def test_missing_fingerprint_key_fails_before_keyvault_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Missing ELSPETH_FINGERPRINT_KEY causes SecretLoadError before any Key Vault call.

        P1-2026-02-05: Without fingerprint key, audit recording would fail later,
        leaving secret resolution events unrecorded. This test verifies we fail fast
        BEFORE making any Key Vault API calls.
        """
        # Ensure fingerprint key is NOT in environment
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)

        # Track whether Key Vault was called
        keyvault_called = False

        def track_keyvault_call(*args, **kwargs):
            nonlocal keyvault_called
            keyvault_called = True
            return _KeyVaultSecretDouble("should-not-reach-here")

        client = _KeyVaultClientDouble(side_effect=track_keyvault_call)

        # Config does NOT include ELSPETH_FINGERPRINT_KEY in mapping
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"MY_API_KEY": "my-api-key-secret"},
        )

        with (
            patch(
                "elspeth.core.security.secret_loader._get_keyvault_client",
                return_value=client,
            ),
            pytest.raises(SecretLoadError) as exc_info,
        ):
            load_secrets_from_config(config)

        # Verify error message is clear and actionable
        error_msg = str(exc_info.value)
        assert "ELSPETH_FINGERPRINT_KEY" in error_msg
        assert "required" in error_msg.lower()
        assert "audit trail" in error_msg.lower()

        # CRITICAL: Key Vault was never called - we failed BEFORE the fetch
        assert not keyvault_called, "Key Vault should NOT be called when fingerprint key is missing"

    def test_fingerprint_key_in_mapping_allows_keyvault_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When ELSPETH_FINGERPRINT_KEY is in mapping, secrets load normally.

        This tests the case where the fingerprint key itself is loaded from Key Vault.
        The key must be in the mapping, which means it will be loaded first.
        """
        # Force-register for cleanup: monkeypatch.delenv() is a no-op for
        # non-existent keys, so load_secrets_from_config()'s os.environ writes
        # would leak into subsequent tests.  setenv+delenv forces monkeypatch
        # to record the original state (absent) so teardown removes the key.
        for key in ("ELSPETH_FINGERPRINT_KEY", "MY_API_KEY"):
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)

        def mock_get_secret(name: str) -> _KeyVaultSecretDouble:
            if name == "elspeth-fingerprint-key":
                return _KeyVaultSecretDouble("fingerprint-key-from-vault")
            return _KeyVaultSecretDouble(f"value-for-{name}")

        client = _KeyVaultClientDouble(side_effect=mock_get_secret)

        # Config INCLUDES ELSPETH_FINGERPRINT_KEY in mapping
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={
                "ELSPETH_FINGERPRINT_KEY": "elspeth-fingerprint-key",
                "MY_API_KEY": "my-api-key-secret",
            },
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        # Both secrets loaded successfully
        assert len(resolutions) == 2
        assert os.environ["ELSPETH_FINGERPRINT_KEY"] == "fingerprint-key-from-vault"
        assert os.environ["MY_API_KEY"] == "value-for-my-api-key-secret"

    def test_fingerprint_key_loaded_regardless_of_mapping_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ELSPETH_FINGERPRINT_KEY in mapping works even when listed AFTER other secrets.

        Regression test: Previously, if ELSPETH_FINGERPRINT_KEY appeared after
        other secrets in the mapping, get_fingerprint_key() would fail because
        the Key Vault secret hadn't been injected into os.environ yet. The fix
        ensures ELSPETH_FINGERPRINT_KEY is always loaded first.
        """
        # Force-register for cleanup (see test above for rationale).
        for key in ("ELSPETH_FINGERPRINT_KEY", "MY_API_KEY"):
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)

        call_order: list[str] = []

        def mock_get_secret(name: str) -> _KeyVaultSecretDouble:
            call_order.append(name)
            if name == "elspeth-fingerprint-key":
                return _KeyVaultSecretDouble("fingerprint-key-from-vault")
            return _KeyVaultSecretDouble(f"value-for-{name}")

        client = _KeyVaultClientDouble(side_effect=mock_get_secret)

        # CRITICAL: ELSPETH_FINGERPRINT_KEY listed AFTER another secret
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={
                "MY_API_KEY": "my-api-key-secret",  # Listed first
                "ELSPETH_FINGERPRINT_KEY": "elspeth-fingerprint-key",  # Listed second
            },
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        # Both secrets loaded successfully
        assert len(resolutions) == 2
        assert os.environ["ELSPETH_FINGERPRINT_KEY"] == "fingerprint-key-from-vault"
        assert os.environ["MY_API_KEY"] == "value-for-my-api-key-secret"

        # CRITICAL: Fingerprint key was loaded FIRST despite mapping order
        assert call_order[0] == "elspeth-fingerprint-key"
        assert call_order[1] == "my-api-key-secret"

    def test_fingerprint_key_in_env_allows_keyvault_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When ELSPETH_FINGERPRINT_KEY is already in environment, secrets load normally."""
        # Set fingerprint key in environment
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "env-fingerprint-key")
        monkeypatch.delenv("MY_API_KEY", raising=False)

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("api-key-value"))

        # Config does NOT include ELSPETH_FINGERPRINT_KEY in mapping (it's in env)
        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"MY_API_KEY": "my-api-key-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        # Secret loaded successfully
        assert len(resolutions) == 1
        assert os.environ["MY_API_KEY"] == "api-key-value"
        # Fingerprint key unchanged
        assert os.environ["ELSPETH_FINGERPRINT_KEY"] == "env-fingerprint-key"

    def test_azure_sdk_not_installed_shows_helpful_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ImportError produces helpful installation guidance."""
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"KEY": "secret"},
        )

        with (
            patch(
                "elspeth.core.security.secret_loader._get_keyvault_client",
                side_effect=ImportError("No module named 'azure.keyvault.secrets'"),
            ),
            pytest.raises(SecretLoadError) as exc_info,
        ):
            load_secrets_from_config(config)

        error_msg = str(exc_info.value)
        assert "uv pip install" in error_msg or "azure" in error_msg.lower()


class TestEdgeCases:
    """Test edge cases: unicode, newlines, very long secrets."""

    def test_keyvault_secret_with_unicode_characters(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unicode characters in secrets are preserved correctly."""
        monkeypatch.delenv("UNICODE_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        unicode_value = "secret-with-\u00e9\u00e8\u00ea-unicode-\u4e2d\u6587-\u0420\u0443\u0441\u0441\u043a\u0438\u0439"

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble(unicode_value))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"UNICODE_KEY": "unicode-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        assert os.environ["UNICODE_KEY"] == unicode_value
        assert hasattr(resolutions[0], "fingerprint")
        assert resolutions[0].fingerprint  # non-empty

    def test_keyvault_secret_with_newlines(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Multiline secrets (e.g., private keys) are preserved correctly."""
        monkeypatch.delenv("MULTILINE_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        multiline_value = "first line of the value\nsecond line\n...\nlast line"

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble(multiline_value))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"MULTILINE_KEY": "private-key-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        assert os.environ["MULTILINE_KEY"] == multiline_value
        assert "\n" in os.environ["MULTILINE_KEY"]
        assert hasattr(resolutions[0], "fingerprint")
        assert resolutions[0].fingerprint  # non-empty

    def test_keyvault_very_long_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Very long secrets (25KB) are supported."""
        monkeypatch.delenv("LONG_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        # 25KB secret (Key Vault limit is 25KB)
        long_value = "x" * 25 * 1024

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble(long_value))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"LONG_KEY": "long-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions = load_secrets_from_config(config)

        assert os.environ["LONG_KEY"] == long_value
        assert hasattr(resolutions[0], "fingerprint")
        assert resolutions[0].fingerprint  # non-empty


class TestIdempotency:
    """Test idempotency and repeated calls."""

    def test_load_secrets_idempotent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Calling load_secrets_from_config twice is safe and produces same env result."""
        monkeypatch.delenv("IDEMPOTENT_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("idempotent-value"))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"IDEMPOTENT_KEY": "idem-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            # Call twice
            resolutions1 = load_secrets_from_config(config)
            resolutions2 = load_secrets_from_config(config)

        # Both calls should succeed
        assert len(resolutions1) == 1
        assert len(resolutions2) == 1

        # Environment should have the value
        assert os.environ["IDEMPOTENT_KEY"] == "idempotent-value"

        # Note: Each call creates a new KeyVaultSecretLoader instance, so Key Vault
        # is called twice. This is acceptable - the important thing is that the
        # environment ends up in the correct state regardless of how many times
        # load_secrets_from_config is called. Cross-call caching would require
        # a module-level loader singleton, which adds complexity without benefit.
        assert client.get_secret.call_count == 2

    def test_resolution_records_independent_per_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Each call returns its own resolution records (independent objects)."""
        monkeypatch.delenv("RECORD_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("consistent-value"))

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://test-vault.vault.azure.net",
            mapping={"RECORD_KEY": "record-secret"},
        )

        with patch(
            "elspeth.core.security.secret_loader._get_keyvault_client",
            return_value=client,
        ):
            resolutions1 = load_secrets_from_config(config)
            resolutions2 = load_secrets_from_config(config)

        # Both resolution lists are independent objects
        assert resolutions1 is not resolutions2

        # Both should have fingerprint (not plaintext)
        assert resolutions1[0].fingerprint
        assert resolutions2[0].fingerprint

        # Same secret produces same fingerprint across calls
        assert resolutions1[0].fingerprint == resolutions2[0].fingerprint

        # Both should have all required fields
        for res in [resolutions1[0], resolutions2[0]]:
            assert res.env_var_name
            assert isinstance(res.timestamp, float)
            assert isinstance(res.resolution_latency_ms, float)


class TestSecretLoadErrorException:
    """Test SecretLoadError exception class."""

    def test_secret_load_error_is_exception(self) -> None:
        """SecretLoadError is a proper exception."""
        error = SecretLoadError("Test error message")
        assert isinstance(error, Exception)
        assert str(error) == "Test error message"

    def test_secret_load_error_can_chain_cause(self) -> None:
        """SecretLoadError properly chains cause exceptions."""
        cause = ValueError("Original error")
        error = SecretLoadError("Wrapped error")
        error.__cause__ = cause

        assert error.__cause__ is cause


class TestCLILoadSettingsWithSecrets:
    """Test the _load_settings_with_secrets CLI helper function.

    This helper implements the three-phase loading pattern used by
    run, resume, and validate commands to ensure Key Vault secrets
    are available for Dynaconf ${VAR} resolution.
    """

    def test_load_settings_with_secrets_env_source(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """With source='env' (default), settings load without Key Vault calls."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        # Create minimal settings file (no secrets config = source='env')
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      schema:
        mode: observed
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
      schema:
        mode: observed

landscape: {}
""")

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with command_accesses("validate"):
            loaded = _load_settings_with_secrets(settings_file)

        assert loaded.settings.sources["primary"].plugin == "csv"

    def test_declared_landscape_environment_access_is_first_persisted_row(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        database_url = f"sqlite:///{tmp_path / 'audit.db'}"
        with LandscapeDB.from_url(database_url):
            pass
        monkeypatch.setenv("LANDSCAPE_ADDRESS", database_url)
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(
            """
sources:
  primary:
    plugin: csv
    on_success: default
    options:
      path: input.csv
      on_validation_failure: discard
      schema: {mode: observed}
sinks:
  default:
    plugin: json
    on_write_failure: discard
    options:
      path: output.jsonl
      schema: {mode: observed}
landscape:
  url: "${LANDSCAPE_ADDRESS}"
"""
        )

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with command_accesses("validate") as accesses:
            _load_settings_with_secrets(settings_file)

        assert accesses.occurrence_id is not None
        with LandscapeDB.from_url(database_url, create_tables=False) as db:
            rows = SecretUseRepository(db).get_for_occurrence(accesses.occurrence_id)
        assert [(row.env_var_name, row.source, row.outcome) for row in rows] == [
            ("LANDSCAPE_ADDRESS", "env", "success"),
        ]

    def test_ordinary_environment_expansion_does_not_invent_secret_access(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("INPUT_PATH", "input.csv")
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(
            f"""
sources:
  primary:
    plugin: csv
    on_success: default
    options:
      path: "${{INPUT_PATH}}"
      on_validation_failure: discard
      schema: {{mode: observed}}
sinks:
  default:
    plugin: json
    on_write_failure: discard
    options:
      path: output.jsonl
      schema: {{mode: observed}}
landscape:
  url: "sqlite:///{tmp_path / "audit.db"}"
"""
        )

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with command_accesses("validate"):
            loaded = _load_settings_with_secrets(settings_file)

        assert loaded.settings.sources["primary"].options["path"] == "input.csv"

    def test_load_settings_with_secrets_keyvault_injects_env_vars(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """With source='keyvault', secrets are injected before ${VAR} resolution."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        # Clean env to ensure we're testing the injection path
        monkeypatch.delenv("TEST_API_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(return_value=_KeyVaultSecretDouble("injected-key-value"))

        # Create settings file that uses ${TEST_API_KEY}
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets:
  source: keyvault
  vault_url: https://test-vault.vault.azure.net
  mapping:
    TEST_API_KEY: test-api-key-secret

sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      schema:
        mode: observed
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
      schema:
        mode: observed


# Use the secret in some config value
landscape: {}
""")

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with (
            patch(
                "elspeth.core.security.secret_loader._get_keyvault_client",
                return_value=client,
            ),
            command_accesses("validate"),
        ):
            loaded = _load_settings_with_secrets(settings_file)

        # Settings loaded successfully
        assert loaded.settings.sources["primary"].plugin == "csv"

        # Secret was injected into environment
        assert os.environ["TEST_API_KEY"] == "injected-key-value"

    def test_load_settings_with_secrets_raises_on_missing_secret(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """SecretLoadError raised when Key Vault secret doesn't exist."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        from elspeth.core.security.secret_loader import SecretNotFoundError

        monkeypatch.delenv("MISSING_KEY", raising=False)
        # P1-2026-02-05: Fingerprint key required for audit recording
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        client = _KeyVaultClientDouble(side_effect=SecretNotFoundError("missing-secret", "https://test-vault.vault.azure.net"))

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets:
  source: keyvault
  vault_url: https://test-vault.vault.azure.net
  mapping:
    MISSING_KEY: missing-secret

sources:
  primary:
    plugin: csv
    options:
      path: input.csv
      schema:
        mode: observed
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
      schema:
        mode: observed

landscape: {}
""")

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with (
            patch(
                "elspeth.core.security.secret_loader._get_keyvault_client",
                return_value=client,
            ),
            command_accesses("validate"),
            pytest.raises(SecretLoadError) as exc_info,
        ):
            _load_settings_with_secrets(settings_file)

        assert "missing-secret" in str(exc_info.value)
        assert "not found" in str(exc_info.value)

    def test_load_settings_with_secrets_rejects_non_mapping_root(self, tmp_path: Path) -> None:
        """Top-level YAML must be a mapping/object, not a list/scalar."""
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
- foo: bar
""")

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with command_accesses("validate"), pytest.raises(ValueError, match="Settings YAML root must be a mapping/object, got list"):
            _load_settings_with_secrets(settings_file)

    def test_load_settings_with_secrets_treats_null_section_as_empty_mapping(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """secrets: null should behave like an omitted secrets section."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets: null
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      schema:
        mode: observed
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
      schema:
        mode: observed

landscape: {}
""")

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with command_accesses("validate"):
            loaded = _load_settings_with_secrets(settings_file)

        assert loaded.settings.sources["primary"].plugin == "csv"

    def test_load_settings_with_secrets_rejects_non_mapping_secrets_section(self, tmp_path: Path) -> None:
        """Non-mapping secrets sections should raise ValueError, not raw TypeError."""
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text("""
secrets: []
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      schema:
        mode: observed
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
      schema:
        mode: observed

landscape: {}
""")

        from elspeth.cli import _load_settings_with_secrets
        from elspeth.core.security.command_accesses import command_accesses

        with command_accesses("validate"), pytest.raises(ValueError, match="'secrets' must be a mapping/object, got list"):
            _load_settings_with_secrets(settings_file)


class TestFingerprintValueErrorWrapping:
    """ValueError from fingerprint computation must be wrapped as SecretLoadError."""

    def test_valueerror_catch_present_in_secret_loading_loop(self) -> None:
        """Verify that ValueError is caught and re-raised as SecretLoadError in the loop.

        The function has complex Azure dependencies that are hard to mock in
        unit tests. This structural test verifies the except clause exists.
        """
        import ast
        from pathlib import Path

        import elspeth.core.security.config_secrets as mod

        source = Path(mod.__file__).read_text()
        tree = ast.parse(source)

        # Find all except handlers for ValueError in the module
        found_valueerror_handler = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ExceptHandler)
                and node.type is not None
                and isinstance(node.type, ast.Name)
                and node.type.id == "ValueError"
            ):
                # Check that the body raises SecretLoadError
                for stmt in ast.walk(node):
                    if (
                        isinstance(stmt, ast.Raise)
                        and stmt.exc is not None
                        and isinstance(stmt.exc, ast.Call)
                        and isinstance(stmt.exc.func, ast.Name)
                        and stmt.exc.func.id == "SecretLoadError"
                    ):
                        found_valueerror_handler = True

        assert found_valueerror_handler, (
            "load_secrets_from_config() must catch ValueError and re-raise as SecretLoadError "
            "to prevent bare exceptions from fingerprint key validation"
        )


class TestVaultUrlAllowlist:
    """Deployment-owned exact-URL allowlist for keyvault vault_url (elspeth-7572facbc6).

    The allowlist is provisioned outside pipeline YAML via the
    ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS env var. When set, the configured
    vault_url must match one of the listed URLs exactly — closing the
    cross-tenant token-capture vector the built-in Azure suffix check cannot.
    When unset, the suffix check enforced at SecretsConfig construction is the
    floor.
    """

    _ENV = "ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS"

    def test_permits_exact_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.security.config_secrets import _enforce_vault_url_allowlist

        monkeypatch.setenv(self._ENV, "https://approved.vault.azure.net")
        _enforce_vault_url_allowlist("https://approved.vault.azure.net")  # no raise

    def test_rejects_non_matching_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.security.config_secrets import _enforce_vault_url_allowlist

        monkeypatch.setenv(self._ENV, "https://approved.vault.azure.net")
        with pytest.raises(SecretLoadError, match="allowlist"):
            _enforce_vault_url_allowlist("https://different.vault.azure.net")

    def test_noop_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.security.config_secrets import _enforce_vault_url_allowlist

        monkeypatch.delenv(self._ENV, raising=False)
        _enforce_vault_url_allowlist("https://anything.vault.azure.net")  # no raise

    def test_matches_one_of_several_entries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.security.config_secrets import _enforce_vault_url_allowlist

        monkeypatch.setenv(self._ENV, "https://a.vault.azure.net, https://b.vault.azure.net")
        _enforce_vault_url_allowlist("https://b.vault.azure.net")  # no raise

    def test_normalizes_trailing_slash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.security.config_secrets import _enforce_vault_url_allowlist

        # Allowlist entry has a trailing slash; the configured URL does not
        # (SecretsConfig already strips it). They must still match.
        monkeypatch.setenv(self._ENV, "https://approved.vault.azure.net/")
        _enforce_vault_url_allowlist("https://approved.vault.azure.net")  # no raise

    def test_rejects_control_characters_before_exact_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.security.config_secrets import _enforce_vault_url_allowlist

        monkeypatch.setenv(self._ENV, "https://approved.vault.azure.net")
        with pytest.raises(SecretLoadError, match="control"):
            _enforce_vault_url_allowlist("https://approved.vault.az\ture.net")

    def test_load_secrets_rejects_url_outside_allowlist_before_any_io(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The gate fires before the fingerprint preflight and all Key Vault I/O."""
        monkeypatch.setenv(self._ENV, "https://approved.vault.azure.net")
        # Deliberately omit ELSPETH_FINGERPRINT_KEY: the allowlist gate must
        # reject first, proving it precedes the preflight and any KV I/O.
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)

        config = SecretsConfig(
            source="keyvault",
            vault_url="https://different.vault.azure.net",
            mapping={"MY_API_KEY": "my-api-key-secret"},
        )
        with pytest.raises(SecretLoadError, match="allowlist"):
            load_secrets_from_config(config)
