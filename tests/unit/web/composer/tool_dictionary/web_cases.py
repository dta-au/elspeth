"""Observe real Web compose calls, with only the provider and advisor scripted."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count, pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from elspeth.contracts.composer_audit import (
    ComposerToolInvocation,
    ComposerToolStatus,
    SchemaViolation,
    SchemaViolationCode,
    ToolArgumentErrorCategory,
)
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttempt
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.web.composer import audit, tool_batch
from elspeth.web.composer._compose_loop_carriers import _DispatchOutcome
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.interpretation_state import with_prompt_shield_reviews
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.session_fences import acquire_compose_context, seed_session_operation_fence
from tests.unit.web.composer._helpers import (
    _clean_advisor_checkpoint,
    _make_llm_response,
    _mock_catalog,
    _persisted_tool_responses,
)
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_compose_loop_persistence import _patch_auto_commit_preferences, _tool_batch_response
from tests.unit.web.composer.test_compose_loop_wire_decode import _persisted_assistant_entries, _settings_for
from tests.unit.web.composer.test_private_evidence_persistence import _private_rows
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS as _INPUTS
from tests.unit.web.composer.tool_dictionary.case_groups import VARIANTS
from tests.unit.web.composer.tool_dictionary.drafts import draft_of
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, REFUSALS, UNCONFORMING
from tests.unit.web.composer.tool_dictionary.observations import (
    EvidenceObservation,
    FrameBoundary,
    Missing,
    Receipt,
    RefusedFrameObservation,
    ResourceObservation,
    StepObservation,
    VariantObservation,
    WireBlock,
    WireObservation,
    capture_step,
    check_invocation,
    made,
)
from tests.unit.web.composer.tool_dictionary.session_store import (
    SAVED_DRAFT,
    Holdings,
    counted,
    fill,
    held,
    record_retired_approvals,
    stored_draft,
)
from tests.unit.web.composer.tool_dictionary.surfaces import (
    Carrier,
    Lifecycle,
    ObservationRef,
    Reach,
    RegistrarSnapshot,
    SurfaceCapability,
    SurfaceKey,
    ToolId,
    eligibility_for,
    executable_surfaces,
)
from tests.unit.web.conftest import _make_session

_STRICT = ToolContractDialect.OPENAI_STRICT
_REPAIR = {
    "set_metadata": "rename",
    "inspect_prompt_targets": "multipart",
    "get_expression_grammar": "read",
}


_EDITS = {**EDITS, **UNCONFORMING}
_READS = ("read", "repeat", "explicit")
_REFUSED = ("extra", "array", "unmarked", "false-marker", "true-marker", "text-marker", "marked-extra")
_MARKERS: dict[str, dict[str, object]] = {
    "unmarked": {},
    "false-marker": {"_elspeth_no_arguments": False},
    # Right on the strict wire. The plain wire has no marker, so that it is one more argument there.
    "true-marker": {"_elspeth_no_arguments": True},
    "text-marker": {"_elspeth_no_arguments": "yes"},
    "marked-extra": {"_elspeth_no_arguments": True, "extra": True},
}
_FILTERED_NUMBER = "<number filtered: unsupported at an undeclared place>"
_FILTERED_TEXT = "<text filtered: unsupported at an undeclared place>"


def _recorded_arguments(sent: Any) -> Any:
    """What the record holds of a call: a free value without a declared place is filtered, all else stays."""
    recorded = deepcopy(sent)
    if type(recorded) is not dict:
        return recorded
    if type(recorded.get("_elspeth_no_arguments")) is str:
        recorded["_elspeth_no_arguments"] = _FILTERED_TEXT
    patch = recorded.get("patch")
    if type(patch) is str:
        recorded["patch"] = _FILTERED_TEXT
    elif type(patch) is dict:
        for field in ("name", "description"):
            if type(patch.get(field)) is int:
                patch[field] = _FILTERED_NUMBER
        if "title" in patch:
            patch["title"] = _FILTERED_TEXT
    return recorded


def _recorded_messages(sent: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages of one request as its record holds them. Only the filtered arguments differ."""
    messages = deepcopy(sent)
    for message in messages:
        for call in message.get("tool_calls") or ():
            arguments = json.loads(call["function"]["arguments"])
            recorded = _recorded_arguments(arguments)
            if recorded != arguments:
                call["function"]["arguments"] = canonical_json(recorded)
    return messages


