"""Provider-neutral LLM profile settings and frozen runtime conversion.

These models are shared by every authoring surface that binds an operator
LLM profile to a provider. Binding policies live alongside these models in
``core.llm_provider_validation`` and are also consumed by plugin configuration.
Profile admission does not import plugin runtime implementations.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from elspeth.core.llm_provider_validation import (
    LLM_PROVIDER_NAMES,
    validate_bedrock_model,
    validate_gateway_capabilities,
    validate_gateway_contract_major,
    validate_gateway_endpoint,
    validate_openrouter_profile_base_url,
)
from elspeth.core.url_validation import validate_credential_safe_https_url

CredentialScope = Literal["server", "user"]
PROFILE_ALIAS_PATTERN = re.compile(r"[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*\Z")
SECRET_REF_PATTERN = re.compile(r"[A-Z][A-Z0-9_]{0,255}\Z")

# Provider/model-binding fields a resolved LLM profile injects into the
# executable node config. These must never be authorable through a web- or
# batch-authored node's public/safe options — only the operator-owned
# profile catalog may set them. Shared by both authoring surfaces (web's
# ``_LLMProfileResolver`` imports this constant rather than redefining it)
# so the private-field allowlist cannot silently diverge between them.
LLM_PROFILE_PRIVATE_FIELDS = frozenset(
    {
        "profile_alias",
        "provider",
        "model",
        "pricing_model",
        "api_key",
        "api_key_secret",
        # Bedrock's static IAM credentials: provider-binding credentials like
        # ``api_key``, so a profiled node may never author them.
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "base_url",
        "endpoint",
        "deployment_name",
        "region_name",
        "api_version",
        "credential_ref",
        "credential_scope",
        "contract_major",
        "required_capabilities",
        "tracing",
        "timeout_seconds",
        "max_tokens",
        "temperature",
        "pool_size",
        "min_dispatch_delay_ms",
        "max_dispatch_delay_ms",
        "backoff_multiplier",
        "recovery_step_ms",
        "max_capacity_retry_seconds",
        "prompt_template_source",
        "lookup_source",
        "system_prompt_source",
        "approved_prompt_artifact_hash",
    }
)


class LoweredLLMProfileAlias(str):
    """Nominal proof that an alias came from trusted profile lowering.

    ``profile_alias`` is reserved provenance, not an authorable provider
    option. A distinct owned scalar lets the in-memory batch lowering path
    carry that provenance through Pydantic's ``dict[str, Any]`` options while
    ordinary YAML/JSON strings fail closed. Serialization deliberately erases
    the proof; persisted executable config is not a trusted lowering product.
    """

    __slots__ = ()


def validate_profile_alias(alias: str) -> str:
    if PROFILE_ALIAS_PATTERN.fullmatch(alias) is None:
        raise ValueError("profile alias must be a lowercase opaque identifier")
    return alias


def make_lowered_llm_profile_alias(alias: str) -> LoweredLLMProfileAlias:
    """Create the owned alias marker at the trusted lowering seam."""
    return LoweredLLMProfileAlias(validate_profile_alias(alias))


def require_lowered_llm_profile_alias(config: Mapping[str, object]) -> str | None:
    """Return a trusted retained alias, rejecting author-forged strings."""
    if "profile_alias" not in config:
        return None
    alias = config["profile_alias"]
    if type(alias) is not LoweredLLMProfileAlias:
        raise ValueError("profile_alias is reserved for trusted LLM profile lowering")
    return str(alias)


class LLMProfileSettings(BaseModel):
    """Operator-owned provider binding; private fields stay out of reprs."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    provider: str = Field(repr=False)
    model: str = Field(min_length=1, max_length=512, repr=False)
    pricing_model: str | None = Field(default=None, min_length=1, max_length=512, pattern=r"\S", strict=True, repr=False)
    credential_scope: CredentialScope | None = Field(default=None, repr=False)
    credential_ref: str | None = Field(default=None, repr=False)
    base_url: str | None = Field(default=None, repr=False)
    region_name: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", repr=False)
    endpoint: str | None = Field(default=None, repr=False)
    deployment_name: str | None = Field(default=None, min_length=1, max_length=256, repr=False)
    api_version: str | None = Field(default=None, min_length=1, max_length=64, repr=False)
    contract_major: int | None = Field(default=None, repr=False)
    required_capabilities: tuple[str, ...] | None = Field(default=None, repr=False)
    timeout_seconds: float = Field(default=60.0, gt=0, le=300, repr=False)
    max_tokens: int | None = Field(default=None, gt=0, le=131072, strict=True, repr=False)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, strict=True, allow_inf_nan=False, repr=False)
    pool_size: int | None = Field(default=None, ge=1, strict=True, repr=False)

    @model_validator(mode="after")
    def _validate_provider_binding(self) -> LLMProfileSettings:
        if self.provider not in LLM_PROVIDER_NAMES:
            raise ValueError("profile provider is not registered")
        if self.provider not in ("openrouter", "gateway") and "timeout_seconds" in self.model_fields_set:
            raise ValueError(f"{self.provider} profile does not support timeout_seconds")
        if self.provider != "gateway" and ("contract_major" in self.model_fields_set or "required_capabilities" in self.model_fields_set):
            raise ValueError(f"{self.provider} profile does not support contract_major or required_capabilities")
        if self.provider == "azure" and self.region_name is not None:
            raise ValueError("azure profile does not support region_name")
        if self.provider == "bedrock":
            # Bedrock credentials are optional: a scope-less profile uses the
            # AWS default credential chain, and a credentialed one names an
            # Amazon Bedrock API key that lowering wires as ``api_key``. A
            # profile carries one reference, so the static IAM credential
            # pair is reachable only through explicit node options.
            if (self.credential_scope is None) != (self.credential_ref is None):
                raise ValueError("Bedrock profile credential requires both scope and reference, or neither")
            if self.credential_ref is not None and SECRET_REF_PATTERN.fullmatch(self.credential_ref) is None:
                raise ValueError("credential reference has invalid syntax")
            if any(value is not None for value in (self.base_url, self.endpoint, self.deployment_name, self.api_version)):
                raise ValueError("Bedrock profile contains fields owned by another provider")
            validate_bedrock_model(self.model)
        else:
            if self.credential_scope is None or self.credential_ref is None:
                raise ValueError("credentialed profile requires explicit scope and reference")
            if SECRET_REF_PATTERN.fullmatch(self.credential_ref) is None:
                raise ValueError("credential reference has invalid syntax")
            if self.provider != "openrouter" and self.base_url is not None:
                raise ValueError(f"{self.provider} profile contains fields owned by another provider")
            if self.provider == "openrouter" and any(
                value is not None for value in (self.region_name, self.endpoint, self.deployment_name, self.api_version)
            ):
                raise ValueError("OpenRouter profile contains unsupported provider fields")
            if self.provider == "openrouter" and self.base_url is not None:
                validate_openrouter_profile_base_url(self.base_url)
            if self.provider == "azure":
                if self.endpoint is None or self.deployment_name is None:
                    raise ValueError("Azure profile requires operator endpoint and deployment")
                if self.model != self.deployment_name:
                    raise ValueError("Azure profile model must match deployment_name")
                validate_credential_safe_https_url(self.endpoint, field_name="endpoint")
            if self.provider == "gateway":
                if self.credential_scope != "server":
                    raise ValueError("gateway profile requires credential_scope 'server' in v1")
                if self.region_name is not None or self.deployment_name is not None or self.api_version is not None:
                    raise ValueError("gateway profile contains fields owned by another provider")
                if self.endpoint is None:
                    raise ValueError("gateway profile requires operator endpoint")
                if self.contract_major is None:
                    raise ValueError("gateway profile requires contract_major")
                if self.required_capabilities is None:
                    raise ValueError("gateway profile requires required_capabilities")
                validate_gateway_endpoint(self.endpoint)
                validate_gateway_contract_major(self.contract_major)
                validate_gateway_capabilities(self.required_capabilities)
        return self


