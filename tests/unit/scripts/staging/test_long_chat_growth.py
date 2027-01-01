"""Measure a single chat at depth with the app, storage, planner and END review running."""

import json
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

import litellm
import pytest

from tests.unit.scripts.staging.test_gold_plan_real_server import PLUGINS, ScriptedModel, running_app, server_settings


class MeasuringModel(ScriptedModel):
    """Keep only the current exchange so the recorder itself does not grow with the chat."""

    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []

    async def __call__(self, **request: object) -> litellm.ModelResponse:
        self.prompts.append(json.dumps(request["messages"], ensure_ascii=False))
        return await super().__call__(**request)


def check_exchange(prompts: list[str], request: str) -> None:
    assert len(prompts) == 2  # planner and END review
    for prompt in prompts:
        assert request in prompt, "incomplete current request"


@pytest.mark.performance
def test_turn_cost_at_depth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """All 500 questions finish whole in one chat, with elapsed time reported at three depths."""
    model = MeasuringModel()
    settings = server_settings(tmp_path, monkeypatch, PLUGINS, composer_context_max_prompt_tokens=100_000, composer_async_poll_after_ms=100)
    with running_app(settings, monkeypatch, model) as app:
        client, session = app.new_session()
        run = app.battery(session, {})
        run.client = client
        samples: list[float] = []
        asked: list[str] = []
        for depth in range(1, 501):
            run.keep_token_fresh()
            question = f"Which output format can I use for archive {depth:03}?"
            asked.append(question)
            model.prompts.clear()
            operation = str(uuid4())
            start = perf_counter()
            client.post_json(f"/api/sessions/{session}/messages", {"operation_id": operation, "state_id": None, "content": question})
            result, _ = run.wait_for(operation, None)
            samples.append(perf_counter() - start)
            assert result["status"] == "completed", result
            assert result["result"]["message"]["content"] == "Done as you asked."
            check_exchange(model.prompts, question)
            if depth in (50, 200, 500):
                print(f"turn={depth} seconds={samples[-1]:.4f} last_10_median={median(samples[-10:]):.4f}", flush=True)
                # Earlier requests stay while they fit. At the limit only the oldest are left out.
                kept = [earlier in model.prompts[0] for earlier in asked]
                assert kept == sorted(kept) and kept[0] is (depth < 500), "wrong earlier requests"
                assert "Done as you asked." not in model.prompts[0], "no compaction in the planner"
        with pytest.raises(AssertionError, match="incomplete current request"):
            check_exchange([*model.prompts[:-1], model.prompts[-1].replace(question, question[:-1])], question)
