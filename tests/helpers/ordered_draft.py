"""A pipeline draft whose sources, branches and routes are named in an order that is not alphabetical.

The order has an effect in the run: ``zeta`` is read before ``alpha``, and in
the merge ``union`` the last branch gives the value of a field that several
branches carry.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import structlog
from sqlalchemy import Engine

from elspeth.composer_mcp.server import McpConfiguredRootAuthority, _dispatch_tool
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.state import CompositionState, PipelineMetadata, ValidationSummary
from elspeth.web.composer.tools import ToolResult
from elspeth.web.composer.turn_audit import _state_payload_for_compose_turn
from elspeth.web.composer.turn_effects import TurnEvidence
from elspeth.web.sessions._persist_payload import RedactedToolRow
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import FencedComposeTurnHarness, acquire_compose_context

DECLARED_ORDER = {
    "sources": ["zeta", "alpha"],
    "coalesce": ["b", "a"],
    "row_union": ["d", "c"],
    "routes": ["z", "a"],
}

_OBSERVED = {"mode": "observed"}


def ordered_document(root: Path, *, note: str = "", row_union: bool = True) -> dict[str, Any]:
    """The arguments of ``set_pipeline``; ``note`` fills the description of each step, to make the draft long.

    A changed order of the branches of a ``row_union`` is refused when it is
    submitted; without that step nothing says that the order has changed.
    """

    def source(name: str, on_success: str) -> dict[str, Any]:
        options = {"path": str(root / "in" / f"{name}.csv"), "schema": _OBSERVED}
        return {"plugin": "csv", "on_success": on_success, "on_validation_failure": "discard", "options": options}

    def gate(node_id: str, reads: str, condition: str, routes: dict[str, str], fork_to: list[str] | None = None) -> dict[str, Any]:
        node = {"id": node_id, "node_type": "gate", "input": reads, "condition": condition, "routes": routes, "on_error": "discard"}
        return node if fork_to is None else {**node, "fork_to": fork_to}

    def step(node_id: str, reads: str, on_success: str, target: str = "v") -> dict[str, Any]:
        """Writes its own name into ``target``."""
        return {
            "id": node_id,
            "node_type": "transform",
            "plugin": "value_transform",
            "input": reads,
            "on_success": on_success,
            "on_error": "discard",
            "options": {"schema": _OBSERVED, "operations": [{"target": target, "expression": f"'{node_id}'"}]},
            "description": f"Writes its name. {note}",
        }

    def output(name: str) -> dict[str, Any]:
        options = {
            "path": str(root / "outputs" / f"{name}.json"),
            "schema": _OBSERVED,
            "mode": "write",
            "collision_policy": "auto_increment",
        }
        return {"sink_name": name, "plugin": "json", "on_write_failure": "discard", "options": options}

    to_all = {"true": "fork", "false": "merged"}
    united = [
        gate("fork_union", "to_union", "True", to_all, ["d", "c"]),
        step("n_d", "d", "d2"),
        step("n_c", "c", "c2"),
        {"id": "union", "node_type": "row_union", "input": "d2", "on_success": "released", "branches": {"d": "d2", "c": "c2"}},
        step("after_union", "released", "united", "last_step"),
    ]
    return {
        "sources": {"zeta": source("zeta", "rows"), "alpha": source("alpha", "other")},
        "nodes": [
            gate("pick", "rows", "row['kind']", {"z": "to_merge", "a": "to_union" if row_union else "united"}),
            gate("fork_merge", "to_merge", "True", to_all, ["b", "a"]),
            step("n_b", "b", "b2"),
            step("n_a", "a", "a2"),
            {
                "id": "merge",
                "node_type": "coalesce",
                "input": "b2",
                "on_success": "merged",
                "branches": {"b": "b2", "a": "a2"},
                "policy": "require_all",
                "merge": "union",
            },
            *(united if row_union else []),
            step("copy_alpha", "other", "copied", "last_step"),
        ],
        "edges": [],
        "outputs": [output("merged"), output("united"), output("copied")],
        "metadata": {"name": "declared order", "description": "Names in reverse."},
    }


def order_of(state: CompositionState) -> dict[str, list[str]]:
    data = state.to_dict()
    nodes = {node["id"]: node for node in data["nodes"]}
    return {
        "sources": list(data["sources"]),
        "coalesce": list(nodes["merge"]["branches"]),
        "row_union": list(nodes["union"]["branches"]),
        "routes": list(nodes["pick"]["routes"]),
    }


def submit(document: dict[str, Any], catalog: CatalogService, root: Path) -> CompositionState:
    """``set_pipeline`` as the MCP server runs it, on an empty draft."""
    empty = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    result = _dispatch_tool("set_pipeline", document, empty, catalog, root, mcp_root_authority=McpConfiguredRootAuthority(root))
    assert result["success"], result["validation"]
    return CompositionState.from_dict(result["state"])


def read_in_pages(state: CompositionState, catalog: CatalogService, root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The pages of the ``set_pipeline`` arguments of a draft, and the document that they give together."""
    pages: list[dict[str, Any]] = []
    arguments: dict[str, Any] = {"component": "set_pipeline_arguments", "field_path": "", "offset_chars": 0}
    while True:
        result = _dispatch_tool(
            "get_pipeline_state", dict(arguments), state, catalog, root, mcp_root_authority=McpConfiguredRootAuthority(root)
        )
        assert result["success"], result
        page = result["data"]
        pages.append(page)
        if page["next_offset_chars"] is None:
            return pages, json.loads("".join(part["content"] for part in pages))
        arguments |= {"offset_chars": page["next_offset_chars"], "expected_sha256": page["sha256"]}


