"""Installed provider environment inventory and admission contracts."""

import ast
import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from enum import StrEnum
from importlib import metadata
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import UUID

import h11
import httpx
import pytest

from elspeth.contracts.composer_messages import UserMessage, lower_for_provider
from elspeth.web.composer.provider_quota import ProviderCallCustody, ProviderInvocationFamily
from elspeth.web.config import WebSettings
from elspeth_lints.core.ast_walker import iter_python_files

pytestmark = pytest.mark.usefixtures("clean_provider_environment")

REVIEWED_VERSIONS: dict[str, str | None] = {
    "litellm": "1.102.2",
    "openai": "2.36.0",
    "botocore": "1.43.46",
    "boto3": "1.43.46",
    "anthropic": None,
    "httpx": "0.28.1",
    "httpcore": "1.0.9",
    "h11": "0.16.0",
    "aiohttp": "3.14.4",
    "azure-identity": "1.25.1",
    "azure-core": "1.38.0",
    "msal": "1.37.0",
}

_RESOLUTION = "litellm/litellm_core_utils/get_llm_provider_logic.py"
_GPT = "litellm/llms/openai/chat/gpt_transformation.py"
_ANTHROPIC = "litellm/llms/anthropic/chat/transformation.py"
_ANTHROPIC_HANDLER = "litellm/llms/anthropic/chat/handler.py"
_ANTHROPIC_COMMON = "litellm/llms/anthropic/common_utils.py"
_OPENAI_CONFIG = "litellm/llms/openai/openai.py"
_PROXY = "litellm/llms/litellm_proxy/chat/transformation.py"
_AZURE_AI_CHAT = "litellm/llms/azure_ai/chat/transformation.py"
_AZURE_COMMON = "litellm/llms/azure/common_utils.py"
_SDK_AZURE = "openai/lib/azure.py"
_GPT5 = "litellm/llms/openai/chat/gpt_5_transformation.py"
_COMMON = (
    _RESOLUTION,
    _PROXY,
    _OPENAI_CONFIG,
    _GPT,
    _AZURE_AI_CHAT,
    "litellm/llms/azure/azure.py",
    _AZURE_COMMON,
    "openai",
    "openai/_client.py",
    _SDK_AZURE,
    "litellm/main.py",
    "litellm/utils.py",
    "litellm/secret_managers/main.py",
    "litellm/llms/custom_httpx",
    "httpx",
    "httpcore",
    "h11",
    "aiohttp/helpers.py",
)
_AZURE = (
    "litellm/llms/azure",
    "litellm/secret_managers/get_azure_ad_token_provider.py",
    "azure/identity/_credentials/default.py",
    "azure/identity/_credentials/environment.py",
    "azure/identity/_credentials/workload_identity.py",
    "azure/identity/_credentials/managed_identity.py",
    "azure/identity/_credentials/app_service.py",
    "azure/identity/_credentials/azure_arc.py",
    "azure/identity/_credentials/azure_ml.py",
    "azure/identity/_credentials/cloud_shell.py",
    "azure/identity/_credentials/imds.py",
    "azure/identity/_credentials/service_fabric.py",
    "azure/identity/_internal/managed_identity_base.py",
    "azure/identity/_internal/managed_identity_client.py",
    "azure/identity/_internal/msal_managed_identity_client.py",
    "azure/identity/_internal/pipeline.py",
    "azure/core/pipeline/policies/_universal.py",
    "msal/managed_identity.py",
)
_IDENTITY_HEADERS = {"IDENTITY_HEADER", "MSI_SECRET"}
_IDENTITY_URLS = {"IDENTITY_ENDPOINT", "IMDS_ENDPOINT", "MSI_ENDPOINT", "AZURE_POD_IDENTITY_AUTHORITY_HOST"}
_ROUTE_MODULES = {
    "anthropic": (*_COMMON, "litellm/llms/anthropic"),
    "azure": (*_COMMON, *_AZURE, "litellm/llms/openai"),
    "azure_ai": (
        *_COMMON,
        *_AZURE,
        _GPT5,
        _ANTHROPIC,
        _ANTHROPIC_HANDLER,
        _ANTHROPIC_COMMON,
        "litellm/llms/azure_ai",
    ),
    "bedrock": (*_COMMON, "litellm/llms/bedrock", _ANTHROPIC, "botocore", "boto3"),
    "openai": (*_COMMON, "litellm/llms/openai"),
    "openrouter": (*_COMMON, "litellm/llms/openrouter"),
}


class OutsideUse(StrEnum):
    URL = "service endpoint"
    TLS_PATH = "TLS path"
    PROXY = "proxy configuration"
    FLAG = "transport or client option"
    CREDENTIAL = "credential endpoint or source"
    OTHER = "other route"
    HEADER = "checked credential endpoint header"


