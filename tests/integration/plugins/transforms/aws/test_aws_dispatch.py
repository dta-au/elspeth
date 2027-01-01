"""Exercise the AWS SDK boundary against a durable Landscape."""

import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from sqlalchemy import select
from tests.e2e.recovery.harness import spawn_database_process_with_pause
from tests.fixtures.landscape import expire_lease, leader_coordination_token, make_factory, member_token_for, register_test_worker
from tests.unit.core.landscape.test_call_recording import _claim_state, _setup
from tests.unit.plugins.transforms.aws import test_guardrails_client as guard
from tests.unit.plugins.transforms.aws import test_textract_bucket_region as bucket
from tests.unit.plugins.transforms.aws import test_textract_client as doc
from tests.unit.plugins.transforms.aws import test_textract_inline_client as inline

from elspeth.contracts.audit import NodeAttempt
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import token_work_items_table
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


def _prepare(db, operation, receive, *, existing=False, deferred=False):
    factory = make_factory(db) if existing else _setup(db=db)[1]
    if existing:
        register_test_worker(db, run_id="run-1", worker_id="sender")
        member = member_token_for(db.engine, run_id="run-1", worker_id="sender")
    else:
        member = leader_coordination_token(factory, "run-1").membership
    item = _claim_state(factory, "state-1", member_token=member)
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
    client._member_token = member
    client._work_item = item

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

    return factory, send


def _stop(db, pause, operation):
    _, send = _prepare(db, operation, lambda **kwargs: pause(), existing=True)
    send()


@_OPERATIONS
def test_killed_send_is_named_on_resume(tmp_path, operation, effect):
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    with LandscapeDB.from_url(url) as db:
        _setup(db=db)
    with spawn_database_process_with_pause(database_url=url, seam=operation, action=_stop, action_args=(operation,)) as child:
        child.wait_until_ready(timeout=45)
        child.kill()
        assert child.wait_for_exit(timeout=20).was_killed
    with LandscapeDB.from_url(url, create_tables=False) as db:
        factory = make_factory(db)
        (opened,) = factory.query.get_calls("state-1")
        assert (opened.status.value, opened.effect_class.value, opened.settled_at) == ("sent", effect, None)
        assert opened.request_ref == opened.request_hash and opened.response_ref is None

        with db.read_only_connection() as conn:
            work_id = conn.execute(select(token_work_items_table.c.work_item_id)).scalar_one()
        leader = leader_coordination_token(factory, "run-1")
        expire_lease(db.engine, work_id)
        assert factory.scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=0) == 1
        register_test_worker(db, run_id="run-1", worker_id="next")
        follower = member_token_for(db.engine, worker_id="next", run_id="run-1")
        claimed = factory.scheduler.claim_ready(member_token=follower, lease_owner="next", lease_seconds=60)
        assert claimed and claimed.attempt == 2
        repeat = factory.execution.begin_node_state(
            "tok-1", "transform-1", 0, {}, member_token=follower, attempt=NodeAttempt.begins_claim(1)
        )
        assert json.loads(repeat.context_before_json) == {"repeat_call_ids": [opened.call_id]}
        assert factory.query.get_calls("state-1") == [opened]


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
