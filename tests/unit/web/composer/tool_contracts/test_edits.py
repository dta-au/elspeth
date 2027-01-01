import json
import re
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.types import JSONRPCResponse
from pydantic import ValidationError
from sqlalchemy import select, update

from elspeth.composer_mcp import server
from elspeth.composer_mcp.audit import events_sidecar_path
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import ProposalAcceptance
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.service import _row_to_blob_record
from elspeth.web.composer import tool_batch
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.recorded_call import recorded_call
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from elspeth.web.composer.tools import _common, _dispatch, blobs
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.discovery import is_mutation_tool
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.composer.tools.wire_projection import wire_tool_definitions
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
from elspeth.web.sessions import models
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.routes.composer import proposals
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.proposal_admission import staged_admission, staged_display
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer import test_blob_inline_tools as inline
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.composer.tool_contracts import test_contracts as read
from tests.unit.web.composer.tool_contracts.test_contracts import Row
from tests.unit.web.composer.tool_dictionary import approval_cases as approval
from tests.unit.web.composer.tool_dictionary import blocks, snapshot
from tests.unit.web.composer.tool_dictionary import mcp_cases as mcp
from tests.unit.web.composer.tool_dictionary import metadata_cases as meta
from tests.unit.web.composer.tool_dictionary import observations as obs
from tests.unit.web.composer.tool_dictionary import reference_cases as direct
from tests.unit.web.composer.tool_dictionary import reference_sentences as language
from tests.unit.web.composer.tool_dictionary import session_store as store
from tests.unit.web.composer.tool_dictionary import web_cases as web
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS
from tests.unit.web.composer.tool_dictionary.surfaces import (
    Carrier,
    EntryPath,
    ObservationRef,
    ToolId,
    _unique_json_object,
    eligibility_for,
    executable_surfaces,
)
from tests.unit.web.sessions import test_routes as routes

FILE = "update_blob"
META = "set_metadata"
BLOB = str(UUID(int=11, version=4))
BOUND = str(UUID(int=15, version=4))
OBSERVED = {"schema": {"mode": "observed"}}
GRAPH: Row = {
    "set_source": {"source_name": "orders", "plugin": "null", "options": {}, "on_success": "archive", "description": "Emit no rows."},
    "clear_source": {},
    "set_output": {
        "sink_name": "main",
        "plugin": "json",
        "options": dict(OBSERVED, path="outputs/orders.jsonl", format="jsonl", mode="write", collision_policy="auto_increment"),
        "description": "Write orders.",
    },
    "remove_output": {"sink_name": "main"},
    "upsert_node": {
        "id": "prep",
        "node_type": "transform",
        "plugin": "passthrough",
        "input": "fresh",
        "on_success": "other",
        "on_error": "archive",
        "options": OBSERVED,
        "description": "Forward each order.",
    },
    "remove_node": {"id": "prep"},
    "upsert_edge": {"id": "send", "from_node": "step", "to_node": "other", "edge_type": "on_success", "label": "Orders"},
    "remove_edge": {"id": "send"},
}
EDIT: Row = {META: {"patch": {"name": "Dispatch"}}, FILE: {"blob_id": BLOB, "content": "text\ncafé\n"}}
EDIT.update(GRAPH)
CALLS: Row = {
    META: {"blank": {"patch": {"name": "  "}}},
    FILE: {"unknown": dict(EDIT[FILE], blob_id=str(UUID(int=22, version=4))), "bound": dict(EDIT[FILE], blob_id=BOUND)},
}
# A removal only accepts the right kind of object. Use an existing name of
# another kind as well as a name absent from the whole graph.
INVALID: dict[str, tuple[str, Row, str, str]] = {
    "set_source": ("plugin", {"on_validation_failure": None}, "plugin_not_installed", "failure_route_required"),
    "clear_source": ("source_name", {"source_name": "orders"}, "source_not_found", "source_still_referenced"),
    "set_output": ("plugin", {"on_write_failure": None}, "plugin_not_installed", "failure_route_required"),
    "remove_output": ("sink_name", {"sink_name": "step"}, "output_not_found", "output_not_found"),
    "upsert_node": ("plugin", {k: v for k, v in GRAPH["upsert_node"].items() if k != "options"}, "plugin_not_installed", "argument_error"),
    "remove_node": ("id", {"id": "main"}, "node_not_found", "node_not_found"),
    "upsert_edge": ("edge_type", {"from_node": "source", "edge_type": "on_error"}, "schema_validation", "edge_not_lowerable"),
    "remove_edge": ("id", {"id": "step"}, "edge_not_found", "edge_not_found"),
}
for name, (field_name, invalid, _, _) in INVALID.items():
    args = GRAPH[name]
    CALLS[name] = {
        "wrong": args | {field_name: 17},
        "kind" if name == "upsert_edge" else "unknown": args | {field_name: "absent"},
        "graph": invalid if name == "upsert_node" else args | invalid,
    }
CALLS["set_source"]["new"] = dict(EDIT["set_source"], source_name="incoming")
CALLS["set_output"]["new"] = dict(EDIT["set_output"], sink_name="incoming")
CALLS["clear_source"]["empty"] = {"source_name": ""}
CALLS["upsert_node"]["missing"] = {"id": "absent", "node_type": "transform", "routing_only": True, "input": "raw"}
CALLS["upsert_edge"]["conflict"] = dict(EDIT["upsert_edge"], id="again", to_node="main")
for name, calls in CALLS.items():
    CALLS[name] = {"extra": dict(EDIT[name], extra=True), **calls, "edit": EDIT[name]}
CALLS[META].update(same=EDIT[META], clear={"patch": {"description": ""}})
DIRECT = ("default", "schema-raising", "schema-returning", "audited")
PROVIDERS = ("web", "web_strict", "stage", "stage_strict")
SCHEMA = ("extra", "wrong", "kind", "empty")
REJECT = (*SCHEMA, "blank")
FAIL = ("bound", "unknown", "graph", "new", "missing", "conflict")
OPEN_OPTIONS = ("set_source", "set_output", "upsert_node")
# Argument model, required names and full declaration order (including defaulted fields).
PARAMETERS = {
    "set_source": ("SetSource", "plugin on_success options", "source_name plugin on_success options on_validation_failure description"),
    "clear_source": ("", "", "source_name"),
    "set_output": ("_SetOutput", "sink_name plugin options", "sink_name plugin options on_write_failure description"),
    "remove_output": ("_RemoveOutput", "sink_name", "sink_name"),
    "upsert_node": (
        "_UpsertNode",
        "id node_type input",
        "id node_type input routing_only plugin on_success on_error options condition routes fork_to branches policy merge "
        "trigger output_mode expected_output_count timeout_seconds description scope_name scope_opener scope_policy",
    ),
    "remove_node": ("_RemoveById", "id", "id"),
    "upsert_edge": ("_UpsertEdge", "id from_node to_node edge_type", "id from_node to_node edge_type label"),
    "remove_edge": ("_RemoveById", "id", "id"),
}
CHANGES = {
    "set_source": """Source "orders", plugin: "csv" becomes "null".
Source "orders", description: not set becomes "Emit no rows.".
Source "orders": other settings change. Their values are hidden.""".splitlines(),
    "clear_source": (
        'Source "source" is removed. It had: plugin "csv", on_success "raw", on_validation_failure "other", other settings hidden.',
    ),
    "set_output": """Output "main", plugin: "csv" becomes "json".
Output "main", description: not set becomes "Write orders.".
Output "main": other settings change. Their values are hidden.""".splitlines(),
    "remove_output": (
        'Output "main" is removed. It had: plugin "csv", on_write_failure "other", other settings hidden.',
        'Edge "send" from "step" to "main" is removed.',
    ),
    "upsert_node": """Node "prep", input: "raw" becomes "fresh".
Node "prep", on_success: "mid" becomes "other".
Node "prep", on_error: "discard" becomes "archive".
Node "prep", description: not set becomes "Forward each order.".
Node "prep": other settings change. Their values are hidden.""".splitlines(),
    "remove_node": (
        'Node "prep" is removed. It had: node_type "transform", plugin "passthrough", input "raw", on_success "mid", '
        'on_error "discard", other settings hidden.',
        'Edge "feed" from "source" to "prep" is removed.',
        'Edge "link" from "prep" to "step" is removed.',
    ),
    "upsert_edge": (
        'Node "step", on_success: "main" becomes "other".',
        'Edge "send" from "step" to "main" is removed.',
        'Edge "send" labelled "Orders" from "step" to "other" is added.',
    ),
    "remove_edge": ('Node "step", on_success: "main" becomes not set.', 'Edge "send" from "step" to "main" is removed.'),
}
EXAMPLE = {
    "id": "e_judge_layers_error",
    "from_node": "judge_layers",
    "to_node": "llm_failures",
    "edge_type": "on_error",
    "label": "LLM failures",
}