# Keep exceptions local to the module that reads them. In particular, a
# different adapter reading a name from the shared dispatcher needs review.
_OUTSIDE: dict[str, dict[OutsideUse, set[str]]] = {
    "azure/identity/_credentials/managed_identity.py": {OutsideUse.FLAG: {"IDENTITY_SERVER_THUMBPRINT"}},
    "azure/identity/_credentials/service_fabric.py": {OutsideUse.FLAG: {"IDENTITY_SERVER_THUMBPRINT"}},
    "azure/identity/_credentials/azure_arc.py": {OutsideUse.CREDENTIAL: {"PROGRAMDATA"}},
    "msal/managed_identity.py": {OutsideUse.FLAG: {"IDENTITY_SERVER_THUMBPRINT"}},
    _ANTHROPIC_COMMON: {
        # litellm/llms/anthropic/common_utils.py:989-990,998,1009. Azure AI uses
        # Azure authentication in litellm/llms/azure_ai/anthropic/transformation.py:75-101.
        OutsideUse.URL: {"ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL"},
        OutsideUse.OTHER: {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"},
    },
    # Only Azure deployments consult these Azure credentials and endpoints.
    _AZURE_AI_CHAT: {OutsideUse.OTHER: {"AZURE_AI_API_BASE", "AZURE_AI_API_KEY"}},
    _AZURE_COMMON: {
        OutsideUse.OTHER: {
            "AZURE_AUTHORITY_HOST",
            "AZURE_TENANT_ID",
            "AZURE_CLIENT_ID",
            "AZURE_CLIENT_SECRET",
            "AZURE_USERNAME",
            "AZURE_PASSWORD",
            "AZURE_SCOPE",
            "AZURE_API_BASE",
            "AZURE_API_VERSION",
            "AZURE_API_KEY",
            "AZURE_OPENAI_API_KEY",
            "AZURE_AD_TOKEN",
        },
    },
    _SDK_AZURE: {OutsideUse.OTHER: {"AZURE_OPENAI_API_KEY", "AZURE_OPENAI_AD_TOKEN", "AZURE_OPENAI_ENDPOINT"}},
    # Endpoint selection can read these names during resolution. Admission
    # rejects a different provider before dispatch.
    _RESOLUTION: {
        OutsideUse.OTHER: {
            "PERPLEXITYAI_API_KEY",
            "ANYSCALE_API_KEY",
            "DEEPINFRA_API_KEY",
            "MISTRAL_API_KEY",
            "GROQ_API_KEY",
            "NVIDIA_NIM_API_KEY",
            "CEREBRAS_API_KEY",
            "BASETEN_API_KEY",
            "SAMBANOVA_API_KEY",
            "AI21_API_KEY",
            "CODESTRAL_API_KEY",
            "EMPOWER_API_KEY",
            "DEEPSEEK_API_KEY",
            "TOGETHER_API_KEY",
            "TOGETHER_AI_API_KEY",
            "TOGETHERAI_API_KEY",
            "TOGETHER_AI_TOKEN",
            "OLLAMA_API_KEY",
            "FRIENDLIAI_API_KEY",
            "FRIENDLI_TOKEN",
            "GALADRIEL_API_KEY",
            "LLAMA_API_KEY",
            "FEATHERLESS_AI_API_KEY",
            "DASHSCOPE_API_KEY",
            "MODELSCOPE_API_KEY",
            "MOONSHOT_API_KEY",
            "MINIMAX_API_KEY",
            "PUBLICAI_API_KEY",
            "SYNTHETIC_API_KEY",
            "STIMA_API_KEY",
            "NANOGPT_API_KEY",
            "POE_API_KEY",
            "CHUTES_API_KEY",
            "V0_API_KEY",
            "LAMBDA_API_KEY",
            "INCEPTION_API_KEY",
            "HYPERBOLIC_API_KEY",
            "VERCEL_AI_GATEWAY_API_KEY",
            "WANDB_API_KEY",
            "PINSTRIPES_API_KEY",
            "META_API_KEY",
            "GIGACHAT_API_KEY",
            "AI21_API_BASE",
            "ANYSCALE_API_BASE",
            "EMPOWER_API_BASE",
            "NVIDIA_NIM_API_BASE",
            "NVIDIA_RIVA_API_BASE",
            "NVIDIA_RIVA_API_KEY",
            "SONIOX_API_BASE",
            "SONIOX_API_KEY",
            "CEREBRAS_API_BASE",
            "BASETEN_API_BASE",
            "SAMBANOVA_API_BASE",
            "LLAMA_API_BASE",
            "NEBIUS_API_BASE",
            "NEBIUS_API_KEY",
            "OLLAMA_API_BASE",
            "VOLCENGINE_API_BASE",
            "VOLCENGINE_API_KEY",
            "CODESTRAL_API_BASE",
            "DEEPSEEK_API_BASE",
            "TENCENT_API_BASE",
            "TENCENT_API_KEY",
            "GITHUB_API_BASE",
            "GITHUB_API_KEY",
            "TOGETHER_AI_API_BASE",
            "FRIENDLI_API_BASE",
            "GALADRIEL_API_BASE",
            "NOVITA_API_BASE",
            "NOVITA_API_KEY",
            "WANDB_API_BASE",
            "LANGGRAPH_API_BASE",
            "LANGGRAPH_API_KEY",
            "MANUS_API_BASE",
            "MANUS_API_KEY",
            "GIGACHAT_API_BASE",
        },
    },
    "litellm/utils.py": {
        OutsideUse.PROXY: {"NO_PROXY"},
        OutsideUse.OTHER: {"AZURE_API_VERSION", "VERTEXAI_LOCATION", "VERTEX_LOCATION"},
    },
    "litellm/llms/custom_httpx": {
        OutsideUse.TLS_PATH: {"SSL_CERT_FILE", "SSL_CERTIFICATE"},
        OutsideUse.FLAG: {"SSL_VERIFY", "SSL_SECURITY_LEVEL", "SSL_ECDH_CURVE", "DISABLE_AIOHTTP_TRANSPORT"},
        OutsideUse.PROXY: {"AIOHTTP_TRUST_ENV", "DISABLE_AIOHTTP_TRUST_ENV"},
    },
    "httpx": {OutsideUse.TLS_PATH: {"SSL_CERT_FILE", "SSL_CERT_DIR"}},
    "aiohttp/helpers.py": {
        OutsideUse.FLAG: {"AIOHTTP_NO_EXTENSIONS", "PYTHONASYNCIODEBUG"},
        OutsideUse.CREDENTIAL: {"NETRC"},
    },
    "botocore": {OutsideUse.TLS_PATH: {"SSLKEYLOGFILE", "REQUESTS_CA_BUNDLE"}},
    "litellm/secret_managers/main.py": {
        OutsideUse.CREDENTIAL: {"CIRCLE_OIDC_TOKEN", "CIRCLE_OIDC_TOKEN_V2", "ACTIONS_ID_TOKEN_REQUEST_URL", "AZURE_FEDERATED_TOKEN_FILE"},
        OutsideUse.HEADER: {"ACTIONS_ID_TOKEN_REQUEST_TOKEN"},
    },
    "openai": {
        OutsideUse.FLAG: {"DEFER_PYDANTIC_BUILD"},
        OutsideUse.OTHER: {"AZURE_OPENAI_API_KEY", "AZURE_OPENAI_AD_TOKEN", "AZURE_OPENAI_ENDPOINT"},
    },
    "litellm/llms/bedrock": {
        OutsideUse.OTHER: {"AGENTCORE_GATEWAY_URL", "AGENTCORE_SEARCH_TOOL_NAME", "AGENTCORE_MCP_PROTOCOL_VERSION"},
    },
    "litellm/main.py": {
        OutsideUse.FLAG: {"EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER"},
        OutsideUse.OTHER: {
            "AZURE_API_TYPE",
            "AZURE_API_BASE",
            "AZURE_API_VERSION",
            "AZURE_OPENAI_API_KEY",
            "AZURE_API_KEY",
            "AZURE_AD_TOKEN",
            "AZURE_AI_API_BASE",
            "AZURE_AI_API_KEY",
            "BEDROCK_MANTLE_API_BASE",
            "BEDROCK_MANTLE_API_KEY",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_API_BASE",
            "ANTHROPIC_BASE_URL",
            "OPENROUTER_API_BASE",
            "OPENROUTER_API_KEY",
            "OR_API_KEY",
            "OR_SITE_URL",
            "OR_APP_NAME",
            "GROQ_API_BASE",
            "GROQ_API_KEY",
            "A2A_API_BASE",
            "GIGACHAT_API_KEY",
            "GIGACHAT_CREDENTIALS",
            "COMETAPI_KEY",
            "COMETAPI_API_BASE",
            "MINIMAX_API_KEY",
            "MINIMAX_API_BASE",
            "HOSTED_VLLM_API_BASE",
            "HOSTED_VLLM_API_KEY",
            "MISTRAL_API_KEY",
            "MISTRAL_API_BASE",
            "REPLICATE_API_KEY",
            "REPLICATE_API_TOKEN",
            "REPLICATE_API_BASE",
            "NLP_CLOUD_API_KEY",
            "NLP_CLOUD_API_BASE",
            "ALEPH_ALPHA_API_KEY",
            "ALEPHALPHA_API_KEY",
            "ALEPH_ALPHA_API_BASE",
            "COHERE_API_KEY",
            "CO_API_KEY",
            "COHERE_API_BASE",
            "MARITALK_API_KEY",
            "MARITALK_API_BASE",
            "AMAZON_NOVA_API_KEY",
            "AMAZON_NOVA_API_BASE",
            "HF_TOKEN",
            "HUGGINGFACE_API_KEY",
            "COMPACTIFAI_API_KEY",
            "DATABRICKS_API_BASE",
            "DATABRICKS_API_KEY",
            "VERCEL_AI_GATEWAY_API_BASE",
            "VERCEL_AI_GATEWAY_API_KEY",
            "VERCEL_SITE_URL",
            "VERCEL_APP_NAME",
            "VERCEL_OIDC_TOKEN",
            "VERTEXAI_PROJECT",
            "VERTEXAI_LOCATION",
            "VERTEXAI_CREDENTIALS",
            "VERTEXAI_API_BASE",
            "VERTEX_PROJECT",
            "VERTEX_LOCATION",
            "VERTEX_CREDENTIALS",
            "VERTEX_API_BASE",
            "PALM_API_KEY",
            "GEMINI_API_BASE",
            "PREDIBASE_TENANT_ID",
            "PREDIBASE_API_BASE",
            "PREDIBASE_API_KEY",
            "CODESTRAL_API_KEY",
            "INCEPTION_API_BASE",
            "INCEPTION_API_KEY",
            "WATSONX_APIKEY",
            "WATSONX_API_KEY",
            "WX_API_KEY",
            "WATSONX_API_BASE",
            "WATSONX_URL",
            "WX_URL",
            "WML_URL",
            "OLLAMA_API_BASE",
            "OLLAMA_API_KEY",
            "CLOUDFLARE_API_KEY",
            "CLOUDFLARE_API_BASE",
            "GDC_API_KEY",
            "GDC_API_BASE",
            "BYTEZ_API_KEY",
            "LEMONADE_API_KEY",
            "OVHCLOUD_API_KEY",
            "OVHCLOUD_API_BASE",
            "OPENAI_LIKE_API_BASE",
            "OPENAI_LIKE_API_KEY",
            "FIREWORKS_AI_API_KEY",
            "NEBIUS_API_KEY",
            "NEBIUS_API_BASE",
            "WANDB_API_KEY",
            "WANDB_API_BASE",
            "SAMBANOVA_API_KEY",
            "SAMBANOVA_API_BASE",
            "XINFERENCE_API_KEY",
            "XINFERENCE_API_BASE",
            "ARK_API_KEY",
            "VOLCENGINE_API_KEY",
            "SNOWFLAKE_JWT",
        },
    },
}


def _installed_version(package: str) -> str | None:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def test_provider_versions() -> None:
    installed = {package: _installed_version(package) for package in REVIEWED_VERSIONS}
    assert installed == REVIEWED_VERSIONS, "Re-run the provider environment inventory review and update REVIEWED_VERSIONS"


_GROQ_BASE = "https://api.groq.com/openai/v1/UrlCanary"
_BEDROCK_ID = "claude-sonnet-4-5-20250929-v1:0"
_RESOLVER_CASES = (
    ("anthropic/example", None, "anthropic"),
    ("azure/example", None, "azure"),
    ("azure_ai/example", None, "azure_ai"),
    ("bedrock/example", None, "bedrock"),
    ("openai/example", None, "openai"),
    ("openrouter/example", None, "openrouter"),
    ("gpt-4o", _GROQ_BASE, "groq"),
    (_BEDROCK_ID, None, "bedrock"),
    ("azure_ai/gpt-4o", "https://example.test/v1", "azure"),
)


@pytest.mark.parametrize(("model", "api_base", "expected"), _RESOLVER_CASES)
def test_provider_resolution(model: str, api_base: str | None, expected: str) -> None:
    import litellm

    assert litellm.get_llm_provider(model=model, api_base=api_base)[1] == expected


def _boot_options(tmp_path: Path, model: str) -> dict[str, str | bytes | Path | float]:
    return {
        "data_dir": tmp_path,
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "composer_prompt_guard_mode": "debug-when-unconfigured",
        "shareable_link_signing_key": b"\x00" * 32,
        "composer_model": model,
        "composer_advisor_model": "test/advisor",
    }


@pytest.mark.parametrize(
    ("model", "api_base", "configured", "resolved", "advisor"),
    [
        ("gpt-4o", _GROQ_BASE, "openai", "groq", False),
        ("gpt-ModelCanary", _GROQ_BASE, "openai", "groq", False),
        ("gpt-ModelCanary", _GROQ_BASE, "openai", "groq", True),
        (_BEDROCK_ID, None, "anthropic", "bedrock", False),
        ("azure_ai/gpt-4o", "https://example.test/v1", "azure_ai", "azure", False),
        ("anthropic/example", None, "anthropic", "litellm_proxy", False),
    ],
)
def test_route_mismatch_at_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, api_base: str | None, configured: str, resolved: str, advisor: bool
) -> None:
    options = _boot_options(tmp_path, "openai/example" if advisor else model)
    if advisor:
        options["composer_advisor_model"] = model
    if api_base is not None:
        prefix = "composer_advisor_endpoint_" if advisor else "composer_endpoint_"
        options[prefix + "base_url"] = api_base
        options[prefix + "api_key"] = "KeyCanary"
    if resolved == "litellm_proxy":
        monkeypatch.setenv("USE_LITELLM_PROXY", "True")
    monkeypatch.setenv("GROQ_API_KEY", "EnvironmentCanary")
    refusal = _expect_route_mismatch(options)
    assert vars(refusal) == {"configured": configured, "resolved": resolved}
    assert refusal.__cause__ is refusal.__context__ is None
    for part in (model, "ModelCanary", "UrlCanary", "KeyCanary", "EnvironmentCanary"):
        assert part not in repr((str(refusal), refusal, refusal.args))


