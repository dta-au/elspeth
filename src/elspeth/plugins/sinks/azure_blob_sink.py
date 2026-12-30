"""Azure Blob Storage sink plugin for ELSPETH.

Writes rows to Azure Blob containers. Supports CSV, JSON array, and JSONL formats.

Sinks use allow_coercion=False: a row with a wrong type is refused, never converted.
This is NOT the trust boundary (Sources are). Sinks receive PIPELINE DATA.

Three-tier trust model:
    - Azure Blob SDK calls = EXTERNAL SYSTEM -> wrap with try/except
    - Serialization of rows = OUR CODE -> let it crash (rows already validated)
    - Internal state = OUR CODE -> let it crash
"""

from __future__ import annotations

import base64
import codecs
import csv
import io
import json
from collections.abc import Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, cast

from jinja2 import TemplateSyntaxError
from pydantic import BaseModel, Field, field_validator, model_validator

from elspeth.contracts import ArtifactDescriptor, CallType, Determinism, PluginSchema
from elspeth.contracts.configured_address import CONFIGURED_ADDRESS_ERROR, configured_address_response
from elspeth.contracts.contexts import SinkContext
from elspeth.contracts.diversion import OutputRefusalKind, SinkWriteResult
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.header_modes import HeaderMode, parse_header_mode
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.sink import SinkWriteTarget, validate_csv_headers
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    ResolvedSinkEffectMode,
    RestagingSinkEffectCapability,
    RestrictedSinkEffectContext,
    SinkEffectCommitResult,
    SinkEffectExecutionPurpose,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionRequest,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
)
from elspeth.contracts.wire_visible_identity import reject_operator_required_placeholder_value
from elspeth.plugins.infrastructure.azure_auth import AzureAuthConfig, AzureAuthMethod
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.infrastructure.config_base import (
    CSVDelimiter,
    DataPluginConfig,
    HeaderModeOption,
    TextEncoding,
    validate_headers_value,
)
from elspeth.plugins.infrastructure.display_headers import (
    apply_display_headers,
    get_effective_display_headers,
    init_display_headers,
    missing_header_reason,
    set_resume_field_resolution,
)
from elspeth.plugins.infrastructure.sample_connection_options import require_deployment_connection_value
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.infrastructure.templates import TemplateError, create_sandboxed_environment
from elspeth.plugins.sinks._csv_cells import CSVCellError, csv_cell
from elspeth.plugins.sinks._diversion_attribution import DiversionAttribution, build_diversion_attribution
from elspeth.plugins.sinks._remote_object_effects import (
    RemoteObjectEffectError,
    RemoteObjectObservation,
    RemoteObjectPreconditionError,
    inspect_remote_object,
    prepare_remote_object,
    reconcile_remote_observation,
    remote_commit_result,
    remote_stage_missing,
    require_commit_authority,
    restage_remote_object,
    target_template_identity,
    validate_remote_plan,
)

if TYPE_CHECKING:
    from azure.storage.blob import BlobProperties, BlobServiceClient, ContainerClient


class AzureBlobRecordSerializationError(ValueError):
    """A single ROW could not be serialized by the configured format.

    Two row-attributable conditions raise it: the encoder wraps inside
    ``_serialize_csv`` / ``_serialize_json`` / ``_serialize_jsonl`` (a value
    csv/json cannot encode), and the fixed-schema extra-field preflight (a
    property of one row, matching the AWS S3 twin's per-row
    ``S3RecordSerializationError`` treatment). Catching it can never absorb
    row-independent config integrity failures — the CUSTOM header-mapping
    check and a CSV header record the configured encoding cannot carry both
    raise bare ``ValueError`` and crash, because they indicate a
    configuration bug rather than an unserializable row.

    Its text becomes the recorded diversion reason, so it is value-free: an
    encoder wrap carries only the wrapped exception's class name (an
    encoder's own text quotes the row: ``UnicodeEncodeError`` names the
    character, json's ``ValueError`` the non-finite float), with the cause
    suppressed so an uncaught one prints no value either.
    """

    def __init__(self, message: str, *, kind: OutputRefusalKind = OutputRefusalKind.ENCODING) -> None:
        super().__init__(message)
        self.kind = kind


# Characters of JSON-array text batched into one streamed body chunk.
_JSON_CHUNK_CHARS = 64 * 1024
_EXAMPLE_ACCOUNT_URL = "https://records.blob.core.windows.net"
SAMPLE_CONNECTION_VALUES = frozenset({_EXAMPLE_ACCOUNT_URL})


def _azure_provider_exception_types() -> tuple[type[Exception], ...]:
    """Declared Azure SDK and transport failures at the external seam."""
    from azure.core.exceptions import AzureError

    return (AzureError, ConnectionError, TimeoutError)


def _azure_missing_exception_type() -> type[Exception]:
    """The Azure SDK failure that means the blob does not exist."""
    from azure.core.exceptions import ResourceNotFoundError

    return ResourceNotFoundError


