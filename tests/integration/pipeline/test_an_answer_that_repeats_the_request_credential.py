"""A finished row holds the marker where the model's answer repeated the credential of its request."""

import json
from pathlib import Path

import httpx
import pytest
import respx

from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from tests.fixtures.generation import completion
from tests.integration.pipeline.test_replay_failed_rows import _Pipeline
from tests.integration.pipeline.test_replay_resumed_rows import _LLM, _ROWS

_CREDENTIAL = "invented-credential-of-this-test"


def test_the_row_finishes_and_no_record_of_the_run_holds_the_credential(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "repeat-test-key")
    pipeline = _Pipeline(tmp_path, "llm", {**_LLM, "api_key": _CREDENTIAL}, _ROWS[:1])
    pipeline.settings["telemetry"] = {
        "enabled": True,
        "granularity": "full",
        "exporters": [{"name": "console", "options": {"format": "json"}}],
    }
    repeated: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method != "POST":
            return httpx.Response(200, json={"data": []})
        repeated.append(request.headers["authorization"])
        return completion(f"Seven, asked with {repeated[-1]}.")

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=answer)
        result = pipeline.invoke()

    assert result.exit_code == 0, result.output
    assert repeated and all(value == f"Bearer {_CREDENTIAL}" for value in repeated)
    (row,) = json.loads(pipeline.artifacts[0].read_text())
    assert f"Seven, asked with Bearer {REDACTED_CREDENTIAL_TEXT}." in row.values()
    assert _CREDENTIAL not in result.output and REDACTED_CREDENTIAL_TEXT in result.output
    # The settings are the one place that names it: the test wrote them.
    kept = [path for path in tmp_path.rglob("*") if path.is_file() and path.name != "settings.yaml"]
    assert any(path.is_relative_to(tmp_path / "payloads") and REDACTED_CREDENTIAL_TEXT.encode() in path.read_bytes() for path in kept)
    assert [path.name for path in kept if _CREDENTIAL.encode() in path.read_bytes()] == []