def _refused(name: str, case: str) -> bool:
    return case in REFUSALS if name == "set_metadata" else case in _REFUSED


def _sequence(name: str, case: str) -> tuple[str, ...]:
    """The calls that the scripted provider makes in turn."""
    if case == "root-repair":
        return "extra", _REPAIR[name]
    return ("repeat", "repeat") if case == "repeat" else (case,)


def _instruction(name: str, strict: bool) -> str:
    assert name == "get_expression_grammar"
    if strict:
        return "Tool 'get_expression_grammar' takes no semantic arguments. Call it with {\"_elspeth_no_arguments\": true} exactly."
    return "This tool takes no arguments. Call it with {}."


def _refusal(name: str, case: str, strict: bool) -> dict[str, object]:
    if case == "array":
        return {
            "success": False,
            "error_code": "wire_not_object",
            "error": f"Tool '{name}' arguments must be a JSON object, got list.",
        }
    if name == "set_metadata":
        return REFUSALS[case].body()
    if strict and name == "get_expression_grammar":
        return {"success": False, "error_code": "invalid_wire_envelope", "error": _instruction(name, strict)}
    body: dict[str, object] = {
        "success": False,
        "error_code": "schema_validation",
        "error": f"Tool '{name}' arguments do not match the declared schema.",
        "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
    }
    if name != "inspect_prompt_targets":
        body["repair_instruction"] = _instruction(name, strict)
    return body


def _observe_schema_rejection(patch: pytest.MonkeyPatch, outcomes: list[ToolResult | ToolArgumentError | RefusedFrameObservation]) -> None:
    validate = tool_batch.require_schema_valid_arguments

    def observe_schema(tool_name: str, arguments: object) -> None:
        try:
            validate(tool_name, arguments)
        except ToolArgumentError as error:
            outcomes.append(error)
            raise

    patch.setattr(tool_batch, "require_schema_valid_arguments", observe_schema)


def _arguments(name: str, case: str, strict: bool) -> Any:
    if case in _MARKERS:
        assert name == "get_expression_grammar" and (strict or case in ("false-marker", "true-marker"))
        return _MARKERS[case]
    arguments = json.loads(_INPUTS[name, case])
    if (
        strict
        and name == "set_metadata"
        and case not in ("array", *UNCONFORMING)
        and "patch" in arguments
        and type(arguments["patch"]) is dict
    ):
        # The strict wire names every field. Null stands for a field that the call leaves alone.
        arguments["patch"] = {"name": None, "description": None, **arguments["patch"]}
    if strict and name == "get_expression_grammar" and case in _READS:
        return {"_elspeth_no_arguments": True}
    return arguments


def _feedback(messages: list[dict[str, Any]], call_id: str) -> tuple[WireBlock, ...]:
    (start,) = [i for i, message in enumerate(messages) if message["role"] == "tool" and message["tool_call_id"] == call_id]
    return tuple(WireBlock(m["role"], m.get("tool_call_id"), m["content"]) for m in messages[start:])


