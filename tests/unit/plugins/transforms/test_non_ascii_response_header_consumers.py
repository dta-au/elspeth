"""Exercise parsed and unrelated response headers through HTTP consumers."""

from contextlib import closing
from unittest.mock import Mock, patch

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, CallType, TransformResult
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.generation import MalformedGenerationError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.plugins.infrastructure.batching.ports import CollectorOutputPort
from elspeth.plugins.infrastructure.clients.fingerprinting import NOT_RETAINED_NON_ASCII_HEADER_VALUE
from elspeth.plugins.infrastructure.clients.power_automate import PowerAutomateClientError, require_flow_media
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety
from elspeth.plugins.transforms.azure.prompt_shield import AzurePromptShield
from elspeth.plugins.transforms.blob_fetch import BlobFetch
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.llm.providers.gateway import GatewayLLMProvider
from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterLLMProvider
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.unit.plugins.llm.test_provider_gateway import (
    _CONTRACT_HEADER,
    _ENDPOINT,
    _LEADER_TOKEN,
    _READYZ_ROOT,
    _completion_body,
    _readyz_body,
)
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
    recorder.allocate_call_index.side_effect = iter(range(3))
    recorder.record_call.return_value = _call()
    monkeypatch.setattr(context, "payload_store", _PayloadStoreFake())
    monkeypatch.setattr(context, "rate_limit_registry", _RateLimitRegistryFake())
    return context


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
    with closing(provider):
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


@pytest.mark.parametrize("media", [b"application/json", b"application/json\xa0"])
def test_openrouter(ctx: PluginContext, header: tuple[bytes, bytes], media: bytes) -> None:
    assert ctx.landscape is not None
    base_url = "https://openrouter.ai/api/v1"
    with respx.mock:
        respx.post(f"{base_url}/chat/completions").mock(
            return_value=httpx.Response(200, headers=[header, (b"content-type", media)], content=_make_http_response().content)
        )
        provider = OpenRouterLLMProvider(
            base_url=base_url, api_key="test-key", recorder=ctx.landscape, run_id=ctx.run_id, telemetry_emit=lambda _: None
        )
        recorder = ctx.landscape
        assert isinstance(recorder, Mock)
        if media.isascii():
            _query(ctx, provider, "gpt-4o")
        else:
            with pytest.raises(MalformedGenerationError) as exc:
                _query(ctx, provider, "gpt-4o")
            assert exc.value.retryable
            _assert_header_error(ctx, "content-type", "media_type.invalid")
            semantic = recorder.record_call.call_args_list[1].kwargs
            assert semantic["call_type"] is CallType.LLM and semantic["status"] is CallStatus.ERROR
            assert semantic["error"].retryable
        payload = recorder.record_call.call_args_list[0].kwargs["response_data"]
        assert ("_binary" in payload.body) == (not media.isascii())
        assert payload.headers["content-type"] == ("application/json" if media.isascii() else NOT_RETAINED_NON_ASCII_HEADER_VALUE)


def test_web_scrape(ctx: PluginContext, header: tuple[bytes, bytes]) -> None:
    with respx.mock, patch("socket.getaddrinfo", _dns), closing(_transform("link_header")) as transform:
        respx.get(f"https://{_IP}:443/page-1").mock(
            return_value=httpx.Response(200, headers=[header, (b"content-type", b"text/html")], text="<p>first</p>")
        )
        transform.on_start(ctx)
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), ctx)
        assert result.status == "success"
        _assert_success(ctx, CallType.HTTP)


def _assert_header_error(ctx: PluginContext, name: str, reason: str, index: int = 0) -> None:
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    calls = recorder.record_call.call_args_list
    call = calls[index].kwargs
    assert call["call_type"] is CallType.HTTP and call["status"] is CallStatus.ERROR
    assert call["error"].reason.value == reason
    assert call["response_data"].headers[name.lower()] == NOT_RETAINED_NON_ASCII_HEADER_VALUE
    assert call["response_data"].transport is None


