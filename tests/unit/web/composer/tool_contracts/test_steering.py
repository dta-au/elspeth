"""Steering contracts. Review candidate recordings under tmp_path before replacing a reference."""

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4, uuid5

import pytest
from scripts.cicd.composer_teaching import teaching_blocks
from sqlalchemy import select

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer import advisor_abandonment, turn_effects
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.tools import reports
from elspeth.web.interpretation_state import pending_execution_interpretation_sites
from elspeth.web.sessions import composer_turn, models
from elspeth.web.sessions.composer_operations import ComposerOperationAssistantWrite, ComposerOperationRunning
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.current_state import current_state_id
from elspeth.web.sessions.graph_recovery import GraphRecoveryAdmission, checkpoint_data
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.proposal_admission import staged_admission
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.composer import test_compose_loop_interpretation_review_dispatch as review
from tests.unit.web.composer import test_pipeline_planner as planner
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _empty_state
from tests.unit.web.composer.conftest import _make_settings
from tests.unit.web.composer.test_advisor_tool import _make_advisor_response
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.composer.test_compose_loop_wire_decode import _settings_for
from tests.unit.web.composer.test_planner_strict_dialect import _PLANNER_MODEL
from tests.unit.web.composer.tool_contracts import test_contracts as read
from tests.unit.web.composer.tool_contracts import test_edits as edit
from tests.unit.web.composer.tool_contracts.test_contracts import Row
from tests.unit.web.composer.tool_dictionary import blocks, snapshot
from tests.unit.web.composer.tool_dictionary import observations as obs
from tests.unit.web.composer.tool_dictionary import session_store as store
from tests.unit.web.composer.tool_dictionary import web_cases as web
from tests.unit.web.coordination import test_graph_recovery_persistence as recovery
from tests.unit.web.sessions import test_composer_proposals as proposals

REPORT = "report_composer_bug"
REVIEW = "request_interpretation_review"
HANDOFF = "handoff_to_user"
HINT = "request_advisor_hint"
REPORT_WRITES = {"blobs": 1, "stored_files": 1, "composer_tool_effect_receipts": 1}
REPORT_ARGS = {
    "summary": "Unexpected café heading",
    "expected_behavior": "An unchanged heading",
    "observed_behavior": "The heading changed",
    "related_tool": "set_metadata",
    "guidance_reference": "Metadata description",
}
SITE = {"affected_node_id": "route", "kind": "pipeline_decision", "user_term": "gate_condition_authored"}
DRAFT = "Keep every row on the main route."
QUESTION = "Inspect the orders draft and explain whether publication is available."
ACTIONS = ("park", "reset_to_turn_start", "reset_to_safe_checkpoint")
PROBLEM = {"trigger": "cannot_complete", "problem_summary": "Publication unavailable", "recent_errors": [], "attempted_actions": []}
LIMIT = {"decision": "CONTINUE_WITH_LIMITATION", "reason": "Cannot publish.", "next_action": "Inspect orders.", "question": None}
REQUIRED = {
    REPORT: {"summary", "expected_behavior", "observed_behavior"},
    REVIEW: set(SITE),
    HANDOFF: {"action", "message"},
    HINT: set(PROBLEM),
}
OPTIONAL = {REPORT: {"related_tool", "guidance_reference"}, REVIEW: {"llm_draft"}, HANDOFF: set(), HINT: {"schema_excerpt"}}
SAVES = "Saves a JSON report file in this session and returns its `blob_id`, `filename` and `status` (always `suspected_unverified`)."
PROOFS = {
    REPORT: ("check_report", "File bytes and returned identity", {SAVES}),
    REVIEW: ("check_review", "Staged and repeated call messages", {"`message` restates the outcome in prose."}),
    HANDOFF: (
        "test_handoff",
        "Saved graphs, empty start in test_empty_reset_remembers_the_open_gate_on_the_newest_draft",
        {
            "Park keeps the visible draft.",
            "reset_to_turn_start restores the starting graph or an empty draft if none was saved.",
            "Saving a new draft version closes a pending pipeline proposal without approval.",
        },
    ),
    HINT: ("offer", "Trigger enum", {"Valid triggers: `proactive_security_safety` and `proactive_red_listed_plugin`."}),
}


@pytest.fixture(scope="module")
def registry() -> Any:
    return snapshot.snapshot_live_registrars(), read.starts()["ordinary"][1]


