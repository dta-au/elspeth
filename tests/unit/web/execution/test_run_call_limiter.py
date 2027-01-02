"""One web registry around an exact service and a run lease."""

from contextlib import closing
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout

from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.rate_limit import RunCallDecision
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.engine.admission import admit_work
from elspeth.engine.orchestrator.runtime_preflight import _invoke_runtime_preflight
from elspeth.engine.orchestrator.source_iteration import _advance_for_context
from elspeth.web.coordination.lifecycle import SessionOperationLease
from tests.unit.plugins.transforms.aws.test_sdk_attempts import _invoke, aws_endpoint, build_sdk, recorded_row


def _read_dataverse(registry, ctx):
    import httpx
    import respx

    from tests.unit.plugins.sources import test_dataverse_source as dataverse

    source = dataverse._make_source(dataverse._base_config(include_formatted_values=True))
    lifecycle = dataverse._mock_lifecycle_context()
    lifecycle.rate_limit_registry = registry
    with (
        closing(source),
        patch("azure.identity.ClientSecretCredential", new=dataverse._client_secret_credential_factory),
        respx.mock as router,
    ):
        source.on_start(lifecycle)
        route = router.route().mock(
            side_effect=[
                httpx.Response(200, json={"LogicalName": "contact", "EntitySetName": "contacts"}),
                httpx.Response(200, json={"value": [{"contactid": "first", "fullname": "Alice"}]}),
            ]
        )
        with patch.object(source._client, "_validate_url_ssrf", dataverse._make_ssrf_safe):
            with closing(source.load(dataverse._mock_source_context())) as rows:
                assert _advance_for_context(ctx, rows) is not None
            assert route.call_count == 2


def _read_model(registry):
    from elspeth.plugins.sources.llm import LLMSource
    from tests.fixtures.factories import make_operation_context
    from tests.unit.plugins.sources.llm.conftest import FakeProvider

    ctx = make_operation_context(plugin_name="llm")
    ctx.rate_limit_registry = registry
    source = LLMSource(
        {
            "provider": "bedrock",
            "model": "bedrock/anthropic.claude-3-haiku",
            "prompt_template": "Summarise the topic.",
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
        }
    )
    provider = FakeProvider()
    query = provider.execute_query

    def send(*args, **kwargs):
        source._limiter.acquire()
        return query(*args, **kwargs)

    with closing(source), patch.object(source, "_create_provider", return_value=provider), patch.object(provider, "execute_query", send):
        source.on_start(ctx)
        with closing(source.load(ctx)) as rows:
            assert _advance_for_context(ctx, rows) is not None
        assert provider.calls == 1


@pytest.mark.parametrize("service", ["gateway", "dataverse_source", "bedrock"])
def test_preflight_and_source_wait_then_same_transform_can_refuse(service, tmp_path, monkeypatch):
    from elspeth.contracts import limiter_wait
    from elspeth.core.rate_limit import registry as module
    from elspeth.engine.clock import MockClock
    from elspeth.web.coordination import rate_limit_authority
    from elspeth.web.sessions.engine import create_session_engine
    from elspeth.web.sessions.schema import initialize_session_schema

    clock = MockClock()
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    with engine.connect() as conn:
        now = rate_limit_authority.database_now(conn)
    monkeypatch.setattr(rate_limit_authority, "database_now", lambda _: now + timedelta(seconds=clock.monotonic()))
    authority = rate_limit_authority.RepositoryRateLimitAuthority(engine, signing_key=b"x" * 32)
    calls = []

    def ask(name, rate):
        answer = authority.admit_run_call(name, rate)
        calls.append((name, answer.allowed))
        return answer

    monkeypatch.setattr(module.random, "uniform", lambda *_: 0)
    config = RuntimeRateLimitConfig(True, 1, None, {}, 0.1)
    with closing(RateLimitRegistry(config, counter=authority.admit_run_call)) as first:
        first.get_limiter(service).acquire()
    registry = RateLimitRegistry(config, counter=ask)
    limiter = registry.get_limiter(service)
    monkeypatch.setattr(limiter, "_clock", clock)
    monkeypatch.setattr(limiter, "_sleep", clock.sleep)
    monkeypatch.setattr(limiter_wait, "time", clock)
    ctx = SimpleNamespace(shutdown_event=Event())
    transform = SimpleNamespace(runtime_preflight=lambda _: limiter.acquire())

    try:
        _invoke_runtime_preflight(admit_work(ctx.shutdown_event), transform, ctx)
        if service == "bedrock":
            _read_model(registry)
        elif service == "dataverse_source":
            monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "dataverse-test-key")
            _read_dataverse(registry, ctx)
        with pytest.raises(LimiterWaitExceeded):
            registry.get_limiter(service).acquire()
        checks = {"gateway": 1, "bedrock": 2, "dataverse_source": 3}
        assert calls == [(service, False), (service, True)] * checks[service] + [(service, False)]
    finally:
        registry.close()
        engine.dispose()


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("reason", ["stop", "takeover"])
def test_aws_stops_after_commit_before_signing(reason, repeat):
    from elspeth.web.execution.service import _run_counter

    trace, grants, events = [], [], []
    stop = Event()
    lost = RuntimeError("ownership ended")

    def check():
        if reason == "takeover" and len(grants) > int(repeat):
            raise lost

    def admit(name, rate, *, stop):
        grants.append(name)
        if reason == "stop" and len(grants) > int(repeat):
            stop.set()
        return RunCallDecision(True, None)

    lease = SimpleNamespace(
        raise_if_lost=lambda: None,
        seconds_left=lambda: -15 if len(grants) > int(repeat) else 30,
        guard_running_pipeline=check,
        guard_external_effect=check,
        until_answered=lambda operation, **kwargs: operation(),
        closed=False,
    )
    counter = _run_counter(SimpleNamespace(admit_run_call=admit), lease, stop)
    registry = RateLimitRegistry(RuntimeRateLimitConfig(True, 30, None, {}), counter=counter)
    with aws_endpoint(["UnknownServiceError"], trace), closing(build_sdk("prompt")) as sdk, recorded_row() as (ctx, factory):
        from elspeth.contracts.errors import LimiterWaitInterrupted

        with pytest.raises(RuntimeError if reason == "takeover" else LimiterWaitInterrupted) as error:
            _invoke("prompt", sdk, registry.for_run(stop).get_limiter("aws"), events, ctx, factory)
        if reason == "takeover":
            assert error.value is lost
        assert trace == (["arrival"] if repeat else [])
        assert len(grants) == 1 + int(repeat)


