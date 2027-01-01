"""Tests for Azure authentication configuration.

Tests the four mutually exclusive authentication methods:
1. Connection string
2. SAS token + account_url
3. Managed Identity + account_url
4. Service Principal (tenant_id + client_id + client_secret + account_url)
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import azure.identity
import azure.storage.blob
import pytest
import requests
from azure.core.credentials import AccessToken
from azure.core.exceptions import HttpResponseError
from azure.core.pipeline.transport import RequestsTransport
from azure.core.pipeline.transport._requests_basic import RequestsTransportResponse
from pydantic import ValidationError

from elspeth.contracts.configured_address import configured_address_response
from elspeth.plugins.infrastructure.azure_auth import AzureAuthConfig, azure_blob_managed_identity_requested


class _CallRecorder:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.return_value

    def assert_called_once(self) -> None:
        assert len(self.calls) == 1

    def assert_called_once_with(self, *args: Any, **kwargs: Any) -> None:
        assert self.calls == [(args, kwargs)]


class _BlobServiceClientConstructor:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = object() if return_value is None else return_value
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.from_connection_string = _CallRecorder(return_value=self.return_value)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.return_value

    def assert_called_once_with(self, *args: Any, **kwargs: Any) -> None:
        assert self.calls == [(args, kwargs)]


class _RedirectTransport(RequestsTransport):
    def __init__(self, status_code: int = 307) -> None:
        super().__init__()
        self.status_code = status_code
        self.urls: list[str] = []

    def send(self, request: Any, **_kwargs: Any) -> RequestsTransportResponse:
        self.urls.append(request.url)
        response = requests.Response()
        response.status_code = self.status_code
        response.headers["Location"] = "https://other.example/blob"
        response._content = b""
        return RequestsTransportResponse(request, response)


class _BearerCredential:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def get_token(self, *_scopes: str, **_kwargs: Any) -> AccessToken:
        return AccessToken("test-access-token", 4102444800)


class TestAzureAuthConfigValid:
    """Tests for valid AzureAuthConfig configurations."""

    def test_connection_string_auth(self) -> None:
        """Connection string auth is valid with just connection_string."""
        config = AzureAuthConfig(
            connection_string="DefaultEndpointsProtocol=https;AccountName=test;AccountKey=key;EndpointSuffix=core.windows.net"
        )
        assert config.auth_method == "connection_string"

    def test_sas_token_auth(self) -> None:
        """SAS token auth requires sas_token and account_url."""
        config = AzureAuthConfig(
            sas_token="sv=2022-11-02&ss=b&srt=sco&sp=rwdlacu&se=2030-01-01",
            account_url="https://mystorageaccount.blob.core.windows.net",
        )
        assert config.auth_method == "sas_token"

    def test_sas_token_with_question_mark(self) -> None:
        """SAS token can start with ? prefix."""
        config = AzureAuthConfig(
            sas_token="?sv=2022-11-02&ss=b&srt=sco&sp=rwdlacu&se=2030-01-01",
            account_url="https://mystorageaccount.blob.core.windows.net",
        )
        assert config.auth_method == "sas_token"

    def test_managed_identity_auth(self) -> None:
        """Managed Identity auth requires use_managed_identity=True and account_url."""
        config = AzureAuthConfig(
            use_managed_identity=True,
            account_url="https://mystorageaccount.blob.core.windows.net",
        )
        assert config.auth_method == "managed_identity"

    def test_service_principal_auth(self) -> None:
        """Service Principal auth requires all four fields."""
        config = AzureAuthConfig(
            tenant_id="00000000-0000-0000-0000-000000000000",
            client_id="11111111-1111-1111-1111-111111111111",
            client_secret="secret-value",
            account_url="https://mystorageaccount.blob.core.windows.net",
        )
        assert config.auth_method == "service_principal"

    @pytest.mark.parametrize(
        ("value", "requested"),
        [("yes", True), (1, True), (1.0, True), ("false", False), (None, False), ([], True)],
    )
    def test_managed_identity_request_uses_the_connector_bool_parser(self, value: object, requested: bool) -> None:
        assert azure_blob_managed_identity_requested({"use_managed_identity": value}) is requested


class TestAzureAuthConfigInvalid:
    """Tests for invalid AzureAuthConfig configurations."""

    def test_no_auth_method_raises(self) -> None:
        """No auth method configured raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig()
        assert "No authentication method configured" in str(exc_info.value)

    def test_empty_connection_string_raises(self) -> None:
        """Empty connection string is treated as no auth method."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(connection_string="")
        assert "No authentication method configured" in str(exc_info.value)

    def test_whitespace_connection_string_raises(self) -> None:
        """Whitespace-only connection string is treated as no auth method."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(connection_string="   ")
        assert "No authentication method configured" in str(exc_info.value)

    def test_multiple_auth_methods_raises(self) -> None:
        """Multiple auth methods configured raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(
                connection_string="DefaultEndpointsProtocol=https;AccountName=test",
                sas_token="sv=2022-11-02",
                account_url="https://mystorageaccount.blob.core.windows.net",
            )
        assert "Multiple authentication methods configured" in str(exc_info.value)

    def test_sas_token_without_account_url_raises(self) -> None:
        """SAS token without account_url raises ValidationError with specific message."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(sas_token="sv=2022-11-02&ss=b")
        assert "SAS token auth requires account_url" in str(exc_info.value)

    def test_managed_identity_without_account_url_raises(self) -> None:
        """Managed Identity without account_url raises ValidationError with specific message."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(use_managed_identity=True)
        assert "Managed Identity auth requires account_url" in str(exc_info.value)

    def test_partial_service_principal_missing_tenant_id_raises(self) -> None:
        """Partial service principal config raises ValidationError with specific missing field."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(
                client_id="11111111-1111-1111-1111-111111111111",
                client_secret="secret-value",
                account_url="https://mystorageaccount.blob.core.windows.net",
            )
        assert "Service Principal auth requires all fields" in str(exc_info.value)
        assert "tenant_id" in str(exc_info.value)

    def test_partial_service_principal_missing_client_secret_raises(self) -> None:
        """Partial service principal config raises ValidationError with specific missing field."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(
                tenant_id="00000000-0000-0000-0000-000000000000",
                client_id="11111111-1111-1111-1111-111111111111",
                account_url="https://mystorageaccount.blob.core.windows.net",
            )
        assert "Service Principal auth requires all fields" in str(exc_info.value)
        assert "client_secret" in str(exc_info.value)

    def test_partial_service_principal_missing_account_url_raises(self) -> None:
        """Partial service principal config raises ValidationError with specific message."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(
                tenant_id="00000000-0000-0000-0000-000000000000",
                client_id="11111111-1111-1111-1111-111111111111",
                client_secret="secret-value",
            )
        assert "Service Principal auth requires account_url" in str(exc_info.value)

    def test_extra_fields_forbidden(self) -> None:
        """Extra fields are forbidden (extra='forbid')."""
        with pytest.raises(ValidationError):
            AzureAuthConfig(
                connection_string="valid-conn-string",
                unknown_field="should fail",  # type: ignore[call-arg]
            )


