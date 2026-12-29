"""Whole-document Web edits and planner terminals, from provider request to SQL.

Settlement and retry are covered by test_atomic_pipeline_settlement_inserts_state_terminal_event_and_row_together,
test_atomic_pipeline_settlement_exact_retry_returns_same_state_and_event and
test_interrupted_pipeline_settlement_recovers_without_running_again.
For wrong digests see test_canonical_pipeline_accept_requires_and_echoes_draft_hash. Frozen arguments and quota are covered by
test_set_pipeline_directly_creates_and_binds_prompt_file and test_mixed_quota_retry_reuses_existing_prompt_only.
For the planner budget see test_escape_hatch_fires_on_repair_exhaustion.
"""

import json
import re
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.prompts import render_system_prompt
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions import models
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.manual_proposal_failure import ComposerManualProposalFailure, consume_manual_proposal_failure
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.state_envelope import unwrap_state_column
from tests.helpers.composer_operations import recompose_body
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _empty_state, _make_llm_response
from tests.unit.web.composer.conftest import _make_settings
from tests.unit.web.composer.tool_contracts import test_contracts as read
from tests.unit.web.composer.tool_contracts.test_contracts import Row
from tests.unit.web.composer.tool_dictionary import blocks, drafts, session_store, snapshot
from tests.unit.web.composer.tool_dictionary.reference_sentences import sentences
from tests.unit.web.composer.tool_dictionary.surfaces import _unique_json_object
from tests.unit.web.composer.tool_dictionary.web_cases import _feedback

EDIT = "set_pipeline"
PLAN = "emit_pipeline_proposal"
TEXT = "Write one short summary in French. Keep accents such as café."
PROMPT = "Summarize {{ row.value }}."
MODEL = "bedrock/anthropic.claude-3-haiku-20240307-v1:0"
WIRING = ("condition", "routes", "fork_to", "branches", "policy", "merge")
REVIEWS = "interpretation_requirements"
TEMP = UUID("a9481695-76b8-40a8-95d1-693f3468e214")
MISSING = ["outputs", "index", "on_write_failure"]
SCHEMA_ERRORS = {"extra": ([], "unexpected"), "type": (["nodes"], "invalid_type"), "missing": (MISSING, "missing")}
BAD = (*SCHEMA_ERRORS, "plugin", "edge")
# Provider requests, states (including seed), proposals, proposal events, files, reviews, prompt snapshots.
CASES = {
    EDIT: {"auto": (4, 2, 0, 0, 0, 0, 0), "accept": (7, 2, 1, 2, 1, 3, 1), "reject": (2, 1, 1, 2, 1, 0, 0), "stale": (2, 2, 1, 2, 1, 0, 0)},
    PLAN: {"accept": (6, 1, 1, 2, 1, 3, 1), "reject": (1, 0, 1, 2, 1, 0, 0), "stale": (1, 1, 1, 2, 1, 0, 0)},
}
PROSE = "I have submitted the edit."
SUMMARY = "Replace the pipeline with 2 inputs, 4 processing nodes, and 2 outputs."
CAUSE = "No producer for connection 'lost'.\nAvailable connections: incoming"
ORPHAN = {
    "component": "node:orphan",
    "message": "Node 'orphan' input 'lost' is not reachable from any runtime connection "
    "(source.on_success, node.on_success/on_error, routes, or fork_to).",
    "error_code": "node_input_not_reachable",
}
SEED_MESSAGE = "Source on_success 'main' is neither a sink nor a known connection."
SEED_ERRORS = [
    {"component": "pipeline", "message": "No sinks configured.", "error_code": "no_sinks_configured"},
    {"component": "source", "message": SEED_MESSAGE, "error_code": "source_on_success_dangling"},
]