@dataclass(frozen=True, slots=True)
class WebStep:
    before: CompositionState
    after: CompositionState
    actual: ToolResult | ToolArgumentError | RefusedFrameObservation
    admitted: str | None
    invocation: ComposerToolInvocation
    stored: ComposerDiagnosticEvidence
    wire: WireObservation
    resources: ResourceObservation

    def check_reload(self) -> None:
        inv = self.invocation
        stored = self.stored
        authoring = inv.private_authoring
        assert authoring is not None
        assert stored.tool_name == inv.tool_name and stored.tool_call_id == inv.tool_call_id
        assert stored.status == inv.status.value
        assert authoring.raw_arguments is not None and authoring.arguments_canonical is not None
        private = json.loads(authoring.arguments_canonical)
        recorded = _recorded_arguments(private)
        assert stored.result.disposition == "retained"
        assert stored.arguments.disposition == ("retained" if recorded == private else "filtered")
        sent = json.loads(authoring.raw_arguments)
        if recorded != private or (type(sent) is dict and sent != private):
            # Null for a field left alone and the no-argument marker are decoded before P4 compares
            # wire to semantic bytes. A value without a declared place is found before that
            # comparison. Either way the raw wire text is omitted.
            reason = "unsupported" if recorded != private else "semantic_mismatch"
            assert (stored.wire_arguments.disposition, stored.wire_arguments.reasons) == ("unavailable", (reason,))
            assert stored.wire_arguments.content is None
        else:
            assert (stored.wire_arguments.disposition, stored.wire_arguments.reasons) == ("retained", ())
            assert stored.wire_arguments.content == authoring.raw_arguments
        assert stored.arguments.content == (authoring.arguments_canonical if recorded == private else canonical_json(recorded))
        if inv.error_category is ToolArgumentErrorCategory.WIRE_ENVELOPE:
            # The strict marker rejection retains raw authoring privately and audits a sentinel.
            assert json.loads(inv.arguments_canonical) == {
                "_redaction_status": "invalid_tool_arguments",
                "error_class": "ToolArgumentError",
            }
        elif inv.error_category is ToolArgumentErrorCategory.WIRE_NOT_OBJECT:
            # The record of a call always holds an object. The private copy keeps what was sent.
            assert json.loads(inv.arguments_canonical) == {"_decoded_non_object": sent}
        elif recorded != private:
            # The turn keeps what was sent; the record keeps the filtered form under its own hash.
            assert inv.arguments_canonical == authoring.arguments_canonical
            assert stored.arguments.retained_sha256 == stable_hash(recorded) != inv.arguments_hash
        else:
            assert (stored.arguments.content, stored.arguments.retained_sha256) == (inv.arguments_canonical, inv.arguments_hash)
        assert (stored.result.content, stored.result.retained_sha256) == (inv.result_canonical, inv.result_hash)
        assert self.wire.strict_stamp is inv.strict_sent and self.wire.wire_conformant is inv.wire_conformant

    def observation(self) -> StepObservation:
        self.check_reload()
        inv = self.invocation
        assert inv.result_canonical is not None and inv.result_hash is not None
        assert inv.private_authoring is not None and inv.private_authoring.raw_arguments is not None
        arguments = json.loads(self.admitted) if self.admitted is not None else {}
        return capture_step(
            call_id=inv.tool_call_id,
            actual=self.actual,
            before=self.before,
            after=self.after,
            received_arguments_json=inv.private_authoring.raw_arguments,
            admitted_arguments_json=self.admitted,
            meaningful_fields=tuple(arguments["patch"] if "patch" in arguments else arguments),
            wire=self.wire,
            resources=self.resources,
            evidence=EvidenceObservation(
                Receipt(inv.arguments_canonical, inv.arguments_hash, inv),
                Receipt(inv.result_canonical, inv.result_hash, inv),
            ),
        )


@dataclass(frozen=True, slots=True)
class WebExecution:
    ref: ObservationRef
    surface: SurfaceKey
    steps: tuple[WebStep, ...]

    def observation(self) -> VariantObservation:
        return VariantObservation(self.ref, self.surface, tuple(step.observation() for step in self.steps))


