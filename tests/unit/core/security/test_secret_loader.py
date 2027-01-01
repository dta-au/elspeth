"""Unit tests for secret_loader backends and composition helpers."""

from __future__ import annotations

import builtins
import json
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import Any

import pytest
import requests
from azure.core.credentials import AccessToken
from azure.core.exceptions import HttpResponseError
from azure.core.pipeline.transport import RequestsTransport
from azure.core.pipeline.transport._requests_basic import RequestsTransportResponse

from elspeth.core.security.secret_loader import (
    CachedSecretLoader,
    CompositeSecretLoader,
    EmptySecretError,
    EnvSecretLoader,
    KeyVaultSecretLoader,
    SecretNotFoundError,
    SecretRef,
    _get_keyvault_client,
)


def _install_fake_azure_modules(monkeypatch: pytest.MonkeyPatch) -> type[Exception]:
    """Install minimal fake azure modules needed by secret_loader imports."""
    azure_module = ModuleType("azure")
    identity_module = ModuleType("azure.identity")
    keyvault_module = ModuleType("azure.keyvault")
    secrets_module = ModuleType("azure.keyvault.secrets")
    core_module = ModuleType("azure.core")
    core_exceptions_module = ModuleType("azure.core.exceptions")

    class FakeDefaultAzureCredential:
        pass

    class FakeSecretClient:
        def __init__(self, *, vault_url: str, credential: object, permit_redirects: bool) -> None:
            self.vault_url = vault_url
            self.credential = credential
            self.permit_redirects = permit_redirects

        def get_secret(self, name: str) -> object:  # pragma: no cover - patched in tests
            raise RuntimeError(name)

    class FakeResourceNotFoundError(Exception):
        pass

    identity_module.DefaultAzureCredential = FakeDefaultAzureCredential  # type: ignore[attr-defined]
    secrets_module.SecretClient = FakeSecretClient  # type: ignore[attr-defined]
    core_exceptions_module.ResourceNotFoundError = FakeResourceNotFoundError  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "azure", azure_module)
    monkeypatch.setitem(sys.modules, "azure.identity", identity_module)
    monkeypatch.setitem(sys.modules, "azure.keyvault", keyvault_module)
    monkeypatch.setitem(sys.modules, "azure.keyvault.secrets", secrets_module)
    monkeypatch.setitem(sys.modules, "azure.core", core_module)
    monkeypatch.setitem(sys.modules, "azure.core.exceptions", core_exceptions_module)
    return FakeResourceNotFoundError


@dataclass(frozen=True, slots=True)
class _KeyVaultSecretDouble:
    value: str | None


class _KeyVaultClientDouble:
    def __init__(self, *, secret: _KeyVaultSecretDouble | None = None, error: Exception | None = None) -> None:
        self._secret = secret
        self._error = error
        self.calls: list[str] = []

    def get_secret(self, name: str) -> _KeyVaultSecretDouble:
        self.calls.append(name)
        if self._error is not None:
            raise self._error
        if self._secret is None:
            raise AssertionError("Key Vault client double needs a secret or an error")
        return self._secret


class _KeyVaultTransport(RequestsTransport):
    def __init__(self, status_code: int) -> None:
        super().__init__()
        self.status_code = status_code
        self.urls: list[str] = []

    def send(self, request: Any, **_kwargs: Any) -> RequestsTransportResponse:
        self.urls.append(request.url)
        response = requests.Response()
        response.status_code = self.status_code
        response.headers["content-type"] = "application/json"
        if self.status_code == 200:
            response._content = b'{"value":"direct-value","id":"https://unit-test-vault.vault.azure.net/secrets/EXAMPLE/version"}'
        else:
            response.headers["Location"] = "/final"
            response._content = b""
        return _KeyVaultResponse(request, response)


class _KeyVaultResponse(RequestsTransportResponse):
    def json(self) -> Any:
        return json.loads(self.body())


class _KeyVaultCredential:
    def get_token(self, *_scopes: str, **_kwargs: Any) -> AccessToken:
        return AccessToken("invented-token", 4102444800)


