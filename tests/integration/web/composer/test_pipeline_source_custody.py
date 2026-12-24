"""Source binding parity through the production Composer dispatch paths."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import Engine, select

from elspeth.contracts.composer_planner_audit import ComposerPlannerAttemptOutcome
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.pipeline_custody import prepare_pipeline_custody
from elspeth.web.composer.pipeline_planner import PlannerCustodyConfig
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.tools import ToolResult, build_set_pipeline_candidate
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
from elspeth.web.sessions.models import blobs_table, composition_proposals_table, composition_states_table
from tests.integration.web.composer import test_freeform_proposal_prevalidation as approval
from tests.integration.web.composer.test_pipeline_custody import _arguments, _prepared
from tests.unit.web.composer.conftest import _fake_llm_response
from tests.unit.web.composer.test_pipeline_planner import (
    _inline_pipeline,
    _plan,
    _response_with_call_id,
    _ScriptedCompletion,
    _session_context,
)
from tests.unit.web.composer.test_set_pipeline_candidate import _linear_args, _structured_llm_args, _trained_context
from tests.unit.web.composer.test_tools import (
    _blob_operation,
    _empty_state,
    _session_engine_with_session,
    _verbatim_blob_context,
    execute_tool,
)

_EXISTING_ID = "85e1fec4-8a52-4ee2-af3f-9323a4261b0e"


def _custody(tmp_path: Path, engine: Engine) -> PlannerCustodyConfig:
    return PlannerCustodyConfig(
        data_dir=str(tmp_path), session_engine=engine, max_storage_per_session=1_000_000, secret_service=None, runtime_preflight=None
    )


def _assert_only_blob(engine: Engine, session_id: str, ref: str, content: str) -> None:
    with engine.connect() as conn:
        row = conn.execute(select(blobs_table)).one()
    assert row.id == ref and row.session_id == session_id and row.status == "ready"
    assert Path(row.storage_path).read_text(encoding="utf-8") == content


@pytest.mark.parametrize("blob_id", [None, _EXISTING_ID], ids=["null", "ambiguous"])
def test_direct_dispatch_commits_only_the_admitted_source(tmp_path: Path, blob_id: str | None) -> None:
    engine, session_id = _session_engine_with_session()
    args = _inline_pipeline(tmp_path)
    args["source"]["blob_id"] = blob_id
    content = args["source"]["inline_blob"]["content"]
    provenance = _verbatim_blob_context(engine, session_id, content)
    state = _empty_state()
    catalog = create_catalog_service()
    with _blob_operation(engine, session_id) as (authority, operation):

        def dispatch(candidate: dict[str, Any]) -> ToolResult:
            return execute_tool(
                "set_pipeline",
                candidate,
                state,
                catalog,
                validate_arguments=True,
                raise_schema_argument_errors=True,
                data_dir=str(tmp_path),
                session_engine=engine,
                session_id=session_id,
                session_operation_authority=authority,
                session_operation_context=operation,
                **provenance,
            )

        if blob_id is not None:
            rejected = dispatch(args)
            assert not rejected.success and rejected.updated_state is state
            assert [(e.error_code, e.rejected_component) for e in rejected.validation.errors] == [("source_binding_ambiguous", "source")]
            assert approval._count_rows(engine, blobs_table) == 0
            assert not (tmp_path / "blobs").exists()
            args = _inline_pipeline(tmp_path)
        result = dispatch(args)
    assert result.success and result.validation.is_valid, result.validation.errors
    assert isinstance(result.data, Mapping)
    inline = result.data["inline_blob"]
    assert isinstance(inline, Mapping)
    ref = result.updated_state.sources["source"].options["blob_ref"]
    assert ref == inline["blob_id"]
    assert inline["originated_in"] == "this_tool_call"
    _assert_only_blob(engine, session_id, ref, content)
    assert content.splitlines()[-1] not in str(result.to_dict())


@pytest.mark.asyncio
async def test_planner_accepts_prompt_file_with_null_source_inline_blob(tmp_path: Path) -> None:
    engine, origin = await _session_context()
    args = _structured_llm_args(tmp_path)
    source_path = str(tmp_path / "blobs" / origin.session_id / "input.csv")
    args["source"]["options"]["path"] = source_path
    args["source"]["inline_blob"] = None
    prompt = "Classify this source field. " * 30
    args["nodes"][0]["options"]["prompt_template"] = {
        "inline_blob": {"filename": "classify.txt", "mime_type": "text/plain", "content": prompt}
    }
    completion = _ScriptedCompletion(_response_with_call_id("prompt-call", "emit_pipeline_proposal", {"pipeline": args}))
    result = await _plan(
        tmp_path=tmp_path,
        tool_context=_trained_context(data_dir=tmp_path),
        completion=completion,
        originating_message=origin,
        custody_config=_custody(tmp_path, engine),
    )

    assert result.proposal.repair_count == 0
    pipeline = deep_thaw(result.proposal.pipeline)
    assert pipeline["source"]["options"]["path"] == source_path
    assert "blob_ref" not in result.candidate_state.sources["source"].options
    marker = pipeline["nodes"][0]["options"]["prompt_template"]
    assert marker["mode"] == "inline_content"
    assert marker["blob_ref"] == result.candidate_state.nodes[0].options["prompt_template"]["blob_ref"]
    assert prompt not in str(pipeline)
    _assert_only_blob(engine, origin.session_id, marker["blob_ref"], prompt)


@pytest.mark.asyncio
@pytest.mark.parametrize("blob_id", [None, _EXISTING_ID], ids=["null", "ambiguous"])
async def test_planner_materializes_only_the_admitted_source(tmp_path: Path, blob_id: str | None) -> None:
    engine, origin = await _session_context()
    draft = _inline_pipeline(tmp_path)
    draft["source"]["blob_id"] = blob_id
    accepted = draft
    if blob_id is not None:
        accepted = _inline_pipeline(tmp_path)
        draft["source"]["inline_blob"]["content"] = "name,score\nrejected_source_value,42\n"
    replies = [_response_with_call_id("draft", "emit_pipeline_proposal", {"pipeline": draft})]
    if blob_id is not None:
        replies.append(_response_with_call_id("repair", "emit_pipeline_proposal", {"pipeline": accepted}))
    completion = _ScriptedCompletion(*replies)
    recorder = BufferingRecorder()

    result = await _plan(
        tmp_path=tmp_path,
        tool_context=_trained_context(data_dir=tmp_path),
        completion=completion,
        recorder=recorder,
        originating_message=origin,
        custody_config=_custody(tmp_path, engine),
    )

    assert len(completion.requests) == len(replies)
    expected = [ComposerPlannerAttemptOutcome.ACCEPTED]
    if blob_id is not None:
        expected.insert(0, ComposerPlannerAttemptOutcome.CANDIDATE_REJECTED)
        raw = completion.requests[1]["messages"][-1]["content"]
        assert "rejected_source_value" not in raw
        feedback = json.loads(raw)
        assert feedback["success"] is False
        assert [e["error_code"] for e in feedback["validation"]["errors"]] == ["source_binding_ambiguous"]
    assert [attempt.outcome for attempt in recorder.planner_attempts] == expected
    assert result.proposal.repair_count == len(replies) - 1
    source = deep_thaw(result.proposal.pipeline)["source"]
    assert "inline_blob" not in source
    assert UUID(source["blob_id"]).version == 5
    assert result.candidate_state.sources["source"].options["blob_ref"] == source["blob_id"]
    _assert_only_blob(engine, origin.session_id, source["blob_id"], accepted["source"]["inline_blob"]["content"])
    assert approval._count_rows(engine, composition_proposals_table) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("blob_id", [None, _EXISTING_ID], ids=["null", "ambiguous"])
async def test_explicit_approval_stages_only_the_admitted_source(tmp_path: Path, blob_id: str | None) -> None:
    harness = approval._harness(tmp_path)
    state = approval._incremental_base_state(tmp_path)
    args = approval._inline_pipeline_args(tmp_path)
    args["source"]["blob_id"] = blob_id
    canary = "private_source_value"
    args["source"]["inline_blob"]["content"] = f"value\n{canary}\n"
    replies = [approval._raw_tool_turn("call_draft", "set_pipeline", args)]
    accepted = args
    if blob_id is not None:
        accepted = approval._inline_pipeline_args(tmp_path)
        replies.append(approval._raw_tool_turn("call_repair", "set_pipeline", accepted))
    provider = approval._ScriptedProvider(*replies, _fake_llm_response(content="The pipeline is pending approval."))

    with approval._approval_job(harness) as context, patch("litellm.acompletion", new=provider.complete):
        result = await harness.service.compose(
            "Build a reviewed pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )

    assert result.state is state
    assert len(provider.message_snapshots) == len(replies) + 1
    if blob_id is not None:
        feedback = next(message for message in provider.message_snapshots[1] if message.get("tool_call_id") == "call_draft")
        for raw in (feedback["content"], approval._persisted_tool_content(harness, "call_draft")):
            assert canary not in raw
            refusal = json.loads(raw)
            assert refusal["success"] is False
            assert [e["error_code"] for e in refusal["validation"]["errors"]] == ["source_binding_ambiguous"]

    (proposal,) = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert proposal.tool_call_id == ("call_draft" if blob_id is None else "call_repair")
    assert proposal.status == "pending"
    source = deep_thaw(proposal.arguments_json)["source"]
    redacted = deep_thaw(proposal.arguments_redacted_json)
    assert "inline_blob" not in source
    assert "inline_blob" not in redacted["source"]
    assert redacted["source"]["blob_id"] == source["blob_id"]
    assert canary not in json.dumps(redacted)
    assert canary not in json.dumps(provider.message_snapshots[1:])
    assert UUID(source["blob_id"]).version == 5
    content = accepted["source"]["inline_blob"]["content"]
    # Generated data remains available for the user's private source review.
    (review,) = source["options"][INTERPRETATION_REQUIREMENTS_KEY]
    assert review["kind"] == "invented_source"
    assert review["user_term"] == "inline_source_data"
    assert review["status"] == "pending" and review["draft"] == content
    _assert_only_blob(harness.engine, harness.session_id, source["blob_id"], content)
    assert approval._count_rows(harness.engine, composition_states_table) == 0


@pytest.mark.parametrize("member", ["source", "inline_blob", "options"])
def test_malformed_source_rejected_at_dispatch(tmp_path: Path, member: str) -> None:
    args = _inline_pipeline(tmp_path)
    container = args if member == "source" else args["source"]
    container[member] = ["rejected_source_value"]
    with pytest.raises(ToolArgumentError) as exc:
        execute_tool(
            "set_pipeline",
            args,
            _empty_state(),
            create_catalog_service(),
            data_dir=str(tmp_path),
            validate_arguments=True,
            raise_schema_argument_errors=True,
        )
    assert exc.value.argument == "set_pipeline arguments"
    assert exc.value.actual_type == "invalid_schema"
    assert exc.value.code == "schema_validation"
    assert "rejected_source_value" not in str(exc.value)
    assert not (tmp_path / "blobs").exists()


@pytest.mark.parametrize("blob_ref", [None, _EXISTING_ID])
def test_manual_blob_ref_is_not_a_source_binding(tmp_path: Path, blob_ref: str | None) -> None:
    args = _inline_pipeline(tmp_path)
    args["source"]["options"]["blob_ref"] = blob_ref
    state = _empty_state()
    result = execute_tool(
        "set_pipeline",
        args,
        state,
        create_catalog_service(),
        data_dir=str(tmp_path),
        validate_arguments=True,
        raise_schema_argument_errors=True,
    )
    assert not result.success and result.updated_state is state
    assert [(e.error_code, e.rejected_component) for e in result.validation.errors] == [("plugin_options_invalid", "source")]
    assert not (tmp_path / "blobs").exists()


@pytest.mark.parametrize("blob_id", [_EXISTING_ID, ""])
def test_custody_still_refuses_ambiguous_prepared_source(tmp_path: Path, blob_id: str) -> None:
    prepared = _prepared(tmp_path)
    args = _arguments()
    source = args["source"]
    assert isinstance(source, dict)
    source["blob_id"] = blob_id
    with pytest.raises(AuditIntegrityError, match="both blob_id and inline_blob"):
        prepare_pipeline_custody(
            ReceivedToolArguments(args), prepared, session_id=prepared.storage_path.parent.name, max_storage_per_session=1_000_000
        )
    assert not prepared.storage_path.parent.exists()


def test_plain_source_accepts_null_blob_id_without_inline_member(tmp_path: Path) -> None:
    args = _linear_args(tmp_path)
    args["source"]["blob_id"] = None
    assert "inline_blob" not in args["source"]
    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))
    assert candidate.acceptable, candidate.result.validation.errors
    assert candidate.prepared_inline_blob is None
    options = candidate.result.updated_state.sources["source"].options
    assert options["path"] == args["source"]["options"]["path"]
    assert "blob_ref" not in options


def test_ready_source_accepts_null_inline_blob_without_a_second_write(tmp_path: Path) -> None:
    engine, session_id = _session_engine_with_session()
    catalog = create_catalog_service()
    args = _inline_pipeline(tmp_path)
    content = args["source"]["inline_blob"]["content"]
    provenance = _verbatim_blob_context(engine, session_id, content)
    with _blob_operation(engine, session_id) as (authority, operation):
        dispatch: dict[str, Any] = {
            "data_dir": str(tmp_path),
            "session_engine": engine,
            "session_id": session_id,
            "session_operation_authority": authority,
            "session_operation_context": operation,
            "validate_arguments": True,
            "raise_schema_argument_errors": True,
            **provenance,
        }
        created = execute_tool("set_pipeline", args, _empty_state(), catalog, **dispatch)
        assert created.success, created.validation.errors
        original = created.updated_state.sources["source"].options
        ref = original["blob_ref"]
        _assert_only_blob(engine, session_id, ref, content)

        retry = _inline_pipeline(tmp_path)
        retry["source"].update(blob_id=ref, inline_blob=None)
        rebound = execute_tool("set_pipeline", retry, created.updated_state, catalog, **dispatch)

    assert rebound.success and rebound.validation.is_valid, rebound.validation.errors
    options = rebound.updated_state.sources["source"].options
    assert options["blob_ref"] == ref
    assert options["path"] == original["path"]
    assert isinstance(rebound.data, Mapping)
    assert "source_blob" in rebound.data and "inline_blob" not in rebound.data
    _assert_only_blob(engine, session_id, ref, content)


def test_null_inline_member_does_not_hide_a_residual_inline_value(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path)
    args = _arguments()
    args["nodes"] = [{"inline_blob": None, "options": {"prompt_template": {"inline_blob": {}}}}]
    with pytest.raises(AuditIntegrityError, match="rewrite left an inline_blob"):
        prepare_pipeline_custody(
            ReceivedToolArguments(args), prepared, session_id=prepared.storage_path.parent.name, max_storage_per_session=1_000_000
        )
    assert not prepared.storage_path.parent.exists()