async def _execute(ref: ObservationRef, surface: SurfaceKey, data_dir: Path) -> WebExecution:
    """Make the calls of one case in one turn. A staging surface is a session whose user approves each change."""
    name = ref.tool.value
    dialect = surface.member.dialect
    assert dialect is not None
    strict = dialect is _STRICT
    cases = _sequence(name, ref.case_id)
    session_id = UUID(int=1, version=4)
    sid = str(session_id)
    settings = _settings_for(dialect).model_copy(update={"data_dir": data_dir})
    sessions = build_test_sessions_service(data_dir=settings.data_dir)
    with sessions._engine.begin() as connection:
        _make_session(connection, session_id=sid, user_id="test-user")
        grant_test_pipeline_user(connection, identity_id="test-user")
        seed_session_operation_fence(connection, sid, owner_instance_id=sessions.session_operation_owner_instance_id)
    retired = record_retired_approvals(sessions)
    composer = ComposerServiceImpl.for_trained_operator(catalog=_mock_catalog(), settings=settings, sessions_service=sessions)
    assert composer._planner_dialect is dialect
    requests: list[dict[str, Any]] = []
    batches: list[tuple[CompositionState, _DispatchOutcome]] = []
    outcomes: list[ToolResult | ToolArgumentError | RefusedFrameObservation] = []
    admissions: dict[int, str] = {}
    ids = tuple(f"call_{index}" for index in range(len(cases)))
    holdings: list[Holdings] = []
    drafts: list[CompositionState] = []

    async def completion(**kwargs: Any) -> Any:
        index = len(requests)
        requests.append(deepcopy({"messages": kwargs["messages"], "tools": kwargs["tools"]}))
        with sessions._engine.connect() as connection:
            holdings.append(held(connection, data_dir))
        drafts.append(await stored_draft(sessions, session_id))
        if index >= len(cases):
            assert index <= len(cases) + 2, kwargs["messages"][-1]
            return _make_llm_response(content="Done.")
        arguments = _arguments(name, cases[index], strict)
        if index and _refused(name, cases[index - 1]):
            feedback = json.loads(_feedback(kwargs["messages"], ids[index - 1])[0].text)
            told = instructed_arguments(feedback, _arguments(name, cases[index - 1], strict))
            # The repaired call is the one that the refusal asks for. Only a refusal that names no call leaves it to the case.
            arguments = arguments if told is None else told
        reply = _tool_batch_response((ids[index], name, {}))
        reply.choices[0].message.tool_calls[0].function.arguments = json.dumps(arguments)
        return reply

    batch = tool_batch.run_tool_batch
    admit = ToolArgumentBinding.admit
    execute = tool_batch.execute_tool
    decode = tool_batch.decode_wire_arguments

    async def observe_batch(*, acc: tool_batch.BatchAccumulator, **kwargs: Any) -> tuple[_DispatchOutcome, int]:
        initial = acc.state
        dispatch, used = await batch(acc=acc, **kwargs)
        batches.append((initial, dispatch))
        if len(outcomes) < len(batches):
            # No executor ran: the call was answered from the cache, or its arguments were not an object.
            (answered,) = dispatch.tool_outcomes
            (record,) = dispatch.private_invocations
            if type(answered.response) is ToolResult:
                assert record.cache_hit is True
                outcomes.append(answered.response)
            else:
                assert record.error_category is ToolArgumentErrorCategory.WIRE_NOT_OBJECT and record.result_canonical is not None
                outcomes.append(RefusedFrameObservation(FrameBoundary.WEB_REPLY, record.error_category.value, record.result_canonical))
        return dispatch, used

    def observe_admit(self: ToolArgumentBinding, tool_name: str, *args: Any, **kwargs: Any) -> BoundToolCall:
        bound = admit(self, tool_name, *args, **kwargs)
        assert tool_name == name and bound.arguments is not None
        assert len(outcomes) not in admissions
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
            actual = execute(*args, **kwargs)
        except ToolArgumentError as error:
            outcomes.append(error)
            raise
        outcomes.append(actual)
        return actual

    with pytest.MonkeyPatch.context() as patch, made(ComposerPlannerAttempt) as attempts:
        # Deterministic clock inputs only for the invocation recorder, leaving leases on real time.
        ticks = count(0, 1_000_000)
        patch.setattr(audit, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 1, 1, tzinfo=UTC).astimezone(tz)))
        patch.setattr(audit, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks)))
        if surface.lifecycle is not Lifecycle.STAGE:
            _patch_auto_commit_preferences(patch, sessions)
        patch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
        patch.setattr("litellm.acompletion", completion)
        patch.setattr(tool_batch, "run_tool_batch", observe_batch)
        patch.setattr(ToolArgumentBinding, "admit", observe_admit)
        patch.setattr(tool_batch, "execute_tool", observe_dispatch)
        _observe_schema_rejection(patch, outcomes)
        patch.setattr(tool_batch, "decode_wire_arguments", observe_decode)
        async with acquire_compose_context(sessions, session_id) as context:
            draft = draft_of(ref.case_id, ref.variant_id)
            if name == "set_metadata":
                draft = with_prompt_shield_reviews(draft, composer._policy_context.build("test-user")[0])
            before = await fill(sessions, sessions._engine, session_id, data_dir, context, draft)
            if surface.lifecycle is Lifecycle.STAGE:
                changed = await sessions.update_composer_preferences(
                    session_id, trust_mode="explicit_approve", density_default="high", actor="test-user"
                )
                assert changed.current.trust_mode == "explicit_approve"
            message = await sessions.add_message(
                session_id, "user", "Edit this draft.", writer_principal="route_user_message", session_operation_context=context
            )
            result = await composer.compose(
                message.content,
                [],
                before,
                session_id=sid,
                current_state_id=str(SAVED_DRAFT),
                user_message_id=str(message.id),
                session_operation_context=context,
            )

    # An open review makes the product ask once more before the turn ends. That is after the last recorded call.
    assert len(requests) > len(ids) and not attempts
    # Only the first new version of a complete draft finds a request for approval that is still open.
    edited = any(one.version != other.version for one, other in pairwise(drafts))
    assert len(retired) == (1 if edited and before.outputs else 0)
    assert len(outcomes) == len(batches) == len(ids)
    assert batches[0][0] == before and batches[-1][1].state == result.state
    # The turn works on a copy of the draft. The store has the same one before and after each call.
    assert drafts[: len(ids) + 1] == [batches[0][0], *(dispatch.state for _, dispatch in batches)]
    rows = await sessions.get_messages(session_id, limit=None)
    evidence = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=sid) for row in _private_rows(rows)]
    stored = [item for item in evidence if item.status != "provider_request"]
    checkpoints = [item for item in evidence if item.status == "provider_request"]
    for checkpoint, request in zip(checkpoints, requests, strict=True):
        assert checkpoint.arguments.content is not None
        prepared = json.loads(checkpoint.arguments.content)
        assert prepared["capture_boundary"] == "prepared_litellm_messages_and_tools"
        assert prepared["messages"] == _recorded_messages(request["messages"]) and prepared["tools"] == request["tools"]
    entries = _persisted_assistant_entries(composer, sid)
    responses = _persisted_tool_responses(composer, sid)
    assert tuple(entries) == tuple(item.tool_call_id for item in stored) == tuple(row["tool_call_id"] for row in responses) == ids
    steps = []
    for index, call_id in enumerate(ids):
        initial, dispatch = batches[index]
        (invocation,) = dispatch.private_invocations
        check_invocation(invocation, admissions.get(index))
        (function,) = [tool["function"] for tool in requests[index]["tools"] if tool["function"]["name"] == name]
        entry = entries[call_id]
        assert entry["function"]["name"] == responses[index]["tool_name"] == name
        assert entry["strict_sent"] is function.get("strict")
        blocks = _feedback(requests[index + 1]["messages"], call_id)
        wire = WireObservation(blocks, entry["strict_sent"], entry["wire_conformant"], None, 1)
        steps.append(
            WebStep(
                initial,
                dispatch.state,
                outcomes[index],
                admissions.get(index),
                invocation,
                stored[index],
                wire,
                counted(holdings[index], holdings[index + 1], information=Missing.ABSENT, attempt=Missing.ABSENT),
            )
        )
    if name == "set_metadata" and cases[-1] in _EDITS:
        head = await sessions.get_current_state(session_id)
        assert head is not None and str(head.id) == responses[-1]["composition_state_id"]
        saved = _EDITS[cases[-1]].applied(before.metadata)
        assert head.metadata_ == {"name": saved.name, "description": saved.description}
    return WebExecution(ref, surface, tuple(steps))


