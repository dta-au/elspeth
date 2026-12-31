"""Closed pipeline decisions through the session API and its durable writers."""

from __future__ import annotations

import ast
import asyncio
import json
import threading
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, update

import elspeth.web.app as web_app
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer import pipeline_commit
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.graph_recovery import GraphRecoveryIntent
from elspeth.web.composer.pipeline_planner import PipelinePlanResult
from elspeth.web.composer.pipeline_proposal import AbsentBase, PipelineProposal, PresentBase, composition_content_hash
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.service import ComposerAvailability
from elspeth.web.composer.state import MissingRequiredControl
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.required_work import (
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkBinding,
    RequiredWorkCoordinator,
    RequiredWorkRole,
)
from elspeth.web.sessions.graph_recovery import checkpoint_data, empty_recovery_state
from elspeth.web.sessions.models import (
    chat_messages_table,
    composition_proposals_table,
    composition_states_table,
    proposal_events_table,
)
from elspeth.web.sessions.proposal_authority import _pipeline_rejection_rules
from elspeth.web.sessions.protocol import PipelineProposalRejectionReason, ProposalStateConflictError
from elspeth.web.sessions.routes._helpers import _initial_composition_state
from elspeth.web.sessions.routes.composer import pipeline_settlement
from tests.fixtures import composer_operation_store
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.proposal_admission import current_staged_admission, staged_admission
from tests.helpers.tree_gate import iter_gate_sources
from tests.integration.web.composer.test_freeform_proposal_prevalidation import _harness
from tests.integration.web.test_secret_reference_scope_routes import (
    _PROFILE_SECRET,
    _settings,
    _skip_catalog_prime,
)
from tests.unit.web.coordination.test_composer_operation_authority import failed
from tests.unit.web.coordination.test_graph_recovery_persistence import begin as start_turn
from tests.unit.web.coordination.test_graph_recovery_persistence import finish
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    _install_advisor,
)

operation_store = composer_operation_store.operation_store


class Prov:
    def __init__(self):
        self.q = []
        self.seen = []

    def load(self, *r):
        self.q = list(r)

    async def __call__(self, *, messages, tools=None, **kw):
        self.seen.append((messages, tools))
        if not self.q:
            raise AssertionError("unexpected primary call")
        r = self.q.pop(0)
        return r(messages) if callable(r) else r


def _mr(content, tcs):
    import litellm

    m = {"role": "assistant", "content": content}
    if tcs:
        m["tool_calls"] = tcs
    return litellm.ModelResponse(
        id=f"r-{uuid4()}",
        model="test/planner",
        choices=[{"message": m, "finish_reason": "tool_calls" if tcs else "stop"}],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.0001},
    )


def calls(*cs, content=None):
    return _mr(
        content,
        [
            {
                "id": f"c-{uuid4()}",
                "type": "function",
                "function": {"name": n, "arguments": a if isinstance(a, str) else json.dumps(a)},
            }
            for n, a in cs
        ],
    )


class ProposalSession:
    def __init__(self, app, client, headers, prov):
        self.app, self.c, self.h, self.prov = app, client, headers, prov
        self.sid = None
        self.page = None

    async def new(self, title="Journey"):
        r = await self.c.post("/api/sessions", headers=self.h, json={"title": title})
        assert r.status_code == 201, r.text
        self.sid = r.json()["id"]
        self.page = None
        return self

    async def r(self, m, p, **k):
        if not p.startswith("/api"):
            p = f"/api/sessions/{self.sid}{p}"
        x = await self.c.request(m, p, headers=self.h, **k)
        try:
            b = x.json()
        except ValueError:
            b = x.text
        return x.status_code, b

    async def upload(self, name, data, mime="text/csv"):
        st, b = await self.r("POST", "/blobs", files={"file": (name, data, mime)})
        assert st == 201, b
        return b

    async def head(self):
        status, state = await self.r("GET", "/state")
        assert status == 200
        return state

    async def send(self, msg, *script, state="page"):
        self.prov.load(*script)
        self.prov.seen = []
        op = str(uuid4())
        st, b = await self.r(
            "POST",
            "/messages",
            json={
                "content": msg,
                "operation_id": op,
                "state_id": (self.page["id"] if self.page else None) if state == "page" else state,
            },
        )
        if st != 202:
            return SimpleNamespace(st=st, body=b, op=op)
        return await self.settle(op)

    async def settle(self, op):
        for _ in range(6000):
            st, b = await self.r("GET", f"/operations/{op}")
            assert st == 200, b
            if b["status"] in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("operation never reached a terminal state")
        # The result can be visible while its worker is still releasing the lease.
        await drain(self.app, op)

        if b["status"] == "completed" and b["result"]["state"] is not None:
            self.page = b["result"]["state"]
        return SimpleNamespace(st=b["status"], body=b, op=op)