def offer(request: Row, name: str, strict: bool) -> Row:
    (fn,) = [t["function"] for t in request["tools"] if t["function"]["name"] == name]
    assert fn["strict"] is True if strict else "strict" not in fn
    params = fn["parameters"]
    assert params["type"] == "object" and params["additionalProperties"] is False
    fields = params["properties"]
    assert fields.keys() == REQUIRED[name] | OPTIONAL[name]
    assert set(params["required"]) == (fields.keys() if strict else REQUIRED[name])
    for key, field in fields.items():
        if name != HANDOFF:
            assert field["description"]
        assert "anyOf" not in field and "oneOf" not in field
        if key in ("recent_errors", "attempted_actions"):
            assert field["type"] == "array" and field["items"]["type"] == "string"
        else:
            assert field["type"] == (["string", "null"] if strict and key in OPTIONAL[name] else "string")
    if name == HANDOFF:
        assert fields["action"]["enum"] == list(ACTIONS)
    if name == HINT:
        assert set(fields["trigger"]["enum"]) == {"cannot_complete", "proactive_security_safety", "proactive_red_listed_plugin"}
    dialect = web._STRICT if strict else ToolContractDialect.NONE
    (reference,) = [t["function"] for t in composer_loop_tool_definitions(dialect) if t["function"]["name"] == name]
    assert fn == reference
    return dict(fn)


def content(message: Row) -> str:
    value = message["content"]
    return value if isinstance(value, str) else "".join(part["text"] for part in value)


def teaching(name: str, registry: Any, request: Row) -> list[list[str]]:
    fn = offer(request, name, False)
    texts = [fn["description"], *(p["description"] for p in fn["parameters"]["properties"].values() if "description" in p)]
    for message in request["messages"]:
        if message["role"] != "system":
            continue
        for block in teaching_blocks(content(message), frozenset(registry.flat), site="system-prompt"):
            text = " ".join(block.text.split())
            adjacent = {REVIEW: ("llm_draft", "| YOU |"), HANDOFF: ("A safe reset",), HINT: ("The advisor either",), REPORT: ()}
            if (
                name in text
                or any(word in text for word in adjacent[name])
                or any(s.tool == name or (s.tool == "*" and s.surface == "envelope") for s in block.scopes)
            ):
                texts.append(text)
    sentences = dict.fromkeys(s for text in texts for s in re.split(r"(?<=\.)\s+", text) if s)
    test, evidence, checked = PROOFS[name]
    assert checked <= sentences.keys(), checked - sentences.keys()
    known = re.compile(
        r"Every tool returns one JSON object|`validation` is always present|Only a safe reset can fall back|retention of the displaced draft"
        r"|The user will see your draft|Use affected_node_id='source' for|The advisor either confirms a stop"
    )
    result = []
    for sentence in sentences:
        qualified = sentence == "For staged or computed drafts, omit `llm_draft` unless the schema requires the key, then pass `null`."
        computed = sentence == (
            "Target 'source' or 'source:<name>', set user_term='source_data_contract', and OMIT llm_draft "
            "— the server computes the demanded field set from the graph."
        )
        if name == REVIEW and (qualified or computed):
            strict = composer_loop_tool_definitions(ToolContractDialect.OPENAI_STRICT)
            fields = offer({"tools": strict}, name, True)["parameters"]["properties"]
            assert "pass null for llm_draft — the server computes" in fields["kind"]["description"]
            assert fields["llm_draft"]["description"].startswith("Pass null for llm_draft when the review site already carries")
            result.append([sentence, "teaching", "Strict null projection and test_boundary_returns_server_computed_draft"])
            continue
        conflict = name == REVIEW and "llm_draft" in sentence and re.search(r"\b(?:omit\w*|no)\b", sentence, re.I)
        label = "known" if conflict or known.search(sentence) else "recorded, not proved"
        result.append([sentence, test, evidence] if sentence in checked else [sentence, "open", label])
    return result


def record(name: str, registry: Any, request: Row, steps: list[Row], folder: Path) -> None:
    variants, shared = blocks.fold([{"steps": steps}])
    candidate = {"teaching": read.reviewed(name, teaching(name, registry, request)), "web": {"variants": variants, "blocks": shared}}
    if not (read.HERE / f"{name}.json").exists() or obs._json(edit.document(name)) != obs._json(candidate):
        path = folder / f"{name}.json"
        text = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
        path.write_text(text.replace('],["', '],\n["') + "\n")
        pytest.fail(f"Review {path}")


@pytest.fixture(autouse=True)
def report_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reports, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 1, 2, 3, 4, 5, 6, tz)))


