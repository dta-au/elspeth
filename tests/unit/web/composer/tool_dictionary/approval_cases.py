"""Explicit approval uses a fenced Web turn and the local user decision routes."""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid5

import pytest
from httpx import ASGITransport, AsyncClient

from elspeth.contracts.composer_audit import ComposerToolStatus, SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.canonical import stable_hash
from elspeth.web.composer import audit, tool_batch
from elspeth.web.composer._compose_loop_carriers import _DispatchOutcome
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata, serialize_stored_metadata
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, Lifecycle, SurfaceKey, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import InventoryRecord, ObservationRef
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.coordination import repository
from elspeth.web.sessions import service
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.routes.composer import proposals
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.app_session_engines import APP_SESSION_ENGINES
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.composer.conftest import _make_settings
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.composer.test_compose_loop_wire_decode import _persisted_assistant_entries, _settings_for
from tests.unit.web.composer.test_private_evidence_persistence import _private_rows
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.observations import ResourceObservation, VariantObservation, WireObservation, case_bytes
from tests.unit.web.composer.tool_dictionary.web_cases import WebStep, _arguments, _extra_refusal, _feedback, _observe_schema_rejection
from tests.unit.web.sessions.test_routes import _make_app, _save_test_composition_state

_TOOL = ToolId("set_metadata")
_UNCHANGED = "The pipeline is unchanged; no proposal was submitted for approval."


def _invalid_arguments(refusal: str, strict: bool) -> dict[str, Any]:
    if refusal == "extra":
        return _arguments("set_metadata", "extra", strict)
    if refusal == "blank-name":
        return {"patch": {"name": "   ", "description": None} if strict else {"name": "   "}}
    if refusal == "invalid-description":
        return {"patch": {"name": None, "description": 42} if strict else {"description": 42}}
    raise ValueError("unknown metadata refusal")


@dataclass(frozen=True, slots=True)
class Checkpoint:
    head: str
    version: int
    metadata: PipelineMetadata
    pending: int
    proposal_id: str | None
    status: str | None
    actor: str | None
    events: tuple[tuple[str, str, str], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "head": self.head,
            "version": self.version,
            "metadata": serialize_stored_metadata(self.metadata),
            "pending": self.pending,
            "proposal_id": self.proposal_id,
            "status": self.status,
            "actor": self.actor,
            "events": self.events,
        }


async def _checkpoint(sessions: SessionServiceImpl, sid: UUID) -> Checkpoint:
    current = await sessions.get_current_state(sid)
    assert current is not None
    rows = await sessions.list_composition_proposals(sid)
    pending = await sessions.list_composition_proposals(sid, status="pending")
    history = [event for event in await sessions.list_proposal_events(sid) if event.proposal_id is not None]
    events = tuple((str(event.id), event.event_type, event.actor) for event in history)
    if rows:
        (row,) = rows
        authority = await sessions.get_authoritative_composition_proposal(session_id=sid, proposal_id=row.id)
        assert authority.row == row and authority.pipeline is None
        assert all(event.proposal_id == row.id for event in history)
        if row.status == "committed":
            assert row.committed_state_id == current.id
        else:
            assert row.committed_state_id is None
    return Checkpoint(
        str(current.id),
        current.version,
        state_from_record(current).metadata,
        len(pending),
        str(rows[0].id) if rows else None,
        rows[0].status if rows else None,
        events[-1][2] if events else None,
        events,
    )


@dataclass(frozen=True, slots=True)
class ApprovalRun:
    surface: SurfaceKey
    decision: str
    base: Checkpoint
    waiting: Checkpoint
    settled: Checkpoint
    refused: WebStep
    corrected: WebStep
    preview: ToolResult
    replay: ToolResult | None
    refusal: str

    def observation(self) -> VariantObservation:
        """Only the provider turn has Web tool invocations. Decisions are session events."""
        dialect = self.surface.member.dialect
        assert dialect is not None
        case = f"approval-{self.decision}"
        if self.refusal != "extra":
            case += f"-{self.refusal}"
        ref = ObservationRef(_TOOL, case, f"web.{dialect.value}")
        return VariantObservation(ref, self.surface, (self.refused.observation(), self.corrected.observation()))

    def capture(self) -> bytes:
        variant = self.observation()
        return json.dumps(
            {
                "web": case_bytes(_TOOL, variant.ref.case_id, "test", (variant,)).decode(),
                "preview": self.preview.updated_state.to_dict(),
                "base": self.base.to_dict(),
                "waiting": self.waiting.to_dict(),
                "settled": self.settled.to_dict(),
                "replay": self.replay.updated_state.to_dict() if self.replay is not None else None,
            },
            sort_keys=True,
            allow_nan=False,
        ).encode()