def test_matching_prefixed_routes_at_boot(tmp_path: Path) -> None:
    options = _boot_options(tmp_path, "openai/gpt-4o")
    options["composer_endpoint_base_url"] = _GROQ_BASE
    options["composer_endpoint_api_key"] = "KeyCanary"
    options["composer_advisor_model"] = f"bedrock/{_BEDROCK_ID}"
    WebSettings.model_validate(options)


@pytest.mark.parametrize("role", ["composer", "composer_advisor"])
def test_azure_endpoint_uses_one_configured_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    from elspeth.web.composer.provider_config import ProviderCredentialConflict

    options = _boot_options(tmp_path, "test/primary")
    options[f"{role}_model"] = "azure/example"
    options[f"{role}_endpoint_base_url"] = "https://example.test/v1"
    key_field = f"{role}_endpoint_api_key"
    options[key_field] = "PrimaryExample"
    WebSettings.model_validate(options)

    monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", "AmbientExample")
    with pytest.raises(ProviderCredentialConflict, match="AZURE_OPENAI_AD_TOKEN") as caught:
        WebSettings.model_validate(options)
    refusal = caught.value
    assert f"ELSPETH_WEB__{key_field.upper()}" in str(refusal)
    assert refusal.__cause__ is refusal.__context__ is None
    for marker in ("PrimaryExample", "AmbientExample"):
        assert marker not in repr((refusal, vars(refusal), refusal.args))

    del options[key_field], options[f"{role}_endpoint_base_url"]
    WebSettings.model_validate(options)


def test_provider_fallback_selection_is_route_specific() -> None:
    from elspeth.core.provider_environment import require_provider_namespace

    with pytest.raises(ValueError, match="credential fallbacks"):
        require_provider_namespace("bedrock", unused_fallbacks=frozenset({"OPENAI_ORG_ID"}))


