"""Tier 2 tracing configuration models for LLM plugins.

This module provides configuration dataclasses for plugin-internal tracing.
Each plugin that wants Tier 2 telemetry uses these to parse its tracing config.

Design Philosophy:
    The framework provides NOTHING for plugin-internal tracing. Plugins are
    autonomous - they bring their own SDK dependencies and configure their
    own observability. This module provides CONVENTIONS, not enforcement.

Supported Providers:
    - azure_ai: Azure Monitor / Application Insights (auto-instruments OpenAI SDK)
    - langfuse: Langfuse LLM observability platform (manual spans)
    - none: No tracing (default)

Example YAML Configuration:
    transforms:
      - plugin: llm
        options:
          provider: azure
          deployment_name: gpt-4
          endpoint: ${AZURE_OPENAI_ENDPOINT}
          api_key: ${AZURE_OPENAI_KEY}

          # Tier 2: Plugin-specific tracing (optional)
          # Use environment variables for secrets!
          tracing:
            provider: azure_ai
            connection_string: ${APPLICATIONINSIGHTS_CONNECTION_STRING}
            enable_content_recording: true
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from elspeth.contracts.http_header_values import is_admissible_http_header_value
from elspeth.core.url_validation import validate_credential_safe_https_url
from elspeth.plugins.infrastructure.config_base import HEADER_CONFIG_MESSAGE, PluginConfigError

SUPPORTED_TRACING_PROVIDERS = frozenset({"none", "azure_ai", "langfuse"})


# ``parse_tracing_config`` splats the untyped ``tracing`` options dict into the
# dataclasses below, and ``${VAR}`` expansion always yields ``str``. Policy
# flags are therefore checked by exact type: ``bool("false")`` is True, so a
# truthiness read would turn content recording ON when the operator asked for
# OFF. Credentials must be non-empty strings. Neither check echoes the value.


def _require_bool(cls_name: str, field_name: str, value: object) -> None:
    if type(value) is not bool:
        raise ValueError(
            f"{cls_name} requires {field_name} to be a boolean (true/false), got {type(value).__name__}. "
            "Quoted or environment-expanded values such as 'false' are strings and are refused, not coerced."
        )


def _require_credential(cls_name: str, field_name: str, value: object) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{cls_name} requires {field_name} to be a non-empty string, got {type(value).__name__}.")


@dataclass(frozen=True, slots=True)
class TracingConfig:
    """Base tracing configuration.

    Attributes:
        provider: Tracing provider identifier ('azure_ai', 'langfuse', 'none')
    """

    provider: str = "none"


@dataclass(frozen=True, slots=True)
class AzureAITracingConfig(TracingConfig):
    """Azure AI / Application Insights tracing configuration.

    Azure Monitor OpenTelemetry auto-instruments the OpenAI SDK, capturing:
    - Full prompts and responses (if enable_content_recording=True)
    - Token usage metrics
    - Latency and error rates
    - Custom dimensions for filtering

    WARNING: Azure Monitor is process-level. If multiple plugins configure
    azure_ai tracing, the first one to initialize wins.

    Attributes:
        provider: Always 'azure_ai'
        connection_string: Application Insights connection string
            (REQUIRED - use ${APPLICATIONINSIGHTS_CONNECTION_STRING} in YAML)
        enable_content_recording: Whether to capture full prompts/responses
            (default: True - enables prompt debugging)
        enable_live_metrics: Whether to enable Live Metrics Stream
            (default: False - adds overhead)
    """

    provider: str = "azure_ai"
    connection_string: str | None = field(default=None, repr=False)
    enable_content_recording: bool = True
    enable_live_metrics: bool = False

    def __post_init__(self) -> None:
        if self.provider != "azure_ai":
            raise ValueError(f"AzureAITracingConfig requires provider='azure_ai', got {self.provider!r}")
        if self.connection_string is None:
            raise ValueError("AzureAITracingConfig requires connection_string. Use ${APPLICATIONINSIGHTS_CONNECTION_STRING} in YAML.")
        _require_credential("AzureAITracingConfig", "connection_string", self.connection_string)
        _require_bool("AzureAITracingConfig", "enable_content_recording", self.enable_content_recording)
        _require_bool("AzureAITracingConfig", "enable_live_metrics", self.enable_live_metrics)


@dataclass(frozen=True, slots=True)
class LangfuseTracingConfig(TracingConfig):
    """Langfuse tracing configuration.

    Langfuse provides LLM-specific observability:
    - Prompt engineering analytics
    - Cost tracking and attribution
    - Evaluation scores and feedback
    - A/B testing for prompts

    Multiple plugins can have different Langfuse configurations (e.g.,
    different hosts) only under distinct public keys: the Langfuse SDK shares
    one exporter (host and secret_key) per public_key per process, so
    ``create_langfuse_tracer`` refuses a second config that reuses a
    public_key with a different host or secret_key.

    Attributes:
        provider: Always 'langfuse'
        public_key: Langfuse public API key (REQUIRED - use ${LANGFUSE_PUBLIC_KEY})
        secret_key: Langfuse secret API key (REQUIRED - use ${LANGFUSE_SECRET_KEY})
        host: Langfuse host URL (REQUIRED - operator must specify).
            ``create_langfuse_tracer`` hands this host to the Langfuse client
            together with ``public_key`` and ``secret_key``, so it is a
            credential-egress destination and is validated fail-closed at
            settings load: HTTPS is required, embedded credentials
            (``https://user:pass@host``) are rejected, and the URL must carry
            a hostname. Plaintext ``http://`` is permitted ONLY for a loopback
            hostname (``localhost``, ``127.0.0.0/8``, ``::1``), which is the
            legitimate self-hosted-Langfuse-in-development case.
        tracing_enabled: Whether tracing is enabled (v3 parameter, default: True)
    """

    provider: str = "langfuse"
    public_key: str | None = None
    secret_key: str | None = field(default=None, repr=False)
    host: str | None = field(default=None, repr=False)
    tracing_enabled: bool = True

    def __post_init__(self) -> None:
        if self.provider != "langfuse":
            raise ValueError(f"LangfuseTracingConfig requires provider='langfuse', got {self.provider!r}")
        if self.public_key is None:
            raise ValueError("LangfuseTracingConfig requires public_key. Use ${LANGFUSE_PUBLIC_KEY} in YAML.")
        if self.secret_key is None:
            raise ValueError("LangfuseTracingConfig requires secret_key. Use ${LANGFUSE_SECRET_KEY} in YAML.")
        if self.host is None:
            raise ValueError("LangfuseTracingConfig requires host (e.g. 'https://cloud.langfuse.com' or your on-prem URL).")
        _require_credential("LangfuseTracingConfig", "public_key", self.public_key)
        if not is_admissible_http_header_value(self.public_key):
            message = f"tracing.public_key: {HEADER_CONFIG_MESSAGE}"
            raise PluginConfigError(message, field="tracing.public_key", cause=message)
        _require_credential("LangfuseTracingConfig", "secret_key", self.secret_key)
        _require_bool("LangfuseTracingConfig", "tracing_enabled", self.tracing_enabled)
        # ``parse_tracing_config`` splats untrusted YAML into this dataclass, so
        # a non-string host would reach the shared validator's ``.strip()`` as an
        # AttributeError rather than a configuration rejection.
        if type(self.host) is not str:
            raise ValueError(f"LangfuseTracingConfig requires host to be a URL string, got {type(self.host).__name__}.")
        # The host is a credential-egress destination: it travels to the Langfuse
        # client alongside public_key and secret_key. Fail closed on plaintext
        # transport off the loopback interface, on embedded credentials, and on a
        # value that carries no hostname (elspeth-f54b6a6f55). Store the
        # validated string so the client cannot receive an unstripped variant.
        object.__setattr__(
            self,
            "host",
            validate_credential_safe_https_url(self.host, field_name="host", allow_http_loopback=True),
        )


def parse_tracing_config(config: dict[str, Any] | None) -> TracingConfig | None:
    """Parse tracing configuration from dict.

    Args:
        config: Tracing configuration dict from plugin options,
            or None if tracing is not configured.

    Returns:
        Appropriate TracingConfig subclass based on provider,
        or None if config is None.

    Example:
        >>> config = {"provider": "langfuse", "host": "https://my.langfuse.com"}
        >>> result = parse_tracing_config(config)
        >>> isinstance(result, LangfuseTracingConfig)
        True
    """
    if config is None:
        return None

    # "provider" absence is a valid shorthand for "no tracing" only when no
    # other key is given (``{}``): it is the discriminator, not data, so its
    # absence is read by membership; the 'none' arm refuses extra keys.
    provider = config["provider"] if "provider" in config else "none"

    # Pass remaining config fields through to the dataclass, which owns all
    # defaults and required-field validation via __post_init__.  This avoids
    # duplicating dataclass defaults in .get() calls that can silently diverge.
    fields = {k: v for k, v in config.items() if k != "provider"}

    match provider:
        case "azure_ai":
            return AzureAITracingConfig(**fields)
        case "langfuse":
            return LangfuseTracingConfig(**fields)
        case "none":
            # 'none' carries no settings. Keys beside it mean the operator
            # configured a destination but omitted (or mistyped as none) the
            # provider; dropping them would disable tracing silently. Name
            # the keys only: their values may be credentials.
            if fields:
                raise ValueError(
                    f"Tracing provider resolved to 'none' (provider {'omitted' if 'provider' not in config else 'none'}) "
                    f"but other tracing keys were given: {sorted(fields)}. Set provider to "
                    f"{', '.join(sorted(SUPPORTED_TRACING_PROVIDERS - {'none'}))}, or remove the other keys to disable tracing."
                )
            return TracingConfig(provider="none")
        case _:
            raise ValueError(
                f"Unknown tracing provider '{provider}'. Supported providers: {', '.join(sorted(SUPPORTED_TRACING_PROVIDERS))}"
            )


def validate_tracing_config(config: TracingConfig) -> list[str]:
    """Validate tracing configuration completeness.

    Note: Required-field and discriminator checks are now enforced at
    construction time via ``__post_init__`` on each subclass.  This
    function is retained for callers that import it, but only checks
    provider validity (the one check not covered by construction).

    Args:
        config: Parsed tracing configuration

    Returns:
        List of validation error messages (empty if valid)
    """
    if config.provider not in SUPPORTED_TRACING_PROVIDERS:
        return [f"Unknown tracing provider '{config.provider}'. Supported providers: azure_ai, langfuse, none."]
    return []
