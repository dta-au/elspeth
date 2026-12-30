"""
Configuration schemas and pure transformations for Elspeth pipelines.

Uses Pydantic for validation. Plugin-aware loading lives in elspeth.config_loading.

Immutability model (see elspeth-c9a2397270): Pydantic ``frozen=True`` blocks
attribute *reassignment* after construction, but nested containers (option
dicts, route maps, lists) remain mutable in-process. They are deliberately NOT
deep-frozen here: deep-freezing wraps containers in ``MappingProxyType``, which
is not picklable and breaks the ``copy.deepcopy`` used in the loading pipeline.
Deep immutability is instead enforced downstream at the DAG ``NodeInfo`` layer,
where ``config`` is wrapped in ``MappingProxyType`` once the graph is built.
Config is operator-authored (never external-input-driven), and the audit
snapshot is taken from ``settings.model_dump()`` in ``resolve_config()``, so the
residual mutability window is first-party in-process only.
"""

import ast
import re
import warnings
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal, NewType
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError

from elspeth.contracts.audit_export import (
    AUDIT_EXPORT_MAX_CHUNK_BYTES,
    AUDIT_EXPORT_MAX_CHUNK_RECORDS,
    AUDIT_EXPORT_MAX_CHUNKS,
    AUDIT_EXPORT_MAX_TOTAL_BYTES,
    AUDIT_EXPORT_MAX_TOTAL_RECORDS,
    validate_compartment_id,
    validate_content_namespace,
    validate_credential_free_identifier,
)
from elspeth.contracts.audited_url import NO_ADDRESS, AuditedURL, clean_url, fingerprint_of_field
from elspeth.contracts.config.runtime import ResolvedServiceRateLimit
from elspeth.contracts.emitted_option import ENV_VAR_REFERENCE_PATTERN
from elspeth.contracts.enums import UNIQUE_NODE_NAMES_RULE, OutputMode, RunMode
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.security import SecretFingerprintError as SecretFingerprintError
from elspeth.contracts.sink import FAILSINK_ELIGIBLE_PLUGIN_TEXT, validate_raw_csv_headers
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core import dynaconf_normalization, template_materialization
from elspeth.core.dependency_config import CollectionProbeConfig, CommencementGateConfig, DependencyConfig
from elspeth.core.llm_profiles import (
    LLM_PROFILE_PRIVATE_FIELDS,
    LLMProfileSettings,
    LoweredLLMProfileAlias,
    RuntimeLLMProfile,
    lower_llm_profile_options,
    make_lowered_llm_profile_alias,
    require_lowered_llm_profile_alias,
    validate_profile_alias,
)
from elspeth.core.secrets import is_secret_field

DynaconfKeyNormalizer = dynaconf_normalization.DynaconfKeyNormalizer
TemplateFileError = template_materialization.TemplateFileError
TemplateOptionMaterializer = template_materialization.TemplateOptionMaterializer
_lowercase_schema_keys = dynaconf_normalization.lowercase_schema_keys
_merge_dicts_preserving_env_override = dynaconf_normalization.merge_dicts_preserving_env_override
_expand_template_files = template_materialization._expand_template_files

# Reserved edge labels that cannot be used as user-defined routing names.
# "continue" is used for sequential edges, "fork" is a gate-only routing action,
# and "on_success" is used for terminal routing edges in the DAG builder.
# Using these as user-defined labels would cause edge_map collisions in the orchestrator,
# leading to routing events recorded against wrong edges (audit corruption).
_RESERVED_EDGE_LABELS = frozenset({"continue", "fork", "on_success"})

# Names used in node_id generation must stay short enough to fit the
# contracts.types.NODE_ID_MAX_LENGTH audit/storage contract.
# Worst-case generated format overhead is ~25 chars:
#   "{prefix}_{name}_{hash12}"
# so keep {name} <= 38.
_MAX_NODE_NAME_LENGTH = 38

# Connection labels and route labels are engine-owned identifiers.
# Keep them bounded to avoid unbounded memory/key growth.
_MAX_CONNECTION_NAME_LENGTH = 64
_MAX_ROUTE_LABEL_LENGTH = 64

# Known Dynaconf internal keys that are injected into settings and must be
# filtered before passing to Pydantic. These appear as lowercase after
# _lowercase_schema_keys(). Also includes "secrets" which is a valid
# user YAML key handled separately by the CLI (SecretsConfig) before
# load_settings() is called — it is not an ElspethSettings field.
#
# Any key in raw_config that is NEITHER in ElspethSettings.model_fields
# NOR in this set is treated as a user error (e.g., typo) and rejected.
_DYNACONF_INTERNAL_KEYS = frozenset(
    {
        # --- Dynaconf framework injections ---
        # These are settings that Dynaconf injects into its dict output based on
        # constructor parameters and internal state.
        "load_dotenv",
        "environments",
        "settings_files",
        "settings_file",
        "settings_module",
        "merge_enabled",
        "envvar_prefix",
        "envvar_prefix_for_dynaconf",
        "includes",
        "preload",
        "force_env",
        "env",
        "core_loaders",
        "loaders",
        "root_path",
        "validators",
        "encoding",
        # --- YAML keys handled outside ElspethSettings ---
        # "secrets" is handled by SecretsConfig in the CLI, not by ElspethSettings.
        # It passes through Dynaconf but is consumed before Pydantic validation.
        "secrets",
    }
)
# The text limit for in-memory pipeline YAML a user, the composer or the CLI
# supplies. A configuration the web preflight resolved (file-held text
# substituted in) is not judged by this limit: its size is judged as data
# (web/execution/_rendered_pipeline_yaml.py) and its rendering, if any, is
# parsed by load_rendered_pipeline_yaml().
MAX_IN_MEMORY_PIPELINE_YAML_BYTES = 2 * 1024 * 1024
MAX_IN_MEMORY_PIPELINE_YAML_NODES = 10_000
MAX_IN_MEMORY_PIPELINE_YAML_DEPTH = 64


class _BoundedInMemoryYamlLoader(yaml.SafeLoader):
    """SafeLoader variant for web-facing in-memory pipeline YAML."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._elspeth_node_count = 0
        self._elspeth_depth = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        # PyYAML's parser/composer methods are untyped upstream.
        if self.check_event(yaml.events.AliasEvent):  # type: ignore[no-untyped-call]
            event = self.get_event()  # type: ignore[no-untyped-call]
            raise yaml.composer.ComposerError(
                None,
                None,
                "aliases are not permitted in in-memory pipeline YAML",
                event.start_mark,
            )

        self._elspeth_node_count += 1
        if self._elspeth_node_count > MAX_IN_MEMORY_PIPELINE_YAML_NODES:
            raise yaml.composer.ComposerError(
                None,
                None,
                f"YAML node count exceeds the {MAX_IN_MEMORY_PIPELINE_YAML_NODES} node limit",
                self.peek_event().start_mark,  # type: ignore[no-untyped-call]
            )

        self._elspeth_depth += 1
        try:
            if self._elspeth_depth > MAX_IN_MEMORY_PIPELINE_YAML_DEPTH:
                raise yaml.composer.ComposerError(
                    None,
                    None,
                    f"YAML nesting depth exceeds the {MAX_IN_MEMORY_PIPELINE_YAML_DEPTH} level limit",
                    self.peek_event().start_mark,  # type: ignore[no-untyped-call]
                )
            return super().compose_node(parent, index)
        finally:
            self._elspeth_depth -= 1


def load_bounded_pipeline_yaml(yaml_content: str) -> Any:
    """Parse in-memory pipeline YAML with safe construction and local limits."""
    if len(yaml_content.encode("utf-8")) > MAX_IN_MEMORY_PIPELINE_YAML_BYTES:
        raise ValueError(f"YAML content exceeds the {MAX_IN_MEMORY_PIPELINE_YAML_BYTES} byte YAML limit")
    return _load_within_structure_limits(yaml_content)


RenderedPipelineYamlText = NewType("RenderedPipelineYamlText", str)
"""YAML text that :func:`render_pipeline_yaml` wrote from a document in memory."""


def render_pipeline_yaml(document: object) -> RenderedPipelineYamlText:
    """Write a pipeline document as YAML text, every mapping in the order it is declared.

    The order of a mapping is part of the pipeline: the last branch of a union
    merge wins, and sources are read in the order they stand. This is the one
    writer of pipeline YAML in the product
    (``tests/unit/architecture/test_pipeline_text_keeps_the_declared_order.py``).
    """
    return RenderedPipelineYamlText(yaml.dump(document, default_flow_style=False, sort_keys=False))


def load_rendered_pipeline_yaml(rendered: RenderedPipelineYamlText) -> Any:
    """Parse text this process rendered, under every limit but the text byte limit.

    Node count, nesting depth, alias refusal and safe construction apply
    exactly as in :func:`load_bounded_pipeline_yaml`, with the same errors.
    The byte limit does not: the text was rendered here from a document whose
    size its owner judges as data, and the rendered length is not a measure of
    that size (``yaml.dump`` escapes non-ASCII text, so the same prompt renders
    1.2 to 3.3 times longer depending on its language). The argument type is
    produced only by :func:`render_pipeline_yaml`, so YAML a user or the CLI
    supplied cannot reach this loader without a visible cast.
    """
    return _load_within_structure_limits(rendered)


def _load_within_structure_limits(yaml_content: str) -> Any:
    try:
        # Explicit Loader= is intentional: _BoundedInMemoryYamlLoader subclasses
        # SafeLoader and only tightens alias/depth/node limits.
        return yaml.load(yaml_content, Loader=_BoundedInMemoryYamlLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"YAML parse failed: {exc.__class__.__name__}") from exc


def _validate_max_length(value: str, *, field_label: str, max_length: int) -> str:
    """Enforce bounded identifier length for routing/node names."""
    if len(value) > max_length:
        raise ValueError(f"{field_label} exceeds max length {max_length} (got {len(value)})")
    return value


# Node names become identifiers in the DAG and must start with a letter.
_VALID_NODE_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
# Connection/sink names are routing labels — they can start with a digit
# or single underscore (e.g., "123_sink", "_private_sink") but not double
# underscore (checked separately).
_VALID_CONNECTION_NAME_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_-]*$")

RuntimeNodeName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=_MAX_NODE_NAME_LENGTH,
        pattern=_VALID_NODE_NAME_RE.pattern,
    ),
]
"""Runtime-owned processing-node identifier shape shared by authoring boundaries."""


def _validate_node_name_chars(value: str, *, field_label: str) -> None:
    """Enforce character-class restriction on processing node names.

    Node names must start with a letter and contain only letters, digits,
    underscores, and hyphens. This prevents NUL injection, whitespace
    smuggling, unicode confusables, and SQL/shell metacharacters.
    """
    if not _VALID_NODE_NAME_RE.fullmatch(value):
        raise ValueError(
            f"{field_label} '{value}' contains invalid characters. "
            "Node names must start with a letter and contain only letters, digits, underscores, and hyphens."
        )


def validate_runtime_node_name(value: str, *, field_label: str) -> str:
    """Validate and normalize a processing-node name against runtime settings."""
    if not value or not value.strip():
        raise ValueError(f"{field_label} must not be empty")
    normalized = value.strip()
    _validate_max_length(normalized, field_label=field_label, max_length=_MAX_NODE_NAME_LENGTH)
    _validate_node_name_chars(normalized, field_label=field_label)
    if normalized in _RESERVED_EDGE_LABELS:
        raise ValueError(f"{field_label} '{normalized}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
    if normalized.startswith("__"):
        raise ValueError(f"{field_label} '{normalized}' starts with '__', which is reserved for system edges")
    return normalized


def _validate_connection_name_chars(value: str, *, field_label: str) -> None:
    """Enforce character-class restriction on connection/sink names.

    Connection names can start with a letter or digit and contain only
    letters, digits, underscores, and hyphens.
    """
    if not _VALID_CONNECTION_NAME_RE.fullmatch(value):
        raise ValueError(
            f"{field_label} '{value}' contains invalid characters. "
            "Names must start with a letter or digit and contain only letters, digits, underscores, and hyphens."
        )


def _validate_connection_or_sink_name(value: str, *, field_label: str) -> str:
    """Validate user-supplied connection/sink identifiers used for routing."""
    _validate_max_length(value, field_label=field_label, max_length=_MAX_CONNECTION_NAME_LENGTH)
    _validate_connection_name_chars(value, field_label=field_label)
    if value in _RESERVED_EDGE_LABELS:
        raise ValueError(f"{field_label} '{value}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
    if value.startswith("__"):
        raise ValueError(f"{field_label} '{value}' starts with '__', which is reserved for system edges")
    return value


def validate_sink_name(value: str, *, field_label: str = "Sink name") -> str:
    """Validate one sink name against the exact runtime settings contract."""

    if value != value.lower():
        raise ValueError(f"{field_label} '{value}' must be lowercase. Suggested fix: '{value.lower()}'.")
    _validate_max_length(value, field_label=field_label, max_length=_MAX_NODE_NAME_LENGTH)
    _validate_connection_name_chars(value, field_label=field_label)
    if value in _RESERVED_EDGE_LABELS:
        raise ValueError(f"{field_label} '{value}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
    if value.startswith("__"):
        raise ValueError(f"{field_label} '{value}' starts with '__', which is reserved for system edges")
    return value


_ENV_VAR_NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
"""Valid POSIX environment-variable name: leading letter/underscore, then word chars.

Anchored with \\A...\\Z (not ^...$): $ matches just before a trailing newline, so
"NAME\\n" would otherwise be wrongly accepted.
"""

_APPROVED_KEYVAULT_HOST_SUFFIXES: tuple[str, ...] = (
    ".vault.azure.net",  # Azure public cloud
    ".vault.azure.cn",  # Azure China (Mooncake)
    ".vault.usgovcloudapi.net",  # Azure US Government
    ".vault.microsoftazure.de",  # Azure Germany (legacy)
)
"""Approved Azure Key Vault DNS suffixes across the public and sovereign clouds.

