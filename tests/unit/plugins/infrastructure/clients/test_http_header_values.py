"""Outbound value grammar, client construction and dispatch."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from elspeth.contracts.http_header_values import (
    InvalidHTTPHeaderValue,
    is_admissible_http_header_value,
    require_bearer_token,
    require_http_header_pairs,
    require_http_header_value,
)
from elspeth.contracts.secrets import DeferredSecretValueValidation
from elspeth.core.secrets import SECRET_REF_VALIDATION_PLACEHOLDER, deferred_secret_value_validation
from elspeth.plugins.infrastructure.clients.deadline import (
    DeadlineBoundTransport,
    DeadlineHTTPTransport,
    HTTPDeadline,
    deadline_bound_async_client,
    deadline_bound_client,
)
from elspeth.plugins.infrastructure.clients.retrieval.azure_search import AzureSearchProviderConfig
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.transforms.blob_fetch import BlobFetchHTTPConfig
from elspeth.plugins.transforms.web_scrape import WebScrapeHTTPConfig
from elspeth.plugins.transforms.web_scrape_auth import WebScrapeAuthConfig
from elspeth.web._acceptance_common.errors import AcceptanceCheckError, AcceptanceInputError
from elspeth.web._acceptance_common.http_client import AcceptanceCredentials, AcceptanceHttpClient
from elspeth.web.auth.sso import SsoTokenExchangeFailed, parse_token_response

_URL = "https://header.example.test/"


@contextmanager
def _refused(marker: str) -> Iterator[None]:
    with pytest.raises(InvalidHTTPHeaderValue) as caught:
        yield
    error = caught.value
    assert error.args == ("Outbound HTTP header value rejected.",)
    assert error.__cause__ is error.__context__ is None
    assert marker not in repr((str(error), error, error.args, vars(error)))


def test_header_value_alphabet() -> None:
    for byte in range(256):
        for value in (bytes([byte]), chr(byte)):
            assert is_admissible_http_header_value(value) is (33 <= byte <= 126)
        marker = uuid4().hex
        octet = bytes([byte])
        for edge in (marker + chr(byte), chr(byte) + marker, marker.encode() + octet, octet + marker.encode()):
            assert is_admissible_http_header_value(edge) is (33 <= byte <= 126)
        for middle in (marker + chr(byte) + "!", marker.encode() + octet + b"!"):
            assert is_admissible_http_header_value(middle) is (32 <= byte <= 126)
    for accepted in ("", b"", "a   ~", b"!  b"):
        assert is_admissible_http_header_value(accepted)
        require_bearer_token(accepted)
    for invalid in (" x", "x ", b" x", b"x ", "\u0100", "\u2603", "\ud800", "\U0001f680", None, 1, bytearray(b"a")):
        assert not is_admissible_http_header_value(invalid)


def test_unsupported_values_are_not_rendered() -> None:
    class Other(str):
        def __str__(self) -> str:
            raise AssertionError

        def __repr__(self) -> str:
            raise AssertionError

    marker = uuid4().hex
    with _refused(marker):
        require_http_header_value(Other(marker))
    with pytest.raises(InvalidHTTPHeaderValue) as caught:
        require_http_header_pairs([(b"x-\xff", b"\x00")])
    assert caught.value.header_name is None
    try:
        raise RuntimeError(marker)
    except RuntimeError:
        with _refused(marker):
            require_http_header_value(marker + "\t")


def _unexpected(request: httpx.Request) -> httpx.Response:
    pytest.fail("Unexpected transport dispatch")


def _check_build(client: httpx.Client | httpx.AsyncClient, marker: str) -> None:
    client.headers = [(b"X-Test", b"first"), (b"X-Test", b"second")]
    assert client.headers.get_list("X-Test") == ["first", "second"]
    assert "User-Agent" in client.headers
    admitted = client.headers.raw
    with _refused(marker):
        client.headers = {"X-Test": marker + "é"}
    assert client.headers.raw == admitted
    with _refused(marker):
        client.build_request("GET", _URL, headers=[("X-Test", marker + "\t"), ("X-Test", "ok")])
    assert client.build_request("GET", _URL, headers={"X-Test": "a  b"}).headers["X-Test"] == "a  b"


def _raw_request(marker: str) -> httpx.Request:
    return httpx.Request("GET", _URL, headers=[(b"X-Test", marker.encode() + b"\xff"), (b"X-Test", b"ok")])


def test_sync_header_admission() -> None:
    marker = uuid4().hex
    with _refused(marker):
        deadline_bound_client(timeout=1, headers={"X-Test": marker + "é"})
    with deadline_bound_client(timeout=1, transport=httpx.MockTransport(_unexpected)) as client:
        _check_build(client, marker)
        with _refused(marker):
            client.get(_URL, headers={"X-Test": marker + "\r"})
        with _refused(marker):
            client.send(_raw_request(marker))
    with DeadlineBoundTransport(trust_env=False) as transport, _refused(marker):
        transport.handle_request(_raw_request(marker))


@pytest.mark.asyncio
async def test_async_header_admission() -> None:
    marker = uuid4().hex
    with _refused(marker):
        deadline_bound_async_client(timeout=1, headers={"X-Test": marker + "é"})
    async with deadline_bound_async_client(timeout=1, transport=httpx.MockTransport(_unexpected)) as client:
        _check_build(client, marker)
        with _refused(marker):
            await client.get(_URL, headers={"X-Test": marker + "\n"})
        with _refused(marker):
            await client.send(_raw_request(marker))


@pytest.mark.asyncio
async def test_dispatch_checks_final_headers_and_preserves_accepted_bytes() -> None:
    marker = uuid4().hex
    sent: list[bytes] = []

    def receive(request: httpx.Request) -> httpx.Response:
        sent.extend(value for key, value in request.headers.raw if key.lower() == b"x-test")
        return httpx.Response(204)

    def change(request: httpx.Request) -> None:
        if request.url.path == "/late":
            request.headers["X-Test"] = marker + "\x01"

    async def async_change(request: httpx.Request) -> None:
        change(request)

    headers = {"X-Test": "a  b"}
    with deadline_bound_client(timeout=1, transport=httpx.MockTransport(receive), event_hooks={"request": [change]}) as client:
        client.get(_URL, headers=headers)
        with _refused(marker):
            client.get(_URL + "late", headers=headers)
    async with deadline_bound_async_client(
        timeout=1, transport=httpx.MockTransport(receive), event_hooks={"request": [async_change]}
    ) as async_client:
        await async_client.get(_URL, headers=headers)
        with _refused(marker):
            await async_client.get(_URL + "late", headers=headers)
    assert sent == [b"a  b", b"a  b"]


def test_deadline_and_proxy_header_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpcore

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected pool dispatch")

    monkeypatch.setattr(httpcore.ConnectionPool, "handle_request", unexpected)
    marker = uuid4().hex
    with DeadlineHTTPTransport(HTTPDeadline(10, clock=lambda: 1)) as transport, _refused(marker):
        transport.handle_request(_raw_request(marker))
    proxy = httpx.Proxy("http://proxy.example.test", headers={"X-Test": marker + "\t"})
    with _refused(marker):
        DeadlineBoundTransport(proxy=proxy)


def test_guarded_pool_collection() -> None:
    class Transport(httpx.BaseTransport):
        closed = False

        def close(self) -> None:
            self.closed = True

    transport = Transport()
    client = deadline_bound_client(timeout=1, scoped=False, transport=transport)
    client.__del__()
    assert client.is_closed and transport.closed


def test_deferred_basic_credential() -> None:
    credential = SecretStr(SECRET_REF_VALIDATION_PLACEHOLDER)
    with deferred_secret_value_validation(DeferredSecretValueValidation()):
        WebScrapeAuthConfig(scheme="basic", origin=_URL.rstrip("/"), credential=credential)
    with pytest.raises(ValueError, match="user-id:password"):
        WebScrapeAuthConfig(scheme="basic", origin=_URL.rstrip("/"), credential=credential)


def test_pipeline_admission() -> None:
    marker = uuid4().hex
    with _refused(marker):
        AzureSearchProviderConfig(endpoint="https://test.search.windows.net", index="i", api_key=marker + " ")
    with _refused(marker):
        WebScrapeAuthConfig(scheme="api_key", origin=_URL.rstrip("/"), credential=SecretStr(marker + " "))
    with _refused(marker):
        WebScrapeHTTPConfig(abuse_contact="ops@example.org", scraping_reason=marker + "\x7f")
    with _refused(marker):
        BlobFetchHTTPConfig(abuse_contact="ops@example.org", fetch_reason=marker + "é")


def test_resolved_sdk_header_inputs() -> None:
    from elspeth.plugins.transforms.aws.textract_config_shared import validate_textract_credential_fields
    from elspeth.plugins.transforms.llm.providers.bedrock import BedrockCredentials
    from elspeth.plugins.transforms.llm.tracing import LangfuseTracingConfig

    marker = uuid4().hex
    with _refused(marker):
        BedrockCredentials(api_key=marker + "é")
    with _refused(marker):
        BedrockCredentials(aws_access_key_id=marker + "\t", aws_secret_access_key="signing")
    with _refused(marker):
        validate_textract_credential_fields(
            auth_mode="secret_refs", aws_access_key_id="id", aws_secret_access_key="signing", aws_session_token=marker + "\x01"
        )
    with pytest.raises(PluginConfigError, match=r"tracing\.public_key") as caught:
        LangfuseTracingConfig(public_key=marker + " ", secret_key="signing", host="https://example.test")  # secret-scan: allow-this-line
    assert caught.value.field == "tracing.public_key"
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert marker not in repr((caught.value, vars(caught.value)))


def test_header_field_comes_from_validator() -> None:
    from elspeth.plugins.transforms.web_scrape import WebScrapeConfig

    marker = uuid4().hex
    config = {
        "schema": {"mode": "observed"},
        "url_field": "url",
        "content_field": "page_content",
        "fingerprint_field": "page_fingerprint",
        "http": {"abuse_contact": "ops@example.org", "scraping_reason": "Routine fetch"},
        "auth": {
            "scheme": "api_key",
            "header_name": "X-Amz-Security-Token",
            "origin": "https://example.test",
            "credential": marker + "é",  # secret-scan: allow-this-line
        },
    }
    with pytest.raises(PluginConfigError) as caught:
        WebScrapeConfig.from_dict(config)
    assert caught.value.field == "auth.credential"
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert marker not in repr((caught.value, vars(caught.value)))


def test_resolved_pipeline_keys() -> None:
    from elspeth.plugins.sources.llm.config import AzureOpenAILLMSourceConfig, GatewayLLMSourceConfig, OpenRouterLLMSourceConfig
    from elspeth.plugins.transforms.azure.analyze_lro import AzureAnalyzeConfig
    from elspeth.plugins.transforms.azure.base import BaseAzureSafetyConfig
    from elspeth.plugins.transforms.llm.providers.azure import AzureOpenAIConfig
    from elspeth.plugins.transforms.llm.providers.gateway import GatewayConfig
    from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterConfig

    for model in (
        AzureAnalyzeConfig,
        BaseAzureSafetyConfig,
        AzureOpenAIConfig,
        AzureOpenAILLMSourceConfig,
        GatewayConfig,
        GatewayLLMSourceConfig,
        OpenRouterConfig,
        OpenRouterLLMSourceConfig,
    ):
        marker = uuid4().hex
        config = {"schema": {"mode": "observed"}, "api_key": marker + "\u00a0"}
        with _refused(marker):
            model.model_validate(config)
        with pytest.raises(PluginConfigError, match="api_key") as caught:
            model.from_dict(config)
        assert caught.value.field == "api_key" and marker not in repr(caught.value)
        assert caught.value.__cause__ is caught.value.__context__ is None


def test_web_bearer_admission() -> None:
    marker = uuid4().hex
    with pytest.raises(AcceptanceInputError) as invalid:
        AcceptanceCredentials.from_env({"ELSPETH_ACCEPTANCE_BEARER_TOKEN": marker + "\t"})
    assert marker not in repr(invalid.value)
    with pytest.raises(AcceptanceInputError):
        AcceptanceHttpClient(origin=_URL.rstrip("/"), credentials=AcceptanceCredentials(mode="bearer", bearer_token=marker + "é"))
    with AcceptanceHttpClient(
        origin=_URL.rstrip("/"),
        credentials=AcceptanceCredentials(mode="bearer", bearer_token="internal space"),
        transport=httpx.MockTransport(_unexpected),
    ) as acceptance:
        with pytest.raises(AcceptanceCheckError, match="authentication_response") as refused:
            acceptance._accept_auth_token({"access_token": marker + "é", "token_type": "bearer"})
        assert marker not in repr(refused.value)
    with (
        AcceptanceHttpClient(
            origin=_URL.rstrip("/"),
            credentials=AcceptanceCredentials(mode="bearer", bearer_token="valid"),
            transport=httpx.MockTransport(_unexpected),
        ) as client,
        _refused(marker),
    ):
        client._client.get("/", headers={"X-Test": marker + "é"})
    tokens = parse_token_response({"token_type": "Bearer", "id_token": "id", "access_token": "internal space"})
    assert tokens.access_token == "internal space"
    with pytest.raises(SsoTokenExchangeFailed) as caught:
        parse_token_response({"token_type": "Bearer", "id_token": "id", "access_token": marker + "\t"})
    assert marker not in repr(caught.value)
