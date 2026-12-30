"""Legacy accept terminalizes unusable arguments, content-identical changes and unshown required controls."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.proposal_admission import staged_display
from tests.helpers.tool_calls import execute_tool
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.composer.test_planner_authoring_aids import _empty_state, _guardrail_profile_view
from tests.unit.web.composer.test_queue_scope_admission import QUEUE, SCOPE, complete_queue, private_snapshot, scope_message
from tests.unit.web.composer.test_required_control_autowire import _bare_llm_candidate, _with_authored_controls
from tests.unit.web.sessions.routes.composer.test_proposal_accept_preflight_failure import _set_pipeline_arguments
from tests.unit.web.sessions.test_blob_proposal_accept import _save_composition_state
from tests.unit.web.sessions.test_routes import (
    _async_return,
    _compose_session_operation_context,
    _create_test_composition_proposal,
    _make_app,
)

from elspeth.contracts.composer_admission import AdmittedOperation, require_same_change
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.composer.state import CompositionState
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution._validation_authoring import lower_plugin_policy
from elspeth.web.execution._validation_model import PhaseFailure
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.plugin_policy.coverage import control_coverage_findings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.protocol import CompositionStateData, ProposalStateConflictError, StaleComposeStateError
from elspeth.web.sessions.routes.composer import proposals as routes

# Bounds each wait in the legacy-refusal cancellation test. Its first case in a
# fresh process under branch coverage measured 3.7-4.1 s of call time (0.76 s
# without coverage), most of it before the gate is entered. 20 s leaves about
# 5x that and stays below the 30 s session-operation lease the route holds, so
# a hang fails here before that lease can lapse.
_HANG_GUARD_SECONDS = 20.0


def _proposal(
    service: Any,
    session_id: UUID,
    tool_name: str,
    arguments: dict[str, Any],
    base_state_id: UUID | None = None,
    *,
    user_message_id: UUID | None = None,
) -> Any:
    return asyncio.run(
        _create_test_composition_proposal(
            service,
            session_id=session_id,
            tool_call_id=f"call_{tool_name}",
            tool_name=tool_name,
            summary="Legacy change",
            rationale="Operator requested change",
            affects=("graph",),
            arguments_json=arguments,
            arguments_redacted_json=staged_display(tool_name, arguments),
            base_state_id=base_state_id,
            actor="composer-web:user:alice",
            user_message_id=user_message_id,
            composer_model_identifier="test-model",
            composer_model_version="test-model-v1",
            composer_provider="test",
            composer_skill_hash=stable_hash("test-skill"),
            tool_arguments_hash=stable_hash(arguments),
        )
    )


def test_proposal_accept_rechecks_content_protection_routes(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Protection route"}).json()["id"])
    input_path = tmp_path / "blobs" / str(session_id) / "input.csv"
    input_path.parent.mkdir(parents=True)
    input_path.write_text("value\n1\n", encoding="utf-8")
    arguments = _set_pipeline_arguments(input_path)
    arguments["nodes"] = [
        {
            "id": "protect",
            "node_type": "transform",
            "plugin": "azure_content_safety",
            "input": "rows",
            "on_success": "main",
            "on_error": "main",
            "options": {
                "endpoint": "https://example.cognitiveservices.azure.com",
                "api_key": {"secret_ref": "CONTENT_SAFETY_KEY"},
                "fields": "all",
                "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                "schema": {"mode": "observed"},
            },
        }
    ]
    arguments["outputs"][0]["sink_name"] = "main"
    proposal = _proposal(service, session_id, "set_pipeline", arguments)

    response = client.post(f"/api/sessions/{session_id}/proposals/{proposal.id}/accept")

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_type"] == "proposal_validation_failed"
    assert "content_protection_error_route_shares_output" in response.text
    assert asyncio.run(service.get_current_state(session_id)) is None
    assert (
        asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "rejected"
    )


@pytest.mark.parametrize("override", [*({key: value} for key, value in SCOPE.items()), SCOPE, {"scope_policy": []}])
def test_legacy_queue_scope_replay_terminalizes_without_changing_private_composition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override: dict[str, Any],
) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Queue replay"}).json()["id"])
    _, built, _ = complete_queue(tmp_path, session_id=str(session_id))
    data = built.to_dict()
    saved = asyncio.run(
        _save_composition_state(
            service,
            session_id,
            CompositionStateData(
                sources=data["sources"], nodes=data["nodes"], edges=data["edges"], outputs=data["outputs"], metadata_=data["metadata"]
            ),
            provenance="session_seed",
        )
    )
    before = private_snapshot(state_from_record(saved))
    proposal = _proposal(service, session_id, "upsert_node", {**QUEUE, "description": "Do not apply", **override}, saved.id)
    real_dispatch = routes.execute_tool
    results = []
    attempts = []

    def observe(*args: Any, **kwargs: Any) -> Any:
        attempts.append(True)
        result = real_dispatch(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(routes, "execute_tool", observe)
    endpoint = f"/api/sessions/{session_id}/proposals/{proposal.id}/accept"
    response = client.post(endpoint)
    assert response.status_code == 422, response.text
    malformed = override == {"scope_policy": []}
    assert response.json()["detail"]["error_type"] == "proposal_validation_failed"
    assert len(attempts) == 1
    if not malformed:
        (result,) = results
        assert not result.success and result.affected_nodes == () and result.applied_component is None
        error = result.validation.errors[0]
        assert (error.component, error.error_code, error.rejected_component) == (
            "rejected_mutation",
            "queue_config_invalid",
            "node:inbound",
        )
        assert error.message == scope_message(override)
        assert private_snapshot(result.updated_state) == before
    else:
        assert len(results) == 1 and not results[0].success
        assert results[0].validation.errors[0].error_code != "queue_config_invalid"
        assert private_snapshot(results[0].updated_state) == before
    current = asyncio.run(service.get_current_state(session_id))
    assert current is not None and current.id == saved.id
    assert private_snapshot(state_from_record(current)) == before
    with service._engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 1
    assert (
        asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "rejected"
    )
    events = [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id]
    assert [event.event_type for event in events] == ["proposal.created", "proposal.rejected"]
    assert client.post(endpoint).status_code == 409
    assert len(attempts) == 1
    assert [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id] == events


@pytest.mark.parametrize(
    ("arguments", "changed"),
    [
        ({"patch": {}}, False),
        ({"patch": {"name": "accepted-proposal"}}, False),
        ({"patch": {"name": "actually changed"}}, True),
    ],
    ids=["empty-patch", "same-value-version-increment", "changed"],
)
def test_content_identity_controls_legacy_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], changed: bool
) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Terminal no-op"}).json()["id"])
    input_path = tmp_path / "blobs" / str(session_id) / "input.csv"
    input_path.parent.mkdir(parents=True)
    input_path.write_text("value\n1\n", encoding="utf-8")
    seed = _proposal(service, session_id, "set_pipeline", _set_pipeline_arguments(input_path))
    seeded = client.post(f"/api/sessions/{session_id}/proposals/{seed.id}/accept")
    assert seeded.status_code == 200, seeded.text
    before = asyncio.run(service.get_current_state(session_id))
    assert before is not None
    proposal = _proposal(service, session_id, "set_metadata", arguments, before.id)
    endpoint = f"/api/sessions/{session_id}/proposals/{proposal.id}/accept"
    preflights = []
    dispatches = []
    from elspeth.web.sessions.routes import _helpers

    real_preflight = _helpers._runtime_preflight_for_state
    real_dispatch = routes.execute_tool

    async def track_preflight(*args: Any, **kwargs: Any) -> Any:
        preflights.append(True)
        return await real_preflight(*args, **kwargs)

    def track_dispatch(*args: Any, **kwargs: Any) -> Any:
        result = real_dispatch(*args, **kwargs)
        dispatches.append(result)
        return result

    monkeypatch.setattr(_helpers, "_runtime_preflight_for_state", track_preflight)
    monkeypatch.setattr(routes, "execute_tool", track_dispatch)
    response = client.post(endpoint)
    assert response.status_code == (200 if changed else 422), response.text
    if not changed:
        assert response.json()["detail"]["error_type"] == "proposal_no_change"
    assert len(dispatches) == 1
    assert dispatches[0].success
    assert dispatches[0].updated_state.version > before.version
    assert len(preflights) == int(changed)
    after = asyncio.run(service.get_current_state(session_id))
    assert after is not None
    assert (after.id != before.id) == changed
    with service._engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 1 + int(changed)
    events = [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id]
    assert [event.event_type for event in events] == ["proposal.created", "proposal.accepted" if changed else "proposal.rejected"]
    assert events[-1].actor == ("user:alice" if changed else "system:no-change:user:alice")
    assert client.post(endpoint).status_code == 409
    assert len(dispatches) == 1
    assert [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id] == events
    listed = client.get(f"/api/sessions/{session_id}/proposals?status=pending")
    assert listed.status_code == 200
    assert listed.json() == []


def test_replay_that_changes_content_without_advancing_version_is_an_integrity_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Eligible blob-store-only tools are all approval-required, and a graph tool whose
    # replay leaves the content unchanged is refused as no-change. The only way past
    # both is a tool that changed the composition but kept its version: accepting that
    # would record the proposal without its change, so it must fail closed, not as a 409.
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Version invariant"}).json()["id"])
    input_path = tmp_path / "blobs" / str(session_id) / "input.csv"
    input_path.parent.mkdir(parents=True)
    input_path.write_text("value\n1\n", encoding="utf-8")
    seed = _proposal(service, session_id, "set_pipeline", _set_pipeline_arguments(input_path))
    assert client.post(f"/api/sessions/{session_id}/proposals/{seed.id}/accept").status_code == 200
    before = asyncio.run(service.get_current_state(session_id))
    assert before is not None
    proposal = _proposal(service, session_id, "set_metadata", {"patch": {"name": "actually changed"}}, before.id)
    real_dispatch = routes.execute_tool

    def keep_version(*args: Any, **kwargs: Any) -> Any:
        result = real_dispatch(*args, **kwargs)
        changed = result.updated_state
        assert result.success and changed.version > before.version
        unversioned = CompositionState(
            nodes=changed.nodes,
            edges=changed.edges,
            outputs=changed.outputs,
            metadata=changed.metadata,
            version=before.version,
            sources=changed.sources,
        )
        return dataclasses.replace(result, updated_state=unversioned)

    monkeypatch.setattr(routes, "execute_tool", keep_version)
    with pytest.raises(AuditIntegrityError, match="changed the composition without advancing its version"):
        client.post(f"/api/sessions/{session_id}/proposals/{proposal.id}/accept")
    assert asyncio.run(service.get_current_state(session_id)) == before
    assert (
        asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "pending"
    )
    events = [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id]
    assert [event.event_type for event in events] == ["proposal.created"]


def _install_required_control_policy(app: Any, tmp_path: Path) -> tuple[Any, PluginAvailabilitySnapshot]:
    """Serve a policy whose prompt-shield and content-safety controls are REQUIRED."""
    view, snapshot = _guardrail_profile_view(tmp_path)
    assert view._profiles is not None
    assert set(dict(snapshot.control_modes).values()) == {ControlMode.REQUIRED}
    app.state.catalog_service = view._full
    app.state.operator_profile_registry = view._profiles
    app.state.plugin_snapshot_factory = StaticPluginSnapshotFactory(snapshot)
    return view, snapshot


def _guarded_llm_candidate(*, llm_error_route: str = "discard", with_output: bool = True) -> dict[str, Any]:
    """The bare LLM graph with both required controls authored around its LLM step.

    Without its output the graph is incomplete (no sink), so it saves as invalid.
    """
    arguments = _with_authored_controls(_bare_llm_candidate(), llm_id="assess_ticket")
    next(node for node in arguments["nodes"] if node["id"] == "assess_ticket")["on_error"] = llm_error_route
    if not with_output:
        arguments["outputs"] = []
    return arguments


def _run_blocker(view: Any, record: Any) -> tuple[str, set[str]] | None:
    """The plugin-policy check that stops a run of this state, with its error codes; None when the phase passes."""
    lowered = lower_plugin_policy(
        state_from_record(record), plugin_snapshot=view.snapshot, profile_registry=view._profiles, catalog=view._full
    )
    if type(lowered) is not PhaseFailure:
        return None
    return lowered.failed_check.name, {error.error_code for error in lowered.errors}


def _coverage_pushback(view: Any, record: Any) -> set[tuple[str, str]]:
    """The required-control gaps the composer is told about next, as (capability, role) pairs.

    Validation reports one ``required_control_coverage`` finding, and one entry, per coverage
    finding, attributed by component: the count per component must match the authority's.
    Those reports carry no typed capability, so the pairs come from the authority's findings.
    """
    state = state_from_record(record)
    result = view.validate_composition_state(state)
    reported = [f for f in result.policy_findings if f.error_code == "required_control_coverage"]
    gaps = [
        finding
        for capability in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY)
        for finding in control_coverage_findings(state, capability)
    ]
    assert Counter((f.component_type, f.component_id) for f in reported) == Counter((g.component_type, g.component_id) for g in gaps)
    entries = [e for e in (*result.validation.errors, *result.validation.warnings) if e.error_code == "required_control_coverage"]
    assert len(entries) == len(reported)
    return {(gap.capability.value, gap.role.value) for gap in gaps}


def _added_llm_step_splice() -> dict[str, Any]:
    """Insert a second LLM step after the first, reading the first step's answer.

    The prompt shield scans only the ticket fields and the content-safety
    check only the first answer, so the new step has neither control.
    """
    return {
        "predecessor_id": "assess_ticket",
        "successor_id": "screen_response",
        "node": {
            "id": "tighten_assessment",
            "plugin": "llm",
            "options": {
                "profile": "sonnet",
                "system_prompt": "You tighten assessments. Reply with the tightened assessment only.",
                "prompt_template": "Tighten this assessment: {{ row.assessment }}",
                "required_input_fields": ["assessment"],
                "response_field": "tight_assessment",
                "schema": {"mode": "observed"},
            },
            "on_error": "discard",
        },
    }


def _new_gap_upsert(base_state_id: UUID) -> tuple[str, dict[str, Any], UUID]:
    """A routing edit that sends the LLM step's error rows straight to the sink, past content safety."""
    return (
        "upsert_node",
        {"routing_only": True, "id": "assess_ticket", "node_type": "transform", "input": "shielded_rows", "on_error": "assessed"},
        base_state_id,
    )


