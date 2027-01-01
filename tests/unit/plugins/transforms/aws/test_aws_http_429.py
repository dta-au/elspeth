"""AWS retry decisions and audit evidence after the SDK has parsed a service response."""

import json
from collections.abc import Iterator
from contextlib import closing
from io import BytesIO
from typing import Any
from unittest.mock import patch

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from tests.unit.plugins.transforms.aws import test_guardrails_client as guardrails
from tests.unit.plugins.transforms.aws import test_textract_client as textract
from tests.unit.plugins.transforms.aws import test_textract_client_botocore as sdk_textract

from elspeth.contracts import CallStatus
from elspeth.plugins.transforms.aws.guardrails_client import GuardrailServiceError
from elspeth.plugins.transforms.aws.textract_client import TextractServiceError


class RawBody(BytesIO):
    def stream(self) -> Iterator[bytes]:
        yield self.read()


@pytest.mark.parametrize("service", ["bedrock-runtime", "textract"])
@pytest.mark.parametrize(
    ("status", "code", "retry_after", "retryable"),
    [
        (429, "ThrottlingException", None, True),
        (429, "TooManyRequestsException", None, True),
        (429, "HamsterIsTired", None, True),
        (429, None, None, True),
        (429, "HamsterIsTired", "120", True),
        (400, "ThrottlingException", None, True),
        (400, "ValidationException", None, False),
        (503, "HamsterIsTired", None, False),
    ],
)
def test_service_error_retry_and_audit(service: str, status: int, code: str | None, retry_after: str | None, retryable: bool) -> None:
    sdk = boto3.client(
        service,
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
        config=Config(retries={"mode": "standard", "total_max_attempts": 3}),
    )
    attempts = 0

    def respond(request: Any, **_: Any) -> AWSResponse:
        nonlocal attempts
        attempts += 1
        if code is None:
            body = b"<html>slow down</html>"
            headers = {"content-type": "text/html"}
        else:
            body = json.dumps({"__type": code, "message": "m"}).encode()
            headers = {"content-type": "application/x-amz-json-1.1", "x-amzn-errortype": code}
        if retry_after is not None:
            headers["retry-after"] = retry_after
        return AWSResponse(request.url, status, headers, RawBody(body))

    sdk.meta.events.register("before-send", respond)
    with closing(sdk), patch("botocore.endpoint.time.sleep"):
        if service == "bedrock-runtime":
            execution = guardrails.FakeExecution()
            client = guardrails._client(sdk, execution, [])
            with pytest.raises(GuardrailServiceError) as guardrail_error:
                client.apply_guardrail(text="sample", source="INPUT", required_filters=guardrails.PROMPT_FILTERS)
            assert guardrail_error.value.retryable is retryable
            calls = execution.calls
        else:
            analysis, recorder, _ = sdk_textract._client(sdk)
            with pytest.raises(TextractServiceError) as analysis_error:
                textract._start(analysis)
            assert analysis_error.value.retryable is retryable
            calls = recorder.calls
    [call] = calls
    assert call["status"] is CallStatus.ERROR
    assert call["error"].to_dict()["retryable"] is retryable
    assert call["response_data"].to_dict()["attempts"] == attempts
    assert 1 <= attempts <= 3