def check_report(s: Any, before: Any, after: Any, answer: Row, message_id: str, model: str, version: str, skill: str) -> Row:
    (file_id,) = after[2].keys() - before[2].keys()
    row = after[2][file_id]
    filename = row["filename"]
    assert UUID(file_id).version == UUID(filename.removeprefix("composer-bug-report-").removesuffix(".json")).version == 4
    assert filename.startswith("composer-bug-report-") and filename.endswith(".json")
    assert (row["created_by"], row["status"], row["mime_type"]) == ("assistant", "ready", "application/json")
    assert row["created_from_message_id"] == message_id and row["session_id"] == str(s.sid)
    assert answer["data"] == {"blob_id": file_id, "filename": filename, "status": "suspected_unverified"}
    saved = Path(row["storage_path"]).read_bytes()
    assert len(saved) == row["size_bytes"] <= 16384 and sha256(saved).hexdigest() == row["content_hash"]
    assert answer["success"] is True and answer["affected_nodes"] == [] and answer["version"] == 1
    assert answer["validation"]["is_valid"] is s.draft.validate().is_valid
    assert Path(row["storage_path"]) == s.root / "blobs" / str(s.sid) / f"{file_id}_{filename}"
    assert row["creating_arguments_hash"] == stable_hash(REPORT_ARGS)
    assert (row["creating_model_identifier"], row["creating_model_version"], row["creating_provider"]) == (model, version, "test")
    assert row["creating_composer_skill_hash"] == skill
    order = ("summary", "expected_behavior", "observed_behavior", "guidance_reference", "related_tool")
    expected = {
        "report_type": "suspected_composer_bug",
        "status": "suspected_unverified",
        "reported_at": "2026-01-02T03:04:05.000006+00:00",
        "observations": {key: REPORT_ARGS[key] for key in order},
        "context": {
            "session_id": str(s.sid),
            "state_id": s.base.head,
            "state_version": s.draft.version,
            "user_message_id": message_id,
            "model": model,
            "model_version": version,
            "provider": "test",
            "skill_hash": skill,
            "tool_arguments_hash": stable_hash(REPORT_ARGS),
        },
    }
    assert saved == json.dumps(expected, ensure_ascii=False, indent=2).encode(), REPORT
    return {file_id: "<report>", filename: "<filename>"}


def check_review(s: Any, results: Row, request: Row, strict: bool, message: str) -> Row:
    assert {t["function"]["name"] for t in request["tools"]} == {HANDOFF, "restore_parked_graph"}
    offer(request, HANDOFF, strict)
    assert message.count(review._HANDOFF_SUFFIX) == 1
    prefix = "Historical tool protocol record (quoted data):\n"
    quoted = [
        json.JSONDecoder().raw_decode(part)[0] for m in request["messages"] if m["role"] == "user" for part in content(m).split(prefix)[1:]
    ]
    assert [q["tool_call_id"] for q in quoted] == ["mismatch", "submit", "repeat"]
    payloads = {q["tool_call_id"]: json.loads(q["content"]) for q in quoted}
    assert payloads == results
    events = models.interpretation_events_table
    with s.sessions._engine.connect() as c:
        event = c.execute(select(events).where(events.c.tool_call_id != "call_earlier_review")).one()
    assert event.composition_state_id == s.base.head and event.session_id == str(s.sid)
    assert event.tool_call_id == "submit" and UUID(event.id).version == 4
    assert (event.choice, event.accepted_value, event.resolved_at) == ("pending", None, None)
    assert event.interpretation_source == "user_approved" and event.llm_draft == DRAFT
    assert {field: event._mapping[field] for field in SITE} == SITE
    staged = "Interpretation review staged for user review. Waiting for user acceptance/amendment before the pipeline can finalise."
    for key, suffix, prose in (
        ("submit", "", staged),
        ("repeat", "_idempotent", "Interpretation review is already pending; reusing the existing event."),
    ):
        assert payloads[key]["data"] == {
            "_kind": "interpretation_review_pending" + suffix,
            "event_id": event.id,
            "kind": "pipeline_decision",
            "interpretation_source": "user_approved",
            "message": prose,
        }, REVIEW
        assert payloads[key]["affected_nodes"] == ["route"]
    return {event.id: "<event>"}