async def _compose(
    composer: ComposerServiceImpl,
    sessions: SessionServiceImpl,
    sid: UUID,
    before: CompositionState,
    base: Checkpoint,
    equal: bool,
    fault: str,
) -> tuple[WebStep, WebStep, ToolResult, Checkpoint]:
    strict = composer._planner_dialect is ToolContractDialect.OPENAI_STRICT
    ids = (f"call_{fault}", "call_corrected")
    bad = _invalid_arguments(fault, strict)
    if equal:
        bad["patch"]["name"] = before.metadata.name
    calls: list[dict[str, Any]] = []
    snapshots: list[Checkpoint] = []
    batches: list[_DispatchOutcome] = []
    previews: list[ToolResult | ToolArgumentError] = []
    admitted: list[str] = []

    async def completion(**kwargs: Any) -> Any:
        index = len(calls)
        calls.append(deepcopy({"messages": kwargs["messages"], "tools": kwargs["tools"]}))
        snapshots.append(await _checkpoint(sessions, sid))
        if index == 0:
            return _tool_batch_response((ids[0], "set_metadata", bad))
        feedback = json.loads(_feedback(kwargs["messages"], ids[index - 1])[0].text)
        if index == 1:
            assert feedback["success"] is False
            assert snapshots[1] == base
            if fault == "extra":
                assert feedback == _extra_refusal("set_metadata", strict)
                repaired = dict(bad)
                del repaired["extra"]
            else:
                repaired = _arguments("set_metadata", "rename", strict)
            return _tool_batch_response((ids[1], "set_metadata", repaired))
        assert index == 2
        if not equal:
            assert "until the user accepts or rejects" in feedback["data"]["message"]
        return _make_llm_response(content="There is no change." if equal else "Awaiting approval.")

    execute = tool_batch.execute_tool
    batch = tool_batch.run_tool_batch
    admit = ToolArgumentBinding.admit

    def observe_dispatch(*args: Any, **kwargs: Any) -> ToolResult:
        try:
            result = execute(*args, **kwargs)
        except ToolArgumentError as error:
            previews.append(error)
            raise
        previews.append(result)
        return result

    async def observe_batch(**kwargs: Any) -> tuple[_DispatchOutcome, int]:
        dispatch, used = await batch(**kwargs)
        batches.append(dispatch)
        return dispatch, used

    def observe_admit(self: ToolArgumentBinding, *args: Any, **kwargs: Any) -> BoundToolCall:
        bound = admit(self, *args, **kwargs)
        assert bound.arguments is not None
        admitted.append(bound.arguments.model_dump_json(exclude_unset=True))
        return bound

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
        patch.setattr("litellm.acompletion", completion)
        patch.setattr(tool_batch, "run_tool_batch", observe_batch)
        patch.setattr(tool_batch, "execute_tool", observe_dispatch)
        _observe_schema_rejection(patch, previews)
        patch.setattr(ToolArgumentBinding, "admit", observe_admit)
        async with acquire_compose_context(sessions, sid) as context:
            message = await sessions.add_message(
                sid, "user", "Set the pipeline name.", writer_principal="route_user_message", session_operation_context=context
            )
            result = await composer.compose(
                message.content,
                [],
                before,
                session_id=str(sid),
                current_state_id=base.head,
                user_id="alice",
                user_message_id=str(message.id),
                session_operation_context=context,
            )
    assert result.state == before and len(calls) == 3
    assert snapshots[:2] == [base, base] and snapshots[2] == await _checkpoint(sessions, sid)
    refusal, preview = previews
    assert type(refusal) is ToolArgumentError and type(preview) is ToolResult
    (admission,) = admitted
    messages = await sessions.get_messages(sid, limit=None)
    stored = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(sid)) for row in _private_rows(messages)]
    checkpoints = [item for item in stored if item.status == "provider_request"]
    for item, request in zip(checkpoints, calls, strict=True):
        assert item.arguments.content is not None
        prepared = json.loads(item.arguments.content)
        assert prepared["messages"] == request["messages"] and prepared["tools"] == request["tools"]
    entries = _persisted_assistant_entries(composer, str(sid))
    steps = []
    diagnostics = [item for item in stored if item.status != "provider_request"]
    for index, (call_id, dispatch, diagnostic) in enumerate(zip(ids, batches, diagnostics, strict=True)):
        (function,) = [tool["function"] for tool in calls[index]["tools"] if tool["function"]["name"] == "set_metadata"]
        (invocation,) = dispatch.private_invocations
        (outcome,) = dispatch.tool_outcomes
        actual = refusal if index == 0 else outcome.response
        assert type(actual) in (ToolArgumentError, ToolResult)
        entry = entries[call_id]
        assert entry["strict_sent"] is function.get("strict")
        blocks = _feedback(calls[index + 1]["messages"], call_id)
        steps.append(
            WebStep(
                before,
                dispatch.state,
                actual,
                admission if index else None,
                invocation,
                diagnostic,
                WireObservation(blocks, entry["strict_sent"], entry["wire_conformant"], None, 1),
                ResourceObservation((snapshots[index].pending, snapshots[index + 1].pending), None, None),
            )
        )
    if not equal:
        (row,) = await sessions.list_composition_proposals(sid)
        assert row.user_message_id == message.id and str(row.base_state_id) == base.head
        assert row.tool_call_id == ids[1] and row.tool_name == "set_metadata"
        assert deep_thaw(row.arguments_json) == json.loads(admission)
        assert row.tool_arguments_hash == stable_hash(json.loads(admission))
    return steps[0], steps[1], preview, snapshots[2]


