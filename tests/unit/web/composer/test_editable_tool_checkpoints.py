"""The tool batch can advance in memory without publishing a broken editor graph."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import litellm
import pytest

from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.protocol import ComposerConvergenceError
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import EdgeSpec, OutputSpec, SourceSpec
from elspeth.web.sessions._persist_payload import AuditOutcome
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.web_sources import csv_source, upload_source
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint
from tests.unit.web.composer.conftest import (
    _empty_composition_state,
    _fake_llm_response,
    _FakeComposeLLM,
    _make_settings,
    _mock_catalog,
    build_test_sessions_service,
)
from tests.unit.web.composer.test_compose_loop_persistence import _private_evidence_for_call
from tests.unit.web.composer.test_final_candidate_admission import _DraftScript
from tests.unit.web.composer.test_tools import _valid_pipeline_args
from tests.unit.web.composer.test_tools_mutations import _duplicate_edge_args, _duplicate_node_args, _duplicate_output_args


@pytest.fixture
def composer_service_with_real_sessions(tmp_path: Path) -> Iterator[ComposerServiceImpl]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'editor.db'}")
    try:
        initialize_session_schema(engine)
        yield ComposerServiceImpl.for_trained_operator(
            catalog=_mock_catalog(),
            settings=_make_settings(tmp_path),
            sessions_service=build_test_sessions_service(engine=engine, data_dir=tmp_path),
            session_engine=engine,
        )
    finally:
        engine.dispose()


@pytest.fixture
def reader(tmp_path: Path) -> Iterator[SessionServiceImpl]:
    # Separate connection pool and service so uncommitted / cached heads cannot
    # satisfy the post-turn assertions.
    engine = create_session_engine(f"sqlite:///{tmp_path / 'editor.db'}")
    try:
        yield build_test_sessions_service(engine=engine, data_dir=tmp_path)
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["edge-only", "rename-then-edge", "edge-then-endpoint"])
async def test_tool_history_outlives_an_ineligible_intermediate_graph(
    composer_service_with_real_sessions: ComposerServiceImpl,
    result_session_id: str,
    scenario: str,
    reader: SessionServiceImpl,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    composer = composer_service_with_real_sessions
    sessions = composer._require_sessions_service()
    session_id = UUID(result_session_id)
    seed = _empty_composition_state().with_output(OutputSpec(name="first", plugin="csv", options={}, on_write_failure="discard"))
    seed = seed.with_named_source("source", SourceSpec("csv", "later", {}, "discard"))
    edge = {
        "id": "draw",
        "name": "upsert_edge",
        "arguments": {"id": "connection", "from_node": "source", "to_node": "later", "edge_type": "on_success"},
    }
    rename = {"id": "rename", "name": "set_metadata", "arguments": {"patch": {"name": "Kept"}}}
    first_batch = (rename, edge) if scenario == "rename-then-edge" else (edge,)
    responses = [_fake_llm_response(tool_calls=first_batch)]
    if scenario == "edge-then-endpoint":
        output = {
            "id": "finish",
            "name": "set_output",
            "arguments": {
                "sink_name": "later",
                "plugin": "csv",
                "on_write_failure": "discard",
                "options": {
                    "path": str(tmp_path / "outputs" / result_session_id / "later.csv"),
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
            },
        }
        responses.extend((_fake_llm_response(tool_calls=(output,)), _fake_llm_response(content="The output is connected.")))
    else:
        # Another tool request on the last chance exhausts the real turn budget.
        monkeypatch.setattr(composer, "_max_composition_turns", 1)
        responses.append(_fake_llm_response(tool_calls=({"id": "over-budget", "name": "get_pipeline_state", "arguments": {}},)))

    outcomes: list[AuditOutcome] = []
    persist = sessions.persist_compose_turn_async

    async def observe_commit(**kwargs: Any) -> AuditOutcome:
        outcome = await persist(**kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(sessions, "persist_compose_turn_async", observe_commit)
    monkeypatch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    monkeypatch.setattr(composer._provider_gateway, "_call_llm", _FakeComposeLLM(tuple(responses)))
    async with acquire_compose_context(sessions, session_id) as context:
        prior = await sessions.save_composition_state(
            session_id, checkpoint_data(seed), provenance="session_seed", session_operation_context=context
        )
        turn = composer.compose(
            "Continue editing.",
            [],
            state_from_record(prior),
            session_id=result_session_id,
            current_state_id=str(prior.id),
            session_operation_context=context,
        )
        if scenario == "edge-then-endpoint":
            result = await turn
            assert [item.id for item in result.state.edges] == ["connection"]
            assert [item.name for item in result.state.outputs] == ["first", "later"]
        else:
            with pytest.raises(ComposerConvergenceError) as caught:
                await turn
            assert caught.value.budget_exhausted == "composition"
            failed = caught.value.failed_turn
            assert failed is not None and failed.assistant_message_id == outcomes[0].assistant_id
            assert failed.tool_calls_attempted == failed.tool_responses_persisted == len(first_batch)

    messages = await sessions.get_messages(session_id, limit=None)
    tools = [message for message in messages if message.role == "tool"]
    expected_calls = {"edge-only": ["draw"], "rename-then-edge": ["rename", "draw"], "edge-then-endpoint": ["draw", "finish"]}
    assert [tool.tool_call_id for tool in tools] == expected_calls[scenario]
    for call_id in expected_calls[scenario]:
        evidence = _private_evidence_for_call(composer, result_session_id, call_id)
        assert evidence.result is not None and json.loads(evidence.result.content)["success"] is True

    history = await reader.get_state_versions(session_id)
    assert all(qualify_editable_checkpoint(state_from_record(record)).eligible for record in history)
    assert history[0] == prior
    assert await reader.get_current_state(session_id) == history[-1]
    assert len(outcomes) == (2 if scenario == "edge-then-endpoint" else 1)
    if scenario != "rename-then-edge":
        assert outcomes[0].checkpoint_disposition == "no_new_checkpoint"
        assert outcomes[0].current_state_id == str(prior.id)
        assert outcomes[0].checkpoint is None
    if scenario == "edge-only":
        assert history == [prior]
        assert tools[0].composition_state_id is None
        return

    _, saved = history
    assert saved.version == prior.version + 1 and saved.derived_from_state_id == prior.id
    assert outcomes[-1].checkpoint_disposition == "committed"
    witness = outcomes[-1].checkpoint
    assert witness is not None and witness.state == saved and witness.inserted_state_ids == (saved.id,)
    assert witness.creator_operation_id == context.fence.operation_id
    graph = state_from_record(saved)
    if scenario == "rename-then-edge":
        assert [tool.composition_state_id for tool in tools] == [saved.id, None]
        assert graph.metadata.name == "Kept" and not graph.edges
    else:
        assert [tool.composition_state_id for tool in tools] == [None, saved.id]
        assert [item.id for item in graph.edges] == ["connection"]
        assert [item.name for item in graph.outputs] == ["first", "later"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "duplicate_node_id",
        "duplicate_edge_id",
        "duplicate_output_name",
        "unknown_from",
        "unknown_to",
        "graph_namespace_collision",
        "incremental_collision",
        "edge_id_invalid",
        "source_still_referenced",
    ],
)
async def test_refused_atomic_edit_keeps_the_prior_graph_for_the_next_batch(
    composer_service_with_real_sessions: ComposerServiceImpl,
    result_session_id: str,
    reader: SessionServiceImpl,
    reason: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    composer = composer_service_with_real_sessions
    sessions = composer._require_sessions_service()
    session_id = UUID(result_session_id)
    seed = _empty_composition_state().with_output(OutputSpec(name="first", plugin="csv", options={}, on_write_failure="discard"))
    if reason == "source_still_referenced":
        seed = seed.with_named_source("orders", SourceSpec("csv", "first", {}, "discard"))
        seed = seed.with_edge(EdgeSpec("keep-orders", "orders", "first", "on_success", None))
        tool = "clear_source"
        arguments: dict[str, Any] = {"source_name": "orders"}
    elif reason == "incremental_collision":
        tool = "upsert_node"
        arguments = _valid_pipeline_args()["nodes"][0] | {"id": "first", "on_success": "later"}
    else:
        tool = "set_pipeline"
        builders = {
            "duplicate_node_id": _duplicate_node_args,
            "duplicate_output_name": _duplicate_output_args,
            "duplicate_edge_id": _duplicate_edge_args,
        }
        arguments = builders.get(reason, _valid_pipeline_args)()
        upload = await upload_source(sessions._engine, tmp_path, session_id)
        arguments["source"] = csv_source(upload.id, "source_out")
        for index, sink in enumerate(arguments["outputs"]):
            sink["options"].update(
                path=str(tmp_path / "outputs" / result_session_id / f"{index}.csv"), mode="write", collision_policy="auto_increment"
            )
        if reason in {"unknown_from", "unknown_to"}:
            arguments["edges"][0]["from_node" if reason == "unknown_from" else "to_node"] = "absent"
        elif reason == "graph_namespace_collision":
            arguments["nodes"][0]["id"] = arguments["edges"][0]["to_node"] = "main"
        elif reason == "edge_id_invalid":
            arguments["edges"][0]["id"] = " "

    rejected = {"id": "refuse", "name": tool, "arguments": arguments}
    rename = {"id": "rename", "name": "set_metadata", "arguments": {"patch": {"name": "Kept"}}}
    script = _DraftScript(
        _fake_llm_response(tool_calls=(rejected,)),
        _fake_llm_response(tool_calls=(rename,)),
        _fake_llm_response(content="I kept the existing draft and renamed it."),
    )
    monkeypatch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    monkeypatch.setattr(litellm, "acompletion", script.complete)
    async with acquire_compose_context(sessions, session_id) as context:
        prior = await sessions.save_composition_state(
            session_id, checkpoint_data(seed), provenance="session_seed", session_operation_context=context
        )
        await composer.compose(
            "Continue editing.",
            [],
            state_from_record(prior),
            session_id=result_session_id,
            current_state_id=str(prior.id),
            session_operation_context=context,
        )
    tools = [message for message in await reader.get_messages(session_id, limit=None) if message.role == "tool"]
    assert [message.tool_call_id for message in tools] == ["refuse", "rename"]
    # The persisted transcript redacts free text. Inspect the actual reply
    # supplied to the planner for the repair instructions.
    feedback = script.tails[1]
    assert feedback["role"] == "tool" and feedback["tool_call_id"] == "refuse"
    refusal = json.loads(feedback["content"])
    assert refusal["success"] is False
    expected = "edge_unknown_node" if reason in {"unknown_from", "unknown_to"} else reason
    if reason == "incremental_collision":
        expected = "The name 'first' is used by a node of type transform and an output."
        code = "node_id_collides_with_source_or_sink"
    elif reason == "graph_namespace_collision":
        expected = "The name 'main' is used by a node of type transform and an output."
        code = "node_id_collides_with_source_or_sink"
    else:
        code = "checkpoint_ineligible" if reason == "edge_id_invalid" else expected
    persisted = json.loads(tools[0].content)
    assert persisted["success"] is False
    assert persisted["validation"]["errors"][0]["error_code"] == code
    error = refusal["validation"]["errors"][0]
    assert error["error_code"] == code
    if tool == "clear_source":
        assert "keep-orders" in error["message"]
    else:
        assert expected in error["message"]
    original, saved = await reader.get_state_versions(session_id)
    assert original == prior and saved.derived_from_state_id == prior.id
    assert [message.composition_state_id for message in tools] == [None, saved.id]
    assert await reader.get_current_state(session_id) == saved
    graph = state_from_record(saved)
    assert graph.metadata.name == "Kept"
    assert graph.nodes == seed.nodes and graph.edges == seed.edges
    assert graph.sources == seed.sources and graph.outputs == seed.outputs
