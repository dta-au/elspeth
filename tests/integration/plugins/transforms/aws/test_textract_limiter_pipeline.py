"""Exercise AWS retry decisions and retained calls through the CLI."""

import json
from pathlib import Path

import pytest
import yaml
from botocore.credentials import Credentials
from botocore.exceptions import ClientError, EndpointConnectionError
from sqlalchemy import select
from tests.integration.pipeline.test_replay_failed_rows import _Pipeline
from tests.integration.plugins.transforms.aws.test_textract_document_analysis_pipeline import (
    _FakeS3SDK,
    _FakeTextractSDK,
    _settings_document,
)
from tests.unit.plugins.transforms.aws.test_guardrails_client import response
from tests.unit.plugins.transforms.aws.test_sdk_attempts import aws_endpoint
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import CallStatus, RunMode
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import call_verifications_table, calls_table, node_states_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.rate_limit import RateLimiter


def _execution_result(stdout: str):
    (summary,) = [event for event in map(json.loads, stdout.splitlines()) if event["event"] == "execution_result"]
    return summary


@pytest.mark.parametrize("operation", ["prompt", "submit"])
@pytest.mark.parametrize("retryable", [True, False], ids=["renewal-denied", "renewal-unreachable-once"])
def test_unsent_repeat_replays_the_recorded_row_decision(tmp_path, monkeypatch, operation, retryable):
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    if operation == "prompt":
        options = {"guardrail_identifier": "testguardrail", "guardrail_version": "1", "region": "us-east-1", "fields": ["text"]}
        pipeline = _Pipeline(tmp_path, "aws_bedrock_prompt_shield", options, [{"text": "first"}, {"text": "second"}])
        success = [response()]
        transient = "InternalServerException"
    else:
        path, _ = _settings_document(tmp_path)
        options = yaml.safe_load(path.read_text())["transforms"][0]["options"]
        rows = [{"document_bucket": "documents", "document_key": key} for key in ("first.pdf", "second.pdf")]
        pipeline = _Pipeline(tmp_path, "aws_textract_document_analysis", options, rows)
        monkeypatch.setattr(
            "elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client", lambda **kwargs: _FakeS3SDK()
        )
        success = [{"JobId": "job-integration"}, *_FakeTextractSDK()._responses]
        transient = "InternalServerError"
    success = [{key: value for key, value in reply.items() if key != "ResponseMetadata"} for reply in success]
    trace = []
    freeze = Credentials.get_frozen_credentials

    def refresh(credentials):
        if trace.count("arrival") == len(success) + 1 and (retryable or "renewal" not in trace):
            trace.append("renewal")
            if retryable:
                raise ClientError(
                    {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403, "RetryAttempts": 0}},
                    "AssumeRole",
                )
            raise EndpointConnectionError(endpoint_url="https://sts.invalid")
        return freeze(credentials)

    monkeypatch.setattr(Credentials, "get_frozen_credentials", refresh)
    with aws_endpoint([*success, transient if retryable else "UnknownServiceError", *success], trace):
        live = pipeline.invoke()
        assert live.exit_code in (0, 1), live.output
        source = _execution_result(live.stdout)
        pipeline.settings["replay_from"] = source["run_id"]
        live_trace = trace.copy()
        trace.clear()
        replay = pipeline.replay()
    assert replay.exit_code == live.exit_code, replay.output
    assert live.exit_code == 1
    repeated = _execution_result(replay.stdout)
    assert repeated["status"] == source["status"] == "completed_with_failures"
    assert live_trace == ["arrival"] * (len(success) + 1) + ["renewal"] * (2 if retryable else 1)
    assert trace == []
    attempts = pipeline.attempts(source["run_id"])
    assert pipeline.attempts(repeated["run_id"]) == attempts
    assert [(row, attempt, status) for row, attempt, status, _ in attempts] == [
        (0, 0, "completed"),
        (1, 0, "failed"),
        *([(1, 1, "failed")] if retryable else []),
    ]


