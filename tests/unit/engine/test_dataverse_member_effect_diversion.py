"""Durable row-error diversion for Dataverse member effects.

Regression coverage for elspeth-d88f8eee34: a member whose PATCH receives a
non-retryable row_data_error response must be durably classified and diverted
(with attribution), not re-PATCHed indefinitely by commit/reconcile cycles.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import CallStatus, NodeType, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.call_data import HTTPCallError
from elspeth.contracts.errors import LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectFinalizationMember,
    SinkEffectMemberCandidate,
    SinkEffectPipelineMembersInput,
    SinkEffectState,
)
from elspeth.core.landscape.execution.sink_effect_identity import (
    compute_pipeline_effect_identity,
    resolve_sink_effect_members,
)
from elspeth.core.landscape.exporter import LandscapeExporter
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionRequest,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
)
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError, DataversePageResponse
from elspeth.plugins.sinks.dataverse import DataverseSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import leader_coordination_token, leader_token_for, make_factory, make_landscape_db, register_test_node
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_request
from tests.unit.plugins.infrastructure.clients.test_dataverse_client import MockTransport, _make_ssrf_safe
from tests.unit.plugins.sinks.test_dataverse_sink import _make_lifecycle_context_double
from tests.unit.plugins.sources.test_dataverse_source import _client_secret_credential_factory

_CONFIG: dict[str, Any] = {
    "environment_url": "https://myorg.crm.dynamics.com",
    "auth": {
        "method": "service_principal",
        "tenant_id": "tenant-1",
        "client_id": "client-1",
        "client_secret": "secret-1",
    },
    "entity": "contacts",
    "alternate_key": "emailaddress1",
    "field_mapping": {"email": "emailaddress1", "name": "fullname"},
    "schema": {"mode": "observed"},
}

_BAD_KEY = "bad@example.com"


class _RowRejectingClient:
    """Fake Dataverse client: one key's PATCH is rejected as row data error."""

    def __init__(self) -> None:
        self.upserted: dict[str, int] = {}
        self.stored: set[str] = set()

    @staticmethod
    def _key_from_url(url: str) -> str:
        start = url.index("emailaddress1='") + len("emailaddress1='")
        return urllib.parse.unquote(url[start : url.index("'", start)])

    def upsert(self, url: str, payload: dict[str, object], *, before_send: Callable[[], None]) -> DataversePageResponse:
        del payload
        before_send()
        key = self._key_from_url(url)
        self.upserted[key] = self.upserted.get(key, 0) + 1
        if key == _BAD_KEY:
            raise DataverseClientError(
                "Bad request: a validation error occurred for this record",
                retryable=False,
                status_code=400,
                error_category="row_data_error",
            )
        self.stored.add(key)
        return DataversePageResponse(
            status_code=204,
            rows=[],
            latency_ms=1.0,
            headers={},
            request_headers={},
            request_url=url,
            next_link=None,
            paging_cookie=None,
            more_records=None,
        )

    def get_page(self, url: str, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None]) -> DataversePageResponse:
        del annotations
        before_send()
        key = self._key_from_url(url)
        if key not in self.stored:
            raise DataverseClientError("Not found", retryable=False, status_code=404)
        return DataversePageResponse(
            status_code=200,
            rows=[{"emailaddress1": key}],
            latency_ms=1.0,
            headers={},
            request_headers={},
            request_url=url,
            next_link=None,
            paging_cookie=None,
            more_records=None,
        )


