"""Exercise the AWS SDK boundary against a durable Landscape."""

import json
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from tests.e2e.recovery.harness import spawn_database_process_with_pause
from tests.fixtures.landscape import (
    expire_lease,
    leader_coordination_token,
    leader_token_for,
    make_factory,
    member_token_for,
    register_test_worker,
)
from tests.fixtures.payload_members import _claimed_item, _writers
from tests.unit.core.landscape.test_call_recording import _claim_state, _setup
from tests.unit.plugins.transforms.aws import test_guardrails_client as guard
from tests.unit.plugins.transforms.aws import test_textract_bucket_region as bucket
from tests.unit.plugins.transforms.aws import test_textract_client as doc
from tests.unit.plugins.transforms.aws import test_textract_inline_client as inline
from tests.unit.plugins.transforms.aws.test_sdk_attempts import aws_endpoint, build_sdk

from elspeth.contracts import RunMode
from elspeth.contracts.audit import NodeAttempt
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.row_data import CallDataState
from elspeth.core.landscape import LandscapeDB
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.transforms.aws.guardrails_client import GuardrailServiceError
from elspeth.plugins.transforms.aws.replay_sdk import DeferredAWSClient

_OPERATIONS = pytest.mark.parametrize(
    "operation,effect",
    [
        ("start_document_analysis", "paid"),
        ("get_document_analysis", "reads"),
        ("analyze_document", "paid"),
        ("apply_guardrail", "paid"),
        ("head_bucket", "reads"),
    ],
)


def _prepare(db, operation, receive, *, existing=False, deferred=False, limiter=None):
    factory = make_factory(db) if existing else _setup(db=db)[1]
    if existing:
        register_test_worker(db, run_id="run-1", worker_id="sender")
        member = member_token_for(db.engine, run_id="run-1", worker_id="sender")
    else:
        member = leader_coordination_token(factory, "run-1").membership
    item = _claim_state(factory, "state-1", member_token=member)
    return factory, _sender(factory, member, item, operation, receive, deferred=deferred, limiter=limiter)


def _sender(factory, member, item, operation, receive, *, deferred=False, limiter=None):
    sdk = DeferredAWSClient(receive) if deferred else Mock(spec_set=[operation], **{operation + ".side_effect": receive})
    if operation == "analyze_document":
        client = inline._client(sdk)[0]
    elif operation == "apply_guardrail":
        client = guard._client(sdk, guard.FakeExecution(), [])
    elif operation == "head_bucket":
        client = bucket._client(None)[0]
        client._sdk_client = sdk
    else:
        client = doc._client(sdk)[0]
    client._execution = factory.execution
    client._run_id = member.run_id
    client._member_token = member
    client._work_item = item
    if limiter is not None:
        client._limiter = limiter

    def send():
        if operation == "start_document_analysis":
            return doc._start(client)
        if operation == "get_document_analysis":
            return client.get_document_analysis(poll=doc.make_poll(), job_id="job-1", next_token=None)
        if operation == "analyze_document":
            return inline._analyze(client)
        if operation == "apply_guardrail":
            return client.apply_guardrail(text="text", source="INPUT", required_filters=guard.PROMPT_FILTERS)
        return client.verify_bucket_region("documents")

    return send


def _stop(db, pause, operation, binding, member, item):
    store = member_payload_store(db, binding=binding, member_token=member)
    factory = make_factory(db, payload_store=store)
    send = _sender(factory, member, item, operation, lambda **kwargs: pause())
    send()


def _stop_during_repeat(db, pause, operation, binding, member, item):
    arrivals = []

    def acquire():
        if arrivals:
            assert arrivals == ["arrival"]
            pause()

    with aws_endpoint(["InternalServerError"], arrivals), closing(build_sdk("submit")) as sdk:
        store = member_payload_store(db, binding=binding, member_token=member)
        factory = make_factory(db, payload_store=store)
        send = _sender(factory, member, item, operation, sdk.start_document_analysis, limiter=SimpleNamespace(acquire=acquire))
        send()


@pytest.mark.timing_sensitive
def test_killed_retry_wait_is_required_until_a_new_claim_begins(tmp_path):
    _check_killed_send(tmp_path, "start_document_analysis", "paid", _stop_during_repeat)


@_OPERATIONS
def test_killed_send_is_named_on_resume(tmp_path, operation, effect):
    _check_killed_send(tmp_path, operation, effect, _stop)


