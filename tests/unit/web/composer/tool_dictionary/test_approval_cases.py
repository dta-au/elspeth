"""Independent observations and effect checks for the explicit metadata approval loop."""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.sessions.routes.composer import proposals
from tests.helpers.app_session_engines import APP_SESSION_ENGINES
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.composer.tool_dictionary.approval_cases import ApprovalRun, assert_approval_meaning, run_approval_case
from tests.unit.web.composer.tool_dictionary.observations import Missing
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import RegistrarSnapshot
from tests.unit.web.composer.tool_dictionary.web_cases import WebStep
from tests.unit.web.sessions.routes.composer.test_proposal_accept_terminal_refusal import _proposal
from tests.unit.web.sessions.test_routes import _make_app


def _proposals(step: WebStep) -> list[tuple[str, int, int]]:
    assert type(step.resources.changed) is tuple
    return [row for row in step.resources.changed if row[0] == "composition_proposals"]


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT))
@pytest.mark.parametrize("refusal", ("blank-name", "invalid-description"))
async def test_ordinary_approval_stages_only_corrected_metadata(
    live: RegistrarSnapshot, tmp_path: Path, dialect: ToolContractDialect, refusal: str
) -> None:
    run = await run_approval_case(live, tmp_path, dialect, "accept", refusal=refusal)
    assert_approval_meaning(run)
    assert run.refusal == refusal
    assert _proposals(run.refused) == [] and _proposals(run.corrected) == [("composition_proposals", 0, 1)]
    assert run.settled.status == "committed"
    assert run.capture()


@pytest.mark.parametrize("blank", [True, False], ids=["blank-name", "invalid-description"])
def test_seeded_invalid_metadata_terminalizes_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank: bool) -> None:
    """A storage fixture can supply arguments the ordinary approval surface refuses."""
    arguments = {"patch": {"name": "   "}} if blank else {"patch": {"description": 42}}
    app, sessions = _make_app(tmp_path)
    with ExitStack() as stack:
        stack.callback(APP_SESSION_ENGINES.remove, sessions._engine)
        stack.callback(sessions._engine.dispose)
        client = SyncASGITestClient(app)
        sid = UUID(client.post("/api/sessions", json={"title": "Seeded metadata"}).json()["id"])
        row = _proposal(sessions, sid, "set_metadata", arguments)
        assert row.status == "pending"
        assert asyncio.run(sessions.list_composition_proposals(sid, status="pending")) == [row]
        assert asyncio.run(sessions.get_current_state(sid)) is None
        dispatches = []
        execute = proposals.execute_tool

        def observe(name: str, received: ReceivedToolArguments, *args: Any, **kwargs: Any) -> ToolResult:
            dispatches.append((name, received))
            return execute(name, received, *args, **kwargs)

        monkeypatch.setattr(proposals, "execute_tool", observe)
        path = f"/api/sessions/{sid}/proposals/{row.id}/accept"
        response = client.post(path)
        assert response.status_code == 422
        automatic = "The proposal has been automatically rejected. Ask the composer to revise and resubmit."
        schema_error = "Tool 'set_metadata' arguments do not match the declared schema."
        if blank:
            detail = {
                "detail": (
                    "The composer's proposed change has invalid arguments: 'set_metadata arguments' must be an object "
                    f"with a nonblank patch.name, got invalid value {automatic}"
                ),
                "error_type": "proposal_argument_invalid",
                "tool_name": "set_metadata",
            }
        else:
            detail = {
                "detail": f"The composer's proposed change could not be applied: {schema_error} {automatic}",
                "error_type": "proposal_validation_failed",
                "tool_name": "set_metadata",
                "validation_errors": [{"component": "rejected_mutation", "message": schema_error, "error_code": "schema_validation"}],
            }
        assert response.content == json.dumps({"detail": detail}, separators=(",", ":")).encode()
        actor = "system:argument-invalid:user:alice" if blank else "system:auto_reject_validation_failed:user:alice"
        events = asyncio.run(sessions.list_proposal_events(sid))
        assert [(event.proposal_id, event.event_type, event.actor) for event in events] == [
            (row.id, "proposal.created", "composer-web:user:alice"),
            (row.id, "proposal.rejected", actor),
        ]

        def assert_rejected() -> None:
            assert dispatches == [("set_metadata", ReceivedToolArguments(arguments))]
            stored = asyncio.run(sessions.get_authoritative_composition_proposal(session_id=sid, proposal_id=row.id))
            assert stored.row.status == "rejected" and stored.row.committed_state_id is None
            assert stored.row.arguments_json == row.arguments_json
            assert asyncio.run(sessions.list_composition_proposals(sid, status="pending")) == []
            assert asyncio.run(sessions.get_current_state(sid)) is None
            assert not asyncio.run(sessions.get_state_versions(sid))
            assert asyncio.run(sessions.list_proposal_events(sid)) == events

        assert_rejected()
        repeat = client.post(path)
        assert repeat.status_code == 409
        assert repeat.content == b'{"detail":"Only pending proposals can be accepted."}'
        assert_rejected()


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT))
@pytest.mark.parametrize("decision", ("accept", "reject", "stale", "equal"))
async def test_explicit_metadata_repair_and_decision(
    live: RegistrarSnapshot, tmp_path: Path, dialect: ToolContractDialect, decision: str
) -> None:
    run = await run_approval_case(live, tmp_path, dialect, decision)
    assert_approval_meaning(run)
    assert run.capture()


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT))
@pytest.mark.parametrize("decision", ("accept", "reject", "stale", "equal"))
async def test_approval_capture_repeats_across_fresh_stores(
    live: RegistrarSnapshot, tmp_path: Path, dialect: ToolContractDialect, decision: str
) -> None:
    first = await run_approval_case(live, tmp_path / "first", dialect, decision)
    second = await run_approval_case(live, tmp_path / "second", dialect, decision)
    assert_approval_meaning(first)
    assert_approval_meaning(second)
    assert first.capture() == second.capture()


