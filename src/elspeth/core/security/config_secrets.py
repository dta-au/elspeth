"""Config-based secret loading from Azure Key Vault.

This module loads secrets specified in pipeline configuration and injects
them into environment variables before config resolution.

IMPORTANT: This module reuses the existing KeyVaultSecretLoader from
secret_loader.py to avoid code duplication and maintain consistent caching.

Each access is begun through its supplied recorder and settled with a closed
outcome. Fingerprinting happens immediately after each secret is loaded;
plaintext values never leave this module.

Usage:
    from elspeth.core.config import SecretsConfig
    from elspeth.core.security.config_secrets import load_secrets_from_config

    config = SecretsConfig(
        source="keyvault",
        vault_url="https://my-vault.vault.azure.net",
        mapping={"AZURE_OPENAI_KEY": "azure-openai-key"},
    )
    load_secrets_from_config(config, recorder=recorder)
    # Now os.environ["AZURE_OPENAI_KEY"] contains the secret value
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Literal

from elspeth.contracts.audit import BootstrapSecretAccess, SecretDeclaration

if TYPE_CHECKING:
    from elspeth.core.config import SecretsConfig
    from elspeth.core.security.command_accesses import CommandSecretAccesses
    from elspeth.core.security.secret_audit import SecretAccessRecorder


def load_bootstrap_secret(config: SecretsConfig, env_var_name: str) -> BootstrapSecretAccess:
    """Read a secret needed to open Landscape; its audit row is written first after open."""
    if config.source != "keyvault" or env_var_name not in config.mapping:
        value = os.environ.get(env_var_name)
        return BootstrapSecretAccess(
            declaration=SecretDeclaration(env_var_name=env_var_name, source="env"),
            value=value if value else None,
        )

    assert config.vault_url is not None
    _enforce_vault_url_allowlist(config.vault_url)
    fingerprint_key = os.environ.get("ELSPETH_FINGERPRINT_KEY")
    if fingerprint_key is None or not fingerprint_key:
        raise SecretLoadError("ELSPETH_FINGERPRINT_KEY is required before loading a Key Vault secret")
    from elspeth.core.security.secret_loader import KeyVaultSecretLoader, SecretNotFoundError

    secret_name = config.mapping[env_var_name]
    declaration = SecretDeclaration(
        env_var_name=env_var_name,
        source="keyvault",
        vault_url=config.vault_url,
        secret_name=secret_name,
    )
    try:
        value, _reference = KeyVaultSecretLoader(vault_url=config.vault_url).get_secret(secret_name)
    except SecretNotFoundError:
        return BootstrapSecretAccess(declaration=declaration, value=None)
    rendered = str(value)
    from elspeth.contracts.security import secret_fingerprint

    fingerprint = secret_fingerprint(rendered, key=fingerprint_key.encode())
    os.environ[env_var_name] = rendered
    return BootstrapSecretAccess(declaration=declaration, value=rendered, fingerprint=fingerprint)


class SecretLoadError(Exception):
    """Raised when secret loading fails.

    This error indicates a configuration or infrastructure problem that
    prevents the pipeline from starting. The error message includes
    debugging information (vault URL, secret name, env var name).
    """

    pass


_KEYVAULT_ALLOWLIST_ENV_VAR = "ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS"
"""Env var naming the deployment-owned exact-URL Key Vault allowlist.