def draft(n: str) -> CompositionState:
    schema = {"schema": {"mode": "observed"}}
    source = SourceSpec("csv", "main", dict(schema, blob_id=BOUND), "discard")
    sink = OutputSpec("main", "csv", dict(schema, mode="write", collision_policy="fail_if_exists"), "discard")
    metadata = PipelineMetadata(name="Orders", description="Keep")
    if n in GRAPH:
        sources = {
            "returns": SourceSpec("csv", "other", schema, "archive"),
            "source": SourceSpec("csv", "raw", schema, "other"),
            "orders": SourceSpec("csv", "archive", dict(schema, delimiter="|"), "main"),
        }
        step = NodeSpec("step", "transform", "passthrough", "mid", "main", "archive", schema, None, None, None, None, None, None)
        prep = replace(step, id="prep", input="raw", on_success="mid", on_error="discard", options=dict(schema, required_input_fields=[]))
        edges = (
            EdgeSpec("side", "orders", "archive", "on_success", None),
            EdgeSpec("feed", "source", "prep", "on_success", None),
            EdgeSpec("link", "prep", "step", "on_success", None),
            EdgeSpec("send", "step", "main", "on_success", None),
        )
        main = replace(sink, on_write_failure="other", options=dict(sink.options, delimiter="|"))
        outputs = (replace(sink, name="other"), main, replace(sink, name="archive"))
        return CompositionState(version=1, nodes=(step, prep), edges=edges, metadata=metadata, sources=sources, outputs=outputs)
    return CompositionState(version=1, nodes=(), edges=(), metadata=metadata, source=source, outputs=(sink,))


def same_draft(actual: CompositionState, wanted: CompositionState) -> None:
    assert tuple(actual.sources) == tuple(wanted.sources)
    assert actual == wanted


@pytest.mark.parametrize("target", ["other", "fresh"])
def test_source_route_takes_its_drawn_sink_edge(target: str, live: Any) -> None:
    state = draft("set_source")
    side, *other = state.edges
    side = replace(side, label="Order stream")
    state = replace(state, edges=(side, *other))
    if target == "fresh":
        consumer = replace(state.nodes[0], id="next_step", input=target)
        state = replace(state, nodes=(*state.nodes, consumer))
    args = dict(GRAPH["set_source"], on_success=target)
    result = execute_tool("set_source", args, state, live[1], plugin_snapshot=live[1].snapshot)
    assert result.success and result.updated_state.sources["orders"].on_success == target
    if target == "other":
        assert result.to_dict()["applied_component"]["edges"][0]["id"] == side.id
        large = replace(state, edges=(replace(side, label="X" * 17000), *other))
        moved = execute_tool("set_source", args, large, live[1], plugin_snapshot=live[1].snapshot)
        assert moved.success and "applied_component" not in moved.to_dict()
        notice = "Edge 'side' moved from 'archive' to 'other'."
        assert moved.to_dict()["post_call_hints"][0]["text"] == notice
    else:
        notice = "Removed edge 'side' to 'archive'."
    assert result.to_dict()["post_call_hints"][0]["text"] == notice
    assert not result.validation.errors
    expected = (replace(side, to_node=target), *other) if target == "other" else tuple(other)
    assert result.updated_state.edges == expected
    bare = execute_tool("set_source", args, replace(state, edges=tuple(other)), live[1], plugin_snapshot=live[1].snapshot)
    assert bare.success and bare.updated_state.edges == tuple(other)
    assert not bare.post_call_hints


@pytest.mark.parametrize(("tool", "field"), [("remove_node", "id"), ("remove_output", "sink_name")])
def test_removal_does_not_echo_an_unrelated_source_of_the_same_name(live: Any, tool: str, field: str) -> None:
    state = replace(draft(tool), edges=())
    if tool == "remove_node":
        state = replace(state, nodes=(*state.nodes, replace(state.nodes[0], id="orders", input="spare")))
    else:
        state = replace(state, outputs=(*state.outputs, replace(state.outputs[0], name="orders")))
    result = execute_tool(tool, {field: "orders"}, state, live[1], plugin_snapshot=live[1].snapshot)
    assert result.success and result.updated_state.sources == state.sources
    assert "applied_component" not in result.to_dict()


def test_an_edge_edit_shows_the_named_source_it_changed(live: Any) -> None:
    state = draft("upsert_edge")
    args = {"id": "side", "from_node": "orders", "to_node": "other", "edge_type": "on_success", "label": "Changed"}

    def echo(tool: str, arguments: dict[str, Any], on: CompositionState) -> dict[str, Any]:
        result = execute_tool(tool, arguments, on, live[1], plugin_snapshot=live[1].snapshot)
        assert result.success, result.to_dict()
        return result.to_dict()["applied_component"]

    moved = echo("upsert_edge", args, state)
    assert moved["sources"]["orders"]["on_success"] == "other"
    assert set(moved["sources"]) == {"orders"} and "nodes" not in moved
    removed = echo("remove_edge", {"id": "side"}, state)
    assert set(removed["sources"]) == {"orders"}
    # The edge between two steps names no source.
    assert "sources" not in echo("remove_edge", {"id": "link"}, state)
    # A step may carry the name of a source. The answer then shows both.
    twin = replace(state, nodes=(*state.nodes, replace(state.nodes[0], id="orders", input="spare")))
    both = echo("upsert_edge", args, twin)
    assert set(both["sources"]) == {"orders"} and [node["id"] for node in both["nodes"]] == ["orders"]