async def workspace(client: Any, root: Path, patch: pytest.MonkeyPatch, tool: str, action: str) -> SimpleNamespace:
    app = client.app.state
    sessions = app.session_service
    blobs = BlobServiceImpl(app.session_engine, root, session_operation_authority=sessions.session_operation_authority)
    patch.setattr(sessions, "_inline_blob_read", lambda context, bid: blobs.read_blob_content_sync(bid, context))
    session = await sessions.create_session("alice", "Whole pipeline", "local")
    mode = "auto_commit" if action == "auto" else "explicit_approve"
    await sessions.update_composer_preferences(session.id, trust_mode=mode, density_default="high", actor="user:alice")
    message = await sessions.add_message(session.id, "user", "Change the pipeline.", writer_principal="route_user_message")
    base: Row = {"kind": "absent"}
    state = _empty_state()
    if tool == EDIT:
        path = root / "blobs" / str(session.id) / "input.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value\n1\n")
        options = {"path": str(path), "schema": {"mode": "observed"}}
        source = {"plugin": "csv", "on_success": "main", "options": options, "on_validation_failure": "discard"}
        meta = {"name": "Committed pipeline", "description": "Kept description"}
        seed = {"sources": {"source": source}, "nodes": [], "edges": [], "outputs": [], "metadata": meta}
        data = CompositionStateData(sources={"source": source}, nodes=[], edges=[], outputs=[], metadata_=meta)
        record = await sessions.save_composition_state(session.id, data, provenance="session_seed")
        base = {"kind": "present", "state_id": str(record.id), "composition_content_hash": stable_hash(ordered(seed))}
        state = state_from_record(record)
    settings = _make_settings(root, composer_planner_repair_budget=5)
    composer = ComposerServiceImpl.for_trained_operator(
        app.catalog_service, settings, sessions_service=sessions, session_engine=app.session_engine
    )
    patch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    patch.setattr(app, "composer_service", composer)
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(app.catalog_service)
    patch.setattr(app.plugin_snapshot_factory, "for_user_id", lambda user_id: snapshot)
    patch.setattr(app, "operator_profile_registry", None)
    patch.setattr(app, "interpretation_surfacing", composer._interpretation_surfacing)
    return SimpleNamespace(client=client, sessions=sessions, session=session, message=message, state=state, base=base, composer=composer)


