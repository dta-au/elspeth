"""Exercise a real Textract permit refusal and its retained call through all CLI modes."""

import json
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from tests.integration.plugins.transforms.aws.test_textract_document_analysis_pipeline import (
    _FakeS3SDK,
    _FakeTextractSDK,
    _settings_document,
)
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import CallStatus, RunMode
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import call_verifications_table, calls_table, node_states_table
from elspeth.core.payload_store import FilesystemPayloadStore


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
        summary = json.loads(result.output.strip().splitlines()[-1])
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