async def _decide(
    client: AsyncClient, sessions: SessionServiceImpl, sid: UUID, seed: CompositionStateData, waiting: Checkpoint, decision: str
) -> tuple[Checkpoint, ToolResult | None]:
    if decision == "equal":
        return waiting, None
    path = f"/api/sessions/{sid}/proposals/{waiting.proposal_id}"
    replay: list[ToolResult] = []
    execute = proposals.execute_tool

    def observe_accept(*args: Any, **kwargs: Any) -> ToolResult:
        result = execute(*args, **kwargs)
        replay.append(result)
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(proposals, "execute_tool", observe_accept)
        if decision == "stale":
            # Even equivalent contents cannot authorize a different base revision.
            newer = await _save_test_composition_state(sessions, sid, seed, provenance="session_seed")
            stale = await _checkpoint(sessions, sid)
            assert stale == replace(waiting, head=str(newer.id), version=waiting.version + 1)
            conflict = await client.post(path + "/accept")
            assert conflict.status_code == 409 and conflict.json()["detail"]["error_type"] == "proposal_base_state_changed"
            assert await _checkpoint(sessions, sid) == stale
        if decision == "accept":
            accepted = await client.post(path + "/accept")
            assert accepted.status_code == 200, accepted.text
            settled = await _checkpoint(sessions, sid)
            assert accepted.json()["committed_state_id"] == settled.head
            repeated = await client.post(path + "/accept")
            assert repeated.status_code == 409 and repeated.json()["detail"] == "Only pending proposals can be accepted."
            assert await _checkpoint(sessions, sid) == settled
            (applied,) = replay
            return settled, applied
        rejected = await client.post(path + "/reject", json={})
        assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
        assert not replay
        return await _checkpoint(sessions, sid), None


