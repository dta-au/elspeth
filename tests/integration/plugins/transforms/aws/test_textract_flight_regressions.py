"""Textract retries and replay retain the producing HeadBucket flight."""

import json
import threading
import time

import pytest
import yaml
from botocore.exceptions import ClientError
from tests.integration.plugins.transforms.aws.test_textract_document_analysis_pipeline import (
    _FakeS3SDK,
    _FakeTextractSDK,
    _settings_document,
)

from elspeth.cli_helpers import instantiate_plugins_from_config
from elspeth.config_loading import load_settings
from elspeth.contracts import CallStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.batch_adapter import RowWaiter, SharedBatchAdapter
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config
from elspeth.plugins.transforms.aws.textract_document_analysis import AWSTextractDocumentAnalysis

_real_monotonic = time.monotonic


class _JumpingMonotonicClock:
    """The Textract plugin's monotonic clock in a test: real time plus the jumps the test makes."""

    def __init__(self) -> None:
        self._offset = 0.0

    def monotonic(self) -> float:
        return _real_monotonic() + self._offset

    def jump(self, seconds: float) -> None:
        self._offset += seconds


@pytest.mark.parametrize("stage", ["head", "start", "poll", "transport", "poll-transport"])
def test_real_retry_attempts_have_replayable_flight_bindings(tmp_path, monkeypatch, stage):
    settings_path, _ = _settings_document(tmp_path)
    document = yaml.safe_load(settings_path.read_text())
    document["retry"] = {"max_attempts": 2, "initial_delay_seconds": 0.01, "max_delay_seconds": 0.1}
    settings_path.write_text(yaml.safe_dump(document))
    poll_timeout_seconds = document["transforms"][0]["options"]["poll_timeout_seconds"]
    clock = _JumpingMonotonicClock()
    if stage == "poll":
        monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.time", clock)
    s3 = _FakeS3SDK()
    textract = _FakeTextractSDK()
    if stage == "head":
        target, method, original = s3, "head_bucket", s3.head_bucket
    elif stage in ("poll", "poll-transport"):
        target, method, original = textract, "get_document_analysis", textract.get_document_analysis
    else:
        target, method, original = textract, "start_document_analysis", textract.start_document_analysis
    attempts = []

    def fail_once(**kwargs):
        attempts.append(kwargs)
        if stage == "transport" and len(attempts) == 1:
            raise TimeoutError("submission timed out")
        if stage == "poll-transport" and len(attempts) == 1:
            raise ConnectionError("poll connection lost")
        if (stage == "poll" and len(textract.start_requests) == 1) or (stage != "poll" and len(attempts) == 1):
            if stage == "poll":
                # The first attempt's throttled poll outlasts its whole poll deadline, so the
                # plugin escalates to a row retry by the clock it reads, not by host load.
                clock.jump(poll_timeout_seconds)
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "transient"}, "ResponseMetadata": {"HTTPStatusCode": 503}}, method
            )
        return original(**kwargs)

    monkeypatch.setattr(target, method, fail_once)
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_textract_sdk_client", lambda **kwargs: textract)
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client", lambda **kwargs: s3)
    settings = load_settings(settings_path)
    bundle = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        coalesce_settings=list(settings.coalesce),
        queues=settings.queues,
    )
    pipeline = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
        sink_effect_modes=bundle.sink_effect_modes,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    store = FilesystemPayloadStore(tmp_path / "payloads")
    result = Orchestrator(db).run(pipeline, graph=graph, settings=settings, payload_store=store)
    assert result.rows_succeeded == 1
    assert len(attempts) >= 2 if stage in ("poll", "poll-transport") else len(attempts) == 2
    if stage == "poll-transport":
        first, second = textract.start_requests
        assert first["ClientRequestToken"] == second["ClientRequestToken"]
    read = RecorderFactory.read_only(db, payload_store=store)
    row = read.query.get_rows(result.run_id)[0]
    token = read.query.get_tokens(row.row_id)[0]
    node_id = graph.get_transform_id_map()[0]
    states = sorted((s for s in read.query.get_node_states_for_token(token.token_id) if s.node_id == node_id), key=lambda s: s.attempt)
    assert [s.attempt for s in states] == [0, 1]
    assert states[0].state_id != states[1].state_id
    failed_reason = json.loads(states[0].error_json)
    assert failed_reason.get("context", {}).get("flight_id") == states[0].state_id
    success_flight = AWSTextractDocumentAnalysis._source_row(states[1]).flight_id
    assert success_flight == states[1 if stage == "head" else 0].state_id
    assert AWSTextractDocumentAnalysis._source_row(states[0]).flight_id == states[0].state_id
    document["run_mode"] = "replay"
    document["replay_from"] = result.run_id
    document["concurrency"] = {"max_workers": 1}
    settings_path.write_text(yaml.safe_dump(document))
    replay_settings = load_settings(settings_path)
    replay_bundle = instantiate_plugins_from_config(replay_settings)
    replay_graph = ExecutionGraph.from_plugin_instances(
        sources=replay_bundle.sources,
        source_settings_map=replay_bundle.source_settings_map,
        transforms=replay_bundle.transforms,
        sinks=replay_bundle.sinks,
        aggregations=replay_bundle.aggregations,
        gates=list(replay_settings.gates),
        coalesce_settings=list(replay_settings.coalesce),
        queues=replay_settings.queues,
    )
    replay_pipeline = assemble_and_validate_pipeline_config(
        sources=replay_bundle.sources,
        transforms=replay_bundle.transforms,
        sinks=replay_bundle.sinks,
        aggregations=replay_bundle.aggregations,
        settings=replay_settings,
        graph=replay_graph,
        sink_effect_modes=replay_bundle.sink_effect_modes,
    )
    replay_result = Orchestrator(db).run(replay_pipeline, graph=replay_graph, settings=replay_settings, payload_store=store)
    assert replay_result.rows_succeeded == 1