async def _seed_graph(
    service: Any, session_id: UUID, tmp_path: Path, view: Any, snapshot: Any, arguments: dict[str, Any]
) -> tuple[Any, Any]:
    """Persist the graph the real builder makes from ``arguments``; return (state record, user message)."""
    (tmp_path / "outputs").mkdir(exist_ok=True)
    message = await service.add_message(
        session_id, "user", arguments["source"]["inline_blob"]["content"], writer_principal="route_user_message"
    )
    async with _compose_session_operation_context(service, session_id) as context:
        built = await run_sync_in_worker(
            execute_tool,
            "set_pipeline",
            arguments,
            _empty_state(),
            view,
            plugin_snapshot=snapshot,
            data_dir=str(tmp_path),
            session_engine=service._engine,
            session_id=str(session_id),
            session_operation_context=context,
            session_operation_authority=service.session_operation_authority,
            effect_origin=effect_binder(service._engine, context, "set_pipeline", str(message.id)),
            user_message_id=str(message.id),
            user_message_content=message.content,
            validate_arguments=True,
        )
    assert built.success, built.validation.errors
    assert built.validation.is_valid is (arguments["outputs"] != []), built.validation.errors
    data = built.updated_state.to_dict()
    record = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            sources=data["sources"], nodes=data["nodes"], edges=data["edges"], outputs=data["outputs"], metadata_=data["metadata"]
        ),
        provenance="session_seed",
    )
    return record, message