def _build_request(factory, run_id: str, source_id: str, sink_id: str) -> SinkEffectExecutionRequest:
    rows = [
        {"email": "a@example.com", "name": "Alice"},
        {"email": _BAD_KEY, "name": "Bad"},
        {"email": "c@example.com", "name": "Carol"},
    ]
    candidates: list[SinkEffectMemberCandidate] = []
    for ordinal, payload in enumerate(rows):
        _row, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id=source_id,
            row_index=ordinal,
            data=payload,
            source_row_index=ordinal,
            ingest_sequence=ordinal,
        )
        factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=sink_id,
            member_token=leader_coordination_token(factory, run_id).membership,
            step_index=0,
            input_data=payload,
        )
        candidates.append(SinkEffectMemberCandidate(token_id=token.token_id, row=payload))
    members = resolve_sink_effect_members(factory, candidates)
    reservation = _pipeline_request(run_id, sink_id, members)
    identity = compute_pipeline_effect_identity(
        run_id=run_id,
        sink_node_id=sink_id,
        role=reservation.role,
        sink_config={"name": "dataverse"},
        target_config={"entity": "contacts"},
        members=tuple(replace(member, member_effect_id=None) for member in members),
    )
    return SinkEffectExecutionRequest(
        reservation=reservation,
        effect_input=SinkEffectPipelineMembersInput(identity.members, identity.members, len(identity.members)),
        finalization_members=tuple(
            SinkEffectFinalizationMember(
                ordinal=member.ordinal,
                output_data=dict(member.row),
                duration_ms=0,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="dataverse",
            )
            for member in identity.members
        ),
    )


def _make_sink(client: _RowRejectingClient) -> DataverseSink:
    sink = inject_write_failure(DataverseSink(dict(_CONFIG)))
    sink._client = client  # type: ignore[assignment]
    return sink


