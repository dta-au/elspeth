"""Process policy for LiteLLM's import-time pricing catalogue."""

import os
from collections.abc import Callable
from threading import Lock

import httpx

from elspeth.contracts.http_header_values import is_httpx_header_value
from elspeth.core.provider_environment import EnvironmentRefusal, reject_provider_environment_header

_LITELLM_CLIENT_INSTALL_LOCK = Lock()


def configure_litellm_pricing() -> None:
    """Use bundled pricing unless the operator explicitly allows remote fetch."""
    if "LITELLM_USER_AGENT" in os.environ and not is_httpx_header_value(os.environ["LITELLM_USER_AGENT"]):
        reject_provider_environment_header("LITELLM_USER_AGENT", EnvironmentRefusal.VALUE, header_name="User-Agent")
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")


def configure_litellm_clients() -> None:
    """Keep LiteLLM-created and cached HTTPX clients on the configured address."""

    def configure(client: httpx.Client | httpx.AsyncClient | None) -> None:
        if client is not None and client is not litellm.client_session and client is not litellm.aclient_session:
            client.follow_redirects = False

    def configured[**P, T: httpx.Client | httpx.AsyncClient | None](factory: Callable[P, T]) -> Callable[P, T]:
        if vars(factory).get("_elspeth_configured_address") is True:
            return factory

        def create(*args: P.args, **kwargs: P.kwargs) -> T:
            client = factory(*args, **kwargs)
            configure(client)
            return client

        create.__dict__["_elspeth_configured_address"] = True
        return create

    with _LITELLM_CLIENT_INSTALL_LOCK:
        try:
            import litellm
            from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler
            from litellm.llms.openai.common_utils import BaseOpenAILLM
            from openai import AsyncAzureOpenAI, AsyncOpenAI, AzureOpenAI, OpenAI

            installing = vars(AsyncHTTPHandler.create_client).get("_elspeth_configured_address") is not True
            type.__setattr__(AsyncHTTPHandler, "create_client", configured(AsyncHTTPHandler.create_client))
            type.__setattr__(HTTPHandler, "create_client", configured(HTTPHandler.create_client))
            type.__setattr__(BaseOpenAILLM, "_get_async_http_client", staticmethod(configured(BaseOpenAILLM._get_async_http_client)))
            type.__setattr__(BaseOpenAILLM, "_get_sync_http_client", staticmethod(configured(BaseOpenAILLM._get_sync_http_client)))
            if installing:
                for cached in tuple(litellm.in_memory_llm_clients_cache.cache_dict.values()):
                    if isinstance(cached, (AsyncHTTPHandler, HTTPHandler)):
                        configure(cached.client)
                    elif isinstance(cached, (AsyncAzureOpenAI, AsyncOpenAI, AzureOpenAI, OpenAI)):
                        configure(cached._client)
        except (ImportError, AttributeError):
            raise RuntimeError("LiteLLM client construction changed; update ELSPETH before starting.") from None