class TestAzureAuthConfigWhitespaceConsistency:
    """Tests for consistent whitespace handling between validator and runtime.

    The validator uses .strip() to treat whitespace-only strings as empty.
    Runtime methods (auth_method, create_blob_service_client) must match.

    Regression test for P2-2026-01-31-azure-auth-method-selection.
    """

    def test_whitespace_connection_string_with_managed_identity_uses_managed_identity(self) -> None:
        """Whitespace connection_string doesn't shadow valid managed identity auth.

        Bug scenario: whitespace-only connection_string passes validator as empty,
        but runtime if-checks treated it as truthy, shadowing the real auth method.
        """
        config = AzureAuthConfig(
            connection_string="   ",  # whitespace only - validator treats as empty
            use_managed_identity=True,
            account_url="https://test.blob.core.windows.net",
        )
        # Runtime must match validator: managed_identity is the real auth method
        assert config.auth_method == "managed_identity"

    def test_whitespace_sas_token_with_managed_identity_uses_managed_identity(self) -> None:
        """Whitespace sas_token doesn't shadow valid managed identity auth."""
        config = AzureAuthConfig(
            sas_token="   ",  # whitespace only - validator treats as empty
            use_managed_identity=True,
            account_url="https://test.blob.core.windows.net",
        )
        assert config.auth_method == "managed_identity"

    def test_whitespace_connection_string_with_service_principal_uses_service_principal(self) -> None:
        """Whitespace connection_string doesn't shadow valid service principal auth."""
        config = AzureAuthConfig(
            connection_string="   ",  # whitespace only
            tenant_id="tenant",
            client_id="client",
            client_secret="secret",
            account_url="https://test.blob.core.windows.net",
        )
        assert config.auth_method == "service_principal"