async def drain(app, op=None):
    worker = app.state.composer_async_worker
    jobs = [job for (_, oid), job in worker._jobs.items() if op is None or oid == op]
    if jobs:
        # Registered after _job_finished, so its bookkeeping is visible on return.
        _, pending = await asyncio.wait(jobs, timeout=90)
        assert not pending, "worker did not release its job after publication"
        for job in jobs:
            job.result()
    for key, work in worker._required_coordinators.items():
        if op is None or key[1] == op:
            work.assert_completed()
    assert not worker._unsettled_owners, list(worker._unsettled_owners)


@asynccontextmanager
async def world(tmp_path, monkeypatch, mode):
    wd = tmp_path / "work"
    monkeypatch.setattr(web_app, "_boot_prime_openrouter_catalog", _skip_catalog_prime)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "journey-fingerprint")
    monkeypatch.setenv(_PROFILE_SECRET, "fixture-provider-material")
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **k: ComposerAvailability(available=True, provider="test", model=k["model"]),
    )
    prov = Prov()
    monkeypatch.setattr("litellm.acompletion", prov)

    st = _settings(wd).model_copy(
        update={
            "composer_prompt_guard_mode": "debug-when-unconfigured",
            "composer_rate_limit_per_minute": 1000,
            "llm_profiles": type(_settings(wd))
            .model_validate(
                {
                    **_settings(wd).model_dump(),
                    "llm_profiles": {
                        "task-role": {
                            "provider": "bedrock",
                            "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                            "temperature": 0.0,
                        }
                    },
                    "default_llm_profile": "task-role",
                }
            )
            .llm_profiles,
            "default_llm_profile": "task-role",
        }
    )
    app = web_app.create_app(settings=st)
    app.state.auth_provider.create_user("alice", "alicepass123", display_name="Alice")
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "alicepass123"})
        assert login.status_code == 200, login.text
        s = ProposalSession(app, client, {"Authorization": f"Bearer {login.json()['access_token']}"}, prov)

        _install_advisor(SimpleNamespace(service=app.state.session_service, composer=app.state.composer_service, app=app), monkeypatch)
        await s.new()
        if mode:
            st_, b = await s.r("PATCH", "/composer/preferences", json={"trust_mode": mode, "density_default": "medium"})
            assert st_ == 200, b
        try:
            yield s
        finally:
            await drain(app)


CSV = b"id,text,amount\n1,good thing,600\n2,bad thing,100\n3,so so,700\n"


def pipeline(blob, sid):
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "blob_id": blob,
            "options": {"schema": {"mode": "fixed", "fields": ["id: int", "text: str", "amount: int"]}},
            "on_validation_failure": "discard",
        },
        "nodes": [
            {
                "id": "rate",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "rated",
                "on_error": "discard",
                "options": {
                    "profile": "task-role",
                    "system_prompt": "Answer with one word.",
                    "prompt_template": "Rate the mood of: {{ row.text }}",
                    "response_field": "mood",
                    "required_input_fields": ["text"],
                    "schema": {"mode": "observed"},
                },
            },
            {
                "id": "split",
                "node_type": "gate",
                "input": "rated",
                "on_error": "discard",
                "condition": "row['amount'] > 500",
                "routes": {"true": "high", "false": "low"},
            },
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": n,
                "plugin": "json",
                "options": {
                    "path": f"outputs/{sid}/{n}.jsonl",
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
            for n in ("high", "low")
        ],
        "metadata": {"name": "Moods", "description": "Rate and split."},
    }


WISH = "Rate the mood of each row and split by amount at 500"


def emit(draft):
    return calls(("emit_pipeline_proposal", {"pipeline": draft}))


async def listing(s):
    status, rows = await s.r("GET", "/proposals")
    assert status == 200
    return rows


async def waiting(s):
    """The actionable list can be smaller than the set of undecided audit rows."""
    status, rows = await s.r("GET", "/proposals", params={"status": "pending"})
    assert status == 200
    return rows