def _check_killed_send(tmp_path, operation, effect, stop):
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    with LandscapeDB.from_url(url) as db:
        store, writer, member = _writers(db, tmp_path)
        item = _claimed_item(store, member)
        factory = make_factory(db, payload_store=writer)
        factory.execution.begin_node_state(
            item.token_id,
            item.node_id,
            item.step_index,
            factory.scheduler.deserialize_row_payload(item.row_payload_json).to_dict(),
            member_token=member,
            state_id="state-1",
        )
    args = (operation, store.binding, member, item)
    with spawn_database_process_with_pause(database_url=url, seam=operation, action=stop, action_args=args) as child:
        child.wait_until_ready(timeout=45)
        child.kill()
        assert child.wait_for_exit(timeout=20).was_killed
    with LandscapeDB.from_url(url, create_tables=False) as db:
        run_id = member.run_id
        reader = make_factory(db, payload_store=DiagnosticPayloadStore(db, store.binding.root, run_id=run_id))
        (opened,) = reader.query.get_calls("state-1")
        assert (opened.status.value, opened.effect_class.value, opened.settled_at) == ("sent", effect, None)
        assert opened.request_ref == opened.request_hash and opened.response_ref is None
        assert reader.execution.get_call_request_data(opened.call_id).state is CallDataState.AVAILABLE
        leader = leader_token_for(db, run_id)

        def replay():
            return AuditedCallModeSession(
                reader, current_run_id=run_id, source_run_id=run_id, mode=RunMode.REPLAY, coordination_token=leader
            )

        assert opened.call_id not in reader.execution.superseded_call_ids(run_id=run_id)
        with pytest.raises(AuditIntegrityError):
            replay()
        resumed = RunPayloadStore.resume(db, binding=store.binding, token=leader, dependencies=store.dependencies)
        factory = make_factory(db, payload_store=resumed)
        expire_lease(db.engine, item.work_item_id)
        assert factory.scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=0) == 1
        claimed = factory.scheduler.claim_ready(member_token=leader.membership, lease_owner=leader.worker_id, lease_seconds=60)
        assert claimed and claimed.attempt == 2 and claimed.lease_owner != item.lease_owner
        repeat = factory.execution.begin_node_state(
            claimed.token_id,
            claimed.node_id,
            claimed.step_index,
            factory.scheduler.deserialize_row_payload(claimed.row_payload_json).to_dict(),
            member_token=leader.membership,
            attempt=NodeAttempt.begins_claim(1),
        )
        assert json.loads(repeat.context_before_json) == {"repeat_call_ids": [opened.call_id]}
        assert factory.query.get_calls("state-1") == [opened]
        assert opened.call_id in reader.execution.superseded_call_ids(run_id=run_id)
        replay().assert_complete()


def _answer(operation):
    return {
        "analyze_document": inline._analyze_response(),
        "start_document_analysis": {"JobId": "job-1"},
        "get_document_analysis": {"JobStatus": "IN_PROGRESS"},
        "apply_guardrail": guard.response(),
        "head_bucket": {"BucketRegion": "ap-southeast-2"},
    }[operation] | {"ResponseMetadata": doc._metadata(retries=2)}


@_OPERATIONS
@pytest.mark.parametrize("failure", [False, True])
def test_sdk_attempts_share_a_single_record(tmp_path, operation, effect, failure):
    opened = []

    def receive(**kwargs):
        opened.extend(factory.query.get_calls("state-1"))
        if failure:
            raise ClientError(
                {"Error": {"Code": "ThrottlingException"}, "ResponseMetadata": {"RetryAttempts": 2, "HTTPStatusCode": 429}}, operation
            )
        return _answer(operation)

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory, send = _prepare(db, operation, receive)
        with (
            pytest.raises((doc.TextractServiceError, GuardrailServiceError, bucket.BucketRegionUnverifiedError))
            if failure
            else nullcontext()
        ):
            send()
        (call,) = factory.query.get_calls("state-1")
        assert call.status.value == ("error" if failure else "success")
        assert call.effect_class.value == effect and call.settled_at
        assert json.loads(factory.payload_store.retrieve(call.response_ref))["attempts"] == 3
        assert [(c.call_id, c.status.value, c.request_hash) for c in opened] == [(call.call_id, "sent", call.request_hash)]


@pytest.mark.parametrize(
    "operation,field",
    [
        ("start_document_analysis", "RequestId"),
        ("analyze_document", "RequestId"),
        ("get_document_analysis", "RequestId"),
        ("head_bucket", "BucketRegion"),
        ("head_bucket", "HTTPHeaders"),
    ],
)
def test_rejected_answer_retains_sdk_attempts(tmp_path, operation, field):
    response = _answer(operation)
    container = response if field == "BucketRegion" else response["ResponseMetadata"]
    container[field] = 123
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory, send = _prepare(db, operation, lambda **kwargs: response)
        with pytest.raises((doc.TextractResponseError, bucket.BucketRegionUnverifiedError)):
            send()
        (call,) = factory.query.get_calls("state-1")
        assert call.status.value == "error"
        assert json.loads(factory.payload_store.retrieve(call.response_ref))["attempts"] == 3


@_OPERATIONS
def test_client_setup_precedes_dispatch(tmp_path, operation, effect):
    def refuse():
        assert factory.query.get_calls("state-1") == []
        raise NoCredentialsError

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory, send = _prepare(db, operation, refuse, deferred=True)
        with pytest.raises((doc.TextractServiceError, GuardrailServiceError, bucket.BucketRegionUnverifiedError)):
            send()
        (call,) = factory.query.get_calls("state-1")
        assert (call.status.value, call.effect_class.value) == ("error", effect)