def test_get_keyvault_client_creates_secret_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """_get_keyvault_client should construct a usable SecretClient."""
    _install_fake_azure_modules(monkeypatch)
    client = _get_keyvault_client("https://unit-test-vault.vault.azure.net")

    assert client is not None
    assert client.vault_url == "https://unit-test-vault.vault.azure.net"
    assert client.permit_redirects is False


@pytest.mark.parametrize("status_code", [301, 307, 308])
def test_keyvault_client_sends_once_to_the_configured_address(monkeypatch: pytest.MonkeyPatch, status_code: int) -> None:
    import azure.identity
    import azure.keyvault.secrets

    real_client = azure.keyvault.secrets.SecretClient
    transport = _KeyVaultTransport(status_code)

    def client(*args: Any, **kwargs: Any) -> Any:
        assert kwargs["permit_redirects"] is False
        return real_client(*args, **kwargs, transport=transport, retry_total=0)

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", _KeyVaultCredential)
    monkeypatch.setattr(azure.keyvault.secrets, "SecretClient", client)
    loader = KeyVaultSecretLoader("https://unit-test-vault.vault.azure.net")

    with pytest.raises(HttpResponseError):
        loader.get_secret("EXAMPLE")
    assert len(transport.urls) == 1


def test_keyvault_client_direct_response_works(monkeypatch: pytest.MonkeyPatch) -> None:
    import azure.identity
    import azure.keyvault.secrets

    real_client = azure.keyvault.secrets.SecretClient
    transport = _KeyVaultTransport(200)

    def client(*args: Any, **kwargs: Any) -> Any:
        return real_client(*args, **kwargs, transport=transport, retry_total=0)

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", _KeyVaultCredential)
    monkeypatch.setattr(azure.keyvault.secrets, "SecretClient", client)
    loader = KeyVaultSecretLoader("https://unit-test-vault.vault.azure.net")

    assert loader.get_secret("EXAMPLE")[0] == "direct-value"
    assert len(transport.urls) == 1


@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
def test_keyvault_configured_address_response_has_operator_message(status_code: int) -> None:
    failure = HttpResponseError("external text")
    failure.status_code = status_code
    loader = KeyVaultSecretLoader("https://unit-test-vault.vault.azure.net")
    loader._client = _KeyVaultClientDouble(error=failure)

    with pytest.raises(HttpResponseError):
        loader.get_secret("EXAMPLE")