async def begin(s):
    blob = (await s.upload("rows.csv", CSV))["id"]
    draft = pipeline(blob, s.sid)
    r = await s.send(WISH, emit(draft))
    assert r.st == "completed" and len(s.prov.seen) == 1
    [old] = await listing(s)
    assert [p["id"] for p in await waiting(s)] == [old["id"]]
    assert old["status"] == "pending" and await s.head() is None
    assert old["base_state_id"] is None
    return old, blob


async def accept(s, row):
    return await s.r("POST", f"/proposals/{row['id']}/accept", json={"draft_hash": row["pipeline_metadata"]["draft_hash"]})


async def lease_for(s, kind):
    service = s.app.state.session_service
    return await SessionOperationLease.acquire(
        service.session_operation_authority,
        session_id=UUID(s.sid),
        operation_kind=kind,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )


async def reject(s, row):
    return await s.r("POST", f"/proposals/{row['id']}/reject", json={})


async def saved_empty_base(s):
    async with await lease_for(s, SessionOperationKind.COMPOSE) as lease:
        saved = await s.app.state.session_service.save_composition_state(
            UUID(s.sid),
            checkpoint_data(empty_recovery_state()),
            provenance="session_seed",
            session_operation_context=lease.context,
        )
    head = await s.head()
    assert head["id"] == str(saved.id)
    return head


async def tool_draft(s):
    """Stage a single set_pipeline call through the product writer."""
    service = s.app.state.session_service
    sid = UUID(s.sid)
    blob = await s.upload("rows.csv", CSV)
    args = pipeline(blob["id"], s.sid)
    proposal = PipelineProposal.create(pipeline=args, base=AbsentBase(), repair_count=0, skill_hash=stable_hash("test-set-pipeline"))
    plan = PipelinePlanResult(
        proposal=proposal,
        tool_call_id=str(uuid4()),
        custody_result="not_required",
        model_identifier="test-model",
        model_version="test-v1",
        provider="test",
        admission=await current_staged_admission(service, "set_pipeline", proposal.pipeline, session_id=sid),
    )
    async with await lease_for(s, SessionOperationKind.COMPOSE) as lease:
        written = await service.create_pipeline_composition_proposal(
            session_id=sid,
            session_operation_context=lease.context,
            plan=plan,
            summary="Rate and split the rows.",
            rationale="Requested by the operator.",
            affects=("graph",),
            arguments_redacted_json=redact_tool_call_arguments("set_pipeline", args, telemetry=NoopRedactionTelemetry()),
            actor="composer-web:user:alice",
            composer_model_identifier=plan.model_identifier,
            composer_model_version=plan.model_version,
            composer_provider=plan.provider,
        )
    [row] = await listing(s)
    assert row["id"] == str(written.id) and row["status"] == "pending"
    return row


def snapshot(s):
    """Include private rows and dispatch evidence even when a display read would omit damage."""
    tables = (composition_proposals_table, proposal_events_table, composition_states_table, chat_messages_table)
    with s.app.state.session_engine.connect() as conn:
        return {table.name: conn.execute(select(table).where(table.c.session_id == s.sid).order_by(table.c.id)).all() for table in tables}


async def terminal(s, row, reason):
    # Require the same authority reader the service uses, independent of the new click.
    authority = await s.app.state.session_service.get_authoritative_pipeline_proposal(session_id=UUID(s.sid), proposal_id=UUID(row["id"]))
    assert authority.row.status == "rejected"
    code, events = await s.r("GET", "/proposal-events")
    assert code == 200
    [event] = [e for e in events if e["proposal_id"] == row["id"] and e["event_type"] == "proposal.rejected"]
    assert event["id"] == str(authority.row.audit_event_id)
    assert event["payload"]["reason_code"] == reason
    return event


async def failed_dispatch(s, monkeypatch):
    row, _ = await begin(s)
    execute = pipeline_commit.execute_tool

    def invalid_result(*args, **kwargs):
        result = execute(*args, **kwargs)
        assert result.success
        invalid = replace(result.updated_state, outputs=())
        validation = invalid.validate()
        assert not validation.is_valid
        return replace(result, updated_state=invalid, validation=validation)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline_commit, "execute_tool", invalid_result)
        code, body = await accept(s, row)
    assert code == 422, body
    event = await terminal(s, row, "validation_failed")
    assert event["payload"]["dispatch"]["tool_call_id"] == row["tool_call_id"]
    return row, event


async def late_reject(s, row):
    head = await s.head()
    before = snapshot(s)
    response = await reject(s, row)
    assert snapshot(s) == before
    assert await s.head() == head
    return response


