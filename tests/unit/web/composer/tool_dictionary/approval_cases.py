"""Explicit approval uses a fenced Web turn and the local user decision routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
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
from sqlalchemy.engine import Engine

from elspeth.contracts.composer_audit import ComposerToolStatus, SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import ProposalAcceptance
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttempt
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.canonical import stable_hash
from elspeth.web.composer import audit, tool_batch
from elspeth.web.composer._compose_loop_carriers import _DispatchOutcome
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata, serialize_stored_metadata
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.coordination import repository
from elspeth.web.interpretation_state import with_prompt_shield_reviews
from elspeth.web.sessions import service
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.models import composition_proposals_table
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
from tests.unit.web.composer.tool_dictionary.case_groups import VARIANTS
from tests.unit.web.composer.tool_dictionary.drafts import complete, draft_of
from tests.unit.web.composer.tool_dictionary.evidence import same
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments, instructed_decision
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, REFUSALS, UNCONFORMING
from tests.unit.web.composer.tool_dictionary.observations import (
    REVISION,
    FrameBoundary,
    Missing,
    RefusedFrameObservation,
    VariantObservation,
    WireObservation,
    case_bytes,
    check_invocation,
    made,
)
from tests.unit.web.composer.tool_dictionary.session_store import (
    Holdings,
    add_rows,
    counted,
    held,
    record_retired_approvals,
    stored_draft,
)
from tests.unit.web.composer.tool_dictionary.surfaces import (
    Carrier,
    Lifecycle,
    ObservationRef,
    RegistrarSnapshot,
    SurfaceKey,
    ToolId,
    executable_surfaces,
)
from tests.unit.web.composer.tool_dictionary.web_cases import (
    WebStep,
    _arguments,
    _feedback,
    _observe_schema_rejection,
    _recorded_messages,
    _refusal,
    _sequence,
)
from tests.unit.web.sessions.test_routes import _make_app, _save_test_composition_state

_TOOL = ToolId("set_metadata")
_WAITING = "approval_proposal_pending"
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
    # The newest proposal is the one in question. An earlier one can only stand beside it once it is decided.
    row = (pending or rows)[-1] if rows else None
    if row is not None:
        assert all(item.status != "pending" for item in rows if item.id != row.id)
        authority = await sessions.get_authoritative_composition_proposal(session_id=sid, proposal_id=row.id)
        assert authority.row == row and authority.pipeline is None
        assert {event.proposal_id for event in history} == {item.id for item in rows}
        if row.status == "committed":
            assert row.committed_state_id == current.id
        else:
            assert row.committed_state_id is None
    return Checkpoint(
        str(current.id),
        current.version,
        state_from_record(current).metadata,
        len(pending),
        str(row.id) if row is not None else None,
        row.status if row is not None else None,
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
                "web": case_bytes(_TOOL, variant.ref.case_id, REVISION, (variant,)).decode(),
                "preview": self.preview.updated_state.to_dict(),
                "base": self.base.to_dict(),
                "waiting": self.waiting.to_dict(),
                "settled": self.settled.to_dict(),
                "replay": self.replay.updated_state.to_dict() if self.replay is not None else None,
            },
            sort_keys=True,
            allow_nan=False,
        ).encode()


type Outcome = ToolResult | ToolArgumentError | RefusedFrameObservation


@dataclass(frozen=True, slots=True)
class ApprovalTurn:
    """One Web turn in which each edit waits for the user. ``previews`` holds what the tool itself answered."""

    steps: tuple[WebStep, ...]
    previews: tuple[Outcome, ...]
    checkpoints: tuple[Checkpoint, ...]


# Stands for the arguments of the call that the refusal before it asks for.
AS_TOLD = object()


async def _compose(
    composer: ComposerServiceImpl,
    sessions: SessionServiceImpl,
    sid: UUID,
    before: CompositionState,
    base: Checkpoint,
    root: Path,
    sends: tuple[tuple[str, Any], ...],
) -> ApprovalTurn:
    """Send these calls of the edit, one in each reply of the provider, and record what became of each."""
    ids = tuple(call_id for call_id, _ in sends)
    calls: list[dict[str, Any]] = []
    sent: list[Any] = []
    snapshots: list[Checkpoint] = []
    holdings: list[Holdings] = []
    drafts: list[CompositionState] = []
    batches: list[_DispatchOutcome] = []
    previews: list[Outcome] = []
    admitted: dict[int, str] = {}

    async def completion(**kwargs: Any) -> Any:
        index = len(calls)
        calls.append(deepcopy({"messages": kwargs["messages"], "tools": kwargs["tools"]}))
        snapshots.append(await _checkpoint(sessions, sid))
        with sessions._engine.connect() as connection:
            holdings.append(held(connection, root))
        drafts.append(await stored_draft(sessions, sid))
        if index >= len(sends):
            # A turn that ends in a refusal may ask the provider again before it gives up.
            assert index <= len(sends) + 2, kwargs["messages"][-1]
            return _make_llm_response(content="Done.")
        arguments = sends[index][1]
        if arguments is AS_TOLD:
            arguments = instructed_arguments(json.loads(_feedback(kwargs["messages"], ids[index - 1])[0].text), sent[-1])
            assert arguments is not None, "the refusal does not say which call to make"
        sent.append(arguments)
        reply = _tool_batch_response((ids[index], "set_metadata", {}))
        reply.choices[0].message.tool_calls[0].function.arguments = json.dumps(arguments)
        return reply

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
        if len(previews) < len(batches):
            # No tool received the call: a proposal waits already, or the arguments were not an object.
            (record,) = dispatch.private_invocations
            (answered,) = dispatch.tool_outcomes
            if type(answered.response) is ToolResult:
                assert not answered.response.success and snapshots[-1].pending == 1
                previews.append(answered.response)
            else:
                assert record.error_category is ToolArgumentErrorCategory.WIRE_NOT_OBJECT and record.result_canonical is not None
                previews.append(RefusedFrameObservation(FrameBoundary.WEB_REPLY, record.error_category.value, record.result_canonical))
        return dispatch, used

    def observe_admit(self: ToolArgumentBinding, *args: Any, **kwargs: Any) -> BoundToolCall:
        bound = admit(self, *args, **kwargs)
        assert bound.arguments is not None
        assert len(previews) not in admitted
        admitted[len(previews)] = bound.arguments.model_dump_json(exclude_unset=True)
        return bound

    with pytest.MonkeyPatch.context() as patch, made(ComposerPlannerAttempt) as attempts:
        patch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
        patch.setattr("litellm.acompletion", completion)
        patch.setattr(tool_batch, "run_tool_batch", observe_batch)
        patch.setattr(tool_batch, "execute_tool", observe_dispatch)
        _observe_schema_rejection(patch, previews)
        patch.setattr(ToolArgumentBinding, "admit", observe_admit)
        async with acquire_compose_context(sessions, sid) as context:
            earlier = len(await sessions.get_messages(sid, limit=None))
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
    assert not attempts and drafts[0] == before
    assert result.state == before and len(calls) > len(sends) == len(batches) == len(previews)
    assert snapshots[0] == base and snapshots[len(sends)] == await _checkpoint(sessions, sid)
    messages = (await sessions.get_messages(sid, limit=None))[earlier:]
    stored = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(sid)) for row in _private_rows(messages)]
    checkpoints = [item for item in stored if item.status == "provider_request"]
    for item, request in zip(checkpoints, calls, strict=True):
        assert item.arguments.content is not None
        prepared = json.loads(item.arguments.content)
        assert prepared["messages"] == _recorded_messages(request["messages"]) and prepared["tools"] == request["tools"]
    entries = _persisted_assistant_entries(composer, str(sid))
    steps: list[WebStep] = []
    diagnostics = [item for item in stored if item.status != "provider_request"]
    for index, (call_id, dispatch, diagnostic) in enumerate(zip(ids, batches, diagnostics, strict=True)):
        assert dispatch.state == drafts[index + 1], "the turn works on another draft than the saved one"
        (function,) = [tool["function"] for tool in calls[index]["tools"] if tool["function"]["name"] == "set_metadata"]
        (invocation,) = dispatch.private_invocations
        check_invocation(invocation, admitted.get(index))
        (outcome,) = dispatch.tool_outcomes
        preview = previews[index]
        actual = preview if outcome.response is None else outcome.response
        assert (type(actual) is ToolResult) is (type(preview) is ToolResult)
        entry = entries[call_id]
        assert entry["strict_sent"] is function.get("strict")
        blocks = _feedback(calls[index + 1]["messages"], call_id)
        steps.append(
            WebStep(
                drafts[index],
                drafts[index + 1],
                actual,
                admitted[index] if index in admitted else None,
                invocation,
                diagnostic,
                WireObservation(blocks, entry["strict_sent"], entry["wire_conformant"], None, 1),
                counted(holdings[index], holdings[index + 1], information=Missing.ABSENT, attempt=Missing.ABSENT),
            )
        )
    for row in await sessions.list_composition_proposals(sid):
        if row.tool_call_id not in ids:
            continue
        # What waits for the user is the call as it was admitted.
        admission = json.loads(admitted[ids.index(row.tool_call_id)])
        assert row.user_message_id == message.id and str(row.base_state_id) == base.head
        assert row.tool_name == "set_metadata" and same(deep_thaw(row.arguments_json), admission)
        assert row.tool_arguments_hash == stable_hash(admission)
    return ApprovalTurn(tuple(steps), tuple(previews), tuple(snapshots[: len(sends) + 1]))


async def _decide(
    client: AsyncClient, sessions: SessionServiceImpl, sid: UUID, seed: CompositionStateData, waiting: Checkpoint, decision: str
) -> tuple[Checkpoint, ToolResult | None]:
    if decision == "equal":
        return waiting, None
    path = f"/api/sessions/{sid}/proposals/{waiting.proposal_id}"
    (stored,) = await sessions.list_composition_proposals(sid, status="pending")
    replay: list[ToolResult] = []
    execute = proposals.execute_tool

    def observe_accept(name: str, received: ReceivedToolArguments, *args: Any, **kwargs: Any) -> ToolResult:
        assert name == stored.tool_name and same(received.to_wire(), deep_thaw(stored.arguments_json))
        assert kwargs["tool_arguments_hash"] == stored.tool_arguments_hash
        assert kwargs["effect_origin"] == ProposalAcceptance(stored.id) and kwargs["validate_arguments"] is True
        result = execute(name, received, *args, **kwargs)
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


def _staging_surface(snapshot: RegistrarSnapshot, dialect: ToolContractDialect) -> SurfaceKey:
    name = _TOOL.value
    (surface,) = (
        surface
        for surface in executable_surfaces(snapshot, name)
        if surface.carrier is Carrier.WEB_TURN and surface.lifecycle is Lifecycle.STAGE and surface.member.dialect is dialect
    )
    return surface


@dataclass(frozen=True, slots=True)
class ApprovalSession:
    """A session with a saved draft whose user approves each edit first."""

    client: AsyncClient
    sessions: SessionServiceImpl
    composer: ComposerServiceImpl
    sid: UUID
    root: Path
    seed: CompositionStateData
    draft: CompositionState
    base: Checkpoint

    async def reloaded(self) -> ApprovalSession:
        """The same session with the draft that is saved now."""
        record = await self.sessions.get_current_state(self.sid)
        assert record is not None
        return replace(self, draft=state_from_record(record), base=await _checkpoint(self.sessions, self.sid))

    async def turn(self, *sends: tuple[str, Any]) -> ApprovalTurn:
        return await _compose(self.composer, self.sessions, self.sid, self.draft, self.base, self.root, sends)


@asynccontextmanager
async def approval_session(
    root: Path,
    dialect: ToolContractDialect,
    draft: CompositionState | Callable[[Engine, UUID], Awaitable[CompositionState]],
    *,
    metadata_only: bool = False,
) -> AsyncIterator[ApprovalSession]:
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
        if callable(draft):
            draft = await draft(sessions._engine, sid)
        if metadata_only:
            draft = with_prompt_shield_reviews(draft, composer._policy_context.build("alice")[0])
        seed = checkpoint_data(draft)
        initial = await _save_test_composition_state(sessions, sid, seed, provenance="session_seed")
        with sessions._engine.begin() as connection:
            add_rows(connection, sessions._engine, str(sid), str(initial.id), root, finished=bool(draft.outputs))
        record_retired_approvals(sessions)
        base = await _checkpoint(sessions, sid)
        yield ApprovalSession(client, sessions, composer, sid, root, seed, state_from_record(initial), base)


async def run_waiting_case(snapshot: RegistrarSnapshot, root: Path, *, moved: bool) -> tuple[VariantObservation, ...]:
    """An edit is refused because another one waits. The user decides as the refusal says, and the edit is asked again."""
    case_id = "waiting-moved" if moved else "waiting"
    observed = []
    for dialect in (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT):
        strict = dialect is ToolContractDialect.OPENAI_STRICT
        first, second = (_arguments(_TOOL.value, case, strict) for case in ("rename", "describe"))
        async with approval_session(
            root / dialect.value, dialect, draft_of(case_id, f"staged.{dialect.value}"), metadata_only=True
        ) as session:
            waits = await session.turn(("call_0", first))
            assert_staged_meaning("rename", strict, session.base, waits)
            if moved:
                # The draft that the waiting edit was made for is no longer the saved one.
                await _save_test_composition_state(session.sessions, session.sid, session.seed, provenance="session_seed")
            refused = await (await session.reloaded()).turn(("call_1", second))
            (refusal,) = refused.steps
            decision = instructed_decision(json.loads(refusal.wire.blocks[0].text))
            assert decision is not None, "the refusal does not say what the user has to decide"
            proposal, verb = decision
            assert (proposal, verb) == (waits.checkpoints[-1].proposal_id, "reject" if moved else "accept")
            path = f"/api/sessions/{session.sid}/proposals/{proposal}/{verb}"
            decided = await (session.client.post(path) if verb == "accept" else session.client.post(path, json={}))
            assert decided.status_code == 200, decided.text
            asked = await (await session.reloaded()).turn(("call_2", second))
        steps = (*waits.steps, *refused.steps, *asked.steps)
        observed.append(
            VariantObservation(
                ObservationRef(_TOOL, case_id, f"staged.{dialect.value}"),
                _staging_surface(snapshot, dialect),
                tuple(step.observation() for step in steps),
            )
        )
    return tuple(observed)


async def run_staged_case(snapshot: RegistrarSnapshot, root: Path, case_id: str) -> tuple[VariantObservation, ...]:
    """Make the calls of an ordinary case while each edit waits for the user."""
    observed = []
    for dialect in (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT):
        variant = f"staged.{dialect.value}"
        if variant not in VARIANTS[_TOOL.value, case_id]:
            continue
        strict = dialect is ToolContractDialect.OPENAI_STRICT
        async with approval_session(root / dialect.value, dialect, draft_of(case_id, variant), metadata_only=True) as session:
            first, *later = _sequence(_TOOL.value, case_id)
            sends = [_arguments(_TOOL.value, first, strict)]
            sends.extend(AS_TOLD if case_id == "root-repair" else _arguments(_TOOL.value, sent, strict) for sent in later)
            turn = await session.turn(*((f"call_{index}", arguments) for index, arguments in enumerate(sends)))
        if case_id == "root-repair":
            assert_staged_repair(strict, session.base, turn)
        else:
            assert_staged_meaning(case_id, strict, session.base, turn)
        preview = turn.previews[0]
        if type(preview) is ToolResult:
            # The tool made a candidate of its own. The session keeps the draft that it had.
            assert preview.updated_state.metadata == {**EDITS, **UNCONFORMING}[case_id].applied(session.base.metadata)
        observed.append(
            VariantObservation(
                ObservationRef(_TOOL, case_id, variant),
                _staging_surface(snapshot, dialect),
                tuple(step.observation() for step in turn.steps),
            )
        )
    return tuple(observed)


def assert_staged_repair(strict: bool, base: Checkpoint, turn: ApprovalTurn) -> None:
    """The refused call leaves nothing behind. The call that the refusal asks for waits as one proposal."""
    (refused, repaired), (refusal, preview), (before, between, after) = turn.steps, turn.previews, turn.checkpoints
    assert_staged_meaning("extra", strict, base, ApprovalTurn((refused,), (refusal,), (before, between)))
    assert_staged_meaning("rename", strict, base, ApprovalTurn((repaired,), (preview,), (between, after)))


def assert_staged_meaning(case_id: str, strict: bool, base: Checkpoint, turn: ApprovalTurn) -> None:
    """A change waits as one proposal. Equal content and a refused call leave nothing behind."""
    step, *again = turn.steps
    before, after, *last = turn.checkpoints
    if case_id == "repeat":
        # A second change while the first one waits is refused, even if it is the same change.
        (second,) = again
        second.check_reload()
        assert last == [after] and second.before == second.after == step.before and second.invocation.cache_hit is False
        refused = json.loads(second.wire.blocks[0].text)
        assert refused["success"] is False and refused["version"] == base.version
        # The refusal stands first, and what the unfinished draft already had wrong follows it.
        standing = [entry.error_code for entry in step.before.validate().errors]
        assert _WAITING not in standing
        assert [entry["error_code"] for entry in refused["validation"]["errors"]] == [_WAITING, *standing], refused
    else:
        assert not again and not last
    step.check_reload()
    assert before == base and step.before == step.after
    assert (after.head, after.version, after.metadata) == (base.head, base.version, base.metadata)
    body = json.loads(step.wire.blocks[0].text)
    if case_id in REFUSALS:
        assert after == base and body == _refusal(_TOOL.value, case_id, strict)
        return
    edit = {**EDITS, **UNCONFORMING}[case_id]
    assert body["success"] is True and body["version"] == base.version
    if edit.applied(base.metadata) == base.metadata:
        assert after == base
        assert body["data"] == edit.receipt(base.metadata) and body["post_call_hints"] == [_UNCHANGED]
        return
    assert after.pending == base.pending + 1 and after.status == "pending"
    assert "post_call_hints" not in body and "validation_delta" not in body
    assert body["data"]["proposal_id"] == after.proposal_id and body["data"]["status"] == "APPROVAL_REQUIRED"


async def run_approval_case(
    snapshot: RegistrarSnapshot, root: Path, dialect: ToolContractDialect, decision: str, *, refusal: str = "extra"
) -> ApprovalRun:
    if decision not in {"accept", "reject", "stale", "equal"}:
        raise ValueError("unknown approval decision")
    if refusal != "extra" and decision != "accept":
        raise ValueError("paired metadata refusal requires corrected acceptance")
    surface = _staging_surface(snapshot, dialect)
    async with approval_session(root, dialect, complete(), metadata_only=True) as session:
        sessions, sid, base = session.sessions, session.sid, session.base
        strict = dialect is ToolContractDialect.OPENAI_STRICT
        bad, corrected_arguments = _invalid_arguments(refusal, strict), _arguments("set_metadata", "rename", strict)
        if decision == "equal":
            bad["patch"]["name"] = corrected_arguments["patch"]["name"] = "Orders"
        turn = await session.turn((f"call_{refusal}", bad), ("call_corrected", corrected_arguments))
        refused, corrected = turn.steps
        first, preview = turn.previews
        assert type(first) is ToolArgumentError and type(preview) is ToolResult
        assert turn.checkpoints[:2] == (base, base)
        waiting = turn.checkpoints[2]
        settled, replay = await _decide(session.client, sessions, sid, session.seed, waiting, decision)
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
        assert not isinstance(step.resources.changed, Missing)
        added = [(name, rows, now) for name, rows, now in step.resources.changed if name == composition_proposals_table.name]
        assert added == ([(composition_proposals_table.name, 0, 1)] if index and not equal else [])
        assert step.wire.blocks[0].role == "tool" and step.wire.blocks[0].call_id == inv.tool_call_id
        assert step.wire.strict_stamp is (True if strict else None)
        assert step.wire.wire_conformant is (index == 1 or run.refusal == "blank-name")
        assert inv.private_authoring is not None
        expected = _arguments("set_metadata", "rename", strict) if index else _invalid_arguments(run.refusal, strict)
        if equal:
            expected["patch"]["name"] = target
        assert inv.private_authoring.raw_arguments == json.dumps(expected)
        if index == 0 and run.refusal == "invalid-description":
            assert step.stored.arguments.content is not None
            assert json.loads(step.stored.arguments.content) == {
                "patch": {"description": "<number filtered: unsupported at an undeclared place>"}
            }
            assert (step.stored.wire_arguments.disposition, step.stored.wire_arguments.reasons) == (
                "unavailable",
                ("unsupported",),
            )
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
            body = _refusal("set_metadata", "extra", strict)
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