A ``keyvault`` ``vault_url`` host must end with one of these (elspeth-7572facbc6).
This is the always-on floor that keeps a settings file from aiming a
``DefaultAzureCredential``-backed client at an arbitrary host; a deployment may
tighten further to exact URLs via the ``ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS``
allowlist enforced at the loader boundary (core/security/config_secrets.py).
Each suffix carries a leading dot so a look-alike host such as
``my-vault.vault.azure.net.attacker.com`` cannot pass. Private Link keeps the
public ``{vault}.vault.azure.net`` host (only DNS resolution changes), so it is
already covered.
"""


def _contains_control_character(value: str) -> bool:
    return any(ord(char) < 0x20 or char == "\x7f" for char in value)


class SecretsConfig(BaseModel):
    """Configuration for secret loading.

    Secrets can come from environment variables (default) or Azure Key Vault.
    Key Vault authentication uses Azure DefaultAzureCredential (Managed Identity,
    Azure CLI login, or service principal environment variables).

    When using Key Vault, an explicit mapping from env var names to Key Vault
    secret names is required.

    IMPORTANT: vault_url must be a literal HTTPS URL. Environment variable
    references like ${AZURE_KEYVAULT_URL} are NOT supported because secrets
    must be loaded before environment variable resolution occurs.

    Example (env - default):
        secrets:
          source: env  # Uses .env file and environment variables

    Example (keyvault):
        secrets:
          source: keyvault
          vault_url: https://my-vault.vault.azure.net
          mapping:
            AZURE_OPENAI_KEY: azure-openai-key
            ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key
    """

    model_config = {"frozen": True, "extra": "forbid"}

    source: Literal["env", "keyvault"] = Field(
        default="env",
        description="Secret source: 'env' (environment variables) or 'keyvault' (Azure Key Vault)",
    )
    vault_url: str | None = Field(
        default=None,
        description="Azure Key Vault URL - must be literal HTTPS URL, no ${VAR} allowed",
    )
    mapping: dict[str, str] = Field(
        default_factory=dict,
        description="Mapping from env var names to Key Vault secret names",
    )

    @field_validator("vault_url", mode="before")
    @classmethod
    def validate_vault_url_format(cls, v: Any) -> Any:
        """Validate vault_url is a valid HTTPS URL without env var references.

        Note: mode="before" means this receives raw input before Pydantic type coercion.
        The return type is Any because we pass through non-strings for Pydantic to reject.
        """
        if v is None:
            return v

        # Let Pydantic handle type coercion for non-strings
        # This runs mode="before", so YAML like `vault_url: 123` arrives as int
        if not isinstance(v, str):
            return v  # Pydantic will reject with clean "str type expected" error

        # Normalize edge whitespace up front so the value we VALIDATE is the value
        # we STORE. urlparse silently drops leading whitespace (and a trailing tab)
        # while parsing, so without this a value like " https://x.vault.azure.net"
        # passes every host/component check on its parsed form yet is persisted —
        # and later handed to the DefaultAzureCredential-backed client — with the
        # stray whitespace intact. Stripping only removes edge whitespace, so it
        # can never turn a rejected host into an accepted one (elspeth-7572facbc6).
        v = v.strip()
        if _contains_control_character(v):
            raise ValueError("vault_url must not contain control characters")

        # P0-3: Reject ${VAR} references (chicken-egg problem)
        if "${" in v:
            raise ValueError(
                "vault_url cannot contain ${VAR} references. "
                "Use a literal URL like 'https://my-vault.vault.azure.net'. "
                "Environment variables are resolved AFTER secrets are loaded."
            )

        # Validate URL format
        try:
            parsed = urlparse(v)
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid URL: {v}") from e

        if not parsed.scheme or not parsed.netloc:
            raise ValueError(f"Invalid URL: {v}")

        # P0-3: Require HTTPS
        if parsed.scheme.lower() != "https":
            raise ValueError(f"vault_url must use HTTPS protocol, got: {parsed.scheme}://")

        # A Key Vault address is a host only: no userinfo, no non-standard port, no
        # path/query/fragment, and its host ends in an approved Key Vault suffix.
        if parsed.username or parsed.password:
            raise ValueError(f"vault_url must not contain userinfo (user:pass@), got: {v}")
        try:
            port = parsed.port
        except ValueError as e:
            raise ValueError(f"vault_url has an invalid port: {v}") from e
        if port not in (None, 443):
            raise ValueError(f"vault_url must not specify a non-standard port, got port {port}")
        if parsed.path not in ("", "/"):
            raise ValueError(f"vault_url must not contain a path, got: {parsed.path!r}")
        if parsed.query:
            raise ValueError(f"vault_url must not contain a query string, got: {v}")
        if parsed.fragment:
            raise ValueError(f"vault_url must not contain a fragment, got: {v}")
        host = parsed.hostname or ""
        if not any(host.endswith(suffix) for suffix in _APPROVED_KEYVAULT_HOST_SUFFIXES):
            raise ValueError(
                f"vault_url host {host!r} is not an approved Azure Key Vault endpoint "
                f"(must end with one of {list(_APPROVED_KEYVAULT_HOST_SUFFIXES)})."
            )

        # Normalize: strip trailing slash
        return v.rstrip("/")

    @field_validator("mapping")
    @classmethod
    def validate_mapping_env_var_names(cls, v: dict[str, str]) -> dict[str, str]:
        """Reject invalid environment-variable names before any Key Vault I/O.

        Mapping keys become ``os.environ[name] = value`` assignments in the
        sequential apply phase (core/security/config_secrets.py). Python rejects
        a name containing ``=`` with ValueError and an empty name with OSError,
        and the apply loop sets entries one at a time — so a valid entry ahead of
        an invalid one would mutate process env before the late failure, despite
        the apply phase's atomicity comment. Reject malformed names mechanically
        at config-construction time. (elspeth-1afd07cb77)
        """
        for env_var_name in v:
            if not _ENV_VAR_NAME_RE.match(env_var_name):
                raise ValueError(
                    f"secrets mapping key {env_var_name!r} is not a valid environment variable name (must match [A-Za-z_][A-Za-z0-9_]*)"
                )
        return v

    @model_validator(mode="after")
    def validate_keyvault_requirements(self) -> "SecretsConfig":
        """Validate that keyvault source has required fields."""
        if self.source == "keyvault":
            if not self.vault_url:
                raise ValueError("vault_url is required when source is 'keyvault'")
            if not self.mapping:
                raise ValueError("mapping is required when source is 'keyvault' (cannot be empty)")
        return self


class TriggerConfig(BaseModel):
    """Trigger configuration for aggregation batches.

    Per plugin-protocol.md: Multiple triggers can be combined (first one to fire wins).
    The engine evaluates all configured triggers after each accept and fires when
    ANY condition is met.

    Trigger types:
    - count: Fire after N rows accumulated
    - timeout: Fire after N seconds since first accept
    - condition: Fire when expression evaluates to true (batch-level metrics only)
    - end_of_source: Implicit, represented by omitting trigger or using {}

    Note: end_of_source is IMPLICIT - always checked at source exhaustion.
    It is not configured here because it always applies.

    Condition Context:
        Trigger conditions evaluate at BATCH level, not row level. Available variables:
        - batch_count: Number of rows accumulated in current batch (int)
        - batch_age_seconds: Time elapsed since first row accepted (float)

        Individual row data is NOT accessible in trigger conditions. For row-level
        routing decisions, use Gates instead of triggers.

        Time-based condition fire times are sampled-at-evaluation: under
        "first to fire wins", a condition's fire time is the first instant it
        was OBSERVED true (bounded by poll cadence), never a computed
        crossing instant. A condition truly crossing between polls can lose
        to a timeout that fired in the gap — that is the defined semantic.

    Example YAML (combined triggers):
        trigger:
          count: 1000           # Fire after 1000 rows
          timeout_seconds: 3600         # Or after 1 hour
          condition: "row['batch_count'] >= 100 and row['batch_age_seconds'] < 30"  # Or batch metrics

    Example YAML (end-of-source only):
        aggregations:
          - name: final_summary
            plugin: batch_stats
            # trigger omitted: flushes remaining batch when the source completes
    """

    model_config = {"frozen": True, "extra": "forbid"}

    count: int | None = Field(
        default=None,
        gt=0,
        description="Fire after N rows accumulated",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description="Fire after N seconds since first accept",
    )
    condition: str | None = Field(
        default=None,
        description="Fire when expression evaluates to true (batch-level: batch_count, batch_age_seconds)",
    )

    @field_validator("condition")
    @classmethod
    def validate_condition_expression(cls, v: str | None) -> str | None:
        """Validate condition is a valid boolean expression at config time.

        Per CLAUDE.md Three-Tier Trust Model: trigger config is "our data" (Tier 1).
        Non-boolean expressions must be rejected at config time, not silently coerced.
        """
        if v is None:
            return v

        if v.strip() == "end_of_source":
            raise ValueError(
                "end_of_source is not a trigger.condition expression. End-of-source flush is implicit; "
                "omit trigger or use trigger: {} for end-of-source-only aggregation."
            )

        from elspeth.core.expression_parser import (
            ExpressionParser,
            ExpressionSecurityError,
            ExpressionSyntaxError,
        )

        try:
            parser = ExpressionParser(v)
        except ExpressionSyntaxError as e:
            raise ValueError(f"Invalid condition syntax: {e}") from e
        except ExpressionSecurityError as e:
            raise ValueError(f"Forbidden construct in condition: {e}") from e

        # Trigger conditions are batch-level only: row may only expose these keys.
        allowed_row_keys = frozenset({"batch_count", "batch_age_seconds"})

        def _extract_string_key(node: ast.AST) -> str | None:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            return None

        parsed = ast.parse(v, mode="eval")
        invalid_keys: set[str] = set()

        for node in ast.walk(parsed):
            key: str | None = None

            # row['key']
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "row":
                key = _extract_string_key(node.slice)
                if key is None:
                    raise ValueError(
                        "Trigger condition row keys must be string literals. Allowed keys: row['batch_count'], row['batch_age_seconds']."
                    )

            # row.get('key') / row.get('key', default)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "row"
                and node.func.attr == "get"
                and node.args
            ):
                key = _extract_string_key(node.args[0])
                if key is None:
                    raise ValueError(
                        "Trigger condition row.get() keys must be string literals. "
                        "Allowed keys: row['batch_count'], row['batch_age_seconds']."
                    )

            if key is None:
                continue
            if key not in allowed_row_keys:
                invalid_keys.add(key)

        if invalid_keys:
            invalid_display = ", ".join(sorted(repr(key) for key in invalid_keys))
            raise ValueError(
                "Trigger condition references unsupported row keys: "
                f"{invalid_display}. Allowed keys: row['batch_count'], row['batch_age_seconds']."
            )

        # Reject non-boolean expressions
        # Per docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust
        # Model, our data gets no coercion — an `if bool(result)` truth test is
        # forbidden here.
        if not parser.is_boolean_expression():
            raise ValueError(
                f"Trigger condition must be a boolean expression that returns True/False. "
                f"Got: {v!r} which returns a non-boolean value. "
                f"Use comparisons (>=, ==, etc.) or boolean operators (and, or, not) "
                f"to create conditions like: row['batch_count'] >= 100"
            )
        return v

    @property
    def has_count(self) -> bool:
        """Whether count trigger is configured."""
        return self.count is not None

    @property
    def has_timeout(self) -> bool:
        """Whether timeout trigger is configured."""
        return self.timeout_seconds is not None

    @property
    def has_condition(self) -> bool:
        """Whether condition trigger is configured."""
        return self.condition is not None


class AggregationSettings(BaseModel):
    """Aggregation configuration for batching rows.

    Aggregations collect rows until a trigger fires, then process the batch.
    The engine evaluates trigger conditions - plugins only accept/reject rows.

    Output modes:
    - passthrough: Batch releases all accepted rows unchanged
    - transform: Batch applies a transform function to produce results

    A batch whose transform returns an error fails as a WHOLE: every
    buffered input row goes to the ``on_error`` sink with its original
    values (``discard`` records them failed without writing them anywhere).

    Example YAML:
        aggregations:
          - name: amount_stats
            plugin: batch_stats
            input: amounts
            on_success: stats_out
            on_error: quarantine
            trigger:
              count: 100
            output_mode: transform
            expected_output_count: 1  # Optional: validate N->1 aggregation
            options:
              schema: {mode: observed}
              value_field: amount
              compute_mean: true
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Aggregation identifier (unique within pipeline)")
    plugin: str = Field(description="Plugin name to instantiate")
    input: str = Field(description="Named input connection from an upstream producer")
    on_success: str | None = Field(
        default=None,
        description="Connection name or sink name for aggregation output",
    )
    on_error: str = Field(
        description=(
            "Sink that receives every input row of a batch whose flush fails (each row routed with its original "
            "values and the batch-level reason), or 'discard' to record those rows failed without routing them"
        ),
    )
    trigger: TriggerConfig = Field(
        default_factory=TriggerConfig,
        description="Optional early flush triggers. Omit or use {} for end-of-source-only aggregation.",
    )
    output_mode: OutputMode = Field(
        default=OutputMode.TRANSFORM,
        description="How batch produces output rows",
    )
    expected_output_count: int | None = Field(
        default=None,
        description="Optional exact output row count for output_mode='transform' (the default); omit for 'passthrough'.",
    )
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Plugin-specific configuration options",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate aggregation name is not empty or reserved."""
        if not v or not v.strip():
            raise ValueError("Aggregation name must not be empty")
        v = v.strip()
        _validate_max_length(v, field_label="Aggregation name", max_length=_MAX_NODE_NAME_LENGTH)
        _validate_node_name_chars(v, field_label="Aggregation name")
        if v in _RESERVED_EDGE_LABELS:
            raise ValueError(f"Aggregation name '{v}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
        if v.startswith("__"):
            raise ValueError(f"Aggregation name '{v}' starts with '__', which is reserved for system edges")
        return v

    @field_validator("input")
    @classmethod
    def validate_input(cls, v: str) -> str:
        """Validate input connection name is not empty."""
        if not v or not v.strip():
            raise ValueError("Aggregation input connection must not be empty")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Aggregation input connection name")

    @field_validator("on_error")
    @classmethod
    def validate_on_error(cls, v: str) -> str:
        """Ensure on_error is a valid sink name or 'discard'.

        Mirrors ``TransformSettings.validate_on_error``: the value becomes the
        ``__error_<name>__`` DIVERT edge's target, so it is admitted by the
        same label rules at parse time.
        """
        if not v.strip():
            raise ValueError("on_error must be a sink name or 'discard'")
        value = v.strip()
        if value == "discard":
            return value
        return _validate_connection_or_sink_name(value, field_label="Aggregation on_error sink name")

    @field_validator("on_success")
    @classmethod
    def validate_on_success(cls, v: str | None) -> str | None:
        """Ensure on_success is not empty string."""
        if v is not None and not v.strip():
            raise ValueError("on_success must be a connection name, sink name, or omitted entirely")
        if v is None:
            return None
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Aggregation on_success connection name")

    @model_validator(mode="after")
    def validate_expected_output_count_mode(self) -> "AggregationSettings":
        """Reject a count that the selected aggregation mode does not enforce."""
        error = self.output_mode.expected_output_count_error(self.expected_output_count)
        if error is not None:
            raise ValueError(error)
        return self


class GateSettings(BaseModel):
    """Gate configuration for config-driven routing.

    Gates are defined in YAML and evaluated by the engine using ExpressionParser.
    The condition expression determines routing; route labels map to destinations.

    Example YAML:
        gates:
          - name: quality_check
            input: scored
            condition: "row['confidence'] >= 0.85"
            on_error: review_sink
            routes:
              "true": quality_ok
              "false": review_sink
          - name: parallel_analysis
            input: quality_ok
            condition: "True"
            on_error: discard
            routes:
              "true": fork
              "false": discard
            fork_to:
              - path_a
              - path_b
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Gate identifier (unique within pipeline)")
    input: str = Field(description="Named input connection from an upstream producer")
    condition: str = Field(description="Expression to evaluate (validated by ExpressionParser)")
    routes: dict[str, str] = Field(
        max_length=32,
        description="Maps route labels to destinations (connection name, sink name, 'fork', or virtual 'discard')",
    )
    on_error: str = Field(
        description="A sink name, 'discard', or — from inside a bound region — that region's closer "
        "for rows whose condition cannot be evaluated or gives no configured route",
    )
    fork_to: list[str] | None = Field(
        default=None,
        max_length=32,
        description="List of paths for fork operations",
    )

    @model_validator(mode="before")
    @classmethod
    def require_on_error(cls, data: Any) -> Any:
        if type(data) is not dict or ("on_error" in data and data["on_error"] is not None):
            return data
        raw_name = data["name"] if "name" in data else None
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "<unnamed>"
        raise ValueError(
            f"Gate '{name}' is missing required field 'on_error'. Set on_error to a sink name "
            "that receives the rows the gate cannot route, or to 'discard' to send them to no output."
        )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate gate name is not empty or reserved."""
        if not v or not v.strip():
            raise ValueError("Gate name must not be empty")
        v = v.strip()
        _validate_max_length(v, field_label="Gate name", max_length=_MAX_NODE_NAME_LENGTH)
        _validate_node_name_chars(v, field_label="Gate name")
        if v in _RESERVED_EDGE_LABELS:
            raise ValueError(f"Gate name '{v}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
        if v.startswith("__"):
            raise ValueError(f"Gate name '{v}' starts with '__', which is reserved for system edges")
        return v

    @field_validator("input")
    @classmethod
    def validate_input(cls, v: str) -> str:
        """Validate input connection name is not empty."""
        if not v or not v.strip():
            raise ValueError("Gate input connection must not be empty")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Gate input connection name")

    @field_validator("condition")
    @classmethod
    def validate_condition_expression(cls, v: str) -> str:
        """Validate that condition is a valid expression at config time."""
        from elspeth.core.expression_parser import (
            ExpressionParser,
            ExpressionSecurityError,
            ExpressionSyntaxError,
        )

        try:
            ExpressionParser(v)
        except ExpressionSyntaxError as e:
            raise ValueError(f"Invalid condition syntax: {e}") from e
        except ExpressionSecurityError as e:
            raise ValueError(f"Forbidden construct in condition: {e}") from e
        return v

    @field_validator("routes")
    @classmethod
    def validate_routes(cls, v: dict[str, str]) -> dict[str, str]:
        """Routes must have at least one entry with valid destinations.

        Also validates that route labels don't use reserved edge labels,
        which would cause edge_map collisions in the orchestrator.

        Note: Sink destinations are NOT restricted to identifier-like names.
        Sink names can be any valid dict key (including hyphenated names like "my-sink").
        The DAG builder validates that destinations are actual sink keys at graph
        compilation time (ExecutionGraph.from_plugin_instances), which provides better error
        messages referencing available sinks.
        """
        if not v:
            raise ValueError("routes must have at least one entry")

        for label, destination in v.items():
            if not label:
                raise ValueError("Route labels must not be empty")
            _validate_connection_or_sink_name(label, field_label="Route label")

            # "fork" is consumed by fork_to branch wiring; "discard" is a
            # virtual terminal gate destination resolved during DAG build.
            if destination in {"fork", "discard"}:
                continue
            if destination == "continue":
                raise ValueError("Route destination 'continue' has been removed. Use an explicit connection name or sink name.")
            # Sink/connection-name validation is structural. Resolution to an
            # actual sink or producer happens during DAG compilation.
            _validate_connection_or_sink_name(
                destination,
                field_label=f"Route destination for label '{label}'",
            )
        return v

    @field_validator("on_error")
    @classmethod
    def validate_on_error(cls, v: str) -> str:
        """Validate the name or 'discard'. DAG compilation resolves sinks and closers."""
        if not v.strip():
            raise ValueError("on_error must be a sink name or 'discard'")
        value = v.strip()
        if value == "discard":
            return value
        return _validate_connection_or_sink_name(value, field_label="Gate on_error sink name")

    @field_validator("fork_to")
    @classmethod
    def validate_fork_to_labels(cls, v: list[str] | None) -> list[str] | None:
        """Validate fork branch names don't use reserved edge labels.

        Fork branches become edge labels in the DAG, so they must not collide
        with reserved labels like 'continue'.
        """
        if v is None:
            return v
        if not v:
            # An empty list is not "no fork": ``_GateEntry.__post_init__``
            # rejects an empty tuple, and it must never get that far — a
            # settings-level rejection is a structured verdict; the builder's
            # is a crash (elspeth-2ed41f0a4a).
            raise ValueError("fork_to must not be an empty list; omit it (or use null) for no fork")

        stripped = []
        for branch in v:
            if not branch or not branch.strip():
                raise ValueError("Fork branch names must not be empty")
            value = branch.strip()
            _validate_connection_or_sink_name(value, field_label="Fork branch name")
            stripped.append(value)
        return stripped

    @model_validator(mode="after")
    def validate_fork_consistency(self) -> "GateSettings":
        """Ensure fork_to is provided when routes use 'fork' destination."""
        has_fork_route = any(dest == "fork" for dest in self.routes.values())
        if has_fork_route and not self.fork_to:
            raise ValueError("fork_to is required when any route destination is 'fork'")
        if self.fork_to and not has_fork_route:
            raise ValueError("fork_to is only valid when a route destination is 'fork'")
        return self

    @model_validator(mode="after")
    def validate_boolean_routes(self) -> "GateSettings":
        """Validate route labels match the condition's return type.

        Boolean expressions (comparisons, and/or, not) must use "true"/"false"
        as route labels. Using labels like "above"/"below" for a condition like
        `row['amount'] > 1000` is a config error - the expression evaluates to
        True/False, not "above"/"below".
        """
        from elspeth.core.expression_parser import ExpressionParser

        parser = ExpressionParser(self.condition)
        if parser.is_boolean_expression():
            route_labels = set(self.routes.keys())
            expected_labels = {"true", "false"}

            # Check for common mistakes
            if route_labels != expected_labels:
                missing = expected_labels - route_labels
                extra = route_labels - expected_labels

                # Build helpful error message
                msg_parts = [f"Gate '{self.name}' has a boolean condition ({self.condition!r}) but route labels don't match."]

                if extra:
                    msg_parts.append(f"Found labels {sorted(extra)!r} but boolean expressions evaluate to True/False, not these values.")
                if missing:
                    msg_parts.append(f"Missing required labels: {sorted(missing)!r}.")
                msg_parts.append('Use routes: {"true": <destination>, "false": <destination>}')

                raise ValueError(" ".join(msg_parts))
        elif parser.is_provably_non_routable():
            # The expression statically returns a numeric value, which GateExecutor
            # cannot turn into a route label (it accepts only bool or str). Reject at
            # config time because every row would fail.
            raise ValueError(
                f"Gate '{self.name}' condition ({self.condition!r}) statically returns a numeric value, "
                f"which can never be a route label. Gate conditions must evaluate to a boolean "
                f'(routes "true"/"false") or to a string route label.'
            )

        return self

    # NOTE: routes dict and fork_to list are mutable containers on a frozen model.
    # Pydantic frozen=True prevents attribute reassignment but not container mutation.
    # Runtime immutability is enforced at the DAG builder level (dag.py line ~1320-1323)
    # where NodeInfo.config is wrapped in MappingProxyType. Freezing here would break
    # copy.deepcopy() used in the config loading pipeline (MappingProxyType is not picklable).


class CoalesceSettings(BaseModel):
    """Configuration for coalesce (token merging) operations.

    Coalesce merges tokens from parallel fork paths back into a single token.
    Tokens are correlated by row_id (same source row that was forked).

    Memory Implications:
        When using 'require_all' or 'quorum' policies, tokens arriving early
        are held in memory waiting for their siblings. If one branch consistently
        fails before reaching coalesce, the other branches' tokens will be held
        until flush_pending() is called at end-of-source.

        For high-volume pipelines with unreliable branches:
        - Consider 'best_effort' with timeout for faster memory release
        - Consider 'first' to avoid holding tokens entirely
        - Monitor rows_coalesce_failed counter for excessive failures

    Example YAML:
        coalesce:
          - name: merge_analysis
            branches:
              - sentiment_path
              - entity_path
            policy: require_all
            merge: union

          - name: quorum_merge
            branches:
              - fast_model
              - slow_model
              - fallback_model
            policy: quorum
            quorum_count: 2
            merge: nested
            timeout_seconds: 30
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Unique identifier for this coalesce point")
    branches: dict[str, str] = Field(
        min_length=2,
        description="Branch identity → input connection mapping. List format normalized to identity dict.",
    )

    @field_validator("branches", mode="before")
    @classmethod
    def normalize_branches(cls, v: Any) -> dict[str, str]:
        """Normalize list format to identity dict.

        branches: [a, b] becomes branches: {a: a, b: b}
        This is config ergonomics — list is cleaner when no transforms are needed.

        Rejects duplicate branch names in list form — dict comprehension
        would silently discard them, hiding a config error.
        """
        if isinstance(v, list):
            if len(v) != len(set(v)):
                dupes = sorted({b for b in v if v.count(b) > 1})
                raise ValueError(f"Duplicate branch names in list: {dupes}")
            return {b: b for b in v}
        return v  # type: ignore[no-any-return]  # Pydantic validates dict[str, str]

    policy: Literal["require_all", "quorum", "best_effort", "first"] = Field(
        default="require_all",
        description="How to handle partial arrivals",
    )
    merge: Literal["union", "nested", "select"] = Field(
        default="union",
        description="How to combine row data from branches",
    )
    union_collision_policy: Literal["last_wins", "first_wins", "fail"] = Field(
        default="last_wins",
        description=(
            "How to resolve field-level collisions during union merge. "
            "'last_wins' (default) keeps the value from the last branch in declaration order — current behavior. "
            "'first_wins' keeps the first branch's value. "
            "'fail' fails the row's merge group (reason union_field_collision) when any field collides; a collision certain "
            "from config (two branches that both guarantee the name on every merge) is refused at build. "
            "Note: 'fail' treats any field-name overlap as a collision, even if both branches produced the same value — "
            "collision detection is name-based, not value-based. "
            "Only meaningful when merge='union'; ignored for nested and select. "
            "Orthogonal to 'policy' (arrival policy): this field controls field-level conflict resolution within a single merged row, "
            "while 'policy' controls how branch-level arrival failures are handled. They are independent axes."
        ),
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        # allow_inf_nan=False closes the `inf` hole that `gt=0` leaves open:
        # CoalesceExecutor.check_timeouts compares `elapsed > timeout_seconds`,
        # so an infinite timeout silently disables the sweep instead of
        # bounding the wait — and best_effort/quorum, which require a timeout to
        # resolve, are left without a working one. NaN is already rejected by
        # gt=0 (nan > 0 is False).
        allow_inf_nan=False,
        description="Max wait time (required for best_effort, optional for quorum)",
    )
    quorum_count: int | None = Field(
        default=None,
        gt=0,
        description="Minimum branches required (required for quorum policy)",
    )
    select_branch: str | None = Field(
        default=None,
        description="Which branch to take for 'select' merge strategy",
    )
    on_success: str | None = Field(
        default=None,
        description="Sink name for coalesce output. Required when coalesce is terminal (no downstream transforms).",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate coalesce name is not empty or reserved."""
        if not v or not v.strip():
            raise ValueError("Coalesce name must not be empty")
        value = v.strip()
        _validate_max_length(value, field_label="Coalesce name", max_length=_MAX_NODE_NAME_LENGTH)
        _validate_node_name_chars(value, field_label="Coalesce name")
        if value in _RESERVED_EDGE_LABELS:
            raise ValueError(f"Coalesce name '{value}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
        if value.startswith("__"):
            raise ValueError(f"Coalesce name '{value}' starts with '__', which is reserved for system edges")
        return value

    @field_validator("branches")
    @classmethod
    def validate_branch_names(cls, v: dict[str, str]) -> dict[str, str]:
        """Ensure coalesce branch names (keys) and input connections (values) are valid."""
        validated: dict[str, str] = {}
        for branch_name, input_connection in v.items():
            if not branch_name or not branch_name.strip():
                raise ValueError("Coalesce branch names must not be empty")
            if not input_connection or not input_connection.strip():
                raise ValueError(f"Coalesce branch '{branch_name}' input connection must not be empty")
            key = branch_name.strip()
            val = input_connection.strip()
            _validate_connection_or_sink_name(key, field_label="Coalesce branch name")
            _validate_connection_or_sink_name(val, field_label=f"Coalesce branch '{key}' input connection")
            # min_length=2 is enforced on the raw mapping, so trimming must not
            # be allowed to collapse two declared branches into one — branch
            # count is the join contract (require_all/quorum arity), not a
            # cosmetic detail.
            if key in validated:
                raise ValueError(f"Coalesce branch names collide after trimming whitespace: '{key}' is declared twice")
            validated[key] = val
        return validated

    @model_validator(mode="after")
    def validate_policy_requirements(self) -> "CoalesceSettings":
        """Validate policy-specific requirements."""
        if self.policy == "quorum" and self.quorum_count is None:
            raise ValueError(f"Coalesce '{self.name}': quorum policy requires quorum_count")
        if self.policy == "quorum" and self.quorum_count is not None and self.quorum_count > len(self.branches):
            raise ValueError(
                f"Coalesce '{self.name}': quorum_count ({self.quorum_count}) cannot exceed number of branches ({len(self.branches)})"
            )
        # Warn when quorum_count == len(branches) — this is runtime-equivalent to
        # require_all but may confuse users expecting quorum semantics. The warning
        # helps surface the equivalence at config time rather than runtime.
        if self.policy == "quorum" and self.quorum_count is not None and self.quorum_count == len(self.branches):
            warnings.warn(
                f"Coalesce '{self.name}': quorum_count ({self.quorum_count}) equals branch count — "
                f"this is equivalent to policy='require_all'. Consider using require_all "
                f"for clearer intent.",
                UserWarning,
                stacklevel=2,
            )
        if self.policy == "best_effort" and self.timeout_seconds is None:
            raise ValueError(f"Coalesce '{self.name}': best_effort policy requires timeout_seconds")
        return self

    @model_validator(mode="after")
    def validate_merge_requirements(self) -> "CoalesceSettings":
        """Validate merge strategy requirements."""
        if self.merge == "select" and self.select_branch is None:
            raise ValueError(f"Coalesce '{self.name}': select merge strategy requires select_branch")
        if self.select_branch is not None and self.select_branch not in self.branches:
            raise ValueError(
                f"Coalesce '{self.name}': select_branch '{self.select_branch}' must be one of the expected branches: {sorted(self.branches.keys())}"
            )
        return self

    @field_validator("on_success")
    @classmethod
    def validate_on_success(cls, v: str | None) -> str | None:
        """Ensure on_success sink name is not empty or system-reserved."""
        if v is not None and not v.strip():
            raise ValueError("on_success must be a sink name or omitted entirely")
        if v is None:
            return None
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Coalesce on_success sink name")

    @property
    def has_all_branch_semantics(self) -> bool:
        """Whether this coalesce requires all branches to arrive for successful merge.

        Returns True for:
        - policy='require_all' (explicit all-branch requirement)
        - policy='quorum' with quorum_count == len(branches) (implicit all-branch)

        This property determines which merge semantics to use:
        - True → OR/union semantics (any branch's guarantee is in merged row)
        - False → AND/intersection semantics (only common guarantees survive)

        The quorum=N case is runtime-equivalent to require_all when N == branch_count:
        _should_merge() waits for all branches, _evaluate_after_loss() fails on any loss.
        Build-time validation must use the same semantics for equivalent configs.
        """
        return self.policy == "require_all" or (self.policy == "quorum" and self.quorum_count == len(self.branches))


def input_copy_error(source_count: int, snapshot_for_resume: bool) -> str | None:
    """The same input-copy rule applies to a draft and to executable settings."""
    if source_count > 1 and snapshot_for_resume is True:
        return "Keep a copy of the input works with one input only. Take the switch off, or use one input."
    return None


class SourceSettings(BaseModel):
    """Source plugin configuration per architecture.

    on_success is at the settings level, not inside plugin options.
    Source must declare where valid rows go.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    plugin: str = Field(description="Plugin name (csv, json, text, etc.)")
    on_success: str = Field(
        ...,  # Required - no default
        description="Connection name or sink name for rows that pass source validation",
    )
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Plugin-specific configuration options",
    )

    @field_validator("on_success")
    @classmethod
    def validate_on_success(cls, v: str) -> str:
        """Ensure on_success is not empty."""
        if not v or not v.strip():
            raise ValueError("Source on_success must be a connection name or sink name")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Source on_success connection name")


class RowUnionSettings(BaseModel):
    """Configuration for row_union (fork-branch UNION ALL) barriers.

    row_union is a correlated, same-row_id, N->N barrier over declared fork
    branches (elspeth-a5b86149d4 product decision, 2026-07-16). It waits for
    every declared branch of a row's fork group, then releases the original
    branch tokens as one indivisible group in declared branch order. It does
    NOT merge fields, deduplicate rows, or synthesize a wide row — payloads
    pass through untouched. v1 arrival policy is require_all only; lost,
    duplicate, or late branches fail the whole group closed with no partial
    release.

    Contrast with its siblings:
    - coalesce: correlated N->1 FIELD merge of fork siblings.
    - queue: UNcorrelated stream interleave with no group semantics.

    Example YAML:
        row_unions:
          - name: variant_union
            branches:
              control_branch: control_scored
              treatment_branch: treatment_scored
            on_success: experiment_in
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Unique identifier for this row_union barrier")
    branches: dict[str, str] = Field(
        min_length=2,
        description="Branch identity → input connection mapping. List format normalized to identity dict. Declared order is the group release order.",
    )

    @field_validator("branches", mode="before")
    @classmethod
    def normalize_branches(cls, v: Any) -> dict[str, str]:
        """Normalize list format to identity dict, rejecting duplicates.

        branches: [a, b] becomes branches: {a: a, b: b}. Duplicate branch
        names in list form are rejected — a dict comprehension would
        silently discard them, hiding a config error.
        """
        if isinstance(v, list):
            if len(v) != len(set(v)):
                dupes = sorted({b for b in v if v.count(b) > 1})
                raise ValueError(f"Duplicate branch names in list: {dupes}")
            return {b: b for b in v}
        return v  # type: ignore[no-any-return]  # Pydantic validates dict[str, str]

    on_success: str = Field(
        description="Connection the released group continues on (one output contract for all branches)",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        # allow_inf_nan=False closes the `inf` hole that `gt=0` leaves open:
        # RowUnionExecutor.check_timeouts compares `elapsed > timeout_seconds`,
        # so an infinite timeout silently disables the sweep instead of
        # bounding the wait. NaN is already rejected by gt=0 (nan > 0 is False).
        allow_inf_nan=False,
        description="Max wait for the full group; on timeout the whole group fails closed. None = wait until end-of-source flush.",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate row_union name is not empty, reserved, or system-prefixed."""
        if not v or not v.strip():
            raise ValueError("row_union name must not be empty")
        value = v.strip()
        _validate_max_length(value, field_label="row_union name", max_length=_MAX_NODE_NAME_LENGTH)
        _validate_node_name_chars(value, field_label="row_union name")
        if value in _RESERVED_EDGE_LABELS:
            raise ValueError(f"row_union name '{value}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
        if value.startswith("__"):
            raise ValueError(f"row_union name '{value}' starts with '__', which is reserved for system edges")
        return value

    @field_validator("branches")
    @classmethod
    def validate_branch_names(cls, v: dict[str, str]) -> dict[str, str]:
        """Ensure row_union branch names (keys) and input connections (values) are valid."""
        validated: dict[str, str] = {}
        for branch_name, input_connection in v.items():
            if not branch_name or not branch_name.strip():
                raise ValueError("row_union branch names must not be empty")
            if not input_connection or not input_connection.strip():
                raise ValueError(f"row_union branch '{branch_name}' input connection must not be empty")
            key = branch_name.strip()
            val = input_connection.strip()
            _validate_connection_or_sink_name(key, field_label="row_union branch name")
            _validate_connection_or_sink_name(val, field_label=f"row_union branch '{key}' input connection")
            # min_length=2 is enforced on the raw mapping, so trimming must not
            # be allowed to collapse two declared branches into one — group size
            # is the barrier's release contract, not a cosmetic detail.
            if key in validated:
                raise ValueError(f"row_union branch names collide after trimming whitespace: '{key}' is declared twice")
            validated[key] = val
        return validated

    @field_validator("on_success")
    @classmethod
    def validate_on_success(cls, v: str) -> str:
        """Ensure on_success names a usable connection.

        Unlike coalesce, on_success is required and must name a processing
        connection: the DAG builder rejects a row_union whose on_success names
        a sink (terminal group release is not supported in v1).
        """
        if not v or not v.strip():
            raise ValueError("row_union on_success must not be empty")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="row_union on_success connection name")


class CollectorSettings(BaseModel):
    """Configuration for a collector — the EXPAND-group closer (barrier-scopes spec §2/§3).

    A collector is a barrier, not an aggregation: it buffers every member of
    ONE bound EXPAND group and flushes on end_of_group ONLY. It reuses the
    batch-transform plugin contract (the same plugins aggregations use) but
    deliberately has NO trigger config — count/timeout/condition are
    inexpressible on a closer (a timeout on a closer converts a liveness bug
    into a silently short group; spec §5). Flush order is the opener's
    expansion ordinal, never arrival order. It also has no ``on_error`` route:
    plugin failure is a whole-group verdict settled through scope policy and
    nesting.

    Example YAML:
        collectors:
          - name: page_stitcher
            plugin: stitch_pages
            input: pages
            on_success: assembled_out
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Unique identifier for this collector (drives node IDs and audit records)")
    plugin: str = Field(description="Batch-transform plugin name (same plugin contract as aggregations)")
    input: str = Field(description="Named input connection the bound region's members arrive on")
    on_success: str = Field(description="Connection name or sink name for the flushed group output")
    options: dict[str, Any] = Field(default_factory=dict, description="Plugin-specific configuration options")

    @model_validator(mode="before")
    @classmethod
    def reject_on_error(cls, data: Any) -> Any:
        """Reject the deleted collector route with its structural replacement."""
        if type(data) is not dict or "on_error" not in data:
            return data
        raw_name = data["name"] if "name" in data else None
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "<unnamed>"
        raise ValueError(
            f"Collector '{name}' does not accept on_error. Collector failures are whole-group "
            "verdicts settled through scope policy and nesting. Remove on_error."
        )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate collector name is not empty or reserved."""
        if not v or not v.strip():
            raise ValueError("Collector name must not be empty")
        value = v.strip()
        _validate_max_length(value, field_label="Collector name", max_length=_MAX_NODE_NAME_LENGTH)
        _validate_node_name_chars(value, field_label="Collector name")
        if value in _RESERVED_EDGE_LABELS:
            raise ValueError(f"Collector name '{value}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
        if value.startswith("__"):
            raise ValueError(f"Collector name '{value}' starts with '__', which is reserved for system edges")
        return value

    @field_validator("input")
    @classmethod
    def validate_input(cls, v: str) -> str:
        """Validate input connection name is not empty."""
        if not v or not v.strip():
            raise ValueError("Collector input connection must not be empty")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Collector input connection name")

    @field_validator("on_success")
    @classmethod
    def validate_on_success(cls, v: str) -> str:
        """Ensure on_success is a valid connection or sink name."""
        if not v.strip():
            raise ValueError("Collector on_success must be a connection name or sink name")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Collector on_success connection name")


class ScopeSettings(BaseModel):
    """A declared EXPAND-group binding: opener (multi-row transform) → closer (collector).

    The scope is the build-time closer binding for a multi-row expansion
    (barrier-scopes spec §2/§3). The opener must be a multi-row transform
    (creates_tokens=True — builder-enforced, since config time cannot see
    plugin attributes); the closer MUST be a collectors: entry. policy is
    REQUIRED with no default (spec §3): the author decides whether a lost
    member fails the group.

    Example YAML:
        scopes:
          - name: document_pages
            opener: pdf_explode
            closer: page_stitcher
            policy: require_all
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Scope identifier (scope_id in audit vocabulary)")
    opener: str = Field(description="Multi-row transform (creates_tokens=True) that opens the group")
    closer: str = Field(description="Collector that closes the group; MUST name a collectors: entry")
    policy: Literal["require_all", "best_effort"] = Field(
        description="Group arrival policy. REQUIRED — no default (spec §3). quorum/first are deferred (spec decision 15).",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate scope name is not empty or reserved."""
        if not v or not v.strip():
            raise ValueError("Scope name must not be empty")
        value = v.strip()
        _validate_max_length(value, field_label="Scope name", max_length=_MAX_NODE_NAME_LENGTH)
        _validate_node_name_chars(value, field_label="Scope name")
        if value in _RESERVED_EDGE_LABELS:
            raise ValueError(f"Scope name '{value}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
        return value

    @field_validator("opener", "closer")
    @classmethod
    def validate_endpoint_names(cls, v: str) -> str:
        """Scope endpoints must be non-empty node names."""
        if not v or not v.strip():
            raise ValueError("Scope opener/closer must not be empty")
        value = v.strip()
        _validate_node_name_chars(value, field_label="Scope endpoint name")
        return value


class QueueSettings(BaseModel):
    """Pass-through scheduling queue declared as a DAG fan-in node.

    Queues are coordination points only in v1. They do not merge row data,
    join source schemas, or alter token identity.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    description: str | None = Field(
        default=None,
        description="Optional operator-facing description for the queue.",
    )


class TransformSettings(BaseModel):
    """Transform plugin configuration per architecture.

    Note: Gate routing is now config-driven only (see GateSettings).
    Plugin-based gates were removed - use the gates: section instead.

    Declarative DAG wiring fields:
        name: User-facing wiring label. Drives node IDs in the DAG and
            appears in Landscape audit records. Must be unique across all
            processing nodes (transforms, gates, aggregations, coalesce).
        input: Named input connection. Declares which upstream node's
            on_success output feeds this transform. Matched by the DAG
            builder to create explicit edges (no positional inference).
        on_success: Lifted from options layer (3a3f-A). Sink name or
            connection name for successfully processed rows.
        on_error: Lifted from options layer alongside on_success.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Unique identifier for this transform (drives node IDs and audit records)")
    plugin: str = Field(description="Plugin name")
    input: str = Field(description="Named input connection from an upstream producer")
    on_success: str = Field(
        description="Connection name or sink name for successfully processed rows",
    )
    on_error: str = Field(
        description="A sink name, 'discard', or — from inside a bound region — that region's closer "
        "(coalesce/row_union/collector name; spec §7 rule 9) for rows that cannot be processed",
    )
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Plugin-specific configuration options",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate transform name is not empty or reserved."""
        return validate_runtime_node_name(v, field_label="Transform name")

    @field_validator("input")
    @classmethod
    def validate_input(cls, v: str) -> str:
        """Validate input connection name is not empty."""
        if not v or not v.strip():
            raise ValueError("Transform input connection must not be empty")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Transform input connection name")

    @field_validator("on_success")
    @classmethod
    def validate_on_success(cls, v: str) -> str:
        """Ensure on_success is a valid connection or sink name."""
        if not v.strip():
            raise ValueError("on_success must be a connection name or sink name")
        value = v.strip()
        return _validate_connection_or_sink_name(value, field_label="Transform on_success connection name")

    @field_validator("on_error")
    @classmethod
    def validate_on_error(cls, v: str) -> str:
        """Ensure on_error is a valid sink name or 'discard'."""
        if not v.strip():
            raise ValueError("on_error must be a sink name or 'discard'")
        value = v.strip()
        if value == "discard":
            return value
        return _validate_connection_or_sink_name(value, field_label="Transform on_error sink name")


class SinkSettings(BaseModel):
    """Sink plugin configuration per architecture."""

    model_config = {"frozen": True, "extra": "forbid", "hide_input_in_errors": True}

    plugin: str = Field(description="Plugin name (csv, json, database, etc.)")
    options: dict[str, Any] = Field(
        repr=False,
        default_factory=dict,
        description="Plugin-specific configuration options",
    )
    on_write_failure: str = Field(
        ...,  # Required — no default
        description=(
            "Per-row write failure handling. Required — pipeline author must decide: "
            "'discard' to drop with audit record, or a sink name to divert to failsink "
            f"(must be {FAILSINK_ELIGIBLE_PLUGIN_TEXT} plugin)."
        ),
    )

    @model_validator(mode="after")
    def _validate_csv_headers(self) -> "SinkSettings":
        validate_raw_csv_headers(self.plugin, self.options)
        return self

    @field_validator("on_write_failure")
    @classmethod
    def validate_on_write_failure(cls, v: str) -> str:
        """Ensure on_write_failure is not empty."""
        if not v or not v.strip():
            raise ValueError("on_write_failure must be a sink name or 'discard'")
        value = v.strip()
        if value == "discard":
            return value
        return _validate_connection_or_sink_name(value, field_label="Sink on_write_failure sink name")


class AuditExportContentStoreSettings(BaseModel):
    """Credential-free durable-store policy for immutable export snapshots."""

    model_config = {"frozen": True, "extra": "forbid"}

    content_store_id: str
    namespace: str
    root: Path
    policy_version: str = Field(min_length=1, max_length=64)
    retention_days: int = Field(gt=0, le=36_500)
    durability: Literal["fsync", "replicated"]

    @field_validator("content_store_id")
    @classmethod
    def validate_content_store_id(cls, value: str) -> str:
        return validate_credential_free_identifier(value, "content_store_id")

    @field_validator("namespace")
    @classmethod
    def validate_namespace(cls, value: str) -> str:
        return validate_content_namespace(value)

    @field_validator("root", mode="before")
    @classmethod
    def validate_root(cls, value: object) -> object:
        if not isinstance(value, (str, Path)):
            raise TypeError("content store root must be a filesystem path")
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or path.parts[:2] != (".elspeth", "audit-export-content-store"):
            raise ValueError("content store root must be inside the code-owned .elspeth/audit-export-content-store root")
        if path.exists():
            if not path.is_dir():
                raise ValueError("content store root must be a directory")
            if path.stat().st_mode & 0o077:
                raise ValueError("content store root must be private (no group/world permissions)")
        return path


class LandscapeExportSettings(BaseModel):
    """Target-independent audit snapshot identity and bounded resources."""

    model_config = {"frozen": True, "extra": "forbid"}

    enabled: bool = False
    sink: str | None = None
    format: Literal["csv", "json"] = "csv"
    signing_mode: Literal["unsigned", "hmac_sha256"] = "unsigned"
    authentication_policy: Literal["optional", "required"] = "optional"
    signer_key_id: str = "UNSIGNED"
    signing_secret_ref: str | None = None
    signer_rotation_policy: Literal["multi_version", "single_export"] = "multi_version"
    exporter_version: Literal["landscape-exporter-auth-v2"] = "landscape-exporter-auth-v2"
    auth_events: Literal["omitted", "deployment_snapshot"] = "omitted"
    compartment_id: str | None = None
    serialization_version: Literal["audit-export-v4"] = "audit-export-v4"
    chunking_algorithm_version: str = Field(default="record-framing-v1", min_length=1, max_length=64)
    include_raw_error_rows: bool = False
    total_record_limit: int | None = Field(default=None, gt=0, le=AUDIT_EXPORT_MAX_TOTAL_RECORDS)
    total_byte_limit: int | None = Field(default=None, gt=0, le=AUDIT_EXPORT_MAX_TOTAL_BYTES)
    chunk_limit: int | None = Field(default=None, gt=0, le=AUDIT_EXPORT_MAX_CHUNKS)
    per_chunk_record_limit: int | None = Field(default=None, gt=0, le=AUDIT_EXPORT_MAX_CHUNK_RECORDS)
    per_chunk_byte_limit: int | None = Field(default=None, gt=0, le=AUDIT_EXPORT_MAX_CHUNK_BYTES)
    spool_root: Path | None = None
    content_store: AuditExportContentStoreSettings | None = None

    @field_validator("signer_key_id")
    @classmethod
    def validate_signer_key_id(cls, value: str) -> str:
        if value == "UNSIGNED":
            return value
        return validate_credential_free_identifier(value, "signer_key_id")

    @field_validator("signing_secret_ref")
    @classmethod
    def validate_signing_secret_ref(cls, value: str | None) -> str | None:
        if value is not None and _ENV_VAR_NAME_RE.fullmatch(value) is None:
            raise ValueError("signing_secret_ref must be an exact environment secret reference name")
        return value

    @field_validator("compartment_id")
    @classmethod
    def validate_compartment_marking(cls, value: str | None) -> str | None:
        if value is not None:
            validate_compartment_id(value)
        return value

    @field_validator("spool_root", mode="before")
    @classmethod
    def validate_spool_root(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, (str, Path)):
            raise TypeError("spool_root must be a filesystem path")
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or path.parts[:2] != (".elspeth", "audit-export-spool"):
            raise ValueError("spool_root must be inside the code-owned private .elspeth/audit-export-spool root")
        if path.exists():
            if not path.is_dir():
                raise ValueError("spool_root must be a directory")
            if path.stat().st_mode & 0o077:
                raise ValueError("spool_root must be private (no group/world permissions)")
        return path

    @model_validator(mode="after")
    def validate_snapshot_policy(self) -> "LandscapeExportSettings":
        if self.authentication_policy == "required" and self.signing_mode != "hmac_sha256":
            raise ValueError("required audit export authentication forbids unsigned signing_mode")
        if self.signing_mode == "unsigned":
            if self.signer_key_id != "UNSIGNED":
                raise ValueError("unsigned signing requires the typed UNSIGNED signer identity")
            if self.signing_secret_ref is not None:
                raise ValueError("unsigned signing forbids signing secret resolution")
        else:
            if self.signer_key_id == "UNSIGNED":
                raise ValueError("hmac_sha256 signer_key_id cannot use the reserved UNSIGNED identity")
            if self.signing_secret_ref is None:
                raise ValueError("hmac_sha256 signing requires a signing secret reference")

        required = (
            ("signing_mode", self.signing_mode),
            ("total_record_limit", self.total_record_limit),
            ("total_byte_limit", self.total_byte_limit),
            ("chunk_limit", self.chunk_limit),
            ("per_chunk_record_limit", self.per_chunk_record_limit),
            ("per_chunk_byte_limit", self.per_chunk_byte_limit),
            ("spool_root", self.spool_root),
            ("content_store", self.content_store),
            ("compartment_id", self.compartment_id),
        )
        if self.enabled:
            missing = [name for name, value in required if value is None or (name == "signing_mode" and name not in self.model_fields_set)]
            if missing:
                raise ValueError(f"enabled audit export requires explicit fields: {', '.join(missing)}")
        if all(value is not None for _name, value in required):
            assert self.total_record_limit is not None
            assert self.total_byte_limit is not None
            assert self.chunk_limit is not None
            assert self.per_chunk_record_limit is not None
            assert self.per_chunk_byte_limit is not None
            if self.per_chunk_record_limit > self.total_record_limit:
                raise ValueError("per_chunk_record_limit cannot exceed total_record_limit")
            if self.per_chunk_byte_limit > self.total_byte_limit:
                raise ValueError("per_chunk_byte_limit cannot exceed total_byte_limit")
            if self.total_record_limit > self.chunk_limit * self.per_chunk_record_limit:
                raise ValueError("total_record_limit exceeds configured chunk record capacity")
            if self.total_byte_limit > self.chunk_limit * self.per_chunk_byte_limit:
                raise ValueError("total_byte_limit exceeds configured chunk byte capacity")
            if self.total_byte_limit < self.total_record_limit:
                raise ValueError("total_byte_limit must allow at least one byte per accepted record")
        return self

    @property
    def sign(self) -> bool:
        return self.signing_mode == "hmac_sha256"

    def public_snapshot_config(self) -> dict[str, object]:
        """Return exactly the target-independent snapshot-shaping fields."""
        if self.exporter_version != "landscape-exporter-auth-v2":
            raise ValueError("exporter_version must be landscape-exporter-auth-v2")
        if self.per_chunk_byte_limit is None or self.per_chunk_record_limit is None:
            raise ValueError("audit export chunk limits are not configured")
        public_config = {
            "chunking_algorithm_version": self.chunking_algorithm_version,
            "export_format": self.format,
            "exporter_version": self.exporter_version,
            "include_raw_error_rows": self.include_raw_error_rows,
            "per_chunk_byte_limit": self.per_chunk_byte_limit,
            "per_chunk_record_limit": self.per_chunk_record_limit,
            "serialization_version": self.serialization_version,
            "signer_key_id": self.signer_key_id,
            "signing_mode": self.signing_mode,
        }
        public_config["auth_events"] = self.auth_events
        if self.compartment_id is None:
            raise ValueError("compartment_id is required for landscape-exporter-auth-v2")
        public_config["compartment_id"] = self.compartment_id
        return public_config

    def assert_signer_rotation_allowed(self, *, existing_signer_key_id: str) -> None:
        validate_credential_free_identifier(existing_signer_key_id, "existing_signer_key_id")
        if existing_signer_key_id != self.signer_key_id and self.signer_rotation_policy == "single_export":
            raise ValueError("single_export rotation policy refuses a different signer_key_id")


class LandscapeSettings(BaseModel):
    """Landscape audit system configuration per architecture."""

    model_config = {"frozen": True, "extra": "forbid", "hide_input_in_errors": True}

    enabled: bool = Field(default=True, description="Reserved — Landscape recording is always active (audit trail is mandatory)")

    @field_validator("enabled")
    @classmethod
    def _reject_disabled(cls, v: bool) -> bool:
        if not v:
            raise ValueError(
                "landscape.enabled=false is not supported — the audit trail is mandatory. "
                "Disabling Landscape recording would violate the auditability standard."
            )
        return v

    backend: Literal["sqlite", "sqlcipher", "postgresql"] = Field(
        default="sqlite",
        description="Database backend type (sqlcipher requires the 'security' extra)",
    )
    # NOTE: Using str instead of Path - Path mangles PostgreSQL DSNs
    # (pathlib interprets // as a UNC path).
    # Default lives under data/ alongside the other system DBs (sessions.db,
    # auth.db, runs/audit.db) so ad-hoc CLI/MCP runs don't scatter a separate
    # state/ tree. Kept distinct from the web's data/runs/audit.db to avoid
    # SQLite write-contention with the long-running web service; examples and
    # explicit deployments override this in their own settings.yaml.
    url: str = Field(
        default="sqlite:///./data/audit.db",
        repr=False,
        description="Full SQLAlchemy database URL",
    )
    encryption_key_env: str = Field(
        default="ELSPETH_AUDIT_KEY",
        description="Environment variable holding the SQLCipher passphrase (backend=sqlcipher only)",
    )
    export: LandscapeExportSettings = Field(
        default_factory=LandscapeExportSettings,
        description="Post-run audit export configuration",
    )
    dump_to_jsonl: bool = Field(
        default=False,
        description="Write an append-only JSONL change journal for emergency backup",
    )
    dump_to_jsonl_path: str | None = Field(
        default=None,
        description="JSONL change journal path. SQLite derives it from landscape.url when omitted. PostgreSQL requires an explicit path.",
    )
    dump_to_jsonl_fail_on_error: bool = Field(
        default=False,
        description="Fail database startup if committed JSONL journal backlog cannot be published",
    )
    dump_to_jsonl_include_payloads: bool = Field(
        default=False,
        description="Inline payload store contents in the JSONL journal (request/response bodies)",
    )
    dump_to_jsonl_payload_base_path: str | None = Field(
        default=None,
        description="Optional payload store base path for inlining payloads (default: payload_store.base_path)",
    )

    @field_validator("url")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        """Validate database URL format at config time.

        Catches malformed URLs early (fail-fast) rather than at first DB access.
        Uses SQLAlchemy's own URL parser for accurate validation.
        """
        from elspeth.contracts.database_url import validate_database_url_format

        return validate_database_url_format(v)

    @model_validator(mode="after")
    def validate_backend_url_consistency(self) -> "LandscapeSettings":
        """Enforce that backend and URL scheme agree.

        Prevents split-brain configs where backend declares one database
        type while the URL opens another. SQLCipher uses sqlite:// URLs
        with a passphrase — the scheme is 'sqlite' for both backends.
        """
        from elspeth.contracts.database_dialect import DATABASE_DRIVERS
        from elspeth.contracts.database_url import parse_database_url

        parsed = parse_database_url(self.url)
        base_scheme = DATABASE_DRIVERS[parsed.drivername]
        allowed = ("sqlite" if self.backend == "sqlcipher" else self.backend,)
        if base_scheme not in allowed:
            raise ValueError(
                f"backend={self.backend!r} requires URL scheme {' or '.join(repr(s) for s in allowed)}, got {parsed.drivername!r}"
            )
        return self


class ConcurrencySettings(BaseModel):
    """Parallel processing configuration per architecture."""

    model_config = {"frozen": True, "extra": "forbid"}

    max_workers: int = Field(
        default=4,
        gt=0,
        description="Maximum parallel workers (default 4, production typically 16)",
    )


class DatabaseSettings(BaseModel):
    """Database connection configuration."""

    model_config = {"frozen": True, "extra": "forbid", "hide_input_in_errors": True}

    url: str = Field(description="SQLAlchemy database URL", repr=False)
    pool_size: int = Field(default=5, gt=0, description="Connection pool size")
    echo: bool = Field(default=False, description="Echo SQL statements")


class ServiceRateLimit(BaseModel):
    """Rate limit configuration for a specific service."""

    model_config = {"frozen": True, "extra": "forbid"}

    requests_per_minute: int | None = Field(default=None, gt=0, description="Override the default requests per minute")
    limiter_wait_seconds: float | None = Field(
        default=None, strict=True, gt=0, allow_inf_nan=False, description="Override the default limiter wait cap"
    )


class RateLimitSettings(BaseModel):
    """Configuration for rate limiting external calls.

    Example YAML:
        rate_limit:
          enabled: true
          default_requests_per_minute: 60
          persistence_path: ./rate_limits.db
          services:
            openai:
              requests_per_minute: 100
            weather_api:
              requests_per_minute: 120
    """

    model_config = {"frozen": True, "extra": "forbid"}

    enabled: bool = Field(default=True, description="Enable rate limiting for external calls")
    default_requests_per_minute: int = Field(default=60, gt=0, description="Requests per minute unless overridden for a service")
    default_limiter_wait_seconds: float | None = Field(
        default=None,
        strict=True,
        gt=0,
        allow_inf_nan=False,
        description="Maximum limiter wait in seconds unless overridden, null for no cap",
    )
    persistence_path: str | None = Field(default=None, description="SQLite path for cross-process limits")
    services: dict[str, ServiceRateLimit] = Field(default_factory=dict, description="Per-service rate limit configurations")

    def get_service_config(self, service_name: str) -> ResolvedServiceRateLimit:
        """Resolve rate and wait cap independently."""
        return ResolvedServiceRateLimit.from_overrides(
            self.services.get(service_name), self.default_requests_per_minute, self.default_limiter_wait_seconds
        )


class CheckpointSettings(BaseModel):
    """Configuration for crash recovery checkpointing.

    A checkpoint is made after an output write is durable, at most one per
    write however many rows it holds. It keeps the trigger times of open
    batches; finished rows are recorded with the write itself, so no frequency
    loses them.
    - every_row: at the first row of every write.
    - every_n: at the first row of a write that completes a multiple of N rows.
    - aggregation_only: the same as every_row today.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    enabled: bool = True
    frequency: Literal["every_row", "every_n", "aggregation_only"] = "every_row"
    checkpoint_interval: int | None = Field(default=None, gt=0)  # Required if frequency == "every_n"

    @model_validator(mode="after")
    def validate_interval(self) -> "CheckpointSettings":
        if self.frequency == "every_n" and self.checkpoint_interval is None:
            raise ValueError("checkpoint_interval required when frequency='every_n'")
        return self


class RetrySettings(BaseModel):
    """Retry behavior configuration."""

    model_config = {"frozen": True, "extra": "forbid"}

    max_attempts: int = Field(default=3, gt=0, description="Maximum total attempts, including the first attempt")
    initial_delay_seconds: float = Field(default=1.0, ge=0.01, description="Initial backoff delay")
    max_delay_seconds: float = Field(default=60.0, ge=0.1, description="Maximum backoff delay")
    exponential_base: float = Field(default=2.0, gt=1.0, description="Exponential backoff base")


class PayloadStoreSettings(BaseModel):
    """Payload store configuration."""

    model_config = {"frozen": True, "extra": "forbid"}

    backend: str = Field(default="filesystem", description="Storage backend type")
    base_path: Path = Field(
        default=Path(".elspeth/payloads"),
        description="Base path for filesystem backend",
    )
    shared: bool = Field(
        default=False,
        strict=True,
        description="Use bounded shared-filesystem retries for CLI payload reads and treat unresolved visibility as transient.",
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_payload_retention(cls, data: object) -> object:
        if isinstance(data, Mapping) and "retention_days" in data:
            raise ValueError("Remove payload_store.retention_days because this build cannot clean up payloads.")
        return data


class ExporterSettings(BaseModel):
    """Configuration for a single telemetry exporter.

    Example YAML:
        telemetry:
          exporters:
            - name: console
              options:
                pretty: true
            - name: otlp
              options:
                endpoint: https://otel.example.com
    """

    model_config = {"frozen": True, "extra": "forbid"}

    name: str = Field(description="Exporter name (console, otlp, azure_monitor, datadog)")
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Exporter-specific configuration options",
    )

    @field_validator("name")
    @classmethod
    def validate_name_not_empty(cls, v: str) -> str:
        """Exporter name cannot be empty."""
        if not v.strip():
            raise ValueError("exporter name cannot be empty")
        return v


class TelemetrySettings(BaseModel):
    """Configuration for pipeline telemetry emission.

    Telemetry emits structured events about pipeline execution for monitoring,
    observability, and debugging. Events flow to configured exporters.

    Example YAML:
        telemetry:
          enabled: true
          granularity: rows
          backpressure_mode: drop
          fail_on_total_exporter_failure: false
          exporters:
            - name: console
              options:
                pretty: true
            - name: otlp
              options:
                endpoint: https://otel.example.com

    Granularity levels (from least to most verbose):
        - lifecycle: Only run start/complete/failed events
        - rows: Lifecycle + row-level events
        - full: Rows + external call events (LLM, HTTP, etc.)

    Backpressure modes:
        - block: Block pipeline when exporters can't keep up (safest)
        - drop: Drop events when buffer is full (lossy, no pipeline impact)
        - slow: Adaptive rate limiting (not yet implemented)
    """

    model_config = {"frozen": True, "extra": "forbid"}

    enabled: bool = Field(
        default=False,
        description="Enable telemetry emission",
    )
    granularity: Literal["lifecycle", "rows", "full"] = Field(
        default="lifecycle",
        description="Event granularity: lifecycle (minimal), rows, or full (verbose)",
    )
    backpressure_mode: Literal["block", "drop", "slow"] = Field(
        default="block",
        description="How to handle backpressure when exporters can't keep up",
    )
    fail_on_total_exporter_failure: bool = Field(
        default=True,
        description="Raise an error on flush when consecutive total exporter failures reach max_consecutive_failures",
    )
    max_consecutive_failures: int = Field(
        default=10,
        gt=0,
        description="Number of consecutive total exporter failures before disabling telemetry or raising an error",
    )
    exporters: list[ExporterSettings] = Field(
        default_factory=list,
        description="List of telemetry exporters to send events to",
    )


class ElspethSettings(BaseModel):
    """Top-level Elspeth configuration matching architecture specification.

    This is the single source of truth for pipeline configuration.
    All settings are validated at construction. Pydantic ``frozen=True`` blocks
    attribute reassignment; note that nested containers (e.g. ``source.options``,
    gate ``routes``) are NOT deeply frozen here — see the module docstring for the
    full immutability model (deep immutability is enforced at the DAG NodeInfo
    layer; deep-freezing Settings would break the deepcopy loading pipeline).
    """

    model_config = {"frozen": True, "extra": "forbid", "hide_input_in_errors": True}

    # Required - core pipeline definition
    sources: dict[str, SourceSettings] = Field(
        min_length=1,
        max_length=50,
        description="Named source plugin configurations (one or more per run)",
    )
    sinks: dict[str, SinkSettings] = Field(
        max_length=50,
        description="Named sink configurations (one or more required)",
    )
    queues: dict[str, QueueSettings] = Field(
        default_factory=dict,
        max_length=100,
        description="Named pass-through scheduling queues for explicit fan-in.",
    )

    # Optional - operator-owned LLM profile catalog for batch/CLI runs.
    # Mirrors WebSettings.llm_profiles/default_llm_profile (web/config.py) so
    # an `llm` transform node can select a profile alias instead of carrying
    # raw provider config, on both authoring surfaces.
    llm_profiles: Mapping[str, LLMProfileSettings] = Field(
        default_factory=dict,
        description="Operator-owned LLM provider profiles, keyed by opaque alias.",
    )
    default_llm_profile: str | None = Field(
        default=None,
        description="Preferred LLM profile alias; must name a configured llm_profiles entry.",
    )

    # Run mode configuration
    run_mode: RunMode = Field(
        default=RunMode.LIVE,
        description="Execution mode: live (real calls), replay (use recorded), verify (compare)",
    )
    replay_from: str | None = Field(
        default=None,
        description="Run ID to replay/verify against (required for replay/verify modes)",
    )

    # Optional - transform chain
    transforms: list[TransformSettings] = Field(
        default_factory=list,
        max_length=500,
        description="Transform configurations. Connections determine execution order.",
    )

    # Optional - engine-level gates (config-driven routing)
    gates: list[GateSettings] = Field(
        default_factory=list,
        max_length=100,
        description="Engine-level gates for config-driven routing (evaluated by ExpressionParser)",
    )

    # Optional - pipeline dependencies (run before this pipeline)
    depends_on: list[DependencyConfig] = Field(
        default_factory=list,
        max_length=20,
        description="Pipeline dependencies — run these before the main pipeline",
    )

    # Optional - commencement gates (go/no-go conditions before pipeline starts)
    commencement_gates: list[CommencementGateConfig] = Field(
        default_factory=list,
        max_length=20,
        description="Go/no-go conditions evaluated after dependencies complete",
    )

    # Optional - collection probes (vector store readiness checks for gate context)
    collection_probes: list[CollectionProbeConfig] = Field(
        default_factory=list,
        max_length=20,
        description="Vector store collections to probe for gate context",
    )

    # Optional - coalesce configuration (for merging fork paths)
    coalesce: list[CoalesceSettings] = Field(
        default_factory=list,
        max_length=100,
        description="Coalesce configurations for merging forked paths",
    )

    # Optional - row_union barriers (fork-branch UNION ALL, elspeth-a5b86149d4)
    row_unions: list[RowUnionSettings] = Field(
        default_factory=list,
        max_length=100,
        description="row_union barrier configurations for releasing fork branches as indivisible groups",
    )

    # Optional - collectors (EXPAND-group closers; barrier-scopes spec §3)
    collectors: list[CollectorSettings] = Field(
        default_factory=list,
        max_length=100,
        description="Collector (EXPAND-group closer) configurations",
    )

    # Optional - scope bindings (opener multi-row transform → collector closer)
    scopes: list[ScopeSettings] = Field(
        default_factory=list,
        max_length=100,
        description="Declared scope bindings pairing a multi-row transform opener with its collector closer",
    )

    # Supported bound-region nesting depth (spec §6.3 maintainer ruling): the
    # builder rejects deeper bound nesting fail-closed. Raise this ONLY if you
    # knowingly accept the per-insert audit churn of deeper nesting — the
    # model stays correct at any depth; the SUPPORT guarantee is 5.
    max_bound_region_depth: int = Field(
        default=5,
        ge=1,
        le=64,
        description="Maximum supported bound-region nesting depth (builder-enforced, spec §6.3)",
    )

    # Width twin of the depth fence above (elspeth-258bd49d81): expand/batch
    # fan-out is DATA-dependent, so it cannot be fenced at build — the engine
    # refuses an over-wide expansion at the opener, before the eager mint
    # transaction, and the row leaves through the transform error channel
    # (on_error / quarantine) with reason expand_width_exceeded — fully
    # audited, never an OOM. Raise this ONLY if you knowingly accept the
    # memory and audit-DB cost of wider groups; the model stays correct at
    # any width.
    max_expand_group_width: int = Field(
        default=100_000,
        ge=1,
        le=10_000_000,
        description="Maximum members one expansion may mint (engine-enforced at the opener, before the mint transaction)",
    )

    # Optional - aggregations (config-driven batching)
    aggregations: list[AggregationSettings] = Field(
        default_factory=list,
        max_length=100,
        description="Aggregation configurations for batching rows",
    )

    # Optional - subsystem configuration with defaults
    landscape: LandscapeSettings = Field(
        default_factory=LandscapeSettings,
        description="Audit trail configuration",
    )
    concurrency: ConcurrencySettings = Field(
        default_factory=ConcurrencySettings,
        description="Parallel processing configuration",
    )
    retry: RetrySettings = Field(
        default_factory=RetrySettings,
        description="Retry behavior configuration",
    )
    payload_store: PayloadStoreSettings = Field(
        default_factory=PayloadStoreSettings,
        description="Large payload storage configuration",
    )
    checkpoint: CheckpointSettings = Field(
        default_factory=CheckpointSettings,
        description="Crash recovery checkpoint configuration",
    )
    rate_limit: RateLimitSettings = Field(
        default_factory=RateLimitSettings,
        description="Rate limiting configuration",
    )
    telemetry: TelemetrySettings = Field(
        default_factory=TelemetrySettings,
        description="Telemetry and observability configuration",
    )

    @field_validator("llm_profiles")
    @classmethod
    def _validate_llm_profile_aliases(cls, value: Mapping[str, LLMProfileSettings]) -> Mapping[str, LLMProfileSettings]:
        for alias in value:
            validate_profile_alias(alias)
        return value

    @model_validator(mode="after")
    def _validate_default_llm_profile_alias(self) -> "ElspethSettings":
        """Validate a designated default without turning its absence into a config error.

        Mirrors WebSettings._validate_default_llm_profile_alias: a missing
        default is a supported state (explicit provider config on `llm`
        nodes, or an explicit `profile` reference, remain fully usable).
        """
        if self.default_llm_profile is not None:
            validate_profile_alias(self.default_llm_profile)
            if self.default_llm_profile not in self.llm_profiles:
                raise ValueError("default_llm_profile must name a configured llm profile")
        return self

    @model_validator(mode="after")
    def _validate_scope_bindings(self) -> "ElspethSettings":
        """Cross-check collectors: and scopes: (barrier-scopes spec §7 rule 1, parse-time half).

        The builder re-verifies with plugin instances in hand (opener
        multi-row-ness is only visible there); these are the pure
        name-reference checks that need no instances.
        """
        collector_names = {c.name for c in self.collectors}
        transform_names = {t.name for t in self.transforms}
        seen_scope_names: set[str] = set()
        seen_openers: set[str] = set()
        seen_closers: set[str] = set()
        for scope in self.scopes:
            if scope.name in seen_scope_names:
                raise ValueError(f"Scope name '{scope.name}' is declared twice")
            seen_scope_names.add(scope.name)
            if scope.closer not in collector_names:
                raise ValueError(
                    f"Scope '{scope.name}' closer '{scope.closer}' must name a collectors: entry. "
                    f"Declared collectors: {sorted(collector_names) or '(none)'}"
                )
            if scope.opener not in transform_names:
                raise ValueError(
                    f"Scope '{scope.name}' opener '{scope.opener}' must name a transforms: entry. "
                    f"A scope opener is a multi-row transform declared in transforms:."
                )
            if scope.closer in seen_closers:
                raise ValueError(f"Collector '{scope.closer}' is already bound — one scope per closer")
            seen_closers.add(scope.closer)
            if scope.opener in seen_openers:
                raise ValueError(f"Transform '{scope.opener}' opens two scopes — one scope per opener")
            seen_openers.add(scope.opener)
        unbound = collector_names - seen_closers
        if unbound:
            raise ValueError(
                f"Collector(s) {sorted(unbound)}: no scopes: entry binds them. A collector is an "
                f"EXPAND-group closer and requires a scope (spec §7 rule 1); an unbound collector "
                f"has no group to close. Add a scopes: entry naming it as closer."
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_source_field(cls, data: Any) -> Any:
        """Reject the singular ``source:`` YAML key per ADR-025 §1.

        ELSPETH's source surface is plural by contract. The legacy
        ``source: { ... }`` shape is deleted, not deprecated. A YAML
        config that supplies ``source:`` instead of ``sources:`` is a
        configuration error; the operator must rewrite as
        ``sources:\\n  <name>: { ... }``.
        """
        if type(data) is not dict:
            return data
        if "source" in data and data["source"] is not None:
            raise ValueError(
                "Configuration uses the deleted singular 'source:' field. "
                "Per ADR-025 the source surface is plural; rewrite as "
                "'sources:\\n  <name>: { ... }' (e.g. 'sources: { primary: { plugin: ... } }')."
            )
        return data

    @model_validator(mode="after")
    def validate_export_sink_exists(self) -> "ElspethSettings":
        """Ensure export.sink references a defined sink when enabled."""
        if self.landscape.export.enabled:
            if self.landscape.export.sink is None:
                raise ValueError("landscape.export.sink is required when export is enabled")
            if self.landscape.export.sink not in self.sinks:
                raise ValueError(
                    f"landscape.export.sink '{self.landscape.export.sink}' not found in sinks. Available sinks: {list(self.sinks.keys())}"
                )
        return self

    @model_validator(mode="after")
    def validate_globally_unique_node_names(self) -> "ElspethSettings":
        """Ensure all processing node names are unique across types.

        Node names become node IDs in the DAG and appear in audit records.
        A name collision between a transform and a gate (for example) would
        create ambiguous audit entries and routing errors.
        """
        all_names: list[tuple[str, str]] = []
        for t in self.transforms:
            all_names.append((t.name, "transform"))
        for g in self.gates:
            all_names.append((g.name, "gate"))
        for a in self.aggregations:
            all_names.append((a.name, "aggregation"))
        for c in self.coalesce:
            all_names.append((c.name, "coalesce"))
        for u in self.row_unions:
            all_names.append((u.name, "row_union"))
        for col in self.collectors:
            all_names.append((col.name, "collector"))
        for source_name in self.sources:
            all_names.append((source_name, "source"))
        for queue_name in self.queues:
            all_names.append((queue_name, "queue"))
        for sink_name in self.sinks:
            all_names.append((sink_name, "sink"))

        seen: dict[str, str] = {}
        for name, node_type in all_names:
            if name in seen:
                raise ValueError(f"Node name '{name}' is used by both {seen[name]} and {node_type}. {UNIQUE_NODE_NAMES_RULE}")
            seen[name] = node_type
        return self

    @model_validator(mode="after")
    def validate_replay_from(self) -> "ElspethSettings":
        """Ensure replay_from is set when mode requires it.

        Replay and verify modes need a source run ID to replay/compare against.
        Live mode does not require (and ignores) replay_from.
        """
        if self.run_mode in (RunMode.REPLAY, RunMode.VERIFY) and not self.replay_from:
            raise ValueError(f"replay_from is required when run_mode is '{self.run_mode.value}'")
        return self

    @field_validator("sources")
    @classmethod
    def validate_sources_not_empty_and_named(cls, v: dict[str, SourceSettings]) -> dict[str, SourceSettings]:
        """Source names are stable audit-visible identifiers."""
        if not v:
            raise ValueError("At least one source is required")
        non_lowercase = [name for name in v if name != name.lower()]
        if non_lowercase:
            suggestions = [f"'{name}' -> '{name.lower()}'" for name in non_lowercase]
            raise ValueError(f"Source names must be lowercase. Found: {non_lowercase}. Suggested fixes: {', '.join(suggestions)}")
        for source_name in v:
            _validate_max_length(source_name, field_label="Source name", max_length=_MAX_NODE_NAME_LENGTH)
            _validate_node_name_chars(source_name, field_label="Source name")
            if source_name in _RESERVED_EDGE_LABELS:
                raise ValueError(f"Source name '{source_name}' is reserved. Reserved source/edge labels: {sorted(_RESERVED_EDGE_LABELS)}")
            if source_name.startswith("__"):
                raise ValueError(f"Source name '{source_name}' starts with '__', which is reserved for system edges")
            options = v[source_name].options
            if "snapshot_for_resume" in options and (message := input_copy_error(len(v), options["snapshot_for_resume"])):
                raise PydanticCustomError("input_copy_requires_one_source", message)
        return v

    @field_validator("queues")
    @classmethod
    def validate_queue_names(cls, v: dict[str, QueueSettings]) -> dict[str, QueueSettings]:
        """Queue names are connection identifiers and DAG node names."""
        non_lowercase = [name for name in v if name != name.lower()]
        if non_lowercase:
            suggestions = [f"'{name}' -> '{name.lower()}'" for name in non_lowercase]
            raise ValueError(f"Queue names must be lowercase. Found: {non_lowercase}. Suggested fixes: {', '.join(suggestions)}")
        for queue_name in v:
            _validate_max_length(queue_name, field_label="Queue name", max_length=_MAX_NODE_NAME_LENGTH)
            _validate_node_name_chars(queue_name, field_label="Queue name")
            if queue_name in _RESERVED_EDGE_LABELS:
                raise ValueError(f"Queue name '{queue_name}' is reserved. Reserved queue/edge labels: {sorted(_RESERVED_EDGE_LABELS)}")
            if queue_name.startswith("__"):
                raise ValueError(f"Queue name '{queue_name}' starts with '__', which is reserved for system edges")
        return v

    @field_validator("sinks")
    @classmethod
    def validate_sinks_not_empty(cls, v: dict[str, SinkSettings]) -> dict[str, SinkSettings]:
        """At least one sink is required."""
        if not v:
            raise ValueError("At least one sink is required")
        return v

    @field_validator("collection_probes", mode="before")
    @classmethod
    def refuse_collection_probes(cls, v: object) -> object:
        """Refuse any collection probe: no probe provider ships since 0.8.18.

        The only provider probed Chroma collections and was removed with the
        chromadb dependency, which carries an unfixed critical vulnerability.
        A settings file that still declares probes is refused here, before any
        probe is built, rather than failing later in the probe factory.
        """
        if isinstance(v, list) and not v:
            return v
        raise ValueError(
            "collection_probes is not supported: no collection probe provider ships since 0.8.18 "
            "(the Chroma provider was removed with the chromadb dependency). Remove collection_probes from settings."
        )

    @field_validator("depends_on")
    @classmethod
    def validate_unique_dependencies(cls, v: list[DependencyConfig]) -> list[DependencyConfig]:
        """Reject duplicate dependency labels at the config boundary.

        Dependency results are keyed by dependency name in commencement gate
        context. Duplicate names would make gate expressions and audit snapshots
        ambiguous, so reject them before dependency preflight starts.
        """
        seen: set[str] = set()
        duplicates: list[str] = []
        for dependency in v:
            if dependency.name in seen and dependency.name not in duplicates:
                duplicates.append(dependency.name)
            seen.add(dependency.name)
        if duplicates:
            raise ValueError(f"duplicate depends_on dependency name(s): {duplicates}")
        return v

    @field_validator("sinks")
    @classmethod
    def validate_sink_names_lowercase(cls, v: dict[str, SinkSettings]) -> dict[str, SinkSettings]:
        """Sink names must be lowercase identifiers.

        This is enforced explicitly rather than silently normalized to:
        1. Fail fast with clear error messages
        2. Avoid case mismatches between keys and references
        3. Ensure consistency with environment variable overrides (which are uppercased by Dynaconf)
        """
        for sink_name in v:
            validate_sink_name(sink_name)
        return v


# Regex pattern for ${VAR} or ${VAR:-default} syntax
# The expansion authority, shared with every check that exists to pre-empt it.
# Defined once in contracts so the guard cannot guard a different language than
# the one _expand_env_vars actually substitutes.
_ENV_VAR_PATTERN = ENV_VAR_REFERENCE_PATTERN


def _expand_env_string(value: str, *, secret_reader: Callable[[str], str | None] | None = None) -> str:
    """Expand ${VAR} patterns in a string."""
    import os

    def replacer(match: re.Match[str]) -> str:
        var_name = match.group(1)
        default = match.group(2)  # None if no default specified
        if secret_reader is not None:
            secret_value = secret_reader(var_name)
            if secret_value is not None:
                return secret_value
        elif var_name in os.environ:
            return os.environ[var_name]
        if default is not None:
            return default
        # No env var and no default - fail fast with clear error
        raise ValueError(
            f"Required environment variable '{var_name}' is not set. "
            "Export it or, without --managed, put it in a .env in the folder you start from or in a file named with --env-file. "
            f"For an optional value write ${{{var_name}:-default}}."
        )

    return _ENV_VAR_PATTERN.sub(replacer, value)


@trust_boundary(
    tier=3,
    source=(
        "one value of the raw, not-yet-validated configuration tree — operator YAML or a web-authored "
        "dict — during ${VAR} expansion before ElspethSettings validation"
    ),
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "raises ValueError when a ${VAR} reference names an unset environment variable with no default; "
        "unrecognized scalar shapes pass through unchanged, never coerced or fabricated"
    ),
    test_ref="tests/unit/core/test_config.py::TestExpandEnvValueBoundary::test_missing_env_var_without_default_raises",
    test_fingerprint="bca4e57aab8ee1e94e9cfb9b5e03625eae52368d2598c06ae9cbd93fcbd2a3a5",
)
def _expand_env_value(
    value: Any,
    *,
    path: tuple[str | int, ...] = (),
    secret_paths: frozenset[tuple[str | int, ...]] = frozenset(),
    secret_reader: Callable[[str], str | None] | None = None,
) -> Any:
    """Expand env vars in a single raw-config value (recursive)."""
    if type(value) is LoweredLLMProfileAlias:
        # Preserve only the exact nominal proof produced by the trusted
        # profile-lowering pass immediately before environment expansion.
        return value
    if isinstance(value, str):
        return _expand_env_string(value, secret_reader=secret_reader if path in secret_paths else None)
    elif isinstance(value, dict):
        return {
            k: _expand_env_value(
                v,
                path=(*path, str(k)),
                secret_paths=secret_paths,
                secret_reader=secret_reader,
            )
            for k, v in value.items()
        }
    elif isinstance(value, list):
        return [
            _expand_env_value(
                item,
                path=(*path, index),
                secret_paths=secret_paths,
                secret_reader=secret_reader,
            )
            for index, item in enumerate(value)
        ]
    else:
        return value


def _expand_env_vars(
    config: dict[str, Any],
    *,
    secret_paths: frozenset[tuple[str | int, ...]] = frozenset(),
    secret_reader: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Recursively expand ${VAR} and ${VAR:-default} patterns in config values.

    Args:
        config: Configuration dict (may contain nested structures)

    Returns:
        New dict with environment variables expanded
    """
    return {
        k: _expand_env_value(
            v,
            path=(str(k),),
            secret_paths=secret_paths,
            secret_reader=secret_reader,
        )
        for k, v in config.items()
    }


def _lower_llm_profile_node_options(
    alias: str,
    profile_settings: LLMProfileSettings,
    options: Mapping[str, object],
    *,
    component_kind: Literal["source", "transform"] = "transform",
) -> tuple[dict[str, object], dict[str, object]]:
    """Return ``(executable_options, audit_safe_options)`` for one ``llm``
    component's profile selection, BEFORE batch's credential-materialization
    rewrite (the ``api_key`` value is still the ``{"secret_ref": ...}``
    marker, exactly as :meth:`_LLMProfileResolver.lower_options` (web)
    returns it for the same profile+options — both call
    :func:`elspeth.core.llm_profiles.lower_llm_profile_options`).

    Split out of :func:`_lower_llm_profile_nodes` so the batch/CLI catalog
    lowering pass and its own unit tests share the exact call this function
    makes, rather than a test re-deriving the same computation separately.
    """
    runtime_profile = RuntimeLLMProfile.from_settings(alias, profile_settings)
    safe_options = {k: v for k, v in options.items() if k != "profile"}
    return lower_llm_profile_options(
        alias,
        runtime_profile,
        safe_options,
        component_kind=component_kind,
        private_fields=LLM_PROFILE_PRIVATE_FIELDS,
    )


@trust_boundary(
    tier=3,
    source=(
        "one raw plugin-bearing component entry (sources/transforms) from operator YAML or a "
        "web-authored dict — an untyped object before ElspethSettings validation"
    ),
    source_param="component",
    suppresses=("R1", "R5"),
    invariant=(
        "raises ValueError when an llm component's 'profile' option is not a string alias, names both "
        "'profile' and 'provider', references an unknown profile, or references a non-server credential "
        "scope; non-dict components and non-llm plugins are deliberately skipped for ElspethSettings "
        "validation to classify"
    ),
    test_ref="tests/unit/core/test_llm_profile_catalog.py::TestBatchProfileNodeLowering::test_lower_llm_component_rejects_non_string_profile_alias",
    test_fingerprint="2767eb57220ffddb010c79cf95a0f89dec059e52c2a263017ff782bfcda768dc",
)
def _lower_llm_component(
    component: object,
    *,
    location: str,
    profiles: dict[str, LLMProfileSettings],
    materialize: bool,
    component_kind: Literal["source", "transform"] = "transform",
) -> None:
    if not isinstance(component, dict) or component.get("plugin") != "llm":
        return
    options = component.get("options")
    if not isinstance(options, dict):
        return
    # Exact nominal validation makes a second in-memory pass idempotent,
    # while raw YAML/JSON/dict replay cannot forge audit attribution with
    # an ordinary string under this reserved key.
    require_lowered_llm_profile_alias(options)
    if "profile" not in options:
        return
    alias = options["profile"]
    if not isinstance(alias, str):
        raise ValueError(f"{location} llm component 'profile' option must be a string alias")
    if "provider" in options:
        raise ValueError(
            f"{location} llm component specifies both 'profile' and 'provider' — "
            "choose exactly one: an operator profile alias, or explicit provider config"
        )
    try:
        profile_settings = profiles[alias]
    except KeyError:
        raise ValueError(f"{location} llm component references unknown llm profile {alias!r}") from None
    if profile_settings.credential_scope not in (None, "server"):
        raise ValueError(
            f"{location} llm component references profile {alias!r} with "
            f"credential_scope {profile_settings.credential_scope!r}; batch/CLI runs have no per-user "
            "secret store and can only use credential_scope 'server' (or scope-less, e.g. Bedrock) profiles"
        )
    if not materialize:
        return
    executable, _audit_safe = _lower_llm_profile_node_options(alias, profile_settings, options, component_kind=component_kind)
    if "api_key" in executable:
        # ``lower_llm_profile_options`` is the only writer of this key and
        # always writes the ``{"secret_ref", "secret_scope"}`` marker:
        # ``api_key`` is a private profile field, so an authored value
        # never reaches ``executable``. Anything else here is a lowering
        # bug in owned data, not an input shape to tolerate.
        api_key_marker = executable["api_key"]
        if type(api_key_marker) is not dict:
            raise TypeError(f"{location} llm profile {alias!r} lowered a non-marker api_key: {type(api_key_marker).__name__}")
        # Batch/CLI never gains the web secret-store resolver; it
        # materializes the profile's credential the same way an
        # explicitly-authored `api_key: ${VAR}` node always has, via the
        # existing _expand_env_vars pass run right after this one.
        executable["api_key"] = f"${{{api_key_marker['secret_ref']}}}"
    # Retain the ALIAS ONLY (never endpoint/credential_ref) in the
    # executable options so it survives into ElspethSettings and is
    # therefore recoverable from the run's audit trail — both
    # resolve_config()'s settings_json snapshot (core/config.py) and the
    # DAG's per-node audit config (core/landscape/data_flow/graph.py's
    # sanitize_node_config_for_audit) derive from exactly this dict via
    # BaseSource.config / BaseTransform.config. Web's parallel answer to
    # "which profile did this component use" lives in
    # run_web_plugin_policy.selected_profile_aliases_json
    # (a web-only Landscape table); batch has no such table, so the
    # alias must travel inside the node's own options.
    #
    # Deliberately NOT keyed as "profile" (the authored selector key):
    # A second pass over this same owned in-memory dict must be inert. If
    # the alias rode under "profile" ALONGSIDE the now-also-present
    # "provider" key, that pass would look identical to a genuinely
    # ambiguous authored node and trip the "specifies both 'profile' and
    # 'provider'" rejection above — an accidental self-collision, not a
    # real conflict. "profile_alias" is a distinct key the ambiguity check
    # never inspects and no provider config model or authoring surface
    # uses, so this pass is safe to run twice over its own owned output.
    # Serialization intentionally erases the nominal ownership proof;
    # loading persisted YAML/JSON with a plain ``profile_alias`` is rejected
    # rather than re-trusted. Both LLM plugin constructors consume this key
    # before strict provider config validation — no provider model declares
    # it — and retain only the plain opaque alias in Base*.config for audit.
    executable["profile_alias"] = make_lowered_llm_profile_alias(alias)
    component["options"] = executable


@trust_boundary(
    tier=3,
    source=(
        "raw pipeline configuration mapping — operator YAML via Dynaconf (load_settings) or a "
        "web-authored dict (load_settings_from_config_dict) — before ElspethSettings validation"
    ),
    source_param="raw_config",
    suppresses=("R1", "R5"),
    invariant=(
        "raises ValueError when an llm_profiles entry is not a mapping or default_llm_profile names "
        "no configured profile; absent or non-mapping/list llm_profiles, sources and transforms "
        "sections are left for ElspethSettings validation to classify, never coerced"
    ),
    test_ref="tests/unit/core/test_llm_profile_catalog.py::TestBatchProfileNodeLowering::test_lowering_rejects_malformed_raw_config_shapes",
    test_fingerprint="638e36b28984450aad0ac42ea13c76dc64a775f1870c800fe2c7d31529f6ab9c",
)
def _lower_llm_profile_nodes(raw_config: dict[str, Any], *, materialize: bool) -> dict[str, Any]:
    """Rewrite ``llm`` source and transform components that select an operator profile.

    Mirrors the web plugin-policy resolver's ``lower_options`` lowering seam
    so a batch/CLI ``llm`` component written as ``options: {"profile": "alias",
    ...}`` (no ``provider`` key) resolves to the SAME private executable
    options a web author's identical profile selection would produce — both
    call :func:`elspeth.core.llm_profiles.lower_llm_profile_options` via
    :func:`_lower_llm_profile_node_options`.

    Runs on the raw config dict, before :func:`_expand_env_vars`, mirroring
    that function's own placement (a pre-pydantic rewrite of the raw dict,
    not a ``model_validator`` — source and transform ``options`` are untyped
    ``dict[str, Any]`` values and ``ElspethSettings`` is frozen, so there is
    nowhere to write a lowered value back onto validated settings).

    Structural checks (unknown alias; ``profile`` supplied together with
    ``provider``; a non-``server`` ``credential_scope``) run whenever a
    profile-selecting component is found and require no secret material — but the
    ENTIRE lowering, not just the credential step, is gated on
    ``materialize``: when it is ``False`` these checks still run (an unknown
    alias or ambiguous component is rejected immediately regardless), but a component
    naming a VALID alias is left completely un-lowered — ``options`` still
    has ``"profile"`` and no ``"provider"``. That is not itself an error at
    this layer; both real callers (below) only ever pass ``materialize=True``
    for a caller trusted to expand host environment variables, so the
    un-lowered state is unreachable in production. It is not silently
    swallowed either: an un-lowered component still fails closed later, at
    its plugin constructor's "missing required 'provider' key" check, when the
    pipeline is actually built.

    When ``materialize`` IS set, the rewrite injects a secret REFERENCE
    marker for the profile's credential, then converts it to a ``${VAR}``
    template so it actually gets resolved by the ``_expand_env_vars`` pass
    that follows. This is not a new secret mechanism: it hands the SAME
    ``${VAR}`` syntax an operator would write by hand on an explicit
    Azure/OpenRouter node to the SAME env-var-expansion pass that already
    resolves it, so a missing server secret fails closed at config-load time
    with the existing "Required environment variable ... is not set" error.

    Batch/CLI has no per-user secret store — only ``credential_scope:
    server`` profiles (or scope-less ones, e.g. Bedrock's keyless AWS
    credential chain) can be materialized from the host environment. A
    ``user``-scoped profile referenced from a batch node fails closed rather
    than silently reading a would-be per-user secret out of the shared
    process environment.
    """
    raw_profiles = raw_config.get("llm_profiles")
    profiles: dict[str, LLMProfileSettings] = {}
    if isinstance(raw_profiles, dict):
        for alias, profile_dict in raw_profiles.items():
            if not isinstance(profile_dict, dict):
                raise ValueError(f"llm_profiles[{alias!r}] must be a mapping")
            profiles[alias] = LLMProfileSettings(**profile_dict)

    default_alias = raw_config.get("default_llm_profile")
    if default_alias is not None and default_alias not in profiles:
        raise ValueError(f"default_llm_profile {default_alias!r} does not name a configured llm_profiles entry")

    sources = raw_config.get("sources")
    if isinstance(sources, dict):
        for source_name, source in sources.items():
            _lower_llm_component(
                source, location=f"sources[{source_name!r}]", profiles=profiles, materialize=materialize, component_kind="source"
            )

    transforms = raw_config.get("transforms")
    if isinstance(transforms, list):
        for index, node in enumerate(transforms):
            _lower_llm_component(
                node, location=f"transforms[{index}]", profiles=profiles, materialize=materialize, component_kind="transform"
            )
    return raw_config


@trust_boundary(
    tier=3,
    source=(
        "one value of a raw plugin-options tree — operator YAML or a web-authored dict — during "
        "secret fingerprinting before audit persistence"
    ),
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "raises SecretFingerprintError when a string secret field is present but no fingerprint key is "
        "available (and dev mode is not enabled); non-secret and unrecognized shapes pass through "
        "unchanged, never coerced"
    ),
    test_ref="tests/unit/core/test_config.py::TestFingerprintSecretsBoundary::test_secret_without_key_raises",
    test_fingerprint="8e15f3d155fb930f7cd07d1256a25e599c6a47ced4e71a8c0b92bbdbc4f2d26c",
)
def _fingerprint_process_value(
    key: str,
    value: Any,
    *,
    have_key: bool,
    fail_if_no_key: bool,
) -> tuple[str, Any, bool]:
    """Process a single raw-options value, returning (new_key, new_value, was_secret)."""
    from elspeth.core.security import secret_fingerprint

    if isinstance(value, dict):
        return key, _recurse(value, have_key=have_key, fail_if_no_key=fail_if_no_key), False
    elif isinstance(value, list):
        return (
            key,
            [_fingerprint_process_value("", item, have_key=have_key, fail_if_no_key=fail_if_no_key)[1] for item in value],
            False,
        )
    elif isinstance(value, str) and is_secret_field(key):
        # This is a secret field
        if have_key:
            fp = secret_fingerprint(value)
            return f"{key}_fingerprint", fp, True
        elif fail_if_no_key:
            raise SecretFingerprintError(
                f"Secret field '{key}' found but ELSPETH_FINGERPRINT_KEY "
                "is not set. Either set the environment variable or use "
                "ELSPETH_ALLOW_RAW_SECRETS=true for development "
                "(not recommended for production)."
            )
        else:
            # Dev mode: keep original value (user explicitly opted in)
            return key, value, False
    else:
        return key, value, False


@trust_boundary(
    tier=3,
    source=(
        "one mapping node of a raw plugin-options tree — operator YAML or a web-authored dict — "
        "during secret fingerprinting before audit persistence"
    ),
    source_param="d",
    suppresses=("R5",),
    invariant=(
        "raises SecretFingerprintError when a secret field and its pre-supplied _fingerprint "
        "counterpart are both present (fake-fingerprint injection), and (via "
        "_fingerprint_process_value) when a secret is present with no key; other shapes pass through"
    ),
    test_ref="tests/unit/core/test_config.py::TestFingerprintSecretsBoundary::test_fingerprint_collision_raises",
    test_fingerprint="8c2d9016e282ea20471e25f39ae477b685c113b0d8bd44e3a584d0548407d753",
)
def _recurse(d: dict[str, Any], *, have_key: bool, fail_if_no_key: bool) -> dict[str, Any]:
    """Fingerprint every secret field in one raw-options mapping node."""
    # Detect collision: a secret field and its _fingerprint counterpart both present.
    # Without this check, the pre-existing _fingerprint value would silently overwrite
    # the computed HMAC, allowing an attacker to inject a fake fingerprint.
    for key in d:
        if isinstance(d[key], str) and is_secret_field(key):
            fp_key = f"{key}_fingerprint"
            if fp_key in d:
                raise SecretFingerprintError(
                    f"Config contains both '{key}' and '{fp_key}'. "
                    f"The '{fp_key}' field is auto-generated from '{key}' during "
                    f"fingerprinting — remove '{fp_key}' from your configuration."
                )
    result = {}
    for key, value in d.items():
        new_key, new_value, _was_secret = _fingerprint_process_value(key, value, have_key=have_key, fail_if_no_key=fail_if_no_key)
        result[new_key] = new_value
    return result


def _fingerprint_secrets(
    options: dict[str, Any],
    *,
    fail_if_no_key: bool = True,
) -> dict[str, Any]:
    """Recursively replace secret fields with their fingerprints.

    Walks nested dicts and lists to find and fingerprint all secret fields,
    not just top-level ones.

    Args:
        options: Plugin options dict (may contain nested structures)
        fail_if_no_key: If True, raise if ELSPETH_FINGERPRINT_KEY not set
                        and secrets are found. If False, redact secrets
                        without fingerprinting (for dev mode).

    Returns:
        New dict with secrets replaced by fingerprints (or redacted)

    Raises:
        SecretFingerprintError: If secrets found but no fingerprint key available
                                and fail_if_no_key is True
    """
    from elspeth.core.security import fingerprint_key_available

    # The predicate derives from the same authority (contracts/security) that
    # get_fingerprint_key raises from — no exception swallowing here.
    have_key = fingerprint_key_available()

    return _recurse(options, have_key=have_key, fail_if_no_key=fail_if_no_key)


def _sanitize_dsn(
    url: str,
    *,
    fail_if_no_key: bool = True,
    sqlcipher: bool = False,
) -> tuple[str, str | None, bool]:
    """Sanitize a database connection URL by removing/fingerprinting the password.

    Args:
        url: Database connection URL (SQLAlchemy format)
        fail_if_no_key: If True, raise if password found but no fingerprint key.
                        If False (dev mode), just remove password without fingerprint.

    Returns:
        Tuple of (sanitized_url, password_fingerprint or None, had_password)
        The third element indicates whether a credential field was removed.
        Rejected URLs other than bad ports, including URLs the driver cannot
        compile, yield a category marker, None and False.

    Raises:
        InvalidDatabaseURL: If the port is invalid.
        ValueError: If sqlcipher=True and a SQLCipher connect option is repeated or
                    cannot be converted.
        SecretFingerprintError: If password found, no key available,
                                and fail_if_no_key=True

    Example:
        >>> _sanitize_dsn("postgresql://user:secret@host/db")  # secret-scan: allow-this-line
        ("postgresql://user@host/db", "abc123...", True)
    """
    from elspeth.contracts.database_url import DatabaseURLRejection, InvalidDatabaseURL, parse_database_url
    from elspeth.contracts.url import SanitizedDatabaseUrl
    from elspeth.core.security import secret_fingerprint

    try:
        parsed = parse_database_url(url)
    except InvalidDatabaseURL as parse_err:
        if parse_err.reason is DatabaseURLRejection.BAD_PORT:
            raise
        return parse_err.reason.marker, None, False

    cipher = None
    try:
        if sqlcipher:
            from elspeth.core.landscape.database import LandscapeDB

            cipher = LandscapeDB.sqlcipher_arguments(parsed)
        sanitized, fingerprint, removed = SanitizedDatabaseUrl.record_fields(parsed, fail_if_no_key=fail_if_no_key, cipher=cipher)
    except InvalidDatabaseURL as record_err:
        # A URL the driver cannot use is recorded like a parse refusal.
        return record_err.reason.marker, None, False

    # Audit config identifies the primary password. Artifacts fingerprint
    # the full set of sensitive values. Both use the same public target.
    if fingerprint is not None:
        primary = parsed.normalized_query["password"][0] if "password" in parsed.query else parsed.password
        if primary is None:
            for key, values in parsed.normalized_query.items():
                if key.lower() in {"password", "pwd", "passwd", "pass"}:
                    primary = values[0]
                    break
        if primary is not None:
            fingerprint = secret_fingerprint(primary)
    return sanitized, fingerprint, removed


def _expand_config_templates(
    raw_config: dict[str, Any],
    settings_path: Path | None = None,
) -> dict[str, Any]:
    """Expand template_file and lookup_file references in config.

    This function is called at load time to expand file references into
    their contents. Secrets are NOT fingerprinted here - that happens
    in resolve_config() when creating the audit copy.

    Args:
        raw_config: Raw config dict from Dynaconf
        settings_path: Path to settings file for resolving relative template paths

    Returns:
        Config with template files expanded (secrets still present)

    Raises:
        TemplateFileError: If template/lookup files not found or invalid
    """
    if settings_path is None:
        return raw_config

    return TemplateOptionMaterializer(settings_path).materialize_config(raw_config)


def _reject_file_backed_template_options_for_in_memory_loader(raw_config: Mapping[str, object]) -> None:
    """Reject file-backed template expansion options without a settings file root."""
    TemplateOptionMaterializer.reject_file_backed_options(raw_config)


@trust_boundary(
    tier=3,
    source=(
        "a raw plugin-options mapping — operator YAML or a web-authored dict — whose DSN-bearing "
        "option may hold a resolved server/user secret"
    ),
    source_param="options",
    suppresses=("R5",),
    invariant=(
        "stores a sanitized DSN or a category marker and propagates invalid port errors. "
        "Raises SecretFingerprintError for a parsed password when fail_if_no_key is set and the key "
        "is unavailable. Plugin validation classifies absent or non-string options."
    ),
    test_ref="tests/unit/core/test_config.py::TestSanitizeDsnOptionBoundary::test_dsn_password_without_key_raises",
    test_fingerprint="5ba780c9d34f540eb1e42cbd8acdecc4d41e1894e216f1dfa4dcb9ef0b6c6f4f",
)
def _sanitize_dsn_option_for_audit(
    options: dict[str, Any],
    *,
    option_name: str,
    fingerprint_name: str,
    redacted_name: str,
    fail_if_no_key: bool,
    sqlcipher: bool = False,
) -> None:
    """Sanitize a DSN-bearing option in-place for audit persistence.

    Plugin-specific secret-ref policy permits some non-secret-named fields
    (currently database sink ``options.url``) to receive resolved server/user
    secrets. Those fields must be sanitized by placement, not by key-name
    heuristics, before settings are written to Landscape audit storage.
    """
    if option_name not in options:
        return
    value = options[option_name]
    if not isinstance(value, str):
        return

    sanitized_url, password_fp, had_password = _sanitize_dsn(
        value,
        sqlcipher=sqlcipher,
        fail_if_no_key=fail_if_no_key,
    )
    options[option_name] = sanitized_url
    if password_fp:
        options[fingerprint_name] = password_fp
    elif had_password and not fail_if_no_key:
        # Dev mode: password was removed but not fingerprinted.
        options[redacted_name] = True


# Each entry names the option that holds one web address whose query the plugin
# accepts and records through the shared address cleaner.
_WEB_ADDRESS_OPTIONS: Mapping[str, str] = MappingProxyType(
    {"blob_fetch": "url", "dataverse": "environment_url", "llm": "endpoint", "web_scrape": "url"}
)


def _web_address(options: Mapping[str, object], plugin_name: str | None) -> tuple[str, str] | None:
    """Return the option of a plugin that holds a web address, and the address, if it is set."""
    if plugin_name is None or plugin_name not in _WEB_ADDRESS_OPTIONS:
        return None
    name = _WEB_ADDRESS_OPTIONS[plugin_name]
    address = options[name] if name in options else None
    return (name, address) if type(address) is str else None


def recorded_web_address(options: Mapping[str, object], plugin_name: str) -> tuple[str, str] | None:
    """Return the option of a recorded step that holds its web address, and the address as recorded."""
    return _web_address(options, plugin_name)


def recorded_credential(key: str, value: object) -> tuple[str, str | None] | None:
    """Read one entry of a recorded step: the option whose credential it stands for, and its fingerprint if it has one.

    None means that the entry stands for no credential.
    """
    if key == "url_password_redacted" and value is True:
        return "url", None
    if type(value) is not str:
        return None
    option = key.removesuffix("_fingerprint")
    if option != key and is_secret_field(option):
        return option.removesuffix("_password") if option == "url_password" else option, value
    # Developer mode without a key records the option itself.
    return (key, None) if is_secret_field(key) else None


def _clean_web_address(address: str, instead: Callable[[str, str], str]) -> AuditedURL:
    try:
        return clean_url(address, instead, bounded=False)
    except ValueError:
        # Not an address that can be read. The plugin refuses it.
        return NO_ADDRESS


def _clean_web_address_for_audit(options: dict[str, object], *, plugin_name: str | None, fail_if_no_key: bool) -> None:
    """Record the web address of a plugin in the form in which its requests are recorded."""
    from elspeth.core.security import fingerprint_key_available

    found = _web_address(options, plugin_name)
    if found is None:
        return
    name, address = found
    has_key = fingerprint_key_available()
    cleaned = _clean_web_address(address, fingerprint_of_field if has_key else lambda _name, _value: "<redacted>")
    if cleaned.withheld and not has_key and fail_if_no_key:
        raise SecretFingerprintError(
            f"The option '{name}' of plugin '{plugin_name}' has a part that can be a credential, but ELSPETH_FINGERPRINT_KEY "
            "is not set. Either set the environment variable or use ELSPETH_ALLOW_RAW_SECRETS=true for development "
            "(not recommended for production)."
        )
    options[name] = cleaned.value


def sanitize_node_config_for_audit(
    config: Mapping[str, object],
    *,
    plugin_name: str | None,
) -> Mapping[str, object]:
    """Return an audit-safe node config for graph persistence.

    Node registration stores a flat plugin config, unlike the full resolved
    settings tree handled by ``_fingerprint_config_for_audit``. Keep the
    placement-specific database DSN rule here with the rest of the audit
    sanitization policy so repositories only persist the resulting payload.
    Power Automate credentials require HMAC fingerprints even in development
    mode, because their safe config also binds durable external effects.
    """
    import os

    thawed = deep_thaw(config)
    if type(thawed) is not dict:
        raise TypeError(f"Node config must thaw to dict[str, object], got {type(thawed).__name__}: {thawed!r}")

    allow_raw = "ELSPETH_ALLOW_RAW_SECRETS" in os.environ and os.environ["ELSPETH_ALLOW_RAW_SECRETS"].lower() == "true"
    sanitized = _fingerprint_secrets(thawed, fail_if_no_key=plugin_name == "power_automate" or not allow_raw)
    if plugin_name == "database":
        # Node config is flat: the DSN sits at top-level `url`.
        _sanitize_dsn_option_for_audit(
            sanitized,
            option_name="url",
            fingerprint_name="url_password_fingerprint",
            redacted_name="url_password_redacted",
            fail_if_no_key=not allow_raw,
        )
    # The node of an aggregation or collector holds the options of its plugin one level down.
    for options in (sanitized, sanitized["options"] if "options" in sanitized else None):
        if type(options) is dict:
            _clean_web_address_for_audit(options, plugin_name=plugin_name, fail_if_no_key=not allow_raw)
    return sanitized


def _without_credentials(options: Mapping[str, object]) -> dict[str, object]:
    """Replace the value of each secret field, whatever its type, by a marker that it is there."""

    def cleaned(value: object) -> object:
        if type(value) is dict:
            return _without_credentials(value)
        return [cleaned(item) for item in value] if type(value) is list else value

    result: dict[str, object] = {}
    for key, value in options.items():
        if not is_secret_field(key) or value in (None, "", {}, []):
            result[key] = cleaned(value)
        else:
            result[f"{key}_redacted"] = True
    return result


def _clean_addresses(result: dict[str, object], options: Mapping[str, object], *, plugin_name: str | None, fingerprint: bool) -> None:
    """Clean each address in ``result`` that holds its credential.

    The rest of the address stays: the host, the database and the user, or
    the storage account.
    """
    from elspeth.contracts.azure_storage import storage_endpoint
    from elspeth.contracts.database_url import DatabaseURLRejection
    from elspeth.core.security import secret_fingerprint

    if plugin_name == "database" and "url" in options:
        url = options["url"]
        if type(url) is str:
            address, _password_fingerprint, had_password = _sanitize_dsn(url, fail_if_no_key=False)
            if had_password or address in {reason.marker for reason in DatabaseURLRejection}:
                result["url"] = address
                if fingerprint:
                    result["url_fingerprint"] = secret_fingerprint(url)
                elif had_password:
                    result["url_password_redacted"] = True
    if plugin_name == "azure_blob" and "connection_string" in options:
        connection_string = options["connection_string"]
        if type(connection_string) is str:
            result["connection_string_account"] = storage_endpoint(connection_string)
    # The node of an aggregation or collector holds the options of its plugin one level down.
    for place in (result, result["options"] if "options" in result else None):
        if type(place) is dict:
            found = _web_address(place, plugin_name)
            if found is not None:
                name, address = found
                cleaned = _clean_web_address(address, lambda _name, _value: "<redacted>")
                place[name] = cleaned.value
                if fingerprint and cleaned.hidden:
                    place[f"{name}_fingerprint"] = secret_fingerprint(address)


def sink_effect_target_config(options: Mapping[str, object], *, plugin_name: str) -> dict[str, object]:
    """Return the options of an output as the identity of its effects reads them.

    The identity says which target a write belongs to. It reads neither a
    credential nor its fingerprint, so it is the same under each fingerprint
    key. The node of the output records the fingerprint.
    """
    result = _without_credentials(deep_thaw(options))
    _clean_addresses(result, options, plugin_name=plugin_name, fingerprint=False)
    return result


def node_identity_config(config: Mapping[str, object], *, plugin_name: str | None) -> dict[str, object]:
    """Return the config of a node as its id and the hashes of a run read it.

    It reads each option as the node record reads it. In developer mode without
    a fingerprint key, credential-named options remain in the identity, while a
    database URL records only that its password is present; changing only that
    password is therefore not noticed during resume.
    """
    from elspeth.core.security import fingerprint_key_available

    has_key = fingerprint_key_available()
    result = _recurse(deep_thaw(config), have_key=has_key, fail_if_no_key=False)
    _clean_addresses(result, config, plugin_name=plugin_name, fingerprint=has_key)
    return result


def _plugin_of(component: Mapping[str, Any]) -> str | None:
    return component["plugin"] if "plugin" in component else None


def _fingerprint_config_for_audit(
    config_dict: dict[str, Any],
) -> dict[str, Any]:
    """Fingerprint secrets in config for audit storage.

    Called by resolve_config() to create a copy safe for audit storage.
    The original config (with secrets) is untouched.

    Covers EVERY free-form mapping in the settings tree — any field annotated
    ``dict[str, Any]`` / ``Mapping[str, Any]``, whatever it is named. That set
    is pinned behaviourally by ``TestAuditRedactionSectionCoverage``
    (tests/unit/core/test_config.py), which discovers the fields by walking
    ``ElspethSettings.model_fields`` and testing the ANNOTATION rather than
    trusting this list.

    The discovery predicate is deliberately typed rather than named. Keying it
    on the literal field name ``options`` encoded "free-form plugin config is
    always called ``options``", which was true when written and false by the
    time it was: ``collection_probes[*].provider_config`` is the same
    arbitrary secret-bearing shape under a different name and was persisted in
    cleartext (elspeth-fb8492c07b). A section or field added to the settings
    tree and not added here fails OPEN with no error, exactly as ``collectors``
    did (elspeth-bc1b2c2959). Keep this enumeration in step with the code
    below; the pin, not the docstring, is the guarantee.

    Processes:
    - sources.*.options
    - sinks.*.options
    - database sink options.url (DSN password)
    - transforms[*].options
    - collectors[*].options
    - aggregations[*].options
    - telemetry.exporters[*].options
    - collection_probes[*].provider_config
    - landscape.url (DSN password)

    Args:
        config_dict: Config dict to fingerprint (will be copied)

    Returns:
        Deep copy with secrets fingerprinted

    Raises:
        SecretFingerprintError: If secrets found but no fingerprint key
                                and ELSPETH_ALLOW_RAW_SECRETS is not set
    """
    import copy
    import os

    # Check dev mode override
    allow_raw = "ELSPETH_ALLOW_RAW_SECRETS" in os.environ and os.environ["ELSPETH_ALLOW_RAW_SECRETS"].lower() == "true"
    fail_if_no_key = not allow_raw

    # Deep copy to avoid mutating the original
    config = copy.deepcopy(config_dict)

    # === Landscape URL (DSN password) ===
    if "landscape" in config and type(config["landscape"]) is dict:
        _sanitize_dsn_option_for_audit(
            config["landscape"],
            option_name="url",
            sqlcipher="backend" in config["landscape"] and config["landscape"]["backend"] == "sqlcipher",
            fingerprint_name="url_password_fingerprint",
            redacted_name="url_password_redacted",
            fail_if_no_key=fail_if_no_key,
        )

    # === Source options ===
    if "sources" in config and type(config["sources"]) is dict:
        for source in config["sources"].values():
            if type(source) is dict and "options" in source and type(source["options"]) is dict:
                source["options"] = _fingerprint_secrets(
                    source["options"],
                    fail_if_no_key=fail_if_no_key or ("plugin" in source and source["plugin"] == "power_automate"),
                )
                _clean_web_address_for_audit(source["options"], plugin_name=_plugin_of(source), fail_if_no_key=fail_if_no_key)

    # === Sink options ===
    if "sinks" in config and type(config["sinks"]) is dict:
        for sink in config["sinks"].values():
            if type(sink) is dict and "options" in sink and type(sink["options"]) is dict:
                options = _fingerprint_secrets(
                    sink["options"],
                    fail_if_no_key=fail_if_no_key or ("plugin" in sink and sink["plugin"] == "power_automate"),
                )
                if "plugin" in sink and sink["plugin"] == "database":
                    # Database sink URLs are a plugin-specific secret-ref placement:
                    # the field is named "url" rather than a heuristic secret name.
                    _sanitize_dsn_option_for_audit(
                        options,
                        option_name="url",
                        fingerprint_name="url_password_fingerprint",
                        redacted_name="url_password_redacted",
                        fail_if_no_key=fail_if_no_key,
                    )
                _clean_web_address_for_audit(options, plugin_name=_plugin_of(sink), fail_if_no_key=fail_if_no_key)
                sink["options"] = options

    # === Transform plugin options ===
    if "transforms" in config and type(config["transforms"]) is list:
        for plugin in config["transforms"]:
            if type(plugin) is dict and "options" in plugin and type(plugin["options"]) is dict:
                plugin["options"] = _fingerprint_secrets(plugin["options"], fail_if_no_key=fail_if_no_key)
                _clean_web_address_for_audit(plugin["options"], plugin_name=_plugin_of(plugin), fail_if_no_key=fail_if_no_key)

    # === Collector plugin options ===
    # Collectors reuse the batch-transform plugin contract, so their options
    # are the same arbitrary secret-bearing shape as a transform's.
    if "collectors" in config and type(config["collectors"]) is list:
        for collector in config["collectors"]:
            if type(collector) is dict and "options" in collector and type(collector["options"]) is dict:
                collector["options"] = _fingerprint_secrets(collector["options"], fail_if_no_key=fail_if_no_key)
                _clean_web_address_for_audit(collector["options"], plugin_name=_plugin_of(collector), fail_if_no_key=fail_if_no_key)

    # === Aggregation options ===
    if "aggregations" in config and type(config["aggregations"]) is list:
        for agg in config["aggregations"]:
            if type(agg) is dict and "options" in agg and type(agg["options"]) is dict:
                agg["options"] = _fingerprint_secrets(agg["options"], fail_if_no_key=fail_if_no_key)
                _clean_web_address_for_audit(agg["options"], plugin_name=_plugin_of(agg), fail_if_no_key=fail_if_no_key)

    # === Telemetry exporter options ===
    if "telemetry" in config and type(config["telemetry"]) is dict:
        telemetry = config["telemetry"]
        exporters = telemetry["exporters"]
        if type(exporters) is list:
            for exporter in exporters:
                if type(exporter) is dict and "options" in exporter and type(exporter["options"]) is dict:
                    exporter["options"] = _fingerprint_secrets(exporter["options"], fail_if_no_key=fail_if_no_key)

    # === Collection probe provider config ===
    # Not named `options`, but the same free-form arbitrary-key mapping: the
    # settings layer types it Mapping[str, Any], so any key an operator writes
    # is carried into the audit copy. The provider model's own extra="forbid"
    # is NOT containment here — it applies at probe construction, downstream of
    # the settings validation that admits the value.
    if "collection_probes" in config and type(config["collection_probes"]) is list:
        for probe in config["collection_probes"]:
            if type(probe) is dict and "provider_config" in probe and type(probe["provider_config"]) is dict:
                probe["provider_config"] = _fingerprint_secrets(probe["provider_config"], fail_if_no_key=fail_if_no_key)

    return config


def resolve_config(settings: ElspethSettings) -> dict[str, Any]:
    """Convert validated settings to a dict for audit storage.

    This is the resolved configuration that gets stored in Landscape
    for reproducibility. It includes all settings (explicit + defaults).

    IMPORTANT: This function fingerprints secrets before returning.
    The returned dict is safe for audit storage but should NOT be used
    for runtime operations that need actual secret values.

    Args:
        settings: Validated ElspethSettings instance

    Returns:
        Dict representation suitable for JSON serialization (secrets fingerprinted)
    """
    config_dict = settings.model_dump(mode="json")
    # Fingerprint secrets for audit storage
    return _fingerprint_config_for_audit(config_dict)