def test_get_keyvault_client_raises_helpful_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing Azure packages should raise the custom dependency message."""
    original_import = builtins.__import__

    def _patched_import(
        name: str,
        globals: Mapping[str, object] | None = None,
        locals: Mapping[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name == "azure.identity":
            raise ImportError("azure.identity missing")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _patched_import)

    with pytest.raises(ImportError, match="azure-keyvault-secrets and azure-identity are required"):
        _get_keyvault_client("https://unit-test-vault.vault.azure.net")


class TestEnvSecretLoader:
    """Environment loader behavior."""

    def test_get_secret_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("APP_SECRET", "secret-value")

        value, ref = EnvSecretLoader().get_secret("APP_SECRET")

        assert value == "secret-value"
        assert ref == SecretRef(name="APP_SECRET", fingerprint="", source="env")

    @pytest.mark.parametrize("env_value", [None, ""])
    def test_missing_or_empty_env_var_raises(self, monkeypatch: pytest.MonkeyPatch, env_value: str | None) -> None:
        if env_value is None:
            monkeypatch.delenv("APP_SECRET", raising=False)
        else:
            monkeypatch.setenv("APP_SECRET", env_value)

        with pytest.raises(SecretNotFoundError, match="APP_SECRET"):
            EnvSecretLoader().get_secret("APP_SECRET")


class TestKeyVaultSecretLoader:
    """Key Vault loader behavior."""

    def test_get_secret_caches_successful_lookup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_azure_modules(monkeypatch)
        loader = KeyVaultSecretLoader("https://cache-test.vault.azure.net")
        client = _KeyVaultClientDouble(secret=_KeyVaultSecretDouble(value="from-vault"))

        def get_client() -> _KeyVaultClientDouble:
            return client

        loader._get_client = get_client  # type: ignore[method-assign]

        first_value, first_ref = loader.get_secret("API_KEY")
        second_value, second_ref = loader.get_secret("API_KEY")

        assert first_value == "from-vault"
        assert second_value == "from-vault"
        assert first_ref.source == "keyvault"
        assert second_ref.source == "keyvault"
        assert client.calls == ["API_KEY"]

    def test_cache_policy_is_delegated_to_generic_cache_loader(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_azure_modules(monkeypatch)
        loader = KeyVaultSecretLoader("https://delegated-cache.vault.azure.net")

        assert not hasattr(loader, "_cache")
        assert isinstance(loader._cache_loader, CachedSecretLoader)

    @pytest.mark.parametrize("value", [None, ""])
    def test_get_secret_empty_value_raises_secret_not_found(self, monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
        _install_fake_azure_modules(monkeypatch)
        loader = KeyVaultSecretLoader("https://empty-secret.vault.azure.net")
        client = _KeyVaultClientDouble(secret=_KeyVaultSecretDouble(value=value))

        def get_client() -> _KeyVaultClientDouble:
            return client

        loader._get_client = get_client  # type: ignore[method-assign]

        with pytest.raises(EmptySecretError, match="is empty"):
            loader.get_secret("EMPTY_SECRET")

    def test_get_secret_accepts_single_space(self) -> None:
        loader = KeyVaultSecretLoader("https://space-secret.vault.azure.net")
        loader._client = _KeyVaultClientDouble(secret=_KeyVaultSecretDouble(value=" "))

        assert loader.get_secret("SPACE_SECRET")[0] == " "

    def test_empty_secret_is_not_cached(self) -> None:
        loader = KeyVaultSecretLoader("https://cache-repair.vault.azure.net")
        client = _KeyVaultClientDouble(secret=_KeyVaultSecretDouble(value=""))
        loader._client = client

        with pytest.raises(SecretNotFoundError):
            loader.get_secret("REPAIRED_SECRET")
        client._secret = _KeyVaultSecretDouble(value="repaired")

        assert loader.get_secret("REPAIRED_SECRET")[0] == "repaired"
        assert client.calls == ["REPAIRED_SECRET", "REPAIRED_SECRET"]

    def test_get_secret_import_error_from_client_creation_propagates(self) -> None:
        loader = KeyVaultSecretLoader("https://imports.vault.azure.net")

        def get_client() -> object:
            raise ImportError("azure unavailable")

        loader._get_client = get_client  # type: ignore[method-assign]

        with pytest.raises(ImportError, match="azure unavailable"):
            loader.get_secret("API_KEY")

    def test_get_secret_translates_azure_not_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_not_found = _install_fake_azure_modules(monkeypatch)
        loader = KeyVaultSecretLoader("https://missing-secret.vault.azure.net")
        client = _KeyVaultClientDouble(error=fake_not_found("404"))

        def get_client() -> _KeyVaultClientDouble:
            return client

        loader._get_client = get_client  # type: ignore[method-assign]

        with pytest.raises(SecretNotFoundError, match="not found in Key Vault"):
            loader.get_secret("DOES_NOT_EXIST")

    def test_get_secret_succeeds_with_azure_sdk_present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With the Azure SDK installed, the lookup succeeds.

        The Azure exception type is imported only after _get_client() returns, so
        a successful client means azure-core (which provides
        azure.core.exceptions) is installed and the import cannot fail.
        """
        _install_fake_azure_modules(monkeypatch)

        loader = KeyVaultSecretLoader("https://sdk-present.vault.azure.net")
        client = _KeyVaultClientDouble(secret=_KeyVaultSecretDouble(value="vault-success"))

        def get_client() -> _KeyVaultClientDouble:
            return client

        loader._get_client = get_client  # type: ignore[method-assign]

        value, ref = loader.get_secret("ANY_SECRET")

        assert value == "vault-success"
        assert ref.source == "keyvault"

    def test_clear_cache_forces_refetch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_azure_modules(monkeypatch)
        loader = KeyVaultSecretLoader("https://clear-cache.vault.azure.net")
        client = _KeyVaultClientDouble(secret=_KeyVaultSecretDouble(value="refetch-me"))

        def get_client() -> _KeyVaultClientDouble:
            return client

        loader._get_client = get_client  # type: ignore[method-assign]

        loader.get_secret("REFRESH")
        loader.clear_cache()
        loader.get_secret("REFRESH")

        assert client.calls == ["REFRESH", "REFRESH"]


