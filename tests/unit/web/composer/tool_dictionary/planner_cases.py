"""Exercise planner discovery, persist its actual audit cohort and inspect the next model request."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttempt, ComposerPlannerAttemptOutcome, ComposerPlannerCode
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer import audit, planner_authoring_aids
from elspeth.web.composer import pipeline_planner as planner
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.planning_application import PlanningApplication
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation
from elspeth.web.composer.tool_offer import ToolOffer
from elspeth.web.composer.tools import get_expression_grammar
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_authoring_reconciliation import _trained_context
from tests.unit.web.composer.test_llm_call_audit_summary import _PlannerAuditHost
from tests.unit.web.composer.test_pipeline_planner import (
    _budget,
    _custody,
    _plan,
    _response_with_call_id,
    _ScriptedCompletion,
    _session_context,
    _text_response,
)
from tests.unit.web.composer.test_pipeline_planner_protocol_rejections import _MALFORMED_NOTICE
from tests.unit.web.composer.test_planner_strict_dialect import _PLANNER_MODEL
from tests.unit.web.composer.test_private_evidence_persistence import _private_rows
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS as _INPUTS
from tests.unit.web.composer.tool_dictionary.drafts import draft_of
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments
from tests.unit.web.composer.tool_dictionary.observations import (
    EvidenceObservation,
    FrameBoundary,
    Missing,
    Receipt,
    RefusedFrameObservation,
    StepObservation,
    TerminalObservation,
    VariantObservation,
    WireObservation,
    capture_step,
    check_invocation,
)
from tests.unit.web.composer.tool_dictionary.session_store import Holdings, counted, fill, held, stored_draft
from tests.unit.web.composer.tool_dictionary.snapshot import _provider_names
from tests.unit.web.composer.tool_dictionary.surfaces import (
    Carrier,
    EntryPath,
    ObservationRef,
    OfferProfile,
    Reach,
    RegistrarSnapshot,
    SurfaceCapability,
    SurfaceKey,
    ToolId,
    eligibility_for,
)
from tests.unit.web.composer.tool_dictionary.web_cases import _MARKERS, _feedback, _instruction

_STRICT = ToolContractDialect.OPENAI_STRICT
_NO_ANSWER = "planning ended"
_NOT_OFFERED = "This tool was not offered in this request. Nothing ran and nothing changed."
_GRAMMAR = "get_expression_grammar"
# The planner asks this often for a usable reply before the senior model takes over.
_UNUSABLE_REPLIES = 3
_CLOSED = "All declared information gaps are closed; emit the terminal proposal now."


@dataclass(frozen=True, slots=True)
class PlannerStep:
    """``before`` and ``after`` are the draft that the session store has around the call. The planner itself holds a copy."""

    before: CompositionState
    after: CompositionState
    actual: ToolResult | ToolArgumentError
    admitted: str | None
    received: str
    invocation: ComposerToolInvocation
    wire: WireObservation
    held: Holdings
    held_after: Holdings

    def observation(self, attempt: ComposerPlannerAttempt) -> StepObservation:
        inv = self.invocation
        assert inv.result_canonical is not None and inv.result_hash is not None
        return capture_step(
            call_id=inv.tool_call_id,
            actual=self.actual,
            before=self.before,
            after=self.after,
            received_arguments_json=self.received,
            admitted_arguments_json=self.admitted,
            meaningful_fields=(),
            wire=self.wire,
            resources=counted(self.held, self.held_after, information=_information(attempt), attempt=_ended(attempt)),
            evidence=EvidenceObservation(
                Receipt(inv.arguments_canonical, inv.arguments_hash, inv),
                Receipt(inv.result_canonical, inv.result_hash, inv),
            ),
        )


def _information(attempt: ComposerPlannerAttempt) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return tuple(item.value for item in attempt.requested_information), tuple(item.value for item in attempt.new_information)


def _ended(attempt: ComposerPlannerAttempt) -> tuple[str, ...]:
    codes = () if attempt.planner_code is None else (attempt.planner_code.value,)
    return (attempt.outcome.value, *codes, *attempt.rejection_codes)


@dataclass(frozen=True, slots=True)
class PlannerFrame:
    """A reply that the planner could not read as a call. It records no invocation. The planner asks the model again.

    The senior model is not asked again: its reply ends the planning, and nobody is told why.
    """

    before: CompositionState
    after: CompositionState
    received: str
    notice: dict[str, Any] | None
    held: Holdings
    held_after: Holdings

    def observation(self, attempt: ComposerPlannerAttempt) -> StepObservation:
        assert attempt.planner_code is not None
        return capture_step(
            call_id="call_0",
            actual=RefusedFrameObservation(
                FrameBoundary.PLANNER_REPLY, attempt.planner_code.value, _NO_ANSWER if self.notice is None else self.notice["content"]
            ),
            before=self.before,
            after=self.after,
            received_arguments_json=self.received,
            admitted_arguments_json=None,
            meaningful_fields=(),
            wire=TerminalObservation(attempt.outcome.value, 0) if self.notice is None else None,
            resources=counted(self.held, self.held_after, information=_information(attempt), attempt=_ended(attempt)),
            evidence=EvidenceObservation(Missing.ABSENT, Missing.ABSENT),
        )


@dataclass(frozen=True, slots=True)
class PlannerExecution:
    ref: ObservationRef
    surface: SurfaceKey
    attempts: tuple[ComposerPlannerAttempt, ...]
    steps: tuple[PlannerStep | PlannerFrame, ...]

    def observation(self) -> VariantObservation:
        return VariantObservation(
            self.ref, self.surface, tuple(step.observation(attempt) for step, attempt in zip(self.steps, self.attempts, strict=False))
        )


def _inputs(name: str, case: str, strict: bool) -> tuple[Any, ...]:
    if case == "excluded":
        return (json.loads(_INPUTS[name, "rename" if name == "set_metadata" else "missing"]),)
    assert name == _GRAMMAR
    read = {"_elspeth_no_arguments": True} if strict else {}
    extra = {"extra": True}
    if case == "read":
        return (read,)
    if case == "repeat":
        return read, read
    if case == "extra":
        return (extra,)
    if case == "root-repair":
        return ({} if strict else extra), read
    if case == "false-marker":
        return {"_elspeth_no_arguments": False}, read
    if case == "omitted":
        return ({},)
    if case == "array":
        return ([],)
    if case in _MARKERS and strict is not (case == "true-marker"):
        return (_MARKERS[case],)
    raise ValueError(case)


async def _reload(
    sessions: Any, sid: UUID, context: Any, recorder: audit.BufferingRecorder, completion: _ScriptedCompletion, lead: int
) -> list[str]:
    await PlanningApplication._persist_pipeline_planner_audit(
        _PlannerAuditHost(sessions),
        session_id=sid,
        current_state_id=None,
        llm_calls=recorder.llm_calls,
        planner_attempts=recorder.planner_attempts,
        invocations=recorder.invocations,
        withheld_replies=recorder.withheld_replies,
        private_candidates=recorder.private_candidates,
        session_operation_context=context,
        visible_tool_events=recorder.visible_tool_events,
    )
    rows = await sessions.get_messages(sid, limit=None)
    envelopes = [deep_thaw(row.tool_calls) for row in rows if row.role == "audit" and row.tool_calls]
    attempts = [entry[0]["attempt"] for entry in envelopes if entry[0]["_kind"] == "planner_attempt_audit"]
    assert attempts == [attempt.to_dict() for attempt in recorder.planner_attempts]
    evidence = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(sid)) for row in _private_rows(rows)]
    prepared = [item for item in evidence if item.status == "provider_request"]
    for item, request, call in zip(prepared, completion.requests, recorder.llm_calls, strict=True):
        assert item.arguments.content is not None and item.tool_call_id == call.call_id
        body = json.loads(item.arguments.content)
        assert body["messages"] == request["messages"] and body["tools"] == request["tools"]
    stored = [entry for entry in envelopes if entry[0]["_kind"] == "audit"]
    names = {inv.tool_name for inv in recorder.invocations}
    private = [item for item in evidence if item.tool_name in names and item.status in {"success", "arg_error"}]
    received = []
    for index, (entry, item, inv) in enumerate(zip(stored, private, recorder.invocations, strict=True)):
        public, companion = entry
        projected = StoredToolInvocation.from_envelope(public)
        assert (projected.tool_call_id, projected.tool_name, projected.status) == (inv.tool_call_id, inv.tool_name, inv.status)
        assert (projected.strict_sent, projected.wire_conformant, projected.cache_hit) == (
            inv.strict_sent,
            inv.wire_conformant,
            inv.cache_hit,
        )
        assert (item.tool_call_id, item.status) == (inv.tool_call_id, inv.status.value)
        assert (item.arguments.content, item.arguments.retained_sha256) == (inv.arguments_canonical, inv.arguments_hash)
        assert (item.result.content, item.result.retained_sha256) == (inv.result_canonical, inv.result_hash)
        visible = VisibleToolEvent.from_envelope(companion)
        assert visible.tool_call_id == inv.tool_call_id and visible.tool_name == inv.tool_name
        payload = json.loads(visible.payload_json)
        assert payload["effective_arguments"] == inv.arguments_canonical
        assert _shown(payload["selected_result"]) == _feedback(completion.requests[lead + index + 1]["messages"], inv.tool_call_id)[0].text
        received.append(payload["received_arguments"])
    return received


def _shown(selected: str) -> str:
    """The record keeps the tools that a hint requires. The model receives the sentence alone."""
    result = json.loads(selected)
    if "post_call_hints" not in result:
        return selected
    return json.dumps({**result, "post_call_hints": [hint["text"] for hint in result["post_call_hints"]]}, ensure_ascii=False)


class _Counting(_ScriptedCompletion):
    """Reads what the session store holds whenever the planner sends a request, the saved draft among it."""

    def __init__(self, sessions: SessionServiceImpl, session_id: str, data_dir: Path, *responses: Any) -> None:
        super().__init__(*responses)
        self._sessions = sessions
        self._session_id = UUID(session_id)
        self._data_dir = data_dir
        self.holdings: list[Holdings] = []
        self.drafts: list[CompositionState] = []

    async def count(self) -> None:
        with self._sessions._engine.connect() as connection:
            self.holdings.append(held(connection, self._data_dir))
        self.drafts.append(await stored_draft(self._sessions, self._session_id))

    async def __call__(self, **kwargs: Any) -> Any:
        await self.count()
        return await super().__call__(**kwargs)


class _Obedient(_Counting):
    """Answers the refusal of its first call with the call that the refusal asks for."""

    def __init__(self, sent: Any, lead: int, sessions: SessionServiceImpl, session_id: str, data_dir: Path, *responses: Any) -> None:
        super().__init__(sessions, session_id, data_dir, *responses)
        self._sent = sent
        self._lead = lead

    async def __call__(self, **kwargs: Any) -> Any:
        scripted = await super().__call__(**kwargs)
        if len(self.requests) != self._lead + 2:
            return scripted
        told = instructed_arguments(json.loads(_feedback(kwargs["messages"], "call_0")[0].text), self._sent)
        assert told is not None, "the refusal does not say which call to make"
        return _response_with_call_id("call_1", _GRAMMAR, told)


async def _execute(snapshot: RegistrarSnapshot, tmp_path: Path, ref: ObservationRef, surface: SurfaceKey) -> PlannerExecution:
    dialect = surface.member.dialect
    assert dialect is not None
    strict = dialect is _STRICT
    name, case = ref.tool.value, ref.case_id
    inputs = _inputs(name, case, strict)
    senior = surface.carrier is Carrier.SENIOR_HATCH
    lead = _UNUSABLE_REPLIES if senior else 0
    replies = (
        *(_response_with_call_id(f"lead_{i}", name, []) for i in range(lead)),
        *(_response_with_call_id(f"call_{i}", name, arguments) for i, arguments in enumerate(inputs)),
        _text_response("I cannot propose a change."),
    )
    advisor = {
        "escape_hatch_model": "openrouter/advisor-under-test",
        "escape_hatch_provider": "openrouter",
        "escape_hatch_tool_contract_dialect": dialect,
    }
    recorder = audit.BufferingRecorder()
    frame = case == "array"
    outcomes: list[ToolResult | ToolArgumentError] = []
    admissions: dict[int, str] = {}
    admit = ToolArgumentBinding.admit
    execute = planner.execute_discovery_tool_with_context
    decode = planner.decode_wire_arguments
    initial = planner.PlannerDiscoveryPolicy.initial
    refusal = ToolOffer.refusal
    offers: list[ToolOffer] = []

    def observe_admit(self: ToolArgumentBinding, tool_name: str, *args: Any, **kwargs: Any) -> BoundToolCall:
        bound = admit(self, tool_name, *args, **kwargs)
        assert tool_name == name and bound.arguments is not None and len(outcomes) not in admissions
        admissions[len(outcomes)] = bound.arguments.model_dump_json(exclude_unset=True)
        return bound

    def observe_decode(*args: Any, **kwargs: Any) -> Any:
        try:
            return decode(*args, **kwargs)
        except ToolArgumentError as error:
            outcomes.append(error)
            raise

    def observe_dispatch(*args: Any, **kwargs: Any) -> ToolResult:
        try:
            result = execute(*args, **kwargs)
        except ToolArgumentError as error:
            outcomes.append(error)
            raise
        outcomes.append(result)
        return result

    def observe_refusal(offer: ToolOffer) -> ToolArgumentError:
        error = refusal(offer)
        offers.append(offer)
        outcomes.append(error)
        return error

    def narrowed(**kwargs: Any) -> planner.PlannerDiscoveryPolicy:
        policy = initial(**kwargs)
        assert name in policy.discovery_tool_names
        return replace(policy, discovery_tool_names=tuple(tool for tool in policy.discovery_tool_names if tool != name))

    engine, origin = await _session_context(content="Explain the expression syntax.")
    sessions = build_test_sessions_service(engine=engine, data_dir=tmp_path)
    counting = (sessions, origin.session_id, tmp_path)
    completion = _Obedient(inputs[0], lead, *counting, *replies) if case == "root-repair" else _Counting(*counting, *replies)
    try:
        with fenced_operation_context(engine, origin.session_id) as context:
            state = await fill(sessions, engine, UUID(origin.session_id), tmp_path, context, draft_of(case, ref.variant_id))
            custody = replace(
                _custody(tmp_path),
                session_engine=engine,
                session_operation_context=context,
                session_operation_authority=sessions.session_operation_authority,
            )
            with pytest.MonkeyPatch.context() as patch:
                ticks = count(0, 1_000_000)
                patch.setattr(audit, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 1, 1, tzinfo=UTC).astimezone(tz)))
                patch.setattr(audit, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks)))
                patch.setattr(ToolArgumentBinding, "admit", observe_admit)
                patch.setattr(planner, "execute_discovery_tool_with_context", observe_dispatch)
                patch.setattr(planner, "decode_wire_arguments", observe_decode)
                patch.setattr(ToolOffer, "refusal", observe_refusal)
                if case == "omitted":
                    patch.setattr(planner.PlannerDiscoveryPolicy, "initial", narrowed)
                if case == "repeat":
                    patch.setattr(planner_authoring_aids, "_EXPRESSION_GRAMMAR_MAX_CANONICAL_BYTES", 2048)
                    # An earlier run in this process may have kept the text that fits the usual limit.
                    patch.setattr(planner_authoring_aids, "_AIDS_MEMO", {})
                with pytest.raises(planner.PipelinePlannerError) as terminal:
                    await _plan(
                        tmp_path=tmp_path,
                        tool_context=_trained_context(),
                        completion=completion,
                        recorder=recorder,
                        intent=origin.content,
                        current_state=state,
                        originating_message=origin,
                        custody_config=custody,
                        information_aware=True,
                        budget=_budget(max_total_provider_calls=len(replies)),
                        model_overrides={
                            "tool_contract_dialect": dialect,
                            "model_identifier": _PLANNER_MODEL,
                            **(advisor if senior else {}),
                        },
                    )
            ended = ComposerPlannerCode.MALFORMED_RESPONSE if frame and senior else ComposerPlannerCode.DECLINED
            assert terminal.value.planner_code is ended
            await completion.count()
            received = await _reload(sessions, UUID(origin.session_id), context, recorder, completion, lead)
    finally:
        engine.dispose()

    palette = snapshot.planner_strict if strict else snapshot.planner_none
    if case == "omitted":
        palette = tuple(tool for tool in palette if tool != name)
    assert (name in palette) is (case not in {"omitted", "excluded"})
    # A refusal comes from the offer of the request that carried the call.
    assert len(offers) == (1 if case in {"omitted", "excluded"} else 0)
    for offer in offers:
        assert offer.names == tuple(tool["function"]["name"] for tool in completion.requests[lead]["tools"]) and not offer.admits(name)
    requests, attempts, holdings = completion.requests[lead:], recorder.planner_attempts[lead:], completion.holdings[lead:]
    drafts = completion.drafts[lead:]
    assert drafts[0] == state
    assert len(requests) == len(attempts) == (1 if frame and senior else len(inputs) + 1)
    assert len(outcomes) == (0 if frame else len(inputs))
    assert {request["model"] for request in requests} == {advisor["escape_hatch_model"] if senior else _PLANNER_MODEL}
    for request in requests:
        assert _provider_names(request["tools"], dialect) == palette
    aid = json.loads(requests[0]["messages"][1]["content"])["authoring_aids"]["expression_grammar"]
    manifest = json.loads(requests[0]["messages"][2]["content"])["information_manifest"]
    if case == "repeat":
        assert "grammar" not in aid and aid["grammar_omitted"]["sha256"] == sha256(get_expression_grammar().encode()).hexdigest()
        assert "expression_grammar" not in manifest["supplied"] and "expression.grammar" in manifest["discoverable_classes"]
    else:
        assert aid["grammar"] == get_expression_grammar() and manifest["supplied"]["expression_grammar"] == "authoring_aids"
    if frame:
        assert not recorder.invocations and not received and not admissions
        notice = None
        if not senior:
            first, second = (request["messages"] for request in requests)
            # The refused reply leaves no trace in the conversation. The next request only adds the notice.
            assert second[:-1] == first
            notice = second[-1]
        read = PlannerFrame(drafts[0], drafts[1], json.dumps(inputs[0]), notice, holdings[0], holdings[1])
        return PlannerExecution(ref, surface, attempts, (read,))
    steps = []
    for i, (actual, inv, raw) in enumerate(zip(outcomes, recorder.invocations, received, strict=True)):
        check_invocation(inv, admissions.get(i))
        blocks = _feedback(requests[i + 1]["messages"], inv.tool_call_id)
        wire = WireObservation(blocks, inv.strict_sent, inv.wire_conformant, None, 1)
        steps.append(PlannerStep(drafts[i], drafts[i + 1], actual, admissions.get(i), raw, inv, wire, holdings[i], holdings[i + 1]))
    return PlannerExecution(ref, surface, attempts, tuple(steps))


async def run_planner_case(snapshot: RegistrarSnapshot, tmp_path: Path, tool: ToolId, case_id: str) -> tuple[PlannerExecution, ...]:
    runs = []
    offered = [
        row
        for row in eligibility_for(snapshot, tool.value).rows
        if row.surface.member.path is EntryPath.PLANNER and row.capability is SurfaceCapability.OFFERED
    ]
    for row in sorted(offered, key=lambda row: row.surface.carrier is Carrier.SENIOR_HATCH):
        assert (row.reach is Reach.EXCLUDED) is (case_id == "excluded")
        surface = replace(row.surface, offer_profile=OfferProfile.NARROWED) if case_id == "omitted" else row.surface
        assert surface.member.dialect is not None
        strict = surface.member.dialect is _STRICT
        if (case_id in ("unmarked", "text-marker", "marked-extra") and not strict) or (case_id == "true-marker" and strict):
            continue
        stage = "senior" if surface.carrier is Carrier.SENIOR_HATCH else "planner"
        ref = ObservationRef(tool, case_id, f"{stage}.{surface.member.dialect.value}")
        runs.append(await _execute(snapshot, tmp_path, ref, surface))
    return tuple(runs)


def assert_planner_meaning(run: PlannerExecution) -> None:
    case = run.ref.case_id
    strict = run.surface.member.dialect is _STRICT
    senior = run.surface.carrier is Carrier.SENIOR_HATCH
    discoveries = run.attempts
    if not (case == "array" and senior):
        *discoveries, terminal = run.attempts
        assert terminal.outcome is ComposerPlannerAttemptOutcome.DECLINED
    if case == "array":
        (frame,), (attempt,) = run.steps, discoveries
        assert type(frame) is PlannerFrame and frame.received == "[]"
        assert frame.notice == (None if senior else {"role": "user", "content": _MALFORMED_NOTICE})
        assert attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
        assert attempt.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
        assert not attempt.selected_tools and _information(attempt) == ((), ())
        return
    if case in {"omitted", "excluded"}:
        # The request did not offer the tool: the call is refused undecoded and planning goes on.
        (step,), (attempt,) = run.steps, discoveries
        assert type(step) is PlannerStep
        inv = step.invocation
        name = run.ref.tool.value
        (raw,) = _inputs(name, case, strict)
        assert inv.tool_name == name and inv.tool_call_id == "call_0" and inv.cache_hit is False
        assert step.received == json.dumps(raw) and step.admitted is None and type(step.actual) is ToolArgumentError
        assert step.wire.strict_stamp is None and step.wire.wire_conformant is None
        assert inv.status is ComposerToolStatus.ARG_ERROR and inv.version_after is None
        assert inv.error_category is step.actual.category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
        assert step.actual.code == "tool_not_offered"
        assert json.loads(inv.arguments_canonical) == {"_redaction_status": "tool_not_offered"}
        (block,) = step.wire.blocks
        assert block.role == "tool" and block.call_id == inv.tool_call_id
        payload = json.loads(block.text)
        assert inv.result_canonical == canonical_json(payload)
        assert set(payload) == {"success", "error_code", "error", "repair_instruction"}
        assert (payload["success"], payload["error_code"]) == (False, "tool_not_offered")
        assert payload["error"] == _NOT_OFFERED
        assert name not in block.text and "emit_pipeline_proposal" in payload["repair_instruction"]
        assert attempt.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
        assert attempt.selected_tools == ((name,) if case == "omitted" else ("undeclared_tool",))
        assert not attempt.to_dict()["new_information"]
        return
    inputs = _inputs(_GRAMMAR, case, strict)
    for index, (step, attempt, raw) in enumerate(zip(run.steps, discoveries, inputs, strict=True)):
        assert type(step) is PlannerStep
        inv = step.invocation
        assert inv.tool_name == _GRAMMAR and inv.tool_call_id == f"call_{index}" and inv.cache_hit is False
        assert inv.version_before == step.before.version
        if case == "text-marker":
            assert json.loads(step.received) == {"_elspeth_no_arguments": "<text filtered: unsupported at an undeclared place>"}
        else:
            assert step.received == json.dumps(raw)
        refused = index == 0 and case in {"extra", "root-repair", *_MARKERS}
        assert step.wire.strict_stamp is (True if strict else None)
        assert step.wire.wire_conformant is (not refused)
        assert attempt.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
        assert attempt.selected_tools == (_GRAMMAR,)
        assert attempt.to_dict()["requested_information"] == ([] if refused and strict else ["expression.grammar"])
        assert attempt.to_dict()["new_information"] == (["expression.grammar"] if case == "repeat" and index == 0 else [])
        first, *notices = step.wire.blocks
        assert first.role == "tool" and first.call_id == inv.tool_call_id
        payload = json.loads(first.text)
        assert inv.result_canonical is not None
        if refused:
            assert not notices and step.admitted is None and type(step.actual) is ToolArgumentError
            assert inv.status is ComposerToolStatus.ARG_ERROR and inv.version_after is None and payload["success"] is False
            category = ToolArgumentErrorCategory.WIRE_ENVELOPE if strict else ToolArgumentErrorCategory.SCHEMA_SHAPE
            assert inv.error_category is step.actual.category is category
            if strict:
                expected = {"success": False, "error_code": "invalid_wire_envelope", "error": _instruction(_GRAMMAR, True)}
                assert json.loads(inv.arguments_canonical) == {"_invalid_wire_arguments": True, "field_count": len(raw)}
            else:
                expected = {
                    "success": False,
                    "error_code": "schema_validation",
                    "error": "Tool 'get_expression_grammar' arguments do not match the declared schema.",
                    "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
                    "repair_instruction": _instruction(_GRAMMAR, False),
                }
                assert json.loads(inv.arguments_canonical) == raw
            assert step.actual.code == expected["error_code"]
            assert inv.result_canonical == canonical_json(expected)
            assert first.text == json.dumps(expected)
            continue
        assert type(step.actual) is ToolResult and step.actual.success and step.actual.updated_state == step.before
        assert inv.status is ComposerToolStatus.SUCCESS and inv.version_after == step.before.version
        assert inv.arguments_canonical == step.admitted == "{}"
        recorded = json.loads(inv.result_canonical)
        assert payload == recorded and payload["success"] is True
        assert type(payload["version"]) is int and type(recorded["version"]) is int
        assert payload["version"] == step.actual.updated_state.version
        assert payload["data"] == deep_thaw(step.actual.data) == {"grammar": get_expression_grammar()}
        assert [(block.role, block.text) for block in notices] == [("user", _CLOSED)]