@pytest.mark.parametrize(
    ("method", "prior", "interrupted"),
    [
        ("PATCH", (), False),
        ("PATCH", (429,), False),
        ("GET", (429,), False),
        ("GET", (503, 429), False),
        ("GET", (), True),
        ("GET", (503,), True),
        ("PATCH", (429,), True),
    ],
)
def test_dataverse_member_preserves_sends_and_unsent_retries(
    monkeypatch: pytest.MonkeyPatch, method: str, prior: tuple[int, ...], interrupted: bool
) -> None:
    """Refuse the first lookup or the middle PATCH, optionally after provider throttles."""
    attempts = 0
    now = 0.0
    prefix = [404, 204, 404] if method == "PATCH" else []
    blocked_attempt = len(prefix) + len(prior) + 1
    diverts = method == "PATCH" and not interrupted
    suffix = [404, 204] if diverts else []

    def backoff(seconds: float) -> None:
        nonlocal now
        now += seconds

    clock = SimpleNamespace(monotonic=lambda: now, perf_counter=lambda: now, sleep=backoff)
    monkeypatch.setattr("elspeth.contracts.limiter_wait.time", clock)
    monkeypatch.setattr("elspeth.engine.executors.sink_effects.time", clock)
    monkeypatch.setattr("elspeth.plugins.infrastructure.clients.base.time", clock)
    monkeypatch.setattr("elspeth.plugins.infrastructure.clients.dataverse.time", clock)

    def acquire(*, shutdown_event: threading.Event) -> None:
        nonlocal attempts, now
        assert not shutdown_event.is_set()
        attempts += 1
        if attempts == blocked_attempt:
            now += 1.25
            if interrupted:
                raise InterruptedError("shutdown")
            raise LimiterWaitExceeded("dataverse_sink", 1.25)
        now += 0.25

    class TimedTransport(MockTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal now
            now += 0.125
            return super().handle_request(request)

    transport = TimedTransport([httpx.Response(status) for status in (*prefix, *prior, *suffix)])
    db = make_landscape_db()
    sink = inject_write_failure(DataverseSink(dict(_CONFIG)))
    try:
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(
            config={}, canonical_version="v1", openrouter_catalog_sha256="0" * 64, openrouter_catalog_source="bundled"
        )
        source_id = register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        sink_id = register_test_node(factory.data_flow, run.run_id, "sink", node_type=NodeType.SINK, plugin_name="dataverse")
        request = _build_request(factory, run.run_id, source_id, sink_id)
        lifecycle = _make_lifecycle_context_double(run_id=run.run_id)
        lifecycle.rate_limit_registry = SimpleNamespace(get_limiter=lambda service: SimpleNamespace(acquire=acquire))
        with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
            sink.on_start(lifecycle)
        assert sink._client is not None
        sink._client._client.close()
        sink._client._client = httpx.Client(transport=transport)
        get_headers = sink._client.get_auth_headers

        def get_auth_headers() -> dict[str, str]:
            nonlocal now
            now += 0.5
            return get_headers()

        monkeypatch.setattr(sink._client, "get_auth_headers", get_auth_headers)
        with patch.object(sink._client, "_validate_url_ssrf", side_effect=_make_ssrf_safe):
            coordinator = SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                lease_ttl=timedelta(minutes=5),
                coordination_token=leader_token_for(db, run.run_id),
            )
            if diverts:
                result = coordinator.execute(request, sink)
                assert result.effect.state is SinkEffectState.FINALIZED
                members = factory.execution.sink_effects.get_members(result.effect.effect_id)
                assert [member.prepared_disposition for member in members] == ["accepted", "diverted", "accepted"]
            else:
                with pytest.raises(LimiterWaitInterrupted if interrupted else LimiterWaitExceeded):
                    coordinator.execute(request, sink)
                assert not sink._get_diversions()
        expected = ["GET", "PATCH", "GET"] if method == "PATCH" else []
        expected.extend([method] * len(prior))
        if diverts:
            expected.extend(["GET", "PATCH"])
        assert [request.method for request in transport.requests] == expected
        calls = factory.execution.get_all_calls_for_run(run.run_id)
        refused = [call for call in calls if call.status is CallStatus.ERROR]
        assert len(refused) == 1
        assert refused[0].latency_ms == (125.0 * len(prior) if prior else None)
        assert refused[0].limiter_wait_ms == 1250.0 + 250.0 * len(prior)
        assert refused[0].response_hash is None and refused[0].response_ref is None
        assert refused[0].error_json is not None
        failure = json.loads(refused[0].error_json)
        if prior:
            assert failure["type"] == "LimiterRetryNotSent" and failure["request_sent"] is True
            assert failure["prior_statuses"] == list(prior)
            failure = failure["retry"]
        if interrupted:
            assert failure == HTTPCallError.interrupted_before_send().to_dict()
        else:
            refusal = LimiterWaitExceeded.from_audit_dict(failure)
            assert refusal.service == "dataverse_sink" and refusal.wait_budget_seconds == 1.25
        (terminal,) = (
            attempt
            for attempt in factory.execution.sink_effects.get_attempts_for_run(run.run_id)
            if attempt.request_hash == refused[0].request_hash
        )
        if diverts:
            assert terminal.action is SinkEffectAttemptAction.COMMIT and terminal.member_ordinal == 1
            assert terminal.state is SinkEffectAttemptState.RETURNED
            # The logical attempt also includes authentication and throttle backoff.
            assert terminal.latency_ms == (500.0 + 125.0 + 1000.0 if prior else 0.0)
        else:
            assert terminal.state is SinkEffectAttemptState.ERROR
            assert terminal.evidence_json == refused[0].error_json
        sent = [call for call in calls if call.status is CallStatus.SUCCESS and call.limiter_wait_ms is not None]
        assert [(call.latency_ms, call.limiter_wait_ms) for call in sent] == [(125.0, 250.0)] * (len(prefix) + len(suffix))
        # Complete the fixture run so the public export is an immutable snapshot.
        if diverts:
            # The coordinator returns the diversion to its caller for discard settlement.
            (diversion,) = sink._get_diversions()
            factory.data_flow.record_token_outcome_leader(
                coordination_token=leader_coordination_token(factory, run.run_id),
                ref=TokenRef(token_id=members[1].token_id, run_id=run.run_id),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.SINK_DISCARDED,
                error_hash=compute_error_hash(diversion.reason),
                sink_name="__discard__",
            )
        else:
            # Recovery reuses a completed lookup and skips any published sibling.
            remaining = ["GET", "PATCH"] * 3 if method == "GET" else ["PATCH", "GET", "PATCH"]
            for verb in remaining:
                transport.add_response(httpx.Response(404 if verb == "GET" else 204))
            with patch.object(sink._client, "_validate_url_ssrf", side_effect=_make_ssrf_safe):
                assert coordinator.execute(request, sink).effect.state is SinkEffectState.FINALIZED
            assert [request.method for request in transport.requests] == expected + remaining
        factory.run_lifecycle.complete_run(
            RunStatus.COMPLETED_WITH_FAILURES if diverts else RunStatus.COMPLETED,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )
        (exported,) = (
            record
            for record in LandscapeExporter(db, compartment_id="test").export_run(run.run_id)
            if record["record_type"] == "call" and record["call_id"] == refused[0].call_id
        )
        assert exported["error_json"] == refused[0].error_json
        assert exported["latency_ms"] == refused[0].latency_ms and exported["limiter_wait_ms"] == refused[0].limiter_wait_ms
    finally:
        sink.close()
        db.close()