def document(root: Path, sid: str) -> Row:
    sources = {}
    for name, target in (("zulu", "incoming"), ("alpha", "archive")):
        path = root / "blobs" / sid / f"{name}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"value\n{name}\n")
        options = {"path": str(path), "schema": {"mode": "fixed", "fields": ["value: str"]}}
        sources[name] = {"plugin": "csv", "on_success": target, "options": options, "on_validation_failure": "discard"}
    outputs = []
    for sink in ("report", "archive"):
        options = {"path": str(root / "outputs" / sid / f"{sink}.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}}
        options.update(mode="write", collision_policy="fail_if_exists")
        outputs.append({"sink_name": sink, "plugin": "json", "options": options, "on_write_failure": "discard"})
    file = {"filename": "instructions.txt", "mime_type": "text/plain", "content": TEXT}
    llm: Row = {"provider": "bedrock", "model": MODEL, "system_prompt": {"inline_blob": file}, "prompt_template": PROMPT}
    llm.update(required_input_fields=["value"], schema={"mode": "observed"})
    transform = {"node_type": "transform", "on_error": "discard"}
    split: Row = {"id": "split", "node_type": "gate", "input": "incoming", "condition": "'both'", "on_error": "discard"}
    split.update(routes={"both": "fork"}, fork_to=["summary", "copy"])
    describe = {**transform, "id": "describe", "plugin": "llm", "input": "summary", "on_success": "described", "options": llm}
    keep = {**transform, "id": "keep", "plugin": "passthrough", "input": "copy", "on_success": "kept"}
    combine = {"id": "combine", "node_type": "coalesce", "policy": "require_all", "merge": "nested", "on_success": "report"}
    merge = combine | {"branches": {"summary": "described", "copy": "kept"}}
    nodes = [split, describe, keep | {"options": {"schema": {"mode": "observed"}}}, merge]
    edge = {"id": "link", "from_node": "describe", "to_node": "combine", "edge_type": "on_success"}
    meta = {"name": "Briefs", "description": "Keep both versions"}
    return {"sources": sources, "nodes": nodes, "edges": [edge], "outputs": outputs, "metadata": meta}


def variant(doc: Row, case: str) -> Row:
    args = deepcopy(doc)
    # The wire requires input even for a coalesce, whose runtime uses branches and ignores input and on_error.
    merge = args["nodes"][-1]
    merge["input"] = merge["branches"]["summary"]
    if case == "extra":
        args["extra"] = True
    elif case == "type":
        args["nodes"] = "[]"
    elif case == "missing":
        del args["outputs"][0]["on_write_failure"]
    elif case == "plugin":
        args["outputs"][0]["plugin"] = "absent_sink"
    elif case == "edge":
        args["edges"][0]["to_node"] = "nowhere"
    elif case == "incomplete":
        # An editable orphan beside a valid path. An unknown visual endpoint is a different refusal.
        keep = args["nodes"][2]
        args["nodes"] = [dict(keep, input="incoming", on_success="report"), dict(keep, id="orphan", input="lost", on_success="archive")]
        args["edges"] = []
    else:
        assert case == "whole"
    return {"pipeline": args}


def ordered(doc: Row) -> Row:
    """The two executable map orders are invisible to ordinary JSON equality and block folding."""
    result = deepcopy(doc)
    result["sources"] = {"schema": "composer.ordered-sources.v1", "items": [[k, v] for k, v in doc["sources"].items()]}
    for node in result["nodes"]:
        if node["node_type"] == "coalesce":
            pairs = [[k, v] for k, v in node["branches"].items()]
            node["branches"] = {"schema": "composer.coalesce-ordered-branches.v1", "items": pairs}
    return result


def picture(ws: Any) -> Row:
    graph_tables = (models.composition_states_table, models.composition_proposals_table, models.proposal_events_table)
    tables = (*graph_tables, models.blobs_table, models.interpretation_events_table, models.prompt_review_snapshots_table)
    with ws.sessions._engine.connect() as conn:
        rows = {
            table.name: [dict(r) for r in conn.execute(select(table).where(table.c.session_id == str(ws.session.id))).mappings()]
            for table in tables
        }
    preference, *events = sorted(rows["proposal_events"], key=lambda e: e["created_at"])
    assert preference["event_type"] == "trust_mode.changed" and preference["proposal_id"] is None
    rows["proposal_events"] = events
    return rows


def saved_graph(expected: Row) -> Row:
    want = deepcopy(expected)
    defaults: Row = {"plugin": None, "on_success": None, "on_error": None, "options": {}}
    fields = ("id", "node_type", "plugin", "input", "on_success", "on_error", "options", *WIRING)
    want["nodes"] = [{k: n[k] for k in fields if k in n} for n in (defaults | node for node in want["nodes"])]
    for edge in want["edges"]:
        edge["label"] = None
    want["outputs"] = [{"name": o.pop("sink_name"), **o} for o in want["outputs"]]
    return want


def inserted(ws: Any, before: Row, after: Row, expected: Row) -> Row:
    old = {r["id"]: r for r in before["composition_states"]}
    rows = after["composition_states"]
    (row,) = [r for r in rows if r["id"] not in old]
    assert {r["id"]: r for r in rows if r["id"] in old} == old
    assert row["derived_from_state_id"] == ws.base.get("state_id") and row["provenance"] == "tool_call"
    assert row["source"] is None and row["version"] == (2 if old else 1)
    saved = {k: unwrap_state_column(row["metadata_" if k == "metadata" else k]) for k in expected}
    assert json.dumps(saved) == json.dumps(saved_graph(expected))
    return dict(row)


def refusal(tool: str, key: str, reply: Row) -> None:
    assert reply["success"] is False
    assert ("repair_instruction" in reply) == (tool == EDIT and key == "missing")
    if key in SCHEMA_ERRORS:
        loc, code = SCHEMA_ERRORS[key]
        if tool == EDIT:
            assert reply["error_code"] == "schema_validation"
            (issue,) = reply["validation_errors"]
            assert (issue["loc"], issue["type"]) == (loc, code)
            if key == "missing":
                repair = reply["repair_instruction"]
                assert "explicit non-empty failure choice" in repair and "does not reuse" in repair
        else:
            (error,) = reply["validation"]["errors"]
            assert reply["validation"]["is_valid"] is False and error["error_class"] == "SchemaValidationError"
            assert (error["component"], error["error_code"]) == ("pipeline", "canonical_schema")
            problem = {
                "extra": {"path": "pipeline", "rule": "additionalProperties"},
                "type": {"path": "nodes", "rule": "type", "constraint": "array"},
                "missing": {"path": "outputs/index/on_write_failure", "rule": "required"},
            }
            assert error["schema_violations"] == [problem[key]]
        return
    assert reply["validation"]["is_valid"] is False
    (error,) = reply["validation"]["errors"]
    code, subject = ("plugin_not_installed", "output:report") if key == "plugin" else ("edge_unknown_node", "edge:link")
    assert error["error_code"] == code
    if tool == EDIT:
        assert error["component"] == "rejected_mutation" and error["rejected_component"] == subject
        assert reply["version"] == 1 and reply["affected_nodes"] == [] and "validation_delta" not in reply
        data = reply["data"]
        assert data["status"] == "PREVALIDATION_REJECTED" and data["applied"] is False and data["candidate_version"] == 1
        assert "Repair" in data["message"]
        assert ("unavailable" if key == "plugin" else "Correct its endpoints or remove it") in error["message"]
    else:
        assert error["component"] == subject and error["error_class"] == "ValidationError"
        if key == "edge":
            assert "edge corrected or dropped" in error["suggested_fix"]


def reviews(marker: Row) -> list[Row]:
    label = f"File-backed prompt pending full-content review:\nsystem_prompt: file {marker['blob_ref']} (SHA-256 {marker['sha256']})"
    empty = dict.fromkeys(("event_id", "accepted_value", "accepted_artifact_hash", "resolved_prompt_template_hash"))
    rows = []
    for field, draft in (("prompt_template", label), ("model_choice", MODEL)):
        identity = {"id": f"{field}_review:describe", "kind": f"llm_{field}", "user_term": f"llm_{field}:describe"}
        rows.append({**identity, "status": "pending", "draft": draft, **empty})
    rows.append(drafts.shield_review("describe", available=True))
    return rows


def bound(doc: Row, store: Row) -> Row:
    (blob,) = store["blobs"]
    digest = sha256(TEXT.encode()).hexdigest()
    assert (blob["filename"], blob["mime_type"], blob["status"]) == ("instructions.txt", "text/plain", "ready")
    assert (blob["content_hash"], blob["size_bytes"], blob["creation_modality"]) == (digest, len(TEXT.encode()), "llm_generated")
    assert Path(blob["storage_path"]).read_bytes() == TEXT.encode()
    result = deepcopy(doc)
    options = result["nodes"][1]["options"]
    options["system_prompt"] = {"blob_ref": blob["id"], "mode": "inline_content", "sha256": digest}
    options[REVIEWS] = reviews(options["system_prompt"])
    return result


def check_reviews(store: Row, state: Row, expected: Row, cohort: list[Row]) -> None:
    options = expected["nodes"][1]["options"]
    marker = options["system_prompt"]
    events = {e["id"]: e for e in store["interpretation_events"]}
    errors = []
    for i, (member, review) in enumerate(zip(cohort, reviews(marker), strict=True)):
        event = events.pop(member["event_id"])
        assert member["ordinal"] == i and member["candidate_state_id"] == event["composition_state_id"] == state["id"]
        assert member["initial_disposition"] == event["choice"] == "pending" and member["produced_state_id"] is None
        material = {"affected_node_id": "describe", "kind": review["kind"], "user_term": review["user_term"], "llm_draft": review["draft"]}
        for key, value in material.items():
            assert event[key] == member["semantic_material"][key] == value
        message = f"{review['kind']} review pending for transform 'describe': {review['user_term']}"
        errors.append({"component": "describe", "error_code": "interpretation_review_pending", "message": message})
    assert not events and state["is_valid"] is False and state["validation_errors"] == errors
    assert unwrap_state_column(state["composer_meta"])["validation_lane"] == "strict"
    (snapshot_row,) = store["prompt_review_snapshots"]
    assert snapshot_row["event_id"] == cohort[0]["event_id"]
    snap = snapshot_row["snapshot_json"]
    assert snap["node_id"] == "describe" and snap["authored_surface"]["prompt_template"] == PROMPT
    assert snap["authored_surface"]["system_prompt"] == marker
    (binding,) = snap["bindings"]
    assert (binding["field_path"], binding["text"]) == ("system_prompt", TEXT)
    assert (binding["blob_id"], binding["content_sha256"]) == (marker["blob_ref"], marker["sha256"])


def check_offer(tool: str, tools: list[Row]) -> Row:
    offers = {t["function"]["name"]: t["function"] for t in tools}
    assert (EDIT if tool == PLAN else PLAN) not in offers
    offer = offers[tool]
    assert type(offer) is dict and "strict" not in offer
    schema = offer["parameters"]
    assert schema["required"] == ["pipeline"] and schema["additionalProperties"] is False
    assert list(schema["properties"]) == ["pipeline"]
    pipeline = schema["properties"]["pipeline"]
    assert set(pipeline["required"]) == {"nodes", "edges", "outputs"}
    assert pipeline["oneOf"] == [{"required": ["source"]}, {"required": ["sources"]}]
    assert pipeline["additionalProperties"] is False
    assert set(pipeline["properties"]) == {"source", "sources", "nodes", "edges", "outputs", "metadata"}
    parts = pipeline["properties"]
    named = parts["sources"]["additionalProperties"]
    assert not named["properties"].keys() & {"inline_blob", "blob_id"}
    assert named["required"] == parts["source"]["required"] == ["plugin", "on_success", "on_validation_failure"]
    assert parts["nodes"]["items"]["required"] == ["id", "node_type", "input"]
    assert parts["outputs"]["items"]["required"] == ["sink_name", "plugin", "on_write_failure"]
    inline = parts["source"]["properties"]["inline_blob"]["properties"]
    assert inline["content"]["maxLength"] == 262144 and "text/plain" in inline["mime_type"]["enum"]
    if tool == PLAN:
        absent = {"set_source", "upsert_node", "patch_node_options", "create_blob", "request_interpretation_review", "request_advisor_hint"}
        assert not offers.keys() & absent
    return offer


def check_notice(result: Any, planner: bool, auto: bool) -> None:
    assert result.pipeline_commit_intent is None
    if planner:
        assert result.raw_assistant_content == ""
        assert result.message == (
            "The pipeline proposal needs your acceptance. Review and accept it to open its interpretation cards, "
            "then resolve those cards before running. Reject the proposal if it is not what you want."
        )
        return
    assert result.raw_assistant_content == PROSE
    prefix = PROSE + "\n\n---\n\n[ELSPETH-SYSTEM] "
    if auto:
        prefix += (
            f"Runtime preflight failed before this build could be marked complete.\n\nCause: {CAUSE}\n\n"
            "The composer's analysis above is preserved verbatim; the validator's objection is recorded here.\n\n"
        )
    change = "are net authored changes" if auto else "is no net authored change"
    assert result.message == (
        prefix + f"Checkpoint save status: Verified checkpoint evidence covers {int(auto)} saved draft revisions. "
        f"There {change} from the starting draft. Checkpoint evidence does not establish task completion."
    )


async def send(ws: Any, tool: str, patch: pytest.MonkeyPatch, doc: Row, action: str, skill: str) -> tuple[Row, list[Row], int]:
    planner, auto = tool == PLAN, action == "auto"
    keys = (*BAD, "whole") if action == "accept" else ("incomplete",) if auto else ("whole",)
    before = picture(ws)
    assert ws.state.version == 1 and len(before["composition_states"]) == int(not planner)
    steps: list[Row] = []
    offers: list[Row] = []
    calls = [variant(doc, key) for key in keys]
    if action == "reject":
        calls[-1]["pipeline"]["nodes"][-1]["on_error"] = "discard"
    count = 0

    async def reply(**request: Any) -> Any:
        nonlocal count
        i = count
        count += 1
        messages = request["messages"]
        assert messages[0]["role"] == "system" and messages[0]["content"] == skill
        if 0 < i <= len(keys):
            key = keys[i - 1]
            feedback, *extra = _feedback(messages, key)
            answer = json.loads(feedback.text)
            if key in BAD:
                assert picture(ws) == before
                refusal(tool, key, answer)
            followups = [[b.role, b.text] for b in extra]
            if not planner and key == "missing":
                (hint,) = extra
                assert hint.role == "user" and "last 3 calls to `set_pipeline`" in hint.text
                assert "sending different arguments" in hint.text and "re-read the relevant schema" in hint.text
                table = models.chat_messages_table.c
                with ws.sessions._engine.connect() as conn:
                    audit = select(table.content).where(table.session_id == str(ws.session.id), table.role == "audit")
                    assert hint.text in conn.scalars(audit)
            steps.append({"case": key, "arguments": calls[i - 1], "answer": answer, "followups": followups})
        if i >= len(keys):
            assert not planner
            if i > len(keys):
                assert auto and i in (2, 3)
                repair = messages[-1]
                assert repair["role"] == "user" and repair["content"].startswith("[composer-system] Pre-finalisation runtime preflight")
                assert CAUSE in repair["content"] and "use preview_pipeline to verify" in repair["content"]
                steps[0]["followups"].append(["user", repair["content"]])
            return _make_llm_response(content=PROSE)
        offer = check_offer(tool, request["tools"])
        if planner:
            instruction = json.loads(messages[2]["content"])["instruction"]
            assert "After a rejection, repair and resubmit the complete proposal." in instruction
            offer = offer | {"instruction": instruction}
        offers.append(offer)
        function = SimpleNamespace(name=tool, arguments=json.dumps(calls[i]))
        message = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(id=keys[i], function=function)])
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01}
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage, model="provider/planner-v1", id=f"request-{i}")

    patch.setattr("litellm.acompletion", reply)
    patch.setattr("elspeth.web.composer.tools.blobs.uuid4", lambda: TEMP)
    body = recompose_body(ws.message.id, state_id=ws.base.get("state_id"))
    origin = {"session_id": str(ws.session.id), "user_id": "alice", "user_message_id": str(ws.message.id)}
    origin["current_state_id"] = body["state_id"]
    args: tuple[Any, ...] = (ws.message.content, [], ws.state)
    if planner or auto:
        async with acquire_compose_context(ws.sessions, ws.session.id) as ctx:
            result = await ws.composer.compose(*args, session_operation_context=ctx, **origin)
    else:
        admitted = ws.client.post(f"/api/sessions/{ws.session.id}/recompose", json=body)
        assert admitted.status_code == 202, admitted.text
        (claim,) = ws.client.app.state.composer_async_operation_authority.claim_next(limit=1)
        authority = ws.sessions.session_operation_authority
        ctx = authority.start_composer_async_operation(
            claim, owner_instance_id=ws.sessions.session_operation_owner_instance_id, lease_seconds=60, auth_provider_type="local"
        )
        try:
            result = await ws.composer.compose(*args, session_operation_context=ctx, **origin)
        finally:
            authority.release(ctx)
    assert count == CASES[tool][action][0] and len(offers) == len(keys) and all(x == offers[0] for x in offers)
    check_notice(result, planner, auto)
    if planner:
        steps.append({"case": "whole", "arguments": calls[-1], "answer": {}})
    steps[-1]["notice"] = result.message
    assert [s["case"] for s in steps] == list(keys)
    if auto:
        step = steps[0]
        assert result.repair_turns_used == len(step["followups"]) == 2
        row = inserted(ws, before, picture(ws), step["arguments"]["pipeline"])
        await session_store.assert_published(ws.sessions, ws.session.id, row["id"])
        answer = step["answer"]
        assert result.state.version == answer["version"] == 2 and answer["success"] is True
        assert answer["affected_nodes"] == ["source:zulu", "source:alpha", "keep", "orphan", "report", "archive"]
        assert row["is_valid"] is answer["validation"]["is_valid"] is False
        assert unwrap_state_column(row["composer_meta"])["validation_lane"] == "authoring_only"
        assert row["validation_errors"] == [ORPHAN] and answer["validation"]["errors"] == [ORPHAN | {"severity": "high"}]
    else:
        assert result.state == ws.state and picture(ws)["composition_states"] == before["composition_states"]
        await session_store.assert_published(ws.sessions, ws.session.id, ws.base.get("state_id"))
    return offers[0], steps, count