@pytest.mark.parametrize("late", [False, True], ids=["on-time", "late"])
@pytest.mark.parametrize("malformed", [False, True], ids=["usable", "malformed"])
def test_replay_of_replay_has_local_flight_identity(tmp_path, monkeypatch, late, malformed):
    settings_path, _ = _settings_document(tmp_path)
    textract, s3 = _FakeTextractSDK(), _FakeS3SDK()
    clock = _JumpingMonotonicClock()
    deadline = yaml.safe_load(settings_path.read_text())["transforms"][0]["options"]["poll_timeout_seconds"]
    original = textract.get_document_analysis

    def poll_page(**kwargs):
        page = original(**kwargs)
        if "NextToken" in kwargs:
            if late:
                clock.jump(deadline)
            if malformed:
                return {key: value for key, value in page.items() if key != "Blocks"}
        return page

    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.time", clock)
    monkeypatch.setattr(textract, "get_document_analysis", poll_page)
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_textract_sdk_client", lambda **kwargs: textract)
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client", lambda **kwargs: s3)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    store = FilesystemPayloadStore(tmp_path / "payloads")
    previous = None
    for _generation in range(3):
        document = yaml.safe_load(settings_path.read_text())
        document["concurrency"] = {"max_workers": 1}
        if previous is not None:
            document["run_mode"] = "replay"
            document["replay_from"] = previous
        settings_path.write_text(yaml.safe_dump(document))
        settings = load_settings(settings_path)
        bundle = instantiate_plugins_from_config(settings)
        graph = ExecutionGraph.from_plugin_instances(
            sources=bundle.sources,
            source_settings_map=bundle.source_settings_map,
            transforms=bundle.transforms,
            sinks=bundle.sinks,
            aggregations=bundle.aggregations,
            gates=list(settings.gates),
            coalesce_settings=list(settings.coalesce),
            queues=settings.queues,
        )
        pipeline = assemble_and_validate_pipeline_config(
            sources=bundle.sources,
            transforms=bundle.transforms,
            sinks=bundle.sinks,
            aggregations=bundle.aggregations,
            settings=settings,
            graph=graph,
            sink_effect_modes=bundle.sink_effect_modes,
        )
        result = Orchestrator(db).run(pipeline, graph=graph, settings=settings, payload_store=store)
        assert len(textract.get_requests) == 3
        previous = result.run_id
        read = RecorderFactory.read_only(db, payload_store=store)
        row = read.query.get_rows(result.run_id)[0]
        token = read.query.get_tokens(row.row_id)[0]
        node_id = graph.get_transform_id_map()[0]
        state = next(s for s in read.query.get_node_states_for_token(token.token_id) if s.node_id == node_id)
        calls = sorted(read.query.get_calls_for_states([state.state_id]), key=lambda call: call.call_index)
        assert [call.status for call in calls] == [CallStatus.SUCCESS] * 4 + [CallStatus.ERROR if malformed else CallStatus.SUCCESS]
        if late or malformed:
            assert result.rows_failed == 1
            reason = json.loads(state.error_json)
            assert reason["reason"] == ("poll_timeout" if late else "malformed_response")
            assert reason["bucket_region_verification"]["flight_id"] == state.state_id
        else:
            assert result.rows_succeeded == 1
            reason = json.loads(state.success_reason_json)
            assert reason["metadata"]["bucket_region_verification"]["flight_id"] == state.state_id