def in_another_order(state: CompositionState, part: str) -> CompositionState:
    """``state`` with only its sources, or only the branches of the merge with this id, named the other way round."""
    data = state.to_dict()
    owner, key = (data, "sources") if part == "sources" else (next(node for node in data["nodes"] if node["id"] == part), "branches")
    owner[key] = dict(reversed(owner[key].items()))
    return CompositionState.from_dict(data)


async def saved_turn(before: CompositionState, after: CompositionState, engine: Engine) -> TurnEvidence:
    """What a turn that turns ``before`` into ``after`` knows, once the real session store has saved it."""
    user = str(uuid4())
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=user)
    service = FencedComposeTurnHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test.saved-turn"))
    session = await service.create_session(user, "Saved turn", "local")
    async with acquire_compose_context(service, session.id) as context:
        evidence = TurnEvidence(
            session_id=str(session.id),
            session_operation_context=context,
            request_id="request",
            request="Turn the order round",
            initial_state_id=None,
            initial_state=before,
        )
        result = ToolResult(success=True, updated_state=after, validation=ValidationSummary(True, ()), affected_nodes=())
        outcome = await service._run_sync(
            lambda: service.persist_compose_turn(
                session_id=str(session.id),
                assistant_content="Done.",
                redacted_assistant_tool_calls=({"id": "turn", "function": {"name": "set_pipeline"}},),
                redacted_tool_rows=(RedactedToolRow("turn", "{}", _state_payload_for_compose_turn(result)),),
                parent_composition_state_id=None,
                expected_current_state_id=None,
                writer_principal="compose_loop",
                plugin_crash_pending=False,
                session_operation_context=context,
            )
        )
    evidence.accept_checkpoint(outcome.checkpoint, expected_state=after, tool_call_ids=("turn",), assistant_message_id=outcome.assistant_id)
    return evidence


async def stored_and_reloaded(state: CompositionState, engine: Engine) -> CompositionState:
    """The draft after the real session store has written and read it."""
    user = str(uuid4())
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=user)
    service = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test.declared-order"))
    session = await service.create_session(user, "Declared order", "local")
    saved = state.to_dict()
    data = CompositionStateData(
        sources=saved["sources"],
        nodes=saved["nodes"],
        edges=saved["edges"],
        outputs=saved["outputs"],
        metadata_=saved["metadata"],
        is_valid=True,
        validation_errors=None,
    )
    async with acquire_compose_context(service, session.id) as context:
        await service.save_composition_state(session.id, data, provenance="session_seed", session_operation_context=context)
    record = await service.get_current_state(session.id)
    assert record is not None
    return state_from_record(record)