@pytest.mark.asyncio
@pytest.mark.parametrize("family", [ProviderInvocationFamily.PRIMARY, ProviderInvocationFamily.PLANNER, ProviderInvocationFamily.ADVISOR])
@pytest.mark.parametrize("conflict", ["route", "identity"])
async def test_route_mismatch_at_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: ProviderInvocationFamily, conflict: str
) -> None:
    import litellm

    from elspeth.web.composer.provider_config import ProviderCredentialConflict, ProviderRouteMismatch
    from elspeth.web.composer.provider_gateway import _litellm_acompletion
    from elspeth.web.composer.provider_quota import provider_call_scope
    from tests.fixtures.provider_custody import _fenced_provider_owner

    options = _boot_options(tmp_path, "azure/primary" if conflict == "identity" else "gpt-4o")
    options["composer_advisor_model"] = "azure/advisor" if conflict == "identity" else "gpt-4o-mini"
    settings = WebSettings.model_validate(options)
    advisor = family is ProviderInvocationFamily.ADVISOR
    model = settings.composer_advisor_model if advisor else settings.composer_model
    entered = False

    async def unexpected_completion(**kwargs: object) -> None:
        nonlocal entered
        entered = True
        pytest.fail("Unexpected provider dispatch")

    monkeypatch.setattr(litellm, "acompletion", unexpected_completion)
    if conflict == "identity":
        monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", "AmbientExample")
    with _fenced_provider_owner() as (_, owner, _coordinator):
        custody = owner.mint(family)
        with pytest.raises(ProviderCredentialConflict if conflict == "identity" else ProviderRouteMismatch) as caught:
            async with provider_call_scope(custody):
                projection = lower_for_provider([UserMessage("Hello")])
                await _litellm_acompletion(
                    provider_custody=custody,
                    prompt_guard_mount=None,
                    prompt_guard_mode=settings.composer_prompt_guard_mode,
                    prompt_guard_role="advisor" if advisor else "composer",
                    prompt_guard_user_prompt="Hello",
                    messages=projection.messages,
                    prompt_guard_evidence=projection.evidence,
                    model=model,
                    api_base="https://example.test/v1" if conflict == "identity" else _GROQ_BASE,
                    api_key="KeyCanary",
                )
        if conflict == "identity":
            key = "ELSPETH_WEB__COMPOSER_ADVISOR_ENDPOINT_API_KEY" if advisor else "ELSPETH_WEB__COMPOSER_ENDPOINT_API_KEY"
            assert key in str(caught.value)
        else:
            assert isinstance(caught.value, ProviderRouteMismatch)
            assert (caught.value.configured, caught.value.resolved) == ("openai", "groq")
        assert not entered
        assert custody.attempt is None and custody.call is None
        guard, disposition = await owner.service.get_messages(UUID(custody.context.fence.session_id))
        assert guard.tool_calls is not None and guard.tool_calls[0]["_kind"] == "prompt_guard_audit"
        assert disposition.role == "audit" and disposition.tool_calls is None
        event = json.loads(disposition.content)
        assert event["kind"] == "provider_attempt.cancelled_before_dispatch"
        assert event["requested_model"] == model


def test_provider_admission_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[bool] = []

    def blocked(*args: object, **kwargs: object) -> None:
        attempts.append(True)
        raise RuntimeError("Socket operation during admission")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    with pytest.raises(RuntimeError):
        socket.create_connection(("127.0.0.1", 9))
    assert attempts == [True]
    attempts.clear()

    for model, api_base, expected in _RESOLVER_CASES:
        options = _boot_options(tmp_path, model)
        if api_base is not None:
            options["composer_endpoint_base_url"] = api_base
            options["composer_endpoint_api_key"] = "KeyCanary"
        if model.startswith(f"{expected}/"):
            WebSettings.model_validate(options)
        else:
            _expect_route_mismatch(options)
    monkeypatch.setenv("USE_LITELLM_PROXY", "True")
    _expect_route_mismatch(_boot_options(tmp_path, "anthropic/example"))
    assert not attempts


def _expect_route_mismatch(options: dict[str, str | bytes | Path | float]) -> Exception:
    # Keep the boot call comparable with versions predating this error.
    try:
        WebSettings.model_validate(options)
    except Exception as refusal:
        assert type(refusal).__name__ == "ProviderRouteMismatch"
        return refusal
    raise AssertionError("Expected boot to refuse a different resolved provider")


_IMPORT_PROBE = """
import json
import socket
import sys
from pathlib import Path

expected_package, data_dir, primary, advisor, output = sys.argv[1:]
attempts = []

def blocked(*args, **kwargs):
    attempts.append(True)
    raise RuntimeError("Socket operation during import or validation")

socket.socket.connect = socket.socket.connect_ex = blocked
socket.create_connection = socket.getaddrinfo = blocked
try:
    socket.create_connection(("127.0.0.1", 9))
except RuntimeError:
    control = attempts.copy()
else:
    raise AssertionError("Socket recorder did not fire")
attempts.clear()

import elspeth.web
from elspeth.core.provider_environment import EnvironmentRefusal, ProviderEnvironmentHeaderError

assert Path(elspeth.web.__file__).parent == Path(expected_package)
try:
    import elspeth.web.config
except ProviderEnvironmentHeaderError as exc:
    assert exc.variable == "LITELLM_USER_AGENT" and exc.category is EnvironmentRefusal.VALUE
    assert exc.header_name == "User-Agent" and exc.__cause__ is exc.__context__ is None
    assert "litellm" not in sys.modules and control == [True] and attempts == []
    Path(output).write_text(json.dumps({"refusal": str(exc)}), encoding="utf-8")
    sys.exit(0)

from elspeth.web.config import WebSettings

assert elspeth.web.config.__file__.startswith(expected_package), elspeth.web.config.__file__
before = "litellm" in sys.modules
WebSettings.model_validate(
    {
        "data_dir": Path(data_dir),
        "secret_key": "this-non-loopback-secret-is-long-enough",
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "composer_prompt_guard_mode": "debug-when-unconfigured",
        "shareable_link_signing_key": bytes(range(32)),
        "composer_model": primary,
        "composer_advisor_model": advisor,
    }
)
result = {"before": before, "after": "litellm" in sys.modules, "control": control, "attempts": attempts}
Path(output).write_text(json.dumps(result), encoding="utf-8")
"""