def _verified_failure_pipeline(tmp_path, monkeypatch, textract):
    settings_path, _ = _settings_document(tmp_path)
    document = yaml.safe_load(settings_path.read_text())
    document["concurrency"] = {"max_workers": 1}
    document["retry"] = {"max_attempts": 1}
    s3 = _FakeS3SDK()
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_textract_sdk_client", lambda **kwargs: textract)
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client", lambda **kwargs: s3)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    store = FilesystemPayloadStore(tmp_path / "payloads")
    read = RecorderFactory.read_only(db, payload_store=store)
    call_ids: dict[str, list[str]] = {}

    def run(source=None):
        if source is not None:
            document.update(run_mode="replay", replay_from=source)
        settings_path.write_text(yaml.safe_dump(document))
        settings = load_settings(settings_path)
        bundle = instantiate_plugins_from_config(settings)
        graph = ExecutionGraph.from_plugin_instances(
            sources=bundle.sources,
            source_settings_map=bundle.source_settings_map,
            transforms=bundle.transforms,
            sinks=bundle.sinks,
            aggregations=bundle.aggregations,
            gates=list(settings.gates),
            coalesce_settings=list(settings.coalesce),
            queues=settings.queues,
        )
        pipeline = assemble_and_validate_pipeline_config(
            sources=bundle.sources,
            transforms=bundle.transforms,
            sinks=bundle.sinks,
            aggregations=bundle.aggregations,
            settings=settings,
            graph=graph,
            sink_effect_modes=bundle.sink_effect_modes,
        )
        result = Orchestrator(db).run(pipeline, graph=graph, settings=settings, payload_store=store)
        assert result.rows_failed == 1
        (row,) = read.query.get_rows(result.run_id)
        (token,) = read.query.get_tokens(row.row_id)
        (state,) = [s for s in read.query.get_node_states_for_token(token.token_id) if s.node_id == graph.get_transform_id_map()[0]]
        calls = sorted(read.query.get_calls_for_states([state.state_id]), key=lambda call: call.call_index)
        if source is not None:
            assert [call.source_call_id for call in calls] == call_ids[source]
        call_ids[result.run_id] = [call.call_id for call in calls]
        return result.run_id, state, [call.status for call in calls]

    return run, s3


