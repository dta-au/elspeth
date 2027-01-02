"""Dataverse sink plugin for ELSPETH.

Writes rows to Microsoft Dataverse entities via OData v4 REST API.
Day-one: upsert-only (PATCH with alternate key). Create and update
modes are deferred per the design spec.
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Literal, NamedTuple, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from elspeth.contracts import Determinism, PluginSchema
from elspeth.contracts.contexts import LifecycleContext, SinkContext
from elspeth.contracts.diversion import OutputRefusalKind, SinkWriteResult
from elspeth.contracts.emitted_option import EmittedToOutput
from elspeth.contracts.enums import CallType
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.http_header_values import reject_http_header
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    FreshMemberReconcileCapability,
    MemberSinkEffectCapability,
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectExecutionPurpose,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
    SinkEffectTargetUnavailableError,
)
from elspeth.contracts.wire_visible_identity import reject_operator_required_placeholder_value
from elspeth.core.canonical import canonical_json
from elspeth.core.url_validation import validate_credential_safe_https_url
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.infrastructure.clients.dataverse import (
    DataverseAuthConfig,
    DataverseClient,
    DataverseClientError,
    DataverseHeaderRefusal,
    DataverseLimiterRefusal,
    DataversePageResponse,
    validate_additional_domain,
)
from elspeth.plugins.infrastructure.config_base import DataPluginConfig
from elspeth.plugins.infrastructure.sample_connection_options import require_deployment_connection_value
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.sinks._diversion_attribution import DiversionAttribution, build_diversion_attribution

# HTTP status codes that may be single-row-attributable when Dataverse also
# provides a structured row-data classification. These statuses alone are not
# enough: Dataverse uses the same 4xx family for sink-wide configuration faults
# such as invalid entity sets, bad API paths, and missing alternate-key setup.
# Status-only failures must raise so misconfigured sinks cannot silently discard
# every row via on_write_failure=discard.
#
# CLOSED LIST — extend only with a status code that is (a) non-retryable and
# (b) attributable to the individual row's request, not the batch or the
# connection. 422 is included even though the client classifies it as
# "Unexpected HTTP status" rather than an explicit client error, because an
# Unprocessable-Entity response is about this row's payload.
_DIVERTABLE_STATUS_CODES: frozenset[int] = frozenset({400, 404, 409, 412, 422})
_ROW_ATTRIBUTABLE_ERROR_CATEGORIES: frozenset[str] = frozenset({"row_data_error"})
_DATAVERSE_ENTITY_SET_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# Reconcile reads a lookup back differently from how it was written: the
# PATCH sends the write-only "<navigation>@odata.bind": "/<entity set>(<id>)",
# while a GET returns "_<attribute>_value": "<id>" (lower-case GUID). The
# attribute's logical name is not derivable from the navigation property (a
# polymorphic lookup's navigation property names its target table; a custom
# one keeps its schema-name case), so reconcile asks Dataverse to annotate each
# lookup value with the navigation property it was set through.
_ODATA_BIND_SUFFIX = "@odata.bind"
_NAVIGATION_PROPERTY_ANNOTATION = "Microsoft.Dynamics.CRM.associatednavigationproperty"
_BIND_REFERENCE_PATTERN: re.Pattern[str] = re.compile(r"^/[A-Za-z_][A-Za-z0-9_]*\(([A-Za-z0-9-]+)\)$")


def _reconciled_property_matches(response: DataversePageResponse, key: str, expected: Any) -> bool:
    """Whether the single record Dataverse returned holds this property of the PATCH payload.

    ``response.rows[0]`` is the Tier-3 GET record; ``key``/``expected`` come
    from our own payload (``_map_row``). A plain column must come back equal.
    A lookup bind must come back as the ``_<attribute>_value`` annotated with
    the same navigation property, holding the bound record id. Dataverse
    returns record GUIDs in lower case, so the bound id is compared lower-cased.
    """
    actual = response.rows[0]
    if not key.endswith(_ODATA_BIND_SUFFIX):
        return key in actual and actual[key] == expected
    reference = _BIND_REFERENCE_PATTERN.fullmatch(expected)
    if reference is None:
        raise FrameworkBugError(f"Dataverse payload bind {key!r} is not a '/<entity>(<id>)' reference built by _map_row")
    navigation_property = key[: -len(_ODATA_BIND_SUFFIX)]
    annotation_suffix = f"@{_NAVIGATION_PROPERTY_ANNOTATION}"
    for actual_key, actual_value in actual.items():
        if actual_key.endswith(annotation_suffix) and actual_value == navigation_property:
            value_key = actual_key[: -len(annotation_suffix)]
            return value_key in actual and actual[value_key] == reference.group(1).lower()
    return False


def _member_authority(ctx: RestrictedSinkEffectContext) -> Callable[[], None]:
    if ctx.before_send is None:
        raise FrameworkBugError("Dataverse member effect requires dispatch authority")
    return ctx.before_send


# Dataverse refuses a PATCH with one of these before it changes the record. 408
# and 425 are left out: they say nothing certain about the request.
_WRITE_REFUSED_STATUS_CODES: frozenset[int] = frozenset({400, 401, 403, 404, 409, 412, 413, 429})


def _unhelpful_lookup_answer(error: DataverseClientError) -> str:
    """Name the answer by its status alone, never by the provider's text."""
    if error.status_code == 400:
        return "HTTP 400; check the key and column names"
    return f"HTTP {error.status_code}" + (" without a readable record" if error.status_code == 200 else "")


