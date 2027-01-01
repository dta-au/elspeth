"""Read the operation's effect back from Landscape."""

import json
from contextlib import closing
from unittest.mock import patch

import pytest
import respx
from botocore.stub import Stubber

from elspeth.contracts.audit import NodeAttempt
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient
from elspeth.plugins.infrastructure.clients.retrieval.azure_search import AzureSearchProvider, AzureSearchProviderConfig
from tests.fixtures.landscape import leader_coordination_token
from tests.unit.core.landscape.test_call_recording import _claim_state, _setup
from tests.unit.plugins.clients.test_audited_llm_client import FakeOpenAIClient, provider_response
from tests.unit.plugins.transforms.aws import test_guardrails_client as guard
from tests.unit.plugins.transforms.aws import test_textract_client as doc
from tests.unit.plugins.transforms.aws import test_textract_inline_client as inline


@pytest.fixture
def row():
    db, factory, state = _setup()
    with closing(db):
        member = leader_coordination_token(factory, "run-1").membership
        yield factory, state, member, _claim_state(factory, state, member_token=member)


def test_repeat_names_both_questions_when_the_second_is_interrupted(row):
    factory, state, member, item = row
    sdk = FakeOpenAIClient()
    client = AuditedLLMClient(factory.execution, state, "run-1", lambda _: None, sdk, member_token=member, work_item=item, provider="azure")
    with patch.object(sdk.chat.completions, "create", side_effect=[provider_response(), KeyboardInterrupt()]):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="First?")])
        with pytest.raises(KeyboardInterrupt):
            client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Second?")])
    calls = factory.query.get_calls(state)
    assert [c.status.value for c in calls] == ["success", "sent"]
    repeat = factory.execution.begin_node_state("tok-1", "transform-1", 0, {}, member_token=member, attempt=NodeAttempt.begins_claim(1))
    assert json.loads(repeat.context_before_json)["repeat_call_ids"] == [c.call_id for c in calls]


@pytest.mark.parametrize("operation,expected", [("start", "paid"), ("get", "reads"), ("inline", "paid"), ("guard", "paid")])
def test_aws_effect(row, operation, expected):
    factory, state, member, item = row
    if operation == "inline":
        client = inline._client(inline.FakeSyncSDK())[0]
    elif operation == "guard":
        sdk = guard._sdk_client()
        client = guard._client(sdk, guard.FakeExecution(), [])
    else:
        client = doc._client(doc.FakeSDK(get_responses=[{"JobStatus": "IN_PROGRESS", "ResponseMetadata": doc._metadata()}]))[0]
    client._execution = factory.execution
    client._member_token = member
    client._work_item = item
    assert client._state_id == state
    if operation == "inline":
        inline._analyze(client)
    elif operation == "start":
        doc._start(client)
    elif operation == "get":
        client.get_document_analysis(poll=doc.make_poll(), job_id="job-1", next_token=None)
    else:
        with Stubber(sdk) as stubber:
            stubber.add_response("apply_guardrail", guard.response())
            client.apply_guardrail(text="text", source="INPUT", required_filters=guard.PROMPT_FILTERS)
    [call] = factory.query.get_calls(state)
    assert call.effect_class.value == expected


@pytest.mark.parametrize("mode,expected", [("semantic", "paid"), ("keyword", "reads"), ("hybrid", "reads"), ("vector", "reads")])
def test_search_effect(row, mode, expected, monkeypatch):
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-search-key")
    factory, state, member, item = row
    config = AzureSearchProviderConfig(
        endpoint="https://test.search.windows.net", index="test-index", api_key="test-key", search_mode=mode, semantic_config="test"
    )
    with (
        closing(AzureSearchProvider(config=config, execution=factory.execution, run_id="run-1", telemetry_emit=lambda _: None)) as provider,
        patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]),
        respx.mock() as router,
    ):
        router.post("https://93.184.216.34:443/indexes/test-index/docs/search?api-version=2024-07-01").respond(200, json={"value": []})
        provider.search("test", 5, 0.0, state_id=state, token_id="tok-1", member_token=member, work_item=item)
    [call] = factory.query.get_calls(state)
    assert call.effect_class.value == expected


@pytest.mark.parametrize("service,expected", [("analysis", "paid"), ("safety", "paid"), ("web", "reads")])
def test_http_transform_effect(row, service, expected, monkeypatch):
    import httpx

    from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety
    from tests.fixtures.factories import accept_http_response, make_context
    from tests.unit.plugins.clients.test_client_dispatch import _REQUEST
    from tests.unit.plugins.transforms import test_web_scrape as web
    from tests.unit.plugins.transforms.azure.test_content_understanding import _transform

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-search-key")
    factory, state, member, item = row
    ctx = make_context(run_id="run-1", state_id=state, member_token=member, work_item=item)
    if service == "analysis":
        transform = _transform(fields_field="cu_fields")
    elif service == "safety":
        transform = AzureContentSafety(
            {
                "endpoint": "https://test.cognitiveservices.azure.com",
                "api_key": "test-key",
                "fields": ["content"],
                "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                "schema": {"mode": "observed"},
            }
        )
    else:
        transform = web.WebScrapeTransform(web._base_config(method="POST", request_json_field="body"))
        transform._limiter = web._RateLimitRegistryFake()
    transform._recorder = factory.execution
    transform._run_id = "run-1"
    transform._telemetry_emit = lambda _: None

    def send(client, request):
        return httpx.Response(200, request=request, stream=httpx.ByteStream(b"{}"))

    monkeypatch.setattr(httpx.Client, "_send_single_request", send)
    if service == "web":
        transform._fetch_url(_REQUEST, ctx, request_json={}, parse=lambda _: None)
    else:
        with closing(transform._get_http_client(state, ctx=ctx)) as client:
            client.request_ssrf_safe("POST", _REQUEST, response_classifier=accept_http_response, json={})
    [call] = factory.query.get_calls(state)
    assert call.effect_class.value == expected