@dataclass(frozen=True, slots=True)
class RuntimeLLMProfile:
    alias: str
    provider: str = field(repr=False)
    model: str = field(repr=False)
    credential_scope: CredentialScope | None = field(default=None, repr=False)
    credential_ref: str | None = field(default=None, repr=False)
    provider_options: tuple[tuple[str, object], ...] = field(default=(), repr=False)

    @classmethod
    def from_settings(cls, alias: str, settings: LLMProfileSettings) -> RuntimeLLMProfile:
        validate_profile_alias(alias)
        provider_fields = {
            "bedrock": (("region_name", settings.region_name),),
            "azure": (
                ("endpoint", settings.endpoint),
                ("deployment_name", settings.deployment_name),
                ("api_version", settings.api_version),
            ),
            "openrouter": (
                ("base_url", settings.base_url),
                ("timeout_seconds", settings.timeout_seconds),
            ),
            "gateway": (
                ("endpoint", settings.endpoint),
                ("contract_major", settings.contract_major),
                ("required_capabilities", settings.required_capabilities),
                ("timeout_seconds", settings.timeout_seconds),
            ),
        }
        options: tuple[tuple[str, object], ...] = tuple(
            (name, value)
            for name, value in (
                *provider_fields[settings.provider],
                ("max_tokens", settings.max_tokens),
                ("pricing_model", settings.pricing_model),
                ("pool_size", settings.pool_size),
            )
            if value is not None
        )
        # Omission leaves the provider config default intact. Explicit null
        # is an operator instruction to omit temperature from the wire.
        if "temperature" in settings.model_fields_set:
            options += (("temperature", settings.temperature),)
        return cls(
            alias=alias,
            provider=settings.provider,
            model=settings.model,
            credential_scope=settings.credential_scope,
            credential_ref=settings.credential_ref,
            provider_options=options,
        )


