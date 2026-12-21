"""A failed turn may keep an unfinished draft only if it can be edited again."""

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.protocol import ComposerConvergenceError, ComposerPluginCrashError, ComposerRuntimePreflightError
from elspeth.web.composer.state import EdgeSpec, PipelineMetadata, SourceSpec
from elspeth.web.required_work import RequiredWorkSource
from elspeth.web.sessions.composer_app_services import composer_app_services
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.routes import _helpers
from tests.unit.web.sessions.test_routes import (
    _EMPTY_STATE,
    _llm_call,
    _llm_call_audit_rows,
    _make_app,
    _make_composer_mock,
    _save_test_composition_state,
)
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines
from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job
from tests.unit.web.sessions.test_unwind_persist_forensics import _tool_invocation


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["convergence", "plugin_crash", "preflight"])
@pytest.mark.parametrize("required", [False, True], ids=["direct", "running-turn"])
@pytest.mark.parametrize("eligible", [False, True], ids=["dangling-edge", "unfinished"])
async def test_failed_turn_keeps_only_editable_partial_checkpoints(tmp_path: Path, arm: str, required: bool, eligible: bool) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Recovery", "local")
    prior = await _save_test_composition_state(service, session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    # A source without its eventual consumer is editable. A drawn edge to a
    # nonexistent endpoint cannot be reconstructed by the editor.
    candidate = replace(
        _EMPTY_STATE,
        version=prior.version + 1,
        metadata=PipelineMetadata(name="Partial"),
        sources={"input": SourceSpec("csv", "unfinished", {}, "discard")},
        edges=() if eligible else (EdgeSpec("e", "input", "missing", "on_success", None),),
    )
    assert qualify_editable_checkpoint(candidate).reason_codes == (() if eligible else ("edge_unknown_node",))
    call = _llm_call()
    tool = _tool_invocation("list_sources")
    if arm == "convergence":
        failure = ComposerConvergenceError(
            3, budget_exhausted="composition", partial_state=candidate, llm_calls=(call,), tool_invocations=(tool,)
        )
        handler = _helpers._handle_convergence_error
    elif arm == "plugin_crash":
        failure = ComposerPluginCrashError(
            original_exc=ValueError("plugin"), partial_state=candidate, llm_calls=(call,), tool_invocations=(tool,)
        )
        handler = _helpers._handle_plugin_crash
    else:
        failure = ComposerRuntimePreflightError(
            original_exc=ValueError("preflight"), partial_state=candidate, llm_calls=(call,), tool_invocations=(tool,)
        )
        handler = _helpers._handle_runtime_preflight_failure

    composer = _make_composer_mock()
    composer.compose.side_effect = failure
    app.state.composer_service = composer
    async with _running_job(app, service, session.id, kind="compose_message", content="Continue.") as job:
        if required:
            with pytest.raises(HTTPException) as refused:
                await _run(app, job)
            assert refused.value.status_code == (422 if arm == "convergence" else 500)
            body = refused.value.detail
            assert job.observation.audit_cohort_durable
        else:
            services = composer_app_services(app)
            body = await handler(
                failure,
                service,
                session.id,
                "alice",
                "partial",
                prior.id,
                settings=services.settings,
                secret_service=services.scoped_secret_resolver,
                plugin_snapshot=services.plugin_snapshot_for_user_id("alice"),
                profile_registry=services.operator_profile_registry,
                catalog=services.catalog_service,
                session_operation_context=job.lease.context,
            )
        assert body["error_type"] == ("convergence" if arm == "convergence" else "composer_plugin_error")
        if arm == "convergence":
            assert body["budget_exhausted"] == "composition" and body["turns_used"] == 3
        else:
            assert ("tool call" if arm == "plugin_crash" else "runtime preflight") in body["detail"]
        assert "partial_state_save_failed" not in body and "partial_state_save_error" not in body

        history = await service.get_state_versions(session.id)
        if eligible:
            original, saved = history
            assert original == prior
            assert saved.version == candidate.version and saved.metadata_["name"] == "Partial"
            assert body["partial_state"]["id"] == str(saved.id)
            with service._engine.connect() as conn:
                provenance = conn.scalar(
                    select(composition_states_table.c.provenance).where(composition_states_table.c.id == str(saved.id))
                )
            assert provenance == f"{arm}_persist"
        else:
            assert history == [prior]
            assert "partial_state" not in body
        assert await service.get_current_state(session.id) == history[-1]
        if required:
            work = job.observation.required_work
            assert work is not None
            partial = [ticket for ticket in work.tickets if ticket.key.source is RequiredWorkSource.RECOVERY_PARTIAL_STATE_SQL]
            assert len(partial) == int(eligible)

    messages = await service.get_messages(session.id, limit=None)
    ((llm_row, envelope),) = _llm_call_audit_rows(messages)
    assert envelope["call"]["call_id"] == call.call_id
    assert llm_row.composition_state_id == prior.id
    (tool_row,) = [m for m in messages if m.role == "audit" and m.tool_calls and m.tool_calls[0]["_kind"] == "audit"]
    assert tool_row.tool_calls[0]["invocation"]["tool_call_id"] == tool.tool_call_id
    assert tool_row.composition_state_id == (history[-1].id if eligible else None)
