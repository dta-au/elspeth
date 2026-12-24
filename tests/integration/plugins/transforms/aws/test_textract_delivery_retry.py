"""Textract replay keeps worker success distinct from engine delivery."""

import json
import threading
from dataclasses import replace
from itertools import count

import pytest
import yaml
from sqlalchemy import delete, select, update
from tests.integration.plugins.transforms.aws.test_textract_document_analysis_pipeline import (
    _FakeS3SDK,
    _FakeTextractSDK,
    _settings_document,
)

from elspeth.cli_helpers import instantiate_plugins_from_config
from elspeth.config_loading import load_settings
from elspeth.contracts import CallStatus, NodeStateStatus, RunMode
from elspeth.contracts.errors import AuditIntegrityError, VerificationMismatchError
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import call_verifications_table, calls_table, runs_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.batch_adapter import RowWaiter, SharedBatchAdapter
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.aws.textract_document_analysis import AWSTextractDocumentAnalysis


def _delay_delivery(patch, *, retry):
    """Expire a single selected waiter only after its worker reached emit."""
    ordinal = 0 if retry else 1
    emitting, release = threading.Event(), threading.Event()
    emit, wait = SharedBatchAdapter.emit, RowWaiter.wait
    emitted, waits = [], count()

    def controlled_emit(self, token, result, state_id):
        emitted.append(result)
        if len(emitted) - 1 == ordinal:
            emitting.set()
            assert release.wait(10)
        emit(self, token, result, state_id)

    def controlled_wait(self, **kwargs):
        attempt = next(waits)
        if attempt != ordinal:
            if attempt > ordinal:
                # The first result now arrives with a retry for the same token waiting.
                release.set()
            result = wait(self, **kwargs)
            assert result is emitted[attempt]
            return result
        assert emitting.wait(10)
        try:
            return wait(self, **{**kwargs, "timeout": 0.0})
        finally:
            if not retry:
                release.set()

    patch.setattr(SharedBatchAdapter, "emit", controlled_emit)
    patch.setattr(RowWaiter, "wait", controlled_wait)


def _run_and_read_attempts(path, db, store, *, retry):
    settings = load_settings(path)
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

    def execute():
        return Orchestrator(db).run(pipeline, graph=graph, settings=settings, payload_store=store)

    if settings.run_mode == RunMode.VERIFY:
        # An on-time worker skips the retry or produces an additional sink row.
        if retry:
            with pytest.raises(AuditIntegrityError, match="4 unconsumed source calls"):
                execute()
        else:
            with pytest.raises(VerificationMismatchError, match="Verify sink output differs"):
                execute()
        with db.engine.connect() as connection:
            run_id, status = connection.execute(
                select(runs_table.c.run_id, runs_table.c.status).where(runs_table.c.run_mode == RunMode.VERIFY)
            ).one()
        assert status == "failed"
    else:
        result = execute()
        assert result.rows_succeeded == 1 and result.rows_failed == int(not retry)
        run_id = result.run_id
    read = RecorderFactory.read_only(db, payload_store=store)
    attempts = []
    for row in read.query.get_rows(run_id):
        (token,) = read.query.get_tokens(row.row_id)
        states = read.query.get_node_states_for_token(token.token_id)
        attempts.extend(sorted((s for s in states if s.node_id == graph.get_transform_id_map()[0]), key=lambda s: s.attempt))
    return run_id, attempts, [read.query.get_calls(state.state_id) for state in attempts]


