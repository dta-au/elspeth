"""Real-loop coverage for explicit-approval proposal containment.

In ``explicit_approve`` mode every staged composition edit is previewed against
the committed pipeline and recorded with that pipeline as its base. Two such
proposals can never both be accepted: accepting one moves the base and the
other fails the accept-time base check for ever. Until proposals are
cumulative, the loop keeps at most one composition proposal outstanding and
refuses the rest with an ordinary, model-visible tool refusal before any of
them is previewed or published.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.state import CompositionState, ValidationSummary
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.models import blobs_table, chat_messages_table, composition_states_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.tool_calls import execute_tool as real_execute_tool
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _count_rows,
    _fake_llm_response,
    _Harness,
    _harness,
    _incremental_base_state,
    _inline_pipeline_args,
    _persisted_tool_content,
    _raw_fake_llm_response,
    _ScriptedLLM,
    _ScriptedProvider,
    _stored_pipeline_state,
    _tool_turn,
    _valid_pipeline_args,
)

_USER = "proposal-prevalidation-user"


def _metadata_call(call_id: str, name: str) -> dict[str, Any]:
    return {"id": call_id, "name": "set_metadata", "arguments": {"patch": {"name": name}}}


def _tool_feedback(llm: _ScriptedLLM | _ScriptedProvider, snapshot_index: int, call_id: str) -> dict[str, Any]:
    matches = [m for m in llm.message_snapshots[snapshot_index] if m.get("role") == "tool" and m["tool_call_id"] == call_id]
    assert len(matches) == 1
    payload = json.loads(matches[0]["content"])
    assert type(payload) is dict
    return payload


def _persisted_tool_call_ids(harness: _Harness) -> list[str]:
    with harness.engine.connect() as conn:
        return list(
            conn.execute(
                select(chat_messages_table.c.tool_call_id)
                .where(chat_messages_table.c.session_id == harness.session_id)
                .where(chat_messages_table.c.role == "tool")
            ).scalars()
        )


async def _compose(harness: _Harness, llm: _ScriptedLLM, state: Any, message: str = "Change the pipeline.") -> Any:
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm):
        return await harness.service.compose(
            message,
            [],
            state,
            session_id=harness.session_id,
            user_id=_USER,
            user_message_id=harness.user_message_id,
        )


def _assert_refused(payload: dict[str, Any], *, error_code: str, version: int) -> str:
    assert payload["success"] is False
    assert payload["version"] == version
    assert payload["affected_nodes"] == []
    assert "validation_delta" not in payload
    first = payload["validation"]["errors"][0]
    assert first["component"] == "rejected_mutation"
    assert first["error_code"] == error_code
    message = first["message"]
    assert type(message) is str
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second_tool",
    ("set_metadata", "set_pipeline", "set_pipeline_inline"),
    ids=("two-incremental", "incremental-plus-set-pipeline", "incremental-plus-inline-set-pipeline"),
)
async def test_batch_with_two_staged_edits_is_refused_before_effects_then_one_complete_change_stages(
    tmp_path: Path, second_tool: str
) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    second_arguments = {
        "set_metadata": {"patch": {"name": "second"}},
        "set_pipeline": _valid_pipeline_args(tmp_path, metadata_name="second"),
        # The one call type with a pre-publication custody effect: its inline
        # blob must not be materialised for a refused call.
        "set_pipeline_inline": _inline_pipeline_args(tmp_path),
    }[second_tool]
    second_tool = "set_metadata" if second_tool == "set_metadata" else "set_pipeline"
    early_llm = _ScriptedLLM(
        _fake_llm_response(
            tool_calls=(
                _metadata_call("call_first", "first"),
                {"id": "call_state", "name": "get_pipeline_state", "arguments": {}},
                {"id": "call_second", "name": second_tool, "arguments": second_arguments},
            )
        ),
        _fake_llm_response(content="Refused."),
    )
    with (
        patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as handlers,
        patch("elspeth.web.composer.tool_batch.build_set_pipeline_candidate") as builder,
    ):
        refused_result = await _compose(harness, early_llm, state)
    # The discovery call in the same batch still ran; neither staged edit was
    # previewed and no canonical candidate was built.
    assert builder.call_count == 0
    assert [call.args[0] for call in handlers.call_args_list] == ["get_pipeline_state"]

    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert _count_rows(harness.engine, blobs_table) == 0
    assert refused_result.state is state
    for call_id in ("call_first", "call_second"):
        message = _assert_refused(
            _tool_feedback(early_llm, 1, call_id),
            error_code="approval_batch_not_atomic",
            version=state.version,
        )
        # True of every call in the response whatever each one's own outcome,
        # including a sibling refused for malformed arguments.
        assert "carried 2 pipeline-change calls" in message
        assert "None of them was applied and no proposal was recorded" in message
        # By design: under approval, narrow edits go one at a time and a
        # pipeline between narrow changes does not have to validate. The
        # exceptions are set_pipeline and splice_transform: an invalid set_pipeline is refused
        # PREVALIDATION_REJECTED, and a splice_transform whose whole result
        # does not validate is refused, each with no proposal. The text must
        # not promise otherwise or the planner loops on refused changes.
        assert "only one proposal can await the user at a time" in message
        assert "Send the first change alone, then tell the user what follows" in message
        assert "send each next change after the one before it is accepted" in message
        assert (
            "A pipeline between narrow changes does not have to validate: a narrow change that leaves errors is still "
            "recorded as a proposal, and the errors clear with the last change" in message
        )
        assert (
            "A set_pipeline or new insertion with splice_transform must leave the whole pipeline valid, or it is refused with no "
            "proposal; for a splice_transform, that includes errors that were there before it, unless the insertion "
            "repairs them. Some other changes also refuse an invalid node configuration anywhere in the pipeline, "
            "even one already there." in message
        )
        assert "a splice_transform is refused even for errors that were there before it" not in message
        assert "The exceptions are set_pipeline and splice_transform" not in message
        assert "Two changes must leave the whole pipeline valid" not in message
        assert "A set_pipeline replaces the whole pipeline and must validate on its own" not in message
        assert "a change that leaves errors is still recorded as a proposal" not in message
        assert "Use one `set_pipeline` carrying the whole result" not in message
        assert "containing every edit" not in message
        assert "Submit the whole intended result" not in message
        # The file call is not counted and comes first: without this the
        # model recovers with one set_pipeline and the new prompt inline.
        assert "create_blob is not a pipeline change" in message
        assert message.index("in an earlier response, create the file") < message.index("then send the one call")
        assert json.loads(_persisted_tool_content(harness, call_id))["validation"]["errors"][0]["error_code"] == (
            "approval_batch_not_atomic"
        )
    assert _tool_feedback(early_llm, 1, "call_state")["success"] is True
    # One audited outcome per attempted call, in order, none of them advancing the version.
    assert [inv.tool_call_id for inv in refused_result.tool_invocations] == ["call_first", "call_state", "call_second"]
    assert [inv.status for inv in refused_result.tool_invocations] == [
        ComposerToolStatus.FAILED,
        ComposerToolStatus.SUCCESS,
        ComposerToolStatus.FAILED,
    ]
    assert all(inv.version_before == inv.version_after == state.version for inv in refused_result.tool_invocations)
    assert sorted(_persisted_tool_call_ids(harness)) == ["call_first", "call_second", "call_state"]

    # The model's follow-up — one complete provider-authored change — stages exactly one proposal.
    llm = _ScriptedLLM(
        _tool_turn("call_complete", "set_pipeline", _valid_pipeline_args(tmp_path, metadata_name="complete")),
        _fake_llm_response(content="One complete change awaits approval."),
    )
    await _compose(harness, llm, state, "Submit it as one change.")
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [(proposal.tool_call_id, proposal.tool_name, proposal.status) for proposal in proposals] == [
        ("call_complete", "set_pipeline", "pending")
    ]
    assert _count_rows(harness.engine, composition_states_table) == 0


@pytest.mark.asyncio
async def test_a_change_without_usable_arguments_counts_and_gets_its_own_code(tmp_path: Path) -> None:
    """Two changes are refused as a whole. The one whose arguments are no object is told that instead."""
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    broken = {"id": "call_broken", "name": "set_metadata", "arguments": []}
    llm = _ScriptedLLM(
        _fake_llm_response(tool_calls=(_metadata_call("call_whole", "first"), broken)),
        _fake_llm_response(content="Refused."),
    )
    await _compose(harness, llm, state)

    message = _assert_refused(_tool_feedback(llm, 1, "call_whole"), error_code="approval_batch_not_atomic", version=state.version)
    assert "carried 2 pipeline-change calls" in message
    assert _tool_feedback(llm, 1, "call_broken")["error_code"] == "wire_not_object"
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []


@pytest.mark.asyncio
async def test_a_call_outside_the_offer_does_not_count_as_a_pipeline_change(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    sent = [tool for tool in composer_loop_tool_definitions(ToolContractDialect.NONE) if tool["function"]["name"] != "set_pipeline"]
    llm = _ScriptedLLM(
        _fake_llm_response(
            tool_calls=(
                _metadata_call("call_offered", "first"),
                {"id": "call_refused", "name": "set_pipeline", "arguments": _valid_pipeline_args(tmp_path, metadata_name="second")},
            )
        ),
        _fake_llm_response(content="One change awaits your approval."),
    )
    with patch("elspeth.web.composer.service.composer_loop_tool_definitions", return_value=sent):
        await _compose(harness, llm, state)

    assert _tool_feedback(llm, 1, "call_refused")["error_code"] == "tool_not_offered"
    (proposal,) = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert proposal.tool_name == "set_metadata" and proposal.status == "pending"


@pytest.mark.asyncio
async def test_later_provider_round_is_refused_while_a_proposal_is_pending(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    llm = _ScriptedLLM(
        _tool_turn("call_staged", "set_metadata", {"patch": {"name": "staged"}}),
        _tool_turn("call_later", "set_metadata", {"patch": {"name": "later"}}),
        _fake_llm_response(content="The first change awaits approval."),
    )
    with patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as handlers:
        result = await _compose(harness, llm, state)

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [proposal.tool_call_id for proposal in proposals] == ["call_staged"]
    # Only the staged call was previewed; the refused one never reached a handler.
    assert handlers.call_count == 1
    message = _assert_refused(_tool_feedback(llm, 2, "call_later"), error_code="approval_proposal_pending", version=state.version)
    assert str(proposals[0].id) in message
    assert "accept or reject" in message
    assert [inv.tool_call_id for inv in result.tool_invocations] == ["call_staged", "call_later"]
    assert sorted(_persisted_tool_call_ids(harness)) == ["call_later", "call_staged"]
    assert result.state is state


@pytest.mark.asyncio
@pytest.mark.parametrize("later_tool", ("set_metadata", "set_pipeline"))
async def test_later_compose_request_is_refused_while_a_proposal_is_pending_and_admitted_after_rejection(
    tmp_path: Path, later_tool: str
) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    first = _ScriptedLLM(
        _tool_turn("call_staged", "set_metadata", {"patch": {"name": "staged"}}),
        _fake_llm_response(content="The change awaits approval."),
    )
    await _compose(harness, first, state)
    (pending,) = await harness.sessions.list_composition_proposals(UUID(harness.session_id))

    later_arguments = (
        {"patch": {"name": "later"}} if later_tool == "set_metadata" else _valid_pipeline_args(tmp_path, metadata_name="later")
    )
    second = _ScriptedLLM(
        _tool_turn("call_later", later_tool, later_arguments),
        _fake_llm_response(content="A proposal is already waiting."),
    )
    result = await _compose(harness, second, state, "Also rename it.")
    message = _assert_refused(_tool_feedback(second, 1, "call_later"), error_code="approval_proposal_pending", version=state.version)
    assert str(pending.id) in message
    # This pending proposal still sits on the current base, so either decision is open.
    assert "accept or reject" in message
    assert [inv.tool_call_id for inv in result.tool_invocations] == ["call_later"]
    assert [p.id for p in await harness.sessions.list_composition_proposals(UUID(harness.session_id))] == [pending.id]

    # Once the user settles the pending proposal the next single change stages normally.
    await harness.sessions.reject_composition_proposal(
        session_id=UUID(harness.session_id),
        proposal_id=pending.id,
        actor=f"user:{_USER}",
    )
    third = _ScriptedLLM(
        _tool_turn("call_after_reject", later_tool, later_arguments),
        _fake_llm_response(content="The new change awaits approval."),
    )
    await _compose(harness, third, state, "Try again.")
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id), status="pending")
    assert [proposal.tool_call_id for proposal in proposals] == ["call_after_reject"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ("set_metadata", "set_pipeline"))
async def test_single_staged_edit_records_one_proposal_with_truthful_feedback(tmp_path: Path, tool_name: str) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    arguments = {"patch": {"name": "single"}} if tool_name == "set_metadata" else _valid_pipeline_args(tmp_path)
    llm = _ScriptedLLM(_tool_turn("call_single", tool_name, arguments), _fake_llm_response(content="Awaiting approval."))
    result = await _compose(harness, llm, state)

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [(proposal.tool_call_id, proposal.status) for proposal in proposals] == [("call_single", "pending")]
    payload = _tool_feedback(llm, 1, "call_single")
    assert payload["success"] is True
    assert payload["version"] == state.version
    assert set(payload["data"]) == {"status", "proposal_id", "tool_name", "summary", "message"}
    assert payload["data"]["status"] == "APPROVAL_REQUIRED"
    assert payload["data"]["proposal_id"] == str(proposals[0].id)
    message = payload["data"]["message"]
    # The staged result must not read as an applied, validated change.
    assert "recorded" in message
    assert "not been applied" in message
    assert "unchanged current pipeline" in message
    assert "does not validate the proposed change" in message
    assert "accepts or rejects" in message
    assert result.state is state


def _complete_state(tmp_path: Path) -> CompositionState:
    arguments = _valid_pipeline_args(tmp_path)
    return _stored_pipeline_state(arguments, sources={"source": arguments["source"]}, version=7)


def _composer_validation(harness: _Harness, state: CompositionState) -> ValidationSummary:
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    return PolicyCatalogView.for_trained_operator(harness.catalog, snapshot).validate_composition_state(state).validation


# The two halves of the approval teaching in ``approval_batch_not_atomic`` and
# the composer skill: a narrow change may leave the pipeline with errors and is
# still recorded, while a set_pipeline or a splice_transform must leave the
# whole pipeline valid or is refused with no proposal.


@pytest.mark.asyncio
async def test_narrow_change_that_leaves_errors_is_still_recorded_as_a_proposal(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _complete_state(tmp_path)
    assert _composer_validation(harness, state).is_valid is True
    after = state.without_output("main")
    assert after is not None
    assert {entry.error_code for entry in _composer_validation(harness, after).errors} == {
        "no_sinks_configured",
        "source_on_success_dangling",
    }
    llm = _ScriptedLLM(
        _tool_turn("call_narrow", "remove_output", {"sink_name": "main"}),
        _fake_llm_response(content="Awaiting approval."),
    )
    result = await _compose(harness, llm, state)

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [(proposal.tool_call_id, proposal.tool_name, proposal.status) for proposal in proposals] == [
        ("call_narrow", "remove_output", "pending")
    ]
    payload = _tool_feedback(llm, 1, "call_narrow")
    assert payload["success"] is True
    assert payload["data"]["status"] == "APPROVAL_REQUIRED"
    assert payload["data"]["proposal_id"] == str(proposals[0].id)
    assert result.state is state


@pytest.mark.asyncio
async def test_set_pipeline_that_does_not_validate_is_refused_with_no_proposal(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _complete_state(tmp_path)
    partial = _valid_pipeline_args(tmp_path, metadata_name="partial")
    partial["source"]["on_success"] = "unwired"
    llm = _ScriptedLLM(
        _tool_turn("call_partial", "set_pipeline", partial),
        _fake_llm_response(content="Refused."),
    )
    result = await _compose(harness, llm, state)

    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    payload = _tool_feedback(llm, 1, "call_partial")
    # The refusal is carried by status and applied, as the skill teaches; a
    # validation-only rejection keeps the handler's own success flag.
    assert payload["version"] == state.version
    assert payload["data"]["status"] == "PREVALIDATION_REJECTED"
    assert payload["data"]["applied"] is False
    assert payload["affected_nodes"] == []
    assert "validation_delta" not in payload
    assert "Repair the reported validation errors and retry" in payload["data"]["message"]
    assert payload["validation"]["is_valid"] is False
    assert [entry["error_code"] for entry in payload["validation"]["errors"]] == ["source_on_success_dangling"]
    assert result.state is state
    assert _count_rows(harness.engine, composition_states_table) == 0


def _linear_state(tmp_path: Path, *, standing_error: bool) -> CompositionState:
    """source -> t1 -> main, optionally with an orphan transform nothing feeds.

    The orphan's ``node_input_not_reachable`` is an error away from the splice
    site, standing before the splice is sent.
    """
    arguments = _valid_pipeline_args(tmp_path)
    arguments["source"]["on_success"] = "mid"
    nodes: list[dict[str, object]] = [
        {
            "id": "t1",
            "node_type": "transform",
            "plugin": "passthrough",
            "input": "mid",
            "on_success": "main",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}},
        }
    ]
    if standing_error:
        nodes.append(
            {
                "id": "orphan",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "nowhere",
                "on_success": "main",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            }
        )
    arguments["nodes"] = nodes
    return _stored_pipeline_state(arguments, sources={"source": arguments["source"]}, version=7)


@pytest.mark.asyncio
@pytest.mark.parametrize("standing_error", [False, True], ids=["valid_pipeline", "standing_error"])
async def test_splice_is_proposed_only_when_the_whole_result_validates(tmp_path: Path, standing_error: bool) -> None:
    harness = _harness(tmp_path)
    state = _linear_state(tmp_path, standing_error=standing_error)
    standing = {entry.error_code for entry in _composer_validation(harness, state).errors}
    assert standing == ({"node_input_not_reachable"} if standing_error else set())
    # The same valid insertion in both arms; only the pipeline it lands in differs.
    llm = _ScriptedLLM(
        _tool_turn(
            "call_splice",
            "splice_transform",
            {
                "predecessor_id": "source",
                "successor_id": "t1",
                "node": {"id": "ins", "plugin": "passthrough", "options": {"schema": {"mode": "observed"}}, "on_error": "discard"},
            },
        ),
        _fake_llm_response(content="Done."),
    )
    result = await _compose(harness, llm, state)

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    payload = _tool_feedback(llm, 1, "call_splice")
    assert result.state is state
    if not standing_error:
        assert [(proposal.tool_call_id, proposal.tool_name, proposal.status) for proposal in proposals] == [
            ("call_splice", "splice_transform", "pending")
        ]
        assert payload["success"] is True
        assert payload["data"]["status"] == "APPROVAL_REQUIRED"
        return
    # Refused for an error the splice did not add: no proposal, and no
    # rejected_mutation entry after the leading one, which is what the
    # splice_validation_failed guidance tells the planner to read.
    assert proposals == []
    assert payload["success"] is False
    assert payload["version"] == state.version
    errors = [(entry["component"], entry["error_code"]) for entry in payload["validation"]["errors"]]
    assert errors[0] == ("rejected_mutation", "splice_validation_failed")
    assert [code for component, code in errors[1:] if component == "rejected_mutation"] == []
    assert ("node:orphan", "node_input_not_reachable") in errors[1:]


@pytest.mark.asyncio
async def test_auto_commit_batches_and_pending_rows_are_unaffected(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    staged = _ScriptedLLM(
        _tool_turn("call_staged", "set_metadata", {"patch": {"name": "staged"}}),
        _fake_llm_response(content="Awaiting approval."),
    )
    await _compose(harness, staged, state)
    assert len(await harness.sessions.list_composition_proposals(UUID(harness.session_id), status="pending")) == 1

    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id),
        trust_mode="auto_commit",
        density_default="high",
        actor=f"user:{_USER}",
    )
    auto = _ScriptedLLM(
        _fake_llm_response(tool_calls=(_metadata_call("call_auto_1", "auto-one"), _metadata_call("call_auto_2", "auto-two"))),
        _fake_llm_response(content="Done."),
    )
    real_list = harness.sessions.list_composition_proposals

    async def list_without_pending_filter(session_id: UUID, *, status: str | None = None) -> Any:
        # The reused-id preflight legitimately lists every proposal; only the
        # containment's pending-status lookup is forbidden in auto_commit.
        assert status is None, "auto_commit must not consult pending proposals"
        return await real_list(session_id)

    with patch.object(harness.sessions, "list_composition_proposals", new=list_without_pending_filter):
        result = await _compose(harness, auto, state)

    assert result.state.version == state.version + 2
    assert result.state.metadata.name == "auto-two"
    assert _tool_feedback(auto, 1, "call_auto_1")["success"] is True
    assert _tool_feedback(auto, 1, "call_auto_2")["success"] is True
    assert [p.tool_call_id for p in await harness.sessions.list_composition_proposals(UUID(harness.session_id))] == ["call_staged"]


@pytest.mark.asyncio
async def test_destructive_blob_proposals_keep_staging_beside_one_composition_proposal(tmp_path: Path) -> None:
    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    blob_ids = []
    for index in range(2):
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
            blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
                UUID(harness.session_id),
                f"retained-{index}.txt",
                b"original",
                "text/plain",
                created_by="assistant",
                session_operation_context=operation,
                origin=UserRequest(),
            )
        blob_ids.append(str(blob.id))
    llm = _ScriptedLLM(
        _fake_llm_response(
            tool_calls=(
                {"id": "call_blob_0", "name": "delete_blob", "arguments": {"blob_id": blob_ids[0]}},
                _metadata_call("call_metadata", "with-blobs"),
                {"id": "call_blob_1", "name": "delete_blob", "arguments": {"blob_id": blob_ids[1]}},
            )
        ),
        # A pending blob-only proposal does not block this later round, but the
        # pending composition proposal does.
        _tool_turn("call_refused", "set_metadata", {"patch": {"name": str(uuid4())}}),
        _fake_llm_response(content="Awaiting approval."),
    )
    await _compose(harness, llm, state)
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert sorted((proposal.tool_call_id, proposal.tool_name) for proposal in proposals) == [
        ("call_blob_0", "delete_blob"),
        ("call_blob_1", "delete_blob"),
        ("call_metadata", "set_metadata"),
    ]
    message = _assert_refused(_tool_feedback(llm, 2, "call_refused"), error_code="approval_proposal_pending", version=state.version)
    (composition_proposal,) = (proposal for proposal in proposals if proposal.tool_name == "set_metadata")
    assert str(composition_proposal.id) in message


@pytest.mark.asyncio
async def test_pending_proposal_cap_still_bounds_blob_proposals_and_excludes_immediate_calls(tmp_path: Path) -> None:
    """Ten blob deletions sit exactly at the per-turn cap; discovery and ``create_blob`` are not counted."""
    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    deletions = []
    for index in range(10):
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
            blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
                UUID(harness.session_id),
                f"retained-{index}.txt",
                b"original",
                "text/plain",
                created_by="assistant",
                session_operation_context=operation,
                origin=UserRequest(),
            )
        deletions.append({"id": f"call_delete_{index}", "name": "delete_blob", "arguments": {"blob_id": str(blob.id)}})
    llm = _ScriptedProvider(
        _raw_fake_llm_response(
            tool_calls=(
                {"id": "call_state", "name": "get_pipeline_state", "arguments": {}},
                {
                    "id": "call_create_blob",
                    "name": "create_blob",
                    "arguments": {"filename": "immediate.txt", "mime_type": "text/plain", "content": "immediate content"},
                },
                *deletions,
            )
        ),
        _raw_fake_llm_response(content="Awaiting approval."),
    )
    with patch("litellm.acompletion", new=llm.complete):
        result = await harness.service.compose(
            "Change the pipeline.", [], state, session_id=harness.session_id, user_id=_USER, user_message_id=harness.user_message_id
        )
    assert len(result.tool_invocations) == 12
    assert _tool_feedback(llm, 1, "call_create_blob")["success"] is True
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert sorted(proposal.tool_call_id for proposal in proposals) == sorted(call["id"] for call in deletions)
    # The immediate create_blob really allocated its blob beside the ten retained ones.
    assert _count_rows(harness.engine, blobs_table) == 11


@pytest.mark.asyncio
async def test_pending_blob_only_proposal_does_not_block_a_composition_proposal(tmp_path: Path) -> None:
    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
        blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
            UUID(harness.session_id),
            "retained.txt",
            b"original",
            "text/plain",
            created_by="assistant",
            session_operation_context=operation,
            origin=UserRequest(),
        )
    llm = _ScriptedLLM(
        _tool_turn("call_blob", "delete_blob", {"blob_id": str(blob.id)}),
        _tool_turn("call_metadata", "set_metadata", {"patch": {"name": "after-blob"}}),
        _fake_llm_response(content="Awaiting approval."),
    )
    await _compose(harness, llm, state)
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [proposal.tool_call_id for proposal in proposals] == ["call_blob", "call_metadata"]


@pytest.mark.asyncio
async def test_stale_pending_proposal_is_named_as_reject_only(tmp_path: Path) -> None:
    """A pending proposal drawn against an earlier state can never be accepted, so the refusal must not offer that."""
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    seed = CompositionStateData(
        sources={},
        nodes=[],
        edges=[],
        outputs=[],
        metadata_={"name": "Untitled Pipeline", "description": ""},
        is_valid=False,
    )
    earlier = await harness.sessions.save_composition_state(UUID(harness.session_id), seed, provenance="session_seed")
    stale = await harness.sessions.create_composition_proposal(
        session_id=UUID(harness.session_id),
        tool_call_id="call_stale_leftover",
        tool_name="set_metadata",
        summary="Earlier proposal.",
        rationale="Drawn against a state that is no longer the base of this request.",
        affects=("metadata",),
        arguments_json={"patch": {"name": "stale"}},
        arguments_redacted_json={"patch": "<metadata-patch:name>"},
        base_state_id=earlier.id,
        actor="test",
    )
    llm = _ScriptedLLM(
        _tool_turn("call_blocked", "set_metadata", {"patch": {"name": "blocked"}}),
        _fake_llm_response(content="An old proposal is in the way."),
    )
    # The session has since moved to a newer state, which this request composes against.
    current = await harness.sessions.save_composition_state(UUID(harness.session_id), seed, provenance="session_seed")
    assert current.id != earlier.id
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm):
        await harness.service.compose(
            "Rename it.",
            [],
            state,
            session_id=harness.session_id,
            current_state_id=str(current.id),
            user_id=_USER,
            user_message_id=harness.user_message_id,
        )
    message = _assert_refused(_tool_feedback(llm, 1, "call_blocked"), error_code="approval_proposal_pending", version=state.version)
    assert str(stale.id) in message
    assert "can no longer be accepted" in message
    assert "must reject it" in message
    assert "accept or reject" not in message


@pytest.mark.asyncio
async def test_baseless_pending_proposal_is_reject_only_once_a_state_exists(tmp_path: Path) -> None:
    """A graph proposal staged before the session had a state cannot be accepted once one exists.

    The accept route refuses it (the stored call never saw the state that now
    exists), so the refusal must not offer accepting it.
    """
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    baseless = await harness.sessions.create_composition_proposal(
        session_id=UUID(harness.session_id),
        tool_call_id="call_baseless_leftover",
        tool_name="set_metadata",
        summary="Proposal staged before any saved state.",
        rationale="Its base is no state at all.",
        affects=("metadata",),
        arguments_json={"patch": {"name": "baseless"}},
        arguments_redacted_json={"patch": "<metadata-patch:name>"},
        base_state_id=None,
        actor="test",
    )
    seed = CompositionStateData(
        sources={},
        nodes=[],
        edges=[],
        outputs=[],
        metadata_={"name": "Untitled Pipeline", "description": ""},
        is_valid=False,
    )
    current = await harness.sessions.save_composition_state(UUID(harness.session_id), seed, provenance="session_seed")
    llm = _ScriptedLLM(
        _tool_turn("call_blocked", "set_metadata", {"patch": {"name": "blocked"}}),
        _fake_llm_response(content="An old proposal is in the way."),
    )
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm):
        await harness.service.compose(
            "Rename it.",
            [],
            state,
            session_id=harness.session_id,
            current_state_id=str(current.id),
            user_id=_USER,
            user_message_id=harness.user_message_id,
        )
    message = _assert_refused(_tool_feedback(llm, 1, "call_blocked"), error_code="approval_proposal_pending", version=state.version)
    assert str(baseless.id) in message
    assert "can no longer be accepted" in message
    assert "must reject it" in message
    assert "accept or reject" not in message