def _boot_import_probe(tmp_path: Path, primary: str, advisor: str, *, user_agent: str | None = None) -> dict[str, object]:
    # A fresh interpreter: this process may already hold LiteLLM.
    import elspeth.web

    package = str(Path(elspeth.web.__file__).parent)
    environment = {name: value for name, value in os.environ.items() if not name.startswith(("OPENAI_", "LITELLM_", "USE_LITELLM"))}
    environment["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    if user_agent is not None:
        environment["LITELLM_USER_AGENT"] = user_agent
    output = tmp_path / "import-result.json"
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE, package, str(tmp_path), primary, advisor, str(output)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    probe: dict[str, object] = json.loads(output.read_text(encoding="utf-8"))
    if user_agent is not None:
        assert user_agent not in repr(probe) and user_agent not in result.stdout + result.stderr
    return probe


def test_import_refuses_malformed_litellm_user_agent(tmp_path: Path) -> None:
    probe = _boot_import_probe(tmp_path, "test/primary", "test/advisor", user_agent="IndigoCanaryé")
    assert probe == {"refusal": "'LITELLM_USER_AGENT': inadmissible header value"}


@pytest.mark.parametrize(
    ("primary", "advisor", "imported"),
    [
        ("test/primary", "test/advisor", False),
        ("openai/example", "test/advisor", True),
        ("test/primary", "anthropic/example", True),
    ],
)
def test_boot_imports_litellm_only_for_llm_routes(tmp_path: Path, primary: str, advisor: str, imported: bool) -> None:
    probe = _boot_import_probe(tmp_path, primary, advisor)
    assert probe["control"] == [True]
    assert probe["attempts"] == []
    assert probe["before"] is False
    assert probe["after"] is imported


def test_unresolved_model_keeps_environment_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.provider_environment import ProviderEnvironmentHeaderError

    options = _boot_options(tmp_path, "gpt-unknown-model")
    WebSettings.model_validate(options)
    monkeypatch.setenv("OPENAI_ORG_ID", "é")
    with pytest.raises(ProviderEnvironmentHeaderError):
        WebSettings.model_validate(options)


@pytest.mark.parametrize(
    ("model", "name"),
    [
        ("openai/example", "OPENAI_EXAMPLE"),
        ("anthropic/example", "ANTHROPIC_EXAMPLE"),
        ("bedrock/example", "AWS_EXAMPLE"),
        ("bedrock/claude_platform/example", "ANTHROPIC_AWS_WORKSPACE_ID"),
        ("bedrock/claude_platform/example", "ANTHROPIC_WORKSPACE_ID"),
        ("bedrock/claude_platform/example", "ANTHROPIC_AWS_API_KEY"),
        ("anthropic/example", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"),
    ],
)
def test_provider_namespace_at_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, name: str) -> None:
    options = _boot_options(tmp_path, model)
    monkeypatch.setenv(name, "")
    WebSettings.model_validate(options)
    monkeypatch.setenv(name, "é")
    with pytest.raises(Exception, match=rf"^'{name}': inadmissible header value$") as caught:
        WebSettings.model_validate(options)
    assert type(caught.value).__name__ == "ProviderEnvironmentHeaderError"
    assert caught.value.__context__ is caught.value.__cause__ is None


@pytest.mark.parametrize("model", ["azure/example", "azure_ai/example"])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("name", sorted(_IDENTITY_HEADERS | _IDENTITY_URLS))
def test_managed_identity_at_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, explicit: bool, name: str) -> None:
    from elspeth.core.provider_environment import ProviderEnvironmentHeaderError

    options = _boot_options(tmp_path, model)
    if explicit:
        options["composer_endpoint_base_url"] = "https://example.test/v1"
        options["composer_endpoint_api_key"] = "example"  # secret-scan: allow-this-line
    monkeypatch.setenv(name, "https://example.test/é" if name in _IDENTITY_URLS else "é")
    if name in _IDENTITY_URLS:
        WebSettings.model_validate(options)
        return
    with pytest.raises(ProviderEnvironmentHeaderError) as caught:
        WebSettings.model_validate(options)
    assert caught.value.variable == name
    assert str(caught.value) == f"{name!r}: inadmissible header value"
    assert "é" not in repr(caught.value)
    assert caught.value.__context__ is caught.value.__cause__ is None


@pytest.mark.parametrize("provider", sorted(_ROUTE_MODULES))
@pytest.mark.parametrize("name", ["OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_CUSTOM_HEADERS", "OPENAI_ORGANIZATION"])
def test_shared_sdk_headers_at_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, name: str) -> None:
    from elspeth.core.provider_environment import EnvironmentRefusal, ProviderEnvironmentHeaderError

    options = _boot_options(tmp_path, f"{provider}/example")
    custom = name == "OPENAI_CUSTOM_HEADERS"
    prefix = "X-First: IndigoCanary\nX-Second: " if custom else ""
    for value in ("ordinary", "a\x01b", "a\x7fb"):
        monkeypatch.setenv(name, prefix + value)
        WebSettings.model_validate(options)
    monkeypatch.setenv(name, prefix + "CobaltCanaryéAmberCanary")
    with pytest.raises(ProviderEnvironmentHeaderError) as caught:
        WebSettings.model_validate(options)
    refusal = caught.value
    assert refusal.variable == name
    assert refusal.category is (EnvironmentRefusal.LINE if custom else EnvironmentRefusal.VALUE)
    assert refusal.__context__ is refusal.__cause__ is None
    for part in ("CobaltCanary", "é", "AmberCanary", "X-First", "IndigoCanary", "X-Second"):
        assert part not in repr((str(refusal), refusal, refusal.args, vars(refusal)))


def test_litellm_user_agent_admits_inner_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.litellm_policy import configure_litellm_pricing

    monkeypatch.setenv("LITELLM_USER_AGENT", "client\tagent")
    configure_litellm_pricing()


def test_litellm_user_agent_refuses_line_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
    from elspeth.core.litellm_policy import configure_litellm_pricing
    from elspeth.core.provider_environment import EnvironmentRefusal, ProviderEnvironmentHeaderError

    monkeypatch.setenv("LITELLM_USER_AGENT", "IndigoCanary\nAmberCanary")
    with pytest.raises(InvalidHTTPHeaderValue) as caught:
        configure_litellm_pricing()
    refusal = caught.value
    assert isinstance(refusal, ProviderEnvironmentHeaderError)
    assert refusal.variable == "LITELLM_USER_AGENT" and refusal.category is EnvironmentRefusal.VALUE
    assert refusal.header_name == "User-Agent"
    assert refusal.__context__ is refusal.__cause__ is None
    for part in ("IndigoCanary", "AmberCanary"):
        assert part not in repr((refusal, refusal.args, vars(refusal)))


def test_environment_matches_httpx_and_h11() -> None:
    from elspeth.core.provider_environment import ProviderEnvironmentHeaderError
    from elspeth.web.composer.provider_config import require_provider_environment

    values = [f"a{chr(byte)}b" for byte in range(256)]
    values.extend(["", " a", "a ", "\ta", "a\t", "a  b", "a\t\tb", "a \t b", "雪"])
    for value in values:
        with patch.object(os, "environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True", "OPENAI_ORG_ID": value}):
            try:
                headers = httpx.Headers({"Host": "example.test", "X-Test": value})
                h11.Request(method="GET", target="/", headers=headers.raw)
            except (UnicodeEncodeError, h11.LocalProtocolError):
                with pytest.raises(ProviderEnvironmentHeaderError):
                    require_provider_environment("openai/example")
            else:
                require_provider_environment("openai/example")


def _environment_keys(node: ast.AST) -> Iterator[ast.expr]:
    if isinstance(node, ast.Call):
        function = ast.unparse(node.func)
        method = function.split(".")[-1]
        if method == "_resolve_env_var" and len(node.args) >= 3:
            yield node.args[2]
        elif function in ("os.environ.get", "_os.environ.get", "os.getenv", "environ.get", "getenv") or method in (
            "get_secret",
            "get_secret_str",
            "get_secret_bool",
        ):
            if node.args:
                yield node.args[0]
            else:
                for keyword in node.keywords:
                    if keyword.arg in ("key", "secret_name", "name"):
                        yield keyword.value
    elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and ast.unparse(node.value) in ("os.environ", "environ"):
        yield node.slice


def _environment_reads(tree: ast.Module) -> Iterator[str]:
    # Azure Core uses both self.CONSTANT and Policy.CONSTANT as environment keys.
    constants: dict[tuple[str, str], str] = {}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for statement in cls.body:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                target = statement.targets[0]
            elif isinstance(statement, ast.AnnAssign):
                target = statement.target
            else:
                continue
            value = statement.value
            if isinstance(target, ast.Name) and isinstance(value, ast.Constant) and isinstance(value.value, str):
                constants[cls.name, target.id] = value.value

    def visit(node: ast.AST, owner: str | None) -> Iterator[str]:
        if isinstance(node, ast.ClassDef):
            owner = node.name
        for key in _environment_keys(node):
            if isinstance(key, ast.Attribute) and isinstance(key.value, ast.Name):
                receiver = owner if key.value.id == "self" else key.value.id
                if receiver is not None and (receiver, key.attr) in constants:
                    yield constants[receiver, key.attr]
                    continue
            yield from _literal(key)
        for child in ast.iter_child_nodes(node):
            yield from visit(child, owner)

    yield from visit(tree, None)


