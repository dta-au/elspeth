"""Generation rejection evidence across the transform audit boundaries."""

from __future__ import annotations

import json
from typing import cast

import pytest

from elspeth.contracts.errors import RejectedAttempt, TransformErrorReason
from elspeth.contracts.generation import MalformedGenerationError
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_payload_for_audit, scrub_transform_error_reason
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.config import RetrySettings
from elspeth.core.landscape.execution.node_states import serialize_completion_metadata
from elspeth.plugins.transforms.llm.provider import LLMQueryResult
from tests.unit.engine.transform_error_audit import persist_transform_error
from tests.unit.plugins.llm.test_transform import _make_config, _make_ctx, _make_row, _make_transform_with_mock_provider


@pytest.mark.parametrize("exhaust_last_query", [False, True], ids=["recover", "exhaust"])
def test_multi_query_records_every_rejection_across_the_row(exhaust_last_query: bool) -> None:
    """Three query budgets together exceed the general audit sequence limit."""
    config = _make_config(
        queries={f"q{i}": {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "score", "type": "integer"}]} for i in range(3)},
        pool_size=1,
    )
    transform, provider = _make_transform_with_mock_provider(config)
    ctx = _make_ctx()
    ctx.max_attempts = RetrySettings(max_attempts=172).max_attempts
    expected = []
    replies = []
    for query in range(3):
        for attempt in range(1, ctx.max_attempts + 1):
            call_id = f"call_{query}_{attempt}"
            rejected = attempt < ctx.max_attempts or (exhaust_last_query and query == 2)
            if rejected:
                expected.append({"call_id": call_id, "reason": "json_parse_failed"})
            replies.append(
                LLMQueryResult(content="{" if rejected else '{"score":7}', model="example", usage=TokenUsage.unknown(), call_id=call_id)
            )
    provider.execute_query.side_effect = replies
    try:
        result = transform._process_row(_make_row(), ctx)
        assert provider.execute_query.call_count == len(replies)
        if exhaust_last_query:
            assert result.status == "error" and not result.retryable
            assert result.reason["attempts"] == ctx.max_attempts
            assert result.reason["rejected_attempts"] == expected
            persisted = persist_transform_error(result, plugin_name="llm")
            assert persisted["rejected_attempts"] == expected
        else:
            assert result.status == "success"
            metadata = serialize_completion_metadata(success_reason=result.success_reason, context_after=result.context_after)
            assert metadata.success_reason_json is not None
            assert json.loads(metadata.success_reason_json)["metadata"]["rejected_attempts"] == expected
    finally:
        transform.close()


@pytest.mark.parametrize("count", [512, 513, 1500])
def test_exhaustion_preserves_call_ids_and_scrubs_credentials(count: int) -> None:
    """The exception path has one budget for the entire rejection list."""
    attempts = [MalformedGenerationError("empty_completion", call_id=f"call_{i}").rejection() for i in range(count)]
    sensitive = "ghp_" + "a" * 36
    attempts[-1]["call_id"] = sensitive
    reason: TransformErrorReason = {"reason": "empty_completion", "error": sensitive, "attempts": count, "rejected_attempts": attempts}
    scrubbed = scrub_transform_error_reason(reason)
    assert scrubbed["error"] == REDACTED_SECRET_TEXT
    assert scrubbed["rejected_attempts"] == [*attempts[:-1], {"call_id": REDACTED_SECRET_TEXT, "reason": "empty_completion"}]
    assert attempts[-1]["call_id"] == sensitive
    if count > 512:
        assert scrub_payload_for_audit(reason)["rejected_attempts"] == REDACTED_SECRET_TEXT


@pytest.mark.parametrize(
    "invalid",
    [
        {"call_id": "call_1", "reason": "unknown"},
        {"call_id": "call_1", "reason": "empty_completion", "other": "data"},
        {"call_id": {"nested": "data"}, "reason": "empty_completion"},
        {"call_id": "", "reason": "empty_completion"},
        {"call_id": "x" * 65, "reason": "empty_completion"},
        {"reason": "empty_completion"},
        None,
    ],
)
def test_invalid_large_evidence_keeps_general_redaction(invalid: object) -> None:
    attempts = [MalformedGenerationError("empty_completion", call_id=f"call_{i}").rejection() for i in range(512)]
    attempts.append(cast(RejectedAttempt, invalid))
    reason: TransformErrorReason = {"reason": "empty_completion", "rejected_attempts": attempts}
    assert scrub_transform_error_reason(reason) == {"reason": "empty_completion", "rejected_attempts": REDACTED_SECRET_TEXT}


def test_large_custom_container_keeps_general_redaction_without_comparison() -> None:
    class ExternalList(list[RejectedAttempt]):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("A custom container cannot decide whether its contents are redacted")

    attempts = ExternalList(MalformedGenerationError("empty_completion", call_id=f"call_{i}").rejection() for i in range(513))
    reason: TransformErrorReason = {"reason": "empty_completion", "rejected_attempts": attempts}
    assert scrub_transform_error_reason(reason) == {"reason": "empty_completion", "rejected_attempts": REDACTED_SECRET_TEXT}