def _proposal_status(service: Any, session_id: UUID, proposal_id: UUID) -> str:
    return asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal_id)).row.status


_ACCEPTED_CASES = ("unrelated", "unrelated-incomplete-graph", "closes-gap")


@pytest.mark.parametrize(
    "case",
    ["new-gap", "new-gap-incomplete-graph", "added-llm-step", "unrelated", "unrelated-incomplete-graph", "closes-gap"],
)
def test_per_tool_proposal_accept_checks_new_required_control_gaps(tmp_path: Path, case: str) -> None:
    # The stored call runs and succeeds, and the route finds
    # the edit leaves an LLM step without a required control it had before,
    # whether or not the graph is complete yet; a step the edit adds without
    # its controls is such a step. A gap the current graph already has is not
    # the edit's doing: an unrelated edit to that graph, complete or not, is
    # accepted exactly as proposed (no control step is added), and the gap
    # stays in front of the composer and blocks the run.
    app, service = _make_app(tmp_path)
    view, snapshot = _install_required_control_policy(app, tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Required controls"}).json()["id"])
    seed = {
        "new-gap": _guarded_llm_candidate(),
        "new-gap-incomplete-graph": _guarded_llm_candidate(with_output=False),
        "added-llm-step": _guarded_llm_candidate(),
        "unrelated": _bare_llm_candidate(),
        "unrelated-incomplete-graph": {**_bare_llm_candidate(), "outputs": []},
        "closes-gap": _guarded_llm_candidate(llm_error_route="assessed"),
    }[case]
    before, _ = asyncio.run(_seed_graph(service, session_id, tmp_path, view, snapshot, seed))
    before_state = state_from_record(before)
    if case in ("unrelated", "unrelated-incomplete-graph"):
        tool_name, arguments, base_state_id = "set_metadata", {"patch": {"name": "Revised assessment"}}, before.id
    elif case == "added-llm-step":
        tool_name, arguments, base_state_id = "splice_transform", _added_llm_step_splice(), before.id
    else:
        tool_name, arguments, base_state_id = _new_gap_upsert(before.id)
        if case == "closes-gap":
            arguments = {**arguments, "on_error": "discard"}
    proposal = _proposal(service, session_id, tool_name, arguments, base_state_id)
    endpoint = f"/api/sessions/{session_id}/proposals/{proposal.id}/accept"

    response = client.post(endpoint)

    after = asyncio.run(service.get_current_state(session_id))
    assert after is not None
    after_state = state_from_record(after)
    assert {node.id for node in after_state.nodes} == {node.id for node in before_state.nodes}
    events = [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id]
    if case in _ACCEPTED_CASES:
        assert response.status_code == 200, response.text
        assert after.id != before.id
        assert [event.event_type for event in events] == ["proposal.created", "proposal.accepted"]
        if case == "closes-gap":
            assert _coverage_pushback(view, after) == set()
            assert _run_blocker(view, after) is None
            return
        # The card exactly: the title changes and nothing else does.
        assert after_state.metadata.name == "Revised assessment"
        assert (after_state.nodes, after_state.outputs) == (before_state.nodes, before_state.outputs)
        assert _coverage_pushback(view, after) == {("prompt_shield", "input"), ("content_safety", "output")}
        assert _run_blocker(view, after) == ("required_control_coverage", {"required_control_coverage"})
        return
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["error_type"] == "proposal_required_controls_changed"
    assert detail["tool_name"] == tool_name
    from tests.unit.web.composer.test_required_control_autowire import CONTENT_SAFETY_ENTRY, PROMPT_SHIELD_ENTRY

    # The new step reads the first answer, which no prompt shield scans; the upsert
    # reroutes the step's errors past its output control.
    expected = (
        [{**CONTENT_SAFETY_ENTRY, "uncovered_llm_steps": 2}, PROMPT_SHIELD_ENTRY] if case == "added-llm-step" else [CONTENT_SAFETY_ENTRY]
    )
    assert detail["missing_controls"] == expected
    assert after.id == before.id
    with service._engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 1
    assert _proposal_status(service, session_id, proposal.id) == "rejected"
    assert [event.event_type for event in events] == ["proposal.created", "proposal.rejected"]
    assert events[-1].actor == "system:required-controls-changed:user:alice"
    # The refused acceptance ran the recorded change, under whatever policy now applies.
    outcome = dict(events[-1].payload)
    attempted = AdmittedOperation.from_session_record(deep_thaw(outcome.pop("admission")), tool_name=tool_name, session_id=str(session_id))
    recorded = asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).admission
    require_same_change(recorded, attempted, state_bound=True)
    assert outcome == {"status": "rejected"}
    assert client.post(endpoint).status_code == 409