@pytest.fixture(params=[False, True], ids=["cached-follower", "leader-then-retry"])
def delivery_pipeline(tmp_path, monkeypatch, request):
    retry = request.param
    path, _ = _settings_document(tmp_path)
    document = yaml.safe_load(path.read_text())
    document["concurrency"] = {"max_workers": 1}
    document["retry"] = {"max_attempts": 2 if retry else 1, "initial_delay_seconds": 0.01, "max_delay_seconds": 0.1}
    if not retry:
        with (tmp_path / "documents.csv").open("a") as source:
            source.write("documents,invoices/next.pdf\n")
    store = FilesystemPayloadStore(tmp_path / "payloads")

    def run(mode, source_run=None):
        if mode is not RunMode.LIVE:
            document.update(run_mode=mode.value, replay_from=source_run)
        path.write_text(yaml.safe_dump(document))
        s3, sdk = _FakeS3SDK(), _FakeTextractSDK()
        sdk._responses *= 2
        with monkeypatch.context() as patch:
            patch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_textract_sdk_client", lambda **kw: sdk)
            patch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client", lambda **kw: s3)
            if mode is RunMode.LIVE:
                _delay_delivery(patch, retry=retry)
            run_id, states, calls = _run_and_read_attempts(path, db, store, retry=retry)
        skip_retry = mode is RunMode.VERIFY and retry
        assert [s.attempt for s in states] == ([0] if skip_retry else [0, int(retry)])
        assert len({s.state_id for s in states}) == len(states)
        documents = 1 if retry else 2
        assert len({s.token_id for s in states}) == documents
        if mode is RunMode.REPLAY:
            assert not s3.head_bucket_requests and not sdk.start_requests and not sdk.get_requests
        else:
            assert len(s3.head_bucket_requests) == 1
            assert len(sdk.start_requests) == len(states) and len(sdk.get_requests) == 3 * len(states)
            assert len({request["ClientRequestToken"] for request in sdk.start_requests}) == documents
        leader = states[0]
        for state in states:
            if state.status == NodeStateStatus.COMPLETED:
                proof = json.loads(state.success_reason_json)["metadata"]["bucket_region_verification"]
                assert proof["flight_id"] == leader.state_id
                assert proof["cache_status"] == ("live" if state == leader else "cached")
        tokens = []
        for index, group in enumerate(calls):
            requests = [json.loads(store.retrieve(call.request_ref)) for call in group]
            expected = ["head_bucket_region"] if index == 0 else []
            expected += ["start_document_analysis"] + ["get_document_analysis"] * 3
            assert [request["operation"] for request in requests] == expected
            assert [call.status for call in group] == [CallStatus.SUCCESS] * len(expected)
            tokens.append(requests[-4]["client_request_token_fingerprint"])
        assert len(set(tokens)) == documents
        return run_id, states, [call for group in calls for call in group], set(tokens)

    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        yield run, retry, db


def test_replay_retains_delivery_timeout_and_local_flight(delivery_pipeline):
    run, retry, _db = delivery_pipeline
    previous_run = None
    previous_calls = []
    seen_states, seen_tokens = set(), set()
    for mode in (RunMode.LIVE, RunMode.REPLAY, RunMode.REPLAY):
        run_id, states, calls, tokens = run(mode, previous_run)
        leader, cached = states
        timed_out, delivered = (leader, cached) if retry else (cached, leader)
        assert timed_out.status == NodeStateStatus.FAILED
        assert delivered.status == NodeStateStatus.COMPLETED
        error = json.loads(timed_out.error_json)
        assert error["type"] == "BatchDeliveryTimeout"
        assert error["context"] == {
            "decision": "batch_delivery_timeout",
            "state_id": timed_out.state_id,
            "token_id": timed_out.token_id,
            "flight_id": leader.state_id,
            "role": "leader" if retry else "follower",
            "worker_status": "success",
        }
        if mode is RunMode.REPLAY:
            assert [call.source_call_id for call in calls] == previous_calls
        assert seen_states.isdisjoint(s.state_id for s in states)
        assert seen_tokens.isdisjoint(tokens)
        seen_states.update(s.state_id for s in states)
        seen_tokens.update(tokens)
        previous_run = run_id
        previous_calls = [call.call_id for call in calls]


def test_verify_observes_live_delivery_and_requires_all_source_calls(delivery_pipeline):
    run, retry, db = delivery_pipeline
    source, attempts, calls, source_tokens = run(RunMode.LIVE)
    assert attempts[0 if retry else 1].status == NodeStateStatus.FAILED
    _, states, current, current_tokens = run(RunMode.VERIFY, source)
    assert source_tokens.isdisjoint(current_tokens)
    assert [s.status for s in states] == [NodeStateStatus.COMPLETED] * (1 if retry else 2)
    expected = {now.call_id: old.call_id for now, old in zip(current, calls[:5] if retry else calls, strict=True)}
    with db.engine.connect() as connection:
        rows = connection.execute(select(call_verifications_table)).all()
    assert len(rows) == len(expected)
    assert {row.current_call_id: row.source_call_id for row in rows if row.is_match} == expected