def _azure_conditional_exception_types() -> tuple[type[Exception], ...]:
    """Azure SDK failures raised when a server-side write condition rejects the upload."""
    from azure.core.exceptions import ResourceExistsError, ResourceModifiedError

    return (ResourceExistsError, ResourceModifiedError)


class CSVWriteOptions(BaseModel):
    """CSV writing options."""

    model_config = {"extra": "forbid"}

    delimiter: CSVDelimiter = ","
    encoding: TextEncoding = "utf-8"
    include_header: bool = True


class AzureBlobSinkConfig(DataPluginConfig):
    """Configuration for Azure Blob sink plugin.

    Extends DataPluginConfig which requires schema configuration.
    Unlike file-based sinks, does not extend PathConfig (no local file path).

    _plugin_component_type overrides DataPluginConfig (None) because this
    config extends DataPluginConfig directly, bypassing SinkPathConfig.

    Supports four authentication methods (mutually exclusive):
    1. connection_string - Simple connection string auth (default)
    2. sas_token + account_url - Shared Access Signature token
    3. use_managed_identity + account_url - Azure Managed Identity
    4. tenant_id + client_id + client_secret + account_url - Service Principal

    For methods that require account_url, use the URL the user supplied
    for this deployment or ask for it.
    """

    _plugin_component_type: ClassVar[str | None] = "sink"

    auth_mode: AzureAuthMethod | None = Field(
        default=None,
        description="Explicit Azure authentication mode; inferred from legacy credential fields when omitted.",
    )

    # Auth Option 1: Connection string
    connection_string: str | None = Field(
        default=None,
        description="Azure Storage connection string",
        repr=False,
        json_schema_extra={"elspeth_secret_config": True},
    )

    # Auth Option 2: SAS token
    sas_token: str | None = Field(
        default=None,
        description="Azure Storage SAS token (with or without leading '?')",
        repr=False,
        json_schema_extra={"elspeth_secret_config": True},
    )

    # Auth Option 3: Managed Identity
    use_managed_identity: bool = Field(
        default=False,
        description="Use Azure Managed Identity for authentication",
    )
    account_url: str | None = Field(
        default=None,
        description="Azure Storage account URL supplied by the user for this deployment.",
        repr=False,
    )

    @field_validator("account_url")
    @classmethod
    def require_deployment_account_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_deployment_connection_value(value, field_name="account_url", samples=SAMPLE_CONNECTION_VALUES)

    # Auth Option 4: Service Principal
    tenant_id: str | None = Field(
        default=None,
        description="Azure AD tenant ID for Service Principal auth",
    )
    client_id: str | None = Field(
        default=None,
        description="Azure AD client ID for Service Principal auth",
    )
    client_secret: str | None = Field(
        default=None,
        description="Azure AD client secret for Service Principal auth",
        repr=False,
        json_schema_extra={"elspeth_secret_config": True},
    )

    # Blob location (required for all auth methods)
    container: str = Field(
        ...,
        description="Azure Blob container name",
    )
    blob_path: str = Field(
        ...,
        description="Path to blob within container (supports Jinja2 templates)",
    )
    format: Literal["csv", "json", "jsonl"] = Field(
        default="csv",
        description="Data format: csv, json (array), or jsonl (newline-delimited)",
    )
    overwrite: bool = Field(
        default=True,
        description="Whether to overwrite existing blob (if False, raises if exists)",
    )
    csv_options: CSVWriteOptions = Field(
        default_factory=CSVWriteOptions,
        description="CSV writing options (delimiter, encoding, include_header)",
    )
    headers: HeaderModeOption = Field(
        default=None,
        description="Header output mode: 'normalized', 'original', or {field: header} mapping",
    )
    max_blob_bytes: int = Field(
        default=256 * 1024 * 1024,
        gt=0,
        le=1024 * 1024 * 1024,
        strict=True,
        description="Maximum serialized Azure blob bytes",
    )

    @field_validator("headers")
    @classmethod
    def _validate_headers(cls, v: str | dict[str, str] | None) -> str | dict[str, str] | None:
        return validate_headers_value(v)

    @property
    def headers_mode(self) -> HeaderMode:
        if self.headers is not None:
            return parse_header_mode(self.headers)
        return HeaderMode.NORMALIZED

    @property
    def headers_mapping(self) -> dict[str, str] | None:
        # Dispatch on the canonical header mode (single source of truth) rather
        # than re-inspecting the runtime type of the validated union field.
        # parse_header_mode() returns CUSTOM iff headers is a non-empty dict, so
        # the narrowing is exact.
        if self.headers_mode is HeaderMode.CUSTOM:
            return cast("dict[str, str]", self.headers)
        return None

    @model_validator(mode="after")
    def _validate_csv_headers(self) -> Self:
        if self.format == "csv":
            validate_csv_headers(self.schema_config, self.headers_mapping)
        return self

    @model_validator(mode="after")
    def validate_auth_config(self) -> Self:
        """Validate authentication configuration via AzureAuthConfig.

        Delegates to AzureAuthConfig for comprehensive auth validation,
        ensuring exactly one auth method is configured.
        """
        # Create AzureAuthConfig to validate auth fields
        # This will raise ValueError with descriptive messages if invalid
        auth = AzureAuthConfig(
            auth_mode=self.auth_mode,
            connection_string=self.connection_string,
            sas_token=self.sas_token,
            use_managed_identity=self.use_managed_identity,
            account_url=self.account_url,
            tenant_id=self.tenant_id,
            client_id=self.client_id,
            client_secret=self.client_secret,
        )
        object.__setattr__(self, "auth_mode", auth.auth_method)
        return self

    def get_auth_config(self) -> AzureAuthConfig:
        """Get the AzureAuthConfig for this sink configuration.

        Returns:
            AzureAuthConfig instance with the auth fields from this config.
        """
        return AzureAuthConfig(
            auth_mode=self.auth_mode,
            connection_string=self.connection_string,
            sas_token=self.sas_token,
            use_managed_identity=self.use_managed_identity,
            account_url=self.account_url,
            tenant_id=self.tenant_id,
            client_id=self.client_id,
            client_secret=self.client_secret,
        )

    @field_validator("container")
    @classmethod
    def validate_container_not_empty(cls, v: str) -> str:
        """Validate that container is not empty or whitespace-only."""
        if not v or not v.strip():
            raise ValueError("container cannot be empty")
        return reject_operator_required_placeholder_value(v, field_name="container")

    @field_validator("blob_path")
    @classmethod
    def validate_blob_path_not_empty(cls, v: str) -> str:
        """Validate that blob_path is not empty or whitespace-only."""
        if not v or not v.strip():
            raise ValueError("blob_path cannot be empty")
        return reject_operator_required_placeholder_value(v, field_name="blob_path")

    @model_validator(mode="after")
    def validate_blob_path_template(self) -> Self:
        """Pre-compile blob_path as Jinja2 template to catch syntax errors.

        Moved from AzureBlobSink.__init__ so from_dict() catches it
        (pre-validation / engine-validation agreement).
        """
        env = create_sandboxed_environment()
        try:
            env.from_string(self.blob_path)
        except (TemplateError, TemplateSyntaxError) as e:
            raise ValueError(f"Invalid blob_path template: {e}") from e
        return self