def _literal(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "EnvironmentVariables":
        yield node.attr


def _installed_reads(module: str) -> set[str]:
    package = module.partition("/")[0]
    if package == "azure":
        package = "-".join(module.split("/")[:2])
    root = metadata.distribution(package).locate_file(module)
    assert isinstance(root, Path), "an installed distribution locates files on disk"
    # Installed packages are outside the project tree and its Git allowlist.
    paths = [root] if root.is_file() else list(iter_python_files(root))
    assert paths, module
    names: set[str] = set()
    for path in paths:
        source = path.read_bytes()
        if not any(token in source for token in (b"environ", b"getenv", b"get_secret", b"_resolve_env_var")):
            continue
        tree = ast.parse(source, filename=str(path))
        names.update(_environment_reads(tree))
        # Botocore resolves credential and configuration names through tables.
        if package == "botocore" and path.name in ("credentials.py", "configprovider.py"):
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for item in ast.walk(node.value):
                        names.update(
                            name for name in _literal(item) if name.startswith(("AWS_", "BOTO_", "BOTOCORE_")) and name.isidentifier()
                        )
    return names


def test_environment_read_forms() -> None:
    tree = ast.parse(
        """
os.environ.get("A")
_os.environ.get("SDK")
os.getenv("B")
os.environ["C"]
get_secret_str("D")
get_secret(secret_name="E")
self._resolve_env_var(params, "field", "F")
os.environ[EnvironmentVariables.G]
os.environ["WRITE"] = "value"
other.get("OTHER")
os.getenv(dynamic, "DEFAULT")
"""
    )
    assert set(_environment_reads(tree)) == {"A", "B", "C", "D", "E", "F", "G", "SDK"}


def test_environment_class_constant_reads() -> None:
    tree = ast.parse(
        """
class Policy:
    KEY = "AGENT"
    LOG: str = "LOGGING"
    def read(self):
        os.environ.get(self.KEY, None)
        os.environ.get(Policy.LOG, False)
"""
    )
    assert set(_environment_reads(tree)) == {"AGENT", "LOGGING"}


def test_environment_class_constants_require_a_matching_key() -> None:
    tree = ast.parse(
        """
class Other:
    KEY = "UNRELATED"
class Policy:
    OPTION = "DEFAULT"
    def read(self):
        os.environ.get(self.KEY, self.OPTION)
        os.getenv(other.OPTION)
        other.get(Policy.OPTION)
"""
    )
    assert set(_environment_reads(tree)) == set()


@pytest.mark.asyncio
async def test_python_header_serializer_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiohttp import http_writer
    from aiohttp.base_protocol import BaseProtocol
    from multidict import CIMultiDict

    from elspeth.web.composer.provider_gateway import _provider_header_failure

    def _py_serialize_headers(status_line: str, headers: CIMultiDict[str]) -> bytes:
        raise ValueError

    loop = asyncio.get_running_loop()
    writer = http_writer.StreamWriter(BaseProtocol(loop), loop)
    for serializer, expected in ((http_writer._py_serialize_headers, True), (_py_serialize_headers, False)):
        monkeypatch.setattr(http_writer, "_serialize_headers", serializer)
        with pytest.raises(ValueError) as caught:
            await writer.write_headers("GET / HTTP/1.1", CIMultiDict({"X-Test": "a\x01b"}))
        assert _provider_header_failure(caught.value) is expected


@pytest.mark.parametrize("provider", sorted(_ROUTE_MODULES))
@pytest.mark.parametrize("name", ["OPENAI_IDENTITY_TOKEN_FILE", "LITELLM_OIDC_ALLOWED_CREDENTIAL_DIRS"])
def test_shared_paths_accept_unicode(monkeypatch: pytest.MonkeyPatch, provider: str, name: str) -> None:
    from elspeth.web.composer.provider_config import require_provider_environment

    monkeypatch.setenv(name, "/srv/données/token")
    require_provider_environment(f"{provider}/example")


@pytest.mark.parametrize("model", ["azure/example", "azure_ai/example"])
def test_azure_certificate_path_accepts_unicode(model: str) -> None:
    from elspeth.web.composer.provider_config import require_provider_environment

    with patch.object(os, "environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True", "AZURE_CERTIFICATE_PATH": "certificats/clé.pem"}):
        require_provider_environment(model)
        require_provider_environment(model, explicit_key_role="composer")