@pytest.mark.parametrize("delivery_pipeline", [True], indirect=True)
def test_delivery_decision_must_be_in_the_failed_attempt_context(delivery_pipeline):
    run, _retry, _db = delivery_pipeline
    _, (failed, completed), _, _ = run(RunMode.LIVE)
    read = AWSTextractDocumentAnalysis._source_row
    assert read(failed).delivery_timed_out
    assert not read(completed).delivery_timed_out
    evidence = json.loads(failed.error_json)["context"]
    success = json.loads(completed.success_reason_json)
    success["metadata"]["decision"] = evidence["decision"]
    with pytest.raises(AuditIntegrityError):
        read(replace(completed, success_reason_json=json.dumps(success)))
    del success["metadata"]["decision"]
    success["metadata"]["bucket_region_verification"] = {**evidence, "state_id": completed.state_id, "role": "follower"}
    with pytest.raises(AuditIntegrityError):
        read(replace(completed, success_reason_json=json.dumps(success)))

    other = {"type": "VerifiedDocumentRetryableError", "exception": "submission interrupted"}
    ordinary = {**other, "context": {"flight_id": failed.state_id}}
    assert not read(replace(failed, error_json=json.dumps(ordinary))).delivery_timed_out
    for misplaced in (
        {**other, "bucket_region_verification": evidence},
        {**other, "bucket_region_verification": {"flight_id": failed.state_id, "worker_status": "success"}},
        {**ordinary, "decision": evidence["decision"]},
        {**ordinary, "worker_status": "success"},
        {**ordinary, "type": "TimeoutError"},
    ):
        with pytest.raises(AuditIntegrityError):
            read(replace(failed, error_json=json.dumps(misplaced)))


@pytest.mark.parametrize("delivery_pipeline", [True], indirect=True)
@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("no-final-poll", "published payloads for 1 calls which it does not record"),
        ("final-poll-at-the-other-attempt", "The recorded time limit does not agree with the recorded calls"),
        ("extra-poll", "1 unconsumed source calls"),
    ],
)
def test_replay_requires_exact_call_history_for_delivery_timeout(delivery_pipeline, damage, message):
    run, _retry, db = delivery_pipeline
    source, (failed, completed), calls, _ = run(RunMode.LIVE)
    final_poll = calls[4]
    assert final_poll.state_id == failed.state_id and final_poll.call_index == 4
    with db.engine.begin() as connection:
        if damage == "no-final-poll":
            assert connection.execute(delete(calls_table).where(calls_table.c.call_id == final_poll.call_id)).rowcount == 1
        elif damage == "final-poll-at-the-other-attempt":
            behind = max(call.call_index for call in calls if call.state_id == completed.state_id) + 1
            moved = update(calls_table).where(calls_table.c.call_id == final_poll.call_id)
            assert connection.execute(moved.values(state_id=completed.state_id, call_index=behind)).rowcount == 1
        else:
            # Rotate the initial IN_PROGRESS poll behind the two complete pages.
            # All payloads retain their original call ownership and publications.
            for poll, index in ((calls[2], 5), (calls[3], 2), (final_poll, 3), (calls[2], 4)):
                result = connection.execute(update(calls_table).where(calls_table.c.call_id == poll.call_id).values(call_index=index))
                assert result.rowcount == 1
    with pytest.raises(AuditIntegrityError, match=message):
        run(RunMode.REPLAY, source)


@pytest.mark.parametrize("delivery_pipeline", [True], indirect=True)
def test_replay_refuses_a_delivery_timeout_whose_worker_does_not_succeed(delivery_pipeline, monkeypatch):
    run, _retry, _db = delivery_pipeline
    source, _states, _calls, _ = run(RunMode.LIVE)

    def failed(*_args, **_kwargs):
        return TransformResult.error({"reason": "poll_timeout"}, retryable=False)

    monkeypatch.setattr(AWSTextractDocumentAnalysis, "_process_verified_document", failed)
    with pytest.raises(AuditIntegrityError, match="Replay delivery timeout requires a successful worker"):
        run(RunMode.REPLAY, source)