async def closed_accept_detail(s, row):
    before = snapshot(s)
    code, body = await accept(s, row)
    assert code == 409, body
    detail = body["detail"]
    assert isinstance(detail, str) and detail.startswith("This proposal is already closed. ")
    assert detail.removeprefix("This proposal is already closed. ").strip()
    assert "_" not in detail and "alice" not in detail and row["id"] not in detail
    assert snapshot(s) == before
    return detail


async def restore_first(s, first):
    second = await saved_empty_base(s)
    code, restored = await s.r(
        "POST",
        "/state/revert",
        json={"operation_id": str(uuid4()), "state_id": first["id"], "expected_current_state_id": second["id"]},
    )
    assert code == 200 and restored["derived_from_state_id"] == first["id"], restored


async def revert(s, row, first):
    await restore_first(s, first)
    return await terminal(s, row, "superseded")


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["base_conflict", "revert", "failed_dispatch"])
async def test_old_card(tmp_path, monkeypatch, cause):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        if cause == "failed_dispatch":
            row, _ = await failed_dispatch(s, monkeypatch)
            words = ("validat", "check", "could not be applied", "couldn't be applied")
        else:
            row = await tool_draft(s)
            first = await saved_empty_base(s)
            if cause == "base_conflict":
                assert (await accept(s, row))[0] == 409
                await terminal(s, row, "base_conflict")
                words = ("changed", "moved", "out of date")
            else:
                await revert(s, row, first)
                words = ("replaced", "superseded", "restored", "reverted", "changed")
        code, body = await late_reject(s, row)
        assert code == 409, body
        detail = body["detail"].lower()
        assert "this proposal is already closed" in detail
        assert any(word in detail for word in words), detail
        assert "_" not in detail and row["id"] not in detail
        assert await closed_accept_detail(s, row) == body["detail"]


async def server_close(s, row, *, reason="request_cancelled", actor="system:auto_reject_request_cancelled"):
    """Use the direct cancellation writer with the same lease kind as planning_application."""
    async with await lease_for(s, SessionOperationKind.COMPOSE) as lease:
        return await s.app.state.session_service.reject_pipeline_composition_proposal(
            session_id=UUID(s.sid),
            proposal_id=UUID(row["id"]),
            draft_hash=row["pipeline_metadata"]["draft_hash"],
            reason=reason,
            dispatch=None,
            actor=actor,
            session_operation_context=lease.context,
        )


@pytest.mark.asyncio
async def test_server_then_user(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "auto_commit") as s:
        row = await tool_draft(s)
        first = await server_close(s, row)
        event = await terminal(s, row, "request_cancelled")
        assert event["actor"] == "system:auto_reject_request_cancelled"
        before = snapshot(s)
        assert await server_close(s, row) == first
        assert snapshot(s) == before
        code, body = await late_reject(s, row)
        assert code == 409, body
        detail = body["detail"].lower()
        assert "this proposal is already closed" in detail and ("stop" in detail or "cancel" in detail)
        assert await closed_accept_detail(s, row) == body["detail"]