def check_hint(s: Any, answer: Row, end: list[Row], advisor: Row, inputs: Mapping[str, Any]) -> None:
    sent = " ".join(content(m) for m in advisor["messages"] if m["role"] == "user")
    assert "Pipeline: Orders" in sent and "Source: plugin=csv -> 'main' on_validation_failure=discard" in sent
    assert all(text in sent for text in (QUESTION, "Publication unavailable", "current deployment capabilities"))
    assert answer["status"] == "SUCCESS" and answer["abandonment_decision"] == LIMIT["decision"]
    assert answer["guidance"] == "Cannot publish.\nSupported next action: Inspect orders."
    assert (answer["prompt_tokens"], answer["completion_tokens"], answer["model"]) == (120, 45, "anthropic/claude-sonnet-4-6")
    assert answer["budget_used"] == 1 and answer["budget_remaining"] == 3 and answer["advisor_latency_ms"] >= 0
    (publication,) = end
    (decision,) = publication["historical_authoring_limitations"]
    assert {k: decision[k] for k in LIMIT} == LIMIT, HINT
    if "authoring_stop_review" in publication:
        assert publication["authoring_stop_review"]["decision"] == "CONTINUE_WITH_LIMITATION"
    capability = advisor_abandonment.deployment_capability_record(inputs["plugin_snapshot"])
    assert capability.content in sent and inputs["state"] == s.draft and inputs["request"] == QUESTION
    preimage = {
        "request_identity": inputs["request_identity"],
        "request_scope": inputs["request_scope"],
        "request": stable_hash(QUESTION),
        "graph": stable_hash(s.draft.to_dict()),
        "policy": inputs["plugin_snapshot"].snapshot_hash,
        "registration_revision": inputs["registration_revision"],
        "evidence": [
            ("current user request reference", "complete_original_user_request_section"),
            ("current draft reference", "Complete current draft is in the server-owned pipeline summary section."),
            (capability.label, capability.content),
        ],
        "visible_transcript": inputs["visible_transcript"].binding,
    }
    assert decision["binding"] == answer["review_binding"] == stable_hash(preimage)
    assert decision["reviewed_graph_hash"] == stable_hash(s.draft.to_dict())


def ledger(engine: Any, sid: UUID, expected: list[tuple[str, int, int]]) -> None:
    with engine.connect() as c:
        usage = c.execute(select(models.token_usage_ledger_table)).all()
        attempts = c.execute(select(models.quota_provider_attempts_table)).all()
    assert len(attempts) == len(usage) == len(expected)
    assert {r.entry_id for r in usage} == {a.ledger_entry_id for a in attempts}
    assert all(r.session_id == str(sid) and r.identity_id == "alice" for r in usage)
    assert sorted((r.model, r.prompt_tokens, r.completion_tokens) for r in usage) == sorted(expected)


def calls(name: str, strict: bool) -> Row:
    if name == REVIEW:
        submit = dict(SITE, llm_draft=None) if strict else SITE
        return {"mismatch": dict(SITE, llm_draft="Discard every row."), "submit": submit, "repeat": dict(SITE, llm_draft=DRAFT)}
    valid = REPORT_ARGS if name == REPORT else dict(PROBLEM, schema_excerpt=None) if strict else PROBLEM
    return {"extra": dict(valid, extra=True), "submit": valid}


def check_writes(before: Any, after: Any, expected: Row) -> None:
    assert before[0] == after[0]
    routine = {"chat_messages.added", "sessions.updated_at", "token_usage_ledger.added", "quota_provider_attempts.reserved_or_settled"}
    assert {k: v for k, v in edit.changes(before, after).items() if k not in routine} == expected
    for table in expected:
        assert before[1].contents[table] < after[1].contents[table]


operation_store = recovery.operation_store


async def setup_draft(operation_store: Any, tmp_path: Path, path: str, name: str) -> Any:
    engine, _, _, sessions, sid = operation_store
    start = edit.draft(edit.META)
    if name == REVIEW:
        gate = replace(review._gate_review_node("route", draft=DRAFT), input="rows", routes={"true": "main", "false": "discard"})
        sink = start.outputs[0]
        bound = tmp_path / "blobs" / str(sid) / f"{edit.BOUND}_orders.csv"
        options = {"schema": {"mode": "observed"}, "blob_ref": edit.BOUND, "path": str(bound), "mode": "bind_source"}
        start = replace(
            start,
            nodes=(gate,),
            sources={"source": replace(start.sources["source"], on_success="rows", options=options)},
            outputs=(replace(sink, options=dict(sink.options, path="outputs/orders.csv")),),
        )
    if path.startswith("stage"):
        await sessions.update_composer_preferences(sid, trust_mode="explicit_approve", density_default="high", actor="alice")
    async with acquire_compose_context(sessions, sid) as ctx:
        base = await sessions.save_composition_state(sid, checkpoint_data(start), provenance="session_seed", session_operation_context=ctx)
    with engine.begin() as c:
        grant_test_pipeline_user(c, identity_id="alice")
        store.add_rows(c, engine, str(sid), str(base.id), tmp_path, finished=True)
    s = SimpleNamespace(sessions=sessions, sid=sid, root=tmp_path, draft=start, base=SimpleNamespace(head=str(base.id)))
    edit.seed(s)
    saved, _, files = await edit.picture(s)
    assert saved == start
    if name == REVIEW:
        assert files[edit.BOUND]["storage_path"] == str(bound)
    return s