def test_row_data_error_member_diverts_durably_instead_of_retrying_forever() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source_id = register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        sink_id = register_test_node(factory.data_flow, run.run_id, "sink", node_type=NodeType.SINK, plugin_name="dataverse")
        request = _build_request(factory, run.run_id, source_id, sink_id)
        client = _RowRejectingClient()
        sink = _make_sink(client)

        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="worker-a",
            lease_ttl=timedelta(minutes=5),
            coordination_token=leader_token_for(db, run.run_id),
        ).execute(request, sink)

        # The group finalized: valid siblings landed, the rejected member did not.
        assert result.effect.state is SinkEffectState.FINALIZED
        assert client.stored == {"a@example.com", "c@example.com"}
        # The rejected PATCH was sent exactly once — never retried.
        assert client.upserted[_BAD_KEY] == 1

        # Durable partition: ordinal 1 diverted with attribution, siblings accepted.
        effect_id = result.effect.effect_id
        members = factory.execution.sink_effects.get_members(effect_id)
        assert [member.prepared_disposition for member in members] == ["accepted", "diverted", "accepted"]
        assert all(member.member_state is SinkEffectState.FINALIZED for member in members)
        diverted = members[1]
        assert diverted.reason_hash is not None

        # Live diversion log carries the real row-attributable reason.
        live = sink._get_diversions()
        assert [item.row_index for item in live] == [1]
        assert "400" in live[0].reason or "validation" in live[0].reason
    finally:
        db.close()


def test_diverted_member_recovers_from_durable_result_without_repatching() -> None:
    """Crash between member commits and finalization: recovery must reuse the
    durable diverted result instead of re-sending the rejected PATCH."""
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source_id = register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        sink_id = register_test_node(factory.data_flow, run.run_id, "sink", node_type=NodeType.SINK, plugin_name="dataverse")
        request = _build_request(factory, run.run_id, source_id, sink_id)
        client = _RowRejectingClient()

        calls = 0

        def fail_once(observed: SinkEffectExecutionSeam) -> None:
            nonlocal calls
            if observed is SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE and calls == 0:
                calls += 1
                raise SinkEffectInjectedFault(observed)

        first_sink = _make_sink(client)
        try:
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                lease_ttl=timedelta(minutes=5),
                fault_hook=fail_once,
                coordination_token=leader_token_for(db, run.run_id),
            ).execute(request, first_sink)
            raise AssertionError("expected the injected fault to interrupt the first execution")
        except SinkEffectInjectedFault:
            pass

        # Fresh process: new sink instance (empty live diversion log).
        recovered_sink = _make_sink(client)
        result = SinkEffectCoordinator(
            factory=make_factory(db),
            worker_id="worker-a",
            lease_ttl=timedelta(minutes=5),
            coordination_token=leader_token_for(db, run.run_id),
        ).execute(request, recovered_sink)

        assert result.effect.state is SinkEffectState.FINALIZED
        # The rejected PATCH was never re-sent during recovery.
        assert client.upserted[_BAD_KEY] == 1
        members = factory.execution.sink_effects.get_members(result.effect.effect_id)
        assert [member.prepared_disposition for member in members] == ["accepted", "diverted", "accepted"]
    finally:
        db.close()