def display(staged: Row, seeded: bool) -> Row:
    visible = deepcopy(staged)
    lines = [SUMMARY]
    suffix = 'on_validation_failure "discard", options (values not shown).'
    if seeded:
        lines.append(f'Source "source" is removed. It had: plugin "csv", on_success "main", {suffix}')
    for name, source in visible["sources"].items():
        lines.append(f'Source "{name}" is added: plugin "csv", on_success "{source["on_success"]}", {suffix}')
    settings = ("node_type", "plugin", "input", "condition", "routes", "fork_to", "on_success", "on_error", "branches", "policy", "merge")
    for node in visible["nodes"]:
        shown = ("node_type", "on_success", "branches", "policy", "merge") if node["node_type"] == "coalesce" else settings
        fields = ['route "both" "fork"' if k == "routes" else f"{k} {json.dumps(node[k])}" for k in shown if k in node]
        if "options" in node:
            fields.append("options (values not shown)")
        lines.append(f'Node "{node["id"]}" is added: {", ".join(fields)}.')
    for sink in visible["outputs"]:
        lines.append(f'Output "{sink["sink_name"]}" is added: plugin "json", on_write_failure "discard", options (values not shown).')
    lines.append('Edge "link" from "describe" to "combine" is added.')
    lines.append("The name or description of the pipeline changes (values not shown).")
    visible["metadata"] = "<metadata-patch:description,name>"
    for part in (*visible["sources"].values(), *visible["nodes"], *visible["outputs"]):
        if "options" in part:
            values = part["options"].values()
            maps, lists = sum(type(v) is dict for v in values), sum(type(v) is list for v in values)
            counts = {"mapping": maps, "sequence": lists, "scalar": len(values) - maps - lists, "set": 0}
            shape = {"_option_shape": "mapping", "entry_count": len(values), "value_shape_counts": counts}
            part["options"] = json.dumps(shape, sort_keys=True, separators=(",", ":"))
    layout = ("id", "options", "on_error", "node_type", "input", "plugin", "on_success", *WIRING)
    visible["nodes"] = [{k: node[k] for k in layout if k in node} for node in visible["nodes"]]
    return {
        "summary": "\n".join(lines),
        "rationale": "Requested by the current composer turn.",
        "affects": ["graph", "validation", "yaml"],
        "arguments_redacted_json": ordered(visible),
    }


