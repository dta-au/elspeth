"""Azure authentication configuration for ELSPETH Azure plugins.

Supports four authentication methods (mutually exclusive):
1. Connection string - Simple connection string auth (default)
2. SAS token - Shared Access Signature token with account_url
3. Managed Identity - For Azure-hosted workloads
4. Service Principal - For automated/CI scenarios

IMPORTANT: This module handles external system credentials. Connection strings,
SAS tokens, and service principal secrets should be passed via environment
variables, not hardcoded in configuration files.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, Self, cast
from urllib.parse import urlparse

from pydantic import BaseModel, Field, TypeAdapter, ValidationError, field_validator, model_validator

from elspeth.contracts.azure_storage import storage_endpoint
from elspeth.core.url_validation import validate_credential_safe_https_url

if TYPE_CHECKING:
    from azure.storage.blob import BlobServiceClient

AzureAuthMethod = Literal["connection_string", "sas_token", "managed_identity", "service_principal"]
_AZURE_BOOL = TypeAdapter(bool)


def azure_blob_managed_identity_requested(options: Mapping[str, object]) -> bool:
    """Identify every authored shape that requests managed identity."""
    if options.get("auth_mode") == "managed_identity":
        return True
    value = options.get("use_managed_identity")
    try:
        return value is not None and _AZURE_BOOL.validate_python(value)
    except ValidationError:
        return value is not None


class AzureAuthConfig(BaseModel):
    """Azure authentication configuration.

    Supports four methods (mutually exclusive):
    1. connection_string - Simple connection string auth
    2. sas_token + account_url - Shared Access Signature token
    3. use_managed_identity + account_url - Azure Managed Identity
    4. tenant_id + client_id + client_secret + account_url - Service Principal

    For methods that require account_url, use the URL the user supplied
    for this deployment or ask for it.
    """

    # hide_input_in_errors: a refused value can carry a credential (a pasted
    # SAS URL in account_url), so validation errors never echo the input.
    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    auth_mode: AzureAuthMethod | None = Field(
        default=None,
        description="Explicit Azure authentication mode; inferred from legacy credential fields when omitted.",
    )

    # Option 1: Connection string (repr=False prevents credential exposure in stack traces)
    connection_string: str | None = Field(default=None, repr=False)

    # Option 2: SAS token
    sas_token: str | None = Field(default=None, repr=False)

    # Option 3: Managed Identity
    use_managed_identity: bool = False
    account_url: str | None = Field(default=None, repr=False)

    # Option 4: Service Principal
    tenant_id: str | None = None
    client_id: str | None = None
    client_secret: str | None = Field(default=None, repr=False)

    @field_validator("account_url")
    @classmethod
    def validate_account_url_https(cls, v: str | None) -> str | None:
        """Enforce HTTPS on account_url to prevent credential exposure in transit.

        SAS tokens are appended to the URL and bearer tokens are sent as headers —
        both would be transmitted in cleartext over HTTP.

        A query string or fragment is refused: the portal's "Blob service SAS
        URL" is the account URL plus ``?sv=...&sig=...``, and accepting it here
        would carry the signature in a field that is not ``repr=False`` and
        would be concatenated with ``sas_token`` into a malformed ``?..?..``
        URL. The message names no part of the rejected value.
        """
        if v is not None and v.strip():
            safe_url = validate_credential_safe_https_url(v, field_name="account_url")
            parsed = urlparse(safe_url)
            if parsed.query or parsed.fragment or "?" in safe_url or "#" in safe_url:
                raise ValueError(
                    "account_url must be the bare storage account URL with no query string or fragment; "
                    "put a SAS token in sas_token instead"
                )
            return safe_url
        return v

    @model_validator(mode="after")
    def validate_auth_method(self) -> Self:
        """Ensure exactly one auth method is configured.

        Validates that exactly one of the four authentication methods is
        properly configured:
        - Connection string requires connection_string field
        - SAS token requires sas_token AND account_url
        - Managed Identity requires use_managed_identity=True AND account_url
        - Service Principal requires all of: tenant_id, client_id, client_secret, account_url

        Raises:
            ValueError: If zero or multiple auth methods are configured.
        """
        has_conn_string = self.connection_string is not None and bool(self.connection_string.strip())
        has_sas_token = (
            self.sas_token is not None and bool(self.sas_token.strip()) and self.account_url is not None and bool(self.account_url.strip())
        )
        has_managed_identity = self.use_managed_identity and self.account_url is not None and bool(self.account_url.strip())
        has_service_principal = all(
            [
                self.tenant_id is not None and bool(self.tenant_id.strip()),
                self.client_id is not None and bool(self.client_id.strip()),
                self.client_secret is not None and bool(self.client_secret.strip()),
                self.account_url is not None and bool(self.account_url.strip()),
            ]
        )

        # Check for partial configurations BEFORE the method-counting logic,
        # so users get specific "missing field X" messages instead of generic "no auth"
        if self.sas_token and not self.account_url:
            raise ValueError("SAS token auth requires account_url. Supply the URL for this deployment.")

        if self.use_managed_identity and not self.account_url:
            raise ValueError("Managed Identity auth requires account_url. Supply the URL for this deployment.")

        # Only check SP-specific fields (tenant_id, client_id, client_secret).
        # account_url is shared across SAS, managed identity, and SP auth methods,
        # so it shouldn't trigger partial-SP detection.
        sp_specific_fields = [self.tenant_id, self.client_id, self.client_secret]
        sp_specific_count = sum(1 for f in sp_specific_fields if f is not None)
        if 0 < sp_specific_count < 3:
            missing = []
            if self.tenant_id is None:
                missing.append("tenant_id")
            if self.client_id is None:
                missing.append("client_id")
            if self.client_secret is None:
                missing.append("client_secret")
            raise ValueError(f"Service Principal auth requires all fields. Missing: {', '.join(missing)}")
        if sp_specific_count == 3 and self.account_url is None:
            raise ValueError("Service Principal auth requires account_url. Supply the URL for this deployment.")

        methods = [has_conn_string, has_sas_token, has_managed_identity, has_service_principal]
        active_count = sum(methods)

        if active_count == 0:
            raise ValueError(
                "No authentication method configured. Provide one of: "
                "connection_string, "
                "sas_token + account_url, "
                "managed identity (use_managed_identity + account_url), or "
                "service principal (tenant_id + client_id + client_secret + account_url)"
            )

        if active_count > 1:
            raise ValueError(
                "Multiple authentication methods configured. Provide exactly one of: "
                "connection_string, "
                "sas_token + account_url, "
                "managed identity (use_managed_identity + account_url), or "
                "service principal (tenant_id + client_id + client_secret + account_url)"
            )

        inferred_mode: AzureAuthMethod
        if has_conn_string:
            inferred_mode = "connection_string"
        elif has_sas_token:
            inferred_mode = "sas_token"
        elif has_managed_identity:
            inferred_mode = "managed_identity"
        else:
            inferred_mode = "service_principal"
        if self.auth_mode is not None and self.auth_mode != inferred_mode:
            raise ValueError(f"auth_mode {self.auth_mode!r} does not match configured authentication method {inferred_mode!r}")
        self.auth_mode = inferred_mode

        return self

    def create_blob_service_client(self) -> BlobServiceClient:
        """Create BlobServiceClient using the configured auth method.

        Returns:
            BlobServiceClient configured with the appropriate credentials.

        Raises:
            ImportError: If azure-storage-blob or azure-identity is not installed.
        """
        try:
            from azure.storage.blob import BlobServiceClient
        except ImportError as e:
            raise ImportError("azure-storage-blob is required for Azure plugins. Install with: uv pip install azure-storage-blob") from e

        if self._is_set(self.connection_string):
            # _is_set guarantees non-None non-whitespace
            connection_string = cast(str, self.connection_string)
            return BlobServiceClient.from_connection_string(connection_string, permit_redirects=False)

        elif self._is_set(self.sas_token):
            # SAS token auth: append token to account URL
            # model_validator guarantees account_url is non-None when sas_token is set
            # _is_set guarantees sas_token is non-None non-whitespace
            account_url = cast(str, self.account_url)
            sas_token = cast(str, self.sas_token)
            # Ensure SAS token starts with '?' for URL concatenation
            sas = sas_token if sas_token.startswith("?") else f"?{sas_token}"
            sas_url = f"{account_url.rstrip('/')}{sas}"
            return BlobServiceClient(sas_url, permit_redirects=False)

        elif self.use_managed_identity:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as e:
                raise ImportError(
                    "azure-identity is required for Managed Identity auth. Install with: uv pip install azure-identity"
                ) from e

            # model_validator guarantees account_url is non-None when use_managed_identity is True
            account_url = cast(str, self.account_url)
            credential = DefaultAzureCredential()
            return BlobServiceClient(account_url, credential=credential, permit_redirects=False)

        else:
            # Service principal auth
            try:
                from azure.identity import ClientSecretCredential
            except ImportError as e:
                raise ImportError(
                    "azure-identity is required for Service Principal auth. Install with: uv pip install azure-identity"
                ) from e

            # model_validator guarantees all service principal fields are non-None in this branch
            tenant_id = cast(str, self.tenant_id)
            client_id = cast(str, self.client_id)
            client_secret = cast(str, self.client_secret)
            account_url = cast(str, self.account_url)
            sp_credential = ClientSecretCredential(
                tenant_id=tenant_id,
                client_id=client_id,
                client_secret=client_secret,
            )
            return BlobServiceClient(account_url, credential=sp_credential, permit_redirects=False)

    def storage_endpoint(self) -> str | None:
        """Host and path of the storage account, without scheme or credential.

        None when a connection string names no account; the client then refuses it.
        """
        if not self._is_set(self.connection_string):
            return cast(str, self.account_url).split("://", 1)[1].rstrip("/").lower()
        return storage_endpoint(cast(str, self.connection_string))

    def close_blob_service_client(self, service_client: BlobServiceClient) -> None:
        """Close a client from ``create_blob_service_client`` and the credential it created.

        Clients derived with ``get_container_client`` / ``get_blob_client``
        share the parent's transport through ``TransportWrapper``, whose
        ``close()`` is a no-op, so only closing the service client releases
        the HTTP session. ``BlobServiceClient.close()`` does not close its
        credential, so the managed-identity / service-principal credential
        this config constructed is closed here too, even when the transport
        close raises.
        """
        try:
            service_client.close()
        finally:
            if self.auth_method in ("managed_identity", "service_principal"):
                service_client.credential.close()

    def _is_set(self, value: str | None) -> bool:
        """Check if a string field is non-empty after stripping whitespace.

        Matches the validator's semantics: whitespace-only strings are treated as empty.
        This ensures runtime behavior is consistent with validation.
        """
        return value is not None and bool(value.strip())

    @property
    def auth_method(self) -> AzureAuthMethod:
        """Return the active authentication method name.

        Returns:
            One of: 'connection_string', 'sas_token', 'managed_identity', 'service_principal'
        """
        if self.auth_mode is None:
            raise RuntimeError("AzureAuthConfig auth_mode invariant violated after validation")
        return self.auth_mode
