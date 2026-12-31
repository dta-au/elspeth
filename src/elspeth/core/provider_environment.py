"""Header admission shared by configured LiteLLM provider routes."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from typing import Never

from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue, is_admissible_http_header_name, is_httpx_header_value


@dataclass(frozen=True, slots=True)
class ProviderEnvironment:
    prefixes: tuple[str, ...]
    key_substitutes: tuple[str, ...]
    multiline: tuple[str, ...] = ("OPENAI_CUSTOM_HEADERS",)
    extra_names: tuple[str, ...] = ()


# LiteLLM can select its OpenAI-compatible proxy before provider dispatch.
PROVIDER_SHARED_PREFIXES = ("OPENAI_", "LITELLM_")
PROVIDER_SHARED_HEADER_NAMES = frozenset(
    {"ACTIONS_ID_TOKEN_REQUEST_TOKEN", "USE_LITELLM_PROXY", "LITELLM_PROXY_API_BASE", "LITELLM_PROXY_API_KEY"}
)
_AZURE_KEYS = ("AZURE_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_AD_TOKEN")
_MANAGED_IDENTITY_NAMES = ("IDENTITY_HEADER", "MSI_SECRET", "IDENTITY_ENDPOINT", "IMDS_ENDPOINT", "MSI_ENDPOINT")
PROVIDER_ENVIRONMENTS = {
    "anthropic": ProviderEnvironment(("ANTHROPIC_",), ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")),
    "azure": ProviderEnvironment(("AZURE_",), (*_AZURE_KEYS, "OPENAI_API_KEY"), extra_names=_MANAGED_IDENTITY_NAMES),
    "azure_ai": ProviderEnvironment(("AZURE_",), ("AZURE_AI_API_KEY", *_AZURE_KEYS), extra_names=_MANAGED_IDENTITY_NAMES),
    "bedrock": ProviderEnvironment(
        ("AWS_", "BEDROCK_", "BOTO_", "BOTOCORE_", "_X_AMZN_", "ANTHROPIC_"),
        ("AWS_BEARER_TOKEN_BEDROCK", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "AWS_ACCESS_KEY_ID", "ANTHROPIC_AWS_API_KEY"),
    ),
    "openai": ProviderEnvironment((), ("OPENAI_API_KEY",)),
    "openrouter": ProviderEnvironment(("OPENROUTER_", "OR_"), ("OPENROUTER_API_KEY", "OR_API_KEY")),
}


class EnvironmentUse(StrEnum):
    FLAG = "transport option"
    PATH = "local configuration path"
    URL = "service endpoint"


PROVIDER_ENVIRONMENT_EXEMPTIONS = {
    "ANTHROPIC_API_BASE": EnvironmentUse.URL,
    "ANTHROPIC_BASE_URL": EnvironmentUse.URL,
    "AWS_CA_BUNDLE": EnvironmentUse.PATH,
    "AWS_CONFIG_FILE": EnvironmentUse.PATH,
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE": EnvironmentUse.PATH,
    "AWS_SHARED_CREDENTIALS_FILE": EnvironmentUse.PATH,
    "AWS_WEB_IDENTITY_TOKEN_FILE": EnvironmentUse.PATH,
    "AZURE_AI_API_BASE": EnvironmentUse.URL,
    "AZURE_API_BASE": EnvironmentUse.URL,
    # litellm/secret_managers/get_azure_ad_token_provider.py:93,100 passes the filename
    # opened by azure/identity/_credentials/certificate.py:146-150.
    "AZURE_CERTIFICATE_PATH": EnvironmentUse.PATH,
    "AZURE_CLIENT_CERTIFICATE_PATH": EnvironmentUse.PATH,
    "AZURE_FEDERATED_TOKEN_FILE": EnvironmentUse.PATH,
    "AZURE_POD_IDENTITY_AUTHORITY_HOST": EnvironmentUse.URL,
    "BOTOCORE_TCP_KEEPALIVE": EnvironmentUse.FLAG,
    "BOTO_CONFIG": EnvironmentUse.PATH,
    "IDENTITY_ENDPOINT": EnvironmentUse.URL,
    "IMDS_ENDPOINT": EnvironmentUse.URL,
    # litellm/secret_managers/main.py:61 reads the credential directory list.
    "LITELLM_OIDC_ALLOWED_CREDENTIAL_DIRS": EnvironmentUse.PATH,
    "MSI_ENDPOINT": EnvironmentUse.URL,
    "OPENAI_API_BASE": EnvironmentUse.URL,
    "OPENAI_BASE_URL": EnvironmentUse.URL,
    # litellm/llms/openai/workload_identity.py:59 reads the token filename.
    "OPENAI_IDENTITY_TOKEN_FILE": EnvironmentUse.PATH,
    "OPENROUTER_API_BASE": EnvironmentUse.URL,
}


class EnvironmentRefusal(StrEnum):
    VALUE = "inadmissible header value"
    LINE = "inadmissible custom header line"


class ProviderCredentialConflictError(InvalidHTTPHeaderValue):
    """Identify competing credential settings without retaining either value."""

    def __init__(self, field: str, variable: str) -> None:
        super().__init__()
        self.field = field
        self.variable = variable

    def __str__(self) -> str:
        return f"Choose one credential. Unset {self.variable} when configuring {self.field}."


class ProviderEnvironmentHeaderError(InvalidHTTPHeaderValue):
    """Identify the configured environment variable in operator diagnostics."""

    def __init__(self, name: str, category: EnvironmentRefusal, *, header_name: str | None = None) -> None:
        super().__init__(header_name)
        self.variable = name
        self.category = category

    def __str__(self) -> str:
        return f"{self.variable!r}: {self.category}"


def reject_provider_environment_header(name: str, category: EnvironmentRefusal, *, header_name: str | None = None) -> Never:
    """Keep the refusal independent of any active exception handler."""
    try:
        raise ProviderEnvironmentHeaderError(name, category, header_name=header_name) from None
    except ProviderEnvironmentHeaderError as refusal:
        refusal.__context__ = None
        raise


def parse_openai_custom_headers(value: str) -> dict[str, str]:
    """Match the OpenAI client's default header parsing, including duplicate names."""
    parsed: dict[str, str] = {}
    for line in value.split("\n"):
        header, separator, field = line.partition(":")
        if separator:
            parsed[header.strip()] = field.strip()
    return parsed


def require_provider_namespace(provider: str, *, has_explicit_key: bool = False, unused_fallbacks: frozenset[str] = frozenset()) -> None:
    """Admit the configured provider's environment, excluding only unused credential fallbacks."""
    route = PROVIDER_ENVIRONMENTS[provider]
    if not unused_fallbacks.issubset(route.key_substitutes):
        raise ValueError("Only provider credential fallbacks may be excluded")
    prefixes = PROVIDER_SHARED_PREFIXES + route.prefixes
    for name in os.environ:
        if not name.startswith(prefixes) and name not in PROVIDER_SHARED_HEADER_NAMES and name not in route.extra_names:
            continue
        if name in PROVIDER_ENVIRONMENT_EXEMPTIONS:
            continue
        if name in unused_fallbacks or (has_explicit_key and name in route.key_substitutes):
            continue
        if name in route.multiline:
            parsed = parse_openai_custom_headers(os.environ[name])
            if all(is_admissible_http_header_name(key) and is_httpx_header_value(field) for key, field in parsed.items()):
                continue
            category = EnvironmentRefusal.LINE
        elif not is_httpx_header_value(os.environ[name]):
            category = EnvironmentRefusal.VALUE
        else:
            continue
        reject_provider_environment_header(name, category)
