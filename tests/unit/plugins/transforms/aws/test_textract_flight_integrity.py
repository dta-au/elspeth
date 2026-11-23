"""Replay refuses absent or mismatched source flight bindings."""

import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms.aws.test_aws_review_textract import _async_transform, _FakeAsyncClient, _row

from elspeth.contracts.audit import NodeState, NodeStateCompleted
from elspeth.contracts.enums import NodeStateStatus, RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.plugins.transforms.aws.textract_bucket_region import HeadBucketClient


class _SourceStateSession:
    """Replay session that answers only the source-state lookup."""

    def __init__(self, source: NodeState) -> None:
        self._source = source
        self.lookups: list[str] = []

    def source_node_state(self, *, current_state_id: str) -> NodeState:
        self.lookups.append(current_state_id)
        return self._source


@pytest.mark.parametrize(
    "binding,led,message",
    [
        pytest.param(None, False, "Source Textract row lacks a recorded HeadBucket flight binding", id="legacy-follower"),
        pytest.param(None, True, "Source Textract row lacks a recorded HeadBucket flight binding", id="legacy-leader"),
        pytest.param(
            "another-state", True, "Replay HeadBucket leader flight binding differs from its source state", id="mismatched-leader"
        ),
    ],
)
def test_legacy_follower_and_mismatched_leader_refuse_before_call(binding, led, message, monkeypatch):
    now = datetime.now(UTC)
    evidence = {"cache_status": "live" if led else "cached"}
    if binding is not None:
        evidence["flight_id"] = binding
    source = NodeStateCompleted(
        state_id="source-state",
        token_id="source-token",
        node_id="node-1",
        step_index=1,
        attempt=0,
        status=NodeStateStatus.COMPLETED,
        input_hash="input",
        output_hash="output",
        started_at=now,
        completed_at=now,
        duration_ms=1.0,
        success_reason_json=json.dumps({"action": "enriched", "metadata": {"bucket_region_verification": evidence}}),
    )
    session = _SourceStateSession(source)
    head = Mock(spec=HeadBucketClient)
    head.source_made_head_bucket_call.return_value = led
    transform = _async_transform(_FakeAsyncClient(pages=[]))
    transform._run_mode = RunMode.REPLAY
    monkeypatch.setattr(transform, "_head_bucket_client", lambda **kwargs: head)
    # A follower with no leader outcome waits this long before failing closed;
    # the refusals under test happen before any wait.
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.S3_HEAD_BUCKET_SDK_ALLOWANCE_SECONDS", 0.05)
    ctx = make_context(run_id="run-1")
    ctx.call_mode_session = session
    with pytest.raises(AuditIntegrityError, match=message):
        try:
            transform._process_single_with_state(_row(), "state-1", ctx=ctx, token_id="token-1")
        finally:
            head.verify_bucket_region.assert_not_called()
    assert session.lookups == ["state-1"]
