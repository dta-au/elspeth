"""Exercise generation retries through real preflight, row dispatch and Landscape."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from threading import Lock

import httpx
import pytest
import respx
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import RunStatus
from elspeth.contracts.enums import CallStatus, CallType, RunMode
from elspeth.contracts.payload_store import PayloadStore
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import call_verifications_table, calls_table, node_states_table, transform_errors_table
from elspeth.engine.orchestrator import Orchestrator
from tests.fixtures.generation import completion, generation_pipeline, generation_settings


@pytest.mark.parametrize("budget", [None, 2], ids=["omit-settings", "configured"])
@pytest.mark.parametrize("recover", [True, False], ids=["recover", "exhaust"])
def test_single_generation_retry_records_every_rejected_call(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, budget: int | None, recover: bool
) -> None:
    """Both run entry paths bound the row independently of smoke and preserve the rejected semantic calls."""
    settings = generation_settings(tmp_path, budget=budget)
    graph, config = generation_pipeline(settings)

    attempts = 3 if budget is None else budget
    rejections = attempts - 1 if recover else attempts
    with respx.mock(assert_all_mocked=True) as router:
        # A valid reply just beyond the cap must never be requested on exhaustion.
        responses = [completion("ready"), *(completion("{") for _ in range(rejections)), completion('{"score":7}')]
        request = router.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=responses)
        result = Orchestrator(landscape_db).run(
            config, graph=graph, payload_store=payload_store, settings=None if budget is None else settings
        )
        assert request.call_count == 1 + attempts
    with landscape_db.engine.connect() as connection:
        calls = connection.execute(
            select(
                calls_table.c.call_id,
                calls_table.c.status,
                calls_table.c.error_json,
                calls_table.c.response_hash,
                calls_table.c.completion_tokens,
                node_states_table.c.attempt,
                node_states_table.c.success_reason_json,
            )
            .join(node_states_table)
            .where(node_states_table.c.run_id == result.run_id, calls_table.c.call_type == CallType.LLM)
            .order_by(node_states_table.c.attempt)
        ).all()
        transports = (
            connection.execute(
                select(calls_table.c.status)
                .join(node_states_table)
                .where(node_states_table.c.run_id == result.run_id, calls_table.c.call_type == CallType.HTTP)
            )
            .scalars()
            .all()
        )
        errors = (
            connection.execute(select(transform_errors_table.c.error_details_json).where(transform_errors_table.c.run_id == result.run_id))
            .scalars()
            .all()
        )
    assert [call.attempt for call in calls] == list(range(attempts))
    assert transports == [CallStatus.SUCCESS] * attempts
    assert [call.status for call in calls] == [CallStatus.ERROR] * rejections + [CallStatus.SUCCESS] * int(recover)
    assert all(call.response_hash and call.completion_tokens == 4 for call in calls)
    for call in calls[:rejections]:
        verdict = json.loads(call.error_json)
        assert verdict["type"] == "MalformedGenerationError"
        assert verdict["message"] == "json_parse_failed"
        assert verdict["retryable"] is True
    rejected = [{"call_id": call.call_id, "reason": "json_parse_failed"} for call in calls[:rejections]]
    if recover:
        assert result.status is RunStatus.COMPLETED
        assert calls[-1].error_json is None
        assert errors == []
        assert json.loads(calls[-1].success_reason_json)["metadata"]["rejected_attempts"] == rejected
    else:
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES
        (error,) = errors
        details = json.loads(error)
        assert details["reason"] == "json_parse_failed"
        assert details["attempts"] == attempts
        assert details["rejected_attempts"] == rejected


@pytest.mark.parametrize("recover", [True, False], ids=["recover", "refuse"])
def test_generation_pool_retries_one_query_with_real_call_ids(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, recover: bool
) -> None:
    settings = generation_settings(tmp_path, queries=10, pool_size=10)
    graph, config = generation_pipeline(settings)
    counts: Counter[str] = Counter()
    lock = Lock()

    def answer(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"].splitlines()[0]
        with lock:
            counts[prompt] += 1
            attempt = counts[prompt]
        if prompt == "This is a pre-flight smoke test. Please reply with ok.":
            return completion("ready")
        index = int(prompt.removeprefix("Score item"))
        if index == 4:
            if attempt == 1:
                return completion("{")
            if not recover:
                return completion("blocked", finish_reason="content_filter")
        return completion(json.dumps({"score": index}))

    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=answer)
        result = Orchestrator(landscape_db).run(config, graph=graph, settings=settings, payload_store=payload_store)
    assert counts.pop("This is a pre-flight smoke test. Please reply with ok.") == 1
    assert counts == {f"Score item{i}": 2 if i == 4 else 1 for i in range(10)}
    with landscape_db.engine.connect() as connection:
        rows = connection.execute(
            select(
                calls_table.c.call_type,
                calls_table.c.call_id,
                calls_table.c.status,
                calls_table.c.error_json,
                node_states_table.c.success_reason_json,
            )
            .join(node_states_table)
            .where(node_states_table.c.run_id == result.run_id)
            .order_by(calls_table.c.call_index)
        ).all()
        errors = (
            connection.execute(select(transform_errors_table.c.error_details_json).where(transform_errors_table.c.run_id == result.run_id))
            .scalars()
            .all()
        )
    assert [row.status for row in rows if row.call_type == CallType.HTTP] == [CallStatus.SUCCESS] * 11
    calls = [row for row in rows if row.call_type == CallType.LLM]
    assert len(calls) == len({row.call_id for row in calls}) == 11
    failures = [row for row in calls if row.status == CallStatus.ERROR]
    assert len(failures) == (1 if recover else 2)
    rejected = [{"call_id": failures[0].call_id, "reason": "json_parse_failed"}]
    assert json.loads(failures[0].error_json)["retryable"] is True
    if recover:
        assert result.status is RunStatus.COMPLETED
        assert errors == []
        assert json.loads(calls[0].success_reason_json)["metadata"]["rejected_attempts"] == rejected
        [output] = json.loads((tmp_path / "output.json").read_text())
        assert [output[f"q{i}_score"] for i in range(10)] == list(range(10))
    else:
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES
        assert json.loads(failures[1].error_json)["retryable"] is False
        [error] = errors
        assert json.loads(error)["rejected_attempts"] == rejected


def test_verify_repeated_semantic_request_after_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "openrouter-replay-test-key")
    settings = generation_settings(tmp_path, queries=1).model_dump(mode="json", exclude_unset=True)
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    settings.update(landscape={"url": url}, payload_store={"base_path": str(tmp_path / "payloads")}, concurrency={"max_workers": 1})
    path = tmp_path / "settings.yaml"
    runner = CliRunner()
    run_ids: dict[RunMode, str] = {}
    for mode in (RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY):
        if mode is not RunMode.LIVE:
            settings.update(run_mode=mode.value, replay_from=run_ids[RunMode.LIVE])
        path.write_text(yaml.safe_dump(settings, sort_keys=False))
        with respx.mock(assert_all_mocked=True, assert_all_called=mode is not RunMode.REPLAY) as router:
            request = router.post("https://openrouter.ai/api/v1/chat/completions").mock(
                side_effect=[completion("ready"), completion("{"), completion('{"score":7}')]
            )
            result = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(path), "--execute", "--format", "json"])
            assert result.exit_code == 0, result.output
            assert request.call_count == (0 if mode is RunMode.REPLAY else 3)
            summary = json.loads(result.output.strip().splitlines()[-1])
            assert summary["status"] == "completed"
            run_ids[mode] = summary["run_id"]
    with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.connect() as connection:
        source = (
            connection.execute(
                select(calls_table.c.call_id).join(node_states_table).where(node_states_table.c.run_id == run_ids[RunMode.LIVE])
            )
            .scalars()
            .all()
        )
        verified = connection.execute(
            select(call_verifications_table.c.source_call_id, call_verifications_table.c.is_match).where(
                call_verifications_table.c.current_run_id == run_ids[RunMode.VERIFY]
            )
        ).all()
    assert len(source) == 4
    assert all(row.is_match for row in verified)
    assert set(source).issubset({row.source_call_id for row in verified})