class TestAzureAuthConfigAuthMethodProperty:
    """Tests for auth_method property."""

    def test_connection_string_returns_correct_method(self) -> None:
        """auth_method returns 'connection_string' for connection string auth."""
        config = AzureAuthConfig(connection_string="conn-string")
        assert config.auth_method == "connection_string"

    def test_sas_token_returns_correct_method(self) -> None:
        """auth_method returns 'sas_token' for SAS token auth."""
        config = AzureAuthConfig(
            sas_token="token",
            account_url="https://test.blob.core.windows.net",
        )
        assert config.auth_method == "sas_token"

    def test_managed_identity_returns_correct_method(self) -> None:
        """auth_method returns 'managed_identity' for managed identity auth."""
        config = AzureAuthConfig(
            use_managed_identity=True,
            account_url="https://test.blob.core.windows.net",
        )
        assert config.auth_method == "managed_identity"

    def test_service_principal_returns_correct_method(self) -> None:
        """auth_method returns 'service_principal' for service principal auth."""
        config = AzureAuthConfig(
            tenant_id="tenant",
            client_id="client",
            client_secret="secret",
            account_url="https://test.blob.core.windows.net",
        )
        assert config.auth_method == "service_principal"


class TestAzureAuthConfigCreateClient:
    """Tests for create_blob_service_client method.

    These tests mock the Azure SDK to verify correct client construction
    without requiring actual Azure credentials.
    """

    def test_connection_string_creates_client(self) -> None:
        """Connection string auth creates client from_connection_string."""
        config = AzureAuthConfig(
            connection_string="DefaultEndpointsProtocol=https;AccountName=test;AccountKey=key;EndpointSuffix=core.windows.net"
        )

        client = object()
        blob_service_client = _BlobServiceClientConstructor(return_value=client)

        with patch.dict("sys.modules", {"azure.storage.blob": SimpleNamespace(BlobServiceClient=blob_service_client)}):
            created_client = config.create_blob_service_client()

            blob_service_client.from_connection_string.assert_called_once_with(config.connection_string, permit_redirects=False)
            assert created_client is client

    def test_sas_token_creates_client_with_url(self) -> None:
        """SAS token auth creates client with SAS appended to URL."""
        config = AzureAuthConfig(
            sas_token="sv=2022-11-02&ss=b",
            account_url="https://mystorageaccount.blob.core.windows.net",
        )

        client = object()
        blob_service_client = _BlobServiceClientConstructor(return_value=client)

        with patch.dict("sys.modules", {"azure.storage.blob": SimpleNamespace(BlobServiceClient=blob_service_client)}):
            created_client = config.create_blob_service_client()

            # SAS token should be appended with ? prefix
            expected_url = "https://mystorageaccount.blob.core.windows.net?sv=2022-11-02&ss=b"
            blob_service_client.assert_called_once_with(expected_url, permit_redirects=False)
            assert created_client is client

    def test_sas_token_with_question_mark_creates_client(self) -> None:
        """SAS token with ? prefix doesn't get double ?."""
        config = AzureAuthConfig(
            sas_token="?sv=2022-11-02&ss=b",
            account_url="https://mystorageaccount.blob.core.windows.net",
        )

        client = object()
        blob_service_client = _BlobServiceClientConstructor(return_value=client)

        with patch.dict("sys.modules", {"azure.storage.blob": SimpleNamespace(BlobServiceClient=blob_service_client)}):
            created_client = config.create_blob_service_client()

            # Should NOT have double ?
            expected_url = "https://mystorageaccount.blob.core.windows.net?sv=2022-11-02&ss=b"
            blob_service_client.assert_called_once_with(expected_url, permit_redirects=False)
            assert created_client is client

    def test_sas_token_strips_trailing_slash_from_url(self) -> None:
        """SAS token auth strips trailing slash from account_url."""
        config = AzureAuthConfig(
            sas_token="sv=2022-11-02",
            account_url="https://mystorageaccount.blob.core.windows.net/",
        )

        blob_service_client = _BlobServiceClientConstructor()

        with patch.dict("sys.modules", {"azure.storage.blob": SimpleNamespace(BlobServiceClient=blob_service_client)}):
            config.create_blob_service_client()

            # Should NOT have double slash before ?
            expected_url = "https://mystorageaccount.blob.core.windows.net?sv=2022-11-02"
            blob_service_client.assert_called_once_with(expected_url, permit_redirects=False)

    def test_managed_identity_creates_client_with_credential(self) -> None:
        """Managed Identity auth creates client with DefaultAzureCredential."""
        config = AzureAuthConfig(
            use_managed_identity=True,
            account_url="https://mystorageaccount.blob.core.windows.net",
        )

        client = object()
        blob_service_client = _BlobServiceClientConstructor(return_value=client)
        credential = object()
        default_azure_credential = _CallRecorder(return_value=credential)

        with (
            patch.dict("sys.modules", {"azure.storage.blob": SimpleNamespace(BlobServiceClient=blob_service_client)}),
            patch.dict("sys.modules", {"azure.identity": SimpleNamespace(DefaultAzureCredential=default_azure_credential)}),
        ):
            created_client = config.create_blob_service_client()

            default_azure_credential.assert_called_once()
            blob_service_client.assert_called_once_with(config.account_url, credential=credential, permit_redirects=False)
            assert created_client is client

    def test_service_principal_creates_client_with_credential(self) -> None:
        """Service Principal auth creates client with ClientSecretCredential."""
        config = AzureAuthConfig(
            tenant_id="tenant-id",
            client_id="client-id",
            client_secret="client-secret",
            account_url="https://mystorageaccount.blob.core.windows.net",
        )

        client = object()
        blob_service_client = _BlobServiceClientConstructor(return_value=client)
        credential = object()
        client_secret_credential = _CallRecorder(return_value=credential)

        with (
            patch.dict("sys.modules", {"azure.storage.blob": SimpleNamespace(BlobServiceClient=blob_service_client)}),
            patch.dict("sys.modules", {"azure.identity": SimpleNamespace(ClientSecretCredential=client_secret_credential)}),
        ):
            created_client = config.create_blob_service_client()

            client_secret_credential.assert_called_once_with(
                tenant_id="tenant-id",
                client_id="client-id",
                client_secret="client-secret",
            )
            blob_service_client.assert_called_once_with(config.account_url, credential=credential, permit_redirects=False)
            assert created_client is client

    @pytest.mark.parametrize("status_code", [301, 307, 308])
    @pytest.mark.parametrize("auth_mode", ["connection_string", "sas_token", "managed_identity", "service_principal"])
    def test_clients_send_requests_to_the_configured_address_only(
        self, auth_mode: str, status_code: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fields: dict[str, object] = {
            "auth_mode": auth_mode,
            "account_url": "https://teamstore.blob.core.windows.net",
        }
        if auth_mode == "connection_string":
            fields = {
                "auth_mode": auth_mode,
                "connection_string": (
                    "DefaultEndpointsProtocol=https;AccountName=teamstore;AccountKey=ZmFrZQ==;EndpointSuffix=core.windows.net"
                ),
            }
        elif auth_mode == "sas_token":
            fields["sas_token"] = "sv=test&sig=test"
        elif auth_mode == "managed_identity":
            fields["use_managed_identity"] = True
        else:
            fields.update(tenant_id="tenant", client_id="client", client_secret="value")
        config = AzureAuthConfig.model_validate(fields)
        transport = _RedirectTransport(status_code)
        real_client = azure.storage.blob.BlobServiceClient
        real_from_connection_string = real_client.from_connection_string

        def client(*args: Any, **kwargs: Any) -> Any:
            assert kwargs["permit_redirects"] is False
            return real_client(*args, **kwargs, transport=transport, retry_total=0)

        def connection_client(connection_string: str, **kwargs: Any) -> Any:
            assert kwargs["permit_redirects"] is False
            return real_from_connection_string(connection_string, transport=transport, retry_total=0, permit_redirects=False)

        if auth_mode == "connection_string":
            monkeypatch.setattr(real_client, "from_connection_string", connection_client)
        else:
            monkeypatch.setattr(azure.storage.blob, "BlobServiceClient", client)
        monkeypatch.setattr(azure.identity, "DefaultAzureCredential", _BearerCredential)
        monkeypatch.setattr(azure.identity, "ClientSecretCredential", _BearerCredential)

        with pytest.raises(HttpResponseError) as raised:
            config.create_blob_service_client().get_blob_client("data", "rows.csv").get_blob_properties()

        assert raised.value.status_code == status_code
        assert configured_address_response(raised.value)
        assert len(transport.urls) == 1
        assert {urlsplit(url).hostname for url in transport.urls} == {"teamstore.blob.core.windows.net"}

    def test_connection_string_direct_response_works(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = AzureAuthConfig(
            connection_string="DefaultEndpointsProtocol=https;AccountName=teamstore;AccountKey=ZmFrZQ==;EndpointSuffix=core.windows.net"
        )
        transport = _RedirectTransport(200)
        real_client = azure.storage.blob.BlobServiceClient
        real_from_connection_string = real_client.from_connection_string

        def client(connection_string: str, **kwargs: Any) -> Any:
            return real_from_connection_string(
                connection_string, transport=transport, retry_total=0, permit_redirects=kwargs["permit_redirects"]
            )

        monkeypatch.setattr(real_client, "from_connection_string", client)
        config.create_blob_service_client().get_blob_client("data", "rows.csv").get_blob_properties()
        assert len(transport.urls) == 1

    def test_managed_identity_client_receives_the_authored_address(self) -> None:
        address = "https://TEAMSTORE.BLOB.CORE.WINDOWS.NET:8443/"
        config = AzureAuthConfig(use_managed_identity=True, account_url=address)
        client = object()
        constructor = _BlobServiceClientConstructor(return_value=client)
        credential = object()
        identity = _CallRecorder(return_value=credential)

        with (
            patch.dict("sys.modules", {"azure.storage.blob": SimpleNamespace(BlobServiceClient=constructor)}),
            patch.dict("sys.modules", {"azure.identity": SimpleNamespace(DefaultAzureCredential=identity)}),
        ):
            assert config.create_blob_service_client() is client

        constructor.assert_called_once_with(address, credential=credential, permit_redirects=False)

    def test_connection_string_with_partial_service_principal_raises(self) -> None:
        """Partial service principal fields are invalid even with connection string."""
        with pytest.raises(ValidationError) as exc_info:
            AzureAuthConfig(
                connection_string="DefaultEndpointsProtocol=https;AccountName=test;AccountKey=key;EndpointSuffix=core.windows.net",
                tenant_id="00000000-0000-0000-0000-000000000000",
            )

        assert "Service Principal auth requires all fields" in str(exc_info.value)
