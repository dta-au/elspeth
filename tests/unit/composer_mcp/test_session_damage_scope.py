"""One unreadable session file is refused; every other session on the same server keeps working."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp.server import Server
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent

from elspeth.composer_mcp import server as composer
from elspeth.web.dependencies import create_catalog_service

_DAMAGED = "aaaaaaaaaaaa"
_HEALTHY = "bbbbbbbbbbbb"
_ROWS = [{"kind": "vague_term", "user_term": "cool", "draft": "Rate each row for how cool it is."}]


def _stored(requirements: object) -> dict[str, Any]:
    options: dict[str, object] = {"schema": {"mode": "observed"}}
    if requirements is not None:
        options["interpretation_requirements"] = requirements
    return {
        "version": 3,
        "metadata": {"name": "stored", "description": ""},
        "sources": {},
        "nodes": [
            {
                "id": "n1",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "out",
                "on_error": "discard",
                "options": options,
            }
        ],
        "edges": [],
        "outputs": [],
    }


def _write_sessions(scratch: Path, damage: object = "junk") -> tuple[Path, Path]:
    damaged, healthy = scratch / f"{_DAMAGED}.json", scratch / f"{_HEALTHY}.json"
    damaged.write_text(json.dumps(_stored(damage)), encoding="utf-8")
    healthy.write_text(json.dumps(_stored(None)), encoding="utf-8")
    return damaged, healthy


def _server(scratch: Path) -> Server:
    data = scratch / "data"
    data.mkdir()
    return composer._build_stdio_server(create_catalog_service(), scratch, data)


async def _call(server: Server, name: str, /, **arguments: object) -> CallToolResult:
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(result, CallToolResult)
    return result


def _text(result: CallToolResult) -> str:
    (item,) = result.content
    assert isinstance(item, TextContent)
    return item.text


async def _ok(server: Server, name: str, /, **arguments: object) -> dict[str, Any]:
    result = await _call(server, name, **arguments)
    assert not result.isError, _text(result)
    body = json.loads(_text(result))
    assert isinstance(body, dict) and body["success"] is True
    return body


def _named(name: str) -> str:
    return json.dumps({**_stored(None), "metadata": {"name": name, "description": ""}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("[" * 200_000, "invalid JSON"),
        ('{"a":' * 200_000, "invalid JSON"),
        ('{"version":' + "9" * 5_000 + "}", "invalid JSON"),
        (_named("\ud800"), "not canonical JSON"),
        (json.dumps({**_stored(None), "version": 10**30}), "not canonical JSON"),
        (json.dumps(_stored(None)).replace('"observed"', "NaN"), "not canonical JSON"),
    ],
    ids=["deep-array", "deep-object", "long-integer", "lone-surrogate", "large-version", "not-a-number"],
)
async def test_unreadable_session_file_blocks_only_itself(tmp_path: Path, content: str, reason: str) -> None:
    damaged, _healthy = _write_sessions(tmp_path)
    damaged.write_text(content, encoding="utf-8")
    server = _server(tmp_path)

    listed = await _ok(server, "list_sessions")
    assert [row["session_id"] for row in listed["data"]["sessions"]] == [_HEALTHY]

    refused = await _call(server, "load_session", session_id=_DAMAGED)
    assert refused.isError
    assert _text(refused).startswith(f"Corrupt session file for {_DAMAGED}: {reason}")
    assert "9" * 100 not in _text(refused)

    await _ok(server, "load_session", session_id=_HEALTHY)
    assert damaged.read_text(encoding="utf-8") == content
