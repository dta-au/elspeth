"""A failed source state cannot replay without an archived flight binding."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from elspeth.contracts.audit import NodeStateFailed
from elspeth.contracts.enums import NodeStateStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.plugins.transforms.aws.textract_document_analysis import AWSTextractDocumentAnalysis


def _failed_source(error: dict[str, object]) -> NodeStateFailed:
    now = datetime.now(UTC)
    return NodeStateFailed(
        state_id="source-state",
        token_id="source-token",
        node_id="source-node",
        step_index=1,
        attempt=0,
        claim_first_attempt=0,
        status=NodeStateStatus.FAILED,
        input_hash="input",
        started_at=now,
        completed_at=now,
        duration_ms=1.0,
        error_json=json.dumps(error),
    )


@pytest.mark.parametrize(
    "error",
    [
        {"exception": "waiter timed out", "exception_type": "TimeoutError"},
        {"exception": "waiter timed out", "exception_type": "TimeoutError", "context": {}},
    ],
)
def test_replay_refuses_failed_source_without_flight_binding(error: dict[str, object]) -> None:
    with pytest.raises(
        AuditIntegrityError, match=r"Source Textract (row lacks a recorded HeadBucket flight binding|flight binding is malformed)"
    ):
        AWSTextractDocumentAnalysis._source_row(_failed_source(error))


def test_failed_source_with_flight_binding_is_readable() -> None:
    source = _failed_source({"exception": "waiter timed out", "exception_type": "TimeoutError", "context": {"flight_id": "source-state"}})
    replay = AWSTextractDocumentAnalysis._source_row(source)
    assert replay.flight_id == "source-state"
    assert replay.poll_timed_out is False
    assert replay.delivery_timed_out is False


def _completed_delivery_timeout():
    return {
        "type": "BatchDeliveryTimeout",
        "exception": "Batch result delivery timed out after worker completion",
        "context": {
            "decision": "batch_delivery_timeout",
            "token_id": "source-token",
            "state_id": "source-state",
            "flight_id": "source-state",
            "role": "leader",
            "worker_status": "success",
        },
    }


@pytest.mark.parametrize(("role", "flight"), [("leader", "source-state"), ("follower", "source-leader")])
def test_source_delivery_timeout_requires_own_attempt_and_producing_flight(role, flight) -> None:
    error = _completed_delivery_timeout()
    error["context"].update(role=role, flight_id=flight)
    replay = AWSTextractDocumentAnalysis._source_row(_failed_source(error))
    assert replay.delivery_timed_out and not replay.poll_timed_out
    assert replay.flight_id == flight


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("type", "TimeoutError"),
        ("exception", "poll_timeout"),
        ("flight_id", "source-state"),
        ("context.worker_status", "error"),
        ("context.decision", "poll_timeout"),
        ("context.role", "follower"),
        ("context.flight_id", "other-leader"),
        ("context.flight_id", ""),
        ("context.token_id", "another-token"),
        ("context.state_id", "another-attempt"),
        ("context.extra", 1),
    ],
)
def test_replay_rejects_inconsistent_delivery_decision(path, value) -> None:
    error = _completed_delivery_timeout()
    if path.startswith("context."):
        error["context"][path.removeprefix("context.")] = value
    else:
        error[path] = value
    with pytest.raises(AuditIntegrityError):
        AWSTextractDocumentAnalysis._source_row(_failed_source(error))