@pytest.mark.parametrize("staged_on", ["current-state", "before-any-state"], ids=["current-base", "stale-base"])
def test_ineligible_tool_is_refused_before_the_base_check_and_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged_on: str
) -> None:
    # Eligibility is decided first. A stored proposal for a tool that can never be
    # staged is refused as ineligible, before dispatch, whether its base is current
    # or stale. The required-controls arm is not in play: it runs after dispatch, on
    # a version-advancing result, and no ineligible tool advances the version.
    app, service = _make_app(tmp_path)
    view, snapshot = _install_required_control_policy(app, tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Eligibility order"}).json()["id"])
    before, _ = asyncio.run(_seed_graph(service, session_id, tmp_path, view, snapshot, _bare_llm_candidate()))
    proposal = _proposal(service, session_id, "list_sources", {}, before.id if staged_on == "current-state" else None)
    dispatched: list[str] = []
    real_dispatch = routes.execute_tool

    def observe_dispatch(name: str, *args: Any, **kwargs: Any) -> Any:
        dispatched.append(name)
        return real_dispatch(name, *args, **kwargs)

    monkeypatch.setattr(routes, "execute_tool", observe_dispatch)
    response = client.post(f"/api/sessions/{session_id}/proposals/{proposal.id}/accept")

    assert dispatched == []
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_type"] == "proposal_tool_not_eligible"
    assert (
        asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "rejected"
    )
    events = [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id]
    assert [event.event_type for event in events] == ["proposal.created", "proposal.rejected"]
    assert events[-1].actor == "system:proposal-ineligible:user:alice"
    after = asyncio.run(service.get_current_state(session_id))
    assert after is not None and after.id == before.id


def test_real_malformed_handler_arguments_terminalize_without_leaking_cause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Malformed metadata"}).json()["id"])
    # A whitespace-only name passes the declaration's string schema but not the handler model.
    proposal = _proposal(service, session_id, "set_metadata", {"patch": {"name": " ", "description": "PRIVATE"}})
    endpoint = f"/api/sessions/{session_id}/proposals/{proposal.id}/accept"
    response = client.post(endpoint)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_type"] == "proposal_argument_invalid"
    assert "set_metadata arguments" in response.json()["detail"]["detail"]
    assert "nonblank patch.name" in response.json()["detail"]["detail"]
    assert "PRIVATE" not in response.text
    events = [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id]
    assert [event.event_type for event in events] == ["proposal.created", "proposal.rejected"]
    assert events[-1].actor == "system:argument-invalid:user:alice"
    assert asyncio.run(service.get_current_state(session_id)) is None

    def forbidden_dispatch(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("terminal proposal redispatched")

    monkeypatch.setattr(routes, "execute_tool", forbidden_dispatch)
    assert client.post(endpoint).status_code == 409
    assert [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id] == events


def test_graph_change_staged_before_any_state_is_refused_as_stale_before_it_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Staged while the session had no state, accepted after one was saved: the
    # stored call never saw this state, so it is stale. It is refused before it
    # re-executes and stays pending, rather than running against a graph it was
    # never previewed on.
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Stale without base"}).json()["id"])
    proposal = _proposal(service, session_id, "set_metadata", {"patch": {"name": "Staged before any state"}})
    saved = asyncio.run(
        _save_composition_state(
            service, session_id, CompositionStateData(metadata_={"name": "Saved later", "description": ""}), provenance="session_seed"
        )
    )
    dispatches = []
    real_dispatch = routes.execute_tool

    def observe_dispatch(*args: Any, **kwargs: Any) -> Any:
        dispatches.append(args[0])
        return real_dispatch(*args, **kwargs)

    monkeypatch.setattr(routes, "execute_tool", observe_dispatch)
    response = client.post(f"/api/sessions/{session_id}/proposals/{proposal.id}/accept")

    assert (response.status_code, dispatches) == (409, []), response.text
    assert response.json()["detail"]["error_type"] == "proposal_base_state_changed"
    current = asyncio.run(service.get_current_state(session_id))
    assert current is not None and current.id == saved.id
    assert (
        asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "pending"
    )


def test_unexpected_dispatch_value_error_is_not_terminalized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Unexpected failure"}).json()["id"])
    proposal = _proposal(service, session_id, "set_metadata", {"patch": {}})
    original = ValueError("unexpected dispatch failure")

    def fail_dispatch(*args: Any, **kwargs: Any) -> Any:
        raise original

    monkeypatch.setattr(routes, "execute_tool", fail_dispatch)
    with pytest.raises(ValueError) as caught:
        client.post(f"/api/sessions/{session_id}/proposals/{proposal.id}/accept")
    assert caught.value is original
    assert (
        asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "pending"
    )
    assert [event.event_type for event in asyncio.run(service.list_proposal_events(session_id))] == ["proposal.created"]


async def _refusal_route(tmp_path: Path, refusal: str) -> tuple[Any, Any, UUID, Any, str]:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Refusal custody", "local")
    base_state_id = None
    tool_name = "set_metadata"
    if refusal == "required-controls-changed":
        view, snapshot = _install_required_control_policy(app, tmp_path)
        base, message = await _seed_graph(service, session.id, tmp_path, view, snapshot, _guarded_llm_candidate())
        tool_name, arguments, base_state_id = _new_gap_upsert(base.id)
    else:
        message = await service.add_message(session.id, "user", "Change the pipeline title", writer_principal="route_user_message")
        arguments = {"patch": {"name": " "}} if refusal == "argument" else {"patch": {}}
    proposal = await _create_test_composition_proposal(
        service,
        session_id=session.id,
        tool_call_id="refusal-call",
        tool_name=tool_name,
        summary="Legacy refusal",
        rationale="Requested by the operator",
        affects=("graph",),
        arguments_json=arguments,
        arguments_redacted_json=staged_display(tool_name, arguments),
        base_state_id=base_state_id,
        actor="composer-web:user:alice",
        user_message_id=message.id,
        composer_model_identifier="test-model",
        composer_model_version="test-model-v1",
        composer_provider="test",
        composer_skill_hash=stable_hash("test-skill"),
        tool_arguments_hash=stable_hash(arguments),
    )
    return app, service, session.id, proposal, f"/api/sessions/{session.id}/proposals/{proposal.id}/accept"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "winner"),
    [
        ("no-change", "committed"),
        ("argument", "rejected"),
        ("no-change", "rejected"),
        ("required-controls-changed", "committed"),
        ("required-controls-changed", "rejected"),
    ],
)
async def test_terminal_race_preserves_winner_evidence_and_truthful_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str, winner: str
) -> None:
    app, service, session_id, proposal, endpoint = await _refusal_route(tmp_path, refusal)
    head = await service.get_current_state(session_id)
    real_reject = service.reject_composition_proposal
    real_accept = service.accept_composition_proposal
    won = []

    async def race_rejection(**kwargs: Any) -> Any:
        if winner == "rejected":
            won.append(await real_reject(**{**kwargs, "actor": "user:alice"}))
        else:
            won.append(
                await real_accept(
                    session_id=session_id,
                    proposal_id=proposal.id,
                    expected_current_state_id=head.id if head is not None else None,
                    state=CompositionStateData(metadata_={"name": "Winner", "description": ""}),
                    actor="user:alice",
                    session_operation_context=kwargs["session_operation_context"],
                )
            )
        return await real_reject(**kwargs)

    monkeypatch.setattr(service, "reject_composition_proposal", race_rejection)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(endpoint)
        assert response.status_code == 422, response.text
        assert "already terminal" in response.json()["detail"]["detail"]
        assert "automatically rejected" not in response.text
        events = [event for event in await service.list_proposal_events(session_id) if event.proposal_id == proposal.id]
        assert len(events) == 2
        assert events[-1].actor == "user:alice"
        assert won[0].audit_event_id == events[-1].id
        assert (await service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == winner
        assert (await client.post(endpoint)).status_code == 409
        assert [event for event in await service.list_proposal_events(session_id) if event.proposal_id == proposal.id] == events


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["argument", "no-change", "required-controls-changed"])
@pytest.mark.parametrize("gate", ["dispatch", "before_reject", "after_reject", "lease_close"])
async def test_cancellation_drains_legacy_refusal_and_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str, gate: str
) -> None:
    from elspeth.web.sessions.routes.composer.pipeline_settlement import _DeferredCancellationState

    app, service, session_id, proposal, endpoint = await _refusal_route(tmp_path, refusal)
    head = await service.get_current_state(session_id)
    real_reject = service.reject_composition_proposal
    real_close = SessionOperationLease.close
    real_retain = _DeferredCancellationState.retain
    entered = asyncio.Event()
    release = asyncio.Event()
    release_dispatch = threading.Event()
    loop = asyncio.get_running_loop()
    real_dispatch = routes.execute_tool
    order = []
    cancellations = []

    def gated_dispatch(*args: Any, **kwargs: Any) -> Any:
        if gate == "dispatch":
            loop.call_soon_threadsafe(entered.set)
            assert release_dispatch.wait(_HANG_GUARD_SECONDS), "dispatch was never released"
        return real_dispatch(*args, **kwargs)

    def capture_cancellation(state: Any, error: asyncio.CancelledError) -> None:
        cancellations.append(error)
        real_retain(state, error)

    async def gated_reject(**kwargs: Any) -> Any:
        if gate == "before_reject":
            entered.set()
            await release.wait()
        row = await real_reject(**kwargs)
        order.append("rejected")
        if gate == "after_reject":
            entered.set()
            await release.wait()
        return row

    async def gated_close(lease: SessionOperationLease) -> None:
        if gate == "lease_close":
            entered.set()
            await release.wait()
        await real_close(lease)
        order.append("closed")

    monkeypatch.setattr(service, "reject_composition_proposal", gated_reject)
    monkeypatch.setattr(routes, "execute_tool", gated_dispatch)
    monkeypatch.setattr(SessionOperationLease, "close", gated_close)
    monkeypatch.setattr(_DeferredCancellationState, "retain", capture_cancellation)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        request = asyncio.create_task(client.post(endpoint))
        await asyncio.wait_for(entered.wait(), timeout=_HANG_GUARD_SECONDS)
        request.cancel("legacy-refusal-cancel")
        request.cancel("legacy-refusal-cancel")
        await asyncio.sleep(0)
        assert not request.done()
        assert "closed" not in order
        release.set()
        release_dispatch.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(request, timeout=_HANG_GUARD_SECONDS)
        if gate != "lease_close":
            assert caught.value is cancellations[0]
            assert caught.value.args == ("legacy-refusal-cancel",)
        assert order == ["rejected", "closed"]
        assert (await client.post(endpoint)).status_code == 409
    after = await service.get_current_state(session_id)
    assert (after.id if after is not None else None) == (head.id if head is not None else None)
    events = [event for event in await service.list_proposal_events(session_id) if event.proposal_id == proposal.id]
    assert [event.event_type for event in events] == ["proposal.created", "proposal.rejected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["argument", "no-change", "required-controls-changed"])
@pytest.mark.parametrize("error_type", [KeyError, AuditIntegrityError])
async def test_refusal_preserves_original_failure_during_cancellation_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str, error_type: type[Exception]
) -> None:
    original = error_type("exact rejection fault")
    app, service, session_id, proposal, endpoint = await _refusal_route(tmp_path, refusal)
    real_close = SessionOperationLease.close
    rejection_entered = asyncio.Event()
    release_rejection = asyncio.Event()
    cleanup_entered = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_failure = RuntimeError("exact cleanup failure")

    async def fail_reject(**kwargs: Any) -> Any:
        rejection_entered.set()
        await release_rejection.wait()
        raise original

    async def fail_close(lease: SessionOperationLease) -> None:
        cleanup_entered.set()
        await release_cleanup.wait()
        await real_close(lease)
        raise cleanup_failure

    monkeypatch.setattr(service, "reject_composition_proposal", fail_reject)
    monkeypatch.setattr(SessionOperationLease, "close", fail_close)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        request = asyncio.create_task(client.post(endpoint))
        await asyncio.wait_for(rejection_entered.wait(), timeout=60)
        request.cancel("cancelled during rejection")
        release_rejection.set()
        await asyncio.wait_for(cleanup_entered.wait(), timeout=60)
        request.cancel("cancelled during cleanup")
        await asyncio.sleep(0)
        assert not request.done()
        release_cleanup.set()
        with pytest.raises(type(original)) as caught:
            await asyncio.wait_for(request, timeout=60)
    assert caught.value is original
    assert original.__notes__ == [
        "Composer proposal lease cleanup also failed with RuntimeError.",
        "Composer proposal lease cleanup also observed request cancellation.",
    ]
    assert (await service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["argument", "no-change", "required-controls-changed"])