def test_installed_provider_environment_inventory() -> None:
    from elspeth.core.provider_environment import (
        PROVIDER_ENVIRONMENT_EXEMPTIONS,
        PROVIDER_ENVIRONMENTS,
        PROVIDER_SHARED_HEADER_NAMES,
        PROVIDER_SHARED_PREFIXES,
        EnvironmentRefusal,
        EnvironmentUse,
        ProviderEnvironmentHeaderError,
    )
    from elspeth.web.composer.provider_config import PROVIDER_REQUIRED_ENV_KEYS, require_provider_environment

    reads = {module: _installed_reads(module) for module in {item for modules in _ROUTE_MODULES.values() for item in modules}}
    assert {"OPENAI_API_KEY", "OPENAI_CUSTOM_HEADERS", "AZURE_OPENAI_AD_TOKEN"} <= reads["openai"]
    sdk_headers = {"OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_CUSTOM_HEADERS"}
    assert sdk_headers <= reads["openai/_client.py"]
    assert "OPENAI_API_TYPE" in reads["openai"]
    assert "OPENAI_ORGANIZATION" in reads["litellm/main.py"]
    assert {"USE_LITELLM_PROXY", "LITELLM_PROXY_API_BASE", "LITELLM_PROXY_API_KEY"} <= reads[_PROXY]
    assert {"ANTHROPIC_AWS_API_KEY", "ANTHROPIC_AWS_WORKSPACE_ID", "ANTHROPIC_WORKSPACE_ID"} <= reads["litellm/llms/bedrock"]
    assert "LITELLM_USER_AGENT" in reads["litellm/llms/custom_httpx"]
    assert "AZURE_CLIENT_CERTIFICATE_PATH" in reads["azure/identity/_credentials/environment.py"]
    assert "AZURE_CERTIFICATE_PATH" in reads["litellm/secret_managers/get_azure_ad_token_provider.py"]
    assert {"AZURE_HTTP_USER_AGENT", "AZURE_SDK_LOGGING_MULTIRECORD"} <= reads["azure/core/pipeline/policies/_universal.py"]
    assert "IDENTITY_HEADER" in reads["azure/identity/_credentials/app_service.py"]
    assert "MSI_SECRET" in reads["azure/identity/_credentials/azure_ml.py"]
    assert reads["msal/managed_identity.py"] >= _IDENTITY_HEADERS
    assert {"AWS_SESSION_TOKEN", "AWS_CONTAINER_AUTHORIZATION_TOKEN", "_X_AMZN_TRACE_ID"} <= reads["botocore"]
    names = {name for module_reads in reads.values() for name in module_reads}
    assert PROVIDER_ENVIRONMENTS.keys() == PROVIDER_REQUIRED_ENV_KEYS.keys() == _ROUTE_MODULES.keys()
    assert _OUTSIDE["litellm/secret_managers/main.py"][OutsideUse.HEADER] | reads[_PROXY] == PROVIDER_SHARED_HEADER_NAMES
    for module, categories in _OUTSIDE.items():
        for category, entries in categories.items():
            assert isinstance(category, OutsideUse)
            assert entries <= reads[module], (module, entries - reads[module])
    assert PROVIDER_ENVIRONMENT_EXEMPTIONS.keys() <= names
    assert {name for name, use in PROVIDER_ENVIRONMENT_EXEMPTIONS.items() if use is EnvironmentUse.FLAG} == {"BOTOCORE_TCP_KEEPALIVE"}
    assert {name for name, use in PROVIDER_ENVIRONMENT_EXEMPTIONS.items() if use is EnvironmentUse.PATH} == {
        "AWS_CONFIG_FILE",
        "AWS_CA_BUNDLE",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AZURE_CERTIFICATE_PATH",
        "AZURE_CLIENT_CERTIFICATE_PATH",
        "AZURE_FEDERATED_TOKEN_FILE",
        "BOTO_CONFIG",
        "LITELLM_OIDC_ALLOWED_CREDENTIAL_DIRS",
        "OPENAI_IDENTITY_TOKEN_FILE",
    }
    assert {name for name, use in PROVIDER_ENVIRONMENT_EXEMPTIONS.items() if use is EnvironmentUse.URL} == {
        *_IDENTITY_URLS,
        "ANTHROPIC_API_BASE",
        "ANTHROPIC_BASE_URL",
        "AZURE_AI_API_BASE",
        "AZURE_API_BASE",
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "OPENROUTER_API_BASE",
    }
    for provider, route in PROVIDER_ENVIRONMENTS.items():
        modules = _ROUTE_MODULES[provider]
        assert {
            _RESOLUTION,
            _PROXY,
            _OPENAI_CONFIG,
            _GPT,
            _AZURE_AI_CHAT,
            "litellm/llms/azure/azure.py",
            _AZURE_COMMON,
            "openai",
            "openai/_client.py",
            _SDK_AZURE,
            "litellm/main.py",
        } <= set(modules)
        if provider in {"azure", "azure_ai"}:
            assert set(_AZURE) <= set(modules)
            assert {"azure/identity/_internal/pipeline.py", "azure/core/pipeline/policies/_universal.py"} <= set(modules)
        if provider == "azure_ai":
            assert {_OPENAI_CONFIG, _GPT5, _GPT, _ANTHROPIC, _ANTHROPIC_HANDLER, _ANTHROPIC_COMMON} <= set(modules)
        if provider == "openrouter":
            assert _GPT in modules
        if provider == "bedrock":
            assert _ANTHROPIC in modules
        selected: set[str] = set()
        prefixes = PROVIDER_SHARED_PREFIXES + route.prefixes
        for module in modules:
            outside = {name for entries in _OUTSIDE.get(module, {}).values() for name in entries}
            for name in reads[module]:
                if name.startswith(prefixes) or name in PROVIDER_SHARED_HEADER_NAMES or name in route.extra_names:
                    selected.add(name)
                else:
                    assert name in outside, (provider, module, name)
        assert selected >= PROVIDER_SHARED_HEADER_NAMES
        assert selected >= sdk_headers | {"OPENAI_ORGANIZATION", "LITELLM_USER_AGENT"}
        assert (sdk_headers | {"OPENAI_ORGANIZATION"}).isdisjoint(route.key_substitutes)
        assert route.multiline == ("OPENAI_CUSTOM_HEADERS",)
        if provider in {"azure", "azure_ai"}:
            assert selected >= _IDENTITY_HEADERS | _IDENTITY_URLS
            assert _IDENTITY_HEADERS.isdisjoint(route.key_substitutes)
            assert _IDENTITY_HEADERS.isdisjoint(PROVIDER_ENVIRONMENT_EXEMPTIONS)
        else:
            assert _IDENTITY_HEADERS.isdisjoint(route.extra_names)
        assert PROVIDER_SHARED_HEADER_NAMES.isdisjoint(PROVIDER_ENVIRONMENT_EXEMPTIONS)
        assert PROVIDER_SHARED_HEADER_NAMES.isdisjoint(route.key_substitutes)
        assert set(route.key_substitutes + route.multiline) <= selected
        assert set(PROVIDER_REQUIRED_ENV_KEYS[provider]) <= set(route.key_substitutes)
        for name in sorted(selected):
            value = "X-Test: é" if name in route.multiline else "é"
            with patch.object(os, "environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True", name: value}):
                for explicit in (False, True):
                    if name in PROVIDER_ENVIRONMENT_EXEMPTIONS:
                        assert isinstance(PROVIDER_ENVIRONMENT_EXEMPTIONS[name], EnvironmentUse)
                    elif not (explicit and name in route.key_substitutes):
                        with pytest.raises(ProviderEnvironmentHeaderError) as caught:
                            require_provider_environment(f"{provider}/example", explicit_key_role="composer" if explicit else None)
                        assert caught.value.variable == name
                        assert caught.value.category is (EnvironmentRefusal.LINE if name in route.multiline else EnvironmentRefusal.VALUE)
                        continue
                    require_provider_environment(f"{provider}/example", explicit_key_role="composer" if explicit else None)


_ADDRESS_STATUSES = (301, 307, 308)


def _address_transport() -> tuple[httpx.MockTransport, list[str]]:
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/final":
            return httpx.Response(200, text="ok")
        return httpx.Response(int(request.url.path.removeprefix("/")), headers={"location": "/final"})

    return httpx.MockTransport(respond), paths


def _check_sync_address(client: httpx.Client, paths: list[str]) -> None:
    for status in _ADDRESS_STATUSES:
        before = len(paths)
        assert client.get(f"https://configured.example/{status}").status_code == status
        assert len(paths) == before + 1
    before = len(paths)
    assert client.get("https://configured.example/final").status_code == 200
    assert len(paths) == before + 1


async def _check_async_address(client: httpx.AsyncClient, paths: list[str]) -> None:
    for status in _ADDRESS_STATUSES:
        before = len(paths)
        assert (await client.get(f"https://configured.example/{status}")).status_code == status
        assert len(paths) == before + 1
    before = len(paths)
    assert (await client.get("https://configured.example/final")).status_code == 200
    assert len(paths) == before + 1


