"""An unfinished edit belongs in history. Reading the pipeline still returns the user's draft."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select
from tests.fixtures.identities import ensure_test_identity
from tests.helpers import execution_custody
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.helpers.proposal_admission import staged_admission, staged_display
from tests.unit.web.coordination.test_approval_authority import BINDING, NOW
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    RENAME,
    _client,
    _make_llm_response,
    _message,
    _session,
    _session_with_a_decision,
    _settled_composer_response_async,
    _stop_asking,
)
from tests.unit.web.sessions.routes.composer.test_block_outlasts_a_failed_change import WAYS_TO_END, _origins, _user_stops
from tests.unit.web.sessions.routes.composer.test_block_outlasts_an_automatic_decision import DESCRIBE
from tests.unit.web.sessions.routes.composer.test_import_stored_form import _yaml
from tests.unit.web.sessions.test_composer_worker_historical_controls import _wait_for_real_expiry
from tests.unit.web.sessions.test_revert_checkpoint_recovery import _damage
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines
from tests.unit.web.sessions.test_routes import _make_authoring_valid_partial, _make_composer_mock, _session_app

from elspeth.web.composer.protocol import ComposerConvergenceError
from elspeth.web.coordination.approval_authority import ApprovalSupersession, ApprovalTransactionAuthority, RepositoryApprovalAuthority
from elspeth.web.execution.protocol import ExecutionService
from elspeth.web.execution.routes import create_execution_router
from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import approvals_table, identity_roles_table, proposal_events_table
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema

execution_fixture = execution_custody.execution_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", [None, ""])
async def test_empty_final_reply_publishes_the_saved_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closing: str | None) -> None:
    """Treating silence as a rejected tool batch loses the edited head or buys another provider call."""
    harness = await _session(tmp_path, monkeypatch)
    harness.composer._max_composition_turns = 1
    name, args = RENAME
    harness.provider.load(
        lambda _: _make_llm_response(tool_calls=[{"id": "call-1", "name": name, "arguments": args}]),
        lambda _: _make_llm_response(content=closing),
    )
    before = await harness.service.get_current_state(harness.session_id)
    async with _client(harness) as client:
        reply = await _settled_composer_response_async(
            client,
            harness.app,
            path=f"/api/sessions/{harness.session_id}/messages",
            body=message_body("rename it", state_id=str(before.id), operation_id=str(uuid4())),
        )
    assert reply.status_code == 200, reply.text
    after = await harness.service.get_current_state(harness.session_id)
    assert after.version > before.version and after.metadata_["name"] == "Rated rows"
    assert reply.json()["state"]["id"] == str(after.id)
    assert harness.provider.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("way", "status", "error_type", "origin"),
    [
        ("time_runs_out", 422, "convergence", "convergence_persist"),
        ("tool_crashes", 500, "composer_plugin_error", "plugin_crash_persist"),
        ("preflight_crashes", 500, "composer_plugin_error", "preflight_persist"),
    ],
)
async def test_failed_turn_keeps_current_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str, status: int, error_type: str, origin: str
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    path = f"/api/sessions/{harness.session_id}/state"
    async with _client(harness) as client:
        before = (await client.get(path)).raise_for_status().json()
        assert before["id"] == str(harness.seed_state_id)
        assert before["metadata"]["name"] != "Rated rows"

        # Each script sends a real POST /messages and lets the worker settle it.
        end, _ = WAYS_TO_END[way]
        failed = await end(harness, monkeypatch)
        assert failed.status_code == status, failed.text
        detail = failed.json()["detail"]
        assert detail["error_type"] == error_type
        partial = detail["partial_state"]
        origins = _origins(harness, after=before["version"])
        assert origin in origins
        history = (await client.get(f"{path}/versions")).raise_for_status().json()
        [unfinished] = [row for row in history if row["id"] == partial["id"]]
        assert unfinished["version"] == partial["version"] > before["version"]
        assert unfinished["metadata"]["name"] == "Rated rows"

        current = (await client.get(path)).raise_for_status().json()
        assert current == before, (origins, before["version"], partial["version"], current["version"])
        [first] = (await client.get(f"{path}/versions?newest=true&limit=1")).raise_for_status().json()
        assert first == unfinished
        assert first["is_unfinished"] is True
        assert history[0]["is_unfinished"] is False


@pytest.mark.asyncio
async def test_approval_survives_failure_until_a_saved_reply_replaces_the_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    engine = harness.service._engine
    sid = str(harness.session_id)
    events: list[ApprovalSupersession] = []
    monkeypatch.setattr(harness.service, "_approval_supersession_recorder", events.append)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="reviewer")
        conn.execute(
            insert(identity_roles_table).values(
                role_id="review", role="approver", identity_id="reviewer", granted_at=NOW, granted_by_identity_id="alice"
            )
        )
    approval = ApprovalTransactionAuthority(engine).run(
        sid,
        lambda token: RepositoryApprovalAuthority.request(
            token,
            session_id=sid,
            state_id=str(harness.seed_state_id),
            binding=BINDING,
            requested_by="alice",
            approver="reviewer",
            note=None,
            record=lambda _record: None,
        ),
    )
    decision = select(approvals_table.c.decision).where(approvals_table.c.approval_id == approval.approval_id)
    assert (await _message(harness, RENAME, TimeoutError())).status_code == 422
    with engine.connect() as conn:
        assert conn.execute(decision).scalar_one() is None
    assert events == []
    assert (await _message(harness, DESCRIBE)).status_code == 200
    with engine.connect() as conn:
        assert conn.execute(decision).scalar_one() == "superseded"
    assert [entry.approval.approval_id for entry in events] == [approval.approval_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
async def test_next_edit_after_unfinished_turn_uses_original_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: bool
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    before = await harness.service.get_current_state(harness.session_id)
    failed = await _user_stops(harness, monkeypatch) if stopped else await _message(harness, RENAME, RuntimeError("provider unavailable"))
    if stopped:
        assert failed.status_code == 499
    assert failed.status_code != 200
    [seed, unfinished] = await harness.service.get_state_versions(harness.session_id)
    assert seed.id == before.id
    assert unfinished.metadata_["name"] == "Rated rows"

    provider = AsyncMock(spec=harness.provider, side_effect=harness.provider.__call__)
    monkeypatch.setattr("litellm.acompletion", provider)
    good = await _message(harness, DESCRIBE)
    assert good.status_code == 200, good.text
    after = await harness.service.get_current_state(harness.session_id)
    assert after.version > unfinished.version
    assert after.metadata_["description"] == "Rates every row."
    assert after.metadata_["name"] == before.metadata_["name"]
    guidance = (
        "The previous turn did not finish and left the pipeline unchanged, so continue from the current pipeline "
        "unless the user restores the unfinished version from history."
    )
    assert guidance in json.dumps(provider.await_args_list[0].kwargs["messages"])
    async with _client(harness) as client:
        path = f"/api/sessions/{harness.session_id}/state/versions"
        history = (await client.get(f"{path}?newest=true")).raise_for_status().json()
        assert history[-1]["id"] == str(after.id)
        assert history[-1]["is_unfinished"] is False
        [failed_version] = [row for row in history if row["id"] == str(unfinished.id)]
        assert failed_version["is_unfinished"] is True


@pytest.mark.asyncio
async def test_running_edit_and_worker_restart_leave_the_other_tab_on_its_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: execution_custody.ExecutionTestCustody
) -> None:
    """Persist a real fenced edit, then let a new worker reap the abandoned job."""
    harness = await _session(tmp_path, monkeypatch)
    harness.app.include_router(create_execution_router())
    harness.app.state.execution_lease_release_registry = execution_fixture.registry(execution_fixture.loop)
    execution = create_autospec(ExecutionService, instance=True, spec_set=True)
    harness.app.state.execution_service = execution
    service = harness.service
    sid = harness.session_id
    url = f"/api/sessions/{sid}"
    async with _client(harness) as writer, _client(harness) as other:
        before = (await other.get(f"{url}/state")).raise_for_status().json()
        body = message_body("Edit the draft", state_id=harness.seed_state_id)
        accepted = await writer.post(f"{url}/messages", json=body)
        assert accepted.status_code == 202, accepted.text
        authority = harness.app.state.composer_async_operation_authority
        [claim] = authority.claim_next(limit=1)
        context = service.session_operation_authority.start_composer_async_operation(
            claim,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=2,
            auth_provider_type=harness.app.state.settings.auth_provider,
        )
        unfinished = await service.save_composition_state(
            sid,
            CompositionStateData(metadata_={"name": "Working copy", "description": ""}),
            provenance="tool_call",
            session_operation_context=context,
        )
        await service.create_composition_proposal(
            session_id=sid,
            tool_call_id="lost-edit",
            tool_name=RENAME[0],
            summary="Rename",
            rationale="Requested",
            affects=("metadata",),
            arguments_json=RENAME[1],
            arguments_redacted_json=staged_display(*RENAME),
            base_state_id=unfinished.id,
            actor="composer-web:user-alice",
            session_operation_context=context,
            admission=staged_admission(*RENAME, session_id=sid, state=state_from_record(unfinished)),
        )
        during = (await other.get(f"{url}/state")).raise_for_status().json()
        # The executing tab still sees its original version. Admission is exclusive
        # while the first tab's turn holds the session.
        attempt = await other.post(f"{url}/execute?state_id={during['id']}", json={"execution_key": str(uuid4())})
        assert attempt.status_code == 409, attempt.text
        assert attempt.json()["detail"]["error_type"] == "execution_admission_busy"
        execution.execute.assert_not_awaited()
        engine = create_session_engine(f"sqlite:///{tmp_path / 'route-sessions.db'}")
        try:
            initialize_session_schema(engine)
            restarted, recovered = _session_app(tmp_path, engine, "alice", 1024 * 1024, False)
            await _wait_for_real_expiry(restarted.state.composer_async_operation_authority, {body["operation_id"]})
            assert await restarted.state.composer_async_worker.reap_once() == 1
            terminal = (await other.get(f"{url}/operations/{body['operation_id']}")).raise_for_status().json()
            assert terminal["error"]["failure_code"] == "worker_lost"
            [seed, draft] = await recovered.get_state_versions(sid)
            assert draft.id == unfinished.id
            assert (await recovered.get_current_state(sid)).id == seed.id == harness.seed_state_id
            assert during == before
            assert (await other.get(f"{url}/state")).raise_for_status().json() == before
            [proposal] = await recovered.list_composition_proposals(sid)
            assert proposal.base_state_id == draft.id
            assert proposal.status == "rejected"
            with engine.connect() as conn:
                assert (
                    conn.scalar(
                        select(proposal_events_table.c.event_type).where(proposal_events_table.c.id == str(proposal.audit_event_id))
                    )
                    == "proposal.rejected"
                )
        finally:
            engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
async def test_proposal_on_private_decision_ends_with_its_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: bool) -> None:
    h, gate = await _session_with_a_decision(tmp_path, monkeypatch, GATE_CONDITION_AUTHORED_USER_TERM)
    assert (await _message(h, gate)).status_code == 200
    head = await h.service.get_current_state(h.session_id)
    await _stop_asking(h)
    await h.service.update_composer_preferences(h.session_id, trust_mode="explicit_approve", density_default="high", actor="user:alice")
    with monkeypatch.context() as turn:
        failed = await _user_stops(h, turn) if stopped else await _message(h, RENAME, TimeoutError())
    assert failed.status_code == (499 if stopped else 422), failed.text
    assert (await h.service.get_current_state(h.session_id)).id == head.id
    [proposal] = await h.service.list_composition_proposals(h.session_id)
    assert proposal.base_state_id in {s.id for s in await h.service.get_state_versions(h.session_id) if s.version > head.version}
    assert proposal.status == "rejected"
    with h.service._engine.connect() as conn:
        [event] = conn.execute(
            select(proposal_events_table).where(
                proposal_events_table.c.proposal_id == str(proposal.id), proposal_events_table.c.event_type == "proposal.rejected"
            )
        ).all()
    assert event.id == str(proposal.audit_event_id)
    assert (await _message(h, DESCRIBE)).status_code == 200
    [next_proposal] = await h.service.list_composition_proposals(h.session_id, status="pending")
    assert next_proposal.id != proposal.id


@pytest.mark.asyncio
async def test_publish_same_settled_reply_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = await _session(tmp_path, monkeypatch)
    publish = h.service._publish_settled_turn
    calls = []

    def repeat(*args):
        publish(*args)
        publish(*args)
        calls.append(args[2].status)

    monkeypatch.setattr(h.service, "_publish_settled_turn", repeat)
    response = await _message(h, RENAME)
    assert response.status_code == 200, response.text
    assert calls == ["completed"]
    assert (await h.service.get_current_state(h.session_id)).metadata_["name"] == "Rated rows"


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_first", [False, True])
async def test_recovery_offers_latest_published_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_first: bool) -> None:
    h = await _session(tmp_path, monkeypatch)
    assert (await _message(h, RENAME, RuntimeError("provider unavailable"))).status_code != 200
    seed, unfinished = await h.service.get_state_versions(h.session_id)
    assert (seed.version, unfinished.version) == (1, 2)
    path = f"/api/sessions/{h.session_id}/state"
    async with _client(h) as client:
        target = seed
        if restore_first:
            result = await client.post(
                f"{path}/revert",
                json={"state_id": str(unfinished.id), "operation_id": str(uuid4()), "expected_current_state_id": str(seed.id)},
            )
            assert result.status_code == 200, result.text
            target = await h.service.get_current_state(h.session_id)
            assert target.version == 3 and target.id != unfinished.id
        state = state_from_record(target)
        h.app.state.composer_service = _make_composer_mock(
            state=replace(state, version=state.version + 1, metadata=replace(state.metadata, name="New"))
        )
        assert (await _message(h)).status_code == 200
        head = await h.service.get_current_state(h.session_id)
        assert head.version == (4 if restore_first else 3)
        _damage(h.service, head.id, "invalid-json")
        broken = await client.get(path)
        assert broken.status_code == 409
        offered = broken.json()["detail"]["revert_target"]
        assert offered == {"state_id": str(target.id), "version": target.version}
        restored = await client.post(
            f"{path}/revert",
            json={"state_id": offered["state_id"], "operation_id": str(uuid4()), "expected_current_state_id": str(head.id)},
        )
        assert restored.status_code == 200, restored.text
        assert (await client.get(path)).json()["metadata"]["name"] == target.metadata_["name"]


@pytest.mark.asyncio
async def test_explicit_restore_of_unfinished_first_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    session = await harness.service.create_session("alice", "Empty draft", "local")
    url = f"/api/sessions/{session.id}"
    async with _client(harness) as client:
        assert (await client.get(f"{url}/state")).raise_for_status().json() is None
        fault = ComposerConvergenceError(
            max_turns=1, budget_exhausted="composition", partial_state=_make_authoring_valid_partial("Rated rows")
        )
        monkeypatch.setattr(harness.composer, "compose", AsyncMock(spec=harness.composer.compose, side_effect=fault))
        turn = await submit_and_settle(client, harness.app, path=f"{url}/messages", body=message_body("Name the pipeline"))
        status, error = turn.error()
        assert status == 422
        draft = error["detail"]["partial_state"]
        assert draft["metadata"]["name"] == "Rated rows"
        assert (await client.get(f"{url}/state")).raise_for_status().json() is None
        request = {"operation_id": str(uuid4()), "state_id": draft["id"], "expected_current_state_id": None}
        restored = (await client.post(f"{url}/state/revert", json=request)).raise_for_status().json()
        assert restored["version"] > draft["version"]
        assert restored["derived_from_state_id"] == draft["id"]
        assert (await client.post(f"{url}/state/revert", json=request)).raise_for_status().json() == restored
        stale = await client.post(f"{url}/state/revert", json={**request, "operation_id": str(uuid4())})
        assert stale.status_code == 409
        current = (await client.get(f"{url}/state")).raise_for_status().json()
        assert current["id"] == restored["id"]
        assert current["metadata"] == draft["metadata"]


@pytest.mark.asyncio
async def test_fork_and_import_have_independent_current_versions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    harness.app.state.blob_service = harness.blob_service
    url = f"/api/sessions/{harness.session_id}"
    assert (await _message(harness, RENAME, TimeoutError())).status_code == 422
    [point] = [m for m in await harness.service.get_messages(harness.session_id) if m.role == "user"]
    assert point.composition_state_id == harness.seed_state_id
    async with AsyncClient(transport=ASGITransport(app=harness.app), base_url="http://test") as client:
        fork = await client.post(
            f"{url}/fork",
            json={"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Go on here"},
        )
        child = f"/api/sessions/{fork.raise_for_status().json()['session_id']}/state"
        copied = (await client.get(child)).raise_for_status().json()
        assert copied["id"] != str(harness.seed_state_id)
        assert copied["metadata"]["name"] == "Untitled Pipeline"
        imported = (await client.post(f"{child}/yaml", json={"yaml": _yaml("reviewed")})).raise_for_status().json()
        assert imported["id"] != copied["id"]
        assert (await client.get(child)).raise_for_status().json()["id"] == imported["id"]
        assert (await client.get(f"{url}/state")).raise_for_status().json()["id"] == str(harness.seed_state_id)
