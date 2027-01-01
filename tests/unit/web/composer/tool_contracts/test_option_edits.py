"""Option, insertion and recovery contracts. Plain Web alone supplies recording candidates."""

import json
from dataclasses import replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine

from elspeth.composer_mcp import server
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer._compose_loop_carriers import _DispatchOutcome
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.prompts import build_system_prompt
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.recovery_controls import recovery_tool_definitions
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec
from elspeth.web.composer.tools import _dispatch
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.wire_projection import wire_tool_definitions
from elspeth.web.sessions import models
from elspeth.web.sessions.converters import state_from_record
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.helpers.app_session_engines import APP_SESSION_ENGINES
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.tool_calls import execute_tool, open_call
from tests.helpers.web_sources import upload_source
from tests.unit.web.composer import test_prompt_patch_reviews as prompts
from tests.unit.web.composer import test_splice_transform_tool as splice
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.composer.test_planner_authoring_aids import _profile_view
from tests.unit.web.composer.tool_contracts import test_contracts as read
from tests.unit.web.composer.tool_contracts import test_edits as edit
from tests.unit.web.composer.tool_contracts.test_contracts import Row
from tests.unit.web.composer.tool_dictionary import approval_cases as approval
from tests.unit.web.composer.tool_dictionary import blocks, drafts, metadata_cases, session_store, web_cases
from tests.unit.web.composer.tool_dictionary import mcp_cases as mcp
from tests.unit.web.composer.tool_dictionary import observations as obs
from tests.unit.web.composer.tool_dictionary import reference_cases as direct
from tests.unit.web.composer.tool_dictionary import reference_sentences as language
from tests.unit.web.sessions import test_routes as routes
from tests.unit.web.sessions.routes.composer import test_decision_cards_follow_the_draft as cards
from tests.unit.web.sessions.routes.composer import test_model_recovery_decisions as recovery
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import _message
from tests.unit.web.sessions.routes.composer.test_decisions_stay_known_to_the_session import _gate_session, _waits_for

live = edit.live
SOURCE, NODE, OUTPUT = "patch_source_options", "patch_node_options", "patch_output_options"
SPLICE, TEXT, RESTORE = "splice_transform", "change_substring", "restore_parked_graph"
STARTS = {SOURCE: ["named"], NODE: ["step", "prompt"], OUTPUT: ["sink"], SPLICE: ["drawn", "bare"], TEXT: ["inline"]}
# Script order and totals after the user message (requests, chat, ledger, refusals, schema checks).
PATCH = (("extra", "unknown", "edit"), (4, 20, 4, 2, 5))
PLAN: dict[str, tuple[tuple[str, ...], tuple[int, ...]]] = {
    **dict.fromkeys(("named", "step", "sink"), PATCH),
    "unbound": (("bare_path",), (2, 8, 2, 1, 2)),
    "prompt": (("parts", "edit"), (3, 14, 3, 1, 4)),
    "inline": (("revision", "hash", "same", "edit"), (5, 26, 5, 2, 8)),
    **dict.fromkeys(("drawn", "bare"), (("distinct", "edit", "repeat"), (4, 20, 4, 1, 6))),
    "staged_splice": (("distinct", "edit"), (3, 14, 3, 1, 4)),
    "incomplete": (("parts", "edit"), (5, 22, 5, 1, 4)),
}
STEP = "code_themes"
TARGET = {"kind": "node_option", "node_id": STEP, "option": "prompt_template"}
INSPECT = "inspect_prompt_targets"
ORIGINAL = "Classify the current row."
STRUCTURED = "Ω Classify support categories for {{ row.text }}. Audience: new users"
SYSTEM = "Classify the row using the requested categories."
DISPLAY = f"System prompt:\n{SYSTEM}\n\nPrompt template:\n"
FINAL = "Évaluer the current row."
REPLACEMENT = "Explain {{ row.text }} in French."
OBSERVED = {"schema": {"mode": "observed"}}
POLICY = {"mode": "write", "collision_policy": "auto_increment"}
SID = UUID(int=1, version=4)
FIXTURE_REVIEW = str(UUID(int=13, version=4))
INPUT = f"blobs/{SID}/input.csv"
DEST = f"outputs/{SID}"
ADDED = {"id": "inserted", "options": OBSERVED, "on_error": "discard", "plugin": "passthrough", "description": "Keep rows."}
INSERT: Row = {"predecessor_id": "before", "successor_id": "after", "node": ADDED}
EDITS: Row = {
    "named": {"source_name": "orders", "patch": {"encoding": "latin-1", "delimiter": None}},
    "step": {"node_id": "before", "patch": OBSERVED},
    "sink": {"sink_name": "result", "patch": {"collision_policy": "fail_if_exists", "delimiter": None}},
    "prompt": {"node_id": STEP, "patch": {"prompt_template": REPLACEMENT, "prompt_template_parts": None}},
}
SCHEMA_ERROR = {
    n: f"'{n} arguments' must be object conforming to Patch{kind}OptionsArgumentsModel, got invalid_schema"
    for n, kind in ((SOURCE, "Source"), (NODE, "Node"), (OUTPUT, "Output"))
}
FIELDS = {SOURCE: EDITS["named"], NODE: EDITS["step"], OUTPUT: EDITS["sink"], SPLICE: INSERT}
BRIDGE = "before-after__splice__inserted"
REVIEWS = ("inline", "prompt", "incomplete")
OK = ("same", "edit", "repeat")
NO_CHANGE = "The pipeline is unchanged; no proposal was submitted for approval."
RECORDED_BINDING = {"path": "<input>", "blob_ref": "<upload>"}


