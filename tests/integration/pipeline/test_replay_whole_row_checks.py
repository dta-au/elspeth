"""Replay and verify repeat an Azure check with ``fields: all`` whatever the order of the keys inside an object."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from tests.integration.pipeline.test_replay_failed_rows import _IP, Names, _assert_same_run, _Pipeline
from tests.integration.pipeline.test_replay_time_limits import _HOST, _SAFE, _THRESHOLDS, _no_attack

_NAMES: Names = {_HOST: _IP}
_AZURE = {"endpoint": f"https://{_HOST}", "api_key": "test-key", "fields": "all"}
_CHECKS: dict[str, tuple[dict[str, Any], Any]] = {
    "azure_content_safety": ({**_AZURE, "thresholds": _THRESHOLDS}, lambda _request: httpx.Response(200, json=_SAFE)),
    "azure_prompt_shield": (_AZURE, _no_attack),
}
# Replay gets a stored row back with sorted keys.
_ROWS: dict[str, dict[str, object]] = {
    "object": {"name": "one", "subject": {"second": "b", "first": "a"}},
    "object-in-a-list": {"subject": [{"second": "b", "first": {"d": "d", "c": "c"}}]},
}


@pytest.mark.parametrize("check", _CHECKS)
@pytest.mark.parametrize("row", _ROWS)
def test_a_row_with_unsorted_keys_replays_and_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: str, row: str) -> None:
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    options, answer = _CHECKS[check]
    pipeline = _Pipeline(tmp_path, check, options, [_ROWS[row]])
    pipeline.settings["rate_limit"] = {"enabled": False}
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.post(url__regex=r".*").mock(side_effect=answer)
        live = pipeline.live(_NAMES)
        sent = len(router.calls)
        assert sent == len(_ROWS[row])
        _assert_same_run(pipeline, live, pipeline.replay())
        assert len(router.calls) == sent
        _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
        assert len(router.calls) == 2 * sent