# Rebuild model to resolve forward references for dynamic module loading
AzureBlobSinkConfig.model_rebuild()


class AzureBlobSink(BaseSink, RestagingSinkEffectCapability):
    """Write rows to Azure Blob Storage.

    Config options:
        Authentication (exactly one required):
        - connection_string: Azure Storage connection string
        - use_managed_identity + account_url: Azure Managed Identity
        - tenant_id + client_id + client_secret + account_url: Service Principal

        Blob location:
        - container: Blob container name (required)
        - blob_path: Path to blob within container, supports Jinja2 (required)
        - format: "csv", "json" (array), or "jsonl" (lines). Default: "csv"
        - overwrite: Whether to overwrite existing blob. Default: True

        Writing options:
        - csv_options: CSV writing options (delimiter, encoding, include_header)
        - schema: Schema configuration (required, via DataPluginConfig)

    Blob path templating:
        The blob_path can contain Jinja2 templates for dynamic paths:
        - {{ run_id }} - The current run ID
        - {{ timestamp }} - ISO format timestamp at write time

    Three-tier trust model:
        - Azure Blob SDK calls = EXTERNAL SYSTEM -> wrap with try/except
        - Serialization of rows = OUR CODE -> let it crash (already validated)
        - Our internal state = OUR CODE -> let it crash
    """

    name = "azure_blob"
    determinism = Determinism.IO_WRITE
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:dd94199bbac3685c"
    config_model = AzureBlobSinkConfig
    effect_protocol_version = SINK_EFFECT_PROTOCOL_VERSION
    effect_call_type = CallType.HTTP
    supported_effect_modes = frozenset({"write"})
    supported_effect_input_kinds = frozenset({SinkEffectInputKind.PIPELINE_MEMBERS})
    # determinism inherited from BaseSink (IO_WRITE)

    # Resume capability: Azure Blobs are immutable - cannot append
    supports_resume: bool = False

    usage_when_to_use: str = (
        "Use when one bounded run must publish a cumulative CSV, JSON, or JSONL artifact to Azure Blob Storage using "
        "exactly one operator-approved authentication method."
    )
    usage_when_not_to_use: str = (
        "Do not use for append/resume, per-row blobs, mixed authentication methods, or an upload whose serialized "
        "content cannot be kept within the configured bound."
    )
    example_use: str = f"""sinks:
  results:
    plugin: azure_blob
    options:
      use_managed_identity: true
      account_url: {_EXAMPLE_ACCOUNT_URL}
      container: outbound
      blob_path: "runs/{{{{ run_id }}}}/results.jsonl"
      format: jsonl
      overwrite: false
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("azure", "blob", "cloud", "object-storage")

    @classmethod
    def _resolve_sink_effect_mode(
        cls,
        config: Mapping[str, object],
        *,
        purpose: SinkEffectExecutionPurpose,
    ) -> ResolvedSinkEffectMode | None:
        del cls, config, purpose
        return ResolvedSinkEffectMode("write")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Writes pipeline rows to Azure Blob Storage as CSV, JSON, or JSONL.",
                composer_hints=(
                    ComposerHint(
                        "Configure exactly one auth path: connection_string, sas_token+account_url, managed identity+account_url, or service principal+account_url.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "blob_path is a Jinja2 template; use stable run metadata such as run_id or timestamp instead of row values.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "For CSV output, csv_options.include_header controls whether a header row is written.", requires_tools=frozenset()
                    ),
                    ComposerHint(
                        "Set headers to normalized, original, or an explicit mapping when downstream consumers need display names.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Azure Blob sink cannot resume append writes; choose unique blob paths for reruns or resumable workflows.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None

    def configure_for_resume(self) -> None:
        """Azure Blob sink does not support resume.

        Azure Blobs are immutable - once uploaded, they cannot be appended to.
        A new blob would need to be created with combined content, which is
        not supported in the resume flow.

        Raises:
            NotImplementedError: Always, as Azure Blobs cannot be appended.
        """
        raise NotImplementedError(
            "AzureBlobSink does not support resume. "
            "Azure Blobs are immutable and cannot be appended to. "
            "Consider using a different blob_path template (e.g., '{{ run_id }}/output.csv') "
            "to create unique blobs per run, or use a local file sink for resumable pipelines."
        )

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = AzureBlobSinkConfig.from_dict(config, plugin_name=self.name)

        # Store auth config for creating clients
        self._auth_config = cfg.get_auth_config()
        self._container = cfg.container
        self._blob_path_template = cfg.blob_path
        self._format = cfg.format
        self._overwrite = cfg.overwrite
        self._max_blob_bytes = cfg.max_blob_bytes

        # Pre-compile blob path template at init for runtime use.
        # Syntax validation is now handled by AzureBlobSinkConfig.validate_blob_path_template
        # model_validator — from_dict() above already proved the template is valid.
        # The path renders only run_id and timestamp (_effect_blob_path), never
        # row data, so it opts in to raw render diagnostics.
        env = create_sandboxed_environment(value_free=False)
        self._blob_path_compiled = env.from_string(self._blob_path_template)

        # CSV options are already validated Pydantic model
        self._csv_options = cfg.csv_options

        # Display header state (shared module handles all modes)
        init_display_headers(self, cfg.headers_mode, cfg.headers_mapping)

        # Store schema config for audit trail
        # DataPluginConfig ensures schema_config is not None
        self._schema_config = cfg.schema_config

        # allow_coercion=False: a row with a wrong type is refused, never converted
        # Sinks receive PIPELINE DATA (already validated by source)
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "AzureBlobRowSchema",
            allow_coercion=False,
        )

        # Set input_schema for protocol compliance
        self.input_schema = self._schema_class
        if self._format == "csv":
            self.declared_header_fields = frozenset(self.input_schema.model_fields)

        # Required-field enforcement (centralized in SinkExecutor)
        self.declared_required_fields = self._schema_config.get_effective_required_fields()

        # Lazy-loaded clients. The service client owns the HTTP transport and
        # credential; the container client is derived from it and its close()
        # does not release them, so both references are kept for close().
        self._service_client: BlobServiceClient | None = None
        self._container_client: ContainerClient | None = None

    def _get_container_client(self) -> ContainerClient:
        """Get or create the Azure container client.

        Uses the configured authentication method (connection string,
        managed identity, or service principal) to create the client.

        Returns:
            ContainerClient for the configured container.

        Raises:
            ImportError: If azure-storage-blob (or azure-identity for
                managed identity/service principal) is not installed.
        """
        if self._container_client is None:
            # Use shared auth config to create the service client
            service_client = self._auth_config.create_blob_service_client()
            self._service_client = service_client
            self._container_client = service_client.get_container_client(self._container)

        return self._container_client

    def _effect_blob_path(self, ctx: RestrictedSinkEffectContext) -> str:
        return self._blob_path_compiled.render(
            run_id=ctx.run_id,
            timestamp=ctx.run_started_at.isoformat(),
        )

    def _effect_target(self, ctx: RestrictedSinkEffectContext) -> str:
        account_name = self._get_container_client().account_name
        if type(account_name) is not str or not account_name:
            raise RemoteObjectPreconditionError("Azure container client has no storage account identity")
        return f"azure://{account_name}/{self._container}/{self._effect_blob_path(ctx)}"

    @staticmethod
    def _observation_from_properties(properties: BlobProperties) -> RemoteObjectObservation:
        # ADR-032: the SDK object's class is not the control. Every field read
        # below is asserted by value before it reaches the owned observation,
        # and a field the SDK object does not carry at all (including a
        # missing or None ``content_settings``) is the same malformed
        # evidence as a wrong value: it routes into the precondition path
        # rather than escaping as a raw AttributeError past
        # ``_observe_effect_target``'s provider-exception handler.
        try:
            size: object = properties.size
            etag: object = properties.etag
            metadata_value: object = properties.metadata
            raw_content_md5: object = properties.content_settings.content_md5
        except AttributeError:
            raise RemoteObjectPreconditionError("Azure blob properties do not carry the declared SDK shape") from None
        # The exact size becomes an integer in canonical inspection evidence.
        if type(size) is not int or not 0 <= size < 2**53:
            raise RemoteObjectPreconditionError("Azure blob properties contain an invalid size")
        if type(etag) is not str or not etag:
            raise RemoteObjectPreconditionError("Azure blob properties contain an invalid etag")

        if metadata_value is None:
            metadata: Mapping[str, str] = {}
        elif type(metadata_value) is dict and all(type(key) is str and type(value) is str for key, value in metadata_value.items()):
            metadata = metadata_value
        else:
            raise RemoteObjectPreconditionError("Azure blob properties contain invalid metadata")

        def optional_metadata(key: str) -> str | None:
            if key not in metadata:
                return None
            value = metadata[key]
            if not value:
                raise RemoteObjectPreconditionError(f"Azure blob metadata {key!r} is empty")
            return value

        content_hash = optional_metadata("elspeth_content_sha256")
        effect_id = optional_metadata("elspeth_effect_id")
        plan_hash = optional_metadata("elspeth_plan_hash")
        protocol_version = optional_metadata("elspeth_protocol_version")

        content_md5: bytes | None
        if raw_content_md5 is None:
            content_md5 = None
        elif type(raw_content_md5) is bytes:
            content_md5 = raw_content_md5
        elif type(raw_content_md5) is bytearray:
            content_md5 = bytes(raw_content_md5)
        else:
            raise RemoteObjectPreconditionError("Azure blob properties contain an invalid content MD5")
        if content_md5 is not None and len(content_md5) != 16:
            raise RemoteObjectPreconditionError("Azure blob properties contain an invalid content MD5")
        checksum_b64 = None
        if content_md5 is not None:
            checksum_b64 = base64.b64encode(content_md5).decode("ascii")
        return RemoteObjectObservation(
            exists=True,
            etag=etag,
            content_hash=content_hash,
            size_bytes=size,
            effect_id=effect_id,
            plan_hash=plan_hash,
            protocol_version=protocol_version,
            checksum_algorithm="md5" if checksum_b64 is not None else None,
            checksum_b64=checksum_b64,
        )

    def _observe_effect_target(self, blob_path: str) -> RemoteObjectObservation:
        try:
            properties = self._get_container_client().get_blob_client(blob_path).get_blob_properties()
        except _azure_missing_exception_type():
            return RemoteObjectObservation(False, None, None, None)
        except _azure_provider_exception_types() as exc:
            message = (
                CONFIGURED_ADDRESS_ERROR if configured_address_response(exc) else "Azure blob inspection failed before effect dispatch"
            )
            raise RemoteObjectPreconditionError(message) from None
        return self._observation_from_properties(properties)

    def write_target(self) -> SinkWriteTarget | None:
        endpoint = self._auth_config.storage_endpoint()
        if endpoint is None:
            return None
        return SinkWriteTarget(
            location=f"azure:{endpoint}/{self._container}/{target_template_identity(self._blob_path_template)}",
            display=f"{self._container}/{self._blob_path_template}",
            on_existing="exclusive",
        )

    def inspect_effect(
        self,
        request: SinkEffectInspectionRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectInspection:
        blob_path = self._effect_blob_path(ctx)
        target = self._effect_target(ctx)
        observation = self._observe_effect_target(blob_path)
        # No rejection here: an existing blob's content identity is not yet
        # known (the staged body doesn't exist until prepare_effect). The
        # overwrite=False guard now lives in prepare_remote_object's decision
        # block (raising the shared, typed RemoteObjectCollisionError), where
        # it can distinguish an idempotent re-affirmation from a genuine
        # collision instead of rejecting on existence alone.
        return inspect_remote_object(
            provider="azure_blob",
            target=target,
            request=request,
            observation=observation,
        )

    def _preflight_effect_members(
        self,
        effect_input: SinkEffectPipelineMembersInput,
    ) -> tuple[list[dict[str, Any]], tuple[int, ...], tuple[int, ...], tuple[DiversionAttribution, ...]]:
        accepted: list[int] = []
        diverted: list[int] = []
        diversion_attribution: list[DiversionAttribution] = []
        diverted_keys: set[tuple[str, str]] = set()
        for member in effect_input.members:
            row = dict(member.row) if self._format == "csv" else deep_thaw(member.row)
            if reason := missing_header_reason(self, row, self._schema_config):
                self._divert_row(row, row_index=member.ordinal, reason=reason, kind=OutputRefusalKind.SCHEMA)
                diverted.append(member.ordinal)
                diversion_attribution.append(build_diversion_attribution(ordinal=member.ordinal, reason=reason))
                diverted_keys.add((member.token_id, member.row_id))
                continue
            output_row = apply_display_headers(self, [row])[0] if self._format in {"json", "jsonl"} else row
            try:
                self._serialize_rows([output_row])
            except (AzureBlobRecordSerializationError, CSVCellError) as exc:
                reason = (
                    f"CSV encoding ({self._csv_options.encoding}) failed: {exc}"
                    if self._format == "csv"
                    else f"JSON serialization failed: {exc}"
                )
                if type(exc) is CSVCellError:
                    reason = str(exc)
                self._divert_row(row, row_index=member.ordinal, reason=reason, kind=exc.kind)
                diverted.append(member.ordinal)
                diversion_attribution.append(build_diversion_attribution(ordinal=member.ordinal, reason=reason))
                diverted_keys.add((member.token_id, member.row_id))
            else:
                accepted.append(member.ordinal)
        rows = [
            dict(member.row) if self._format == "csv" else deep_thaw(member.row)
            for member in effect_input.target_snapshot_members
            if (member.token_id, member.row_id) not in diverted_keys
        ]
        if self._format in {"json", "jsonl"}:
            rows = apply_display_headers(self, rows)
        return rows, tuple(accepted), tuple(diverted), tuple(diversion_attribution)

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        del ctx
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:
            raise TypeError("AzureBlobSink effects require pipeline member input")
        rows, accepted, diverted, diversion_attribution = self._preflight_effect_members(request.effect_input)
        body_chunks = self._serialize_csv(rows) if self._format == "csv" else self._json_body_chunks(rows)
        evidence = request.inspection.evidence
        predecessor: ArtifactDescriptor | None = None
        predecessor_declared = evidence["predecessor_declared"]
        if predecessor_declared is True:
            observed_hash = cast("str", evidence["observed_content_hash"])
            observed_size = cast("int", evidence["observed_size"])
            predecessor = ArtifactDescriptor(
                artifact_type="file",
                path_or_uri=request.inspection.reference,
                content_hash=observed_hash,
                size_bytes=observed_size,
            )
        elif predecessor_declared is not False:
            raise RemoteObjectPreconditionError("Azure predecessor inspection declaration is invalid")
        return prepare_remote_object(
            effect_id=request.effect_id,
            provider="azure_blob",
            inspection=request.inspection,
            body_chunks=body_chunks,
            format_name=self._format,
            max_bytes=self._max_blob_bytes,
            accepted_ordinals=accepted,
            diverted_ordinals=diverted,
            predecessor_descriptor=predecessor,
            checksum_algorithm="md5",
            allow_replace=self._overwrite,
            diversion_attribution=diversion_attribution,
        )

    def _blob_path_from_target(self, target: str) -> str:
        account_name = self._get_container_client().account_name
        if type(account_name) is not str or not account_name:
            raise RemoteObjectPreconditionError("Azure container client has no storage account identity")
        prefix = f"azure://{account_name}/{self._container}/"
        blob_path = target.removeprefix(prefix)
        if not blob_path or prefix + blob_path != target:
            raise RemoteObjectPreconditionError("Azure effect target does not match configured container")
        return blob_path

    def restage_effect(
        self,
        plan: SinkEffectPlan,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> None:
        """Rebuild this plan's staged body if the spool lost it (repair only).

        A present stage short-circuits before any re-serialization; a missing
        one is re-derived from durable members and verified against the
        plan-sealed staged hash, failing closed on divergence.
        """
        del ctx
        if type(effect_input) is not SinkEffectPipelineMembersInput:
            raise TypeError("AzureBlobSink effects require pipeline member input")
        if not remote_stage_missing(plan, provider="azure_blob"):
            return
        rows, accepted, diverted, _diversion_attribution = self._preflight_effect_members(effect_input)
        restage_remote_object(
            plan,
            provider="azure_blob",
            body_chunks=self._serialize_csv(rows) if self._format == "csv" else self._json_body_chunks(rows),
            max_bytes=self._max_blob_bytes,
            accepted_ordinals=accepted,
            diverted_ordinals=diverted,
        )

    def commit_effect(
        self,
        plan: SinkEffectPlan,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        evidence, stage = validate_remote_plan(plan, provider="azure_blob", require_stage=True)
        require_commit_authority(evidence, overwrite=self._overwrite)
        expected_target = self._effect_target(ctx)
        if evidence.target != expected_target:
            raise RemoteObjectPreconditionError("Azure effect target diverges from the configured run target")
        blob_client = self._get_container_client().get_blob_client(self._blob_path_from_target(evidence.target))
        metadata = {
            "elspeth_content_sha256": evidence.staged_hash,
            "elspeth_effect_id": plan.effect_id,
            "elspeth_plan_hash": plan.plan_hash,
            "elspeth_protocol_version": SINK_EFFECT_PROTOCOL_VERSION,
        }
        from azure.storage.blob import ContentSettings

        content_settings = ContentSettings(content_md5=bytearray(base64.b64decode(evidence.checksum_b64, validate=True)))
        with stage.open("rb") as body:
            try:
                if evidence.precondition == "if_none_match":
                    blob_client.upload_blob(
                        body,
                        overwrite=False,
                        if_none_match="*",
                        metadata=metadata,
                        content_settings=content_settings,
                        validate_content=True,
                    )
                else:
                    from azure.core import MatchConditions

                    blob_client.upload_blob(
                        body,
                        overwrite=True,
                        etag=evidence.predecessor_etag,
                        match_condition=MatchConditions.IfNotModified,
                        metadata=metadata,
                        content_settings=content_settings,
                        validate_content=True,
                    )
            except _azure_conditional_exception_types():
                raise RemoteObjectPreconditionError("Azure conditional blob upload was rejected") from None
            except _azure_provider_exception_types() as error:
                raise RemoteObjectEffectError(
                    CONFIGURED_ADDRESS_ERROR
                    if configured_address_response(error)
                    else "Azure blob upload outcome is unknown; reconciliation is required"
                ) from None
        return remote_commit_result(plan, evidence)

    def reconcile_effect(
        self,
        plan: SinkEffectPlan,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult:
        evidence, _stage = validate_remote_plan(plan, provider="azure_blob", require_stage=False)
        expected_target = self._effect_target(ctx)
        if evidence.target != expected_target:
            raise RemoteObjectPreconditionError("Azure effect target diverges from the configured run target")
        observation = self._observe_effect_target(self._blob_path_from_target(evidence.target))
        return reconcile_remote_observation(plan, evidence, observation)

    def _serialize_rows(self, rows: list[dict[str, Any]]) -> bytes:
        """Serialize rows to bytes based on format.

        This is OUR CODE operating on validated data. Let it crash on bugs.

        Args:
            rows: List of row dicts to serialize.

        Returns:
            Serialized bytes content.
        """
        if self._format == "csv":
            return b"".join(self._serialize_csv(rows))
        return b"".join(self._json_body_chunks(rows))

    def _json_body_chunks(self, rows: Sequence[object]) -> Iterator[bytes]:
        """Stream a JSON or JSONL body as incremental chunks for the bounded stage.

        Like ``_serialize_csv``, every format streams, so
        ``prepare_remote_object`` enforces ``max_blob_bytes`` while the body is
        produced rather than after the whole cumulative body has been built in
        memory. Rows are typed as JSON-encodable objects: the encoder needs
        nothing more.
        """
        if self._format == "json":
            return self._serialize_json_chunks(rows)
        elif self._format == "jsonl":
            return self._serialize_jsonl_chunks(rows)
        else:
            # Unreachable due to Pydantic Literal validation, but satisfies static analysis
            raise AssertionError(f"Unsupported format: {self._format}")

    def _get_fieldnames_from_schema_or_rows(self, rows: list[dict[str, Any]]) -> list[str]:
        """Get fieldnames from schema or cumulative row keys.

        Field selection depends on schema mode:
        - fixed: Only declared fields (extras rejected)
        - flexible: Declared fields first, then extras seen across rows
        - observed: All fields seen across rows
        """
        ordered_keys: list[str] = []
        seen_keys: set[str] = set()
        for row in rows:
            for key in row:
                if key not in seen_keys:
                    seen_keys.add(key)
                    ordered_keys.append(key)

        if self._schema_config.is_observed:
            # Observed mode: infer all fields from all row keys in first-seen order.
            return ordered_keys
        elif self._schema_config.fields:
            # Explicit schema: start with declared field names in schema order
            declared_fields = [field_def.name for field_def in self._schema_config.fields]
            declared_set = set(declared_fields)

            if self._schema_config.mode == "flexible":
                # Flexible mode: declared fields first, then extras from all rows.
                extras = [key for key in ordered_keys if key not in declared_set]
                return declared_fields + extras
            else:
                # Fixed mode: only declared fields
                return declared_fields
        else:
            # Fallback (shouldn't happen with valid config): use all seen keys.
            return ordered_keys

    def _get_field_names_and_display(self, rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
        """Get data field names and display names for CSV output."""
        data_fields = self._get_fieldnames_from_schema_or_rows(rows)

        display_map = get_effective_display_headers(self)
        if display_map is None:
            return data_fields, data_fields

        if self._headers_mode == HeaderMode.CUSTOM:
            for field in data_fields:
                if field not in display_map:
                    raise ValueError(
                        f"CUSTOM header mode has no mapping for field '{field}'. "
                        f"All fields must be explicitly mapped — silent fallback to normalized "
                        f"names risks data corruption in external system handover. "
                        f"Mapped fields: {sorted(display_map.keys())}"
                    )

        # ORIGINAL mode falls back to the normalized field name for
        # transform-added fields that have no source header.
        display_fields = [display_map[field] if field in display_map else field for field in data_fields]
        return data_fields, display_fields

    def _serialize_csv(self, rows: list[dict[str, Any]]) -> Iterator[bytes]:
        """Encode CSV incrementally so the stage enforces max_blob_bytes.

        Validates that all rows conform to the established fieldnames BEFORE
        any serialization occurs. The codec is shared across rows so encodings
        with a byte-order mark emit it exactly once.
        """
        data_fields, display_fields = self._get_field_names_and_display(rows)

        # Preflight validation: reject extra fields before serialization.
        # Without this, DictWriter raises mid-batch on extras, producing
        # partial CSV content in the buffer.
        if not self._schema_config.is_observed:
            allowed = set(data_fields)
            for i, row in enumerate(rows):
                extra = sorted(set(row) - allowed)
                if extra:
                    # Row-attributable: in the per-member probe this diverts
                    # exactly this row; on the post-preflight full-set path it
                    # propagates uncaught, because preflight already vetted
                    # every accepted row.
                    raise AzureBlobRecordSerializationError(
                        f"AzureBlobSink CSV row {i} has fields the fixed schema does not declare: {extra}.",
                        kind=OutputRefusalKind.SCHEMA,
                    )

        output = io.StringIO()
        writer = csv.DictWriter(
            output,
            fieldnames=data_fields,
            delimiter=self._csv_options.delimiter,
        )
        encoder = codecs.getincrementalencoder(self._csv_options.encoding)()

        try:
            if self._csv_options.include_header:
                if display_fields != data_fields:
                    header_writer = csv.writer(output, delimiter=self._csv_options.delimiter)
                    header_writer.writerow(display_fields)
                else:
                    writer.writeheader()
                header_chunk = encoder.encode(output.getvalue())
                output.seek(0)
                output.truncate(0)
            else:
                header_chunk = b""
        except (ValueError, TypeError, csv.Error, UnicodeError) as exc:
            # The header is built from the schema, the header mode and the
            # configured encoding, not from any one row: a failure here is a
            # configuration defect. Raise bare ValueError (like the
            # CUSTOM-mapping check) so the per-member probe cannot divert
            # every clean row for it. Value-free: no header label is echoed.
            raise ValueError(
                f"AzureBlobSink CSV header record cannot be written with csv_options.encoding "
                f"{self._csv_options.encoding!r} ({type(exc).__name__}); correct the header labels or the encoding."
            ) from None
        if header_chunk:
            yield header_chunk

        for row in rows:
            try:
                writer.writerow({key: csv_cell(value) for key, value in row.items()})
                chunk = encoder.encode(output.getvalue())
                output.seek(0)
                output.truncate(0)
            except (ValueError, TypeError, csv.Error, UnicodeError) as exc:
                raise AzureBlobRecordSerializationError(type(exc).__name__) from None
            if chunk:
                yield chunk

        try:
            final_chunk = encoder.encode("", final=True)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise AzureBlobRecordSerializationError(type(exc).__name__) from None
        if final_chunk:
            yield final_chunk

    def _serialize_json(self, rows: list[dict[str, Any]]) -> bytes:
        """Serialize rows to JSON array bytes."""
        return b"".join(self._serialize_json_chunks(rows))

    def _serialize_json_chunks(self, rows: Sequence[object]) -> Iterator[bytes]:
        """Stream the JSON array, byte-identical to ``json.dumps(rows, indent=2)``.

        ``iterencode`` with an indent uses the pure-Python encoder, which
        yields fragments lazily; they are batched into bounded chunks.
        """
        fragments = json.JSONEncoder(indent=2, allow_nan=False).iterencode(rows)
        pending: list[str] = []
        pending_chars = 0
        while True:
            try:
                fragment = next(fragments, None)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise AzureBlobRecordSerializationError(type(exc).__name__) from None
            if fragment is None:
                break
            pending.append(fragment)
            pending_chars += len(fragment)
            if pending_chars >= _JSON_CHUNK_CHARS:
                yield "".join(pending).encode("utf-8")
                pending.clear()
                pending_chars = 0
        if pending:
            yield "".join(pending).encode("utf-8")

    def _serialize_jsonl(self, rows: list[dict[str, Any]]) -> bytes:
        """Serialize rows to JSONL bytes (newline-delimited JSON)."""
        return b"".join(self._serialize_jsonl_chunks(rows))

    def _serialize_jsonl_chunks(self, rows: Sequence[object]) -> Iterator[bytes]:
        """Stream one newline-terminated JSON record per row (as the S3 twin does)."""
        for row in rows:
            try:
                line = json.dumps(row, allow_nan=False)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise AzureBlobRecordSerializationError(type(exc).__name__) from None
            yield f"{line}\n".encode()

    def set_resume_field_resolution(self, resolution_mapping: dict[str, str]) -> None:
        set_resume_field_resolution(self, resolution_mapping)

    def write(self, rows: list[dict[str, Any]], ctx: SinkContext) -> SinkWriteResult:
        del rows, ctx
        raise RuntimeError("AzureBlobSink publication requires the recoverable sink effect coordinator") from None

    def flush(self) -> None:
        """No-op: ``commit_effect`` performs synchronous publication.

        Direct ``write`` publication is forbidden. The recoverable sink-effect
        coordinator owns inspection, intent recording, synchronous commit, and
        reconciliation, so there is no independent buffered state to flush.
        """
        pass

    def close(self) -> None:
        """Release the Azure clients, transport and credential exactly once.

        References are cleared before any close runs, so a raising close is
        not retried by a later call.
        """
        container_client = self._container_client
        service_client = self._service_client
        self._container_client = None
        self._service_client = None
        try:
            if container_client is not None:
                container_client.close()
        finally:
            if service_client is not None:
                self._auth_config.close_blob_service_client(service_client)