async def run_web_case(snapshot: RegistrarSnapshot, tool: ToolId, case_id: str) -> tuple[WebExecution, ...]:
    """Run the case on each dialect that has it. The two forms of the arguments do not have all their faults in common."""
    name = tool.value
    variants = VARIANTS[name, case_id] if (name, case_id) in VARIANTS else ()
    if case_id == "explicit":
        surfaces = [
            row.surface
            for row in eligibility_for(snapshot, name).rows
            if row.capability is SurfaceCapability.STAGEABLE and row.reach is Reach.EXCLUDED
        ]
        assert tuple(f"staged.{surface.member.dialect}" for surface in surfaces) == variants
        found = []
        for surface, variant in zip(surfaces, variants, strict=True):
            with TemporaryDirectory(prefix="web-case-") as folder:
                found.append(await _execute(ObservationRef(tool, case_id, variant), surface, Path(folder)))
        return tuple(found)
    if name not in _REPAIR or case_id.startswith("approval-") or not any(variant.startswith("web.") for variant in variants):
        raise ValueError(f"unknown Web case: {name}/{case_id}")
    runs = []
    for surface in executable_surfaces(snapshot, name):
        if surface.carrier is Carrier.WEB_TURN and surface.lifecycle is Lifecycle.CALL:
            assert surface.member.dialect is not None
            variant = f"web.{surface.member.dialect.value}"
            if variant in variants:
                with TemporaryDirectory(prefix="web-case-") as folder:
                    runs.append(await _execute(ObservationRef(tool, case_id, variant), surface, Path(folder)))
    return tuple(runs)