def draft(start: str, *, web: bool = False, edited: bool = False, profiled: bool = False, binding: Row | None = None) -> CompositionState:
    version = 2 if edited else 1
    if start in REVIEWS:
        state = prompts._approved_state() if start == "inline" else drafts.complete()
        source = replace(state.sources["source"], options=dict(OBSERVED, path=INPUT))
        output = replace(state.outputs[0], options=dict(OBSERVED, **POLICY, path=f"{DEST}/main.csv"))
        node = state.nodes[0]
        options = deep_thaw(node.options)
        prompt, model, *terms = options["interpretation_requirements"]
        old = ORIGINAL if start == "inline" else STRUCTURED
        assert options["prompt_template"] == old and options["system_prompt"] == SYSTEM
        assert prompt["id"] == f"prompt_template_review:{STEP}" and prompt["kind"] == "llm_prompt_template"
        assert prompt["accepted_value"] == prompt["draft"] == DISPLAY + old
        assert model["id"] == f"model_choice_review:{STEP}" and model["kind"] == "llm_model_choice"
        assert model["accepted_value"] == options["model"] == "openai/gpt-4o"
        assert all(r["status"] == "resolved" and r["event_id"] for r in (prompt, model, *terms))
        definitions = [] if start == "inline" else [("category", "support categories"), ("audience", "new users")]
        assert [(r["id"], r["accepted_value"]) for r in terms] == definitions
        if start == "prompt":
            terms[1]["event_id"] = FIXTURE_REVIEW
        if edited:
            text = FINAL if start == "inline" else REPLACEMENT
            prompt.update(status="pending", draft=DISPLAY + text, event_id=None, accepted_value=None, resolved_prompt_template_hash=None)
            options.update(prompt_template=text, interpretation_requirements=[prompt, model])
            if web:
                options["interpretation_requirements"].append(drafts.shield_review(STEP, available=False))
            del options["approved_prompt_artifact_hash"]
            if start != "inline":
                del options["prompt_template_parts"]
        if profiled:
            for field in ("model", "provider", "api_key"):
                del options[field]
            options["profile"] = "sonnet"
            options["interpretation_requirements"].remove(model)
        return replace(
            state,
            sources={"source": source},
            nodes=(replace(node, options=options),),
            outputs=() if start == "incomplete" else (output,),
            version=version,
        )
    state = splice._state()
    first, last = state.nodes
    feed, link, send = state.edges
    file = binding if binding is not None else {"path": INPUT}
    sources = {"source": replace(state.sources["source"], options=dict(OBSERVED, **file))}
    sink = replace(state.outputs[0], options=dict(OBSERVED, **POLICY, path=f"{DEST}/out.jsonl", format="jsonl"))
    outputs: tuple[OutputSpec, ...] = (sink,)
    if start in ("named", "unbound"):
        orders = replace(sources["source"], on_success="other", options=dict(OBSERVED, **file, delimiter="|", encoding="utf-8"))
        sources["orders"] = replace(orders, options=dict(OBSERVED, **file, encoding="latin-1")) if edited else orders
        sources["adjustments"] = replace(orders, on_success="returns")
        outputs += tuple(replace(sink, name=name, options=dict(sink.options, path=f"{DEST}/{name}.jsonl")) for name in ("other", "returns"))
    if start == "sink":
        policy = {"mode": "write", "collision_policy": "fail_if_exists"} if edited else dict(POLICY, delimiter="|")
        main = replace(sink, plugin="csv", options=dict(OBSERVED, **policy, path=f"{DEST}/rows.csv"))
        outputs = (main, replace(sink, name="errors"))
        last = replace(last, on_error="errors")
    schema = {"schema": {"mode": "flexible", "fields": ["order: str"]}} if start == "step" and not edited else OBSERVED
    first = replace(first, description="Keep original columns.", options=dict(schema, required_input_fields=[]))
    link = replace(link, label="Rows to check")
    nodes: tuple[NodeSpec, ...] = (first, last)
    edges: tuple[EdgeSpec, ...] = (feed, link, send) if start == "drawn" else ()
    if start in ("drawn", "bare") and edited:
        inserted = replace(splice._node("inserted", input_name="middle", output_name="inserted_out"), description="Keep rows.")
        nodes = (first, inserted, replace(last, input="inserted_out"))
        if edges:
            edges = (feed, replace(link, to_node="inserted"), EdgeSpec(BRIDGE, "inserted", "after", "on_success", None), send)
    return replace(state, sources=sources, nodes=nodes, outputs=outputs, edges=edges, version=version)


def measure(text: str) -> Row:
    return {"target": TARGET, "length_chars": len(text), "size_bytes": len(text.encode()), "sha256": sha256(text.encode()).hexdigest()}


SYSTEM_TARGET = dict(measure(SYSTEM), target=dict(TARGET, option="system_prompt"))


def inspect(state: CompositionState, revision: str, view: Any) -> Row:
    result = execute_tool(INSPECT, {"node_id": STEP}, state, view, current_state_id=revision, plugin_snapshot=view.snapshot)
    assert result.success and result.updated_state == state
    data = result.to_dict()["data"]
    assert isinstance(data, dict) and data["state_id"] == revision
    return data


def calls(start: str, inspection: Row | None = None, *, stage: bool = False) -> Row:
    if start == "unbound":
        return {"bare_path": EDITS["named"]}
    if start == "inline":
        assert inspection and inspection["targets"] == [measure(ORIGINAL), SYSTEM_TARGET]
        base = {"target": TARGET, "expected_state_id": inspection["state_id"], "expected_sha256": measure(ORIGINAL)["sha256"]}
        change = {"old": "Classify", "replacement": "Assess", "replace_all": False}
        good = dict(base, edits=[change, {"old": "Assess", "replacement": "Évaluer", "replace_all": False}])
        return {
            "revision": dict(good, expected_state_id="elsewhere"),
            "hash": dict(good, expected_sha256=measure("Classify the other row.")["sha256"]),
            "same": dict(base, edits=[dict(change, replacement="Classify")]),
            "edit": good,
        }
    if start in ("drawn", "bare"):
        return {"distinct": dict(INSERT, successor_id="before"), "edit": INSERT} | ({} if stage else {"repeat": INSERT})
    if start in ("prompt", "incomplete"):
        return {"parts": {"node_id": STEP, "patch": {"prompt_template": REPLACEMENT}}, "edit": EDITS["prompt"]}
    good = EDITS[start]
    return {"extra": dict(good, extra=True), "unknown": good | dict.fromkeys(good.keys() - {"patch"}, "absent"), "edit": good}


def errors(start: str, key: str) -> list[Row]:
    findings = []
    if key == "bare_path":
        msg = (
            "Source file path options (path or file) cannot be used in Composer. Use set_source_from_blob; "
            "upload the file first if it is not already in this session's files."
        )
        findings.append(dict(edit.finding("rejected_mutation", msg, "source_path_policy_invalid"), rejected_component="source:orders"))
    if key == "unknown":
        kind = {"named": "source", "step": "node", "sink": "output"}[start]
        msg = "No source named 'absent' configured to patch." if start == "named" else f"{kind.title()} 'absent' not found."
        findings.append(dict(edit.finding("rejected_mutation", msg, kind + "_not_found"), rejected_component=f"{kind}:absent"))
    if key == "distinct":
        msg = "Splice predecessor, successor, and inserted node IDs must be distinct."
        findings.append(edit.finding("rejected_mutation", msg, "splice_ids_not_distinct"))
    if key in ("revision", "hash"):
        findings.append(edit.finding("rejected_mutation", "Text changed since inspection; inspect it and retry.", "target_changed"))
    if key == "parts":
        message = (
            "Node 'code_themes' has a structured prompt, and this call sends different prompt_template text without "
            "prompt_template_parts. Nothing was changed. If you are NOT replacing this prompt (for example the node was "
            "re-sent while changing something else), make the other change with a narrower tool that leaves this node "
            "alone, or send the node whole and unedited if get_pipeline_state(component='set_pipeline_arguments') returns "
            "it. To keep the term, edit the text in prompt_template_parts and preserve its interpretation_ref entries. "
            "Only to REPLACE the whole prompt with new text, send prompt_template together with "
            "prompt_template_parts: null; the old prompt's term reviews are removed and the new text gets a review card."
        )
        issue = edit.finding("rejected_mutation", message, "prompt_template_parts_required")
        findings.append(dict(issue, rejected_component="node:code_themes"))
    if start == "incomplete":
        findings.extend(edit.finding(c, msg, code or "") for c, msg, _, code in drafts.findings(draft(start).to_dict()).errors)
    return findings


