"""The embedding transform through the CLI: a live run records its calls, replay answers from them, verify re-checks.

HTTP is faked with respx at the transport; nothing reaches a network.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import CallType
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import call_verifications_table, calls_table
from elspeth.plugins.sinks.json_sink import JSONSink

_ENDPOINT = "https://embeddings.example.test/v1"
_KEY = "test-embedding-bearer-value"


def _vector_for(request: httpx.Request) -> httpx.Response:
    text = json.loads(request.content)["input"][0]
    # A deterministic, non-zero 4-value vector per text.
    seed = sum(text.encode("utf-8")) % 7 + 1
    return httpx.Response(200, json={"data": [{"index": 0, "embedding": [seed, 1, 0, 0.5]}], "model": "m"})


def _settings(tmp_path: Path) -> dict[str, object]:
    source_path = tmp_path / "input.csv"
    source_path.write_text("doc_id,body\nd1,refunds are paid in ten days\nd2,passwords rotate quarterly\n")
    return {
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "source_out",
                "options": {"path": str(source_path), "on_validation_failure": "discard", "schema": {"mode": "observed"}},
            }
        },
        "transforms": [
            {
                "name": "embed",
                "plugin": "embedding",
                "input": "source_out",
                "on_success": "output",
                "on_error": "discard",
                "options": {
                    "schema": {"mode": "observed"},
                    "text_field": "body",
                    "output_field": "body_vector",
                    "embedding": {
                        "provider": "openai_compatible",
                        "endpoint": _ENDPOINT,
                        "model": "text-embedding-test",
                        "dimensions": 4,
                        "api_key": "${EMBEDDING_API_KEY}",
                    },
                },
            }
        ],
        "sinks": {
            "output": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": str(tmp_path / "output.json"), "schema": {"mode": "observed"}},
            }
        },
        "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
        "concurrency": {"max_workers": 1},
        "payload_store": {"base_path": str(tmp_path / "payloads")},
    }


def test_live_replay_verify_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_API_KEY", _KEY)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-material")  # secret-scan: allow-this-line
    settings = _settings(tmp_path)
    settings_path = tmp_path / "settings.yaml"
    sink_path = tmp_path / "output.json"
    runner = CliRunner()

    def invoke() -> object:
        settings_path.write_text(yaml.safe_dump(settings, sort_keys=False))
        return runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings_path), "--execute", "--format", "json"])

    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(f"{_ENDPOINT}/embeddings").mock(side_effect=_vector_for)
        live = invoke()
        assert live.exit_code == 0, live.output
        assert route.call_count == 2
    live_run_id = json.loads(live.output.strip().splitlines()[-1])["run_id"]
    artifact = sink_path.read_bytes()
    rows = json.loads(artifact)
    assert [len(row["body_vector"]) for row in rows] == [4, 4]

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db, db.engine.connect() as connection:
        recorded = connection.execute(select(calls_table.c.call_type, calls_table.c.request_hash)).all()
    assert [call_type for call_type, _hash in recorded].count(CallType.HTTP.value) == 2
    # The key never reaches the audit database, the stored payloads or the sink output.
    stored = [tmp_path / "landscape.db", sink_path, *(path for path in (tmp_path / "payloads").rglob("*") if path.is_file())]
    assert [str(path) for path in stored if _KEY.encode() in path.read_bytes()] == []

    settings["run_mode"] = "replay"
    settings["replay_from"] = live_run_id
    with (
        patch("elspeth.plugins.infrastructure.clients.http.httpx.Client", side_effect=AssertionError("replay opened HTTP client")),
        patch.object(JSONSink, "commit_effect", side_effect=AssertionError("replay published sink")),
    ):
        replay = invoke()
    assert replay.exit_code == 0, replay.output
    assert sink_path.read_bytes() == artifact

    settings["run_mode"] = "verify"
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{_ENDPOINT}/embeddings").mock(side_effect=_vector_for)
        verify = invoke()
    assert verify.exit_code == 0, verify.output
    verify_run_id = json.loads(verify.output.strip().splitlines()[-1])["run_id"]
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db, db.engine.connect() as connection:
        decisions = (
            connection.execute(
                select(call_verifications_table.c.is_match).where(call_verifications_table.c.current_run_id == verify_run_id)
            )
            .scalars()
            .all()
        )
    assert decisions and all(decisions)


def test_a_literal_key_is_refused_before_any_call(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    transforms = settings["transforms"]
    assert isinstance(transforms, list)
    transforms[0]["options"]["embedding"]["api_key"] = "literal-key"
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False))
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(f"{_ENDPOINT}/embeddings")
        result = CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(settings_path), "--execute", "--format", "json"])
    assert result.exit_code != 0
    assert "exact environment secret reference" in result.output
    assert route.call_count == 0


def test_a_row_whose_calls_keep_failing_goes_to_on_error_and_the_run_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_API_KEY", _KEY)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-material")  # secret-scan: allow-this-line
    settings = _settings(tmp_path)
    transforms = settings["transforms"]
    sinks = settings["sinks"]
    assert isinstance(transforms, list) and isinstance(sinks, dict)
    transforms[0]["on_error"] = "failures"
    sinks["failures"] = {
        "plugin": "json",
        "on_write_failure": "discard",
        "options": {"path": str(tmp_path / "failures.json"), "schema": {"mode": "observed"}},
    }
    settings["retry"] = {"max_attempts": 2, "initial_delay_seconds": 0.01, "max_delay_seconds": 0.1}
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False))

    def unavailable_for_one_text(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["input"][0].startswith("passwords"):
            return httpx.Response(503, json={"error": "unavailable"})
        return _vector_for(request)

    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(f"{_ENDPOINT}/embeddings").mock(side_effect=unavailable_for_one_text)
        result = CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(settings_path), "--execute", "--format", "json"])
    summary = json.loads(result.output.strip().splitlines()[-1])
    # The failing row never aborts the run: it is retried, then routed to on_error.
    assert summary["status"] in {"completed", "completed_with_failures"}, result.output
    assert route.call_count == 3  # d1 once; d2 on both attempts
    assert [row["doc_id"] for row in json.loads((tmp_path / "output.json").read_bytes())] == ["d1"]
    assert [row["doc_id"] for row in json.loads((tmp_path / "failures.json").read_bytes())] == ["d2"]
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db, db.engine.connect() as connection:
        recorded = connection.execute(select(calls_table.c.call_type, calls_table.c.status)).all()
    assert sorted((call_type, status) for call_type, status in recorded if call_type == CallType.HTTP.value) == [
        ("http", "error"),
        ("http", "error"),
        ("http", "success"),
    ]
