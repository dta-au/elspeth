"""Initial publication and recovery through the member-effect coordinator."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import LimiterWaitInterrupted
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effect_http import (
    SinkEffectHTTPBindContext,
    SinkEffectHTTPEnvironment,
    SinkEffectHTTPPost,
    SinkEffectHTTPPostFactory,
    SinkEffectHTTPPostRequest,
    SinkEffectHTTPPostResponse,
)
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectFinalizationMember,
    SinkEffectFinalizationResult,
    SinkEffectFinalizeRequest,
    SinkEffectMemberCandidate,
    SinkEffectPipelineMembersInput,
    SinkEffectReconcileKind,
    SinkEffectReconcileResult,
    SinkEffectState,
)
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import decode_sink_effect_returned_result
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionRequest,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectLeaseHeld,
    SinkEffectUnknownError,
    _SinkEffectLeaseHeartbeat,
)
from elspeth.plugins.infrastructure.clients.dataverse import DataversePageResponse
from elspeth.plugins.sinks.dataverse import DataverseSink
from elspeth.plugins.sinks.power_automate import PowerAutomateSink
from elspeth.web.coordination.lifecycle import SessionStoreWaitEnded
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, expire_sink_effect_lease, make_landscape_db, make_recorder_with_run, register_test_node
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_request
from tests.unit.plugins.infrastructure.clients.test_dataverse_client import MockTransport, _make_ssrf_safe
from tests.unit.plugins.sinks import test_dataverse_sink as dataverse
from tests.unit.plugins.sinks import test_power_automate_sink as power_automate
from tests.unit.plugins.sources.test_dataverse_source import _client_secret_credential_factory

_KEY = "a@example.com"
_ROW = {"email": _KEY, "name": "New Name"}
_EXPECTED_RECORD = {"emailaddress1": _KEY, "fullname": "New Name"}


@pytest.fixture
def setup() -> Iterator[RecorderSetup]:
    with closing(make_landscape_db()) as db:
        yield make_recorder_with_run(db=db)


def _request(
    setup: RecorderSetup,
    sink_name: str,
    row: dict[str, object],
    *,
    replacing_target: bool = False,
    after: SinkEffectExecutionRequest | None = None,
) -> SinkEffectExecutionRequest:
    """The write of one row, for the first row of a new output or for the next row of the output of ``after``."""
    factory = setup.factory
    index = 0 if after is None else cast(SinkEffectPipelineMembersInput, after.effect_input).members[0].ingest_sequence + 1
    sink_id = (
        after.reservation.sink_node_id
        if after is not None
        else register_test_node(factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink_name)
    )
    _, token = factory.data_flow.create_row_with_token(
        source_node_id=setup.source_node_id,
        row_index=index,
        data=row,
        source_row_index=index,
        ingest_sequence=index,
        coordination_token=setup.coordination_token,
    )
    factory.execution.begin_node_state(
        token_id=token.token_id,
        node_id=sink_id,
        step_index=0,
        input_data=row,
        member_token=setup.coordination_token.membership,
    )
    members = resolve_sink_effect_members(factory, (SinkEffectMemberCandidate(token_id=token.token_id, row=row),))
    return SinkEffectExecutionRequest(
        reservation=_pipeline_request(setup.run_id, sink_id, members, replacing_target=replacing_target),
        effect_input=SinkEffectPipelineMembersInput(members, members, 1),
        finalization_members=(
            SinkEffectFinalizationMember(
                ordinal=0,
                output_data=row,
                duration_ms=0.0,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
            ),
        ),
    )


class _TracingDataverseClient(dataverse._RecoverableDataverseClient):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []

    def get_page(self, url: str, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None]) -> DataversePageResponse:
        self.calls.append(("get", self._key(url)))
        return super().get_page(url, annotations=annotations, before_send=before_send)

    def upsert(self, url: str, body: dict[str, object], *, before_send: Callable[[], None]) -> DataversePageResponse:
        self.calls.append(("upsert", self._key(url)))
        return super().upsert(url, body, before_send=before_send)


def _dataverse_sink(monkeypatch: pytest.MonkeyPatch, client: _TracingDataverseClient) -> DataverseSink:
    sink = inject_write_failure(DataverseSink(dataverse._config()))
    monkeypatch.setattr(sink, "_client", client)
    return sink


@pytest.mark.parametrize(
    ("prior", "target", "takeover"),
    [
        pytest.param((), "GET", "grant", id="fresh-lookup"),
        pytest.param((200,), "GET", "grant", id="paged-lookup"),
        pytest.param((404,), "PATCH", "grant", id="commit"),
        pytest.param((404, 204), "GET", "grant", id="recovery-lookup"),
        pytest.param((503,), "GET", "grant", id="throttled-lookup"),
        pytest.param((404, 429), "PATCH", "grant", id="throttled-commit"),
        pytest.param((404,), "PATCH", "pin", id="after-admission"),
        pytest.param((), "GET", "queued", id="queued-lookup"),
        pytest.param((404,), "PATCH", "queued", id="queued-commit"),
    ],
)
def test_dataverse_member_checks_lease_before_every_send(
    setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, prior: tuple[int, ...], target: str, takeover: str
) -> None:
    """A replacement worker takes the real lease while the old callback is active."""
    sink = inject_write_failure(DataverseSink(dataverse._config()))
    request = _request(setup, sink.name, dict(_ROW))
    effects = setup.execution.sink_effects
    continuation = {"value": [], "@odata.nextLink": f"{dataverse._ENV_URL}/api/data/v9.2/contacts?page=2"}
    transport = MockTransport([httpx.Response(status, json=continuation) if status == 200 else httpx.Response(status) for status in prior])
    transport.add_response(httpx.Response(404 if target == "GET" else 204))
    queued = threading.Event()
    interrupted = False

    def replace_owner() -> None:
        (effect,) = effects.get_effects_for_run(setup.run_id)
        expire_sink_effect_lease(setup.db.engine, effect.effect_id)
        lease = effects.takeover_expired(
            effect.effect_id, owner="replacement", ttl=timedelta(minutes=5), coordination_token=setup.coordination_token
        )
        assert lease.generation == effect.generation + 1

    if takeover == "queued":
        # Schedule the real renewal only after the waiter loses its lease.
        run_heartbeat = _SinkEffectLeaseHeartbeat._run

        def renew_after_takeover(heartbeat: _SinkEffectLeaseHeartbeat, coordination_token: CoordinationToken) -> None:
            while not queued.is_set():
                if heartbeat._stop_event.wait(0.005):
                    return
            heartbeat._interval_seconds = 0.001
            run_heartbeat(heartbeat, coordination_token)

        monkeypatch.setattr(_SinkEffectLeaseHeartbeat, "_run", renew_after_takeover)

    def acquire(*, shutdown_event: threading.Event | None = None) -> None:
        nonlocal interrupted
        if len(transport.requests) != len(prior) or takeover == "pin":
            return
        replace_owner()
        if takeover == "queued":
            queued.set()
            if shutdown_event is not None and shutdown_event.wait(60):
                interrupted = True
                raise InterruptedError("heartbeat lost during admission")

    def pin(url: str) -> SSRFSafeRequest:
        if len(transport.requests) == len(prior) and takeover == "pin":
            replace_owner()
        return _make_ssrf_safe(url)

    def lose_response(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
            raise SinkEffectInjectedFault(seam)

    lifecycle = dataverse._make_lifecycle_context_double(run_id=setup.run_id)
    lifecycle.rate_limit_registry = SimpleNamespace(get_limiter=lambda service: SimpleNamespace(acquire=acquire))
    with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
        sink.on_start(lifecycle)
    try:
        assert sink._client is not None
        sink._client._client.close()
        sink._client._client = httpx.Client(transport=transport)
        monkeypatch.setattr(sink._client, "_validate_url_ssrf", pin)
        monkeypatch.setattr("elspeth.plugins.infrastructure.clients.dataverse.time", SimpleNamespace(sleep=lambda seconds: None))
        coordinator = SinkEffectCoordinator(
            factory=setup.factory,
            worker_id="original",
            lease_ttl=timedelta(minutes=5),
            coordination_token=setup.coordination_token,
            fault_hook=lose_response,
        )
        if prior == (404, 204):
            with pytest.raises(SinkEffectInjectedFault):
                coordinator.execute(request, sink)
        with pytest.raises(LandscapeRecordError, match="stale"):
            coordinator.execute(request, sink)
        assert interrupted is (takeover == "queued")
        assert len(transport.requests) == len(prior)
        attempt = effects.get_attempts_for_run(setup.run_id)[-1]
        assert attempt.action is (SinkEffectAttemptAction.COMMIT if target == "PATCH" else SinkEffectAttemptAction.RECONCILE)
        assert attempt.state is SinkEffectAttemptState.INTENT
        assert not sink._get_diversions()
    finally:
        sink.close()


@pytest.mark.parametrize("loss", [LimiterWaitInterrupted, SessionStoreWaitEnded])
@pytest.mark.parametrize(("prior", "state"), [((), SinkEffectAttemptState.ERROR), ((200,), SinkEffectAttemptState.RESPONSE_LOST)])
def test_a_lookup_that_loses_its_permit_is_unsent_only_before_its_first_answer(
    setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, prior: tuple[int, ...], state: SinkEffectAttemptState, loss: type[Exception]
) -> None:
    """After an answered page the lookup stays open and is made again. The loss itself reaches the caller unchanged."""
    sink = inject_write_failure(DataverseSink(dataverse._config()))
    request = _request(setup, sink.name, dict(_ROW))
    continuation = {"value": [], "@odata.nextLink": f"{dataverse._ENV_URL}/api/data/v9.2/contacts?page=2"}
    transport = MockTransport([httpx.Response(status, json=continuation) for status in prior])
    lost = True

    def acquire(*, shutdown_event: threading.Event | None = None) -> None:
        if lost and len(transport.requests) == len(prior):
            raise loss

    lifecycle = dataverse._make_lifecycle_context_double(run_id=setup.run_id)
    lifecycle.rate_limit_registry = SimpleNamespace(get_limiter=lambda service: SimpleNamespace(acquire=acquire))
    with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
        sink.on_start(lifecycle)
    try:
        assert sink._client is not None
        sink._client._client.close()
        sink._client._client = httpx.Client(transport=transport)
        monkeypatch.setattr(sink._client, "_validate_url_ssrf", _make_ssrf_safe)
        coordinator = SinkEffectCoordinator(
            factory=setup.factory, worker_id="original", lease_ttl=timedelta(minutes=5), coordination_token=setup.coordination_token
        )
        with pytest.raises(loss):
            coordinator.execute(request, sink)
        assert len(transport.requests) == len(prior)
        attempts = setup.execution.sink_effects.get_attempts_for_run(setup.run_id)
        assert (attempts[-1].action, attempts[-1].state) == (SinkEffectAttemptAction.RECONCILE, state)

        lost = False
        transport.add_response(httpx.Response(404))
        transport.add_response(httpx.Response(204))
        coordinator.execute(request, sink)
        assert [sent.method for sent in transport.requests[len(prior) :]] == ["GET", "PATCH"]
    finally:
        sink.close()


@pytest.mark.parametrize(
    "existing_name",
    [
        # A first upsert must update a pre-existing record with different values.
        pytest.param("Old Name", id="divergent-record"),
        # A 404 for the key must still allow the first upsert to create the record.
        pytest.param(None, id="missing-record"),
    ],
)
def test_fresh_dataverse_member_upserts_once(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, existing_name: str | None) -> None:
    client = _TracingDataverseClient()
    if existing_name is not None:
        client.records[_KEY] = {"emailaddress1": _KEY, "fullname": existing_name}
    sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects
    assert effects.get_attempts_for_run(setup.run_id) == ()

    result = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    ).execute(request, sink)

    assert client.patch_count_by_key == {_KEY: 1}
    assert client.records == {_KEY: _EXPECTED_RECORD}
    assert result.effect.state is SinkEffectState.FINALIZED
    assert [member.member_state for member in effects.get_members(result.effect.effect_id)] == [SinkEffectState.FINALIZED]
    assert [
        (attempt.member_ordinal, attempt.state)
        for attempt in effects.get_attempts(result.effect.effect_id)
        if attempt.action is SinkEffectAttemptAction.COMMIT
    ] == [(0, SinkEffectAttemptState.RETURNED)]


def test_fresh_dataverse_member_with_exact_record_finalizes_without_patch(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # An exact existing record should not be rewritten even on a first attempt.
    client = _TracingDataverseClient()
    client.records[_KEY] = dict(_EXPECTED_RECORD)
    sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects

    result = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    ).execute(request, sink)

    assert client.calls == [("get", _KEY)]
    assert client.patch_count_by_key == {}
    assert result.effect.state is SinkEffectState.FINALIZED
    assert [member.member_state for member in effects.get_members(result.effect.effect_id)] == [SinkEffectState.FINALIZED]
    member_attempts = [attempt for attempt in effects.get_attempts(result.effect.effect_id) if attempt.member_ordinal == 0]
    (attempt,) = member_attempts
    assert attempt.action is SinkEffectAttemptAction.RECONCILE
    assert attempt.state is SinkEffectAttemptState.RETURNED
    assert attempt.evidence_json is not None
    reconciliation = decode_sink_effect_returned_result(attempt.action, attempt.evidence_json)
    assert isinstance(reconciliation, SinkEffectReconcileResult)
    assert reconciliation.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR


class _AmbiguousDataverseClient(_TracingDataverseClient):
    duplicates = True

    def get_page(self, url: str, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None]) -> DataversePageResponse:
        page = super().get_page(url, annotations=annotations, before_send=before_send)
        return replace(page, rows=[*page.rows, *page.rows]) if self.duplicates else page


def test_fresh_dataverse_member_with_ambiguous_lookup_refuses_patch(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # Multiple matches cannot authorize an upsert even if every row matches the plan.
    client = _AmbiguousDataverseClient()
    client.records[_KEY] = dict(_EXPECTED_RECORD)
    sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, sink.name, dict(_ROW))

    with pytest.raises(SinkEffectUnknownError):
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
        ).execute(request, sink)

    assert client.calls == [("get", _KEY)]
    assert client.patch_count_by_key == {}


def test_dataverse_commit_intent_before_dispatch_ends_freshness(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # A durable commit intent ends freshness even if the adapter never received the call.
    client = _TracingDataverseClient()
    sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects

    def interrupt_before_dispatch(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise SinkEffectInjectedFault(seam)

    with pytest.raises(SinkEffectInjectedFault) as fault:
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
            fault_hook=interrupt_before_dispatch,
        ).execute(request, sink)

    assert fault.value.seam is SinkEffectExecutionSeam.BEFORE_EFFECT
    assert client.calls == [("get", _KEY)]
    (intent,) = [attempt for attempt in effects.get_attempts_for_run(setup.run_id) if attempt.action is SinkEffectAttemptAction.COMMIT]
    assert intent.member_ordinal == 0
    assert intent.state is SinkEffectAttemptState.INTENT

    client.records[_KEY] = {"emailaddress1": _KEY, "fullname": "Changed Name"}
    with pytest.raises(SinkEffectUnknownError) as raised:
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
        ).execute(request, sink)

    assert raised.value.effect_id == intent.effect_id
    assert client.calls == [("get", _KEY), ("get", _KEY)]
    assert client.patch_count_by_key == {}
    (recovered,) = [attempt for attempt in effects.get_attempts(intent.effect_id) if attempt.action is SinkEffectAttemptAction.COMMIT]
    assert recovered.attempt_id == intent.attempt_id
    assert recovered.state is SinkEffectAttemptState.RESPONSE_LOST


def test_dataverse_does_not_reuse_fresh_divergent_verdict_after_lost_commit(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # A differing record after dispatch must be reconciled anew, not retried using the fresh verdict.
    client = _TracingDataverseClient()
    client.records[_KEY] = {"emailaddress1": _KEY, "fullname": "Old Name"}
    sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects

    def lose_commit_response(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
            raise SinkEffectInjectedFault(seam)

    with pytest.raises(SinkEffectInjectedFault) as fault:
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
            fault_hook=lose_commit_response,
        ).execute(request, sink)

    assert fault.value.seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN
    assert client.calls == [("get", _KEY), ("upsert", _KEY)]
    assert client.records == {_KEY: _EXPECTED_RECORD}
    (fresh_reconcile,) = [
        attempt for attempt in effects.get_attempts_for_run(setup.run_id) if attempt.action is SinkEffectAttemptAction.RECONCILE
    ]
    assert fresh_reconcile.state is SinkEffectAttemptState.RETURNED
    assert fresh_reconcile.evidence_json is not None
    reconciliation = decode_sink_effect_returned_result(fresh_reconcile.action, fresh_reconcile.evidence_json)
    assert isinstance(reconciliation, SinkEffectReconcileResult)
    assert reconciliation.kind is SinkEffectReconcileKind.NOT_APPLIED
    assert reconciliation.evidence["classification"] == "divergent_unwritten"

    client.records[_KEY]["fullname"] = "Changed Name"
    with pytest.raises(SinkEffectUnknownError) as raised:
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
        ).execute(request, sink)

    assert raised.value.effect_id == fresh_reconcile.effect_id
    assert client.calls == [("get", _KEY), ("upsert", _KEY), ("get", _KEY)]
    assert client.patch_count_by_key == {_KEY: 1}
    (lost_commit,) = [
        attempt for attempt in effects.get_attempts(fresh_reconcile.effect_id) if attempt.action is SinkEffectAttemptAction.COMMIT
    ]
    assert lost_commit.state is SinkEffectAttemptState.RESPONSE_LOST


@pytest.mark.parametrize(
    "existing_name",
    [
        # A differing record after a lost response is not evidence that retrying is safe.
        pytest.param("Changed Name", id="divergent-record"),
        # A retry is allowed when a new keyed lookup shows that the record is absent.
        pytest.param(None, id="missing-record"),
    ],
)
def test_dataverse_reconciles_lost_commit_before_any_retry(
    setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, existing_name: str | None
) -> None:
    client = _TracingDataverseClient()
    sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects

    def lose_commit_response(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
            raise SinkEffectInjectedFault(seam)

    with pytest.raises(SinkEffectInjectedFault):
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
            fault_hook=lose_commit_response,
        ).execute(request, sink)

    assert client.patch_count_by_key == {_KEY: 1}
    assert client.records == {_KEY: _EXPECTED_RECORD}
    before = effects.get_attempts_for_run(setup.run_id)
    (lost_commit,) = [attempt for attempt in before if attempt.action is SinkEffectAttemptAction.COMMIT]
    assert lost_commit.member_ordinal == 0
    assert lost_commit.state is SinkEffectAttemptState.RESPONSE_LOST

    client.calls.clear()
    coordinator = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    )
    if existing_name is None:
        del client.records[_KEY]
        result = coordinator.execute(request, sink)
        assert client.calls == [("get", _KEY), ("upsert", _KEY)]
        assert client.patch_count_by_key == {_KEY: 2}
        assert client.records == {_KEY: _EXPECTED_RECORD}
        assert result.effect.effect_id == lost_commit.effect_id
        assert result.effect.state is SinkEffectState.FINALIZED
    else:
        client.records[_KEY]["fullname"] = existing_name
        with pytest.raises(SinkEffectUnknownError) as raised:
            coordinator.execute(request, sink)
        assert raised.value.effect_id == lost_commit.effect_id
        assert client.calls == [("get", _KEY)]
        assert client.patch_count_by_key == {_KEY: 1}
        assert client.records == {_KEY: {"emailaddress1": _KEY, "fullname": existing_name}}

    prior_ids = {attempt.attempt_id for attempt in before}
    after = effects.get_attempts_for_run(setup.run_id)
    assert lost_commit in after
    new_reconciles = [
        (attempt.member_ordinal, attempt.state)
        for attempt in after
        if attempt.attempt_id not in prior_ids and attempt.action is SinkEffectAttemptAction.RECONCILE
    ]
    assert new_reconciles == [(0, SinkEffectAttemptState.RETURNED)]
    new_commits = [
        (attempt.member_ordinal, attempt.state)
        for attempt in after
        if attempt.attempt_id not in prior_ids and attempt.action is SinkEffectAttemptAction.COMMIT
    ]
    assert new_commits == ([(0, SinkEffectAttemptState.RETURNED)] if existing_name is None else [])


class _LookupInterruptedError(RuntimeError):
    pass


class _LookupFailsOnceClient(_TracingDataverseClient):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next_lookup = True

    def get_page(self, url: str, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None]) -> DataversePageResponse:
        if self.fail_next_lookup:
            before_send()
            self.fail_next_lookup = False
            self.calls.append(("get", self._key(url)))
            raise _LookupInterruptedError("lookup interrupted before it returned")
        return super().get_page(url, annotations=annotations, before_send=before_send)


def test_dataverse_member_stays_fresh_after_a_lost_fresh_reconcile(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # A lookup that never returned wrote nothing, so the resumed member is still fresh
    # and updates the differing record once.
    client = _LookupFailsOnceClient()
    client.records[_KEY] = {"emailaddress1": _KEY, "fullname": "Old Name"}
    sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects

    with pytest.raises(_LookupInterruptedError):
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
        ).execute(request, sink)

    before = [attempt for attempt in effects.get_attempts_for_run(setup.run_id) if attempt.member_ordinal is not None]
    assert [(attempt.action, attempt.member_ordinal, attempt.state) for attempt in before] == [
        (SinkEffectAttemptAction.RECONCILE, 0, SinkEffectAttemptState.RESPONSE_LOST)
    ]
    assert client.patch_count_by_key == {}

    result = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    ).execute(request, sink)

    assert result.effect.effect_id == before[0].effect_id
    assert result.effect.state is SinkEffectState.FINALIZED
    assert client.calls == [("get", _KEY), ("get", _KEY), ("upsert", _KEY)]
    assert client.patch_count_by_key == {_KEY: 1}
    assert client.records == {_KEY: _EXPECTED_RECORD}


def test_freshness_is_decided_from_each_members_own_history(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # Member 0's lost commit ends freshness for member 0 only. Member 1 was never attempted,
    # so on resume it is fresh and updates its differing record.
    other_key = "b@example.com"
    client = _TracingDataverseClient()
    client.records[other_key] = {"emailaddress1": other_key, "fullname": "Old Name"}
    sink = _dataverse_sink(monkeypatch, client)
    sink_id = register_test_node(setup.factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    request = _batch_request(setup, sink_id, [dict(_ROW), {"email": other_key, "name": "Other Name"}])
    effects = setup.factory.execution.sink_effects

    def lose_first_commit_response(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
            raise SinkEffectInjectedFault(seam)

    with pytest.raises(SinkEffectInjectedFault):
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
            fault_hook=lose_first_commit_response,
        ).execute(request, sink)

    assert client.calls == [("get", _KEY), ("upsert", _KEY)]
    assert [
        (attempt.member_ordinal, attempt.state)
        for attempt in effects.get_attempts_for_run(setup.run_id)
        if attempt.action is SinkEffectAttemptAction.COMMIT
    ] == [(0, SinkEffectAttemptState.RESPONSE_LOST)]

    client.calls.clear()
    result = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    ).execute(request, sink)

    assert result.effect.state is SinkEffectState.FINALIZED
    assert client.calls == [("get", _KEY), ("get", other_key), ("upsert", other_key)]
    assert client.patch_count_by_key == {_KEY: 1, other_key: 1}
    assert client.records == {
        _KEY: _EXPECTED_RECORD,
        other_key: {"emailaddress1": other_key, "fullname": "Other Name"},
    }


class _BoundFlowPost(SinkEffectHTTPPost):
    def __init__(self, context: SinkEffectHTTPBindContext, flow: power_automate._Flow) -> None:
        self._context = context
        self._flow = flow

    def post_json(self, request: SinkEffectHTTPPostRequest) -> SinkEffectHTTPPostResponse:
        self._context.before_send()
        return self._flow.post_json(request)


class _FlowPostFactory(SinkEffectHTTPPostFactory):
    def __init__(self, flow: power_automate._Flow, config_fingerprint: str) -> None:
        self._flow = flow
        self._config_fingerprint = config_fingerprint

    @property
    def safe_config_fingerprint(self) -> str:
        return self._config_fingerprint

    def bind(self, context: SinkEffectHTTPBindContext) -> SinkEffectHTTPPost:
        return _BoundFlowPost(context, self._flow)


def test_fresh_power_automate_member_checks_status_before_write(setup: RecorderSetup) -> None:
    sink = inject_write_failure(PowerAutomateSink(power_automate._config()))
    request = _request(setup, sink.name, {"record_id": "one", "result": "approved"})
    flow = power_automate._Flow()
    assert setup.factory.execution.sink_effects.get_attempts_for_run(setup.run_id) == ()

    result = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
        http_post_factory=_FlowPostFactory(flow, stable_hash(sink.config)),
        http_environment=SinkEffectHTTPEnvironment(lambda _event: None),
    ).execute(request, sink)

    assert [body["operation"] for body in flow.requests] == ["status", "write"]
    assert flow.requests[0]["delivery_id"] == flow.requests[1]["delivery_id"]
    assert result.effect.state is SinkEffectState.FINALIZED


@pytest.mark.parametrize("proof", ["applied", "not_applied", "rejected"])
def test_a_flow_can_prove_a_delivery_outcome_after_unknown(setup: RecorderSetup, proof: str) -> None:
    sink = inject_write_failure(PowerAutomateSink(power_automate._config()))
    request = _request(setup, sink.name, {"record_id": "one", "result": "approved"})
    flow = power_automate._Flow("unknown")
    coordinator = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
        http_post_factory=_FlowPostFactory(flow, stable_hash(sink.config)),
        http_environment=SinkEffectHTTPEnvironment(lambda _event: None),
    )
    for _ in range(2):
        with pytest.raises(SinkEffectUnknownError, match="row 1"):
            coordinator.execute(request, sink)
    assert [body["operation"] for body in flow.requests] == ["status", "status"]
    flow.state = proof
    result = coordinator.execute(request, sink)
    assert result.effect.state is SinkEffectState.FINALIZED
    assert coordinator.execute(request, sink).effect == result.effect
    expected = ["status"] * 3
    if proof != "applied":
        expected.append("write")
    assert [body["operation"] for body in flow.requests] == expected
    assert len({body["delivery_id"] for body in flow.requests}) == 1
    (member,) = setup.factory.execution.sink_effects.get_members(result.effect.effect_id)
    assert member.prepared_disposition == ("diverted" if proof == "rejected" else "accepted")


def test_new_run_writes_member_left_unknown_by_an_earlier_run(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # A member halted UNKNOWN before any write keeps that verdict in its own run;
    # a new run of the same pipeline has its own attempt history and performs the upsert.
    client = _AmbiguousDataverseClient()
    client.records[_KEY] = {"emailaddress1": _KEY, "fullname": "Old Name"}
    earlier_sink = _dataverse_sink(monkeypatch, client)
    earlier_request = _request(setup, earlier_sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects

    with pytest.raises(SinkEffectUnknownError) as halted:
        SinkEffectCoordinator(
            factory=setup.factory,
            worker_id=setup.coordination_token.worker_id,
            coordination_token=setup.coordination_token,
        ).execute(earlier_request, earlier_sink)

    earlier_attempts = effects.get_attempts(halted.value.effect_id)
    assert [(attempt.action, attempt.state) for attempt in earlier_attempts if attempt.member_ordinal == 0] == [
        (SinkEffectAttemptAction.RECONCILE, SinkEffectAttemptState.RETURNED)
    ]
    assert client.patch_count_by_key == {}

    client.duplicates = False
    later = make_recorder_with_run(db=setup.db)
    later_sink = _dataverse_sink(monkeypatch, client)
    later_request = _request(later, later_sink.name, dict(_ROW))
    result = SinkEffectCoordinator(
        factory=later.factory,
        worker_id=later.coordination_token.worker_id,
        coordination_token=later.coordination_token,
    ).execute(later_request, later_sink)

    assert result.effect.effect_id != halted.value.effect_id
    assert result.effect.state is SinkEffectState.FINALIZED
    assert client.patch_count_by_key == {_KEY: 1}
    assert client.records == {_KEY: _EXPECTED_RECORD}
    # The earlier run's recorded verdict is untouched.
    assert effects.get_attempts(halted.value.effect_id) == earlier_attempts


def test_resume_checks_an_unknown_record_again_without_overwriting_it(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _AmbiguousDataverseClient()
    client.records[_KEY] = {"emailaddress1": _KEY, "fullname": "Old Name"}
    earlier_sink = _dataverse_sink(monkeypatch, client)
    request = _request(setup, earlier_sink.name, dict(_ROW))
    effects = setup.factory.execution.sink_effects
    with pytest.raises(SinkEffectUnknownError) as halted:
        SinkEffectCoordinator(
            factory=setup.factory, worker_id=setup.coordination_token.worker_id, coordination_token=setup.coordination_token
        ).execute(request, earlier_sink)
    before = effects.get_attempts(halted.value.effect_id)
    client.calls.clear()
    client.duplicates = False
    resumed_sink = _dataverse_sink(monkeypatch, client)
    with pytest.raises(SinkEffectUnknownError) as again:
        SinkEffectCoordinator(
            factory=setup.factory, worker_id=setup.coordination_token.worker_id, coordination_token=setup.coordination_token
        ).execute(request, resumed_sink)
    assert again.value.effect_id == halted.value.effect_id
    assert client.calls == [("get", _KEY)]
    assert client.patch_count_by_key == {}
    assert client.records == {_KEY: {"emailaddress1": _KEY, "fullname": "Old Name"}}
    *kept, checked = effects.get_attempts(halted.value.effect_id)
    assert kept == list(before)
    assert checked.action is SinkEffectAttemptAction.RECONCILE and checked.state is SinkEffectAttemptState.RETURNED


def _batch_request(
    setup: RecorderSetup, sink_id: str, rows: list[dict[str, object]], *, first_index: int = 0
) -> SinkEffectExecutionRequest:
    factory = setup.factory
    candidates = []
    for offset, row in enumerate(rows):
        _, token = factory.data_flow.create_row_with_token(
            source_node_id=setup.source_node_id,
            row_index=first_index + offset,
            data=row,
            source_row_index=first_index + offset,
            ingest_sequence=first_index + offset,
            coordination_token=setup.coordination_token,
        )
        factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=sink_id,
            step_index=0,
            input_data=row,
            member_token=setup.coordination_token.membership,
        )
        candidates.append(SinkEffectMemberCandidate(token_id=token.token_id, row=row))
    members = resolve_sink_effect_members(factory, tuple(candidates))
    return SinkEffectExecutionRequest(
        reservation=_pipeline_request(setup.run_id, sink_id, members),
        effect_input=SinkEffectPipelineMembersInput(members, members, len(rows)),
        finalization_members=tuple(
            SinkEffectFinalizationMember(
                ordinal=ordinal,
                output_data=row,
                duration_ms=0.0,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
            )
            for ordinal, row in enumerate(rows)
        ),
    )


def test_one_report_names_every_ambiguous_member_after_writing_the_others(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _AmbiguousDataverseClient()
    for key in ("b", "d"):
        client.records[key] = {"emailaddress1": key, "fullname": "unchanged"}
    sink = _dataverse_sink(monkeypatch, client)
    sink_id = register_test_node(setup.factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    request = _batch_request(setup, sink_id, [{"email": key, "name": key} for key in "abcde"], first_index=10)
    coordinator = SinkEffectCoordinator(
        factory=setup.factory, worker_id=setup.coordination_token.worker_id, coordination_token=setup.coordination_token
    )
    with pytest.raises(SinkEffectUnknownError) as caught:
        coordinator.execute(request, sink)
    assert client.calls == [
        ("get", "a"),
        ("upsert", "a"),
        ("get", "b"),
        ("get", "c"),
        ("upsert", "c"),
        ("get", "d"),
        ("get", "e"),
        ("upsert", "e"),
    ]
    message = str(caught.value)
    assert "rows 12, 14" in message and "output" in message and "contacts" in message
    assert "unchanged" not in message
    assert client.patch_count_by_key == {"a": 1, "c": 1, "e": 1}


@pytest.mark.parametrize("take_over", [False, True], ids=["two_live_workers", "lease_takeover"])
def test_a_second_worker_meets_a_member_pass_after_an_uncertain_row(
    setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, take_over: bool
) -> None:
    """Pause the owner inside the third lookup. A rival uses the real reservation and lease while that call is live."""
    client = _AmbiguousDataverseClient()
    client.records["b"] = {"emailaddress1": "b", "fullname": "B"}
    sink = _dataverse_sink(monkeypatch, client)
    node = register_test_node(setup.factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    request = _batch_request(setup, node, [{"email": key, "name": key.upper()} for key in "abcd"])
    effects = setup.execution.sink_effects
    owner = SinkEffectCoordinator(factory=setup.factory, worker_id="owner", coordination_token=setup.coordination_token)
    rival = SinkEffectCoordinator(factory=setup.factory, worker_id="rival", coordination_token=setup.coordination_token)
    lookup = client.get_page
    visited = []

    def overlap(url, **kwargs):
        try:
            return lookup(url, **kwargs)
        finally:
            # The record of c does not exist yet, so its lookup ends with the "missing" answer.
            if client._key(url) == "c" and not visited:
                meet_the_owner()

    def meet_the_owner() -> None:
        (effect,) = effects.get_open_pipeline_effects(setup.run_id)
        visited.append(effect.generation)
        assert effect.lease_owner == "owner"
        assert client.patch_count_by_key == {"a": 1}
        if take_over:
            expire_sink_effect_lease(setup.db.engine, effect.effect_id)
            lease = effects.takeover_expired(
                effect.effect_id, owner="rival", ttl=timedelta(minutes=5), coordination_token=setup.coordination_token
            )
            assert lease.generation == effect.generation + 1
        else:
            before = list(client.calls)
            with ThreadPoolExecutor(max_workers=1) as workers, pytest.raises(SinkEffectLeaseHeld, match="live lease"):
                workers.submit(rival.execute, request, sink).result()
            assert client.calls == before

    monkeypatch.setattr(client, "get_page", overlap)
    if take_over:
        from elspeth.engine.executors.sink_effects import output_notes

        with pytest.raises(LandscapeRecordError, match="stale") as stale:
            owner.execute(request, sink)
        assert "row 2" in output_notes(stale.value)
        assert client.patch_count_by_key == {"a": 1}
        assert ("get", "d") not in client.calls
    else:
        with pytest.raises(SinkEffectUnknownError, match="row 2"):
            owner.execute(request, sink)
        assert client.patch_count_by_key == {"a": 1, "c": 1, "d": 1}
    assert len(visited) == 1
    client.duplicates = False
    assert (rival if take_over else owner).execute(request, sink).effect.state is SinkEffectState.FINALIZED
    assert client.patch_count_by_key == {"a": 1, "c": 1, "d": 1}
    assert client.calls.count(("get", "a")) == 1
    assert client.calls.count(("get", "b")) == 2


def test_of_rows_sharing_an_alternate_key_in_one_batch_only_the_first_is_sent(
    setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _TracingDataverseClient()
    sink = _dataverse_sink(monkeypatch, client)
    sink_id = register_test_node(setup.factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    other = "b@example.com"
    # Keys are compared as exact text: a value that differs in case is another key.
    rows = [(_KEY, "First"), (_KEY, "Second"), (other, "Other"), (_KEY.upper(), "Upper"), (_KEY, "Third")]
    request = _batch_request(setup, sink_id, [{"email": email, "name": name} for email, name in rows])

    result = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    ).execute(request, sink)

    assert result.effect.state is SinkEffectState.FINALIZED
    descriptor = SinkEffectCoordinator._load_plan(result.effect).expected_descriptor
    assert descriptor is not None and descriptor.metadata is not None and descriptor.metadata["row_count"] == 3
    assert client.patch_count_by_key == {_KEY: 1, other: 1, _KEY.upper(): 1}
    assert client.records[_KEY] == {"emailaddress1": _KEY, "fullname": "First"}
    members = setup.factory.execution.sink_effects.get_members(result.effect.effect_id)
    assert [member.prepared_disposition for member in members] == ["accepted", "diverted", "accepted", "accepted", "diverted"]
    assert [refused.row_index for refused in sink._get_diversions()] == [1, 4]


@pytest.mark.parametrize("with_good_rows", [True, False])
def test_a_row_that_cannot_be_sent_is_refused_and_the_others_are_sent(
    setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, with_good_rows: bool
) -> None:
    client = _TracingDataverseClient()
    sink = _dataverse_sink(monkeypatch, client)
    sink_id = register_test_node(setup.factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    # The key of a row that was refused for another reason is still free.
    bad: list[dict[str, object]] = [{"email": _KEY}, {"email": 7, "name": "x"}, {"email": " ", "name": "x"}, {"name": "x"}]
    good: list[dict[str, object]] = [{"email": _KEY, "name": "Sent"}] if with_good_rows else []
    request = _batch_request(setup, sink_id, [*bad, *good])

    result = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    ).execute(request, sink)

    assert result.effect.state is SinkEffectState.FINALIZED
    assert client.patch_count_by_key == ({_KEY: 1} if with_good_rows else {})
    members = setup.factory.execution.sink_effects.get_members(result.effect.effect_id)
    assert [member.prepared_disposition for member in members] == ["diverted"] * len(bad) + ["accepted"] * len(good)
    assert [refused.row_index for refused in sink._get_diversions()] == [0, 1, 2, 3]


def test_a_repeated_finalization_of_a_per_row_write_returns_the_recorded_result(
    setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The answer to a finalization can be lost after it was committed. The last
    # row's record names only that row, so a repeat must not expect the group.
    sink = _dataverse_sink(monkeypatch, _TracingDataverseClient())
    sink_id = register_test_node(setup.factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    request = _batch_request(setup, sink_id, [{"email": key, "name": key} for key in ("a", "b", "a", "c")])
    effects = setup.factory.execution.sink_effects
    finalize = effects.finalize
    repeated = []

    def twice(final: SinkEffectFinalizeRequest, *, coordination_token: CoordinationToken) -> SinkEffectFinalizationResult:
        winner = finalize(final, coordination_token=coordination_token)
        repeated.append(finalize(final, coordination_token=coordination_token) == winner)
        divergent = replace(final, evidence={**final.evidence, "classification": "other"})
        with pytest.raises(LandscapeRecordError, match="evidence differs from the returned attempt winner"):
            finalize(divergent, coordination_token=coordination_token)
        return winner

    monkeypatch.setattr(effects, "finalize", twice)
    SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    ).execute(request, sink)

    assert repeated == [True]


def test_rows_sharing_an_alternate_key_across_batches_are_written_in_order(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    # Across two effects of one run each member is fresh: the second upsert overwrites the first,
    # and both writes are recorded.
    client = _TracingDataverseClient()
    sink = _dataverse_sink(monkeypatch, client)
    sink_id = register_test_node(setup.factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    effects = setup.factory.execution.sink_effects
    coordinator = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
    )

    first = coordinator.execute(_batch_request(setup, sink_id, [{"email": _KEY, "name": "First Name"}]), sink)
    second = coordinator.execute(_batch_request(setup, sink_id, [{"email": _KEY, "name": "Second Name"}], first_index=1), sink)

    assert first.effect.effect_id != second.effect.effect_id
    assert first.effect.state is SinkEffectState.FINALIZED
    assert second.effect.state is SinkEffectState.FINALIZED
    assert client.calls == [("get", _KEY), ("upsert", _KEY), ("get", _KEY), ("upsert", _KEY)]
    assert client.patch_count_by_key == {_KEY: 2}
    assert client.records == {_KEY: {"emailaddress1": _KEY, "fullname": "Second Name"}}
    for result in (first, second):
        assert [
            (attempt.member_ordinal, attempt.state)
            for attempt in effects.get_attempts(result.effect.effect_id)
            if attempt.action is SinkEffectAttemptAction.COMMIT
        ] == [(0, SinkEffectAttemptState.RETURNED)]
