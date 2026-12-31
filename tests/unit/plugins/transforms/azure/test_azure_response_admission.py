"""Azure row outcomes through the audited HTTP client."""

from contextlib import closing
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, TransformResult
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms.azure.test_document_intelligence import OP, _row, _t_for_lro

_SAFETY = (
    b'{"categoriesAnalysis":[{"category":"Hate","severity":0},{"category":"Violence","severity":0},'
    b'{"category":"Sexual","severity":0},{"category":"SelfHarm","severity":0}],"extra":"ok"}'
)
_POLL = b'{"status":"succeeded","analyzeResult":{"content":"ok"}}'


def _safety_transform(**overrides: Any) -> AzureContentSafety:
    return AzureContentSafety(
        {
            "endpoint": "https://test.cognitiveservices.azure.com",
            "api_key": "test-key",
            "fields": ["content"],
            "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0},
            "schema": {"mode": "observed"},
            **overrides,
        }
    )


def _run(stage: str, status: int, body: bytes, *, call_error: str | None = None, content_type: str = "application/json") -> TransformResult:
    ctx = make_context()
    response = httpx.Response(status, headers={"content-type": content_type}, content=body)
    with respx.mock(assert_all_called=True) as router:
        if stage == "safety":
            router.post(url__regex=r".*/contentsafety/text:analyze.*").mock(return_value=response)
            with closing(_safety_transform()) as safety:
                safety.on_start(ctx)
                result = safety._process_row(make_pipeline_row({"content": "test"}), ctx)
        else:
            submit = router.post(url__regex=r".*/documentModels/prebuilt-layout:analyze.*")
            if stage == "submit":
                submit.mock(return_value=response)
            else:
                submit.respond(202, headers={"operation-location": OP})
                router.get(OP).mock(return_value=response)
            with closing(_t_for_lro()) as analysis:
                analysis._poll_interval_seconds = 0.0
                analysis._poll_max_interval_seconds = 0.0
                analysis.on_start(ctx)
                result = analysis._process_row(_row(), ctx)
    calls = cast(Mock, ctx.landscape).record_call.call_args_list
    assert len(calls) == (2 if stage == "poll" else 1)
    if stage == "poll":
        assert calls[0].kwargs["status"] is CallStatus.SUCCESS
    receipt = calls[-1].kwargs
    if call_error is None:
        assert receipt["status"] is CallStatus.SUCCESS
    else:
        assert receipt["status"] is CallStatus.ERROR
        assert receipt["error"].type == call_error
        assert receipt["error"].status_code == status
    return result


@pytest.mark.parametrize("stage", ["submit", "poll", "safety"])
@pytest.mark.parametrize("status", [204, 205])
def test_no_content_is_a_status_error(stage: str, status: int) -> None:
    result = _run(stage, status, b"", call_error="ResponseAdmissionError")
    assert result.status == "error" and not result.retryable
    assert result.reason is not None
    assert result.reason["reason"] == "api_error"
    assert result.reason["error_type"] == {"submit": "submit_rejected", "poll": "poll_request_failed", "safety": "unaccepted_status"}[stage]
    assert result.reason["status_code"] == status


@pytest.mark.parametrize(("stage", "valid"), [("poll", _POLL), ("safety", _SAFETY)])
def test_invalid_utf8_cannot_be_accepted_as_json(stage: str, valid: bytes) -> None:
    assert _run(stage, 200, valid).status == "success"
    result = _run(stage, 200, valid.replace(b"ok", b"\xff"), call_error="MalformedResponseError")
    assert result.status == "error" and not result.retryable
    assert result.reason is not None
    assert "malformed_response" in (result.reason["reason"], result.reason.get("error_type"))


@pytest.mark.parametrize("stage", ["poll", "safety"])
def test_empty_200_is_still_malformed_json(stage: str) -> None:
    result = _run(stage, 200, b"", call_error="MalformedResponseError")
    assert result.status == "error" and not result.retryable
    assert result.reason is not None
    assert "malformed_response" in (result.reason["reason"], result.reason.get("error_type"))


@pytest.mark.parametrize(("stage", "valid"), [("poll", _POLL), ("safety", _SAFETY)])
def test_conflicting_json_charset_is_a_refusal(stage: str, valid: bytes) -> None:
    result = _run(stage, 200, valid, call_error="ResponseRefusedError", content_type="application/json; charset=latin-1")
    assert result.status == "error" and not result.retryable
    assert result.reason is not None
    assert result.reason["reason"] == "api_error"
    assert result.reason["error_type"] == "charset_not_allowed"


@pytest.mark.parametrize("stage", ["submit", "poll"])
def test_invalid_error_bytes_keep_status_without_inventing_a_code(stage: str) -> None:
    body = b'{"error":{"code":"InvalidInput","message":"ok"}}'
    control = _run(stage, 400, body, call_error="HTTPError")
    assert control.reason is not None and control.reason["code"] == "InvalidInput"
    result = _run(stage, 400, body.replace(b"ok", b"\xff"), call_error="HTTPError")
    assert result.status == "error" and not result.retryable
    assert result.reason is not None and result.reason["status_code"] == 400
    assert "code" not in result.reason
