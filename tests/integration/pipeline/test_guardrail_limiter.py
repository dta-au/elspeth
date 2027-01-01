"""Run both Bedrock checks with a local SDK and replay their recorded calls."""

import json
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

from elspeth.contracts import CallStatus
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.core.landscape.schema import calls_table, node_states_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.rate_limit import RateLimiter, RateLimitRegistry
from elspeth.plugins.transforms.aws import _guardrail_transform
from tests.integration.pipeline.test_replay_failed_rows import _assert_same_run, _Pipeline
from tests.unit.plugins.transforms.aws.test_guardrails_client import CONTENT_FILTERS, PROMPT_FILTERS, response


@pytest.mark.parametrize(
    ("plugin", "filters"),
    [("aws_bedrock_prompt_shield", PROMPT_FILTERS), ("aws_bedrock_content_safety", CONTENT_FILTERS)],
)
def test_guardrail_repeat_refusal_next_row_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, filters: tuple[str, ...]
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    options = {"guardrail_identifier": "testguardrail", "guardrail_version": "1", "region": "us-east-1", "fields": ["text"]}
    pipeline = _Pipeline(tmp_path, plugin, options, [{"text": "retry"}, {"text": "x" * 10001}, {"text": "next"}])
    pipeline.settings["rate_limit"] = {"services": {plugin: {"limiter_wait_seconds": 2}}}
    sent: list[str] = []
    requests: list[str] = []
    now = 0.0
    attempt = RateLimiter._attempt

    def admit(limiter: RateLimiter, weight: int, wait_slice: Callable[[], float] | None) -> bool:
        nonlocal now
        assert weight == 1
        requests.append(limiter.name)
        if len(requests) == 4:
            now += 3
            return False
        return attempt(limiter, weight, wait_slice)

    class SDK:
        def apply_guardrail(self, *, content: list[dict[str, dict[str, object]]], **kwargs: object) -> dict[str, object]:
            assert isinstance(content[0]["text"]["text"], str)
            sent.append(content[0]["text"]["text"])
            if len(sent) == 1:
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "ApplyGuardrail")
            return response(filters)

        def close(self) -> None:
            pass

    with (
        patch.object(_guardrail_transform, "build_bedrock_runtime_client", return_value=SDK()),
        patch.object(RateLimiter, "_monotonic", lambda self: now),
        patch.object(RateLimiter, "_attempt", admit),
    ):
        live = pipeline.live({})

    assert requests == [plugin] * 5
    assert sent == ["retry", "retry", "x" * 10000, "next"]
    assert pipeline.attempts(live) == [(0, 0, "failed", 1), (0, 1, "completed", 1), (1, 0, "failed", 2), (2, 0, "completed", 1)]
    ((index, destination, reason),) = pipeline.failures(live)
    assert (index, destination, reason["reason"], reason["request_sent"]) == (1, "failed", "limiter_wait_exceeded", False)
    assert reason["service"] == plugin and reason["request_sent"] is False
    with pipeline.database() as db, db.engine.connect() as connection:
        calls = connection.execute(select(calls_table).join(node_states_table).where(node_states_table.c.run_id == live)).all()
    (refused,) = [call for call in calls if call.latency_ms is None and call.limiter_wait_ms is not None]
    assert refused.status == CallStatus.ERROR
    payload = json.loads(FilesystemPayloadStore(tmp_path / "payloads").retrieve(refused.response_ref))
    assert payload == {"operation": "apply_guardrail", "status": "rate_limiter_refusal", "attempts": 0}
    refusal = LimiterWaitExceeded.from_audit_dict(json.loads(refused.error_json))
    assert (refusal.service, refusal.wait_budget_seconds) == (plugin, 2.0)

    with (
        patch.object(RateLimitRegistry, "get_limiter", side_effect=AssertionError("replay requested a limiter")) as lookup,
        patch.object(_guardrail_transform, "build_bedrock_runtime_client", side_effect=AssertionError("replay requested an SDK")) as build,
    ):
        _assert_same_run(pipeline, live, pipeline.replay())
    lookup.assert_not_called()
    build.assert_not_called()
    with pipeline.database() as db, db.engine.connect() as connection:
        replayed = connection.execute(select(calls_table).where(calls_table.c.source_call_id == refused.call_id)).one()
    assert replayed.latency_ms is None and replayed.limiter_wait_ms == refused.limiter_wait_ms