async def decide(ws: Any, tool: str, action: str, step: Row, skill_hash: str) -> str:
    waiting = picture(ws)
    (proposal,) = waiting["composition_proposals"]
    (created,) = waiting["proposal_events"]
    pid: str = proposal["id"]
    assert (created["event_type"], created["proposal_id"]) == ("proposal.created", pid)
    assert not waiting["interpretation_events"] and not waiting["prompt_review_snapshots"]
    url = f"/api/sessions/{ws.session.id}/proposals"
    listed = ws.client.get(url)
    assert listed.status_code == 200
    (shown,) = listed.json()
    expected = bound(step["arguments"]["pipeline"], waiting)
    staged = deepcopy(expected)
    if tool == PLAN:
        del staged["nodes"][1]["options"][REVIEWS]
    else:
        answer = step["answer"]
        assert answer["success"] is True and answer["version"] == 1 and answer["affected_nodes"] == []
        assert "validation_delta" not in answer and answer["validation"]["is_valid"] is False
        assert answer["validation"]["errors"] == [e | {"severity": "high"} for e in SEED_ERRORS]
        message = (
            "The proposal is recorded and awaits human approval; it has not been applied. This result's "
            "validation describes the unchanged current pipeline and does not validate the proposed change. "
            "Send no further pipeline changes until the user accepts or rejects this proposal."
        )
        receipt = {"status": "APPROVAL_REQUIRED", "proposal_id": pid, "tool_name": EDIT}
        assert answer["data"] == receipt | {"summary": SUMMARY, "message": message}
    audit = display(staged, tool == EDIT)
    for item in (shown, proposal):
        assert (item["id"], item["tool_name"], item["tool_call_id"], item["status"]) == (pid, EDIT, "whole", "pending")
        assert item["base_state_id"] == ws.base.get("state_id") and item["committed_state_id"] is None
        assert item["audit_event_id"] == created["id"]
        observed = {k: ordered(item[k]) if k == "arguments_redacted_json" else item[k] for k in audit}
        assert json.dumps(observed) == json.dumps(audit)
    assert proposal["composer_skill_hash"] == skill_hash
    if tool == EDIT:
        # Known fault: the pending review names the temporary file. The accepted review must name the stored file.
        options = staged["nodes"][1]["options"]
        assert options["system_prompt"]["blob_ref"] != str(TEMP)
        options[REVIEWS] = reviews(options["system_prompt"] | {"blob_ref": str(TEMP)})
    assert json.dumps(proposal["arguments_json"]) == json.dumps(staged)
    fields = {"base": ws.base, "repair_count": 5 if tool == PLAN and action == "accept" else 0, "skill_hash": skill_hash}
    digest = stable_hash({"schema": "composer.pipeline-proposal-envelope.v4", "pipeline": ordered(staged), **fields})
    audit_hash = stable_hash({"schema": "composer.pipeline-proposal-audit-payload.v1", **audit})
    metadata = fields | {"draft_hash": digest, "audit_payload_hash": audit_hash, "custody_result": "ready"}
    assert shown["pipeline_metadata"] == {k: created["payload"][k] for k in metadata} == metadata
    if action == "stale":
        changed = ws.state.with_metadata({"name": "New direction"})
        await ws.sessions.save_composition_state(ws.session.id, checkpoint_data(changed), provenance="session_seed")
    before = picture(ws)
    url += "/" + pid
    if action == "reject":
        reply = ws.client.post(url + "/reject", json={"reason": "Keep the draft"})
    elif action == "stale":
        with pytest.raises(ComposerManualProposalFailure) as failure:
            ws.client.post(url + "/accept", json={"draft_hash": digest})
        conflict = consume_manual_proposal_failure(failure.value).selected_original
        assert isinstance(conflict, HTTPException)
        assert conflict.status_code == 409 and conflict.detail == "pipeline proposal base changed"
    else:
        reply = ws.client.post(url + "/accept", json={"draft_hash": digest})
    after = picture(ws)
    (row,) = after["composition_proposals"]
    (terminal,) = [e for e in after["proposal_events"] if e != created]
    payload = terminal["payload"]
    assert terminal["proposal_id"] == row["id"] == pid and payload["draft_hash"] == digest and row["audit_event_id"] == terminal["id"]
    assert json.dumps(row["arguments_json"]) == json.dumps(staged) and after["blobs"] == before["blobs"]
    assert bound(step["arguments"]["pipeline"], after) == expected
    if action != "accept":
        assert terminal["event_type"] == "proposal.rejected" and row["status"] == "rejected"
        assert row["committed_state_id"] is None and after["composition_states"] == before["composition_states"]
        assert not after["interpretation_events"] and not after["prompt_review_snapshots"]
        if action == "stale":
            assert payload["reason_code"] == "base_conflict"
        else:
            assert reply.status_code == 200 and reply.json()["status"] == "rejected"
            assert terminal["actor"] == "user:alice" and payload["reason_code"] == "operator_rejected"
        return pid
    assert reply.status_code == 200 and terminal["event_type"] == "proposal.accepted"
    committed = reply.json()
    assert committed["status"] == row["status"] == "committed" and committed["pipeline_metadata"] == metadata
    assert json.dumps(ordered(committed["arguments_redacted_json"])) == json.dumps(audit["arguments_redacted_json"])
    assert committed["summary"] == audit["summary"]
    saved = inserted(ws, before, after, expected)
    state_id = saved["id"]
    assert committed["committed_state_id"] == row["committed_state_id"] == state_id
    assert payload["committed_state_id"] == payload["final_state_id"] == state_id
    assert str((await ws.sessions.get_current_state(ws.session.id)).id) == state_id
    await session_store.assert_published(ws.sessions, ws.session.id, state_id)
    assert payload["committed_state_content_hash"] == payload["final_state_content_hash"] == stable_hash(ordered(saved_graph(expected)))
    check_reviews(after, saved, expected, payload["review_cohort"])
    again = ws.client.post(url + "/accept", json={"draft_hash": digest})
    assert again.status_code == 200 and again.json() == committed and picture(ws) == after
    return pid