async def run_approval_case(
    snapshot: RegistrarSnapshot, root: Path, dialect: ToolContractDialect, decision: str, *, refusal: str = "extra"
) -> ApprovalRun:
    if decision not in {"accept", "reject", "stale", "equal"}:
        raise ValueError("unknown approval decision")
    if refusal != "extra" and decision != "accept":
        raise ValueError("paired metadata refusal requires corrected acceptance")
    name = _TOOL.value
    record = InventoryRecord(
        _TOOL, snapshot.origins()[name], dict(snapshot.declared_kinds)[name], (), eligibility_for(snapshot, name).members
    )
    (surface,) = (
        fact.surface
        for fact in surface_facts(snapshot, record)
        if fact.surface.carrier is Carrier.WEB_TURN and fact.surface.lifecycle is Lifecycle.STAGE and fact.surface.member.dialect is dialect
    )
    async with AsyncExitStack() as stack:
        app, sessions = _make_app(root)
        # Close it here: the shared cleanup runs only after the whole test.
        stack.callback(APP_SESSION_ENGINES.remove, sessions._engine)
        stack.callback(sessions._engine.dispose)
        # Each isolated store gets the same sequence of distinct IDs at creation.
        # Leave operation IDs, lease tokens and lease clocks under real authority.
        inputs = stack.enter_context(pytest.MonkeyPatch.context())
        ids = count(1)
        ticks = count(0, 1_000_000)
        inputs.setattr(repository, "_new_session_id", lambda: UUID(int=next(ids), version=4))
        inputs.setattr(service, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(ids), version=4), uuid5=uuid5))
        inputs.setattr(audit, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 1, 1, tzinfo=UTC).astimezone(tz)))
        inputs.setattr(audit, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks)))
        settings = _make_settings(root, composer_model=_settings_for(dialect).composer_model)
        composer = ComposerServiceImpl.for_trained_operator(catalog=app.state.catalog_service, settings=settings, sessions_service=sessions)
        assert composer._planner_dialect is dialect
        client = await stack.enter_async_context(AsyncClient(transport=ASGITransport(app=app), base_url="http://test"))
        created = await client.post("/api/sessions", json={"title": "Metadata review"})
        sid = UUID(created.json()["id"])
        preferences = await client.patch(
            f"/api/sessions/{sid}/composer/preferences", json={"trust_mode": "explicit_approve", "density_default": "high"}
        )
        assert preferences.status_code == 200 and preferences.json()["trust_mode"] == "explicit_approve"
        schema = {"mode": "observed"}
        seed = CompositionStateData(
            source={
                "plugin": "csv",
                "on_success": "main",
                "on_validation_failure": "discard",
                "options": {"path": f"blobs/{sid}/input.csv", "schema": schema},
            },
            outputs=[
                {
                    "name": "main",
                    "plugin": "csv",
                    "on_write_failure": "discard",
                    "options": {"path": f"outputs/{sid}/out.csv", "schema": schema},
                }
            ],
            metadata_={"name": "Orders", "description": "Saved description"},
        )
        initial = await _save_test_composition_state(sessions, sid, seed, provenance="session_seed")
        base = await _checkpoint(sessions, sid)
        refused, corrected, preview, waiting = await _compose(
            composer, sessions, sid, state_from_record(initial), base, decision == "equal", refusal
        )
        settled, replay = await _decide(client, sessions, sid, seed, waiting, decision)
        assert len(await sessions.get_state_versions(sid)) == (2 if decision in {"accept", "stale"} else 1)
        return ApprovalRun(surface, decision, base, waiting, settled, refused, corrected, preview, replay, refusal)