def lower_llm_profile_options(
    alias: str,
    profile: RuntimeLLMProfile,
    safe_options: Mapping[str, object],
    *,
    component_kind: Literal["source", "transform"] = "transform",
    private_fields: frozenset[str] = LLM_PROFILE_PRIVATE_FIELDS,
) -> tuple[dict[str, object], dict[str, object]]:
    """Return ``(executable_options, audit_safe_options)`` for a resolved profile.

    This is the ONE place that turns an operator :class:`RuntimeLLMProfile`
    plus an author's safe/public options into the private executable node
    config. Both authoring surfaces call it — the web plugin-policy
    resolver's ``lower_options`` seam and the batch/CLI ``llm_profiles``
    catalog lowering pass (:func:`elspeth.core.config._lower_llm_profile_nodes`)
    — so the same logical profile cannot silently diverge between them (the
    design's acceptance criterion: "Web and batch profile aliases lower to identical
    private gateway bindings and audit-safe projections").

    The injected ``api_key`` is a secret REFERENCE marker
    (``{"secret_ref": ..., "secret_scope": ...}``), never a resolved secret
    value — this function performs no I/O and holds no credential. Each
    surface materializes that reference through its own existing mechanism
    afterward (web: ``resolve_secret_refs`` against the secret store; batch:
    ``${VAR}`` expansion against the process environment) — this function
    does not know or care which.

    Raises:
        ValueError: if ``safe_options`` contains any operator-private field
            name (``private_profile_option``) — the shape a lower-trust
            author must never be able to set directly.
    """
    if set(safe_options) & private_fields:
        raise ValueError("private_profile_option")
    executable: dict[str, object] = dict(safe_options)
    executable["provider"] = profile.provider
    if profile.provider != "azure":
        executable["model"] = profile.model
    executable.update(profile.provider_options)
    mode = safe_options["query_input_mode"] if "query_input_mode" in safe_options else None
    # Source configs have no pool_size. Ordered transforms consume earlier
    # query results, so they also run sequentially.
    if component_kind == "source" or mode == "ordered":
        if "pool_size" in executable:
            del executable["pool_size"]
    elif "pool_size" in executable and executable["pool_size"] != 1 and mode not in (None, "upstream"):
        # CLI environment expansion follows this pass. Refuse an unresolved
        # mode rather than allowing it to become ordered with a retained pool.
        raise ValueError("profile pool_size above 1 requires a literal query_input_mode of upstream or ordered")
    if profile.credential_ref is not None:
        assert profile.credential_scope is not None
        executable["api_key"] = {
            "secret_ref": profile.credential_ref,
            "secret_scope": profile.credential_scope,
        }
    audit_safe: dict[str, object] = {"profile": alias, **safe_options}
    return executable, audit_safe