def test_refused_sdk_repeat_replays_without_acquiring_and_verifies_live(tmp_path, monkeypatch):
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "textract-test-key")
    path, _ = _settings_document(tmp_path)
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    payloads = tmp_path / "payloads"
    settings = yaml.safe_load(path.read_text())
    with (tmp_path / "documents.csv").open("a") as source_file:
        source_file.write("documents,invoices/next.pdf\n")
    settings.update(
        landscape={"url": url},
        payload_store={"base_path": str(payloads)},
        concurrency={"max_workers": 1},
        rate_limit={"services": {"aws_textract_document_analysis": {"requests_per_minute": 5, "limiter_wait_seconds": 0.1}}},
    )
    monkeypatch.setattr(
        "elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client", lambda **kwargs: _FakeS3SDK()
    )
    trace = []
    original = RateLimiter.acquire

    def acquire(self, weight=1, timeout=None, *, shutdown_event=None):
        try:
            original(self, weight, timeout, shutdown_event=shutdown_event)
        except LimiterWaitExceeded:
            trace.append("refuse")
            raise
        trace.append("grant")

    monkeypatch.setattr(RateLimiter, "acquire", acquire)
    for mode in (RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY):
        trace.clear()
        path.write_text(yaml.safe_dump(settings, sort_keys=False))
        pages = [{key: value for key, value in page.items() if key != "ResponseMetadata"} for page in _FakeTextractSDK()._responses]
        with aws_endpoint([{"JobId": "job-integration"}, *pages, "UnknownServiceError"], trace):
            result = CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(path), "--execute", "--format", "json"])
        assert result.exit_code == 1, result.output
        summary = _execution_result(result.stdout)
        assert summary["status"] == "completed_with_failures"
        assert trace == ([] if mode is RunMode.REPLAY else ["grant", "arrival"] * 5 + ["refuse"])
        with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.connect() as conn:
            call = conn.execute(
                select(calls_table)
                .join(node_states_table)
                .where(node_states_table.c.run_id == summary["run_id"], calls_table.c.status == CallStatus.ERROR)
            ).one()
            assert json.loads(call.error_json) == {"type": "service_error", "code": "UnknownServiceError", "retryable": False}
            assert json.loads(FilesystemPayloadStore(payloads).retrieve(call.response_ref))["attempts"] == 1
            if mode is RunMode.LIVE:
                source = call.call_id
                settings["replay_from"] = summary["run_id"]
                settings["run_mode"] = RunMode.REPLAY.value
            elif mode is RunMode.REPLAY:
                assert call.source_call_id == source
                settings["run_mode"] = RunMode.VERIFY.value
            else:
                assert conn.execute(
                    select(call_verifications_table.c.source_call_id, call_verifications_table.c.is_match).where(
                        call_verifications_table.c.current_call_id == call.call_id
                    )
                ).one() == (source, True)


def test_textract_limiter_refusal_is_replayed_and_matches_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "textract-test-key")
    path, _ = _settings_document(tmp_path)
    with (tmp_path / "documents.csv").open("a") as source:
        source.write("documents,invoices/next.pdf\n")
    settings = yaml.safe_load(path.read_text())
    service = "aws_textract_document_analysis"
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    payloads = tmp_path / "payloads"
    # Four permits for the first document, then one for the second submission.
    # The first poll of the second document must be refused without a row retry.
    settings.update(
        landscape={"url": url},
        payload_store={"base_path": str(payloads)},
        concurrency={"max_workers": 1},
        rate_limit={"services": {service: {"requests_per_minute": 5, "limiter_wait_seconds": 0.1}}},
    )
    runner = CliRunner()
    refusals = {}
    for mode in (RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY):
        if mode is not RunMode.LIVE:
            settings.update(run_mode=mode.value, replay_from=refusals[RunMode.LIVE].run_id)
        path.write_text(yaml.safe_dump(settings, sort_keys=False))
        textract, s3 = _FakeTextractSDK(), _FakeS3SDK()
        monkeypatch.setattr(
            "elspeth.plugins.transforms.aws.textract_document_analysis.build_textract_sdk_client", lambda sdk=textract, **kwargs: sdk
        )
        monkeypatch.setattr(
            "elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client", lambda sdk=s3, **kwargs: sdk
        )
        result = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(path), "--execute", "--format", "json"])
        assert result.exit_code == 1, result.output
        summary = _execution_result(result.stdout)
        assert summary["status"] == "completed_with_failures", summary
        assert len(textract.start_requests) == (0 if mode is RunMode.REPLAY else 2)
        assert len(textract.get_requests) == (0 if mode is RunMode.REPLAY else 3)
        with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.connect() as connection:
            call = connection.execute(
                select(
                    node_states_table.c.run_id,
                    node_states_table.c.attempt,
                    node_states_table.c.error_json.label("row_error"),
                    calls_table.c.call_id,
                    calls_table.c.error_json,
                    calls_table.c.source_call_id,
                    calls_table.c.response_ref,
                    calls_table.c.latency_ms,
                    calls_table.c.limiter_wait_ms,
                )
                .join(node_states_table)
                .where(node_states_table.c.run_id == summary["run_id"], calls_table.c.status == CallStatus.ERROR)
            ).one()
            assert call.attempt == 0 and json.loads(call.row_error)["reason"] == "limiter_wait_exceeded"
            assert json.loads(call.error_json) == LimiterWaitExceeded(service, 0.1).to_audit_dict()
            assert call.latency_ms is None and call.limiter_wait_ms is not None
            response = json.loads(FilesystemPayloadStore(payloads).retrieve(call.response_ref))
            assert response == {"operation": "get_document_analysis", "status": "rate_limiter_refusal", "attempts": 0}
            refusals[mode] = call
            if mode is RunMode.REPLAY:
                assert call.source_call_id == refusals[RunMode.LIVE].call_id
                assert call.limiter_wait_ms == refusals[RunMode.LIVE].limiter_wait_ms
            if mode is RunMode.VERIFY:
                verified = connection.execute(
                    select(call_verifications_table.c.source_call_id, call_verifications_table.c.is_match).where(
                        call_verifications_table.c.current_call_id == call.call_id
                    )
                ).one()
                assert verified.source_call_id == refusals[RunMode.LIVE].call_id and verified.is_match