@pytest.mark.asyncio
async def test_user_then_server(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        row = await tool_draft(s)
        first = await reject(s, row)
        assert first[0] == 200
        event = await terminal(s, row, "operator_rejected")
        assert event["actor"] == "user:alice"
        before = snapshot(s)
        with pytest.raises(ProposalStateConflictError, match="This proposal is already closed"):
            await server_close(s, row)
        assert snapshot(s) == before
        assert await late_reject(s, row) == first


@pytest.mark.asyncio
async def test_revert_skips_user_closed_draft(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        row = await tool_draft(s)
        assert (await reject(s, row))[0] == 200
        event = await terminal(s, row, "operator_rejected")
        before = snapshot(s)
        await restore_first(s, await saved_empty_base(s))
        after = snapshot(s)
        for table in (composition_proposals_table, proposal_events_table):
            assert before[table.name] == after[table.name]
        assert await terminal(s, row, "operator_rejected") == event


@pytest.mark.asyncio
async def test_same_reason_different_actor_is_not_a_replay(tmp_path, monkeypatch):
    """The direct service entry also needs an actor match when there is no HTTP expectation."""
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        row = await tool_draft(s)
        event = await revert(s, row, await saved_empty_base(s))
        assert event["actor"] == "composer_route" and event["payload"]["dispatch"] is None
        before = snapshot(s)
        with pytest.raises(ProposalStateConflictError, match="This proposal is already closed"):
            await server_close(s, row, reason="superseded", actor="composer_graph_recovery")
        assert snapshot(s) == before


@pytest.mark.asyncio
async def test_exact_retry_and_opposite_click(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        row, _ = await begin(s)
        first = await reject(s, row)
        assert first[0] == 200 and first[1]["status"] == "rejected"
        await terminal(s, row, "operator_rejected")
        assert await late_reject(s, row) == first
        assert "rejected" in (await closed_accept_detail(s, row)).lower()


@pytest.mark.asyncio
async def test_reject_committed(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        row, _ = await begin(s)
        code, applied = await accept(s, row)
        assert code == 200 and applied["status"] == "committed"
        before = snapshot(s)
        assert await accept(s, row) == (code, applied)
        original = row["pipeline_metadata"]["draft_hash"]
        other = ("1" if original[0] == "0" else "0") + original[1:]
        stale = await s.r("POST", f"/proposals/{row['id']}/accept", json={"draft_hash": other})
        assert stale[0] == 409, stale
        assert snapshot(s) == before
        code, body = await late_reject(s, row)
        assert code == 409 and "applied" in body["detail"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision,wrong_actor",
    [
        ("reject", "composer_route"),
        ("reject", "user:other"),
        ("accept", "composer_turn"),
        ("accept", "user:other"),
        ("request_cancelled", "composer-web:user:alice"),
        ("validation_failed", "system:pipeline-commit"),
        ("validation_failed", "user:alice"),
        ("validation_failed", "system:pipeline_commit:user:other"),
    ],
)
async def test_stored_actor_must_fit_its_own_decision(tmp_path, monkeypatch, decision, wrong_actor):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        if decision == "validation_failed":
            row, saved = await failed_dispatch(s, monkeypatch)
            expected_actor = "system:pipeline_commit:user:alice"
        elif decision == "request_cancelled":
            row = await tool_draft(s)
            await server_close(s, row)
            saved = await terminal(s, row, decision)
            expected_actor = "system:auto_reject_request_cancelled"
        else:
            row, _ = await begin(s)
            code, closed = await (reject(s, row) if decision == "reject" else accept(s, row))
            assert code == 200
            saved = {"id": closed["audit_event_id"]}
            expected_actor = "user:alice"
        table = proposal_events_table
        with s.app.state.session_engine.begin() as conn:
            target = (table.c.session_id == s.sid) & (table.c.id == saved["id"])
            assert conn.scalar(select(table.c.actor).where(target)) == expected_actor
            assert conn.execute(update(table).where(target).values(actor=wrong_actor)).rowcount == 1
        before = snapshot(s)
        # The request-independent reader and both actions must detect the damage.
        with pytest.raises(AuditIntegrityError):
            await s.app.state.session_service.get_authoritative_pipeline_proposal(session_id=UUID(s.sid), proposal_id=UUID(row["id"]))
        for action in (accept, reject):
            code, body = await action(s, row)
            assert code == 500 and body["error_type"] == "audit_integrity_error", body
        assert snapshot(s) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["draft_hash", "dispatch_result", "unexpected_dispatch"])
async def test_damaged_terminal(tmp_path, monkeypatch, damage):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        row, event = await failed_dispatch(s, monkeypatch)
        table = proposal_events_table
        with s.app.state.session_engine.begin() as conn:
            target = (table.c.session_id == s.sid) & (table.c.id == event["id"])
            payload = conn.execute(select(table.c.payload).where(target)).scalar_one()
            if damage == "unexpected_dispatch":
                # Cancellation has the same failed outcome, but cannot own a successful dispatch.
                payload["reason_code"] = "request_cancelled"
                actor = "system:auto_reject_request_cancelled"
            else:
                owner, key = (payload, "draft_hash") if damage == "draft_hash" else (payload["dispatch"], "result_hash")
                value = owner[key]
                owner[key] = ("1" if value[0] == "0" else "0") + value[1:]
                actor = event["actor"]
            assert conn.execute(update(table).where(target).values(payload=payload, actor=actor)).rowcount == 1
        before = snapshot(s)
        code, body = await accept(s, row)
        assert code == 500 and body["error_type"] == "audit_integrity_error", body
        assert snapshot(s) == before
        code, body = await late_reject(s, row)
        assert code == 500 and body["error_type"] == "audit_integrity_error", body


def csv_to_json(blob_id, sid):
    fields = ["id: int", "text: str", "amount: int"]
    return {
        "source": {
            "plugin": "csv",
            "blob_id": blob_id,
            "on_success": "rows",
            "options": {"schema": {"mode": "fixed", "fields": fields}},
            "on_validation_failure": "discard",
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "rows",
                "plugin": "json",
                "options": {
                    "path": f"outputs/{sid}/rows.jsonl",
                    "format": "jsonl",
                    "schema": {"mode": "fixed", "fields": fields},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
    }


@pytest.mark.asyncio
async def test_automatic_saving_leaves_a_pipeline_with_review_cards_pending(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "auto_commit") as s:
        blob = await s.upload("rows.csv", CSV)
        result = await s.send(WISH, emit(pipeline(blob["id"], s.sid)))
        assert result.st == "completed", result.body
        assert "review cards" in result.body["result"]["message"]["content"]
        [row] = await listing(s)
        assert row["status"] == "pending" and row["committed_state_id"] is None
        assert await s.head() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
async def test_manual_and_automatic_acceptance_replay_the_saved_result(tmp_path, monkeypatch, mode):
    async with world(tmp_path, monkeypatch, mode) as s:
        blob = await s.upload("rows.csv", CSV)
        if mode == "auto_commit":
            result = await s.send("Save every row of rows.csv as JSON Lines.", emit(csv_to_json(blob["id"], s.sid)))
        else:
            result = await s.send(WISH, emit(pipeline(blob["id"], s.sid)))
        assert result.st == "completed", result.body
        [row] = await listing(s)
        if mode == "explicit_approve":
            assert row["status"] == "pending"
            assert (await accept(s, row))[0] == 200
        else:
            assert row["status"] == "committed"
            assert row["committed_state_id"] == (await s.head())["id"]
        await check_closure(s.app.state.session_service, UUID(s.sid), UUID(row["id"]), "user:alice", None)
        before = snapshot(s)
        code, replayed = await accept(s, row)
        assert code == 200 and replayed["status"] == "committed"
        assert snapshot(s) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,reason,words",
    [
        ("CANDIDATE_EXECUTOR_MISMATCH", "candidate_executor_mismatch", "match"),
        ("NO_CHANGE", "no_change", "no change"),
        ("ARGUMENT_ERROR", "validation_failed", "check"),
        ("REQUIRED_CONTROLS_CHANGED", "policy_changed", "requirements"),
    ],
)
async def test_commit_refusals_explain_both_later_clicks(tmp_path, monkeypatch, failure, reason, words):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        row, _ = await begin(s)
        execute = pipeline_commit.execute_tool

        def different_result(*args, **kwargs):
            result = execute(*args, **kwargs)
            assert result.success and result.validation.is_valid
            state = result.updated_state
            return replace(result, updated_state=replace(state, metadata=replace(state.metadata, name="Another name")))

        async def refuse(**kwargs):
            missing = ()
            if failure == "REQUIRED_CONTROLS_CHANGED":
                missing = (MissingRequiredControl(PluginCapability.PROMPT_SHIELD, ControlRole.INPUT, "aws_bedrock_prompt_shield", 1),)
            raise pipeline_commit.PipelineCommitError("Cannot apply this change.", code=failure, missing_controls=missing)

        with monkeypatch.context() as patch:
            if failure == "CANDIDATE_EXECUTOR_MISMATCH":
                patch.setattr(pipeline_commit, "execute_tool", different_result)
            else:
                patch.setattr(pipeline_settlement, "prepare_pipeline_proposal_commit", refuse)
            code, body = await accept(s, row)
            assert code == 422, body
        event = await terminal(s, row, reason)
        assert event["actor"] == "system:pipeline_commit:user:alice"
        before = snapshot(s)
        code, body = await reject(s, row)
        assert code == 409, body
        detail = await closed_accept_detail(s, row)
        assert detail == body["detail"] and words in detail.lower()
        assert snapshot(s) == before


async def check_closure(service, sid, pid, actor, reason):
    authority = await service.get_authoritative_pipeline_proposal(session_id=sid, proposal_id=pid)
    events = await service.list_proposal_events(sid)
    [closed] = [e for e in events if e.proposal_id == pid and e.event_type in {"proposal.accepted", "proposal.rejected"}]
    assert closed.actor == actor and closed.id == authority.row.audit_event_id
    if reason is None:
        assert authority.row.status == "committed" and closed.event_type == "proposal.accepted"
    else:
        assert authority.row.status == "rejected" and closed.event_type == "proposal.rejected"
        assert closed.payload["reason_code"] == reason


def turn_plan(sid, base, state):
    args = {"sources": {}, "nodes": [], "edges": [], "outputs": []}
    return PipelinePlanResult(
        proposal=PipelineProposal.create(pipeline=args, base=base, repair_count=0, skill_hash=stable_hash("skill")),
        tool_call_id=str(uuid4()),
        custody_result="not_required",
        model_identifier="model",
        model_version="version",
        provider="test",
        admission=staged_admission("set_pipeline", args, session_id=sid, state=state),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["composer_graph_recovery", "composer_turn"])
async def test_turn_closes_the_proposal_on_recovery_or_failed_private_work(operation_store, actor):
    _, repository, _, service, sid = operation_store
    running, admission = await start_turn(operation_store)
    context = running.session_operation_context
    try:
        [user] = await service.get_messages(sid, limit=None)
        state = empty_recovery_state()
        base = AbsentBase()
        if actor == "composer_turn":
            saved = await service.save_composition_state(
                sid, checkpoint_data(state), provenance="tool_call", session_operation_context=context
            )
            base = PresentBase(saved.id, composition_content_hash(state))
        plan = turn_plan(sid, base, state)
        row = await service.create_pipeline_composition_proposal(
            session_id=sid,
            plan=plan,
            summary="Build",
            rationale="Requested",
            affects=("graph",),
            arguments_redacted_json=redact_tool_call_arguments("set_pipeline", plan.proposal.pipeline, telemetry=NoopRedactionTelemetry()),
            actor="composer-web:user:alice",
            composer_model_identifier=plan.model_identifier,
            composer_model_version=plan.model_version,
            composer_provider=plan.provider,
            user_message_id=user.id,
            session_operation_context=context,
        )
        if actor == "composer_turn":
            await service.fail_composer_async_operation(running, failure=failed())
        else:
            recovery = await service.prepare_graph_recovery(
                sid,
                context=admission.context,
                intent=GraphRecoveryIntent("reset_to_safe_checkpoint", "Let's discuss.", None, "recover-1"),
                session_operation_context=context,
            )
            assert (await finish(operation_store, running, recovery)).status == "completed"
        await check_closure(service, sid, row.id, actor, "superseded")
    finally:
        repository.release(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True], ids=["direct", "expected"])
async def test_planner_cancellation_closes_the_saved_draft(operation_store, tmp_path, required):
    engine, repository, _, service, sid = operation_store
    running, _ = await start_turn(operation_store)
    context = running.session_operation_context
    harness = _harness(tmp_path / "planner")
    planner = harness.service._planning_application
    planner._sessions_service_optional = service
    parent = RequiredWorkCoordinator(
        RequiredWorkAuthority(RequiredAuthorityKind.DURABLE_COMPOSE, context, running.claim.operation_id, running.claim.attempt)
    )
    binding = RequiredWorkBinding(parent, 7, 12, RequiredWorkRole.TURN, running) if required else None
    state = _initial_composition_state()
    plan = turn_plan(sid, AbsentBase(), state)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def pause_creation(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("INSERT INTO composition_proposals"):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(60)

    [user] = await service.get_messages(sid, limit=None)
    preferences = await service.get_composer_preferences(sid)
    assert preferences.trust_mode == "auto_commit"
    event.listen(engine, "before_cursor_execute", pause_creation)
    task = asyncio.create_task(
        planner._stage_pipeline_plan(
            plan=plan,
            state=state,
            session_id=sid,
            current_state_id=None,
            user_message_id=user.id,
            user_id="alice",
            session_operation_context=context,
            preferences=preferences,
            recorder=BufferingRecorder(),
            planner_llm_calls=(),
            planner_private_candidates=(),
            planner_attempts=(),
            planner_invocations=(),
            planner_withheld_replies=(),
            required_work=binding,
        )
    )
    waiting = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait((task, waiting), timeout=60, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
        assert waiting in done
        assert task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        if required:
            parent.assert_completed()
        [row] = await service.list_composition_proposals(sid)
        assert row.tool_call_id == plan.tool_call_id
        await check_closure(service, sid, row.id, "system:auto_reject_request_cancelled", "request_cancelled")
    finally:
        release.set()
        waiting.cancel()
        await asyncio.gather(task, waiting, return_exceptions=True)
        event.remove(engine, "before_cursor_execute", pause_creation)
        repository.release(context)
        harness.engine.dispose()


def closing_calls(tree):
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            name = node.func.attr
        elif isinstance(node.func, ast.Name):
            name = node.func.id
        else:
            continue
        if name == "insert" and node.args and ast.unparse(node.args[0]) == "proposal_events_table":
            name = "insert_event"
        elif name not in {
            "PipelineRejectionExpected",
            "reject_pipeline_composition_proposal",
            "reject_pipeline_composition_proposal_finish_once",
            "settle_pipeline_composition_proposal",
            "settle_pipeline_composition_proposal_finish_once",
            "_settle_pipeline_composition_proposal",
            "_reject_pipeline_composition_proposal",
            "settle_pipeline_proposal_under_compose_lock",
            "settle_auto_commit_intent",
            "reject_unpublished_proposals",
            "revert_state_for_operation_receipt",
        }:
            continue
        owner = parents[node]
        while not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)) or owner.name == "_sync":
            owner = parents[owner]
        yield owner.name, name


def test_new_closing_writers_need_a_round_trip():
    assert list(closing_calls(ast.parse("def close(): insert(proposal_events_table)"))) == [("close", "insert_event")]
    assert not list(closing_calls(ast.parse("def read(): select(proposal_events_table)")))
    root = Path(__file__).resolve().parents[4] / "src/elspeth/web"
    sites = Counter((source.path.name, *call) for source in iter_gate_sources(root) for call in closing_calls(source.tree))
    assert sites == Counter(
        [
            ("planning_application.py", "_stage_pipeline_plan", "reject_pipeline_composition_proposal"),
            ("planning_application.py", "_stage_pipeline_plan", "PipelineRejectionExpected"),
            ("proposals.py", "reject_composition_proposal", "PipelineRejectionExpected"),
            ("pipeline_settlement.py", "_settle_pipeline_proposal_under_compose_lock", "PipelineRejectionExpected"),
            ("pipeline_rejection_custody.py", "reject_pipeline_with_required_custody", "reject_pipeline_composition_proposal_finish_once"),
            ("composer_turn.py", "settle_post_provider", "settle_auto_commit_intent"),
            ("proposals.py", "accept_composition_proposal", "settle_pipeline_proposal_under_compose_lock"),
            ("pipeline_settlement.py", "settle_auto_commit_intent", "settle_pipeline_proposal_under_compose_lock"),
            ("pipeline_settlement.py", "_settle_pipeline_proposal_under_compose_lock", "settle_pipeline_composition_proposal_finish_once"),
            ("composer_operation_authority.py", "_retire_unpublished_work", "reject_unpublished_proposals"),
            ("state.py", "revert_state", "revert_state_for_operation_receipt"),
            ("service.py", "reject_pipeline_composition_proposal", "_reject_pipeline_composition_proposal"),
            ("service.py", "reject_pipeline_composition_proposal_finish_once", "_reject_pipeline_composition_proposal"),
            ("service.py", "settle_pipeline_composition_proposal", "_settle_pipeline_composition_proposal"),
            ("service.py", "settle_pipeline_composition_proposal_finish_once", "_settle_pipeline_composition_proposal"),
            ("service.py", "_settle_pipeline_composition_proposal", "insert_event"),
            ("service.py", "_reject_pipeline_composition_proposal", "insert_event"),
            ("service.py", "revert_state_for_operation_receipt", "insert_event"),
            ("service.py", "_settle_graph_recovery_on_connection", "insert_event"),
            ("proposal_authority.py", "reject_unpublished_proposals", "insert_event"),
            ("service.py", "_record_auto_commit_revocation_on_connection", "insert_event"),
            ("service.py", "_record_composer_revocation_on_connection", "insert_event"),
            ("service.py", "update_composer_preferences", "insert_event"),
            ("mutation_capabilities.py", "create_composition_proposal", "insert_event"),
            ("mutation_capabilities.py", "create_pipeline_composition_proposal", "insert_event"),
            ("mutation_capabilities.py", "accept_pending_ordinary_proposal", "insert_event"),
            ("mutation_capabilities.py", "reject_pending_proposal", "insert_event"),
        ]
    )
    reasons = set(literal_values(PipelineProposalRejectionReason))
    assert reasons == {
        "no_change",
        "candidate_executor_mismatch",
        "policy_changed",
        "validation_failed",
        "base_conflict",
        "superseded",
        "request_cancelled",
        "operator_rejected",
    }
    assert set(_pipeline_rejection_rules("alice")) == reasons
    authority = ast.parse((root / "sessions/proposal_authority.py").read_text(encoding="utf-8"))
    [rules] = [node for node in authority.body if isinstance(node, ast.FunctionDef) and node.name == "_pipeline_rejection_rules"]
    [table] = [node for node in ast.walk(rules) if isinstance(node, ast.Dict)]
    assert Counter(ast.literal_eval(key) for key in table.keys) == Counter(reasons)