Provisioned by the deployment (never pipeline YAML) per the one-instance-per-org
model. Comma- or whitespace-separated exact vault URLs. See
``_enforce_vault_url_allowlist``.
"""


def _contains_control_character(value: str) -> bool:
    return any(ord(char) < 0x20 or char == "\x7f" for char in value)


def _enforce_vault_url_allowlist(vault_url: str) -> None:
    """Enforce the optional deployment-owned exact-URL Key Vault allowlist.

    ``SecretsConfig`` already restricts ``vault_url`` to an approved Azure Key
    Vault host suffix at construction time (the always-on floor). A deployment
    that wants to pin to specific vaults sets ``ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS``
    (outside pipeline YAML); when set, ``vault_url`` must match one of the listed
    URLs exactly, so the server signs in only to vaults that its operator named.

    When the env var is unset or empty this is a no-op: the suffix floor governs.

    Args:
        vault_url: The configured (already suffix-validated, trailing-slash
            normalised) Key Vault URL.

    Raises:
        SecretLoadError: If an allowlist is provisioned and ``vault_url`` is not
            in it. Raised before any Key Vault I/O.
    """
    if _contains_control_character(vault_url):
        raise SecretLoadError("vault_url must not contain control characters")

    if _KEYVAULT_ALLOWLIST_ENV_VAR not in os.environ:
        return
    raw = os.environ[_KEYVAULT_ALLOWLIST_ENV_VAR]
    allowed = {entry.rstrip("/") for entry in raw.replace(",", " ").split() if entry.strip()}
    if not allowed:
        return
    if vault_url.rstrip("/") not in allowed:
        raise SecretLoadError(
            f"vault_url {vault_url!r} is not in the deployment Key Vault allowlist "
            f"({_KEYVAULT_ALLOWLIST_ENV_VAR}). Approved vault URLs: {sorted(allowed)}."
        )


_AzureSecretErrorKind = Literal["auth", "request"]


def _classify_azure_secret_error(exc: Exception) -> _AzureSecretErrorKind | None:
    """Classify Azure SDK errors without making Azure an eager dependency."""
    try:
        from azure.core.exceptions import ClientAuthenticationError, HttpResponseError, ServiceRequestError
    except ImportError:
        return None

    if isinstance(exc, ClientAuthenticationError):
        return "auth"
    if isinstance(exc, (HttpResponseError, ServiceRequestError)):
        return "request"
    return None


def _read_environment_secret(recorder: SecretAccessRecorder | CommandSecretAccesses, name: str) -> str | None:
    attempt = recorder.begin(SecretDeclaration(env_var_name=name, source="env"))
    value = os.environ.get(name)
    if value is None or value == "":
        attempt.failure("not_found", source="env")
        return None
    attempt.success(source="env")
    return value


def load_secrets_from_config(
    config: SecretsConfig,
    *,
    recorder: SecretAccessRecorder | CommandSecretAccesses,
    skip_env_vars: frozenset[str] = frozenset(),
) -> None:
    """Load secrets from configured source and inject into environment.

    When source is 'env', this function does nothing (secrets come from
    environment variables as usual).

    When source is 'keyvault', all mapped secrets are loaded from Azure
    Key Vault and injected into os.environ, overriding any existing values.
    Each secret is fingerprinted immediately after loading — plaintext values
    never leave this function.

    Args:
        config: SecretsConfig specifying source and mapping

    Raises:
        SecretLoadError: If any secret cannot be loaded (fail fast)
    """
    if config.source == "env":
        # Nothing to do - secrets are already in environment
        return

    # source == "keyvault"
    # Security gate (elspeth-7572facbc6): enforce the deployment-owned exact-URL
    # allowlist BEFORE the fingerprint preflight and any Key Vault I/O, so a
    # disallowed endpoint never reaches a DefaultAzureCredential-backed client.
    assert config.vault_url is not None, "vault_url required when source=keyvault"
    _enforce_vault_url_allowlist(config.vault_url)

    # Preflight check for the fingerprint key before any Key Vault calls keeps
    # provider access and its audit outcome under the same admitted key.
    fingerprint_key_value = None
    if "ELSPETH_FINGERPRINT_KEY" in skip_env_vars or "ELSPETH_FINGERPRINT_KEY" not in config.mapping:
        fingerprint_key_value = _read_environment_secret(recorder, "ELSPETH_FINGERPRINT_KEY")
    fingerprint_key_available = fingerprint_key_value is not None or "ELSPETH_FINGERPRINT_KEY" in config.mapping
    if not fingerprint_key_available:
        raise SecretLoadError(
            "ELSPETH_FINGERPRINT_KEY is required when loading secrets from Key Vault.\n"
            "The fingerprint key is used to compute keyed fingerprints of secrets for the audit trail.\n"
            "Fix by either:\n"
            "  1. Set ELSPETH_FINGERPRINT_KEY environment variable, or\n"
            "  2. Add ELSPETH_FINGERPRINT_KEY to your secrets mapping to load from Key Vault:\n"
            "     secrets:\n"
            "       source: keyvault\n"
            "       vault_url: https://my-vault.vault.azure.net\n"
            "       mapping:\n"
            "         ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key\n"
            "         # ... other secrets"
        )

    from elspeth.core.security.secret_loader import (
        KeyVaultSecretLoader,
        SecretNotFoundError,
    )

    # Create loader (has built-in caching).
    # Note: KeyVaultSecretLoader uses lazy client initialization — the constructor
    # does no network I/O. Azure exceptions (auth, HTTP, network) are only raised
    # during get_secret() calls, where they're caught in the loop below.
    # (vault_url is asserted non-None above, at the allowlist gate.)
    loader = KeyVaultSecretLoader(vault_url=config.vault_url)

    # Load each mapped secret, fingerprint immediately, collect resolution records.
    # Plaintext values are fingerprinted and discarded within this loop iteration —
    # they never accumulate in the resolutions list.
    from elspeth.contracts.security import secret_fingerprint

    # Fingerprint key is available after loading ELSPETH_FINGERPRINT_KEY
    # (either from env or from Key Vault earlier in this loop).
    # Defer key acquisition until the first non-fingerprint-key secret.
    fingerprint_key: bytes | None = None if fingerprint_key_value is None else fingerprint_key_value.encode()

    # Ensure ELSPETH_FINGERPRINT_KEY is loaded first when present in mapping.
    # Without this, a mapping where ELSPETH_FINGERPRINT_KEY appears after other
    # secrets would fail: get_fingerprint_key() reads os.environ, but the Key Vault
    # secret hasn't been injected yet. User YAML ordering must not cause failures.
    _FP_KEY = "ELSPETH_FINGERPRINT_KEY"
    ordered_mapping: list[tuple[str, str]] = []
    if _FP_KEY in config.mapping:
        ordered_mapping.append((_FP_KEY, config.mapping[_FP_KEY]))
    for env_var_name, keyvault_secret_name in config.mapping.items():
        if env_var_name != _FP_KEY and env_var_name not in skip_env_vars:
            ordered_mapping.append((env_var_name, keyvault_secret_name))
    if _FP_KEY in skip_env_vars:
        ordered_mapping = [item for item in ordered_mapping if item[0] != _FP_KEY]

    # Phase 1: Fetch all secrets and compute fingerprints WITHOUT mutating os.environ.
    # This ensures that a failure partway through does not leave partial state.
    pending_env: list[tuple[str, str]] = []  # (env_var_name, secret_value)

    for env_var_name, keyvault_secret_name in ordered_mapping:
        declaration = SecretDeclaration(
            env_var_name=env_var_name,
            source="keyvault",
            vault_url=config.vault_url,
            secret_name=keyvault_secret_name,
        )
        attempt = recorder.begin(declaration)
        from elspeth.core.security.command_accesses import CommandSecretAccesses

        if isinstance(recorder, CommandSecretAccesses):
            from elspeth.core.security.secret_audit import record_secret_access_begin_without_landscape

            record_secret_access_begin_without_landscape(
                declaration,
                occurrence_kind=recorder.activity.occurrence_kind,
            )
        try:
            secret_value, _ref = loader.get_secret(keyvault_secret_name)

            # Stage the env var for atomic application later
            pending_env.append((env_var_name, str(secret_value)))

            # Compute fingerprint immediately — plaintext never leaves this function.
            # Acquire fingerprint key lazily (it may have just been loaded above).
            # For ELSPETH_FINGERPRINT_KEY itself, we need to use the just-fetched value
            # since it's not in os.environ yet.
            if fingerprint_key is None:
                if env_var_name == _FP_KEY:
                    fingerprint_key = str(secret_value).encode()
                else:
                    if fingerprint_key_value is None:
                        raise ValueError("fingerprint key is unavailable")
                    fingerprint_key = fingerprint_key_value.encode()
            fp = secret_fingerprint(str(secret_value), key=fingerprint_key)
        except SecretNotFoundError as e:
            attempt.failure("not_found", source="keyvault")
            # P0-2: Catch specific exception for missing secrets
            raise SecretLoadError(
                f"Secret '{keyvault_secret_name}' not found in Key Vault ({config.vault_url})\n"
                f"Mapped from: {env_var_name}\n"
                f"Verify the secret exists: az keyvault secret show --vault-name <vault> --name {keyvault_secret_name}"
            ) from e
        except ImportError as e:
            attempt.failure("invalid_response", source="keyvault")
            # Azure SDK not installed
            raise SecretLoadError("Azure Key Vault packages not installed. Install with: uv pip install 'elspeth[azure]'") from e
        except ValueError as e:
            attempt.failure("invalid_response", source="keyvault")
            raise SecretLoadError(
                f"Fingerprint computation failed for secret '{keyvault_secret_name}' "
                f"(env var: {env_var_name})\n"
                f"Check ELSPETH_FINGERPRINT_KEY is set and non-empty.\n"
                f"Error: {e}"
            ) from e
        except Exception as e:
            azure_error_kind = _classify_azure_secret_error(e)
            if azure_error_kind == "auth":
                attempt.failure("access_refused", source="keyvault")
                raise SecretLoadError(
                    f"Failed to authenticate to Key Vault ({config.vault_url})\n"
                    f"DefaultAzureCredential could not find valid credentials.\n"
                    f"Ensure Managed Identity, Azure CLI login, or service principal env vars are configured.\n"
                    f"Error: {e}"
                ) from e
            if azure_error_kind == "request":
                attempt.failure("transport_error", source="keyvault")
                raise SecretLoadError(
                    f"Failed to load secret '{keyvault_secret_name}' from Key Vault ({config.vault_url})\n"
                    f"Mapped from: {env_var_name}\n"
                    f"Error: {e}"
                ) from e
            attempt.failure("invalid_response", source="keyvault")
            raise
        except BaseException:
            attempt.failure("invalid_response", source="keyvault")
            raise
        attempt.success(source="keyvault", fingerprint=fp)

    # Phase 2: All secrets fetched successfully — apply to os.environ atomically.
    for env_var_name, secret_value in pending_env:
        os.environ[env_var_name] = secret_value
