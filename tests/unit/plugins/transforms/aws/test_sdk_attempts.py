"""Count signed requests at a loopback AWS endpoint and read the settled call."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Barrier, Thread
from types import SimpleNamespace
from unittest.mock import patch

import boto3
import pytest
from botocore.auth import AUTH_TYPE_MAPS
from botocore.config import Config
from botocore.exceptions import ClientError, NoCredentialsError
from botocore.retries.standard import ExponentialBackoff
from tests.unit.plugins.clients.test_http import recorded_row
from tests.unit.plugins.transforms.aws import test_guardrails_client as guard
from tests.unit.plugins.transforms.aws import test_textract_client as doc
from tests.unit.plugins.transforms.aws import test_textract_inline_client as inline

from elspeth.contracts import CallStatus
from elspeth.contracts.errors import LimiterWaitExceeded, LimiterWaitInterrupted, SchedulerLeaseLostError
from elspeth.core.rate_limit import RateLimiter
from elspeth.plugins.transforms.aws import guardrails_client as bedrock
from elspeth.plugins.transforms.aws import textract_client as textract

_FILTERS = {"prompt": guard.PROMPT_FILTERS, "content": guard.CONTENT_FILTERS}


@contextmanager
def aws_endpoint(replies, trace):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            trace.append("arrival" if "Authorization" in self.headers else "unsigned")
            reply = next(answers, "UnexpectedSend")
            if reply is None:
                self.close_connection = True
                return
            failure = isinstance(reply, str)
            self.send_response(500 if failure else 200)
            if failure:
                self.send_header("x-amzn-errortype", reply)
                reply = {"__type": reply, "message": "failed"}
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    answers = iter(replies)
    session = boto3.Session(aws_access_key_id="test", aws_secret_access_key="test")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:

            def build(service, *, config, **kwargs):
                local = config.merge(Config(proxies={}))
                return session.client(service, endpoint_url=f"http://127.0.0.1:{server.server_port}", config=local, **kwargs)

            with patch.object(boto3, "client", build), patch.object(ExponentialBackoff, "delay_amount", return_value=0):
                yield
        finally:
            server.shutdown()
            worker.join()


def build_sdk(operation):
    if operation in _FILTERS:
        return bedrock.build_bedrock_runtime_client("us-east-1")
    return textract.build_textract_sdk_client(
        region="us-east-1", aws_access_key_id=None, aws_secret_access_key=None, aws_session_token=None
    )


def _invoke(operation, sdk, limiter, events, ctx, factory):
    common = {
        "execution": factory.execution,
        "state_id": ctx.state_id,
        "run_id": ctx.run_id,
        "member_token": ctx.require_member_token(),
        "work_item": ctx.require_work_item(),
        "telemetry_emit": events.append,
        "region": "us-east-1",
        "sdk_client": sdk,
        "limiter": limiter,
    }
    if operation in _FILTERS:
        client = bedrock.BedrockGuardrailsClient(**common, guardrail_identifier="guardrail", guardrail_version="1", audit_salt=b"a" * 32)
        return client.apply_guardrail(text="example", source="INPUT", required_filters=_FILTERS[operation])
    if operation == "inline":
        return inline._analyze(textract.TextractInlineClient(**common, max_response_bytes=100_000))
    client = textract.TextractClient(**common, max_response_bytes=100_000)
    if operation == "submit":
        return doc._start(client)
    return client.get_document_analysis(job_id="job-1", next_token="token" if operation == "page" else None, poll=doc.make_poll())


@pytest.mark.parametrize("operation", ["prompt", "content", "submit", "poll", "page", "inline"])
@pytest.mark.parametrize("exhausted", [False, True])
def test_each_request_waits_before_signing(operation, exhausted):
    trace, events = [], []
    now = 0.0
    signer = AUTH_TYPE_MAPS["v4"]
    sign = signer.add_auth

    def signed(auth, request):
        nonlocal now
        trace.append("sign")
        now += 1
        return sign(auth, request)

    def next_window(_delay):
        nonlocal now
        assert now == 7
        now += 60

    def acquire():
        nonlocal now
        limiter.acquire()
        trace.append("grant")
        now += (2, 3, 0)[trace.count("grant") - 1]

    answer = {
        "submit": {"JobId": "job-1"},
        "poll": {"JobStatus": "IN_PROGRESS"},
        "page": inline._analyze_response() | {"JobStatus": "SUCCEEDED"},
        "inline": inline._analyze_response(),
    }
    success = guard.response(_FILTERS[operation]) if operation in _FILTERS else answer[operation]
    success.pop("ResponseMetadata", None)
    error = "InternalServerException" if operation in _FILTERS else "InternalServerError"
    with (
        aws_endpoint([error, error, error if exhausted else success], trace),
        closing(build_sdk(operation)) as sdk,
        closing(RateLimiter("aws", 2, clock=SimpleNamespace(monotonic=lambda: now), sleep=next_window)) as limiter,
        recorded_row() as (ctx, factory),
        patch.object(signer, "add_auth", signed),
        patch("elspeth.plugins.infrastructure.clients.base.time", SimpleNamespace(perf_counter=lambda: now)),
    ):
        with pytest.raises((bedrock.GuardrailServiceError, textract.TextractServiceError)) if exhausted else nullcontext():
            _invoke(operation, sdk, SimpleNamespace(acquire=acquire), events, ctx, factory)
        assert trace == ["grant", "sign", "arrival"] * 3
        (call,) = factory.query.get_calls(ctx.state_id)
        (event,) = events
        assert call.status is (CallStatus.ERROR if exhausted else CallStatus.SUCCESS)
        assert factory.execution.get_call_response_data(call.call_id).data["attempts"] == event.response_payload.data["attempts"] == 3
        assert call.latency_ms == event.latency_ms == 3000
        assert call.limiter_wait_ms == event.limiter_wait_ms == 65000


@pytest.mark.parametrize("operation", ["prompt", "content", "inline", "submit", "poll", "page"])
@pytest.mark.parametrize("errors", [("UnknownServiceError",), (None,), (None, "UnknownServiceError"), ("UnknownServiceError", None)])
def test_refused_repeat_preserves_last_failure(operation, errors):
    trace, events = [], []
    now = 0.0

    def acquire():
        nonlocal now
        now += 2
        if trace.count("arrival") == len(errors):
            trace.append("refused")
            raise LimiterWaitExceeded("service", 2)
        trace.append("grant")

    with (
        aws_endpoint(errors, trace),
        closing(build_sdk(operation)) as sdk,
        recorded_row() as (ctx, factory),
        patch("elspeth.plugins.infrastructure.clients.base.time", SimpleNamespace(perf_counter=lambda: now)),
    ):
        with pytest.raises((bedrock.GuardrailServiceError, textract.TextractServiceError)) as caught:
            _invoke(operation, sdk, SimpleNamespace(acquire=acquire), events, ctx, factory)
        assert trace == ["grant", "arrival"] * len(errors) + ["refused"]
        (call,) = factory.query.get_calls(ctx.state_id)
        (event,) = events
        assert call.status is event.status is CallStatus.ERROR and call.settled_at
        expected = {"type": "service_error", "retryable": errors[-1] is None}
        if operation not in _FILTERS:
            expected["code"] = errors[-1] or "transport_error"
        assert json.loads(call.error_json) == expected
        assert caught.value.retryable is expected["retryable"]
        assert (
            factory.execution.get_call_response_data(call.call_id).data["attempts"]
            == event.response_payload.data["attempts"]
            == len(errors)
        )
        assert call.limiter_wait_ms == event.limiter_wait_ms == 2000 * (len(errors) + 1)
        assert call.latency_ms == event.latency_ms == 0


@pytest.mark.parametrize("operation", ["prompt", "submit"])
def test_missing_credentials_at_first_signing_are_not_retryable(operation):
    trace, events = [], []
    with aws_endpoint([], trace), closing(build_sdk(operation)) as sdk, recorded_row() as (ctx, factory):
        error_type = bedrock.GuardrailServiceError if operation == "prompt" else textract.TextractServiceError
        with (
            patch.object(sdk._request_signer._credentials, "get_frozen_credentials", side_effect=NoCredentialsError()),
            pytest.raises(error_type) as caught,
        ):
            _invoke(operation, sdk, None, events, ctx, factory)
        assert trace == []
        assert caught.value.retryable is False
        if operation == "submit":
            assert caught.value.code == "botocore_error"


@pytest.mark.parametrize("operation", ["prompt", "submit"])
def test_refresh_after_third_grant_preserves_two_dispatches(operation):
    trace, events = [], []
    last = "InternalServerException" if operation == "prompt" else "InternalServerError"
    with aws_endpoint(["UnknownServiceError", last], trace), closing(build_sdk(operation)) as sdk, recorded_row() as (ctx, factory):
        credentials = sdk._request_signer._credentials
        freeze = credentials.get_frozen_credentials

        def refresh():
            if trace.count("grant") == 3:
                raise ClientError(
                    {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403, "RetryAttempts": 0}},
                    "AssumeRole",
                )
            return freeze()

        limiter = SimpleNamespace(acquire=lambda: trace.append("grant"))
        error_type = bedrock.GuardrailServiceError if operation == "prompt" else textract.TextractServiceError
        with patch.object(credentials, "get_frozen_credentials", refresh), pytest.raises(error_type) as caught:
            _invoke(operation, sdk, limiter, events, ctx, factory)
        assert trace == ["grant", "arrival", "grant", "arrival", "grant"]
        assert caught.value.retryable is True
        (call,) = factory.query.get_calls(ctx.state_id)
        (event,) = events
        assert call.status is event.status is CallStatus.ERROR and call.settled_at
        assert factory.execution.get_call_response_data(call.call_id).data["attempts"] == 2
        assert event.response_payload.data["attempts"] == 2
        expected = {"type": "service_error", "retryable": True}
        if operation == "submit":
            assert caught.value.code == last
            expected["code"] = last
        assert json.loads(call.error_json) == expected


@pytest.mark.parametrize(
    "operation,failure_type,uses_provider",
    [
        ("submit", TimeoutError, True),
        ("poll", ConnectionError, True),
        ("inline", TimeoutError, False),
        ("prompt", ConnectionError, False),
        ("submit", RuntimeError, False),
    ],
)
def test_setup_failure_after_grant_settles_the_dispatched_call(operation, failure_type, uses_provider):
    trace, events = [], []
    failure = failure_type()
    with aws_endpoint(["UnknownServiceError"], trace), closing(build_sdk(operation)) as sdk, recorded_row() as (ctx, factory):
        credentials = sdk._request_signer._credentials
        freeze = credentials.get_frozen_credentials

        def refresh():
            if trace.count("grant") == 2:
                raise failure
            return freeze()

        limiter = SimpleNamespace(acquire=lambda: trace.append("grant"))
        with (
            patch.object(credentials, "get_frozen_credentials", refresh),
            pytest.raises(textract.TextractServiceError if uses_provider else failure_type) as caught,
        ):
            _invoke(operation, sdk, limiter, events, ctx, factory)
        assert trace == ["grant", "arrival", "grant"]
        if uses_provider:
            assert caught.value.code == "UnknownServiceError" and caught.value.retryable is False
        else:
            assert caught.value is failure
        (call,) = factory.query.get_calls(ctx.state_id)
        assert call.status is CallStatus.ERROR and call.settled_at
        assert json.loads(call.error_json)["retryable"] is False
        assert factory.execution.get_call_response_data(call.call_id).data["attempts"] == 1


@pytest.mark.parametrize("operation", ["prompt", "submit"])
@pytest.mark.parametrize("first", [False, True], ids=["repeat", "first"])
def test_limiter_store_failure_settles_only_a_dispatched_call(tmp_path, operation, first):
    trace, events = [], []
    failure = sqlite3.DatabaseError("limiter store unavailable")
    now = 0.0
    with (
        aws_endpoint(["UnknownServiceError"], trace),
        closing(build_sdk(operation)) as sdk,
        closing(RateLimiter("aws", 2, persistence_path=str(tmp_path / "limiter.db"))) as limiter,
        recorded_row() as (ctx, factory),
        patch("elspeth.plugins.infrastructure.clients.base.time", SimpleNamespace(perf_counter=lambda: now)),
    ):
        acquire = limiter._limiter.try_acquire

        def store(name, weight):
            nonlocal now
            now += 1
            if first or trace:
                raise failure
            return acquire(name, weight=weight)

        with patch.object(limiter._limiter, "try_acquire", store), pytest.raises(sqlite3.DatabaseError) as caught:
            _invoke(operation, sdk, limiter, events, ctx, factory)
        assert caught.value is failure
        calls = factory.query.get_calls(ctx.state_id)
        if first:
            assert not calls and not events and not trace
            return
        assert trace == ["arrival"]
        (call,) = calls
        assert call.status is CallStatus.ERROR and call.settled_at
        (event,) = events
        assert call.limiter_wait_ms == event.limiter_wait_ms == 2000
        assert call.latency_ms == event.latency_ms == 0
        assert factory.execution.get_call_response_data(call.call_id).data["attempts"] == event.response_payload.data["attempts"] == 1
        expected = {"type": "service_error", "retryable": False}
        if operation == "submit":
            expected["code"] = "UnknownServiceError"
        assert json.loads(call.error_json) == expected


def test_overlapping_invocations_use_only_their_own_limiter():
    overlap = Barrier(2, timeout=10)
    trace = []

    def run():
        grants = []

        def acquire():
            grants.append(1)

        client = doc._client(sdk)[0]
        client._limiter = SimpleNamespace(acquire=acquire)
        with pytest.raises(textract.TextractServiceError):
            doc._start(client)
        return grants

    def synchronize(**kwargs):
        overlap.wait()

    with aws_endpoint(["InternalServerError"] * 6, trace), closing(build_sdk("submit")) as sdk, ThreadPoolExecutor(2) as workers:
        sdk.meta.events.register("response-received.textract", synchronize)
        left, right = workers.submit(run), workers.submit(run)
        assert left.result() == right.result() == [1, 1, 1]
        sdk.meta.events.unregister("response-received.textract", synchronize)
        assert trace == ["arrival"] * 6


@pytest.mark.parametrize("stop", ["cancel", "lost"])
def test_interruption_settles_and_leaves_direct_probe_unlimited(stop):
    trace, events = [], []

    def acquire():
        if trace:
            if stop == "cancel":
                raise InterruptedError
            raise SchedulerLeaseLostError(work_item_id="item", lease_owner="owner", run_id="run")

    with aws_endpoint(["InternalServerError"] * 4, trace), closing(build_sdk("submit")) as sdk, recorded_row() as (ctx, factory):
        with pytest.raises(LimiterWaitInterrupted if stop == "cancel" else SchedulerLeaseLostError):
            _invoke("submit", sdk, SimpleNamespace(acquire=acquire), events, ctx, factory)
        assert trace == ["arrival"]
        (call,) = factory.query.get_calls(ctx.state_id)
        assert call.status is CallStatus.ERROR and json.loads(call.error_json)["code"] == "InternalServerError"
        with pytest.raises(ClientError):
            sdk.get_document_analysis(JobId="job-1")
        assert trace == ["arrival"] * 4


def test_nested_sdk_call_restores_outer_attempts_and_clears_after_success_and_failure():
    trace, grants = [], []
    with (
        aws_endpoint(["InternalServerError", {"JobId": "nested"}, {"JobId": "outer"}] + ["InternalServerError"] * 6, trace),
        closing(build_sdk("submit")) as sdk,
    ):
        outer = doc._client(sdk)[0]
        inner = doc._client(sdk)[0]

        def acquire():
            grants.append(1)
            if len(grants) == 2:
                assert doc._start(inner).job_id == "nested"
                assert textract._hooks.current is not None

        outer._limiter = SimpleNamespace(acquire=acquire)
        assert doc._start(outer).job_id == "outer"
        assert grants == [1, 1] and textract._hooks.current is None
        with pytest.raises(textract.TextractServiceError):
            doc._start(outer)
        assert textract._hooks.current is None
        with pytest.raises(ClientError):
            sdk.get_document_analysis(JobId="job-1")
        assert len(grants) == 5 and trace == ["arrival"] * 9