@pytest.mark.parametrize("lost_row", [False, True])
def test_unanswered_store_retries_only_admission(monkeypatch, lost_row):
    from elspeth.contracts.limiter_wait import renew_claim_during_limiter_waits
    from elspeth.engine.clock import MockClock
    from elspeth.web.coordination import lifecycle
    from elspeth.web.execution.service import _run_counter

    clock = MockClock()
    monkeypatch.setattr(lifecycle, "time", clock)
    calls = []

    def admit(name, rate, *, stop):
        calls.append(name)
        if clock.monotonic() < 20:
            raise PoolTimeout()
        return RunCallDecision(True, None)

    lease = SimpleNamespace(
        raise_if_lost=lambda: None,
        seconds_left=lambda: 30 - clock.monotonic(),
        guard_running_pipeline=lambda: pytest.fail("lease is current"),
        guard_external_effect=lambda: pytest.fail("lease is current"),
        closed=False,
        _let_go_after=None,
        _lease_seconds=30,
        _execution_obligation=None,
        _context=SimpleNamespace(fence=SimpleNamespace(session_id="run")),
    )
    lease.until_answered = lambda operation, **kwargs: SessionOperationLease.until_answered(lease, operation, **kwargs)
    counter = _run_counter(SimpleNamespace(admit_run_call=admit), lease, Event())
    renewals = []
    failure = PoolTimeout()

    def renew():
        renewals.append(clock.monotonic())
        if lost_row:
            raise failure

    with renew_claim_during_limiter_waits(renew):
        if lost_row:
            with pytest.raises(PoolTimeout) as raised:
                counter("a.b", 30)
            assert raised.value is failure
            assert calls == ["a.b"]
            return
        assert counter("a.b", 30).allowed
    assert clock.monotonic() >= 20
    assert len(calls) > 1 and set(calls) == {"a.b"}
    assert len(renewals) == len(calls)


def test_late_store_reply_cannot_revive_a_drained_worker():
    from concurrent.futures import ThreadPoolExecutor

    from elspeth.contracts.errors import LimiterWaitInterrupted, OrchestrationInvariantError
    from elspeth.contracts.limiter_wait import bind_limiter_waits, exclude_limiter_waits
    from elspeth.engine.batch_adapter import SharedBatchAdapter
    from elspeth.plugins.infrastructure.clients.base import CallTiming, acquire_rate_limit
    from elspeth.web.execution.service import _run_counter

    stop, entered, reply = Event(), Event(), Event()
    sent = []

    def admit(name, rate, *, stop):
        entered.set()
        assert reply.wait(120)
        return RunCallDecision(True, None)

    lease = SimpleNamespace(
        raise_if_lost=lambda: None,
        closed=False,
        seconds_left=lambda: 30,
        guard_external_effect=lambda: pytest.fail("lease current"),
        guard_running_pipeline=lambda: pytest.fail("lease current"),
        until_answered=lambda operation, **kwargs: operation(),
    )
    counter = _run_counter(SimpleNamespace(admit_run_call=admit), lease, stop)
    registry = RateLimitRegistry(RuntimeRateLimitConfig(True, 30, None, {}), counter=counter)
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")

    def send():
        acquire_rate_limit(registry.get_limiter("service"), timing=CallTiming())
        sent.append(True)

    with closing(registry), exclude_limiter_waits() as waits, ThreadPoolExecutor(1) as pool:
        worker = pool.submit(bind_limiter_waits(send))
        try:
            assert entered.wait(120)
            stop.set()
            with pytest.raises(OrchestrationInvariantError):
                waiter.wait(shutdown_event=stop, waits=waits)
            assert not adapter._entries
        finally:
            reply.set()
        with pytest.raises(LimiterWaitInterrupted):
            worker.result(120)
        assert not sent


@pytest.mark.asyncio
async def test_application_passes_its_sessions_authority_to_execution(tmp_path):
    from tests.unit.web.test_app import _lifespan_clients, _settings, _StaticAsyncClient, create_app, lifespan

    app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))
    with _lifespan_clients(_StaticAsyncClient([])):
        async with lifespan(app):
            assert app.state.execution_service._rate_limit_authority is app.state.rate_limit_authority