@pytest.mark.parametrize("stage", ["denied", "timeout", "connection"])
def test_verified_transport_failure_replays_the_original_outcome(tmp_path, monkeypatch, stage):
    textract = _FakeTextractSDK()
    run, s3 = _verified_failure_pipeline(tmp_path, monkeypatch, textract)

    def refuse(**kwargs):
        if stage == "connection":
            textract.get_requests.append(kwargs)
            raise ConnectionError("private transport detail")
        textract.start_requests.append(kwargs)
        if stage == "timeout":
            raise TimeoutError("private transport detail")
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "StartDocumentAnalysis"
        )

    monkeypatch.setattr(textract, "get_document_analysis" if stage == "connection" else "start_document_analysis", refuse)
    source, original, source_calls = run()
    replay, reproduced, replay_calls = run(source)
    assert replay != source and original.state_id != reproduced.state_id
    assert len(s3.head_bucket_requests) == len(textract.start_requests) == 1
    assert len(textract.get_requests) == (1 if stage == "connection" else 0)
    assert source_calls == replay_calls == [CallStatus.SUCCESS] * (2 if stage == "connection" else 1) + [CallStatus.ERROR]
    for state in (original, reproduced):
        assert AWSTextractDocumentAnalysis._source_row(state).flight_id == state.state_id
        reason = json.loads(state.error_json)
        if stage == "denied":
            assert reason["reason"] == "submit_failed"
        else:
            assert reason["type"] == "VerifiedDocumentRetryableError"
            assert "private transport detail" not in state.error_json


@pytest.mark.parametrize("published", [True, False], ids=["ordered-release", "before-completion-receipt"])
def test_replay_preserves_timeout_after_verified_worker_success(tmp_path, monkeypatch, published):
    """The late worker's successful calls cannot override its waiter's failed decision."""
    textract = _FakeTextractSDK()
    run, s3 = _verified_failure_pipeline(tmp_path, monkeypatch, textract)
    releasing = threading.Event()
    expired = threading.Event()
    emit = SharedBatchAdapter.emit
    publish = SharedBatchAdapter.record_completed_success
    wait = RowWaiter.wait

    def hold_release(self, token, result, state_id):
        releasing.set()
        assert expired.wait(10)
        emit(self, token, result, state_id)

    def hold_completion(self, **kwargs):
        releasing.set()
        assert expired.wait(10)
        publish(self, **kwargs)

    def expire_waiter(self, **kwargs):
        assert releasing.wait(10)
        kwargs["timeout"] = 0.0
        try:
            return wait(self, **kwargs)
        finally:
            expired.set()

    with monkeypatch.context() as source_patch:
        if published:
            source_patch.setattr(SharedBatchAdapter, "emit", hold_release)
        else:
            source_patch.setattr(SharedBatchAdapter, "record_completed_success", hold_completion)
        source_patch.setattr(RowWaiter, "wait", expire_waiter)
        source, state, calls = run()
    assert calls == [CallStatus.SUCCESS] * 5
    if not published:
        # Even a complete call list cannot prove that the worker had
        # returned a successful result at the time of the engine decision.
        reason = json.loads(state.error_json)
        assert reason["type"] == "TimeoutError" and "context" not in reason
        with pytest.raises(AuditIntegrityError, match="Source Textract row lacks a recorded HeadBucket flight binding"):
            run(source)
        assert len(s3.head_bucket_requests) == len(textract.start_requests) == 1
        assert len(textract.get_requests) == 3
        return
    replay, reproduced, replay_calls = run(source)
    repeated, reproduced_again, repeated_calls = run(replay)
    assert len({source, replay, repeated}) == 3
    assert len({state.state_id, reproduced.state_id, reproduced_again.state_id}) == 3
    assert calls == replay_calls == repeated_calls
    for attempt in (state, reproduced, reproduced_again):
        reason = json.loads(attempt.error_json)
        assert reason["type"] == "BatchDeliveryTimeout"
        assert reason["context"] == {
            "decision": "batch_delivery_timeout",
            "token_id": attempt.token_id,
            "state_id": attempt.state_id,
            "flight_id": attempt.state_id,
            "role": "leader",
            "worker_status": "success",
        }
    assert len(s3.head_bucket_requests) == len(textract.start_requests) == 1
    assert len(textract.get_requests) == 3
