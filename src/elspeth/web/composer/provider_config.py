"""Provider inference and environment contracts for composer LLM availability."""

from __future__ import annotations

import os

from elspeth.contracts.prompt_guard import PromptGuardRole
from elspeth.core.litellm_policy import configure_litellm_clients, configure_litellm_pricing
from elspeth.core.provider_environment import require_provider_namespace

configure_litellm_pricing()

# One retry policy for Composer convergence and every planner surface.
LLM_API_MAX_ATTEMPTS = 3
LLM_API_RETRY_BASE_DELAY_SECONDS = 1.0
# A configured policy bound on any one retry delay, including a provider's
# Retry-After where LiteLLM keeps that header (Bedrock; the other supported
# routes drop it). The next call also needs its own deadline headroom (the margin).
LLM_API_RETRY_DELAY_CEILING_SECONDS = 30.0
LLM_API_RETRY_CALL_MARGIN_SECONDS = 5.0

PROVIDER_REQUIRED_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "azure": ("AZURE_API_KEY",),
    "azure_ai": ("AZURE_AI_API_KEY",),
    # LiteLLM's Bedrock provider uses boto3's default AWS credential chain
    # (task role, environment, profile, etc.), so Composer REQUIRES no key:
    # a non-empty tuple here would mark Bedrock unavailable on every
    # task-role deployment. A Bedrock API key (AWS_BEARER_TOKEN_BEDROCK) or
    # static IAM pair is an optional alternative that LiteLLM reads from the
    # same environment; it is never a precondition for availability.
    "bedrock": (),
    "openai": ("OPENAI_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
}


def infer_provider_from_model_name(model: str) -> str | None:
    """Infer provider from a provider-prefixed model string."""
    if "/" not in model:
        return None
    return model.split("/", 1)[0]


def infer_provider_from_unprefixed_model_name(model: str) -> str | None:
    """Infer provider for common unprefixed model families."""
    normalized = model.lower()
    if normalized.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    if normalized.startswith("claude"):
        return "anthropic"
    return None


class ProviderCredentialConflict(Exception):
    """An Azure endpoint must have just one configured identity."""

    def __init__(self, role: PromptGuardRole) -> None:
        key = "ELSPETH_WEB__COMPOSER_ADVISOR_ENDPOINT_API_KEY" if role == "advisor" else "ELSPETH_WEB__COMPOSER_ENDPOINT_API_KEY"
        super().__init__(f"Configure only one of {key} and AZURE_OPENAI_AD_TOKEN for Azure.")


class ProviderRouteMismatch(Exception):
    """The configured and resolved provider names must agree."""

    def __init__(self, configured: str, resolved: str) -> None:
        super().__init__(f"Configured provider {configured!r} differs from resolved provider {resolved!r}.")
        self.configured = configured
        self.resolved = resolved


def _require_provider_route(provider: str, model: str, api_base: str | None) -> None:
    configure_litellm_clients()
    import litellm
    from litellm.exceptions import BadRequestError

    try:
        resolved = litellm.get_llm_provider(model=model, api_base=api_base)[1]
    except BadRequestError:
        # Leave unknown model handling to completion. The inferred route
        # still requires the usual environment checks.
        return
    if type(resolved) is not str:
        raise TypeError("LiteLLM must resolve a provider name")
    if resolved != provider:
        try:
            raise ProviderRouteMismatch(provider, resolved) from None
        except ProviderRouteMismatch as refusal:
            refusal.__context__ = None
            raise


def require_provider_environment(model: str, *, api_base: str | None = None, explicit_key_role: PromptGuardRole | None = None) -> None:
    """Admit configured provider namespaces. Empty values are valid header values."""
    provider = infer_provider_from_model_name(model) or infer_provider_from_unprefixed_model_name(model)
    if provider is None or provider not in PROVIDER_REQUIRED_ENV_KEYS:
        configure_litellm_clients()
        return
    _require_provider_route(provider, model, api_base)
    require_provider_namespace(provider, has_explicit_key=explicit_key_role is not None)
    # Azure's SDK can choose an ambient token even when a key was supplied.
    if provider == "azure" and explicit_key_role is not None and "AZURE_OPENAI_AD_TOKEN" in os.environ:
        try:
            raise ProviderCredentialConflict(explicit_key_role) from None
        except ProviderCredentialConflict as refusal:
            refusal.__context__ = None
            raise
