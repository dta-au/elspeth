"""Executable exception-field obligations at the Composer MCP server's damage refusal."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from mcp.server import Server
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent

from elspeth.composer_mcp import server as composer
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.dependencies import create_catalog_service

_SESSIONS = ("aaaaaaaaaaaa", "bbbbbbbbbbbb")
_STORED: dict[str, Any] = {
    "version": 3,
    "metadata": {"name": "stored", "description": ""},
    "sources": {},
    "nodes": [],
    "edges": [],
    "outputs": [],
}


async def _call(server: Server, name: str, /, **arguments: object) -> tuple[bool, str]:
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(result, CallToolResult)
    (item,) = result.content
    assert isinstance(item, TextContent)
    return result.isError, item.text


async def _find_damage(damaged: str, other: str, *, confined: bool) -> tuple[str, bool]:
    """Raise one audit fault while ``damaged`` is loaded; return the answer and whether ``other`` still loads."""
    with TemporaryDirectory() as root:
        scratch = Path(root)
        (scratch / "data").mkdir()
        for session_id in _SESSIONS:
            (scratch / f"{session_id}.json").write_text(json.dumps(_STORED), encoding="utf-8")
        server = composer._build_stdio_server(create_catalog_service(), scratch, scratch / "data")
        load_failed, text = await _call(server, "load_session", session_id=damaged)
        assert not load_failed, text
        fault = AuditIntegrityError("fixed diagnostic", damaged_session_state=confined)
        with patch.object(composer, "execute_tool", side_effect=fault):
            failed, answer = await _call(server, "get_pipeline_state")
        assert failed, "an audit fault must never look like success"
        other_failed, _ = await _call(server, "load_session", session_id=other)
        return answer, not other_failed


def exercise_damaged_session_state() -> None:
    """Only the field differs between the two faults: one session is refused, or the whole server stops."""
    damaged, other = _SESSIONS
    answer, other_loads = asyncio.run(_find_damage(damaged, other, confined=True))
    assert json.loads(answer)["code"] == "session_damaged"
    assert other_loads, "damage inside one session must leave the others usable"
    answer, other_loads = asyncio.run(_find_damage(damaged, other, confined=False))
    assert "session_damaged" not in answer
    assert not other_loads, "damage of unknown reach must stop the server"


def exercise_damaged_session_id() -> None:
    """The client learns which of two sessions is refused."""
    for damaged, other in (_SESSIONS, _SESSIONS[::-1]):
        answer, _ = asyncio.run(_find_damage(damaged, other, confined=True))
        assert json.loads(answer)["session_id"] == damaged
