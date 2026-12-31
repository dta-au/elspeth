"""A local permit refusal is terminal, replayable and independent of elapsed time."""

from dataclasses import replace

import pytest

from elspeth.contracts import errors
from elspeth.contracts.call_data import HTTPCallError, HTTPDecodedBodyEvidence, LLMCallError
from elspeth.contracts.hashing import canonical_json, canonical_json_loads


def test_no_send_refusal_cannot_explain_a_partial_response() -> None:
    partial = HTTPDecodedBodyEvidence(body_b64="YQ==", decoded_size=1, complete=False, incomplete_reason="deadline_exceeded")
    with pytest.raises(ValueError, match="Incomplete decoded evidence"):
        replace(partial, incomplete_reason="limiter_wait_exceeded")


@pytest.mark.parametrize("error_type", [HTTPCallError, LLMCallError])
@pytest.mark.parametrize("cap", [0.25, 2.0])
def test_refusal_replays_without_a_provider_attempt(error_type: type[HTTPCallError | LLMCallError], cap: float) -> None:
    refusal = errors.LimiterWaitExceeded("service-x", cap)
    assert refusal.retryable is False
    assert refusal.status_code is None
    assert refusal.to_transform_error_reason() == {
        "reason": "limiter_wait_exceeded",
        "service": "service-x",
        "request_sent": False,
        "refusal_category": "rate_limiter",
        "wait_budget_seconds": cap,
        "error": str(refusal),
    }
    record = error_type.from_limiter_refusal(refusal)
    assert record.to_limiter_refusal().service == "service-x"
    wire = record.to_dict()
    assert wire["request_sent"] is False
    assert wire["type"] == "LimiterWaitExceeded"
    assert "limiter_wait_ms" not in wire
    assert "latency_ms" not in wire
    archived = canonical_json_loads(canonical_json(wire))
    assert isinstance(archived, dict)
    replay = errors.LimiterWaitExceeded.from_audit_dict(archived)
    assert replay.to_transform_error_reason() == refusal.to_transform_error_reason()


@pytest.mark.parametrize("error_type", [HTTPCallError, LLMCallError])
def test_only_complete_no_send_evidence_is_admitted(error_type: type[HTTPCallError | LLMCallError]) -> None:
    record = error_type.from_limiter_refusal(errors.LimiterWaitExceeded("api", 1.0))
    for key in record.to_dict():
        wire = record.to_dict()
        del wire[key]
        with pytest.raises(errors.AuditIntegrityError):
            errors.LimiterWaitExceeded.from_audit_dict(wire)
    for changed in (
        {"type": "TimeoutError"},
        {"message": "transient"},
        {"request_sent": True},
        {"request_sent": 0},
        {"wait_budget_seconds": True},
        {"wait_budget_seconds": 0},
        {"wait_budget_seconds": float("inf")},
        {"service": ""},
        {"service": "other"},
        {"refusal_category": "other"},
        {"limiter_wait_ms": 0.0},
        {"status_code": 429},
        {"retryable": True},
        {"provider_cost": 1.0},
    ):
        with pytest.raises(errors.AuditIntegrityError):
            errors.LimiterWaitExceeded.from_audit_dict(record.to_dict() | changed)
    with pytest.raises(ValueError):
        replace(record, request_sent=True)
    with pytest.raises(ValueError):
        replace(record, service=None)


def test_limiter_error_and_provider_outcomes_cannot_be_mixed() -> None:
    refusal = errors.LimiterWaitExceeded("api", 1.5)
    http = HTTPCallError.from_limiter_refusal(refusal)
    llm = LLMCallError.from_limiter_refusal(refusal)
    with pytest.raises(ValueError):
        replace(http, status_code=429)
    with pytest.raises(ValueError):
        replace(llm, retryable=True)
    with pytest.raises(ValueError):
        replace(llm, category="rate_limit")
    with pytest.raises(ValueError):
        HTTPCallError(type="HTTPPolicyError", message="limiter_wait_exceeded")
    with pytest.raises(ValueError):
        LLMCallError(type="LimiterWaitExceeded", message="partial", retryable=False)


@pytest.mark.parametrize("error_type", [HTTPCallError, LLMCallError])
def test_interrupted_wait_has_no_send_and_no_operator_cap(error_type: type[HTTPCallError | LLMCallError]) -> None:
    record = error_type.interrupted_before_send()
    wire = record.to_dict()
    assert wire["type"] == "InterruptedError"
    assert wire["message"] == "Limiter wait interrupted before dispatch"
    assert wire["request_sent"] is False
    assert "service" not in wire
    assert "refusal_category" not in wire
    assert "wait_budget_seconds" not in wire
    with pytest.raises(ValueError):
        record.to_limiter_refusal()
    with pytest.raises(ValueError):
        replace(record, service="x")
    with pytest.raises(ValueError):
        replace(record, type="TimeoutError")
    with pytest.raises(ValueError):
        replace(record, message="sent")
    if isinstance(record, LLMCallError):
        assert wire["retryable"] is False
        with pytest.raises(ValueError):
            replace(record, retryable=True)
    else:
        with pytest.raises(ValueError):
            replace(record, status_code=429)