def teaching(tool: str, offer: Row, steps: list[Row]) -> list[list[str]]:
    def descriptions(schema: Row) -> list[str]:
        texts = list(sentences(schema["description"])) if "description" in schema else []
        for child in (*schema.get("properties", {}).values(), schema.get("items"), schema.get("additionalProperties")):
            if isinstance(child, dict):
                texts.extend(descriptions(child))
        return texts

    if tool == EDIT:
        texts = read.taught(tool, snapshot.snapshot_live_registrars())
        assert texts[: len(sentences(offer["description"]))] == list(sentences(offer["description"]))
    else:
        texts = [*sentences(offer["description"]), *sentences(offer["instruction"])]
    texts.extend(descriptions(offer["parameters"]))
    for step in steps:
        if "repair_instruction" in step["answer"]:
            texts.extend(sentences(step["answer"]["repair_instruction"]))
    known = re.compile(
        "nothing is saved until|A rejected proposal returns success false|MUST equal|create a blob atomically|"
        "superseded_review_ids|returns the created blob under|To keep that prompt|Bind blobs through|"
        "repair that component|ask the user to reject it|Failed mutations do not create reusable blobs"
    )
    proofs = {
        "Applied results list removed vague-term reviews in `superseded_review_ids`.": [
            "test_set_pipeline_reports_a_kept_prompt_and_a_replaced_prompt_per_node",
            "test_prompt_patch_reviews",
        ],
        "An applied `set_pipeline` that resolved `source.inline_blob` returns the created blob under `inline_blob`. "
        "`blob_id` identifies the bound source blob; `filename` and `mime_type` describe the created file, `size_bytes` is its size in bytes, "
        "`content_hash` identifies its bytes, and `originated_in` is `this_tool_call` because this call authored it.": [
            "test_current_executor_inline_blob_effects_are_single_settlement",
            "test_set_pipeline_candidate",
        ],
    }
    if tool == EDIT:
        proofs["Branch inputs for coalesce or row_union."] = ["decide", "The merge approval shows branches without input or on_error"]
        assert proofs.keys() <= set(texts)
    return [[s, *proofs.get(s, ["known" if known.search(s) else "open", "Recorded, not proved"])] for s in texts]