@pytest.mark.parametrize(
    "original", [KeyError("loaded row missing"), AuditIntegrityError("integrity fault"), ValueError("unexpected rejection failure")]
)
async def test_refusal_does_not_hide_named_rejection_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str, original: Exception
) -> None:
    app, service, session_id, proposal, endpoint = await _refusal_route(tmp_path, refusal)

    async def fail_reject(**kwargs: Any) -> Any:
        raise original

    monkeypatch.setattr(service, "reject_composition_proposal", fail_reject)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(type(original)) as caught:
            await client.post(endpoint)
    assert caught.value is original
    assert (await service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)).row.status == "pending"
    assert [event.event_type for event in await service.list_proposal_events(session_id)] == ["proposal.created"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["pending-conflict", "stale-base", "internal-precondition"])
async def test_per_tool_proposal_accept_maps_only_the_conflicts_it_owns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    # The commit catch names the conflicts the commit path owns. Everything
    # else escapes the route unchanged: an internal precondition is a server
    # fault. Nothing commits in any case.
    app, service = _make_app(tmp_path)
    session_id = (await service.create_session("alice", "Commit conflicts", "local")).id
    saved = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(metadata_={"name": "Before", "description": ""}, is_valid=True),
        provenance="session_seed",
    )
    arguments = {"patch": {"name": "After"}}
    proposal = await _create_test_composition_proposal(
        service,
        session_id=session_id,
        tool_call_id="call_set_metadata",
        tool_name="set_metadata",
        summary="Rename the pipeline",
        rationale="Operator requested change",
        affects=("graph",),
        arguments_json=arguments,
        arguments_redacted_json=staged_display("set_metadata", arguments),
        base_state_id=saved.id,
        actor="composer-web:user:alice",
        composer_model_identifier="test-model",
        composer_model_version="test-model-v1",
        composer_provider="test",
        composer_skill_hash=stable_hash("test-skill"),
        tool_arguments_hash=stable_hash(arguments),
    )
    monkeypatch.setattr(
        "elspeth.web.sessions.routes._helpers._runtime_preflight_for_state",
        _async_return(
            ValidationResult(
                is_valid=True,
                checks=[],
                errors=[],
                readiness={"authoring_valid": True, "execution_ready": True, "completion_ready": True, "blockers": []},
            )
        ),
    )
    original = {
        "pending-conflict": ProposalStateConflictError(f"Proposal {proposal.id} must be pending to commit"),
        "stale-base": StaleComposeStateError("ordinary proposal acceptance: proposal base no longer matches the current state"),
        "internal-precondition": ValueError("review cards require the new state they bind to"),
    }[case]
    attempts: list[bool] = []

    async def fail_accept(**kwargs: Any) -> Any:
        attempts.append(True)
        raise original

    monkeypatch.setattr(service, "accept_composition_proposal", fail_accept)
    endpoint = f"/api/sessions/{session_id}/proposals/{proposal.id}/accept"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if case == "internal-precondition":
            with pytest.raises(type(original)) as caught:
                await client.post(endpoint)
            assert caught.value is original
        else:
            response = await client.post(endpoint)
            assert response.status_code == 409, response.text
            assert response.json() == {"detail": str(original)}
    assert attempts == [True]
    authority = await service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)
    assert authority.row.status == "pending"
    current = await service.get_current_state(session_id)
    assert current is not None and current.id == saved.id


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["pending-conflict", "internal-precondition"])
async def test_per_tool_proposal_reject_maps_only_the_conflicts_it_owns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    # A lost race on reject is a 409 that names it; a fault the reject path does
    # not own escapes instead of being shown as a conflict.
    app, service = _make_app(tmp_path)
    session_id = (await service.create_session("alice", "Reject conflicts", "local")).id
    arguments = {"patch": {"name": "After"}}
    proposal = await _create_test_composition_proposal(
        service,
        session_id=session_id,
        tool_call_id="call_set_metadata",
        tool_name="set_metadata",
        summary="Rename the pipeline",
        rationale="Operator requested change",
        affects=("graph",),
        arguments_json=arguments,
        arguments_redacted_json=staged_display("set_metadata", arguments),
        base_state_id=None,
        actor="composer-web:user:alice",
        composer_model_identifier="test-model",
        composer_model_version="test-model-v1",
        composer_provider="test",
        composer_skill_hash=stable_hash("test-skill"),
        tool_arguments_hash=stable_hash(arguments),
    )
    original = {
        "pending-conflict": ProposalStateConflictError(f"Proposal {proposal.id} must be pending to reject; got 'committed'"),
        "internal-precondition": ValueError("unexpected rejection failure"),
    }[case]

    async def fail_reject(**kwargs: Any) -> Any:
        raise original

    monkeypatch.setattr(service, "reject_composition_proposal", fail_reject)
    endpoint = f"/api/sessions/{session_id}/proposals/{proposal.id}/reject"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if case == "internal-precondition":
            with pytest.raises(ValueError) as caught:
                await client.post(endpoint, json={"reason": "not wanted"})
            assert caught.value is original
        else:
            response = await client.post(endpoint, json={"reason": "not wanted"})
            assert response.status_code == 409, response.text
            assert response.json() == {"detail": str(original)}
    authority = await service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id)
    assert authority.row.status == "pending"
