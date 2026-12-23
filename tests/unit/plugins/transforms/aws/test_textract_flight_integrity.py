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
from elspeth.plugins.transforms.aws.textract_bucket_region import BucketRegionCoordinator, HeadBucketClient


class _SourceStateSession:
    """Replay session that answers only the source-state lookup."""

    def __init__(self, source: NodeState) -> None:
        self._source = source
        self.lookups: list[str] = []

    def source_node_state(self, *, current_state_id: str) -> NodeState:
        self.lookups.append(current_state_id)
        return self._source


def _replay_outcome(raw: str, *, led: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[object, Mock, _SourceStateSession]:
    now = datetime.now(UTC)
    source = NodeStateCompleted(
        state_id="source-state",
        token_id="source-token",
        node_id="node-1",
        step_index=1,
        attempt=0,
        claim_first_attempt=0,
        status=NodeStateStatus.COMPLETED,
        input_hash="input",
        output_hash="output",
        started_at=now,
        completed_at=now,
        duration_ms=1.0,
        success_reason_json=raw,
    )
    session = _SourceStateSession(source)
    head = Mock(spec=HeadBucketClient)
    head.source_made_head_bucket_call.return_value = led
    transform = _async_transform(_FakeAsyncClient(pages=[]), coordinator=BucketRegionCoordinator())
    transform._run_mode = RunMode.REPLAY
    monkeypatch.setattr(transform, "_head_bucket_client", lambda **kwargs: head)
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.S3_HEAD_BUCKET_SDK_ALLOWANCE_SECONDS", 0.05)
    ctx = make_context(run_id="run-1")
    ctx.call_mode_session = session
    outcome: object = None
    try:
        outcome = transform._process_single_with_state(_row(), "state-1", ctx=ctx, token_id="token-1")
    except Exception as exc:
        outcome = exc
    return outcome, head, session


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
    # A record made before the fix carries the verification without a flight id.
    evidence: dict[str, object] = {"cache_status": "live" if led else "cached"}
    if binding is not None:
        evidence["flight_id"] = binding
    reason = {"action": "enriched", "metadata": {"bucket_region_verification": evidence}}
    outcome, head, session = _replay_outcome(json.dumps(reason), led=led, monkeypatch=monkeypatch)
    assert isinstance(outcome, AuditIntegrityError)
    assert str(outcome) == message
    head.verify_bucket_region.assert_not_called()
    assert session.lookups == ["state-1"]


@pytest.mark.parametrize(
    "raw,message",
    [
        pytest.param(
            json.dumps({"metadata": {"bucket_region_verification": {"flight_id": "source-state"}}, "flight_id": "another-state"}),
            "Source Textract flight bindings disagree",
            id="conflicting-bindings",
        ),
        pytest.param(
            json.dumps({"metadata": {"bucket_region_verification": {"flight_id": ""}}, "flight_id": "source-state"}),
            "Source Textract flight binding is malformed",
            id="malformed-binding",
        ),
        pytest.param(
            json.dumps({"metadata": {"bucket_region_verification": {"cache_status": "cached"}}, "flight_id": "source-state"}),
            "Source Textract flight binding is malformed",
            id="unbound-verification-beside-binding",
        ),
        pytest.param(
            json.dumps({"reason": "bucket_region_unverified", "bucket_region_verification": {"cache_status": "live"}}),
            "Source Textract row lacks a recorded HeadBucket flight binding",
            id="legacy-returned-error",
        ),
        pytest.param(
            json.dumps({"exception": "x", "exception_type": "X", "context": "not-a-mapping"}),
            "Source Textract flight binding is malformed",
            id="malformed-context",
        ),
        pytest.param(
            json.dumps({"metadata": None, "flight_id": "source-state"}),
            "Source Textract flight binding is malformed",
            id="malformed-metadata",
        ),
        pytest.param(
            json.dumps({"bucket_region_verification": None, "flight_id": "source-state"}),
            "Source Textract flight binding is malformed",
            id="malformed-verification",
        ),
        pytest.param(
            '{"flight_id":"source-state","flight_id":"another-state"}',
            "Source Textract flight binding is malformed",
            id="duplicate-flight-id",
        ),
        pytest.param(
            '{"flight_id":"source-state","other":NaN}',
            "Source Textract flight binding is malformed",
            id="non-finite-json",
        ),
    ],
)
def test_replay_refuses_ambiguous_or_malformed_source_bindings(raw, message, monkeypatch):
    outcome, head, session = _replay_outcome(raw, led=False, monkeypatch=monkeypatch)
    assert isinstance(outcome, AuditIntegrityError)
    assert str(outcome) == message
    head.verify_bucket_region.assert_not_called()
    assert session.lookups == ["state-1"]


def test_replay_accepts_agreeing_source_bindings(monkeypatch):
    raw = json.dumps({"metadata": {"bucket_region_verification": {"flight_id": "source-state"}}, "flight_id": "source-state"})
    outcome, _, _ = _replay_outcome(raw, led=False, monkeypatch=monkeypatch)
    reader_refusals = {
        "Source Textract row lacks a recorded HeadBucket flight binding",
        "Source Textract flight binding is malformed",
        "Source Textract flight bindings disagree",
    }
    assert not (isinstance(outcome, AuditIntegrityError) and str(outcome) in reader_refusals)