@pytest.mark.parametrize("ascii_value", [True, False])
@pytest.mark.parametrize("consumer", ["web", "charset", "css", "blob"])
def test_content_type(ctx: PluginContext, consumer: str, ascii_value: bool) -> None:
    media = {"web": b"text/html", "charset": b"text/html; charset=utf-8", "css": b"text/html; charset=utf-8", "blob": b"text/csv; name=x"}[
        consumer
    ]
    if not ascii_value:
        media = b"text/h\xc3\xa9" if consumer == "web" else media + b"\xa0"
    blob = consumer == "blob"
    with (
        respx.mock,
        patch("socket.getaddrinfo", _mock_getaddrinfo(_IP)),
        closing(
            BlobFetch(_config(allowed_content_types=["text/csv"]))
            if blob
            else _transform("next_link_css" if consumer == "css" else "link_header")
        ) as transform,
    ):
        respx.get().mock(return_value=httpx.Response(200, headers=[(b"content-type", media)], content=b"hello"))
        transform.on_start(ctx)
        result = transform.process(make_pipeline_row({"url": "https://example.test/file" if blob else "https://example.com/page-1"}), ctx)
    if ascii_value:
        assert result.status == "success"
        _assert_success(ctx, CallType.HTTP)
    else:
        assert result.status == "error" and result.reason is not None
        assert result.reason["reason"] == ("unsupported_content_type" if blob else "non_text_content_type")
        assert "content_type" not in result.reason
        _assert_header_error(ctx, "content-type", "media_type.invalid")


@pytest.mark.parametrize("ascii_value", [True, False])
def test_flow_media(ascii_value: bool) -> None:
    media = "application/json; name=x"
    if ascii_value:
        assert require_flow_media(200, media) == media
    else:
        with pytest.raises(PowerAutomateClientError, match="media_type"):
            require_flow_media(200, media + "\xa0")


@pytest.mark.parametrize("ascii_value", [True, False])
@pytest.mark.parametrize("stage", ["location", "submit", "poll", "capacity"])
def test_analyze_headers(ctx: PluginContext, stage: str, ascii_value: bool) -> None:
    suffix = b"" if ascii_value else b"\xa0"
    location = OP.encode() + (suffix if stage == "location" else b"")
    retry = (b"retry-after", b"3" + suffix)
    submit_headers = [(b"operation-location", location)]
    if stage == "submit":
        submit_headers.append(retry)
    submits = [httpx.Response(202, headers=submit_headers)]
    polls = [httpx.Response(200, json={"status": "succeeded", "analyzeResult": {"content": "done"}})]
    if stage == "capacity":
        submits.insert(0, httpx.Response(429, headers=[retry]))
    if stage == "poll":
        polls.insert(0, httpx.Response(200, headers=[retry], json={"status": "running"}))
    with (
        respx.mock(assert_all_called=False) as router,
        closing(_t_for_lro()) as transform,
        patch.object(transform._shutdown, "wait", return_value=False) as wait,
    ):
        transform._recorder = ctx.landscape
        transform._run_id = ctx.run_id
        transform._telemetry_emit = lambda _: None
        transform._poll_interval_seconds = transform._poll_max_interval_seconds = 0.0
        router.post().mock(side_effect=submits)
        router.get().mock(side_effect=polls)
        result = transform._process_row(_row(), ctx)
        if ascii_value or stage != "location":
            assert result.status == "success"
            assert len(router.calls) == (3 if stage in ("capacity", "poll") else 2)
            if stage == "location":
                wait.assert_not_called()
                return
            recorder = ctx.landscape
            assert isinstance(recorder, Mock)
            call = recorder.record_call.call_args_list[int(stage == "poll")].kwargs
            assert call["status"] is (CallStatus.ERROR if stage == "capacity" else CallStatus.SUCCESS)
            assert call["response_data"].headers["retry-after"] == ("3" if ascii_value else NOT_RETAINED_NON_ASCII_HEADER_VALUE)
            if ascii_value:
                wait.assert_called_once_with(timeout=3.0)
            elif stage == "capacity":
                wait.assert_called_once_with(timeout=transform._CAPACITY_RETRY_INITIAL_DELAY_SECONDS)
            else:
                wait.assert_not_called()
            return
        wait.assert_not_called()
        assert result.status == "error" and result.reason is not None
        assert len(router.calls) == 1
        assert result.reason["reason"] == "operation_location_untrusted"
        _assert_header_error(ctx, "operation-location", "lro.operation_location_untrusted")


