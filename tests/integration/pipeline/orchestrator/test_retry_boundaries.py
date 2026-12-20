"""Prove retry boundaries through orchestrated rows and their persisted audit evidence."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.enums import CallStatus, CallType
from elspeth.contracts.errors import PluginContractViolation, PluginRetryableError
from elspeth.contracts.payload_store import PayloadStore
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, node_states_table, transform_errors_table
from elspeth.engine.orchestrator import Orchestrator
from elspeth.plugins.infrastructure.templates import TemplateWorkerLostError
from elspeth.plugins.transforms.llm.templates import PromptTemplate
from tests.fixtures.generation import completion, generation_pipeline, generation_settings
from tests.integration.pipeline.test_retry import _build_retry_exhaustion_pipeline

_URL = "https://openrouter.ai/api/v1/chat/completions"


def _row_calls(db: LandscapeDB, run_id: str):
    with db.engine.connect() as conn:
        return conn.execute(
            select(calls_table.c.call_id, calls_table.c.status, node_states_table.c.attempt, node_states_table.c.success_reason_json)
            .join(node_states_table)
            .where(node_states_table.c.run_id == run_id, calls_table.c.call_type == CallType.LLM)
            .order_by(node_states_table.c.attempt, calls_table.c.call_index)
        ).all()


def _row_error(db: LandscapeDB, run_id: str):
    with db.engine.connect() as conn:
        error = conn.execute(
            select(transform_errors_table.c.error_details_json).where(transform_errors_table.c.run_id == run_id)
        ).scalar_one()
    return json.loads(error)


@pytest.mark.parametrize("configured", [False, True], ids=["omit-settings", "configured"])
def test_terminal_plugin_error_routes_once(landscape_db: LandscapeDB, payload_store: PayloadStore, configured: bool) -> None:
    """A manager declining retry must return the same permanent error to the row's error route."""
    _, transform, sinks, graph, settings, config = _build_retry_exhaustion_pipeline(on_error="discard")
    with patch.object(transform, "process", side_effect=PluginRetryableError("declined", retryable=False)) as process:
        run = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store, settings=settings if configured else None)
    assert process.call_count == 1
    assert run.status is RunStatus.COMPLETED_WITH_FAILURES
    assert sinks["output"].results == []
    assert _row_error(landscape_db, run.run_id)["reason"] == "permanent_error"


@pytest.mark.parametrize("recover", [True, False], ids=["recover", "exhaust"])
def test_renderer_retry_preserves_completed_sibling(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, recover: bool
) -> None:
    """No new node attempt, repeated sibling or lost rejection after the second template loses its worker."""
    settings = generation_settings(tmp_path, queries=2, budget=2)
    graph, config = generation_pipeline(settings)
    render = PromptTemplate.render_with_metadata
    renders = {"item0": 0, "item1": 0}
    prompts: list[str] = []

    def lose_worker(template, row, *, contract):
        item = row["item"]
        renders[item] += 1
        if item == "item1" and renders[item] <= (1 if recover else 2):
            raise TemplateWorkerLostError("Template worker unavailable")
        return render(template, row, contract=contract)

    def reply(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"]
        if not prompt.startswith("Score "):
            return completion("ready")
        prompts.append(prompt.splitlines()[0])
        return completion("{" if len(prompts) == 1 else '{"score":7}')

    with respx.mock(assert_all_mocked=True) as router, patch.object(PromptTemplate, "render_with_metadata", lose_worker):
        router.post(_URL).mock(side_effect=reply)
        run = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store, settings=settings)
    assert prompts == ["Score item0", "Score item0"] + (["Score item1"] if recover else [])
    assert renders == {"item0": 1, "item1": 2}
    calls = _row_calls(landscape_db, run.run_id)
    assert [call.attempt for call in calls] == [0] * len(prompts)
    assert [call.status for call in calls] == [CallStatus.ERROR] + [CallStatus.SUCCESS] * (len(prompts) - 1)
    assert len({call.call_id for call in calls}) == len(prompts)
    if recover:
        assert run.status is RunStatus.COMPLETED
        evidence = json.loads(calls[-1].success_reason_json)["metadata"]
    else:
        assert run.status is RunStatus.COMPLETED_WITH_FAILURES
        evidence = _row_error(landscape_db, run.run_id)
        assert evidence["reason"] == "retry_exhausted" and evidence["attempts"] == 2
        assert evidence["failed_query_name"] == "q1" and evidence["discarded_successful_queries"] == 1
    assert evidence["rejected_attempts"] == [{"call_id": calls[0].call_id, "reason": "json_parse_failed"}]


def test_integer_outside_canonical_range_is_rejected_before_emission(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore
) -> None:
    settings = generation_settings(tmp_path, queries=1, budget=3)
    graph, config = generation_pipeline(settings)
    with respx.mock(assert_all_mocked=True) as router:
        replies = ["ready", "{", '{"score":9007199254740992}', '{"score":9007199254740991}']
        request = router.post(_URL).mock(side_effect=[completion(content) for content in replies])
        run = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store, settings=settings)
        assert request.call_count == len(replies)
    assert run.status is RunStatus.COMPLETED
    calls = _row_calls(landscape_db, run.run_id)
    assert [call.status for call in calls] == [CallStatus.ERROR, CallStatus.ERROR, CallStatus.SUCCESS]
    assert json.loads(calls[-1].success_reason_json)["metadata"]["rejected_attempts"] == [
        {"call_id": calls[0].call_id, "reason": "json_parse_failed"},
        {"call_id": calls[1].call_id, "reason": "field_type_mismatch"},
    ]


@pytest.mark.parametrize("pool_size", [1, 2], ids=["sequential", "pooled"])
def test_rejection_survives_post_emission_violation(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, pool_size: int
) -> None:
    """The batch worker's accepted result must contribute evidence even if a later output check fails."""
    settings = generation_settings(tmp_path, queries=1, pool_size=pool_size, budget=2)
    graph, config = generation_pipeline(settings)
    with (
        respx.mock(assert_all_mocked=True) as router,
        patch("elspeth.engine.executors.transform.verify_produced_output_types", side_effect=PluginContractViolation("late check")),
    ):
        router.post(_URL).mock(side_effect=[completion("ready"), completion("{"), completion('{"score":7}')])
        run = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store, settings=settings)
    assert run.status is RunStatus.COMPLETED_WITH_FAILURES
    calls = _row_calls(landscape_db, run.run_id)
    assert [call.status for call in calls] == [CallStatus.ERROR, CallStatus.SUCCESS]
    error = _row_error(landscape_db, run.run_id)
    assert error["reason"] == "contract_violation"
    assert error["rejected_attempts"] == [{"call_id": calls[0].call_id, "reason": "json_parse_failed"}]
