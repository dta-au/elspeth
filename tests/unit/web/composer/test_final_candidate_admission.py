"""An intermediate edge can await its endpoint, a final editor checkpoint cannot."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import litellm
import pytest

from elspeth.web.composer._compose_loop_carriers import _AdmittedLLMCompletion
from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.protocol import ComposerConvergenceError, ComposerResult
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec

from ._helpers import _clean_advisor_checkpoint
from .conftest import _empty_composition_state, _fake_llm_response, _FakeLLMResponse

_EDGE = _fake_llm_response(
    tool_calls=(
        {
            "id": "call_edge",
            "name": "upsert_edge",
            "arguments": {"id": "next_edge", "from_node": "step", "to_node": "later", "edge_type": "on_success"},
        },
    )
)
_DONE = _fake_llm_response(content="The draft is ready to inspect.")


class _DraftScript:
    def __init__(self, *responses: _FakeLLMResponse) -> None:
        self.responses = iter(responses)
        self.states: list[CompositionState] = []
        self.tails: list[dict[str, Any]] = []
        self.replies: list[dict[str, dict[str, Any]]] = []

    async def complete(self, **kwargs: Any) -> litellm.ModelResponse:
        messages = kwargs["messages"]
        pending: list[str] = []
        replies: dict[str, dict[str, Any]] = {}
        for row in messages:
            if pending:
                assert row["role"] == "tool"
                call_id = pending.pop(0)
                assert row["tool_call_id"] == call_id
                assert call_id not in replies
                replies[call_id] = dict(row)
            else:
                assert row["role"] != "tool"
                if row["role"] == "assistant":
                    pending = [call["id"] for call in row.get("tool_calls") or ()]
        assert not pending
        self.replies.append(replies)
        self.tails.append(dict(messages[-1]))
        message = next(self.responses, _DONE).choices[0].message
        calls = [
            {"id": call.id, "type": "function", "function": {"name": call.function.name, "arguments": call.function.arguments}}
            for call in message.tool_calls or ()
        ]
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[
                {
                    "message": {"role": "assistant", "content": message.content, "tool_calls": calls or None},
                    "finish_reason": "tool_calls" if calls else "stop",
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        )

    def edge_reply(self) -> dict[str, Any]:
        reply = self.replies[1]["call_edge"]
        payload = json.loads(reply["content"])
        assert type(payload) is dict
        return payload

    def assert_repair_request(self) -> None:
        assert self.tails[2]["role"] == "user"
        assert "edge_unknown_node" in self.tails[2]["content"]

    def assert_edge_first(self) -> None:
        assert self.states[1].version == self.states[0].version + 1
        assert [edge.id for edge in self.states[1].edges] == ["next_edge"]
        assert qualify_editable_checkpoint(self.states[1]).reason_codes == ("edge_unknown_node",)
        assert self.edge_reply()["success"] is True


@pytest.fixture
def draft_service(fake_composer_service: ComposerServiceImpl, monkeypatch: pytest.MonkeyPatch) -> ComposerServiceImpl:
    monkeypatch.setattr(fake_composer_service._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    return fake_composer_service


async def _compose(service: ComposerServiceImpl, session_id: str, script: _DraftScript, monkeypatch: pytest.MonkeyPatch) -> ComposerResult:
    # Start on the incremental editing surface with an existing, incomplete draft.
    initial = _empty_composition_state().with_output(OutputSpec(name="first", plugin="csv", options={}, on_write_failure="discard"))
    initial = initial.with_node(
        NodeSpec("step", "transform", "passthrough", "rows", "later", "discard", {}, None, None, None, None, None, None)
    )
    assert qualify_editable_checkpoint(initial).eligible
    # Observe the provisional state while keeping actual provider admission,
    # audit and settlement. Only the SDK response is scripted.
    call = service._provider_gateway._call_llm

    async def observe(*args: Any, **kwargs: Any) -> _AdmittedLLMCompletion:
        state = kwargs["credential_state"]
        assert isinstance(state, CompositionState)
        script.states.append(state)
        return await call(*args, **kwargs)

    monkeypatch.setattr(service._provider_gateway, "_call_llm", observe)
    monkeypatch.setattr(litellm, "acompletion", script.complete)
    return await service.compose("Edit the draft.", [], initial, session_id=session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [1, 5], ids=["last-chance", "ordinary"])
async def test_impossible_final_draft_does_not_converge(
    draft_service: ComposerServiceImpl, result_session_id: str, monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    monkeypatch.setattr(draft_service, "_max_composition_turns", budget)
    script = _DraftScript(_EDGE, _DONE)
    with pytest.raises(ComposerConvergenceError) as caught:
        await _compose(draft_service, result_session_id, script, monkeypatch)
    script.assert_edge_first()
    assert caught.value.budget_exhausted == "composition"
    assert caught.value.partial_state == script.states[1]
    call_ids = [call.call_id for call in caught.value.llm_calls]
    assert len(set(call_ids)) == len(call_ids) == len(script.tails) == len(script.states)
    rows = await draft_service._require_sessions_service().get_messages(UUID(result_session_id), limit=None)
    recorded = [
        envelope["call"]["call_id"]
        for row in rows
        if row.role == "audit"
        for envelope in row.tool_calls or ()
        if envelope["_kind"] == "llm_call_audit"
    ]
    assert recorded == call_ids
    if budget > 1:
        script.assert_repair_request()
    else:
        assert script.tails[1]["role"] == "system"
        assert "Editing has ended" in script.tails[1]["content"]


@pytest.mark.asyncio
async def test_rejected_final_draft_can_be_repaired_in_the_same_turn(
    draft_service: ComposerServiceImpl, result_session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    remove = _fake_llm_response(tool_calls=({"id": "call_remove", "name": "remove_edge", "arguments": {"id": "next_edge"}},))
    script = _DraftScript(_EDGE, _DONE, remove, _fake_llm_response(content="I removed the unfinished connection."))
    result = await _compose(draft_service, result_session_id, script, monkeypatch)
    script.assert_edge_first()
    script.assert_repair_request()
    assert script.states[2] == script.states[1]
    assert result.state.version == script.states[1].version + 1
    assert not result.state.edges
    assert qualify_editable_checkpoint(result.state).eligible


@pytest.mark.asyncio
async def test_edge_then_endpoint_in_separate_batches_is_an_editable_incomplete_draft(
    draft_service: ComposerServiceImpl, result_session_id: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    endpoint = _fake_llm_response(
        tool_calls=(
            {
                "id": "call_output",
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
            },
        )
    )
    script = _DraftScript(_EDGE, endpoint, _DONE)
    result = await _compose(draft_service, result_session_id, script, monkeypatch)
    script.assert_edge_first()
    assert result.state.version == script.states[1].version + 1
    assert result.state.edges == script.states[1].edges
    assert [output.name for output in result.state.outputs] == ["first", "later"]
    assert not result.state.sources
    assert qualify_editable_checkpoint(result.state).eligible


@pytest.mark.asyncio
async def test_only_corrected_edge_can_be_staged_for_explicit_approval(
    draft_service: ComposerServiceImpl, result_session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = draft_service._require_sessions_service()
    session_id = UUID(result_session_id)
    await sessions.update_composer_preferences(session_id, trust_mode="explicit_approve", density_default="high", actor="user:alice")
    corrected = _fake_llm_response(
        tool_calls=(
            {
                "id": "call_corrected",
                "name": "upsert_edge",
                "arguments": {"id": "next_edge", "from_node": "step", "to_node": "first", "edge_type": "on_success"},
            },
        )
    )
    script = _DraftScript(_EDGE, corrected, _DONE)
    result = await _compose(draft_service, result_session_id, script, monkeypatch)
    proposals = await sessions.list_composition_proposals(session_id)
    assert [proposal.tool_call_id for proposal in proposals] == ["call_corrected"]
    assert script.edge_reply()["success"] is False
    assert "checkpoint_ineligible" in script.replies[1]["call_edge"]["content"]
    assert "edge_unknown_node" in script.replies[1]["call_edge"]["content"]
    assert script.states[0] == script.states[1] == result.state
    assert not result.state.edges