@pytest.mark.asyncio
@pytest.mark.parametrize("path", edit.DIRECT)
async def test_direct_report(path: str, registry: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation_store: Any) -> None:
    monkeypatch.setitem(edit.CALLS, REPORT, calls(REPORT, False))
    s = await setup_draft(operation_store, tmp_path, path, REPORT)
    out = await edit.python(s, REPORT, path, registry, monkeypatch)
    first, rejected, _, refusal = out["extra"]
    assert refusal["success"] is False and refusal["error_code"] == "schema_validation"
    check_writes(first, rejected, {})
    before, after, _, answer = out["submit"]
    (msg,) = [r for r in await s.sessions.get_messages(s.sid, limit=None) if r.role == "user"]
    assert not rejected[1].attempts
    ledger(s.sessions._engine, s.sid, [("test/direct-tool", 0, 0)])
    check_report(s, before, after, answer, str(msg.id), "test", "1", "a" * 64)
    check_writes(before, after, REPORT_WRITES)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "path"), [(n, p) for n in (REPORT, REVIEW) for p in edit.PROVIDERS] + [(HINT, "web")])
async def test_steering(name: str, path: str, registry: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation_store: Any) -> None:
    live = registry[0]
    assert name not in (*live.mcp, *live.proposal, *live.planner_none, *live.planner_strict)
    strict = path.endswith("strict")
    dialect = web._STRICT if strict else ToolContractDialect.NONE
    s = await setup_draft(operation_store, tmp_path, path, name)
    settings = _make_settings(tmp_path, composer_model=_settings_for(dialect).composer_model)
    engine = s.sessions._engine
    blobs = BlobServiceImpl(engine, s.root)
    service = ComposerServiceImpl.for_trained_operator(
        catalog=registry[1]._full, settings=settings, sessions_service=s.sessions, session_engine=engine, blob_service=blobs
    )
    sends = calls(name, strict)
    bad, *good = [(key, name, args) for key, args in sends.items()]
    requests: list[Row] = []
    pictures, end, inner = [], [], []
    done = planner._Response([planner._Choice(planner._Message("Done.", None))], planner._planner_usage())
    replies = iter([_tool_batch_response(bad), _tool_batch_response(*good), done])
    review_input = Mock(wraps=advisor_abandonment.build_abandonment_review)
    monkeypatch.setattr(turn_effects, "build_abandonment_review", review_input)

    async def reply(**kw: Any) -> Any:
        if "tools" not in kw:
            assert name == HINT and len(requests) == 2 and kw["model"] == settings.composer_advisor_model
            inner.append(kw)
            return _make_advisor_response(json.dumps(LIMIT))
        assert kw["model"] == settings.composer_model
        requests.append(kw)
        pictures.append(await edit.picture(s))
        response = next(replies)
        response.model = "test/primary-v1"
        response.usage = planner._planner_usage()
        return response

    async def checkpoint(*args: Any, **kw: Any) -> Any:
        if kw["phase"] == "end":
            end.append(json.loads(kw["publication_review"].provider_payload_json))
        return await _clean_advisor_checkpoint(*args, **kw)

    monkeypatch.setattr("litellm.acompletion", reply)
    monkeypatch.setattr(service._advisor_checkpoint, "_run_advisor_checkpoint", checkpoint)
    async with acquire_compose_context(s.sessions, s.sid) as ctx:
        msg = await s.sessions.add_message(s.sid, "user", QUESTION, writer_principal="route_user_message", session_operation_context=ctx)
        origin: Row = {"session_id": str(s.sid), "current_state_id": s.base.head, "user_id": "alice", "user_message_id": str(msg.id)}
        result = await service.compose(QUESTION, [], s.draft, session_operation_context=ctx, **origin)
        final = await edit.picture(s)
    assert (len(requests), len(inner)) == ((3, 1) if name == HINT else (3, 0))
    charges = [("test/primary-v1", 10, 5)] * 3
    ledger(engine, s.sid, charges + ([("anthropic/claude-sonnet-4-6", 120, 45)] if name == HINT else []))
    initial, refused, applied = pictures
    assert result.state == initial[0] == final[0] == s.draft
    check_writes(initial, refused, {"composition_rejection_events": 1})
    check_writes(refused, applied, {REPORT: REPORT_WRITES, REVIEW: {"interpretation_events": 1}, HINT: {}}[name])
    check_writes(applied, final, {})
    assert offer(requests[0], name, strict) == offer(requests[1], name, strict)
    if name != REVIEW:
        offer(requests[2], name, strict)
    rows = await s.sessions.get_messages(s.sid, limit=None)
    with engine.connect() as c:
        rejection = c.execute(select(models.metadata.tables["composition_rejection_events"])).one()
    assert (rejection.tool_name, rejection.tool_call_id, rejection.error_code) == (name, bad[0], "ToolArgumentError")
    entries = [item for r in rows if r.role == "assistant" and r.tool_calls for item in r.tool_calls]
    assert [(item["id"], item["strict_sent"], item["wire_conformant"]) for item in entries] == [
        (key, True if strict else None, key != "extra") for key in sends
    ]
    evidence = [
        ComposerDiagnosticEvidence.from_envelope(r.tool_calls[0], expected_session_id=str(s.sid))
        for r in rows
        if r.role == "audit" and r.tool_calls and r.tool_calls[0]["_kind"] == "composer_diagnostic_evidence"
    ]
    saved = [e for e in evidence if e.status != "provider_request"]
    assert [(e.tool_name, e.tool_call_id) for e in saved] == [(name, key) for key in sends]
    results: Row = {}
    for e in saved:
        key = e.tool_call_id
        assert e.arguments.content is not None and e.result.content is not None
        assert (e.admission is None) == (key == "extra")
        assert json.loads(e.arguments.content) == {k: v for k, v in sends[key].items() if v is not None}
        answer = results[key] = json.loads(e.result.content)
        success = key != bad[0]
        assert e.status == ("success" if success else "arg_error")
        if not success or name != REVIEW:
            wire = json.loads(web._feedback(requests[1 + int(success)]["messages"], key)[0].text)
            assert wire == {k: v for k, v in answer.items() if k not in ("budget_used", "budget_remaining")}
        if key == "mismatch":
            assert answer == {
                "success": False,
                "error_code": "semantic_rule",
                "error": f"Tool '{REVIEW}' failed: 'llm_draft' must be the exact node review requirement draft staged in "
                "options.interpretation_requirements, got pipeline_decision event draft does not match the node review "
                "requirement draft",
            }
        elif key == "extra":
            assert answer == {
                "success": False,
                "error_code": "schema_validation",
                "error": f"Tool '{name}' arguments do not match the declared schema.",
                "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
            }
        elif name != HINT:
            assert answer["success"] is True and answer["version"] == 1
    if name == REPORT:
        skill = sha256(content(requests[0]["messages"][0]).encode()).hexdigest()
        tokens = check_report(s, initial, final, results["submit"], str(msg.id), settings.composer_model, "test/primary-v1", skill)
    elif name == REVIEW:
        tokens = check_review(s, results, requests[-1], strict, result.message)
    else:
        review_input.assert_called_once()
        check_hint(s, results["submit"], end, inner[0], review_input.call_args.kwargs)
        tokens = {results["submit"]["review_binding"]: "<binding>"}
    if path == "web":
        steps = []
        for key, answer in results.items():
            before, after = (initial, refused) if key == bad[0] else (refused, applied)
            if name == HINT and key == "submit":
                answer = dict(json.loads(web._feedback(requests[2]["messages"], key)[0].text), advisor_latency_ms="<elapsed>")
            step: Row = {"case": key, "arguments": sends[key], "answer": answer}
            if key != "repeat":
                step.update(before=before[0].to_dict(), after=after[0].to_dict(), changes=edit.changes(before, after))
            steps.append(step)
        text = obs._json(steps).replace(str(tmp_path), "<root>").replace(str(s.sid), "<session>")
        for value, marker in tokens.items():
            text = text.replace(value, marker)
        record(name, live, requests[0], json.loads(text), tmp_path)