def answer(n: str, start: str, key: str, wire: Row, *, web: bool = False, stage: bool = False) -> None:
    assert wire["success"] is (key in OK)
    if key == "extra":
        message = f"Tool '{n}' arguments do not match the declared schema."
        assert wire == replace(metadata_cases.REFUSALS["extra"], error=message, repair=None).body()
        return
    applied = key in ("edit", "repeat") and not stage
    binding = RECORDED_BINDING if web and start == "named" else None
    state = draft(start, edited=applied, web=web, profiled=stage, binding=binding)
    assert wire["version"] == state.version
    found = errors(start, key)
    assert wire["validation"]["errors"] == found and wire["validation"]["is_valid"] is (not found)
    warnings = drafts.findings(state.to_dict()).warnings if start in REVIEWS else ()
    advisory = [edit.finding(c, msg) for c, msg, _, _ in warnings]
    card = web and applied and start in REVIEWS
    assert wire["validation"]["warnings"] == ([] if card else advisory)
    ids = {SOURCE: ["source:orders"], NODE: ["before" if start == "step" else STEP], OUTPUT: ["result"], TEXT: [STEP]}
    affected = ids.get(n, ["before", "inserted", "after"]) if applied else []
    assert wire["affected_nodes"] == affected
    if not applied and (key != "same" or stage):
        assert "validation_delta" not in wire and "applied_component" not in wire
        if key not in OK:
            assert "data" not in wire
        if key != "same":
            return
        assert wire["post_call_hints"] == [NO_CHANGE]
    else:
        assert wire["validation_delta"] == {
            "new_errors": [],
            "resolved_errors": [],
            "new_warnings": [],
            "resolved_warnings": advisory if card else [],
        }
    if n == TEXT:
        assert "applied_component" not in wire
        assert wire["data"] == dict(measure(FINAL if applied else ORIGINAL), changed=applied, replacement_count=2 if applied else 1)
        return
    echo = edit.echo(state, affected)
    if start in REVIEWS:
        assert wire["data"] == {"superseded_review_ids": ["category", "audience"]}
        options = echo["nodes"][0]["options"]
        options["interpretation_requirements"] = [
            {k: row[k] for k in ("kind", "user_term", "draft")} for row in options["interpretation_requirements"]
        ]
    elif n == SPLICE:
        data: Row = {
            "predecessor_id": "before",
            "successor_id": "after",
            "inserted_node_id": "inserted",
            "derived_connection": "inserted_out",
            "already_applied": key == "repeat",
        }
        if start == "drawn" and key == "edit":
            data.update(replaced_edge_id="before-after", new_edge_id=BRIDGE)
        assert wire["data"] == data
    else:
        assert "data" not in wire
    if n == SOURCE and web:
        assert "post_call_hints" not in wire
    assert wire["applied_component"] == echo


async def approve(s: Any, n: str, start: str, args: Row, wire: Row, proposal_id: str, before: Any, expected: CompositionState) -> Any:
    with s.sessions._engine.connect() as c:
        row = c.execute(select(models.composition_proposals_table)).one()
        events = models.proposal_events_table
        preference, made = c.execute(select(events).order_by(events.c.created_at)).all()
        assert preference.event_type == "trust_mode.changed" and preference.proposal_id is None
    assert (row.id, row.tool_name, row.status, row.base_state_id) == (proposal_id, n, "pending", s.base.head)
    assert row.arguments_json == args and row.tool_arguments_hash == sha256(obs._json(args).encode()).hexdigest()
    assert made.proposal_id == row.id and made.event_type == "proposal.created"
    paths: list[list[str | int]] = [[field] for field in args]
    if n == SPLICE:
        paths.extend(["node", field] for field in ("id", "options", "on_error", "plugin", "description"))
    if n == TEXT:
        paths = [["target"], ["target", "kind"], ["target", "node_id"], ["target", "option"]]
        paths.extend([field] for field in ("expected_sha256", "expected_state_id", "edits"))
        paths.extend(["edits", i, field] for i in (0, 1) for field in ("old", "replacement", "replace_all"))
    bound = sha256(obs._json({"values": args, "supplied_paths": paths}).encode()).hexdigest()
    assert json.loads(made.payload["admission"]["canonical"])["arguments_hash"] == bound
    summary = {
        SOURCE: 'Update options for source "orders".',
        NODE: f'Update options for node "{args.get("node_id")}".',
        OUTPUT: 'Update options for output "result".',
        SPLICE: "Apply composer tool splice_transform.",
        TEXT: 'Edit prompt text on node "code_themes" — 2 exact edits.',
    }[n]
    detail = [
        'Node "inserted" is added: node_type "transform", plugin "passthrough", input "middle", on_success "inserted_out", '
        'on_error "discard", description "Keep rows.", other settings hidden.',
        'Node "after", input: "middle" becomes "inserted_out".',
    ]
    if start == "drawn":
        detail.extend(
            [
                'Edge "before-after" labelled "Rows to check" from "before" to "after" is removed.',
                'Edge "before-after" labelled "Rows to check" from "before" to "inserted" is added.',
                f'Edge "{BRIDGE}" from "inserted" to "after" is added.',
            ]
        )
    message = (
        "The proposal is recorded and awaits human approval; it has not been applied. This result's "
        "validation describes the unchanged current pipeline and does not validate the proposed change. "
        "Send no further pipeline changes until the user accepts or rejects this proposal."
    )
    reply = await s.client.post(f"/api/sessions/{s.sid}/proposals/{row.id}/accept", json={})
    assert reply.status_code == 200, reply.text
    after = await edit.picture(s)
    writes = {"session_operation_fences": 0, "composition_states": 1, "composition_proposals": 0, "proposal_events": 1, "approvals": 0}
    writes["sessions.current_state_id"] = 0
    edit.assert_published_edit(s, before, after)
    if start in REVIEWS:
        writes.update(interpretation_events=2, prompt_review_snapshots=1)
    assert edit.changes(before, after) == writes and before[2] == after[2]
    with s.sessions._engine.connect() as c:
        final = c.execute(select(models.composition_proposals_table)).one()
        event = c.execute(select(events).where(events.c.event_type == "proposal.accepted")).one()
    assert reply.json()["committed_state_id"] == str((await s.sessions.get_current_state(s.sid)).id) == final.committed_state_id
    assert after[1].sessions[str(s.sid)]["current_state_id"] == final.committed_state_id
    assert (event.proposal_id, event.id, event.actor) == (row.id, reply.json()["audit_event_id"], "user:alice")
    assert json.loads(event.payload["admission"]["canonical"])["arguments_hash"] == bound
    changes = {
        "status": "committed",
        "committed_state_id": final.committed_state_id,
        "audit_event_id": event.id,
        "updated_at": final.updated_at,
    }
    assert final._asdict() == row._asdict() | changes
    edit.same_draft(after[0], expected)
    assert row.summary.splitlines() == ([summary, *detail] if n == SPLICE else [summary])
    assert wire["data"] == {"status": "APPROVAL_REQUIRED", "proposal_id": row.id, "tool_name": n, "summary": summary, "message": message}
    return after


