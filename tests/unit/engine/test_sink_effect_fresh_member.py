"""Initial publication and recovery through the member-effect coordinator."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing

import pytest

from elspeth.contracts import NodeType, TerminalOutcome, TerminalPath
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
    SinkEffectMemberCandidate,
    SinkEffectPipelineMembersInput,
    SinkEffectState,
)
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionRequest,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectUnknownError,
)
from elspeth.plugins.infrastructure.clients.dataverse import DataversePageResponse
from elspeth.plugins.sinks.dataverse import DataverseSink
from elspeth.plugins.sinks.power_automate import PowerAutomateSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, make_landscape_db, make_recorder_with_run, register_test_node
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_request
from tests.unit.plugins.sinks import test_dataverse_sink as dataverse
from tests.unit.plugins.sinks import test_power_automate_sink as power_automate

_KEY = "a@example.com"
_ROW = {"email": _KEY, "name": "New Name"}
_EXPECTED_RECORD = {"emailaddress1": _KEY, "fullname": "New Name"}


@pytest.fixture
def setup() -> Iterator[RecorderSetup]:
    with closing(make_landscape_db()) as db:
        yield make_recorder_with_run(db=db)


def _request(setup: RecorderSetup, sink_name: str, row: dict[str, object]) -> SinkEffectExecutionRequest:
    factory = setup.factory
    sink_id = register_test_node(factory.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink_name)
    _, token = factory.data_flow.create_row_with_token(
        source_node_id=setup.source_node_id,
        row_index=0,
        data=row,
        source_row_index=0,
        ingest_sequence=0,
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
        reservation=_pipeline_request(setup.run_id, sink_id, members),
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

    def get_page(self, url: str, *, annotations: tuple[str, ...] = ()) -> DataversePageResponse:
        self.calls.append(("get", self._key(url)))
        return super().get_page(url, annotations=annotations)

    def upsert(self, url: str, body: dict[str, object]) -> DataversePageResponse:
        self.calls.append(("upsert", self._key(url)))
        return super().upsert(url, body)


def _dataverse_sink(monkeypatch: pytest.MonkeyPatch, client: _TracingDataverseClient) -> DataverseSink:
    sink = inject_write_failure(DataverseSink(dataverse._config()))
    monkeypatch.setattr(sink, "_client", client)
    return sink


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
