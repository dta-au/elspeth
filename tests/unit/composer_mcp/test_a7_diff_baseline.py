"""MCP pipeline diffs use the last successfully checked-out baseline."""

import json
from pathlib import Path

import pytest

from elspeth.composer_mcp.session import SessionManager
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from tests.unit.composer_mcp.test_working_revision import _call, _server

_FIRST_SESSION = "aabbccddeeff"
_SECOND_SESSION = "112233445566"
_MISSING_SESSION = "ffeeddccbbaa"


def _save_session(path: Path, session_id: str, name: str, version: int) -> None:
    SessionManager(path).save(
        session_id,
        CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(name=name), version=version),
    )


@pytest.mark.asyncio
async def test_refused_load_keeps_edited_metadata_in_diff(tmp_path: Path) -> None:
    _save_session(tmp_path, _FIRST_SESSION, "Saved pipeline", 3)
    server = _server(tmp_path)

    loaded = json.loads(await _call(server, "load_session", {"session_id": _FIRST_SESSION}))
    assert loaded["success"], loaded
    edited = json.loads(await _call(server, "set_metadata", {"patch": {"name": "Edited pipeline"}}))
    assert edited["success"], edited
    before = json.loads(await _call(server, "diff_pipeline", {}))
    assert before["success"] and before["data"]["metadata_changed"] is True, before
    assert before["data"]["from_version"] == 3, before

    refused = json.loads(await _call(server, "load_session", {"session_id": _MISSING_SESSION}))
    assert refused["success"] is False, refused
    after = json.loads(await _call(server, "diff_pipeline", {}))
    assert after["success"], after
    assert after["data"]["metadata_changed"] is True, after
    assert after["data"]["from_version"] == before["data"]["from_version"], after


@pytest.mark.asyncio
async def test_successful_load_updates_diff_baseline(tmp_path: Path) -> None:
    _save_session(tmp_path, _FIRST_SESSION, "First pipeline", 3)
    _save_session(tmp_path, _SECOND_SESSION, "Second pipeline", 7)
    server = _server(tmp_path)

    first = json.loads(await _call(server, "load_session", {"session_id": _FIRST_SESSION}))
    assert first["success"], first
    second = json.loads(await _call(server, "load_session", {"session_id": _SECOND_SESSION}))
    assert second["success"], second
    diff = json.loads(await _call(server, "diff_pipeline", {}))
    assert diff["success"], diff
    assert diff["data"]["from_version"] == 7, diff
    assert diff["data"]["metadata_changed"] is False, diff


@pytest.mark.asyncio
async def test_successful_new_session_updates_diff_baseline(tmp_path: Path) -> None:
    _save_session(tmp_path, _FIRST_SESSION, "First pipeline", 3)
    server = _server(tmp_path)

    loaded = json.loads(await _call(server, "load_session", {"session_id": _FIRST_SESSION}))
    assert loaded["success"], loaded
    created = json.loads(await _call(server, "new_session", {"name": "Fresh pipeline"}))
    assert created["success"], created
    diff = json.loads(await _call(server, "diff_pipeline", {}))
    assert diff["success"], diff
    assert diff["data"]["from_version"] == created["state"]["version"], diff
    assert diff["data"]["from_version"] != 3, diff
    assert diff["data"]["metadata_changed"] is False, diff