async def web(s: Any, n: str, start: str, path: str, view: Any, patch: pytest.MonkeyPatch) -> list[Row]:
    stage = path.startswith("stage")
    binding = None
    if start == "named":
        with s.sessions._engine.connect() as c:
            files = models.blobs_table
            blob = c.execute(select(files).where(files.c.session_id == str(s.sid), files.c.filename == "input.csv")).one()
        binding = {"path": blob.storage_path, "blob_ref": blob.id}
    original = draft(start, profiled=stage, binding=binding)
    changed = draft(start, edited=True, web=True, profiled=stage, binding=binding)
    edit.same_draft(s.draft, original)
    keys, totals = PLAN["staged_splice" if stage and n == SPLICE else start]
    sends = calls(start, inspect(s.draft, s.base.head, view) if n == TEXT else None, stage=stage)
    assert tuple(sends) == keys
    if stage and start in REVIEWS:
        app = s.client._transport.app.state
        profile, snapshot = _profile_view(s.root)
        app.catalog_service = profile._full
        app.operator_profile_registry = profile._profiles
        app.plugin_snapshot_factory = StaticPluginSnapshotFactory(snapshot)
        composer = ComposerServiceImpl(
            app.catalog_service,
            s.composer._settings,
            sessions_service=s.sessions,
            plugin_snapshot_factory=app.plugin_snapshot_factory.for_user_id,
            operator_profile_registry=app.operator_profile_registry,
        )
        s = replace(s, composer=composer)
    if not stage:
        await s.sessions.update_composer_preferences(s.sid, trust_mode="auto_commit", density_default="high", actor="alice")
    reviews = models.interpretation_events_table
    with s.sessions._engine.begin() as c:
        c.execute(reviews.delete().where(reviews.c.id == FIXTURE_REVIEW, reviews.c.choice == "pending"))
    if binding is None:
        (s.root / INPUT).write_text("order,text\n3,hello\n", encoding="utf-8")
    (s.root / DEST).mkdir(parents=True, exist_ok=True)
    requests: list[Any] = []
    snapshots: list[Any] = []

    async def reply(**kw: Any) -> Any:
        i = len(requests)
        requests.append(kw["messages"])
        snapshots.append(await edit.picture(s))
        return _tool_batch_response((keys[i], n, sends[keys[i]])) if i < len(keys) else _make_llm_response(content="Done.")

    patch.setattr("litellm.acompletion", reply)
    patch.setattr(s.composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    patch.setattr(s.composer, "_session_engine", s.sessions._engine)
    checks = read.admission(patch)
    async with acquire_compose_context(s.sessions, s.sid) as ctx:
        msg = await s.sessions.add_message(s.sid, "user", "Edit it.", writer_principal="route_user_message", session_operation_context=ctx)
        origin = {"session_id": str(s.sid), "current_state_id": s.base.head, "user_id": "alice", "user_message_id": str(msg.id)}
        with obs.made(_DispatchOutcome) as batches:
            result = await s.composer.compose(msg.content, [], s.draft, session_operation_context=ctx, **origin)
        final = await edit.picture(s)
    edit.same_draft(result.state, changed if not stage and "edit" in keys else original)
    edit.same_draft(final[0], result.state)
    counts = edit.changes(snapshots[0], final)
    assert (
        len(requests),
        counts["chat_messages.added"],
        counts["token_usage_ledger.added"],
        counts["composition_rejection_events"],
        len(checks[n]),
    ) == totals
    assert checks[n] == [a for k, a in sends.items() for _ in range(1 if k == "extra" else 2)]
    messages = await s.sessions.get_messages(s.sid, limit=None)
    rows = [r for r in messages if r.role == "audit" and r.tool_calls and r.tool_calls[0]["_kind"] == "composer_diagnostic_evidence"]
    evidence = [ComposerDiagnosticEvidence.from_envelope(r.tool_calls[0], expected_session_id=str(s.sid)) for r in rows]
    saved = [item for item in evidence if item.status != "provider_request"]
    assert tuple(item.tool_call_id for item in saved) == tuple(inv.tool_call_id for inv in result.tool_invocations) == keys
    steps: list[Row] = []
    for i, (key, batch) in enumerate(zip(keys, batches, strict=True)):
        item, args = saved[i], sends[key]
        before, after = snapshots[i], snapshots[i + 1]
        assert isinstance(batch, _DispatchOutcome)
        (inv,) = batch.private_invocations
        waiting = stage and key == "edit"
        prior = changed if key == "repeat" else original
        wanted = changed if key in ("edit", "repeat") and not stage else original
        edit.same_draft(before[0], prior)
        edit.same_draft(after[0], wanted)
        edit.same_draft(batch.state, wanted)
        assert inv.tool_call_id == key and item.tool_name == inv.tool_name == n
        assert item.arguments.content and json.loads(item.arguments.content) == args
        status = "success" if key in OK else "arg_error" if key == "extra" else "failed"
        assert item.status == status and inv.version_before == prior.version
        assert inv.version_after == (None if key == "extra" else wanted.version)
        assert (inv.staged_proposal_id is not None) == waiting
        wire = json.loads(web_cases._feedback(requests[i + 1], key)[0].text)
        receipt = read.receipt(inv)
        assert receipt and item.result.content == inv.result_canonical and item.result.retained_sha256 == inv.result_hash
        assert receipt | {"result": None} == {
            "args": args,
            "status": status,
            "strict": False if path.endswith("strict") else None,
            "conform": key != "extra",
            "hit": False,
            "result": None,
        }
        recorded = receipt["result"]
        if stage and key == "same":
            assert recorded["post_call_hints"] == [{"text": NO_CHANGE, "requires_tools": []}]
            recorded = recorded | {"post_call_hints": [NO_CHANGE]}
        if binding is not None and key == "edit" and not stage:
            for response in (wire, recorded):
                source = response["applied_component"]["sources"]["orders"]
                assert source["blob_id"] == binding["blob_ref"]
                source["blob_id"] = RECORDED_BINDING["blob_ref"]
        answers = [wire, recorded]
        writes = {
            "chat_messages.added": 6,
            "token_usage_ledger.added": 1,
            "sessions.updated_at": 0,
            "quota_provider_attempts.reserved_or_settled": 1,
        }
        if key not in OK:
            writes["composition_rejection_events"] = 1
            table = models.composition_rejection_events_table
            with s.sessions._engine.connect() as c:
                rejection = c.execute(select(table).where(table.c.tool_call_id == key)).one()
            assert (rejection.tool_name, rejection.composition_state_id) == (n, s.base.head)
            payload = json.loads(rejection.planner_payload)
            if key == "extra":
                assert (rejection.error_code, rejection.message) == ("ToolArgumentError", SCHEMA_ERROR[n])
                assert payload == {"error_class": "ToolArgumentError", "error_message": SCHEMA_ERROR[n]}
            else:
                error = errors(start, key)[0]
                assert (rejection.error_code, rejection.message) == (error["error_code"], error["message"])
                answers.append(payload)
        for value in answers:
            answer(n, start, key, value, web=True, stage=stage)
        assert all(value == wire for value in answers)
        if waiting:
            writes.update(composition_proposals=1, proposal_events=1)
        elif key == "edit":
            edit.assert_published_edit(s, before, after)
            writes["composition_states"] = 1
            writes["sessions.current_state_id"] = 0
            if start != "incomplete":
                writes["approvals"] = 0
        assert edit.changes(before, after) == writes
        step = {"case": key, "arguments": args, "answer": wire, "receipt": receipt, "changes": writes}
        steps.append(dict(step, before=before[0].to_dict(), after=after[0].to_dict()))
    tail = {
        "chat_messages.added": 10 if start == "incomplete" else 2,
        "token_usage_ledger.added": 3 if start == "incomplete" else 1,
        "sessions.updated_at": 0,
        "quota_provider_attempts.reserved_or_settled": 2 if start == "incomplete" else 0,
    }
    if start in REVIEWS and not stage:
        tail.update(interpretation_events=2, prompt_review_snapshots=1)
    assert edit.changes(snapshots[len(keys)], final) == tail
    if stage:
        final = await approve(s, n, start, sends["edit"], wire, str(inv.staged_proposal_id), final, changed)
    for table_name in ("composition_states", "proposal_events", "composition_rejection_events", "interpretation_events"):
        for snap in snapshots:
            assert snap[1].contents[table_name] <= final[1].contents[table_name]
    head = await s.sessions.get_current_state(s.sid)
    with s.sessions._engine.connect() as c:
        assert c.execute(select(models.approvals_table.c.decision)).scalar_one() == ("superseded" if "edit" in keys else None)
        if start in REVIEWS:
            review, shield = c.execute(select(reviews).where(reviews.c.choice == "pending").order_by(reviews.c.kind)).all()
            assert (shield.kind, shield.affected_node_id, shield.composition_state_id) == ("pipeline_decision", STEP, str(head.id))
            assert shield.user_term == "prompt_injection_shield_recommendation"
            assert shield.llm_draft == drafts.shield_review(STEP, available=False)["draft"]
            assert review.choice == "pending" and review.affected_node_id == STEP and review.kind == "llm_prompt_template"
            assert review.composition_state_id == str(head.id) and review.llm_draft == DISPLAY + (FINAL if n == TEXT else REPLACEMENT)
    if n == TEXT:
        assert str(head.id) != s.base.head and inspect(final[0], str(head.id), view)["targets"] == [measure(FINAL), SYSTEM_TARGET]
    if binding is not None:
        for step in steps:
            for side in ("before", "after"):
                for source in step[side]["sources"].values():
                    source["options"].update(RECORDED_BINDING)
    return steps


def python(n: str, start: str, path: str, view: Any) -> Row:
    state = draft(start)
    ctx = ToolContext(catalog=view, plugin_snapshot=view.snapshot, current_state_id="read")
    out = {}
    sends = calls(start, inspect(state, "read", view) if n == TEXT else None)
    assert tuple(sends) == PLAN[start][0]
    for key, args in sends.items():
        capture = open_call(n, state, ctx)
        run = partial(
            execute_tool,
            n,
            args,
            state,
            view,
            admission=capture,
            plugin_snapshot=view.snapshot,
            current_state_id="read",
            validate_arguments=path != "default",
            raise_schema_argument_errors=path in ("schema-raising", "audited"),
        )
        try:
            if path == "audited":
                result, inv = direct._audited(n, args, key, state.version, capture, run)
                assert inv.tool_name == n and json.loads(inv.arguments_canonical) == args
            else:
                result = run()
        except ToolArgumentError as exc:
            result = exc
        bound = capture.admitted_arguments
        assert (deep_thaw(bound.values) if bound else None) == (None if key == "extra" else args)
        if key == "extra" and path != "schema-returning":
            assert type(result) is ToolArgumentError and result.safe_message == SCHEMA_ERROR[n]
            assert result.code == "schema_validation" and [(e.loc, e.code.value) for e in result.schema_violations] == [((), "unexpected")]
            continue
        assert not isinstance(result, ToolArgumentError)
        state = result.updated_state
        edit.same_draft(state, draft(start, edited=key in ("edit", "repeat")))
        wire: Row = dict(result.to_dict())
        if key == "extra":
            assert wire["success"] is False and wire["version"] == 1 and wire["affected_nodes"] == []
            wire = wire["data"]
        out[key] = wire
    return out


async def sdk(n: str, start: str, root: Path, view: Any) -> Row:
    manager = SessionManager(root)
    manager.save(mcp._SESSION, draft(start))
    instance = server.create_server(
        view._full, root, runtime_preflight=None, runtime_preflight_settings_hash=None, mcp_root_authority=McpConfiguredRootAuthority(root)
    )
    out = {}
    async with mcp._client(instance) as ask:

        async def call(name: str, args: Row, failed: bool = False) -> Any:
            result = mcp._result(await ask("tools/call", {"name": name, "arguments": args}))
            assert result.isError is failed
            (block,) = result.content
            assert block.type == "text"
            return json.loads(block.text)

        await mcp._load(ask)
        inspection = (await call(INSPECT, {"node_id": STEP}))["data"] if n == TEXT else None
        sends = calls(start, inspection)
        assert tuple(sends) == PLAN[start][0]
        for key, args in sends.items():
            wire = await call(n, args, key not in OK)
            if key != "extra":
                edit.same_draft(CompositionState.from_dict(wire.pop("state")), draft(start, edited=key in ("edit", "repeat")))
            out[key] = wire
        if n == TEXT:
            later = (await call(INSPECT, {"node_id": STEP}))["data"]
            assert inspection and later["state_id"] != inspection["state_id"] and later["targets"] == [measure(FINAL), SYSTEM_TARGET]
            refused = await call(n, dict(sends["edit"], expected_sha256=measure(FINAL)["sha256"]), True)
            edit.same_draft(CompositionState.from_dict(refused["state"]), draft(start, edited=True))
            assert refused["validation"]["errors"] == errors(start, "revision")
        await mcp._save(ask)
    edit.same_draft(manager.checkout(mcp._SESSION).state, draft(start, edited=True))
    actions = [INSPECT, n, n, n, n, INSPECT, n] if n == TEXT else [n, n] if start == "prompt" else [n, n, n]
    assert mcp._recorded_tools(root) == ["load_session", *actions, "save_session"]
    return out


def teaching(n: str, registry: Any) -> list[list[str]]:
    assert n in registry.web_none and n in registry.web_strict
    if n == RESTORE:
        assert n in registry.planner_none and n in registry.planner_strict and n not in registry.proposal and n not in registry.mcp
        (plain,) = [t["function"] for t in recovery_tool_definitions(ToolContractDialect.NONE) if t["function"]["name"] == n]
        assert {"type": "function", "function": dict(plain, strict=True)} in recovery_tool_definitions(ToolContractDialect.OPENAI_STRICT)
        schema = plain["parameters"]
        texts = list(language.sentences(plain["description"]))
        texts.extend(" ".join(p.split()) for p in build_system_prompt(None).split("\n\n") if n in p or "restore requires" in p)
    else:
        assert n in registry.proposal and n in registry.mcp
        schema = _dispatch._closed_root_schema(n)
        (offer,) = [t["function"] for t in wire_tool_definitions(ToolContractDialect.OPENAI_STRICT) if t["function"]["name"] == n]
        assert offer["strict"] is False and offer["parameters"] == schema
        texts = edit.teaching(n, registry)
    props = schema["properties"]
    fields = {RESTORE: ("park_id", "message"), TEXT: ("target", "expected_sha256", "expected_state_id", "edits")}
    assert schema["additionalProperties"] is False and set(props) == set((FIELDS | fields)[n])
    assert set(schema["required"]) == ({"patch"} if n == SOURCE else set(props))
    proofs = {}
    if n in (SOURCE, NODE, OUTPUT):
        proofs["Overwrite named keys." if n == NODE else "Keys in the patch overwrite existing keys."] = (
            "Named value replaced on one component"
        )
        if n != NODE:
            proofs["Keys set to null are deleted."] = "Delimiter absent"
            proofs["Missing keys are unchanged."] = "Path and schema retained"
        else:
            proofs["Apply a shallow merge-patch to a node's options."] = "Schema replaced whole, required_input_fields retained"
        if n == SOURCE:
            texts.extend(" ".join(p.split()) for p in build_system_prompt(None).split("\n\n") if "equivalent source-binding patch" in p)
    if n == TEXT:
        edits = props["edits"]
        assert (edits["minItems"], edits["maxItems"]) == (1, 32)
        texts.extend(language.sentences(edits["items"]["properties"]["old"]["description"]))
        proofs["Edit one LLM prompt."] = "System text unchanged after both replacements"
        proofs["One to 32 exact substring replacements, applied in order to this one target."] = "Schema bounds and dependent second edit"
        proofs[
            "Applied `target` names the text, `changed` reports whether it differs, `replacement_count` counts replacements, "
            "`length_chars` and `size_bytes` measure the result, and `sha256` hashes it."
        ] = "Both texts measured independently"
    if n == SPLICE:
        proofs["Insert one transform between a predecessor and successor on an existing direct linear on_success path."] = "Both links"
        proofs[
            "Returns `inserted_node_id`, `predecessor_id`, `successor_id`, `derived_connection` (the inserted node's on_success), "
            "plus `replaced_edge_id` and `new_edge_id` only when visual edges were split; repeating an identical splice returns "
            "`already_applied`: true with the node ids but no edge ids, instead of failing."
        ] = "Drawn and bare insertion, edited graph and replay receipts"
    assert proofs.keys() <= set(texts)
    known = (
        "equivalent source-binding patch",
        "matching questions and answers",
        "selected bookmark",
        "on_success carried over",
        "must leave the whole pipeline",
        "If it is refused, use",
        "Top-level keys",
        "Each old substring",
        "committed revision ID",
        "review reopens",
        "reopens the prompt",
        "fresh review",
        "own review card",
    )
    labels = {text: ["test_variations" if "omit on_error" in text else "test_option", proof] for text, proof in proofs.items()}
    if n == RESTORE:
        labels["Restoring a draft closes a pending pipeline proposal without approval."] = ["test_restore", "Reply, notice and decision"]
    if n == NODE:
        labels["Null normally deletes a key, but resending unchanged prompt text keeps its parts."] = [
            "test_variations",
            "The stored parts survive a null patch with identical text",
        ]
    if n == SPLICE:
        labels["A new insertion must fix any earlier errors and leave the whole pipeline valid, or nothing changes."] = [
            "test_variations",
            "The missing output prevents a new insertion and leaves the draft intact",
        ]
        for sentence in (
            "Only an identical repeat may omit on_error.",
            "To change the description, repeat the splice with the existing on_error value.",
            "A repeat must also leave the whole pipeline valid.",
            "A changed description updates only that text.",
        ):
            labels[sentence] = ["test_variations", "Repeat with a changed description, a missing output or an omitted error route"]
    if n == SOURCE:
        labels["Source root name to patch."] = ["approve", "The approval names orders among three sources"]
    for text in texts:
        if n == NODE and text == "Changed prompt context reopens prompt review on a fresh card.":
            labels[text] = ["open", "test_changed_approved_prompt_is_accepted_and_requires_fresh_review covers the pending case only"]
        elif any(part in text for part in known):
            labels[text] = ["known", "qualification needed"]
    return [[text, *labels.get(text, ["open", "recorded only"])] for text in dict.fromkeys(texts)]


def record(n: str, variants: list[Row], registry: Any, root: Path) -> None:
    folded, shared = blocks.fold(variants)
    candidate = {"teaching": read.reviewed(n, teaching(n, registry)), "web": {"variants": folded, "blocks": shared}}
    file = read.HERE / f"{n}.json"
    if not file.exists() or obs._json(edit.document(n)) != obs._json(candidate):
        path = root / file.name
        path.write_text(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")) + "\n")
        pytest.fail(f"Review changed recording at {path}")


async def named_upload(root: Path, engine: Engine, sid: UUID) -> CompositionState:
    blob = await upload_source(engine, root, sid, b"order,text\n3,hello\n")
    return draft("named", binding={"path": blob.storage_path, "blob_ref": str(blob.id)})


@pytest.mark.asyncio
@pytest.mark.parametrize("n", STARTS)
@pytest.mark.parametrize("path", [*edit.PROVIDERS, *edit.DIRECT, "mcp"])
async def test_option(n: str, path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: Any) -> None:
    registry, view = live
    monkeypatch.setattr(routes, "create_catalog_service", lambda: view._full)
    variants = []
    for index, start in enumerate(STARTS[n]):
        root = tmp_path / start
        keys = PLAN[start][0]
        if path in edit.DIRECT:
            replies = python(n, start, path, view)
            selected = tuple(k for k in keys if k != "extra" or path == "schema-returning")
        elif path == "mcp":
            replies = await sdk(n, start, root, view)
            selected = keys
        else:
            dialect = ToolContractDialect.OPENAI_STRICT if path.endswith("strict") else ToolContractDialect.NONE
            stage = path.startswith("stage")
            seed = partial(named_upload, root) if start == "named" else draft(start, profiled=stage)
            async with approval.approval_session(root, dialect, seed) as s:
                with monkeypatch.context() as patch:
                    steps = await web(s, n, start, path, view, patch)
            assert tuple(step["case"] for step in steps) == (PLAN["staged_splice"][0] if stage and n == SPLICE else keys)
            if path == "web":
                variants.append({"start": start, "steps": steps})
                continue
            selected = tuple(k for k in keys if not stage or k not in OK)
            replies = {step["case"]: step["answer"] for step in steps if step["case"] in selected}
        base = blocks.unfold(edit.document(n)["web"])
        assert [v["start"] for v in base] == (["named", "unbound"] if n == SOURCE else STARTS[n])
        recorded = base[index]["steps"]
        assert tuple(step["case"] for step in recorded) == keys and tuple(replies) == selected
        for key, wire in replies.items():
            answer(n, start, key, wire, web=path in edit.PROVIDERS)
        if path not in edit.PROVIDERS and n == SOURCE:
            expected = next(step["answer"] for step in recorded if step["case"] == "edit")
            assert expected["applied_component"] == edit.echo(draft("named", edited=True, binding=RECORDED_BINDING), ["source:orders"])
            expected["applied_component"] = edit.echo(draft("named", edited=True), ["source:orders"])
        if path not in edit.PROVIDERS and start in REVIEWS:
            # Standalone calls have no card surface. Only the warning, delta and echoed decision differ.
            expected = next(step["answer"] for step in recorded if step["case"] == "edit")
            assert expected["validation"]["warnings"] == []
            expected["validation"]["warnings"] = expected["validation_delta"]["resolved_warnings"]
            expected["validation_delta"]["resolved_warnings"] = []
            if n == NODE:
                rows = expected["applied_component"]["nodes"][0]["options"]["interpretation_requirements"]
                decision = drafts.shield_review(STEP, available=False)
                assert rows.pop() == {k: decision[k] for k in ("kind", "user_term", "draft")}
        assert obs._json(list(replies.values())) == obs._json([step["answer"] for step in recorded if step["case"] in selected])
    if path == "web":
        if n == SOURCE:
            async with approval.approval_session(tmp_path / "unbound", ToolContractDialect.NONE, draft("unbound")) as s:
                steps = await web(s, n, "unbound", path, view, monkeypatch)
                variants.append({"start": "unbound", "steps": steps})
        if n == NODE:
            async with approval.approval_session(tmp_path / "incomplete", ToolContractDialect.NONE, draft("incomplete")) as s:
                await web(s, n, "incomplete", path, view, monkeypatch)
        record(n, variants, registry, tmp_path)


@pytest.mark.parametrize("case", ["prompt", "sink", "description", "description_only", "missing_output", "replay"])
def test_variations(case: str, live: Any) -> None:
    state = draft(case) if case in ("prompt", "sink") else draft("drawn", edited=True)
    n, args = SPLICE, INSERT
    if case in ("description", "description_only"):
        args = dict(INSERT, node=dict(ADDED, description="Revised purpose."))
        if case == "description_only":
            del args["node"]["on_error"]
    elif case == "missing_output":
        original = draft("drawn")
        incomplete = replace(original, outputs=(), edges=original.edges[:-1])
        refused = execute_tool(n, args, incomplete, live[1], plugin_snapshot=live[1].snapshot)
        assert not refused.success and refused.updated_state is incomplete
        assert "splice_validation_failed" in {entry.error_code for entry in refused.validation.errors}
        state = replace(state, outputs=(), edges=state.edges[:-1])
    elif case == "replay":
        args = dict(INSERT, node={k: v for k, v in ADDED.items() if k != "on_error"})
    else:
        patch = {"prompt_template": STRUCTURED, "prompt_template_parts": None} if case == "prompt" else {"delimiter": "|"}
        n, args = (NODE if case == "prompt" else OUTPUT), dict(EDITS[case], patch=patch)
    result = execute_tool(n, args, state, live[1], plugin_snapshot=live[1].snapshot)
    if case in ("description_only", "missing_output"):
        assert not result.success and result.updated_state is state
        refusal = result.validation.errors[0]
        if case == "missing_output":
            assert refusal.error_code == "splice_validation_failed"
            assert result.validation.errors[1:]
            return
        assert refusal.error_code == "splice_replay_conflict"
        assert refusal.message == 'To change the description, repeat the splice with on_error set to "discard".'
        args["node"]["on_error"] = state.nodes[1].on_error
        result = execute_tool(n, args, state, live[1], plugin_snapshot=live[1].snapshot)
    assert result.success
    if n == SPLICE:
        data = result.to_dict()["data"]
        assert isinstance(data, dict) and "new_edge_id" not in data and "replaced_edge_id" not in data
        if case in ("description", "description_only"):
            assert data["already_applied"] is False
            before, inserted, after = state.nodes
            state = replace(state, nodes=(before, replace(inserted, description="Revised purpose."), after), version=state.version + 1)
            again = execute_tool(n, args, result.updated_state, live[1], plugin_snapshot=live[1].snapshot)
            assert again.success and again.updated_state is result.updated_state and again.to_dict()["data"]["already_applied"] is True
        else:
            assert data["already_applied"] is True and result.updated_state is state
    if case == "prompt":
        assert result.updated_state.nodes[0].options["prompt_template_parts"] == state.nodes[0].options["prompt_template_parts"]
    if case in ("prompt", "sink"):
        state = replace(state, version=2)  # Known fault. Identical options should leave version 1 intact.
    edit.same_draft(result.updated_state, state)


@pytest.mark.asyncio
@pytest.mark.parametrize("proposal", [False, True])
async def test_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, live: Any, proposal: bool) -> None:
    h = await _gate_session(tmp_path, monkeypatch, decided=False)
    engine = h.service._engine
    request.addfinalizer(engine.dispose)
    request.addfinalizer(partial(APP_SESSION_ENGINES.remove, engine))
    parked = await recovery._head(h)
    original = state_from_record(parked)
    assert len(original.nodes) == 1 and all(deep_thaw(original.to_dict()["nodes"][0])[k] == v for k, v in cards.GATE.items())
    await _waits_for(h, "g", cards.UPPER)
    (card,) = await cards._open_cards(h)
    reviews = models.interpretation_events_table
    with engine.connect() as c:
        waiting = c.execute(select(reviews).where(reviews.c.id == card["id"])).one()
    (_, args), _ = await recovery._park(h)
    changed = replace(original, nodes=(replace(original.nodes[0], description="Temporary wording"),), version=parked.version + 1)
    await recovery._save(h, changed)
    current = await recovery._head(h)
    edit.same_draft(state_from_record(current), changed)
    if proposal:
        await h.service.update_composer_preferences(h.session_id, trust_mode="explicit_approve", density_default="high", actor="alice")
        assert (await _message(h, cards._whole_pipeline(changed, cards.DECIDED_GATE))).status_code == 200
        (pending,) = await h.service.list_composition_proposals(h.session_id, status="pending")
        assert pending.tool_name == "set_pipeline" and pending.base_state_id == current.id
        current = await recovery._head(h)
        edit.same_draft(state_from_record(current), changed)
    session_store.record_retired_approvals(h.service)
    history_query = select(models.composition_states_table).order_by(models.composition_states_table.c.version)
    with engine.begin() as c:
        session_store.add_rows(c, engine, str(h.session_id), str(current.id), tmp_path, finished=True)
        history = c.execute(history_query).all()
    steps: list[Row] = []
    for case, sent in (("unknown", dict(args, park_id="missing")), ("restore", args)):
        applied = case == "restore"
        before = h.provider.calls
        response = await _message(h, (RESTORE, sent))
        assert response.status_code == 200 and h.provider.calls == before + 1
        body = response.json()
        head = await recovery._head(h)
        notice = body["recovery_notice"]
        assert notice["composition_state_id"] == str(head.id)
        if applied:
            assert head.derived_from_state_id == parked.id and body["state"]["id"] == str(head.id)
            edit.same_draft(state_from_record(head), replace(original, version=current.version + 1))
            message = "Please check this draft."
            text = (
                "Restored saved draft {} as a new editable version. Execution readiness and approvals require current checks. "
                "The abandoned working candidate was not captured. Uploads and history remain."
            )
            if proposal:
                suffix = " The pending pipeline proposal was closed without approval."
                text += suffix
                message += suffix
        else:
            assert head == current and body["state"] is None
            message = (
                "\n\n---\n\n[ELSPETH-SYSTEM] The requested graph recovery did not complete. "
                "Choose another saved draft or clarify how to continue."
            )
            text = (
                "Graph recovery did not complete: the requested draft could not be preserved or restored. The current graph is unchanged."
            )
        await _waits_for(h, "g", cards.UPPER)
        assert [r["id"] for r in await cards._open_cards(h)] == [card["id"]]
        with engine.connect() as c:
            assert c.execute(select(reviews).where(reviews.c.id == card["id"])).one() == waiting
            approval_row = c.execute(select(models.approvals_table)).one()
            assert approval_row.state_id == str(current.id) and approval_row.decision == ("superseded" if applied else None)
            saved = c.execute(history_query).all()
            assert saved[: len(history)] == history and len(saved) == len(history) + int(applied)
            assert not applied or saved[-1].provenance == "graph_recovery"
            table = models.chat_messages_table
            for entry, role, content in ((notice, "system", text.format(parked.id)), (body["message"], "assistant", message)):
                row = c.execute(select(table).where(table.c.id == entry["id"])).one()
                assert row.role == role and row.content == entry["content"] == content
                if role == "assistant" and proposal and applied:
                    assert row.raw_content == "Please check this draft."
            audit = c.execute(select(table).where(table.c.id == str(uuid5(UUID(notice["id"]), "audit")))).one()
            assert audit.role == "audit" and audit.composition_state_id == str(head.id)
            assert c.execute(select(models.composition_graph_parks_table.c.id)).scalar_one() == args["park_id"]
        await session_store.assert_published(h.service, h.session_id, saved[-1].id if applied else str(current.id))
        receipt = {
            "event": "graph_recovery",
            "action": RESTORE,
            "target_state_id": str(parked.id) if applied else None,
            "state_id": str(head.id) if applied else None,
            "empty_fallback": False,
            "park_id": None,
            "displaced_candidate_captured": False,
            "failure_reason": None if applied else "target_unavailable",
            "malformed_head": False,
        }
        assert json.loads(audit.content) == receipt
        if proposal:
            (now,) = await h.service.list_composition_proposals(h.session_id)
            assert now.id == pending.id and now.status == ("rejected" if applied else "pending")
            if not applied:
                assert now == pending
            continue
        assert body["proposals"] == []
        if applied:
            receipt.update(target_state_id="<parked>", state_id="<restored>")
        step: Row = {
            "case": case,
            "arguments": dict(sent, park_id="<bookmark>" if applied else "missing"),
            "receipt": receipt,
            "answer": {"message": message, "notice": text.format("<parked>")},
            "changes": {"composition_states": int(applied)},
        }
        for key, state in (("before", changed), ("after", state_from_record(head))):
            graph = deep_thaw(state.to_dict())
            graph["outputs"][0]["options"]["path"] = "<output>"
            step[key] = graph
        steps.append(step)
    if not proposal:
        record(RESTORE, [{"steps": steps}], live[0], tmp_path)
