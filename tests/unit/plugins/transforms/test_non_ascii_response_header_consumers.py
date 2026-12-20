"""Exercise unrelated response headers through each capped row consumer."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from unittest.mock import Mock, patch

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.plugin_context import PluginContext
from elspeth.plugins.transforms.blob_fetch import BlobFetch
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.llm.providers.gateway import GatewayLLMProvider
from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterLLMProvider
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.unit.plugins.llm.test_provider_gateway import _CONTRACT_HEADER, _ENDPOINT, _completion_body
from tests.unit.plugins.llm.test_provider_openrouter import _make_http_response
from tests.unit.plugins.transforms.azure.test_document_intelligence import OP, _row, _t_for_lro
from tests.unit.plugins.transforms.test_blob_fetch import _call, _config, _PayloadStoreFake
from tests.unit.plugins.transforms.test_web_scrape import _mock_getaddrinfo, _RateLimitRegistryFake
from tests.unit.plugins.transforms.test_web_scrape_pagination import _IP, _dns, _transform


@pytest.fixture(params=[b"a\xa0b", b"a b"], ids=["non-ascii", "ascii"])
def header(request: pytest.FixtureRequest) -> tuple[bytes, bytes]:
    return b"x-test", request.param


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch) -> PluginContext:
    context = make_context(state_id="state-1", run_id="run-1")
    recorder = context.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_call_index.side_effect = iter(range(2))
    recorder.record_call.return_value = _call()
    monkeypatch.setattr(context, "payload_store", _PayloadStoreFake())
    monkeypatch.setattr(context, "rate_limit_registry", _RateLimitRegistryFake())
    return context


@contextmanager
def _no_escape() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        raise AssertionError(f"escaped: {type(exc).__name__}") from None


def _assert_success(ctx: PluginContext, *types: CallType) -> None:
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    calls = recorder.record_call.call_args_list
    assert [(call.kwargs["call_type"], call.kwargs["status"]) for call in calls] == [(kind, CallStatus.SUCCESS) for kind in types]


def test_blob_fetch(ctx: PluginContext, header: tuple[bytes, bytes]) -> None:
    with (
        respx.mock,
        patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")),
        closing(BlobFetch(_config(allowed_content_types=["text/csv"]))) as transform,
    ):
        respx.get("https://93.184.216.34:443/file").mock(
            return_value=httpx.Response(200, content=b"id\n1\n", headers=[header, (b"content-type", b"text/csv")])
        )
        transform.on_start(ctx)
        row = make_pipeline_row({"url": "https://example.test/file"})
        with _no_escape():
            result = transform.process(row, ctx)
        assert result.status == "success"
        _assert_success(ctx, CallType.HTTP)


def test_analyze_lro(ctx: PluginContext, header: tuple[bytes, bytes]) -> None:
    with respx.mock, closing(_t_for_lro()) as transform:
        transform._recorder = ctx.landscape
        transform._run_id = ctx.run_id
        transform._telemetry_emit = lambda _: None
        transform._poll_interval_seconds = transform._poll_max_interval_seconds = 0.0
        respx.post(url__regex=r".*/documentModels/prebuilt-layout:analyze.*").mock(
            return_value=httpx.Response(202, headers=[header, (b"operation-location", OP.encode("ascii"))])
        )
        respx.get(OP).mock(
            return_value=httpx.Response(200, headers=[header], json={"status": "succeeded", "analyzeResult": {"content": "done"}})
        )
        with _no_escape():
            result = transform._process_row(_row(), ctx)
        assert result.status == "success"
        _assert_success(ctx, CallType.HTTP, CallType.HTTP)


def _query(ctx: PluginContext, provider: GatewayLLMProvider | OpenRouterLLMProvider, model: str) -> None:
    parent = LLMAuditParent.for_row(
        member_token=ctx.require_member_token(),
        work_item=ctx.require_work_item(),
        state_id="state-1",
        token_id=ctx.require_work_item().token_id,
    )
    with closing(provider), _no_escape():
        result = provider.execute_query(
            messages=[ChatMessage(role="user", content="hi")], model=model, temperature=0.0, max_tokens=100, audit_parent=parent
        )
    assert result.content == "Hello"
    _assert_success(ctx, CallType.HTTP, CallType.LLM)


def test_gateway(ctx: PluginContext, header: tuple[bytes, bytes]) -> None:
    assert ctx.landscape is not None
    with respx.mock:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=httpx.Response(
                200,
                headers=[header, (_CONTRACT_HEADER.encode("ascii"), b"1")],
                json=_completion_body(usage={"prompt_tokens": 10, "completion_tokens": 5}),
            )
        )
        _query(
            ctx,
            GatewayLLMProvider(
                endpoint=_ENDPOINT,
                api_key="test-key",
                contract_major=1,
                recorder=ctx.landscape,
                run_id=ctx.run_id,
                telemetry_emit=lambda _: None,
            ),
            "standard",
        )


def test_openrouter(ctx: PluginContext, header: tuple[bytes, bytes]) -> None:
    assert ctx.landscape is not None
    base_url = "https://openrouter.ai/api/v1"
    with respx.mock:
        respx.post(f"{base_url}/chat/completions").mock(
            return_value=httpx.Response(
                200, headers=[header, (b"content-type", b"application/json")], content=_make_http_response().content
            )
        )
        _query(
            ctx,
            OpenRouterLLMProvider(
                base_url=base_url, api_key="test-key", recorder=ctx.landscape, run_id=ctx.run_id, telemetry_emit=lambda _: None
            ),
            "gpt-4o",
        )


def test_web_scrape(ctx: PluginContext, header: tuple[bytes, bytes]) -> None:
    with respx.mock, patch("socket.getaddrinfo", _dns), closing(_transform("link_header")) as transform:
        respx.get(f"https://{_IP}:443/page-1").mock(
            return_value=httpx.Response(200, headers=[header, (b"content-type", b"text/html")], text="<p>first</p>")
        )
        transform.on_start(ctx)
        with _no_escape():
            result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), ctx)
        assert result.status == "success"
        _assert_success(ctx, CallType.HTTP)