@pytest.mark.asyncio
async def test_source_edge_to_step_reports_unchanged_route(live: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = draft("upsert_edge")
    args = dict(asdict(state.edges[0]), to_node="prep")
    result = execute_tool("upsert_edge", args, state, live[1], plugin_snapshot=live[1].snapshot)
    assert result.success and result.validation.is_valid
    assert result.updated_state.sources == state.sources
    assert result.updated_state.edges[0].to_node == "prep"
    notice = "Source 'orders' still sends rows to 'archive'. Only its on_success setting changes that."
    assert result.approval_notes == (notice,)
    assert result.to_dict()["post_call_hints"][0]["text"] == notice
    with monkeypatch.context() as small:
        small.setattr(_common, "_APPLIED_COMPONENT_ECHO_MAX_CANONICAL_BYTES", 8)
        hints = execute_tool("upsert_edge", args, state, live[1], plugin_snapshot=live[1].snapshot).to_dict()["post_call_hints"]
    assert len(hints) == 2 and hints[1]["text"] == notice
    monkeypatch.setattr(routes, "create_catalog_service", lambda: live[1]._full)
    async with approval.approval_session(tmp_path, ToolContractDialect.NONE, state) as s:
        seed(s)
        call = await send(s, "upsert_edge", "stage", {"edit": args}, monkeypatch)
        assert call["edit"][3]["data"]["summary"] == f"Apply composer tool upsert_edge. {notice}"
        with s.sessions._engine.connect() as c:
            proposal = c.execute(select(models.composition_proposals_table)).one()
        assert proposal.summary.splitlines() == [
            f"Apply composer tool upsert_edge. {notice}",
            'Edge "side" from "orders" to "archive" is removed.',
            'Edge "side" from "orders" to "prep" is added.',
        ]


def test_remove_source_edge_keeps_required_route(live: Any) -> None:
    state = draft("remove_edge")
    result = execute_tool("remove_edge", {"id": "side"}, state, live[1], plugin_snapshot=live[1].snapshot)
    assert result.success
    assert result.updated_state.sources == state.sources
    assert result.updated_state.edges == state.edges[1:]
    assert "source_on_success_dangling" not in {error.error_code for error in result.validation.errors}


def seed(s: Any, *, assistant: bool = False) -> None:
    with s.sessions._engine.begin() as c:
        if assistant:
            c.execute(models.blobs_table.update().values(created_by="assistant"))
        row = c.execute(select(models.blobs_table)).one()._asdict()
        path = Path(row["storage_path"].replace(BLOB, BOUND))
        path.write_bytes(Path(row["storage_path"]).read_bytes())
        c.execute(models.blobs_table.insert().values(dict(row, id=BOUND, storage_path=str(path))))


async def picture(s: Any) -> Any:
    state = await store.stored_draft(s.sessions, s.sid)
    # A single turn may contain several edits. Check the page at the time of
    # each snapshot, before another edit can replace the published version.
    page = await s.sessions.read_current_composition_graph(s.sid)
    assert page.record is not None and page.record.version == state.version
    with s.sessions._engine.connect() as c:
        files = {r.id: r._asdict() for r in c.execute(select(models.blobs_table))}
        held = store.held(c, s.root)
    assert held.sessions[str(s.sid)]["current_state_id"] == str(page.record.id)
    return state, held, files


def assert_published_edit(s: Any, before: Any, after: Any) -> None:
    """Each accepted edit publishes exactly the next stored version, even for multi-step graph changes."""
    states = models.composition_states_table.c
    with s.sessions._engine.connect() as c:
        expected_id = c.execute(
            select(states.id).where(states.session_id == str(s.sid), states.version == before[0].version + 1)
        ).scalar_one()
    assert after[1].sessions[str(s.sid)]["current_state_id"] == expected_id


def changes(before: Any, after: Any) -> Row:
    diff = store.counted(before[1], after[1], information=obs.Missing.ABSENT, attempt=obs.Missing.ABSENT)
    assert isinstance(diff.changed, tuple)
    return {k: b - a for k, a, b in diff.changed}


@pytest.fixture(scope="module")
def live() -> Any:
    return snapshot.snapshot_live_registrars(), read.starts()["ordinary"][1]


@pytest.fixture(scope="module")
def web_catalog() -> Any:
    return read.starts()["ordinary"][1]._full


async def send(s: Any, n: str, path: str, sends: Row, patch: pytest.MonkeyPatch) -> Row:
    strict = path.endswith("strict")
    if not path.startswith("stage"):
        await s.sessions.update_composer_preferences(s.sid, trust_mode="auto_commit", density_default="high", actor="alice")
    snapshots, records = [], []
    requests: list[Any] = []

    async def reply(**kw: Any) -> Any:
        i = len(requests)
        requests.append(kw["messages"])
        snapshots.append(await picture(s))
        if i >= len(sends):
            return _make_llm_response(content="Done.")
        key, args = list(sends.items())[i]
        if strict and n == "clear_source":
            args = {"source_name": None} | args
        if i and n in GRAPH:
            return _tool_batch_response((key, n, args))
        (offer,) = [t["function"] for t in kw["tools"] if t["function"]["name"] == n]
        description = _DECLARATIONS_BY_NAME[n].description
        if n in GRAPH:
            assert offer.get("strict") is (n not in OPEN_OPTIONS if strict else None)
            if strict and n == "upsert_edge":
                description += " Example arguments: " + json.dumps(EXAMPLE, sort_keys=True, separators=(",", ":")) + "."
            if strict and n not in OPEN_OPTIONS:
                assert set(offer["parameters"]["required"]) == set(offer["parameters"]["properties"])
            else:
                assert offer["parameters"] == _dispatch._closed_root_schema(n)
        if strict and n == META:
            description = description.replace(
                "Omit description to leave it unchanged. Pass an empty string to clear it.",
                "Send null for an unchanged patch field. Send an empty string for description to clear it.",
            )
            field = offer["parameters"]["properties"]["patch"]["properties"]["description"]
            assert field["description"] == "Send null to leave the description unchanged. Send an empty string to clear it."
        assert offer["description"] == description
        if strict and n == META:
            args = args | {"patch": {"name": None, "description": None} | args["patch"]}
        return _tool_batch_response((key, n, args))

    patch.setattr("litellm.acompletion", reply)
    patch.setattr(s.composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    patch.setattr(s.composer, "_session_engine", s.sessions._engine)
    batch = tool_batch.run_tool_batch

    async def capture(**kw: Any) -> Any:
        dispatch, used = await batch(**kw)
        records.append(dispatch)
        return dispatch, used

    patch.setattr(tool_batch, "run_tool_batch", capture)
    checks = read.admission(patch)
    async with acquire_compose_context(s.sessions, s.sid) as ctx:
        msg = await s.sessions.add_message(
            s.sid, "user", "Edit the draft.", writer_principal="route_user_message", session_operation_context=ctx
        )
        origin = {"session_id": str(s.sid), "current_state_id": s.base.head, "user_id": "alice", "user_message_id": str(msg.id)}
        result = await s.composer.compose(msg.content, [], s.draft, session_operation_context=ctx, **origin)
        final = await picture(s)
    same_draft(result.state, records[-1].state)
    if n in GRAPH and path.startswith("stage"):
        same_draft(final[0], draft(n))
    same_draft(final[0], snapshots[len(sends)][0])
    rows = await s.sessions.get_messages(s.sid, limit=None)
    saved = [
        ComposerDiagnosticEvidence.from_envelope(r.tool_calls[0], expected_session_id=str(s.sid))
        for r in rows
        if r.role == "audit" and r.tool_calls and r.tool_calls[0]["_kind"] == "composer_diagnostic_evidence"
    ]
    out = {}
    for i, (k, dispatch, item) in enumerate(zip(sends, records, [r for r in saved if r.status != "provider_request"], strict=True)):
        (inv,) = dispatch.private_invocations
        assert inv.tool_call_id == item.tool_call_id == k and inv.status.value == item.status
        assert (item.result.content, item.result.retained_sha256) == (inv.result_canonical, inv.result_hash)
        if n in GRAPH:
            assert item.tool_name == n and item.arguments.content is not None
            recorded_arguments = json.loads(item.arguments.content)
            expected_arguments, reasons = recorded_call(n, sends[k])
            if reasons:
                assert item.arguments.disposition == "filtered"
                assert item.arguments.reasons == ("unsupported",)
            assert recorded_arguments == expected_arguments
            version = draft(n).version if path.startswith("stage") else expected(draft(n), n, k).version
            same_draft(dispatch.state, replace(snapshots[i + 1][0], version=version))
        else:
            assert dispatch.state == snapshots[i + 1][0]
        wire = json.loads(web._feedback(requests[i + 1], k)[0].text)
        out[k] = (snapshots[i], snapshots[i + 1], inv, wire)
    passes = 1 if n == FILE and path.startswith("stage") else 2
    assert checks[n] == [args for k, args in sends.items() for _ in range(1 if k in SCHEMA else passes)]
    tail = changes(snapshots[len(sends)], final)
    repairs = 2 if n != FILE and not path.startswith("stage") else 0
    assert len(requests) == len(sends) + 1 + repairs
    assert tail == {
        "chat_messages.added": 2 + 4 * repairs,
        "quota_provider_attempts.reserved_or_settled": repairs,
        "sessions.updated_at": 0,
        "token_usage_ledger.added": 1 + repairs,
    }
    return out


def teaching(n: str, live: Any) -> list[str]:
    texts = read.taught(n, live)
    if n == "set_source":
        texts = [s for s in texts if "set_source_from_blob" not in s or re.search(r"\bset_source\b", s)]

    def fields(schema: Any) -> None:
        if type(schema) is not dict:
            return
        if "description" in schema:
            texts.extend(language.sentences(schema["description"]))
        for child in schema.get("properties", {}).values():
            fields(child)
        if n in GRAPH:
            fields(schema.get("items"))
            fields(schema.get("additionalProperties"))
            for key in ("anyOf", "oneOf", "allOf"):
                for branch in schema.get(key, []):
                    fields(branch)

    plain = _dispatch._closed_root_schema(n)
    fields(plain)
    if n in GRAPH:
        (strict,) = [t["function"] for t in wire_tool_definitions(web._STRICT) if t["function"]["name"] == n]
        description = _DECLARATIONS_BY_NAME[n].description
        if strict["description"] != description:
            texts.extend(language.sentences(strict["description"].removeprefix(description)))
        for name, prop in strict["parameters"]["properties"].items():
            if prop != plain["properties"][name]:
                extra = prop.get("description", "").removeprefix(plain["properties"][name].get("description", ""))
                if extra.strip():
                    texts.extend(language.sentences(extra))
    if n == META:
        repair = meta.REFUSALS["extra"].repair
        assert repair
        texts.extend(language.sentences(repair))
    if n in GRAPH:
        return list(dict.fromkeys(s for t in texts for s in re.split(r"(?<!e\.g\.)(?<=\.) (?=[`'A-Z])", t)))
    return texts


def evidence(n: str) -> dict[str, tuple[str, str]]:
    return {
        "set_source": {
            "Source plugin name.": ("effect", "orders.plugin becomes null"),
            "A drawn output edge follows a new output or disappears for a processing connection.": (
                "effect",
                "test_source_route_takes_its_drawn_sink_edge checks both destinations and a bare route",
            ),
            "Explicit non-empty failure choice required for new sources.": ("rejection", "incoming needs on_validation_failure"),
            "Omit only to preserve the same existing source's choice.": ("effect", "orders retains main"),
        },
        "clear_source": {
            "Clear a source.": ("effect", "source removed and orders retained"),
            "Before clearing a named source, repoint its edges with upsert_edge or remove them with remove_edge.": (
                "rejection",
                "orders refused with both remedies for side",
            ),
            "Clearing the default 'source' leaves its edges in place for reconfiguration.": ("effect", "feed survives"),
            "Source root name to clear.": ("rejection", "absent and referenced orders distinguished"),
            "Defaults to 'source'.": ("effect", "omitted name selects source"),
            "At least 1 character.": ("schema_refusal", "empty name refused"),
            'Pass null to use the default ("source").': ("send", "strict null selects source"),
        },
        "set_output": {"Omit only to preserve this existing sink's choice.": ("effect", "main retains other")},
        "remove_output": {
            "Remove a pipeline output (sink) by name.": ("effect", "main and send removed, other retained"),
            "Sink name to remove.": ("rejection", "step is not an output"),
        },
        "upsert_node": {
            "A null route is refused.": (
                "rejection",
                "test_upsert_node_routing_only.test_an_explicit_null_route_is_refused_and_names_the_stored_route",
            ),
            "Default false.": ("effect", "omitting routing_only replaces options and description"),
            "Only for the same node kind, an omitted `on_error` keeps the existing choice.": (
                "test_upsert_preserves_omitted_existing_choice_and_rejects_null_empty",
                "test_explicit_failure_choices.test_omission_cannot_borrow_a_different_identity_or_node_kind",
            ),
        },
        "remove_node": {
            "Remove a node and all its edges.": ("effect", "prep, feed and link removed, side retained"),
            "Node ID to remove.": ("rejection", "main is not a node"),
        },
        "upsert_edge": {"Display label.": ("effect", "The approval names the edge and the label change")},
        "remove_edge": {
            "Remove an edge by ID.": ("effect", "The approval names send and its endpoints and the step success route clears"),
            "Edge ID to remove.": ("rejection", "step is not an edge"),
            "Removing a source edge leaves its required on_success route in place.": (
                "effect",
                "test_remove_source_edge_keeps_required_route checks source and edge",
            ),
        },
    }[n]


KNOWN = {
    "set_source": {
        "Defaults to 'source' for": "sources.py:257",
        "Some downstream consumer": "state.py:3555",
    },
    "upsert_node": {
        "names each in": "transforms.py:1227",
        "Any other change to a step": "pipeline_composer.md:207",
        "an omitted `on_error` keeps": "transforms.py:850",
        "read get_pipeline_state(component": "_common.py:4307",
        "NOT the upstream": "_producer_resolver.py:115",
        "Boolean expression (gate only)": "gate.py:74",
        "Gate route mapping": "config.py:962",
        "Mutually exclusive": "config.py:962",
        "mutually exclusive": "config.py:962",
        "gate uses condition+routes": "config.py:962",
        "Node-level error policy": "config.py:1547",
        "Discard records quarantine": "token_traversal.py:909",
        "replace the whole prompt;": "blobs.py:1411",
    },
    "upsert_edge": {
        "Source node ID or 'source'": "state.py:3842",
        "When the edge targets a sink": "transforms.py:1413",
        "Edges targeting sinks also update": "transforms.py:2082",
    },
}


def graph_teaching(n: str, registry: Any) -> list[list[str]]:
    proved = evidence(n)
    rows = []
    for text in teaching(n, registry):
        if text.startswith("- **Build / edit:** "):
            rows.append([text, "test_teaching", "Registry and proposal eligibility"])
        elif text in proved:
            rows.append([text, *proved[text]])
        elif source := next((line for phrase, line in KNOWN.get(n, {}).items() if phrase in text), None):
            rows.append([text, "known", source])
        else:
            rows.append([text, "open", "recorded, not proved"])
    return rows


def recording(out: Row) -> Row:
    steps = []
    for k, (before, after, inv, wire) in out.items():
        result = {"case": k, "arguments": json.loads(inv.arguments_canonical), "answer": wire, "receipt": read.receipt(inv)}
        steps.append(result | {"before": before[0].to_dict(), "after": after[0].to_dict(), "changes": changes(before, after)})
    variants, shared = blocks.fold([{"steps": steps}])
    return {"variants": variants, "blocks": shared}


def schema_refusal(n: str, k: str, exc: ToolArgumentError | None = None) -> tuple[Row, str, ToolArgumentErrorCategory]:
    loc = () if k == "extra" else (INVALID[n][0],)
    faults = {
        "extra": ("unexpected", "Unexpected value"),
        "wrong": ("invalid_type", "Value has invalid type"),
        "kind": ("invalid_choice", "Value is not an allowed choice"),
        "empty": ("out_of_bounds", "Value is outside allowed bounds"),
    }
    violations = [faults[k]]
    if n == "upsert_edge" and k == "wrong":
        violations.append(faults["kind"])
    rule = "an object conforming to the declared argument schema"
    if model := PARAMETERS[n][0]:
        rule = f"object conforming to {model}ArgumentsModel"
    if k == "wrong":
        rule += (
            ". Match the tool's declared JSON types. Supply object and array fields as actual JSON objects and arrays, "
            "not strings containing JSON."
        )
    message = f"'{n} arguments' must be {rule}, got invalid_schema"
    category = ToolArgumentErrorCategory.SCHEMA_BOUND if k == "empty" else ToolArgumentErrorCategory.SCHEMA_SHAPE
    if exc is not None:
        assert type(exc) is ToolArgumentError
        assert (exc.argument, exc.expected, exc.actual_type) == (f"{n} arguments", rule, "invalid_schema")
        assert exc.code == "schema_validation" and exc.category is category and exc.safe_message == message
        assert exc.schema_violations == tuple(SchemaViolation(loc, SchemaViolationCode(code)) for code, _ in violations)
    body = {
        "success": False,
        "error_code": "schema_validation",
        "error": f"Tool '{n}' arguments do not match the declared schema.",
        "validation_errors": [{"loc": list(loc), "type": code, "msg": msg} for code, msg in violations],
    }
    return body, message, category


def document(n: str) -> Row:
    return dict(json.loads((read.HERE / f"{n}.json").read_text(), object_pairs_hook=_unique_json_object))


async def python(s: Any, n: str, path: str, live: Any, patch: pytest.MonkeyPatch) -> Row:
    ss = s.sessions
    (surface,) = (
        r.surface
        for r in eligibility_for(live[0], n).rows
        if r.surface.member.path == EntryPath.DIRECT
        and ("audited" if r.surface.carrier == Carrier.AUDITED else r.surface.admission) == path
    )
    context = ToolContext(catalog=live[1], plugin_snapshot=live[1].snapshot, current_state_id=s.base.head)
    state = s.draft
    out = {}
    async with acquire_compose_context(ss, s.sid) as ctx:
        msg = await ss.add_message(s.sid, "user", "Edit.", writer_principal="route_user_message", session_operation_context=ctx)
        options = {"data_dir": str(s.root), "session_engine": ss._engine, "session_id": str(s.sid), "user_message_id": str(msg.id)}
        options.update(session_operation_authority=ss.session_operation_authority, session_operation_context=ctx)
        options.update(composer_model_identifier="test", composer_model_version="1", composer_provider="test", composer_skill_hash="a" * 64)
        options["effect_origin"] = effect_binder(ss._engine, ctx, n, str(msg.id))

        def execute(*a: Any, **kw: Any) -> Any:
            return execute_tool(*a, **(kw | options), tool_arguments_hash=stable_hash(a[1].to_wire()))

        patch.setattr(direct, "execute_tool", execute)
        checks = read.admission(patch)
        for k, args in CALLS[n].items():
            patch.setitem(INPUTS, (n, k), json.dumps(args))
            before = await picture(s)
            run = direct._execute(ObservationRef(ToolId(n), k, path), surface, state, context, k)
            assert (json.loads(run.admitted) if run.admitted else None) == (None if k in REJECT else args)
            state = run.after
            x = run.actual
            wire: Any
            if n in GRAPH and k in SCHEMA and path != "schema-returning":
                assert type(x) is ToolArgumentError
                wire = schema_refusal(n, k, x)[0]
            else:
                wire = arg_error_payload(x, n) if isinstance(x, ToolArgumentError) else x.to_dict()
            after = await picture(s)
            same_draft(state, expected(run.before, n, k))
            if k in SCHEMA and path == "schema-returning":
                assert wire["success"] is False
                if n in GRAPH:
                    payload, _, category = schema_refusal(n, k)
                    assert type(x) is ToolResult and x.argument_error_category is category
                    assert wire["version"] == state.version and wire["affected_nodes"] == []
                    refusal = finding("rejected_mutation", payload["error"], "schema_validation")
                    assert wire["validation"]["is_valid"] is False and wire["validation"]["errors"] == [refusal]
                wire = wire["data"]
            out[k] = (before, after, run.invocation, wire)
        assert checks[n] == list(CALLS[n].values())
    return out


async def sdk(root: Path, n: str, live: Any, patch: pytest.MonkeyPatch) -> Row:
    state = draft(n)
    out = {}
    checks = read.admission(patch)
    for k, args in CALLS[n].items():
        folder = root / k
        manager = SessionManager(folder)
        manager.save(mcp._SESSION, state)
        instance = server.create_server(
            live[1]._full,
            folder,
            runtime_preflight=None,
            runtime_preflight_settings_hash=None,
            mcp_root_authority=McpConfiguredRootAuthority(root) if n in GRAPH else None,
        )
        async with mcp._client(instance) as ask:
            if n in GRAPH and k == "extra":
                listing = await ask("tools/list", {})
                assert isinstance(listing, JSONRPCResponse)
                (offer,) = [t for t in listing.result["tools"] if t["name"] == n]
                assert offer["description"] == _DECLARATIONS_BY_NAME[n].description
                assert offer["inputSchema"] == _dispatch._closed_root_schema(n)
            await mcp._load(ask)
            answer = mcp._result(await ask("tools/call", {"name": n, "arguments": args}))
            assert answer.isError is (k in (*REJECT, *FAIL))
            (block,) = answer.content
            assert block.type == "text"
            wire = json.loads(block.text)
            (inv,) = mcp._reload(events_sidecar_path(folder, mcp._SESSION), n)
            await mcp._save(ask)
        after = SessionManager(folder).checkout(mcp._SESSION).state
        assert mcp._recorded_tools(folder) == ["load_session", n, "save_session"]
        assert {p.name for p in folder.iterdir()} == {f"{mcp._SESSION}.json", f"{mcp._SESSION}.events.jsonl", f".{mcp._SESSION}.lock"}
        same_draft(after, expected(state, n, k))
        out[k] = ((state,), (after,), inv, wire)
        state = after
    assert checks[n] == [args for k, args in CALLS[n].items() for _ in range(1 if k in SCHEMA else 2)]
    return out


def expected(state: CompositionState, n: str, k: str) -> CompositionState:
    if n in GRAPH and k == "edit":
        # Construct the result independently of the state mutation methods.
        a = CALLS[n][k]
        version = state.version + 1
        sources = dict(state.sources)
        if n in ("set_source", "clear_source"):
            name = a.get("source_name", "source")
            if n == "clear_source":
                del sources[name]
            else:
                sources[name] = SourceSpec(
                    a["plugin"], a["on_success"], a["options"], sources[name].on_validation_failure, a["description"]
                )
            return replace(state, sources=sources, version=version)
        if n == "set_output":
            outputs = tuple(
                OutputSpec(o.name, a["plugin"], a["options"], o.on_write_failure, a["description"]) if o.name == a["sink_name"] else o
                for o in state.outputs
            )
            return replace(state, outputs=outputs, version=version)
        if n == "remove_output":
            outputs = tuple(o for o in state.outputs if o.name != a["sink_name"])
            edges = tuple(e for e in state.edges if e.to_node != a["sink_name"])
            return replace(state, outputs=outputs, edges=edges, version=version)
        if n == "upsert_node":
            step = NodeSpec(**a, condition=None, routes=None, fork_to=None, branches=None, policy=None, merge=None)
            return replace(state, nodes=tuple(step if x.id == a["id"] else x for x in state.nodes), version=version)
        if n == "remove_node":
            nodes = tuple(x for x in state.nodes if x.id != a["id"])
            edges = tuple(e for e in state.edges if a["id"] not in (e.from_node, e.to_node))
            return replace(state, nodes=nodes, edges=edges, version=version)
        # The working draft counts each edge and scalar change. The Web
        # store assigns one revision to the complete edit.
        if n == "upsert_edge":
            nodes = tuple(replace(x, on_success=a["to_node"]) if x.id == a["from_node"] else x for x in state.nodes)
            edges = tuple(EdgeSpec(**a) if e.id == a["id"] else e for e in state.edges)
            return replace(state, nodes=nodes, edges=edges, version=version + 2)
        assert n == "remove_edge"
        (old,) = [e for e in state.edges if e.id == a["id"]]
        nodes = tuple(replace(x, on_success=None) if x.id == old.from_node else x for x in state.nodes)
        return replace(state, nodes=nodes, edges=tuple(e for e in state.edges if e.id != a["id"]), version=version + 1)
    if n == META and k not in REJECT:
        return replace(state, metadata=replace(state.metadata, **CALLS[n][k]["patch"]), version=state.version + 1)
    return state


def replacement(args: Row) -> Row:
    data = args["content"].encode()
    return {"size_bytes": len(data), "content_hash": sha256(data).hexdigest()}


async def effect(s: Any, n: str, k: str, path: str, before: Any, after: Any, writes: Row) -> None:
    applied = k not in (*REJECT, *FAIL) and not path.startswith("stage")
    initial, old, files = before
    current, new, changed = after
    saved = applied and path not in DIRECT
    wanted = expected(initial, n, k) if saved else initial
    same_draft(current, replace(wanted, version=initial.version + 1) if saved and n in GRAPH else wanted)
    if (n == META or n in GRAPH) and saved:
        assert_published_edit(s, before, after)
        writes["composition_states"] = 1
        writes["sessions.current_state_id"] = 0
        if initial.version == 1:
            writes["approvals"] = 0
            with s.sessions._engine.connect() as c:
                assert c.execute(select(models.approvals_table.c.decision)).scalar_one() == "superseded"
    if n == FILE and applied:
        args = CALLS[n][k]
        target = args["blob_id"]
        row = changed[target]
        data = args["content"].encode()
        assert Path(files[target]["storage_path"]).read_bytes() == data
        details = replacement(args)
        keys = "created_from_message_id creating_model_identifier creating_model_version creating_provider creating_composer_skill_hash"
        provenance = {key: row[key] for key in keys.split()}
        assert all(provenance.values())
        authorship = {"created_by": "assistant", "creation_modality": "llm_generated", "creating_arguments_hash": stable_hash(args)}
        amended = files[target] | details | authorship | provenance
        bind = {"blob_id": target, "on_success": "main", "on_validation_failure": "discard", "options": {"schema": {"mode": "observed"}}}
        context = {"session_engine": s.sessions._engine, "session_id": str(s.sid), "data_dir": str(s.root)}
        async with acquire_compose_context(s.sessions, s.sid) as ctx:
            context.update(session_operation_context=ctx, session_operation_authority=s.sessions.session_operation_authority)
            result = inline.execute_tool("set_source_from_blob", bind, current, inline._catalog(), **context)
        assert result.success
        (review,) = result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
        assert review["status"] == "pending" and review["draft"] == args["content"]
        assert changed == files | {target: amended}
        assert new.contents["stored_files"] - old.contents["stored_files"] == {
            repr((str(Path(row["storage_path"]).relative_to(s.root / "blobs")), details["content_hash"])): 1
        }
        table = "proposal_blob_effect_receipts" if path == "accept" else "composer_tool_effect_receipts"
        writes.update(blobs=0, stored_files=0)
        writes[table] = 1
        with s.sessions._engine.connect() as c:
            receipt = c.execute(select(models.metadata.tables[table])).one()
        assert (receipt.tool_name, receipt.blob_id, receipt.arguments_hash) == (n, target, stable_hash(args))
        if path == "accept":
            assert receipt.accepted_event_id and receipt.accepted_at
            assert all(receipt.result_blob_snapshot[field] == value for field, value in details.items())
        else:
            assert receipt.result_snapshot == dict(details, blob_id=target, status="ready")
            assert receipt.result_hash == stable_hash(receipt.result_snapshot)
    for table in ("composition_states", "proposal_events", "composition_rejection_events"):
        assert old.contents[table] <= new.contents[table]
    assert changes(before, after) == writes


def finding(component: str, message: str, code: str = "") -> Row:
    row = {"component": component, "message": message, "severity": "high" if code else "medium"}
    return dict(row, error_code=code) if code else row


def reason(n: str, k: str) -> Row:
    a = CALLS[n][k]
    field, _, unknown, graph = INVALID[n]
    code = unknown if k == "unknown" else graph
    target = ""
    if n in OPEN_OPTIONS and k == "unknown":
        kind, target = {
            "set_source": ("source", "source:orders"),
            "set_output": ("sink", "output:main"),
            "upsert_node": ("transform", "node:prep"),
        }[n]
        msg = "output:main: " if kind == "sink" else ""
        msg += f"{kind} plugin selection is unavailable (plugin_not_installed): no plugin with this name is installed in this deployment"
    elif n in ("set_source", "set_output"):
        target = "source:" + a["source_name"] if n == "set_source" else "output:" + a["sink_name"]
        route = "on_validation_failure" if n == "set_source" else "on_write_failure"
        msg = (
            f"{route} requires an explicit non-empty failure choice. "
            "Supply 'discard' or an eligible named route; null and empty values are not choices."
        )
    elif n == "clear_source":
        target = "source:" + a[field]
        msg = "No source named 'absent' configured to clear."
        if k == "graph":
            msg = (
                "Edges reference this source: side. Repoint each with upsert_edge using the same ID or remove it with remove_edge, "
                "then retry clear_source."
            )
    elif n.startswith("remove_"):
        kind = n.removeprefix("remove_")
        msg = f"{kind.title()} '{a[field]}' not found."
        if kind != "edge":
            target = f"{kind}:{a[field]}"
    elif n == "upsert_node":
        target = "node:" + a["id"]
        if k == "missing":
            code = "node_not_found"
            msg = (
                "Node 'absent' not found. routing_only=true edits an existing transform; "
                "to add a step, call upsert_node without routing_only."
            )
        else:
            msg = (
                "upsert_node replaces the node, including its plugin configuration. For an existing configured "
                "transform, aggregation, or collector, explicitly supply plugin and complete author-owned options "
                "(get_pipeline_state(component='set_pipeline_arguments') gives the authoring payload). To change only a "
                "transform's input, on_success or on_error, send routing_only=true with id, node_type, input and the "
                "routes that change; its options stay as stored."
            )
    elif k == "conflict":
        code = "edge_route_conflict"
        msg = "Edge 'send' already expresses the 'on_success' sink route of 'step'. Update or remove edge 'send' instead of adding 'again'."
    else:
        msg = "Source edges must use 'on_success'; 'on_error' has no source runtime route."
    error = finding("rejected_mutation", msg, code)
    return dict(error, rejected_component=target) if target else error


def rejection(s: Any, n: str, k: str, wire: Row) -> None:
    table = models.composition_rejection_events_table
    with s.sessions._engine.connect() as c:
        row = c.execute(select(table).where(table.c.session_id == str(s.sid), table.c.tool_call_id == k)).one()
    assert (row.tool_name, row.composition_state_id) == (n, s.base.head)
    if k in SCHEMA:
        _, message, _ = schema_refusal(n, k)
        assert (row.error_code, row.message) == ("ToolArgumentError", message)
        assert json.loads(row.planner_payload) == {"error_class": "ToolArgumentError", "error_message": message}
    else:
        error = reason(n, k)
        assert (row.error_code, row.message) == (error["error_code"], error["message"])
        assert json.loads(row.planner_payload) == wire


def echo(state: CompositionState, affected: list[str]) -> Row:
    def component(x: SourceSpec | NodeSpec | OutputSpec) -> Row:
        base: Row = {"plugin": x.plugin, "options": deep_thaw(x.options), "description": x.description}
        if isinstance(x, SourceSpec):
            if "blob_ref" in x.options:
                base["blob_id"] = base["options"].pop("blob_ref")
                del base["options"]["path"]
                if "mode" in x.options:
                    assert base["options"].pop("mode") == "bind_source"
            return dict(base, on_success=x.on_success, on_validation_failure=x.on_validation_failure)
        if isinstance(x, OutputSpec):
            return dict(base, sink_name=x.name, on_write_failure=x.on_write_failure)
        blank: Row = dict.fromkeys(PARAMETERS["upsert_node"][2].split())
        del blank["routing_only"]
        return dict(blank | base, id=x.id, input=x.input, node_type=x.node_type, on_success=x.on_success, on_error=x.on_error)

    selected = {name.removeprefix("source:") for name in affected}
    result: Row = {
        "sources": {key: component(src) for key, src in state.sources.items() if key in selected},
        "nodes": [component(node) for node in state.nodes if node.id in selected],
        "outputs": [component(output) for output in state.outputs if output.name in selected],
    }
    if any(result.values()):
        result["edges"] = [asdict(edge) for edge in state.edges if selected.intersection((edge.from_node, edge.to_node))]
    return {key: value for key, value in result.items() if value}


def graph_answer(n: str, k: str, state: CompositionState, wire: Row) -> None:
    if k in SCHEMA:
        assert wire == schema_refusal(n, k)[0]
        return
    changed = expected(state, n, k)
    assert wire["version"] == changed.version
    paths = [
        finding(f"output:{name}", f"Output '{name}' (csv) has no path configured — cannot write to file.")
        for name in ("other", "main", "archive")
    ]
    errors: list[Row] = []
    warnings: list[Row] = []
    resolved: list[Row] = []
    affected: list[str] = []
    if k in FAIL:
        errors.append(reason(n, k))
    if k == "edit":
        affected = {
            "set_source": ["source:orders"],
            "clear_source": ["source"],
            "set_output": ["main"],
            "remove_output": ["main"],
            "upsert_node": ["prep", "source", "step"],
            "remove_node": ["prep", "source", "step"],
            "upsert_edge": ["step", "other"],
            "remove_edge": ["step", "main"],
        }[n]
        if n in ("set_output", "remove_output"):
            resolved.append(paths[1])
        if n == "remove_output":
            dangling = "Transform 'step' on_success 'main' is neither a sink nor a known connection."
            errors.append(finding("node:step", dangling, "transform_on_success_dangling"))
            missing = (
                "Source 'orders' on_validation_failure references 'main' which is not a configured output — "
                "validation failures will cause a pipeline build error."
            )
            errors.append(finding("source:orders", missing, "quarantine_unknown_output"))
        if n == "remove_edge":
            errors.append(finding("node:step", "Transform 'step' is missing required field 'on_success'.", "transform_missing_on_success"))
        if n in ("upsert_node", "remove_node"):
            dangling = "Source on_success 'raw' is neither a sink nor a known connection."
            errors.append(finding("source", dangling, "source_on_success_dangling"))
            warnings.append(finding("source", "Source on_success 'raw' does not match any node input or output — data may not flow."))
        unreachable = {"clear_source": ["prep"], "upsert_node": ["step", "prep"], "remove_node": ["step"]}
        for node in changed.nodes:
            if node.id in unreachable.get(n, []):
                missing = (
                    f"Node '{node.id}' input '{node.input}' is not reachable from any runtime connection "
                    "(source.on_success, node.on_success/on_error, routes, or fork_to)."
                )
                errors.append(finding(f"node:{node.id}", missing, "node_input_not_reachable"))
    assert wire["affected_nodes"] == affected and ("data" in wire) is (k == "stage")
    validation = wire["validation"]
    if n == "set_source" and k == "edit":
        # known fault: the null source emits no rows from which to discover columns.
        note = "Source 'orders' has no explicit schema. Downstream field references depend on runtime column names."
        assert validation["suggestions"] == [{"component": "source:orders", "severity": "low", "message": note}]
    assert validation["is_valid"] is (not errors) and validation["errors"] == errors
    assert validation["warnings"] == warnings + [w for w in paths if w not in resolved]
    applied = echo(changed, affected)
    assert wire["applied_component"] == applied if applied else "applied_component" not in wire
    if k == "edit":
        assert wire["validation_delta"] == {
            "new_errors": errors,
            "resolved_errors": [],
            "new_warnings": warnings,
            "resolved_warnings": resolved,
        }
    else:
        assert "validation_delta" not in wire


def answer(n: str, k: str, state: CompositionState, wire: Row) -> None:
    assert wire["success"] is (k not in (*REJECT, *FAIL))
    if n in GRAPH:
        graph_answer(n, k, state, wire)
        return
    if k in REJECT:
        if n == META:
            assert wire == meta.REFUSALS["blank-name" if k == "blank" else k].body()
        else:
            assert wire["error_code"] == "schema_validation"
        return
    assert wire["version"] == expected(state, n, k).version and wire["affected_nodes"] == []
    if k in FAIL:
        (error,) = wire["validation"]["errors"]
        assert "not found" in error["message"] if k == "unknown" else error["error_code"] == "blob_bound_update"
        return
    contract = _DECLARATIONS_BY_NAME[n].response_contract
    assert isinstance(contract, MutationResponseContract)
    (model,) = contract.success
    model.model_validate(wire["data"])
    args = CALLS[n][k]
    if n == META:
        assert wire["data"] == meta.Edit(**args["patch"]).receipt(state.metadata)
    else:
        assert wire["data"] == dict(blob_id=args["blob_id"], filename="orders.csv", mime_type="text/csv", **replacement(args))


async def check(s: Any, n: str, path: str, out: Row, doc: Row) -> None:
    (variant,) = blocks.unfold(doc["web"])
    base = {step["case"]: step["answer"] for step in variant["steps"]}
    state = draft(n)
    provider = path in PROVIDERS
    stage = path.startswith("stage")
    assert list(base) == list(CALLS[n])
    assert list(out) == [k for k in CALLS[n] if not stage or k not in ("same", "clear")]
    for k, (before, after, inv, wire) in out.items():
        args = CALLS[n][k]
        waiting = stage and k == "edit"
        same_draft(before[0], draft(n) if path in DIRECT else state)
        if path != "mcp":
            writes = {}
            if provider or (n == FILE and k != "extra"):
                writes = {"quota_provider_attempts.reserved_or_settled": 1, "token_usage_ledger.added": 1}
            if provider:
                # The third consecutive refusal earns one persisted drift hint.
                hint = k == "bound" or (n in GRAPH and k in ("unknown", "kind"))
                writes.update({"chat_messages.added": 7 if hint else 6, "sessions.updated_at": 0})
                if k in (*REJECT, *FAIL):
                    writes["composition_rejection_events"] = 1
                    if n in GRAPH:
                        rejection(s, n, k, wire)
                if waiting:
                    writes.update(composition_proposals=1, proposal_events=1)
            await effect(s, n, k, path, before, after, writes)
        want = base[k].copy()
        if waiting:
            assert wire["data"]["status"] == "APPROVAL_REQUIRED" and wire["data"]["tool_name"] == n
            assert wire["data"]["proposal_id"] == inv.staged_proposal_id
            assert all(
                word in wire["data"]["message"] for word in ("has not been applied", "unchanged current pipeline", "accepts or rejects")
            )
            if n in GRAPH:
                graph_answer(n, "stage", state, wire)
                with s.sessions._engine.connect() as c:
                    proposal = c.execute(select(models.composition_proposals_table)).one()
                summary = "Set the pipeline source to null." if n == "set_source" else f"Apply composer tool {n}."
                assert proposal.summary.splitlines() == [summary, *CHANGES[n]]
                message = (
                    "The proposal is recorded and awaits human approval; it has not been applied. This result's "
                    "validation describes the unchanged current pipeline and does not validate the proposed change. "
                    "Send no further pipeline changes until the user accepts or rejects this proposal."
                )
                data = {"status": "APPROVAL_REQUIRED", "proposal_id": proposal.id, "tool_name": n, "summary": summary, "message": message}
                prior = base["graph"]["validation"] | {"is_valid": True, "errors": []}
                want = {"success": True, "data": data, "version": state.version, "affected_nodes": [], "validation": prior}
            else:
                del want["validation_delta"]
                # The Web recording is for the applied edit. Approval is still pending here.
                assert "draft_changes" not in wire
                del want["draft_changes"]
                want.update(data=wire["data"], version=state.version)
        else:
            answer(n, k, state, wire)
            if stage and n == FILE and k in FAIL:
                del want["validation_guidance"]
            if path == "mcp":
                if k in REJECT:
                    args = read.REDACTED | {"field_count": len(args)}
                else:
                    args = recorded_call(n, args)[0]
                    wanted = expected(state, n, k)
                    want["state"] = wanted.to_dict()
                    assert tuple(wire["state"]["sources"]) == tuple(wanted.sources)
        if inv is None:
            assert path in DIRECT[:-1]
        else:
            assert inv.tool_name == n and inv.version_before == state.version
            assert inv.version_after == (None if k in REJECT else wire["version"])
            status = "arg_error" if k in REJECT else "failed" if k in FAIL else "success"
            stamps = {
                "strict": n not in OPEN_OPTIONS if path.endswith("strict") else None,
                "conform": (k not in SCHEMA or (k == "empty" and path.endswith("strict"))) if provider else None,
            }
            receipt = {"args": args, "status": status, "result": wire, "hit": False, **stamps}
            assert obs._json(read.receipt(inv)) == obs._json(receipt)
            assert inv.result_hash == sha256(inv.result_canonical.encode()).hexdigest()
            assert inv.arguments_hash == sha256(inv.arguments_canonical.encode()).hexdigest()
        assert obs._json(wire) == obs._json(want)
        if not stage:
            state = expected(state, n, k)


@pytest.mark.asyncio
@pytest.mark.parametrize(("n", "path"), [(n, p) for n in CALLS for p in (*PROVIDERS, *DIRECT, "mcp") if p != "mcp" or n != FILE])
async def test_edit(n: str, path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    # Check the Web effect before the registrar's static wire census.
    if path != "web":
        live = request.getfixturevalue("live")
    if path == "mcp":
        await check(None, n, path, await sdk(tmp_path, n, live, monkeypatch), document(n))
        return
    catalog = request.getfixturevalue("web_catalog") if path == "web" else live[1]._full
    monkeypatch.setattr(routes, "create_catalog_service", lambda: catalog)
    async with approval.approval_session(tmp_path, web._STRICT if path.endswith("strict") else ToolContractDialect.NONE, draft(n)) as s:
        seed(s, assistant=n == FILE)
        same_draft(s.draft, draft(n))
        if path in DIRECT:
            out = await python(s, n, path, live, monkeypatch)
        else:
            calls = {k: v for k, v in CALLS[n].items() if not path.startswith("stage") or k not in ("same", "clear")}
            with pytest.MonkeyPatch.context() as patch:
                out = await send(s, n, path, calls, patch)
        if path == "web":
            existing = read.HERE / f"{n}.json"
            doc = document(n) if existing.exists() else {}
            fresh = doc | {"web": recording(out)}
            await check(s, n, path, out, fresh)
            live = request.getfixturevalue("live")
            if n in GRAPH:
                fresh["teaching"] = read.reviewed(n, graph_teaching(n, live[0]))
            if obs._json(fresh) != obs._json(doc):
                candidate = tmp_path / existing.name
                candidate.write_text(json.dumps(fresh, ensure_ascii=False, indent=None if n in GRAPH else 2) + "\n")
                pytest.fail(f"Review changed recording at {candidate}")
        else:
            await check(s, n, path, out, document(n))
        if path == "stage":
            await decide(s, n, "twice", monkeypatch)
    if path == "stage_strict":
        await restart(s, n, tmp_path, monkeypatch)


async def decide(s: Any, n: str, case: str, patch: pytest.MonkeyPatch) -> None:
    rows, events = models.composition_proposals_table, models.proposal_events_table
    ss = s.sessions
    if case == "arguments":
        args = CALLS[n]["extra"]
        async with acquire_compose_context(ss, s.sid) as ctx:
            msg = await ss.add_message(s.sid, "user", "Edit.", writer_principal="route_user_message", session_operation_context=ctx)
        info: Row = {"tool_name": n, "tool_call_id": "edit", "summary": "Edit", "rationale": "Requested", "affects": ("graph",)}
        info.update(arguments_json=args, actor="composer-web:user:alice", base_state_id=UUID(s.base.head))
        info.update(user_message_id=msg.id, tool_arguments_hash=stable_hash(args), composer_skill_hash=stable_hash("test"))
        info.update(composer_model_identifier="test", composer_model_version="1", composer_provider="test")
        if n in (FILE, "set_source"):
            # The manifest refuses these before staging. The ordinary
            # argument error is exercised at dispatch by test_edit.
            with pytest.raises(ValidationError):
                staged_display(n, args)
            with ss._engine.connect() as c:
                previous = c.execute(select(events)).all()
            with pytest.raises(AuditIntegrityError, match="Stored tool proposal has malformed arguments"):
                await routes._create_test_composition_proposal(ss, session_id=s.sid, arguments_redacted_json={}, **info)
            with ss._engine.connect() as c:
                assert c.execute(select(rows)).first() is None
                assert c.execute(select(events)).all() == previous
            return
        info["arguments_redacted_json"] = staged_display(n, args)
        await routes._create_test_composition_proposal(ss, session_id=s.sid, **info)
    if case == "stale":
        await routes._save_test_composition_state(ss, s.sid, s.seed, provenance="session_seed")
    with ss._engine.begin() as c:
        row = c.execute(select(rows)).one()
        created = c.execute(select(events).where(events.c.event_type == "proposal.created")).one()
        if case == "row":
            c.execute(update(rows).values(arguments_json={"different": True}))
        if case == "event":
            c.execute(
                update(events).where(events.c.id == created.id).values(payload=created.payload | {"private_arguments_hash": "0" * 64})
            )
    stored = row.arguments_json
    assert row.base_state_id == s.base.head and row.tool_name == n and row.status == "pending"
    assert obs._json(stored) == obs._json(CALLS[n]["extra" if case == "arguments" else "edit"])
    assert row.tool_arguments_hash == stable_hash(stored)
    assert created.proposal_id == row.id and created.actor == "composer-web:user:alice"
    canonical = created.payload["admission"]["canonical"]
    digest = json.loads(canonical)["arguments_hash"]
    if n in GRAPH:
        keys = PARAMETERS[n][2].split()
        defaults: Row = {"source_name": "source", "routing_only": False}
        values = {key: stored[key] if key in stored else defaults.get(key) for key in keys}
        admitted = {"values": values, "supplied_paths": [[key] for key in keys if key in stored]}
        assert digest == stable_hash(stored if case == "arguments" else admitted)
    else:
        assert digest == staged_admission(n, stored, session_id=s.sid).arguments_hash
    calls = []
    execute = vars(proposals)["execute_tool"]

    def observe(name: str, received: Any, *a: Any, **kw: Any) -> Any:
        calls.append(name)
        assert name == n and obs._json(received.to_wire()) == obs._json(stored)
        assert kw["validate_arguments"] is True and kw["tool_arguments_hash"] == row.tool_arguments_hash
        assert kw["effect_origin"] == ProposalAcceptance(UUID(row.id))
        cap = kw["admission"]
        assert cap._expected.canonical == canonical and cap.operation is None
        result = execute(name, received, *a, **kw)
        assert (cap.operation.arguments_hash if cap.operation else None) == (None if case == "arguments" else digest)
        if n in GRAPH:
            same_draft(result.updated_state, expected(draft(n), n, "extra" if case == "arguments" else "edit"))
            if case == "arguments":
                assert result.to_dict()["data"] == schema_refusal(n, "extra")[0]
        wire = result.to_dict()
        (base,) = blocks.unfold(document(n)["web"])
        reference = next(r["answer"] for r in base["steps"] if r["case"] == ("extra" if case == "arguments" else "edit"))
        assert obs._json(wire["data"] if case == "arguments" else wire) == obs._json(reference)
        if case != "arguments":
            answer(n, "edit", s.draft, wire)
        return result

    patch.setattr(proposals, "execute_tool", observe)
    url = f"/api/sessions/{s.sid}/proposals/{row.id}/accept"
    first = None
    for again in range(2 if case in ("twice", "arguments") else 1):
        before = await picture(s)
        try:
            reply = await s.client.post(url, json={"draft_hash": "unrelated"})
            code, body = reply.status_code, reply.json()
        except AuditIntegrityError:
            code, body = None, None
        after = await picture(s)
        with ss._engine.connect() as c:
            final = c.execute(select(rows)).one()
            history = c.execute(select(events).where(events.c.proposal_id == row.id).order_by(events.c.created_at)).all()
        assert final.arguments_json == ({"different": True} if case == "row" else stored)
        writes = {"session_operation_fences": 0}
        if case in ("row", "event", "stale"):
            assert final.status == "pending" and final.committed_state_id is None and len(history) == 1
            assert not calls
            if case == "stale":
                assert code == 409 and body["detail"]["error_type"] == "proposal_base_state_changed"
            else:
                assert code is None and body is None
        else:
            refused = case == "arguments"
            assert calls == [n]
            assert final.arguments_json == stored and final.status == ("rejected" if refused else "committed")
            original, event = history
            assert original == created
            expected_event = (
                ("proposal.rejected", "system:auto_reject_validation_failed:user:alice") if refused else ("proposal.accepted", "user:alice")
            )
            assert (event.event_type, event.actor) == expected_event
            if again:
                if n == FILE and not refused:
                    assert code == 200 and body == first
                else:
                    assert code == 409 and body == {"detail": "Only pending proposals can be accepted."}
            else:
                writes.update(composition_proposals=0, proposal_events=1)
                if refused:
                    assert code == 422 and final.committed_state_id is None
                    assert body["detail"]["validation_errors"][0]["error_code"] == "schema_validation"
                else:
                    assert code == 200 and body["audit_event_id"] == event.id and body["id"] == row.id
                    assert body["committed_state_id"] == final.committed_state_id == str((await ss.get_current_state(s.sid)).id)
                    assert json.loads(event.payload["admission"]["canonical"])["arguments_hash"] == digest
                first = body
        applied = case in ("twice", "restart") and not again
        await effect(s, n, "edit" if applied else "extra", "accept", before, after, writes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "n"),
    [("arguments", n) for n in CALLS]
    + [(case, n) for case in ("stale", "row", "event") for n in (META, FILE)]
    + [("endpoint", "upsert_edge")],
)
async def test_decision(n: str, case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: Any) -> None:
    monkeypatch.setattr(routes, "create_catalog_service", lambda: live[1]._full)
    async with approval.approval_session(tmp_path, ToolContractDialect.NONE, draft(n)) as s:
        seed(s, assistant=n == FILE)
        if case == "endpoint":
            # A standalone proposal cannot rely on a later tool call to
            # supply an endpoint. In-progress edits can refer forward.
            args = dict(EDIT[n], id="feed", from_node="source", to_node="absent")
            with pytest.MonkeyPatch.context() as patch:
                call = await send(s, n, "stage", {case: args}, patch)
            before, after, inv, wire = call[case]
            assert inv.status.value == "failed" and inv.staged_proposal_id is None
            assert json.loads(inv.arguments_canonical) == args and json.loads(inv.result_canonical) == wire
            assert wire["success"] is False and wire["version"] == draft(n).version and wire["affected_nodes"] == []
            first = wire["validation"]["errors"][0]
            assert first["error_code"] == "checkpoint_ineligible" and "edge_unknown_node" in first["message"]
            assert before[0] == after[0] == draft(n)
            assert changes(before, after) == {
                "chat_messages.added": 6,
                "sessions.updated_at": 0,
                "composition_rejection_events": 1,
                "quota_provider_attempts.reserved_or_settled": 1,
                "token_usage_ledger.added": 1,
            }
            return
        if case != "arguments":
            with pytest.MonkeyPatch.context() as patch:
                await send(s, n, "stage", {"edit": EDIT[n]}, patch)
        await decide(s, n, case, monkeypatch)


async def restart(s: Any, n: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'route-sessions.db'}")
    try:
        app, ss = routes._session_app(tmp_path, engine, "alice", 10 * 1024 * 1024, False)
        store.record_retired_approvals(ss)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await decide(replace(s, client=client, sessions=ss), n, "restart", monkeypatch)
    finally:
        engine.dispose()


@pytest.mark.parametrize("n", CALLS)
def test_teaching(n: str, live: Any) -> None:
    registry = live[0]
    proofs = document(n)["teaching"]
    assert [text for text, _, _ in proofs] == teaching(n, registry)
    if n in GRAPH:
        (bullet,) = [text for text, check, _ in proofs if check == "test_teaching"]
        assert bullet.startswith("- **Build / edit:** ")
        names = bullet.split("`")[1::2]
        assert n in names and set(names) <= set(registry.flat)
        assert all(is_mutation_tool(name) and name in registry.proposal for name in names)
        checks_used = {
            "effect",
            "send",
            "rejection",
            "schema_refusal",
            "test_upsert_preserves_omitted_existing_choice_and_rejects_null_empty",
        }
        assert {text: (check, source) for text, check, source in proofs if check in checks_used} == evidence(n)
        for text, check, source in proofs:
            assert source.strip() or check == "advice"
            if text == bullet or text in evidence(n):
                continue
            if check == "known":
                assert any(key in text and line == source for key, line in KNOWN[n].items())
            else:
                assert check in ("open", "advice")
                assert not any(key in text for key in KNOWN.get(n, {}))
        (record,) = blocks.unfold(document(n)["web"])
        for step in record["steps"]:
            start = draft(n)
            k = step["case"]
            assert step["arguments"] == CALLS[n][k]
            same_draft(CompositionState.from_dict(step["before"]), start)
            same_draft(CompositionState.from_dict(step["after"]), replace(expected(start, n, k), version=1 + int(k == "edit")))
            answer(n, k, start, step["answer"])
        assert n in registry.web_none and n in registry.web_strict and n in registry.proposal and n in registry.mcp
        surfaces = executable_surfaces(registry, n)
        assert {s.member.path for s in surfaces} == {EntryPath.DIRECT, EntryPath.WEB, EntryPath.APPROVAL_REPLAY, EntryPath.MCP}
        assert len(surfaces) == len(DIRECT) + len(PROVIDERS) + 2
        schema = _dispatch._closed_root_schema(n)
        assert schema["additionalProperties"] is False
        props = schema["properties"]
        _, required, declared = PARAMETERS[n]
        assert set(props) == set(declared.split()) == set(_DECLARATIONS_BY_NAME[n].binding.model.model_fields)
        assert set(schema["required"]) == set(required.split()) <= set(EDIT[n]) <= set(props)
        if n == "clear_source":
            assert props["source_name"]["default"] == "source" and props["source_name"]["minLength"] == 1
        if n == "upsert_edge":
            assert props["edge_type"]["enum"] == ["on_success", "on_error", "route_true", "route_false", "fork"]
            assert schema["examples"] == [EXAMPLE]
        if n == "upsert_node":
            assert props["node_type"]["enum"] == ["transform", "gate", "aggregation", "coalesce", "row_union", "queue", "collector"]
        return
    checks = [effect, effect, effect, answer, answer, answer, test_teaching, effect, effect, effect, answer, answer, test_teaching]
    if n == FILE:
        checks = [test_prompt, test_prompt, test_prompt, effect, answer, test_teaching, test_prompt, effect, effect]
    for (_, test, source), proof in zip(proofs, checks, strict=True):
        assert source.strip() and test == proof.__name__
    assert n in registry.proposal and (n in registry.mcp) == (n == META)
    bullet = next(text for text, _, _ in proofs if text.startswith("- **"))
    assert all(t in registry.flat for t in bullet.split("`")[1::2])
    assert set(_dispatch._closed_root_schema(n)["properties"]) == set(EDIT[n])


blob_env = inline.blob_env


def test_prompt(blob_env: Any) -> None:
    env = blob_env
    new = inline._create_blob(env, content="Assistant-authored prompt", llm_authored=True)
    with env["engine"].connect() as c:
        file = _row_to_blob_record(c.execute(select(models.blobs_table)).one())
    options = {"data_dir": env["data_dir"], "session_id": env["session_id"], "session_engine": env["engine"]}
    options.update(session_operation_context=env["operation"], session_operation_authority=env["authority"])
    args = {"blob_id": str(file.id), "field_path": "node:classify.options.prompt_template"}
    state = inline.execute_tool("wire_blob_inline_ref", args, inline._inline_ref_state(), inline._catalog(), **options).updated_state
    prompt = state.nodes[0].options
    assert new.success and prompt["prompt_template"]["blob_ref"] == str(file.id)
    assert any(r["kind"] == "llm_prompt_template" and r["status"] == "pending" for r in prompt[INTERPRETATION_REQUIREMENTS_KEY])
    path = Path(file.storage_path)
    before = path.read_bytes()
    options.update(user_message_id="user-message-1", user_message_content="new")
    refused = inline.execute_tool(FILE, {"blob_id": str(file.id), "content": "new"}, state, inline._catalog(), **options)
    assert not refused.success and path.read_bytes() == before
    for mime in ("application/pdf", "image/png"):
        assert blobs._blob_update_type_refusal(state, replace(file, mime_type=mime)) is not None
    arms = _dispatch._closed_root_schema("change_substring")["properties"]["target"]["anyOf"]
    assert [arm["properties"]["kind"]["const"] for arm in arms] == ["node_option", "prompt_part"]
