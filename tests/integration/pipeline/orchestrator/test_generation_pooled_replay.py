"""Pooled queries share one state, but HTTP and semantic completion order can differ."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Lock
from typing import Any

import httpx
import pytest
import respx
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.config_loading import load_settings_from_config_dict
from elspeth.contracts.enums import CallType, RunMode
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.core.config import resolve_config
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, node_states_table, runs_table
from elspeth.engine.orchestrator.run_modes import resolve_runtime_run_mode
from elspeth.plugins.infrastructure.run_mode_capabilities import precheck_nonlive_plugin_names, precheck_nonlive_plugin_names_from_raw
from tests.fixtures.generation import completion, generation_pipeline, generation_settings


@pytest.mark.parametrize("retry", [False, True], ids=["clean", "retry"])
def test_concurrent_queries_refused_before_nonlive_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry: bool) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "openrouter-replay-test-key")
    settings = generation_settings(tmp_path, queries=2, pool_size=2).model_dump(mode="json", exclude_unset=True)
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    settings.update(landscape={"url": url}, payload_store={"base_path": str(tmp_path / "payloads")}, concurrency={"max_workers": 1})
    path = tmp_path / "settings.yaml"
    runner = CliRunner()
    calls: Counter[str] = Counter()
    lock = Lock()
    both_in_flight = Barrier(2, timeout=60)
    preflight = "This is a pre-flight smoke test. Please reply with ok."

    def answer(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"].splitlines()[0]
        with lock:
            calls[prompt] += 1
            attempt = calls[prompt]
        if prompt == preflight:
            return completion("ready")
        if "run_mode" not in settings and attempt == 1:
            both_in_flight.wait()
        if prompt == "Score item0" and attempt == 1 and retry:
            return completion("{")
        return completion(json.dumps({"score": int(prompt.removeprefix("Score item"))}))

    command = ["--no-dotenv", "run", "--settings", str(path), "--execute", "--format", "json"]
    path.write_text(yaml.safe_dump(settings, sort_keys=False))
    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=answer)
        result = runner.invoke(app, command)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output.strip().splitlines()[-1])
    assert summary["status"] == "completed"
    live = summary["run_id"]
    expected = {preflight: 1, "Score item0": 2 if retry else 1, "Score item1": 1}
    assert calls == expected
    with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.connect() as connection:
        source = (
            connection.execute(
                select(calls_table.c.call_type)
                .join(node_states_table)
                .where(node_states_table.c.run_id == live)
                .order_by(calls_table.c.call_index)
            )
            .scalars()
            .all()
        )
    pairs = 3 if retry else 2
    assert Counter(source) == {CallType.HTTP: pairs, CallType.LLM: pairs}
    for end in range(1, len(source) + 1):
        assert source[:end].count(CallType.HTTP) >= source[:end].count(CallType.LLM)
    assert len(source) == (6 if retry else 4)
    calls.clear()
    for mode in (RunMode.VERIFY, RunMode.REPLAY):
        settings.update(run_mode=mode.value, replay_from=live)
        path.write_text(yaml.safe_dump(settings, sort_keys=False))
        with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
            router.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=answer)
            result = runner.invoke(app, command)
        assert calls == {}
        assert result.exit_code == 1, result.output
        assert "pool_size=1" in result.output
    with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.connect() as connection:
        assert connection.execute(select(runs_table.c.run_id)).scalars().all() == [live]


def _profile_config(tmp_path: Path) -> dict[str, Any]:
    config = generation_settings(tmp_path, queries=2).model_dump(mode="json", exclude_unset=True)
    config["llm_profiles"] = {
        "review": {
            "provider": "openrouter",
            "model": "openai/gpt-5",
            "credential_scope": "server",
            "credential_ref": "PROFILE_TEST_KEY",
            "pool_size": 2,
        }
    }
    options = config["transforms"][0]["options"]
    for field in ("api_key", "provider", "model", "pool_size"):
        del options[field]
    options["profile"] = "review"
    options["queries"] = [{"name": name, **query} for name, query in options["queries"].items()]
    return config


def test_profile_pool_checked_before_credentials(tmp_path: Path) -> None:
    config = _profile_config(tmp_path)
    with pytest.raises(OrchestrationInvariantError, match="pool_size=1"):
        precheck_nonlive_plugin_names_from_raw(config)


def test_profile_pool_checked_after_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _profile_config(tmp_path)
    monkeypatch.setenv("PROFILE_TEST_KEY", "test-key")
    settings = load_settings_from_config_dict(config, expand_env_vars=True)
    assert settings.transforms[0].options["pool_size"] == 2
    with pytest.raises(OrchestrationInvariantError, match="pool_size=1"):
        precheck_nonlive_plugin_names(settings)


def test_effective_pool_size_checked_after_environment_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = generation_settings(tmp_path, queries=2).model_dump(mode="json", exclude_unset=True)
    config["transforms"][0]["options"]["pool_size"] = "${QUERY_WORKERS}"
    assert "llm" in precheck_nonlive_plugin_names_from_raw(config)
    monkeypatch.setenv("QUERY_WORKERS", "1")
    precheck_nonlive_plugin_names(load_settings_from_config_dict(config, expand_env_vars=True))
    monkeypatch.setenv("QUERY_WORKERS", "2")
    with pytest.raises(OrchestrationInvariantError, match="pool_size=1"):
        precheck_nonlive_plugin_names(load_settings_from_config_dict(config, expand_env_vars=True))


@pytest.mark.parametrize("case", ["ordered", "source", "single", "one-query", "sequential"])
def test_non_overlapping_queries_remain_admissible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    config = _profile_config(tmp_path)
    options = config["transforms"][0]["options"]
    if case == "ordered":
        options["query_input_mode"] = "ordered"
    elif case == "source":
        config["sources"]["primary"] = {"plugin": "llm", "on_success": "output", "options": {"profile": "review"}}
        config["transforms"] = []
    elif case == "single":
        del options["queries"]
    elif case == "one-query":
        options["queries"].pop()
    else:
        config["llm_profiles"]["review"]["pool_size"] = 1
    assert "llm" in precheck_nonlive_plugin_names_from_raw(config)
    monkeypatch.setenv("PROFILE_TEST_KEY", "test-key")
    settings = load_settings_from_config_dict(config, expand_env_vars=True)
    precheck_nonlive_plugin_names(settings)


def test_nonlive_admission_checks_instantiated_query_pool(tmp_path: Path) -> None:
    # The programmatic path supplies instances independently of its settings.
    _, pooled = generation_pipeline(generation_settings(tmp_path, queries=2, pool_size=2))
    try:
        config = generation_settings(tmp_path, queries=2, pool_size=1).model_dump(mode="json", exclude_unset=True)
        config.update(run_mode="verify", replay_from="source", concurrency={"max_workers": 1})
        settings = load_settings_from_config_dict(config)
        precheck_nonlive_plugin_names(settings)
        with pytest.raises(OrchestrationInvariantError, match="pool_size=1"):
            resolve_runtime_run_mode(replace(pooled, config=resolve_config(settings)), settings)
    finally:
        pooled.transforms[0].close()