def _assert_targets(state: CompositionState, data: dict[str, Any]) -> None:
    node = next(item for item in state.nodes if item.id == "code_themes")
    expected = []
    texts = [({"kind": "node_option", "option": "system_prompt"}, node.options["system_prompt"])]
    texts.extend(
        ({"kind": "prompt_part", "part_index": index}, part["text"])
        for index, part in enumerate(node.options["prompt_template_parts"])
        if part["kind"] == "text"
    )
    for address, text in texts:
        raw = text.encode("utf-8")
        expected.append(
            {
                "target": {"node_id": node.id, **address},
                "size_bytes": len(raw),
                "length_chars": len(text),
                "sha256": sha256(raw).hexdigest(),
            }
        )
    assert any(item["size_bytes"] > item["length_chars"] for item in expected)
    assert data == {"state_id": str(SAVED_DRAFT), "targets": expected}


def assert_web_meaning(run: WebExecution) -> None:
    name, case = run.ref.tool.value, run.ref.case_id
    strict = run.surface.member.dialect is _STRICT
    cases = _sequence(name, case)
    for index, (step, expected) in enumerate(zip(run.steps, cases, strict=True)):
        step.check_reload()
        inv = step.invocation
        actual = step.actual
        assert inv.tool_call_id == f"call_{index}" and inv.tool_name == name
        assert inv.version_before == step.before.version
        assert step.before == (run.steps[index - 1].after if index else run.steps[0].before)
        # The wire schema cannot say that a name is not blank. The tool's own model refuses such a name.
        conformant = expected == "blank-name" or not (_refused(name, expected) or expected in UNCONFORMING)
        assert step.wire.wire_conformant is conformant
        # Only a repeated read may come from the cache of this turn. A write is run each time.
        assert inv.cache_hit is (name != "set_metadata" and expected == "repeat" and index == 1)
        assert step.wire.strict_stamp is (True if strict else None)
        assert inv.private_authoring is not None and inv.private_authoring.raw_arguments == json.dumps(_arguments(name, expected, strict))
        assert step.stored.arguments.content is not None
        if expected == "array":
            assert json.loads(step.stored.arguments.content) == []
        else:
            semantic = _MARKERS[expected] if expected in _MARKERS else json.loads(_INPUTS[name, expected])
            assert json.loads(step.stored.arguments.content) == _recorded_arguments(semantic)
        tool = step.wire.blocks[0]
        assert tool.role == "tool" and tool.call_id == inv.tool_call_id
        payload = json.loads(tool.text)
        if expected == "array":
            assert type(actual) is RefusedFrameObservation and step.admitted is None
            assert step.after == step.before and inv.version_after is None and inv.status is ComposerToolStatus.ARG_ERROR
            assert actual.code == inv.error_category == ToolArgumentErrorCategory.WIRE_NOT_OBJECT
            assert payload == _refusal(name, expected, strict) == json.loads(actual.answer)
            continue
        if _refused(name, expected):
            assert type(actual) is ToolArgumentError and step.admitted is None
            assert step.after == step.before and inv.version_after is None
            assert inv.status is ComposerToolStatus.ARG_ERROR and inv.error_category is actual.category
            if strict and name == "get_expression_grammar":
                assert actual.category is ToolArgumentErrorCategory.WIRE_ENVELOPE
                assert actual.code == "invalid_wire_envelope"
            elif name == "set_metadata":
                refused = REFUSALS[expected]
                assert (actual.code, actual.category) == (refused.code, refused.category)
                assert actual.schema_violations == (refused.schema_violation,)
            else:
                assert actual.category is ToolArgumentErrorCategory.SCHEMA_SHAPE and actual.code == "schema_validation"
                assert actual.schema_violations == (
                    SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=name != "inspect_prompt_targets"),
                )
            assert tool.text == json.dumps(_refusal(name, expected, strict))
            assert inv.result_canonical is not None and json.loads(inv.result_canonical) == payload
            continue
        assert type(actual) is ToolResult and actual.updated_state == step.after
        assert step.admitted is not None and json.loads(step.admitted) == json.loads(_INPUTS[name, expected])
        assert inv.version_after == step.after.version
        assert type(payload["version"]) is int and payload["version"] == step.after.version
        assert payload["success"] is actual.success
        if expected == "missing":
            assert inv.status is ComposerToolStatus.FAILED and actual.success is False
            assert actual.data is None and actual.validation.errors[0].error_code == "node_not_found"
            assert step.after == step.before
            assert payload["validation"]["errors"][0]["error_code"] == "node_not_found"
            continue
        assert actual.success is True and inv.status is ComposerToolStatus.SUCCESS
        data = deep_thaw(actual.data)
        assert payload["data"] == data
        if name == "set_metadata":
            edit = _EDITS[expected]
            assert step.after == replace(step.before, version=step.before.version + 1, metadata=edit.applied(step.before.metadata))
            assert data == edit.receipt(step.before.metadata)
        else:
            assert step.after == step.before and actual.affected_nodes == ()
            if name == "inspect_prompt_targets":
                _assert_targets(step.before, data)
            else:
                assert name == "get_expression_grammar" and set(data) == {"grammar"}
                assert "row['confidence'] >= 0.85" in data["grammar"].split("Examples:")[-1].split("Forbidden:")[0]