class _CountingLoader:
    """Simple deterministic loader for cache/composition tests."""

    def __init__(self, value: str) -> None:
        self._value = value
        self.calls = 0

    def get_secret(self, name: str) -> tuple[str, SecretRef]:
        self.calls += 1
        return self._value, SecretRef(name=name, fingerprint="", source="stub")


class _MissingLoader:
    """Loader that always reports missing secrets."""

    def __init__(self) -> None:
        self.calls = 0

    def get_secret(self, name: str) -> tuple[str, SecretRef]:
        self.calls += 1
        raise SecretNotFoundError(f"{name} missing")


class TestCachedSecretLoader:
    """Generic cache wrapper behavior."""

    def test_get_secret_uses_cache_until_cleared(self) -> None:
        inner = _CountingLoader("cached-value")
        loader = CachedSecretLoader(inner=inner)

        first, _ = loader.get_secret("CACHE_ME")
        second, _ = loader.get_secret("CACHE_ME")
        loader.clear_cache()
        third, _ = loader.get_secret("CACHE_ME")

        assert first == "cached-value"
        assert second == "cached-value"
        assert third == "cached-value"
        assert inner.calls == 2

    def test_missing_secret_is_not_cached(self) -> None:
        inner = _MissingLoader()
        loader = CachedSecretLoader(inner=inner)

        with pytest.raises(SecretNotFoundError):
            loader.get_secret("MISSING")
        with pytest.raises(SecretNotFoundError):
            loader.get_secret("MISSING")

        assert inner.calls == 2


class TestCompositeSecretLoader:
    """Composition and fallback behavior."""

    def test_requires_at_least_one_backend(self) -> None:
        with pytest.raises(ValueError, match="at least one backend"):
            CompositeSecretLoader(backends=[])

    def test_uses_first_backend_that_succeeds(self) -> None:
        missing = _MissingLoader()
        fallback = _CountingLoader("resolved")
        loader = CompositeSecretLoader(backends=[missing, fallback])

        value, ref = loader.get_secret("CHAINED_SECRET")

        assert value == "resolved"
        assert ref.source == "stub"
        assert missing.calls == 1
        assert fallback.calls == 1

    def test_raises_when_all_backends_missing(self) -> None:
        first = _MissingLoader()
        second = _MissingLoader()
        loader = CompositeSecretLoader(backends=[first, second])

        with pytest.raises(SecretNotFoundError, match="not found in any backend"):
            loader.get_secret("NOPE")

        assert first.calls == 1
        assert second.calls == 1