@pytest.mark.parametrize("shield", [False, True], ids=["content-safety", "prompt-shield"])
@pytest.mark.parametrize("coding", [b"identity", b"identity\xa0"])
def test_safety_headers(ctx: PluginContext, shield: bool, coding: bytes, header: tuple[bytes, bytes]) -> None:
    config = {
        "endpoint": "https://test.cognitiveservices.azure.com",
        "api_key": "test-key",
        "fields": ["content"],
        "schema": {"mode": "observed"},
    }
    if shield:
        transform = AzurePromptShield(config)
        body = {"userPromptAnalysis": {"attackDetected": False}, "documentsAnalysis": [{"attackDetected": False}]}
    else:
        transform = AzureContentSafety({**config, "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}})
        body = {"categoriesAnalysis": [{"category": name, "severity": 0} for name in ("Hate", "Violence", "Sexual", "SelfHarm")]}
    port = CollectorOutputPort()
    with respx.mock, closing(transform):
        respx.post().mock(return_value=httpx.Response(200, json=body, headers=[header, (b"content-encoding", coding)]))
        transform.on_start(ctx)
        transform.connect_output(port, max_pending=1)
        transform.accept(make_pipeline_row({"content": "Hello"}), ctx)
        transform.flush_batch_processing(timeout=10.0)
    assert port.failures == []
    [(_, result, _)] = port.results
    assert isinstance(result, TransformResult)
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.record_call.assert_called_once()
    call = recorder.record_call.call_args.kwargs
    assert call["response_data"].headers["x-test"] == ("a b" if header[1].isascii() else NOT_RETAINED_NON_ASCII_HEADER_VALUE)
    if coding.isascii():
        assert result.status == "success"
        assert call["status"] is CallStatus.SUCCESS
    else:
        assert result.status == "error" and result.reason is not None
        assert result.reason == {"reason": "malformed_response", "error_type": "coding.invalid", "error": "coding.invalid"}
        assert not result.retryable
        assert call["status"] is CallStatus.ERROR
        assert call["error"].type == "MalformedResponseError"
        assert call["error"].reason.value == "coding.invalid"
        assert call["response_data"].body["_reason"] == "coding.invalid"


@pytest.mark.parametrize("value", [b"1", b"1\xa0"])
def test_gateway_contract(ctx: PluginContext, value: bytes) -> None:
    assert ctx.landscape is not None
    with respx.mock:
        respx.post(f"{_ENDPOINT}/chat/completions").mock(
            return_value=httpx.Response(
                200,
                headers=[(_CONTRACT_HEADER.encode(), value)],
                json=_completion_body(usage={"prompt_tokens": 10, "completion_tokens": 5}),
            )
        )
        provider = GatewayLLMProvider(
            endpoint=_ENDPOINT,
            api_key="test-key",
            contract_major=1,
            recorder=ctx.landscape,
            run_id=ctx.run_id,
            telemetry_emit=lambda _: None,
        )
        if value.isascii():
            _query(ctx, provider, "standard")
        else:
            with pytest.raises(MalformedGenerationError) as exc:
                _query(ctx, provider, "standard")
            assert exc.value.retryable
            _assert_header_error(ctx, _CONTRACT_HEADER, "completion.contract_header")


@pytest.mark.parametrize("value", [b"1", b"1\xa0"])
def test_gateway_readiness_contract(ctx: PluginContext, value: bytes) -> None:
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_operation_call_index.return_value = 0
    recorder.record_operation_call.return_value = _call()
    with (
        respx.mock,
        closing(
            GatewayLLMProvider(
                endpoint=_ENDPOINT,
                api_key="test-key",
                contract_major=1,
                recorder=recorder,
                run_id=ctx.run_id,
                telemetry_emit=lambda _: None,
            )
        ) as provider,
    ):
        respx.get(f"{_READYZ_ROOT}/readyz").mock(
            return_value=httpx.Response(200, headers=[(_CONTRACT_HEADER.encode(), value)], json=_readyz_body())
        )
        if value.isascii():
            provider._check_readyz(operation_id="op-1", model="standard", coordination_token=_LEADER_TOKEN)
            assert recorder.record_operation_call.call_args.kwargs["status"] is CallStatus.SUCCESS
        else:
            with pytest.raises(MalformedGenerationError) as exc:
                provider._check_readyz(operation_id="op-1", model="standard", coordination_token=_LEADER_TOKEN)
            assert exc.value.retryable
            call = recorder.record_operation_call.call_args.kwargs
            assert call["status"] is CallStatus.ERROR
            assert call["error"].reason.value == "readiness.invalid_document"