def assert_approval_meaning(run: ApprovalRun) -> None:
    base, waiting, settled = run.base, run.waiting, run.settled
    assert base.pending == 0 and base.events == () and base.proposal_id is None
    assert base.metadata == PipelineMetadata(name="Orders", description="Saved description")
    strict = run.surface.member.dialect is ToolContractDialect.OPENAI_STRICT
    equal = run.decision == "equal"
    target = "Orders" if equal else "Dispatch"
    semantic = {"patch": {"name": target}}
    for index, step in enumerate((run.refused, run.corrected)):
        step.check_reload()
        inv = step.invocation
        assert inv.actor == "composer-web:user-alice" and inv.tool_call_id == (f"call_{run.refusal}", "call_corrected")[index]
        assert inv.version_before == base.version and step.before == step.after == run.refused.before
        assert step.before.version == base.version and step.before.metadata == base.metadata
        assert step.resources.pending_proposals == (base.pending, waiting.pending if index else base.pending)
        assert step.wire.blocks[0].role == "tool" and step.wire.blocks[0].call_id == inv.tool_call_id
        assert step.wire.strict_stamp is (True if strict else None)
        assert step.wire.wire_conformant is (index == 1 or run.refusal == "blank-name")
        assert inv.private_authoring is not None
        expected = _arguments("set_metadata", "rename", strict) if index else _invalid_arguments(run.refusal, strict)
        if equal:
            expected["patch"]["name"] = target
        assert inv.private_authoring.raw_arguments == json.dumps(expected)
        assert inv.result_canonical is not None
        recorded = json.loads(inv.result_canonical)
        feedback = json.loads(step.wire.blocks[0].text)
        if equal and index == 1:
            # The invocation retains the owned requirements. Web projects only
            # the text of the applicable hint into the next provider request.
            assert recorded["post_call_hints"] == [{"text": _UNCHANGED, "requires_tools": []}]
            assert feedback == {**recorded, "post_call_hints": [_UNCHANGED]}
        else:
            assert feedback == recorded
    err = run.refused.actual
    assert type(err) is ToolArgumentError
    if run.refusal == "blank-name":
        assert err.category is ToolArgumentErrorCategory.MODEL_VALIDATION and err.code == "invalid_metadata_name"
        assert err.schema_violations == (SchemaViolation(("patch", "name"), SchemaViolationCode.INVALID_VALUE),)
        body = {
            "success": False,
            "error_code": "invalid_metadata_name",
            "error": "Tool 'set_metadata' requires a nonblank patch.name.",
            "validation_errors": [{"loc": ["patch", "name"], "msg": "Value is invalid", "type": "invalid_value"}],
        }
    else:
        assert err.category is ToolArgumentErrorCategory.SCHEMA_SHAPE and err.code == "schema_validation"
        if run.refusal == "extra":
            assert err.schema_violations == (SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=True),)
            body = _extra_refusal("set_metadata", strict)
        else:
            assert run.refusal == "invalid-description"
            assert err.schema_violations == (SchemaViolation(("patch", "description"), SchemaViolationCode.INVALID_TYPE),)
            body = {
                "success": False,
                "error_code": "schema_validation",
                "error": "Tool 'set_metadata' arguments do not match the declared schema.",
                "validation_errors": [{"loc": ["patch", "description"], "msg": "Value has invalid type", "type": "invalid_type"}],
            }
    assert run.refused.invocation.status is ComposerToolStatus.ARG_ERROR and run.refused.admitted is None
    assert run.refused.invocation.error_category is err.category and run.refused.invocation.version_after is None
    assert run.refused.wire.blocks[0].text == json.dumps(body)
    assert run.corrected.admitted is not None and json.loads(run.corrected.admitted) == semantic
    assert run.corrected.invocation.status is ComposerToolStatus.SUCCESS and run.corrected.invocation.version_after == base.version
    # The raw handler builds a candidate revision even for an equal patch.
    # Only the unchanged base is returned by explicit approval in either case.
    assert run.preview.success is True
    assert run.preview.updated_state == replace(
        run.corrected.before, version=base.version + 1, metadata=PipelineMetadata(name=target, description="Saved description")
    )
    outcome = run.corrected.actual
    assert type(outcome) is ToolResult and outcome.success and outcome.updated_state == run.corrected.before
    payload = json.loads(run.corrected.wire.blocks[0].text)
    assert payload["success"] is True and type(payload["version"]) is int
    assert payload["version"] == run.corrected.after.version == base.version and payload["data"] == deep_thaw(outcome.data)
    if equal:
        assert payload["data"]["changed_fields"] == []
        assert payload["post_call_hints"] == [_UNCHANGED]
        assert base == waiting == settled and run.replay is None
        return
    assert deep_thaw(run.preview.data) == {"changed_fields": ["name"]}
    assert waiting.head == base.head and waiting.version == base.version and waiting.metadata == base.metadata
    assert waiting.status == "pending" and waiting.pending == 1 and waiting.proposal_id is not None
    (event,) = waiting.events
    assert event[1:] == ("proposal.created", "composer-web:user:alice") and waiting.actor == event[2]
    data = payload["data"]
    assert data["status"] == "APPROVAL_REQUIRED" and data["proposal_id"] == waiting.proposal_id
    assert data["tool_name"] == "set_metadata"
    assert data["message"] == (
        "The proposal is recorded and awaits human approval; it has not been applied. This result's "
        "validation describes the unchanged current pipeline and does not validate the proposed change. "
        "Send no further pipeline changes until the user accepts or rejects this proposal."
    )
    assert settled.pending == 0 and settled.proposal_id == waiting.proposal_id and settled.actor == "user:alice"
    first, last = settled.events
    assert first == event and last[2] == settled.actor
    if run.decision == "accept":
        assert last[1] == "proposal.accepted" and settled.status == "committed"
        assert settled.version == base.version + 1 and settled.head != base.head
        assert run.replay is not None and run.replay.success and run.replay.updated_state == run.preview.updated_state
        assert settled.metadata == PipelineMetadata(name="Dispatch", description="Saved description")
    else:
        assert last[1] == "proposal.rejected" and settled.status == "rejected" and run.replay is None
        assert settled.metadata == base.metadata and settled.version == base.version + (run.decision == "stale")
        assert (settled.head == base.head) is (run.decision == "reject")