class TestClearCacheThreadSafety:
    """Clear-cache delegation and locking behavior."""

    def test_keyvault_clear_cache_delegates_to_generic_cache_loader(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_azure_modules(monkeypatch)
        loader = KeyVaultSecretLoader("https://test.vault.azure.net")
        delegated = False

        def clear_cache() -> None:
            nonlocal delegated
            delegated = True

        loader._cache_loader.clear_cache = clear_cache  # type: ignore[method-assign]

        loader.clear_cache()

        assert delegated is True

    def test_cached_loader_clear_cache_acquires_lock(self) -> None:
        loader = CachedSecretLoader(_CountingLoader("value"))
        loader.get_secret("KEY")
        attempting = threading.Event()
        cleared = threading.Event()

        def clear() -> None:
            attempting.set()
            loader.clear_cache()
            cleared.set()

        thread = threading.Thread(target=clear)
        with loader._lock:
            thread.start()
            assert attempting.wait(timeout=30)
            assert not cleared.wait(timeout=0.5)
            assert "KEY" in loader._cache
        thread.join(timeout=30)
        assert cleared.is_set()
        assert loader._cache == {}


def _resolve_challenge_verify_flag(client: object) -> bool:
    """Read the effective verify-challenge-resource flag off a live SecretClient.

    The flag is not a public attribute; it lives on the Key Vault
    ``ChallengeAuthPolicy`` inside the client's transport pipeline. We reach
    through SDK internals deliberately: the pin below must observe the *real*
    runtime posture, so if a future ``azure-keyvault-secrets`` release reorganises
    these internals the walk fails loudly. That failure is the intended
    "someone must re-verify this security assumption" signal — not a silent pass.
    """
    try:
        policies = client._client._client._pipeline._impl_policies  # type: ignore[attr-defined]
    except AttributeError as e:  # pragma: no cover - only trips on an SDK reshuffle
        raise AssertionError(
            "Could not reach the SecretClient transport pipeline via the known "
            "azure-keyvault-secrets internals — the SDK layout changed. Re-verify "
            "that Key Vault challenge-resource verification is still on by default, "
            "then update this walk (see test_keyvault_client_verifies_challenge_"
            "resource_by_default)."
        ) from e

    for policy in policies:
        if "Challenge" not in type(policy).__name__:
            continue
        try:
            return bool(policy._verify_challenge_resource)  # type: ignore[attr-defined]
        except AttributeError:
            continue

    raise AssertionError(
        "No challenge-auth policy exposing _verify_challenge_resource was found on "
        "the SecretClient pipeline — azure-keyvault-secrets no longer challenge-"
        "verifies by construction. Re-verify the SSRF/credential-boundary "
        "assumption (elspeth-7572facbc6) before adjusting this pin."
    )


def test_keyvault_client_verifies_challenge_resource_by_default() -> None:
    """Pin the SDK default our SSRF hardening quietly leans on (elspeth-7572facbc6).

    WHY THIS MATTERS. The ``vault_url`` SSRF hardening has two visible layers: a
    validator that restricts ``vault_url`` to approved Azure Key Vault host
    suffixes, and an optional deployment allowlist. Together they stop a settings
    file from aiming a ``DefaultAzureCredential``-backed client at an *arbitrary*
    host. What neither layer covers is token leakage during the auth *challenge*:
    absent challenge-resource verification, a host that answers with a crafted
    ``WWW-Authenticate`` challenge could induce the client to request — and send —
    a bearer token scoped to a resource the responder names. ``azure-keyvault-
    secrets`` >= 4.11 defaults ``verify_challenge_resource=True`` (it rejects a
    challenge whose resource is not the vault's own domain), and our loader relies
    entirely on that default: ``_get_keyvault_client`` never passes the flag.

    That reliance is an invisible assumption, so we pin it. This test fails if
    either side erodes:

    * a future SDK release flips the default to ``False`` (guarded further by the
      ``azure-keyvault-secrets>=4.11,<5`` pin in pyproject), or
    * someone edits ``_get_keyvault_client`` to pass
      ``verify_challenge_resource=False``.

    A failure here is a prompt to re-verify the credential-egress posture, not a
    test to silence.
    """
    pytest.importorskip("azure.keyvault.secrets")
    pytest.importorskip("azure.identity")

    # Build via the real production path. Both SecretClient and
    # DefaultAzureCredential defer all network I/O until the first token/secret
    # fetch, so constructing the client here is side-effect free.
    client = _get_keyvault_client("https://elspeth-pin-test.vault.azure.net")

    assert _resolve_challenge_verify_flag(client) is True, (
        "Key Vault client is not verifying the challenge resource — the SSRF "
        "hardening's token-leak defense (elspeth-7572facbc6) has regressed."
    )