def recording(tool: str, offer: Row, steps: list[Row], tmp_path: Path) -> None:
    variants, shared = blocks.fold([{"steps": steps}])
    actual = {"teaching": teaching(tool, offer, steps), "web": {"variants": variants, "blocks": shared}}
    path = read.HERE / f"{tool}.json"
    if path.exists():
        prior = json.loads(path.read_text(), object_pairs_hook=_unique_json_object)
        assert prior["teaching"] == actual["teaching"]
        if blocks.unfold(prior["web"]) == [{"steps": steps}]:
            return
    candidate = tmp_path / path.name
    candidate.write_text(json.dumps(actual, ensure_ascii=False, indent=2) + "\n")
    pytest.fail(f"Review the candidate at {candidate}")


# This stops at storage. No test found follows this approval through a run. For runtime source order alone
# see test_multiple_sources_preserve_declaration_order_for_replay_and_verify.
@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [EDIT, PLAN])
async def test_whole_pipeline(tool: str, tmp_path: Path, test_client: Any, subtests: Any) -> None:
    skill = render_system_prompt(str(tmp_path))
    steps: list[Row] = []
    for action, counts in CASES[tool].items():
        with subtests.test(action=action), pytest.MonkeyPatch.context() as patch:
            ws = await workspace(test_client, tmp_path, patch, tool, action)
            sid = str(ws.session.id)
            offer, run, count = await send(ws, tool, patch, document(tmp_path, sid), action, skill)
            if action != "auto":
                pid = await decide(ws, tool, action, run[-1], sha256(skill.encode()).hexdigest())
            assert (count, *map(len, picture(ws).values())) == counts
            if action in ("accept", "auto"):
                text = json.dumps(run).replace(str(tmp_path), "<root>").replace(sid, "<session>")
                if action == "accept":
                    text = text.replace(pid, "<proposal>")
                steps.extend(json.loads(text))
    assert len(steps) == len(BAD) + 1 + int(tool == EDIT)
    recording(tool, offer, steps, tmp_path)