def _lookup_was_not_answered(error: DataverseClientError) -> bool:
    """No response, no access, or a busy service: nothing was said about the record."""
    status = error.status_code
    return status is None or status in (401, 403, 408, 429) or status >= 500


def _is_row_attributable_write_error(error: DataverseClientError) -> bool:
    # A local refusal proves this member's PATCH never left the client.
    if isinstance(error, DataverseLimiterRefusal):
        return True
    return (
        not error.retryable and error.status_code in _DIVERTABLE_STATUS_CODES and error.error_category in _ROW_ATTRIBUTABLE_ERROR_CATEGORIES
    )


def _validate_dataverse_entity_set_name(value: object, *, field_name: str) -> str:
    """Require a case-preserving Dataverse EntitySetName with no URI delimiters."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string containing a valid ASCII identifier")
    reject_operator_required_placeholder_value(value, field_name=field_name)
    if _DATAVERSE_ENTITY_SET_NAME_PATTERN.fullmatch(value) is None:
        raise ValueError(
            f"{field_name} must be an ASCII identifier beginning with a letter or underscore "
            "and containing only letters, digits, and underscores"
        )
    return value


# An @odata.bind value sits in the UNQUOTED entity-key position of the bind
# reference (``/entity(value)``), unlike the alternate-key URL where the value
# is a quoted string literal. Row values are Tier-3 data; a value containing
# OData/URI structural characters (e.g. ``abc)/contacts(emailaddress1='x')``)
# could change the bind reference's navigation shape — an injection. Restrict
# bind values to a record-reference key token (alphanumerics + hyphen, which
# covers Dataverse record GUIDs) and reject anything else clearly at the sink
# boundary. Validate-and-reject is safe whether or not Dataverse percent-decodes
# the bind reference; percent-encoding in an unquoted position would not be
# (elspeth-e7d31117df).
_SAFE_LOOKUP_BIND_VALUE: re.Pattern[str] = re.compile(r"[A-Za-z0-9-]+")
_EXAMPLE_ENVIRONMENT_URL = "https://tenant.crm.dynamics.com"
SAMPLE_CONNECTION_VALUES = frozenset({_EXAMPLE_ENVIRONMENT_URL})


class _Refusal(NamedTuple):
    reason: str
    kind: OutputRefusalKind
    type_fields: tuple[str, ...]


class _RowRefusedError(ValueError):
    """This row's own content cannot be sent; its message is the recorded reason."""

    def __init__(self, reason: str, *, kind: OutputRefusalKind = OutputRefusalKind.SCHEMA, type_fields: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.refusal = _Refusal(reason, kind, type_fields)


class _PlannedRow(NamedTuple):
    """One member: either a PATCH body, or the reason why it is refused at preparation and never sent."""

    ordinal: int
    member_effect_id: str | None
    payload: dict[str, object] | None
    refusal: _Refusal | None
    target_hash: str | None

    @property
    def payload_hash(self) -> str | None:
        return None if self.payload is None else stable_hash(self.payload)


class _MemberEffectMaterial(NamedTuple):
    """Plan material recomputed from one member batch, with one row per member in ordinal order."""

    descriptor: ArtifactDescriptor
    payload_hash: str
    plan_hash: str
    rows: tuple[_PlannedRow, ...]


class LookupConfig(BaseModel):
    """Configuration for a lookup field binding."""

    model_config = {"extra": "forbid", "frozen": True}

    target_entity: str = Field(description="Target Dataverse EntitySetName to bind to (e.g., 'accounts')")
    target_field: str = Field(description="Target Dataverse navigation property name (e.g., 'parentcustomerid')")

    @field_validator("target_entity")
    @classmethod
    def validate_target_entity_not_empty(cls, v: str) -> str:
        return _validate_dataverse_entity_set_name(v, field_name="target_entity")

    @field_validator("target_field")
    @classmethod
    def validate_target_field_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("target_field cannot be empty")
        return reject_operator_required_placeholder_value(v.strip(), field_name="target_field")


class DataverseSinkConfig(DataPluginConfig):
    """Configuration for Dataverse sink plugin.

    Extends DataPluginConfig which requires schema configuration.
    """

    _plugin_component_type: ClassVar[str | None] = "sink"

    environment_url: str = Field(
        ...,
        description="Dataverse environment URL supplied by the user for this deployment.",
        repr=False,
    )
    auth: DataverseAuthConfig = Field(
        ...,
        description="Authentication configuration",
    )
    api_version: str = Field(
        default="v9.2",
        description="Dataverse Web API version",
    )

    entity: str = Field(
        ...,
        description="Target Dataverse EntitySetName used in the OData collection path",
    )
    mode: Literal["upsert"] = Field(
        default="upsert",
        description="Write mode (day-one: upsert only)",
    )

    # Field mapping (mandatory — no passthrough)
    field_mapping: Annotated[
        dict[str, str],
        EmittedToOutput("the Dataverse sink writes these values as column names in the target table"),
    ] = Field(
        ...,
        description="Pipeline field → Dataverse column mapping",
    )

    # Key field (required for upsert)
    alternate_key: str = Field(
        ...,
        description="Business key field for upsert (PATCH with alternate key)",
    )

    # Lookup field declarations
    lookups: dict[str, LookupConfig] | None = Field(
        default=None,
        description="Lookup field bindings for navigation properties",
    )

    # Additional SSRF domain patterns
    additional_domains: list[str] | None = Field(
        default=None,
        description="Additional Dataverse domain patterns for SSRF allowlist",
    )

    @field_validator("environment_url")
    @classmethod
    def validate_environment_url_https(cls, v: str) -> str:
        """HTTPS required — same validator as DataverseSourceConfig."""
        return validate_credential_safe_https_url(v, field_name="environment_url")

    @field_validator("environment_url")
    @classmethod
    def require_deployment_environment_url(cls, value: str) -> str:
        return require_deployment_connection_value(value, field_name="environment_url", samples=SAMPLE_CONNECTION_VALUES)

    @field_validator("additional_domains")
    @classmethod
    def validate_additional_domains(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            for pattern in v:
                validate_additional_domain(pattern)
        return v

    @field_validator("entity")
    @classmethod
    def validate_entity_not_empty(cls, v: str) -> str:
        return _validate_dataverse_entity_set_name(v, field_name="entity")

    @field_validator("alternate_key")
    @classmethod
    def validate_alternate_key_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("alternate_key cannot be empty")
        return reject_operator_required_placeholder_value(v.strip(), field_name="alternate_key")

    @model_validator(mode="after")
    def validate_no_outbound_key_collisions(self) -> Self:
        """Reject configs where multiple source fields map to the same Dataverse key.

        Checks three collision types:
        1. Duplicate field_mapping values (two pipeline fields → same Dataverse column)
        2. Duplicate lookup target_field values (two lookups → same navigation property)
        3. Lookup bind key colliding with a field_mapping target
        """
        # 1. field_mapping value uniqueness
        targets = list(self.field_mapping.values())
        seen: dict[str, str] = {}
        for pipeline_field, dv_column in self.field_mapping.items():
            if not dv_column or not dv_column.strip():
                raise ValueError(f"field_mapping target for '{pipeline_field}' cannot be empty")
            reject_operator_required_placeholder_value(dv_column, field_name=f"field_mapping target for '{pipeline_field}'")
            if dv_column in seen:
                raise ValueError(
                    f"field_mapping collision: pipeline fields '{seen[dv_column]}' and "
                    f"'{pipeline_field}' both map to Dataverse column '{dv_column}'"
                )
            seen[dv_column] = pipeline_field

        if self.lookups:
            # 2. lookup target_field uniqueness
            lookup_targets: dict[str, str] = {}
            for pipeline_field, lookup in self.lookups.items():
                bind_key = f"{lookup.target_field}@odata.bind"
                if lookup.target_field in lookup_targets:
                    raise ValueError(
                        f"lookup collision: fields '{lookup_targets[lookup.target_field]}' and "
                        f"'{pipeline_field}' both target navigation property '{lookup.target_field}'"
                    )
                lookup_targets[lookup.target_field] = pipeline_field

                # 3. bind key vs field_mapping target collision
                if bind_key in targets:
                    raise ValueError(
                        f"lookup/field_mapping collision: lookup for '{pipeline_field}' produces "
                        f"bind key '{bind_key}' which collides with a field_mapping target"
                    )

        return self

    @model_validator(mode="after")
    def validate_alternate_key_in_field_mapping(self) -> Self:
        """Reject configs where alternate_key is not in field_mapping values.

        The alternate_key must name a Dataverse column that appears as a value
        in field_mapping (pipeline_field -> dataverse_column). Moved from
        DataverseSink.__init__ so from_dict() catches it (pre-validation /
        engine-validation agreement).
        """
        if self.alternate_key not in self.field_mapping.values():
            raise ValueError(
                f"alternate_key '{self.alternate_key}' not found in field_mapping values. "
                f"The alternate_key must be a Dataverse column that appears as a value in field_mapping. "
                f"Available field_mapping values: {sorted(self.field_mapping.values())}"
            )
        return self

    @model_validator(mode="after")
    def validate_lookup_keys_in_field_mapping(self) -> Self:
        """Reject lookups keyed by a pipeline field that field_mapping does not read.

        ``_map_row`` applies a lookup only while walking ``field_mapping``, so a
        lookup whose key is not a ``field_mapping`` key would validate and then
        never be written: every upsert would silently drop the binding.
        """
        if self.lookups:
            unmapped = sorted(set(self.lookups) - set(self.field_mapping))
            if unmapped:
                raise ValueError(
                    f"lookups keys {unmapped} are not field_mapping keys. A lookup binds the value of a "
                    f"mapped pipeline field; add each lookup key to field_mapping. "
                    f"Available field_mapping keys: {sorted(self.field_mapping)}"
                )
        return self


# Rebuild model to resolve forward references
DataverseSinkConfig.model_rebuild()


class DataverseSink(BaseSink, MemberSinkEffectCapability, FreshMemberReconcileCapability):
    """Write rows to Microsoft Dataverse via OData v4 REST API.

    Day-one supports upsert mode only (PATCH with alternate key).
    PATCH is naturally idempotent — safe for retryable pipelines
    and crash recovery re-runs.
    """

    name = "dataverse"
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:7f62363b8758b503"
    determinism = Determinism.EXTERNAL_CALL
    config_model = DataverseSinkConfig
    idempotent = True  # PATCH upsert is idempotent — safe for retries and crash recovery (engine does not yet read this flag)
    supports_resume = True  # Each row is recorded and looked up by itself, so a resume sends only what is missing
    effect_protocol_version = SINK_EFFECT_PROTOCOL_VERSION
    effect_call_type = CallType.HTTP
    supported_effect_modes = frozenset({"upsert"})
    supported_effect_input_kinds = frozenset({SinkEffectInputKind.PIPELINE_MEMBERS})

    usage_when_to_use: str = (
        "Use for idempotent Dataverse upsert when every row has an explicit field mapping and a stable string alternate "
        "key for the target entity set."
    )
    usage_when_not_to_use: str = (
        "Do not use for create, update, delete, or bulk modes; to keep every one of several rows with the same alternate key; "
        "arbitrary lookup URIs; or "
        "endpoints outside approved Microsoft Dataverse domains."
    )
    example_use: str = (
        """sinks:
  contacts:
    plugin: dataverse
    options:
      environment_url: """
        + _EXAMPLE_ENVIRONMENT_URL
        + """
      auth:
        method: managed_identity
      entity: contacts
      mode: upsert
      field_mapping:
        email: emailaddress1
        full_name: fullname
      alternate_key: emailaddress1
      schema:
        mode: fixed
        fields:
          - "email: str"
          - "full_name: str"
"""
    )
    capability_tags: tuple[str, ...] = ("dataverse", "odata", "crm", "upsert")

    @classmethod
    def _resolve_sink_effect_mode(
        cls,
        config: Mapping[str, object],
        *,
        purpose: SinkEffectExecutionPurpose,
    ) -> ResolvedSinkEffectMode | None:
        del cls
        if purpose is SinkEffectExecutionPurpose.AUDIT_EXPORT:
            return None
        mode: object = "upsert"
        if "mode" in config:
            mode = config["mode"]
        return ResolvedSinkEffectMode(mode) if type(mode) is str else None

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Upserts rows into Microsoft Dataverse via OData using an alternate key.",
                composer_hints=(
                    ComposerHint(
                        "Dataverse sink supports upsert mode only; alternate_key must be one of the field_mapping target columns.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "field_mapping maps pipeline field names to Dataverse column names and must not produce duplicate targets.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "lookups map pipeline fields to navigation-property bindings; avoid collisions with field_mapping targets.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "environment_url must be HTTPS and within the allowed Dataverse domain patterns.", requires_tools=frozenset()
                    ),
                    ComposerHint(
                        "Alternate-key values must be non-empty strings. A row with an empty or non-string key, without a mapped field, or with an invalid lookup value is refused on its own and follows on_write_failure.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "When rows of one write have the same alternate-key value, only the first is sent; the later ones are refused and follow on_write_failure.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Every failed write raises so the engine retries or aborts: row client errors (400/404/409/412/422), auth/authz (401/403), rate limit (429) and 5xx alike. Dataverse errors are not yet classified per row, so on_write_failure never routes them; fix the rows or mapping and rerun.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = DataverseSinkConfig.from_dict(config, plugin_name=self.name)

        # Store config
        self._environment_url = cfg.environment_url
        self._auth_config = cfg.auth
        self._api_version = cfg.api_version
        self._entity = cfg.entity
        self._mode = cfg.mode
        self._field_mapping = cfg.field_mapping
        self._alternate_key = cfg.alternate_key
        self._lookups = cfg.lookups
        self._additional_domains = tuple(cfg.additional_domains) if cfg.additional_domains else ()

        # Schema setup — sinks do NOT coerce (Tier 2 data)
        self._schema_config = cfg.schema_config
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "DataverseSinkRowSchema",
            allow_coercion=False,
        )
        self.input_schema = self._schema_class

        # Required-field enforcement (centralized in SinkExecutor)
        self.declared_required_fields = self._schema_config.get_effective_required_fields()

        # Resolve the pipeline field name for the alternate key.
        # field_mapping is pipeline_field → dataverse_column; we need the reverse.
        # Presence of alternate_key in field_mapping values is guaranteed by
        # DataverseSinkConfig.validate_alternate_key_in_field_mapping model_validator.
        self._alternate_key_pipeline_field: str | None = None
        for pipeline_field, dataverse_col in self._field_mapping.items():
            if dataverse_col == self._alternate_key:
                self._alternate_key_pipeline_field = pipeline_field
                break

        # Lazy-constructed client (needs lifecycle context)
        self._client: DataverseClient | None = None
        # One batch's recomputed plan material, keyed by effect_id and the
        # exact (deep-frozen) effect_input object, so per-member validation
        # recomputes it once per batch instead of once per member (#89).
        self._member_material_cache: tuple[str, SinkEffectPipelineMembersInput, _MemberEffectMaterial] | None = None

    def on_start(self, ctx: LifecycleContext) -> None:
        """Construct credential and DataverseClient."""
        super().on_start(ctx)

        credential = self._auth_config.create_credential()

        # Obtain rate limiter (with null guard)
        limiter = ctx.rate_limit_registry.get_limiter("dataverse_sink") if ctx.rate_limit_registry is not None else None

        self._client = DataverseClient(
            environment_url=self._environment_url,
            credential=credential,
            api_version=self._api_version,
            limiter=limiter,
            additional_domains=self._additional_domains,
            shutdown_event=ctx.shutdown_event,
        )

    def config_named_input_columns(self) -> frozenset[str]:
        """``field_mapping`` keys are the pipeline fields each row is read by (``_map_row``), as written."""
        return super().config_named_input_columns() | frozenset(self._field_mapping)

    def _build_upsert_url(self, key_value: str) -> str:
        """Build PATCH URL for upsert with alternate key.

        URL-encodes entity name, alternate key name, and key value to prevent
        injection via special characters. The key value is first escaped as an
        OData string literal (a single quote is doubled): servers percent-decode
        before parsing OData, so a bare ``%27`` would still end the literal.
        key_value is guaranteed str by the isinstance checks on the effect paths
        (_member_effect_material / _validate_member_effect).
        """
        encoded_entity = urllib.parse.quote(self._entity, safe="")
        encoded_key_name = urllib.parse.quote(self._alternate_key, safe="")
        encoded_value = urllib.parse.quote(key_value.replace("'", "''"), safe="")
        return f"{self._environment_url.rstrip('/')}/api/data/{self._api_version}/{encoded_entity}({encoded_key_name}='{encoded_value}')"

    def _map_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """Apply field mapping and lookup bindings.

        Args:
            row: Pipeline row with normalized field names

        Returns:
            Dataverse-ready payload with OData column names and bind syntax
        """
        payload: dict[str, Any] = {}

        for pipeline_field, dataverse_column in self._field_mapping.items():
            # A field the schema requires is enforced before the sink sees the
            # row. Any other mapped field may be absent from a single row.
            if pipeline_field not in row:
                raise _RowRefusedError(f"mapped field '{pipeline_field}' is missing from the row", kind=OutputRefusalKind.MISSING_FIELD)
            value = row[pipeline_field]

            # Check if this field has a lookup binding
            if self._lookups and pipeline_field in self._lookups:
                lookup = self._lookups[pipeline_field]
                if value is not None:
                    # OData bind syntax: "field@odata.bind": "/entity(guid)".
                    # The value is interpolated into the UNQUOTED key position,
                    # so reject any value that isn't a plain record-reference
                    # token before it can change the bind URI's shape. Mirrors
                    # the offensive alternate_key guard on the effect path: a structurally
                    # unsafe bind value fails clearly at the boundary rather than
                    # producing an ambiguous/injectable outbound payload.
                    bind_value = str(value)
                    if not _SAFE_LOOKUP_BIND_VALUE.fullmatch(bind_value):
                        # Value-free: the value is the row's reference data;
                        # the reason names the field, the target and the rule.
                        raise _RowRefusedError(
                            f"lookup field {pipeline_field!r} (type {type(value).__name__}) is "
                            f"not a valid record reference for @odata.bind to "
                            f"entity {lookup.target_entity!r}: only alphanumerics "
                            f"and hyphens are allowed (e.g. a record GUID). Values "
                            f"with OData/URI structural characters are rejected to "
                            f"prevent bind URI injection."
                        )
                    bind_key = f"{lookup.target_field}@odata.bind"
                    payload[bind_key] = f"/{lookup.target_entity}({bind_value})"
                # None value = don't include bind (leaves lookup unset)
            else:
                payload[dataverse_column] = value

        return payload

    @property
    def _effect_target(self) -> str:
        environment = urllib.parse.urlsplit(self._environment_url)
        assert environment.hostname is not None
        encoded_entity = urllib.parse.quote(self._entity, safe="")
        encoded_api_version = urllib.parse.quote(self._api_version, safe="")
        return f"dataverse://{environment.hostname}/{encoded_entity}?api_version={encoded_api_version}"

    def _row_key(self, member: SinkEffectMember) -> str:
        """Return the row's alternate-key value, or refuse the row.

        The key is the row's business key (an email in the plugin's own
        example), so each reason names the field and the failure kind, never
        the value.
        """
        key_field = self._alternate_key_pipeline_field
        if key_field is None:  # pragma: no cover - config validator establishes it
            raise FrameworkBugError("Dataverse alternate-key pipeline field was not resolved")
        if key_field not in member.row:
            raise _RowRefusedError(f"alternate_key field '{key_field}' is missing from the row", kind=OutputRefusalKind.MISSING_FIELD)
        key_value = member.row[key_field]
        if not isinstance(key_value, str):
            raise _RowRefusedError(
                f"alternate_key field '{key_field}' has a non-string value "
                f"(type {type(key_value).__name__}) — cannot construct PATCH URL for entity '{self._entity}'",
                kind=OutputRefusalKind.WRONG_TYPE,
                type_fields=(key_field,),
            )
        if not key_value.strip():
            raise _RowRefusedError(
                f"alternate_key field '{key_field}' is empty or whitespace-only — cannot construct PATCH URL for entity '{self._entity}'"
            )
        return key_value

    def _planned_row(self, member: SinkEffectMember, keys_to_send: set[str]) -> _PlannedRow:
        """Decide whether this member is sent, and add its key to ``keys_to_send`` when it is.

        The members and their order are durable, so a recovered effect refuses
        the same rows.
        """
        row = deep_thaw(member.row)
        if not isinstance(row, dict):  # pragma: no cover - member contract guarantees a mapping
            raise FrameworkBugError("Dataverse effect member row is not an object")
        target_hash: str | None = None
        try:
            key_value = self._row_key(member)
            target_hash = stable_hash(self._build_upsert_url(key_value))
            # Two rows of one write with the same key name one record: the
            # later PATCH would replace the earlier row's values, and a lookup
            # could not tell which row the record shows. The first row in
            # ordinal order is sent and each later one is refused.
            if key_value in keys_to_send:
                raise _RowRefusedError(
                    f"Dataverse alternate key column '{self._alternate_key}' has the same value as an earlier row "
                    f"of this write; the row was not sent",
                    kind=OutputRefusalKind.REJECTED,
                )
            payload = self._map_row(row)
        except _RowRefusedError as exc:
            return _PlannedRow(member.ordinal, member.member_effect_id, None, exc.refusal, target_hash)
        keys_to_send.add(key_value)
        return _PlannedRow(member.ordinal, member.member_effect_id, payload, None, target_hash)

    def _member_effect_material(
        self,
        effect_id: str,
        effect_input: SinkEffectPipelineMembersInput,
    ) -> _MemberEffectMaterial:
        keys_to_send: set[str] = set()
        rows = tuple(self._planned_row(member, keys_to_send) for member in effect_input.members)
        sent = [row.payload for row in rows if row.payload is not None]
        canonical_payload = canonical_json(sent).encode("utf-8")
        payload_hash = hashlib.sha256(canonical_payload).hexdigest()
        descriptor = ArtifactDescriptor(
            artifact_type="webhook",
            path_or_uri=self._effect_target,
            content_hash=payload_hash,
            size_bytes=len(canonical_payload),
            metadata=MappingProxyType({"row_count": len(sent), "entity": self._entity, "mode": self._mode}),
        )
        bindings_hash = stable_hash(
            [
                {
                    "member_effect_id": row.member_effect_id,
                    "ordinal": row.ordinal,
                    "payload_hash": row.payload_hash,
                    "target_hash": row.target_hash,
                }
                for row in rows
            ]
        )
        plan_hash = stable_hash(
            {
                "bindings_hash": bindings_hash,
                "descriptor_hash": stable_hash(
                    {
                        "artifact_type": descriptor.artifact_type,
                        "content_hash": descriptor.content_hash,
                        "metadata": deep_thaw(descriptor.metadata),
                        "path_or_uri": descriptor.path_or_uri,
                        "size_bytes": descriptor.size_bytes,
                    }
                ),
                "effect_id": effect_id,
                "schema": "dataverse-member-effect-plan-v1",
            }
        )
        return _MemberEffectMaterial(descriptor, payload_hash, plan_hash, rows)

    def inspect_effect(
        self,
        request: SinkEffectInspectionRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectInspection:
        del request, ctx
        return SinkEffectInspection(
            mode=SinkEffectInspectionMode.NO_INSPECTION_REQUIRED,
            reference="no-inspection-required:v1",
            evidence={},
        )

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        del ctx
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:
            raise TypeError("Dataverse effects require pipeline member input")
        descriptor, payload_hash, plan_hash, rows = self._member_effect_material(request.effect_id, request.effect_input)
        accepted_ordinals: list[int] = []
        diverted_ordinals: list[int] = []
        diversion_attribution: list[DiversionAttribution] = []
        for member, planned in zip(request.effect_input.members, rows, strict=True):
            if planned.refusal is None:
                accepted_ordinals.append(member.ordinal)
                continue
            row = deep_thaw(member.row)
            assert isinstance(row, dict)
            self._divert_row(
                row,
                row_index=member.ordinal,
                reason=planned.refusal.reason,
                kind=planned.refusal.kind,
                type_fields=planned.refusal.type_fields,
            )
            diverted_ordinals.append(member.ordinal)
            diversion_attribution.append(build_diversion_attribution(ordinal=member.ordinal, reason=planned.refusal.reason))
        # When every row is refused there is no request to make, so the plan says
        # that nothing is published and no attempt is expected.
        publishes = bool(accepted_ordinals)
        return SinkEffectPlan(
            effect_id=request.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            descriptor_mode=SinkEffectDescriptorMode.PRECOMPUTED if publishes else SinkEffectDescriptorMode.NO_PUBLICATION,
            inspection_mode=request.inspection.mode,
            target=self._effect_target,
            plan_hash=plan_hash,
            payload_hash=payload_hash,
            expected_descriptor=descriptor,
            safe_evidence={
                **({} if publishes else {"publication_kind": "virtual"}),
                "accepted_ordinals": accepted_ordinals,
                "diverted_ordinals": diverted_ordinals,
                "diversion_attribution": [attribution.as_mapping() for attribution in diversion_attribution],
                "member_count": len(rows),
                "member_plans_hash": stable_hash(
                    [
                        {
                            "member_effect_id": row.member_effect_id,
                            "ordinal": row.ordinal,
                            "payload_hash": row.payload_hash,
                        }
                        for row in rows
                    ]
                ),
                "schema": "dataverse-member-effect-plan-v1",
            },
        )

    def _validate_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
    ) -> tuple[str, dict[str, object], ArtifactDescriptor]:
        # The integrity check below still runs for every member; only the
        # recomputation is shared. Identity (not equality) keys the cache:
        # SinkEffectPipelineMembersInput and its members are deep-frozen, so
        # the same object cannot carry different content, and the cache holds
        # a reference so its id cannot be reused.
        cached = self._member_material_cache
        if cached is not None and cached[0] == plan.effect_id and cached[1] is effect_input:
            material = cached[2]
        else:
            material = self._member_effect_material(plan.effect_id, effect_input)
            self._member_material_cache = (plan.effect_id, effect_input, material)
        descriptor, payload_hash, plan_hash, rows = material
        if (
            plan.protocol_version != SINK_EFFECT_PROTOCOL_VERSION
            or plan.input_kind is not SinkEffectInputKind.PIPELINE_MEMBERS
            or plan.descriptor_mode is not SinkEffectDescriptorMode.PRECOMPUTED
            or plan.target != self._effect_target
            or plan.payload_hash != payload_hash
            or plan.plan_hash != plan_hash
            or plan.expected_descriptor != descriptor
        ):
            raise ValueError("Dataverse member effect plan is divergent from the bound input and target")
        if member.ordinal >= len(effect_input.members) or effect_input.members[member.ordinal] != member:
            raise ValueError("Dataverse member does not match its exact stored ordinal")
        if member.member_effect_id is None:
            raise ValueError("Dataverse member effect requires a durable member_effect_id")
        payload = rows[member.ordinal].payload
        if payload is None:
            raise FrameworkBugError("Dataverse member was refused when its write was prepared and must not be sent or looked up")
        return self._build_upsert_url(self._row_key(member)), payload, descriptor

    @staticmethod
    def _member_group_evidence(plan: SinkEffectPlan, classification: str, *, throttle_waits: tuple[float, ...] = ()) -> dict[str, object]:
        evidence: dict[str, object] = {
            "classification": classification,
            "effect_id": plan.effect_id,
            "plan_hash": plan.plan_hash,
            "schema": "dataverse-member-effect-result-v1",
        }
        if throttle_waits:
            # Earlier 429/503 responses can precede either success or a refused retry.
            evidence["throttle_wait_ms"] = [round(wait * 1000) for wait in throttle_waits]
        return evidence

    def commit_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        if self._client is None:
            raise FrameworkBugError("Dataverse client is unavailable — on_start() was not called")
        url, payload, descriptor = self._validate_member_effect(plan, member, effect_input)
        try:
            response = self._client.upsert(url, payload, before_send=_member_authority(ctx))
        except DataverseHeaderRefusal:
            # A header failure stops the member before dispatch. It is never row-attributable.
            reject_http_header()
        except DataverseClientError as exc:
            # A transport failure with uncertain delivery must remain reconcilable.
            if not _is_row_attributable_write_error(exc):
                raise
            evidence = self._member_group_evidence(plan, "diverted", throttle_waits=exc.throttle_waits)
            if isinstance(exc, DataverseLimiterRefusal):
                action = "PATCH retry" if exc.throttle_waits else "PATCH"
                reason = f"Dataverse {action} refused by rate limiter. {exc}"
                evidence["limiter_refusal"] = exc.refusal.to_audit_dict()
            else:
                reason = f"Dataverse PATCH failed with non-retryable HTTP {exc.status_code}: {exc}"
            row = deep_thaw(member.row)
            assert isinstance(row, dict)
            # Live diversion log BEFORE the durable result: fails closed with
            # FrameworkBugError when no on_write_failure policy is configured.
            self._divert_row(row, row_index=member.ordinal, reason=reason, kind=OutputRefusalKind.REJECTED)
            attribution = build_diversion_attribution(ordinal=member.ordinal, reason=reason)
            return SinkEffectCommitResult(
                descriptor=descriptor,
                evidence={
                    **evidence,
                    "diversion_attribution": [attribution.as_mapping()],
                },
                accepted_ordinals=(),
                diverted_ordinals=(member.ordinal,),
            )
        return SinkEffectCommitResult(
            descriptor=descriptor,
            evidence=self._member_group_evidence(plan, "committed", throttle_waits=response.throttle_waits),
            # One record is stored per row, so it names only its own row. The
            # group's partition is read from the durable members.
            accepted_ordinals=(member.ordinal,),
            diverted_ordinals=(),
        )

    def reconcile_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult:
        return self._reconcile_member_lookup(plan, member, effect_input, ctx, fresh=False)

    def write_was_refused(self, statuses: tuple[int, ...]) -> bool:
        return all(status in _WRITE_REFUSED_STATUS_CODES for status in statuses)

    def reconcile_fresh_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult:
        return self._reconcile_member_lookup(plan, member, effect_input, ctx, fresh=True)

    def _reconcile_member_lookup(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
        *,
        fresh: bool,
    ) -> SinkEffectReconcileResult:
        if self._client is None:
            raise FrameworkBugError("Dataverse client is unavailable — on_start() was not called")
        url, expected, descriptor = self._validate_member_effect(plan, member, effect_input)
        first = response = None
        annotations = (_NAVIGATION_PROPERTY_ANNOTATION,)
        check = _member_authority(ctx)
        try:
            first = self._client.get_page(url, annotations=annotations, before_send=check)
            pages = self._client.paginate_odata(first, annotations=annotations, before_send=check) if first.announces_more else (first,)
            for page in pages:
                if page.rows:
                    if response is not None or len(page.rows) != 1:
                        return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "ambiguous"))
                    response = page
                if page.next_link is not None:
                    page.for_source_read()
                elif page.announces_more:
                    raise DataverseClientError("Lookup lacks a usable next link", retryable=False, status_code=page.status_code)
        except DataverseHeaderRefusal:
            reject_http_header()
        except DataverseLimiterRefusal as exc:
            # An unsent lookup cannot establish whether a prior PATCH succeeded.
            raise exc.refusal from None
        except DataverseClientError as exc:
            if first is None and exc.status_code == 404:
                return SinkEffectReconcileResult.not_applied(evidence=self._member_group_evidence(plan, "missing"))
            refused_link = first is not None and exc.error_category == "ssrf_rejected"
            if not refused_link and _lookup_was_not_answered(exc):
                raise SinkEffectTargetUnavailableError(self.name, exc) from exc
            if fresh:
                # No write of this row can have been applied, so nothing is uncertain: the next resume asks again.
                answer = "with an unusable next link" if refused_link else _unhelpful_lookup_answer(exc)
                raise SinkEffectTargetUnavailableError(self.name, exc, answer=answer) from exc
            return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "unverifiable"))
        if response is None:
            return SinkEffectReconcileResult.not_applied(evidence=self._member_group_evidence(plan, "missing"))
        exact = all(_reconciled_property_matches(response, key, value) for key, value in expected.items())
        if not exact:
            if fresh:
                return SinkEffectReconcileResult.not_applied(evidence=self._member_group_evidence(plan, "divergent_unwritten"))
            return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "divergent"))
        return SinkEffectReconcileResult.applied(
            descriptor,
            evidence=self._member_group_evidence(plan, "exact"),
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del plan, ctx
        raise FrameworkBugError("Dataverse publication requires durable member-effect coordination")

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del plan, ctx
        raise FrameworkBugError("Dataverse reconciliation requires durable member-effect coordination")

    def write(self, rows: list[dict[str, Any]], ctx: SinkContext) -> SinkWriteResult:
        del rows, ctx
        raise RuntimeError("DataverseSink publication requires the recoverable sink effect coordinator") from None

    def configure_for_resume(self) -> None:
        """Nothing to change: upsert is the only mode, and delivered rows come back from the effect records."""

    def flush(self) -> None:
        """No-op — Dataverse writes are immediate, no local staging buffer."""
        pass

    def close(self) -> None:
        """Release DataverseClient resources."""
        self._member_material_cache = None
        if self._client is not None:
            self._client.close()
            self._client = None