@pytest.mark.asyncio
async def test_g10_approval_wait_text_is_exact(live: RegistrarSnapshot, tmp_path: Path) -> None:
    run = await run_approval_case(live, tmp_path, ToolContractDialect.OPENAI_STRICT, "accept")
    baseline = run.capture()
    block, *rest = run.corrected.wire.blocks
    wire = replace(run.corrected.wire, blocks=(replace(block, text=block.text + " "), *rest))
    altered = replace(run, corrected=replace(run.corrected, wire=wire))
    assert altered.capture() != baseline
    assert_approval_meaning(run)


@pytest.mark.asyncio
async def test_g11_approval_rebaseline_cannot_bless_missing_edit_or_wrong_actor(live: RegistrarSnapshot, tmp_path: Path) -> None:
    run = await run_approval_case(live, tmp_path, ToolContractDialect.NONE, "accept")
    assert_approval_meaning(run)
    for altered in (
        replace(run, settled=replace(run.settled, metadata=run.base.metadata)),
        replace(run, settled=replace(run.settled, version=run.base.version)),
        replace(run, settled=replace(run.settled, actor="someone-else")),
    ):
        rewritten = altered.capture()
        assert rewritten != run.capture() and rewritten == altered.capture()
        with pytest.raises(AssertionError):
            assert_approval_meaning(altered)


def _change_feedback(run: ApprovalRun, mutation: str) -> ApprovalRun:
    step = run.corrected
    assert type(step.actual) is ToolResult and step.actual.success
    first, *rest = step.wire.blocks
    feedback = json.loads(first.text)
    assert step.invocation.result_canonical is not None
    recorded = json.loads(step.invocation.result_canonical)
    actual = step.actual
    if mutation == "success":
        feedback["success"] = recorded["success"] = False
    elif mutation == "boolean-version":
        feedback["version"] = recorded["version"] = True
    else:
        assert mutation == "validation"
        message = "The proposal has not been applied. Validation covers the proposed change. Wait until the user accepts or rejects it."
        feedback["data"]["message"] = recorded["data"]["message"] = message
        actual = replace(actual, data=feedback["data"])
    canonical = canonical_json(recorded)
    digest = sha256(canonical.encode()).hexdigest()
    invocation = replace(step.invocation, result_canonical=canonical, result_hash=digest)
    stored = replace(step.stored, result=replace(step.stored.result, content=canonical, retained_sha256=digest))
    wire = replace(step.wire, blocks=(replace(first, text=json.dumps(feedback)), *rest))
    return replace(run, corrected=replace(step, actual=actual, invocation=invocation, stored=stored, wire=wire))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "mutation"),
    (
        ("accept", "success"),
        ("equal", "success"),
        ("accept", "boolean-version"),
        ("reject", "validation"),
        ("equal", "preview-content"),
        ("stale", "pending"),
        ("accept", "creator"),
    ),
)
async def test_g11_approval_rebaseline_cannot_redefine_staging(
    live: RegistrarSnapshot, tmp_path: Path, decision: str, mutation: str
) -> None:
    run = await run_approval_case(live, tmp_path, ToolContractDialect.OPENAI_STRICT, decision)
    assert_approval_meaning(run)
    if mutation == "preview-content":
        changed = replace(run.preview.updated_state, outputs=())
        altered = replace(run, preview=replace(run.preview, updated_state=changed))
    elif mutation == "pending":
        assert not isinstance(run.corrected.resources.changed, Missing)
        kept = tuple(row for row in run.corrected.resources.changed if row[0] != "composition_proposals")
        resources = replace(run.corrected.resources, changed=kept)
        altered = replace(run, corrected=replace(run.corrected, resources=resources))
    elif mutation == "creator":
        altered = replace(run, waiting=replace(run.waiting, actor="someone-else"))
    else:
        altered = _change_feedback(run, mutation)
    rewritten = altered.capture()
    assert rewritten != run.capture() and rewritten == altered.capture()
    with pytest.raises(AssertionError):
        assert_approval_meaning(altered)