begin: Callable[[Any, UUID], Awaitable[tuple[ComposerOperationRunning, GraphRecoveryAdmission]]] = recovery.begin


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "action"), [(p, a) for p in read.PROVIDER for a in (ACTIONS if p == "web" else ACTIONS[:1])] + [("web", "park_changed")]
)
async def test_handoff(
    operation_store: Any, path: str, action: str, registry: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, authority, sessions, sid = operation_store
    senior = path.startswith("senior")
    plan = senior or path.startswith("planner")
    strict = path.endswith("strict")
    settings = _make_settings(tmp_path, **({"composer_advisor_model" if senior else "composer_model": _PLANNER_MODEL} if strict else {}))
    service = ComposerServiceImpl.for_trained_operator(
        catalog=registry[1]._full, settings=settings, sessions_service=sessions, session_engine=engine
    )
    with engine.begin() as c:
        grant_test_pipeline_user(c, identity_id="alice")
    if path.startswith("stage"):
        await sessions.update_composer_preferences(sid, trust_mode="explicit_approve", density_default="high", actor="alice")
    initial = _empty_state()
    if plan:
        initial = replace(initial, metadata=replace(initial.metadata, owed_decisions={"gate_condition_authored": ()}))
    else:
        initial = replace(initial, nodes=(review._gate_review_node("route", draft=DRAFT),))
    async with acquire_compose_context(sessions, sid) as ctx:
        pipeline = proposals._coalesce_pipeline(("a", "b", "c"))
        admitted = staged_admission("set_pipeline", pipeline, session_id=sid)
        staged = replace(proposals._pipeline_plan_result(pipeline=pipeline), admission=admitted)
        public = redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry())
        provenance: Row = {"composer_model_identifier": "planner-model", "composer_model_version": "planner-model-v1"}
        provenance["composer_provider"] = "test"
        details: Row = {"summary": "Merge branches", "rationale": "Requested", "affects": ("graph",), "actor": "composer-web:user-alice"}
        proposal = await sessions.create_pipeline_composition_proposal(
            session_id=sid, plan=staged, arguments_redacted_json=public, session_operation_context=ctx, **details, **provenance
        )
        first = await sessions.save_composition_state(
            sid, checkpoint_data(initial), provenance="session_seed", session_operation_context=ctx
        )
        if not plan:
            site_args: Row = dict(SITE, kind=InterpretationKind.PIPELINE_DECISION, llm_draft=DRAFT, tool_call_id="earlier")
            author: Row = {"model_identifier": "test", "model_version": "1", "provider": "test", "composer_skill_hash": "a" * 64}
            opened = await sessions.create_pending_interpretation_event(
                session_id=sid, composition_state_id=first.id, session_operation_context=ctx, **site_args, **author
            )
            assert opened.event.choice.value == "pending"
    assert await store.stored_draft(sessions, sid) == initial
    running, admission = await begin(operation_store, first.id)
    context = running.session_operation_context
    (user,) = [r for r in await sessions.get_messages(sid, limit=None) if r.role == "user"]
    current, changed = first, initial
    if not plan:
        changed = replace(initial, version=2, metadata=replace(initial.metadata, name="In progress"))
        current = await sessions.save_composition_state(
            sid, checkpoint_data(changed), provenance="tool_call", session_operation_context=context
        )
    # The running operation works from its own checkpoint. The page still shows the turn's base.
    with engine.connect() as c:
        assert c.scalar(select(current_state_id(str(sid), context))) == str(current.id)
    state = state_from_record(await sessions.get_state(current.id, visible_session_id=sid))
    assert state == changed
    await store.assert_published(sessions, sid, str(first.id))
    assert [p.id for p in await sessions.list_composition_proposals(sid, status="pending")] == [proposal.id]
    changed_park = action == "park_changed"
    if changed_park:
        action = "park"
        state = replace(state, metadata=replace(state.metadata, name="Candidate to park"))
    args = {"action": action, "message": "Which output do you need?"}
    lead = [planner._response_with_call_id(f"lead_{i}", read.GRAMMAR, []) for i in range(3 if senior else 0)]
    if path == "web" and action == "park":
        lead.append(planner._response_with_call_id("blank", HANDOFF, dict(args, message="   ")))
    completion = planner._ScriptedCompletion(*lead, planner._response_with_call_id("pause", HANDOFF, args))
    monkeypatch.setattr("litellm.acompletion", completion)
    origin: Row = {"session_id": str(sid), "current_state_id": str(current.id), "user_id": "alice", "user_message_id": str(user.id)}
    result = await service.compose(user.content, [], state, session_operation_context=context, recovery_context=admission.context, **origin)
    count = 4 if senior else 2 if path == "web" and action == "park" else 1
    assert len(completion.requests) == count
    request = completion.requests[-1]
    if path == "web" and action == "park":
        assert "not blank" in json.dumps(request["messages"])
    assert request["model"] == (settings.composer_advisor_model if senior else settings.composer_model)
    offer(request, HANDOFF, strict)
    intent = result.graph_recovery_intent
    assert intent and (intent.tool_call_id, intent.action, intent.message) == ("pause", action, args["message"])
    park = action == "park"
    target = first if action == "reset_to_turn_start" else current
    settlement = await sessions.prepare_graph_recovery(
        sid, context=admission.context, intent=intent, session_operation_context=context, candidate_state=result.state if park else None
    )
    assert settlement.failure_reason is None and settlement.target_state_id == target.id and settlement.receipt_id
    with engine.connect() as c:
        assert c.scalar(select(current_state_id(str(sid), context))) == str(current.id)
    assert (await sessions.get_current_state(sid)).id == first.id
    await store.assert_published(sessions, sid, str(first.id))
    parent = uuid4()
    drafts, _ = composer_turn._turn_audit_cohort_drafts(
        result.tool_invocations,
        result.llm_calls,
        tool_composition_state_id=current.id,
        llm_composition_state_id=current.id,
        parent_assistant_id=parent,
        session_operation_context=context,
    )
    terminal = await sessions.complete_composer_async_operation(
        running,
        assistant=ComposerOperationAssistantWrite(parent, result.message, None, current.id),
        assistant_record=None,
        audit_cohort=result.recovery_audit_drafts + drafts,
        audit_composition_state_id=None,
        recovery=settlement,
        build_response=composer_turn._graph_recovery_response,
    )
    assert terminal.status == "completed" and authority.get(session_id=sid, operation_id=running.claim.operation_id) == terminal
    head = await sessions.get_current_state(sid)
    kept_head = park and not changed_park
    assert head.id == current.id if kept_head else head.derived_from_state_id == target.id
    expected = state if changed_park else initial if target == first else changed
    saved = await store.stored_draft(sessions, sid)
    assert saved == replace(expected, version=(1 if plan else 2) if kept_head else 3)
    ledger(engine, sid, [("provider/planner-v1", 10, 5)] * count)
    with engine.connect() as c:
        states = models.composition_states_table
        if not kept_head:
            assert c.scalar(select(states.c.provenance).where(states.c.id == str(head.id))) == "graph_recovery"
        table = models.chat_messages_table
        messages = c.execute(select(table).order_by(table.c.sequence_no)).all()
        parks = c.execute(select(models.composition_graph_parks_table)).all()
        pending = c.execute(select(models.composition_proposals_table)).one()
        assert not c.execute(select(models.approvals_table)).all()
        events = c.execute(select(models.interpretation_events_table)).all()
    assert pending.id == str(proposal.id) and pending.status == ("pending" if kept_head else "rejected")
    if not plan:
        (event,) = events
        assert event.id == str(opened.event.id) and (event.choice, event.accepted_value, event.resolved_at) == ("pending", None, None)
        (site,) = pending_execution_interpretation_sites(saved)
        assert (site.component_id, site.user_term) == ("route", SITE["user_term"])
    visible = [m for m in messages if m.role != "audit"]
    assert [m.role for m in visible] == ["user", "system", "assistant"]
    assert [m.id for m in visible] == [str(user.id), str(settlement.receipt_id), str(parent)]
    notice, audit, reply = messages[messages.index(visible[1]) : messages.index(visible[2]) + 1]
    assert audit.role == "audit" and sum(bool(m.tool_calls and m.tool_calls[0]["_kind"] == "llm_call_audit") for m in messages) == count
    suffix = "" if kept_head else " The pending pipeline proposal was closed without approval."
    assert reply.raw_content == (None if kept_head else args["message"])
    assert audit.id == str(uuid5(settlement.receipt_id, "audit"))
    assert reply.content == args["message"] + suffix
    assert notice.composition_state_id == audit.composition_state_id == reply.composition_state_id == str(head.id)
    fact = json.loads(audit.content)
    assert fact["action"] == action and fact["target_state_id"] == str(target.id) and fact["state_id"] == str(head.id)
    assert fact["failure_reason"] is None and fact["empty_fallback"] is False
    if park:
        (bookmark,) = parks
        assert bookmark.state_id == str(head.id) and bookmark.id == fact["park_id"]
        assert notice.content == f"Draft parked as {bookmark.id}. The graph remains visible.{suffix}", HANDOFF
    else:
        assert not parks and fact["park_id"] is None
        restored = (
            f"Restored saved draft {target.id} as a new editable version. Execution readiness and approvals require current checks. "
            "The abandoned working candidate was not captured. Uploads and history remain."
        )
        assert notice.content == restored + suffix
    response = json.loads(terminal.result_json)
    assert response["state"]["id"] == str(head.id)
    await store.assert_published(sessions, sid, response["state"]["id"])
    assert response["recovery_notice"]["id"] == notice.id and response["recovery_notice"]["content"] == notice.content
    if pending.status == "pending":
        assert [p["id"] for p in response["proposals"]] == [pending.id]
    assert response["message"]["id"] == reply.id and response["message"]["content"] == reply.content
    if path == "web" and kept_head:
        step = {
            "arguments": args,
            "answer": {"message": reply.content, "action": fact["action"], "notice": notice.content.replace(bookmark.id, "<park>")},
            "before": state.to_dict(),
            "after": saved.to_dict(),
        }
        record(HANDOFF, registry[0], request, [step], tmp_path)