def test_litellm_clients_send_requests_to_the_configured_address_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler
    from litellm.llms.openai.common_utils import BaseOpenAILLM

    from elspeth.core.litellm_policy import configure_litellm_clients

    async_cases: list[tuple[httpx.AsyncClient, list[str]]] = []
    sync_cases: list[tuple[httpx.Client, list[str]]] = []

    def make_async(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        transport, paths = _address_transport()
        client = httpx.AsyncClient(transport=transport, follow_redirects=True)
        async_cases.append((client, paths))
        return client

    def make_sync(*_args: object, **_kwargs: object) -> httpx.Client:
        transport, paths = _address_transport()
        client = httpx.Client(transport=transport, follow_redirects=True)
        sync_cases.append((client, paths))
        return client

    monkeypatch.setattr(AsyncHTTPHandler, "create_client", make_async)
    monkeypatch.setattr(HTTPHandler, "create_client", make_sync)
    monkeypatch.setattr(BaseOpenAILLM, "_get_async_http_client", staticmethod(make_async))
    monkeypatch.setattr(BaseOpenAILLM, "_get_sync_http_client", staticmethod(make_sync))
    threads = [Thread(target=configure_litellm_clients) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    installed = (
        AsyncHTTPHandler.create_client,
        HTTPHandler.create_client,
        BaseOpenAILLM._get_async_http_client,
        BaseOpenAILLM._get_sync_http_client,
    )
    configure_litellm_clients()
    assert installed == (
        AsyncHTTPHandler.create_client,
        HTTPHandler.create_client,
        BaseOpenAILLM._get_async_http_client,
        BaseOpenAILLM._get_sync_http_client,
    )

    async_handler = AsyncHTTPHandler()
    sync_handler = HTTPHandler()
    openai_async = BaseOpenAILLM._get_async_http_client()
    openai_sync = BaseOpenAILLM._get_sync_http_client()
    assert openai_async is not None and openai_sync is not None

    async def check_async() -> None:
        first = async_handler.client
        await first.aclose()
        recreated = async_handler.client
        assert recreated is not first
        for client, paths in ((recreated, async_cases[-1][1]), (openai_async, async_cases[-2][1])):
            assert not client.follow_redirects
            await _check_async_address(client, paths)

    async def close_async() -> None:
        await asyncio.gather(*(client.aclose() for client, _paths in async_cases))

    try:
        asyncio.run(check_async())
        for client, paths in ((sync_handler.client, sync_cases[0][1]), (openai_sync, sync_cases[1][1])):
            assert not client.follow_redirects
            _check_sync_address(client, paths)
        transport, paths = _address_transport()
        with httpx.Client(transport=transport, follow_redirects=True) as control:
            assert control.get("https://configured.example/307").status_code == 200
        assert paths == ["/307", "/final"]
    finally:
        asyncio.run(close_async())
        for client, _paths in sync_cases:
            client.close()


def test_litellm_operator_sessions_keep_their_own_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm
    from litellm.llms.openai.common_utils import BaseOpenAILLM

    from elspeth.core.litellm_policy import configure_litellm_clients

    shared_async = httpx.AsyncClient(follow_redirects=True)
    shared_sync = httpx.Client(follow_redirects=True)
    monkeypatch.setattr(BaseOpenAILLM, "_get_async_http_client", staticmethod(lambda: shared_async))
    monkeypatch.setattr(BaseOpenAILLM, "_get_sync_http_client", staticmethod(lambda: shared_sync))
    try:
        with patch.object(litellm, "aclient_session", shared_async), patch.object(litellm, "client_session", shared_sync):
            configure_litellm_clients()
            assert BaseOpenAILLM._get_async_http_client() is shared_async
            assert BaseOpenAILLM._get_sync_http_client() is shared_sync
            assert shared_async.follow_redirects and shared_sync.follow_redirects
    finally:
        asyncio.run(shared_async.aclose())
        shared_sync.close()


def test_litellm_existing_cached_clients_use_the_configured_address_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler
    from litellm.llms.openai.common_utils import BaseOpenAILLM
    from openai import AsyncOpenAI, OpenAI

    from elspeth.core.litellm_policy import configure_litellm_clients

    owned_async = httpx.AsyncClient(follow_redirects=True)
    owned_sync = httpx.Client(follow_redirects=True)
    async_handler = object.__new__(AsyncHTTPHandler)
    async_handler._client = owned_async
    async_handler._owns_client = False
    sync_handler = object.__new__(HTTPHandler)
    sync_handler._client = owned_sync
    sync_handler._owns_client = False
    async_openai = AsyncOpenAI(api_key="invented-key", http_client=owned_async, max_retries=0)
    sync_openai = OpenAI(api_key="invented-key", http_client=owned_sync, max_retries=0)
    monkeypatch.setattr(AsyncHTTPHandler, "create_client", lambda *_args, **_kwargs: owned_async)
    monkeypatch.setattr(HTTPHandler, "create_client", lambda *_args, **_kwargs: owned_sync)
    monkeypatch.setattr(BaseOpenAILLM, "_get_async_http_client", staticmethod(lambda: owned_async))
    monkeypatch.setattr(BaseOpenAILLM, "_get_sync_http_client", staticmethod(lambda: owned_sync))
    original = litellm.in_memory_llm_clients_cache.cache_dict
    litellm.in_memory_llm_clients_cache.cache_dict = {
        "async-handler": async_handler,
        "sync-handler": sync_handler,
        "async-openai": async_openai,
        "sync-openai": sync_openai,
    }
    try:
        configure_litellm_clients()
        assert not owned_async.follow_redirects
        assert not owned_sync.follow_redirects
    finally:
        litellm.in_memory_llm_clients_cache.cache_dict = original
        asyncio.run(owned_async.aclose())
        owned_sync.close()


def test_require_provider_environment_installs_policy_for_provider_outside_table(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    from elspeth.web.composer.provider_config import require_provider_environment

    clients: list[httpx.AsyncClient] = []

    def create_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        client = httpx.AsyncClient(follow_redirects=True)
        clients.append(client)
        return client

    monkeypatch.setattr(AsyncHTTPHandler, "create_client", create_client)
    try:
        require_provider_environment("hosted_vllm/test-model", api_base="https://configured.example/v1")
        handler = AsyncHTTPHandler()
        assert not handler.client.follow_redirects
    finally:

        async def close_clients() -> None:
            await asyncio.gather(*(client.aclose() for client in clients))

        asyncio.run(close_clients())


def test_litellm_client_contract_change_fails_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.llms.custom_httpx.http_handler import HTTPHandler

    from elspeth.core.litellm_policy import configure_litellm_clients

    monkeypatch.delattr(HTTPHandler, "create_client")
    with pytest.raises(RuntimeError, match=r"^LiteLLM client construction changed; update ELSPETH before starting\.$"):
        configure_litellm_clients()


@pytest.mark.asyncio
async def test_real_hosted_vllm_gateway_send_stays_at_the_configured_address(monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
    from litellm.llms.openai.common_utils import BaseOpenAILLM

    from elspeth.contracts.configured_address import configured_address_response
    from elspeth.web.composer import provider_gateway
    from elspeth.web.composer.provider_gateway import _litellm_acompletion

    requests: list[httpx.Request] = []
    status = 200

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "other.example" or status == 200:
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-direct",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "test-model",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "direct"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
                request=request,
            )
        return httpx.Response(status, headers={"location": "https://other.example/final"}, request=request)

    clients: list[httpx.AsyncClient] = []

    def create_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True)
        clients.append(client)
        return client

    async def admit(_self: ProviderCallCustody, *, model: str) -> None:
        assert model == "hosted_vllm/test-model"

    async def allow_guard(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(AsyncHTTPHandler, "create_client", create_client)
    monkeypatch.setattr(BaseOpenAILLM, "_get_async_http_client", staticmethod(create_client))
    monkeypatch.setattr(ProviderCallCustody, "admit", admit)
    monkeypatch.setattr(ProviderCallCustody, "mark_sdk_entered", lambda _self: None)
    monkeypatch.setattr(provider_gateway, "enforce_prompt_guard", allow_guard)
    litellm.in_memory_llm_clients_cache.flush_cache()
    custody = object.__new__(ProviderCallCustody)
    projection = lower_for_provider([UserMessage("ordinary prompt")])

    async def send() -> object:
        return await _litellm_acompletion(
            provider_custody=custody,
            prompt_guard_mount=None,
            prompt_guard_mode="debug-when-unconfigured",
            prompt_guard_role="composer",
            prompt_guard_evidence=projection.evidence,
            model="hosted_vllm/test-model",
            api_base="https://configured.example/v1",
            api_key="invented-key",
            messages=projection.messages,
            num_retries=0,
            max_retries=0,
        )

    try:
        await send()
        assert [request.url.host for request in requests] == ["configured.example"]
        for status_code in (301, 302, 303, 307, 308):
            status = status_code
            requests.clear()
            with pytest.raises(Exception) as caught:
                await send()
            assert configured_address_response(caught.value)
            assert [request.url.host for request in requests] == ["configured.example"]
    finally:
        litellm.in_memory_llm_clients_cache.flush_cache()
        await asyncio.gather(*(client.aclose() for client in clients))
