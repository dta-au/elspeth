"""File identity and continuation across the browser and both model lists."""

import json
import re
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.web.blobs import service
from elspeth.web.blobs.routes import _blob_response
from elspeth.web.composer import pipeline_planner as planner
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.hint_projection import project_wire_result
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.sessions.schemas import SendMessageRequest
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.composer import test_pipeline_planner as scripted
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_admitted_arguments import _bind
from tests.unit.web.composer.test_blob_list_completeness_signal import (
    _ID_KEY,
    _INFORMATION_KEY,
    _freeform_visible,
)
from tests.unit.web.composer.test_blob_list_paging import _FIELDS, _dispatch

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def files(tmp_path, monkeypatch):
    sessions = build_test_sessions_service(data_dir=tmp_path)
    engine = sessions._engine
    try:
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="reader")
        sid = (await sessions.create_session("reader", "Files", "local")).id
        storage = service.BlobServiceImpl(engine, tmp_path)
        with fenced_operation_context(engine, sid) as operation:

            async def tied(count):
                now = datetime.now(UTC)
                prefix = uuid4().hex[:24]
                with monkeypatch.context() as patch:
                    patch.setattr(storage, "_now", lambda: now)
                    ids = iter(UUID(hex=prefix + f"{n:08x}") for n in range(count, 0, -1))
                    patch.setattr(service, "uuid4", lambda: next(ids))
                    return [
                        await storage.create_blob(
                            sid,
                            "data.csv",
                            f"id\n{n:04d}\n".encode(),
                            "text/csv",
                            session_operation_context=operation,
                            origin=UserRequest(),
                        )
                        for n in range(count)
                    ]

            yield (engine, str(sid)), tied, storage
    finally:
        engine.dispose()


def listing(env, tool, offset):
    result = _dispatch(tool, env, {"offset": offset})
    assert result.success
    visible = _freeform_visible(tool, result)
    args = {"offset": offset}
    call = planner._ParsedToolCall(call_id="page", name=tool, arguments=ReceivedToolArguments(args), raw_arguments=json.dumps(args))
    admitted = admit_discovery_result(tool, result)
    wire = planner._serialize_provider_discovery_result(call=call, result=admitted)
    planned = project_wire_result(json.loads(wire), frozenset(), tool, ToolResultVariant.COMPLETED)
    keys = planner._resolved_discovery_information_keys(tool, _bind(tool, args).admitted_arguments, admitted)
    assert keys == (() if visible.get("post_call_hints") else (_INFORMATION_KEY[tool],))
    assert planned["data"] == visible["data"]
    assert planned.get("post_call_hints") == visible.get("post_call_hints")
    rows = visible["data"] if tool == "list_blobs" else visible["data"]["blobs"]
    return rows, visible.get("post_call_hints", [])


@pytest.mark.parametrize("tool", _ID_KEY)
async def test_creation_time_reaches_both_model_paths(files, tool):
    env, tied, _ = files
    blobs = await tied(2)
    rows, hints = listing(env, tool, 0)
    assert not hints and [r[_ID_KEY[tool]] for r in rows] == sorted(str(b.id) for b in blobs)
    for r, b in zip(rows, reversed(blobs), strict=True):
        assert set(r) == _FIELDS[tool] | {"created_at"}
        assert datetime.fromisoformat(r["created_at"]) == b.created_at


@pytest.mark.parametrize("tool", _ID_KEY)
@pytest.mark.parametrize("count", [51, 101])
async def test_older_count_on_each_partial_page(files, tool, count):
    env, tied, _ = files
    ids = sorted(str(b.id) for b in await tied(count))
    for offset in sorted({0, 1, 50, count - 1, count, count + 7}):
        rows, hints = listing(env, tool, offset)
        assert [r[_ID_KEY[tool]] for r in rows] == ids[offset : offset + 50]
        (hint,) = hints
        remaining = max(0, count - offset - len(rows))
        # Count repeated numbers independently, including zero on a past-end page.
        numbers = [len(rows), count, remaining]
        if offset:
            numbers.append(offset)
        continuation = [json.loads(value) for value in hint.split("`")[1::2]]
        assert continuation == ([{"offset": offset + 50}] if remaining else [])
        if remaining:
            numbers.append(offset + 50)
        assert Counter(map(int, re.findall(r"\b\d+\b", hint))) == Counter(numbers), hint


async def test_browser_boundary(files):
    env, tied, storage = files
    ids = sorted(str(b.id) for b in await tied(501))
    observed = []

    def order(conn, cursor, statement, parameters, context, many):
        if "ORDER BY" in statement.upper():
            observed.append(statement.upper().split("ORDER BY")[-1].split("LIMIT")[0])

    event.listen(env[0], "before_cursor_execute", order)
    try:
        pages = [await storage.list_blobs(UUID(env[1]), limit=500, offset=i) for i in (0, 500)]
    finally:
        event.remove(env[0], "before_cursor_execute", order)
    assert list(map(len, pages)) == [500, 1]
    assert [str(b.id) for page in pages for b in page] == ids
    # Even an accidentally ordered query must fail without an explicit tie-break.
    assert len(observed) == 2 and all(re.search(r"CREATED_AT DESC, .*\bID\b(?! DESC)", s) for s in observed)


@pytest.mark.parametrize("tool", _ID_KEY)
async def test_first_page_control(files, tool):
    env, tied, _ = files
    ids = sorted(str(b.id) for b in await tied(101))
    rows, hints = listing(env, tool, 0)
    assert [r[_ID_KEY[tool]] for r in rows] == ids[:50]
    (hint,) = hints
    assert Counter(map(int, re.findall(r"\b\d+\b", hint))) == Counter([50, 101, 51, 50])


async def test_selected_identity_reaches_the_planner(tmp_path, tool_context, files):
    _, tied, _ = files
    first, second = [_blob_response(b).model_dump(mode="json") for b in await tied(2)]
    assert first["id"] != second["id"] and first["id"][:12] == second["id"][:12]
    assert first["created_at"] == second["created_at"]
    request = SendMessageRequest(operation_id=str(uuid4()), content=f"Use {second['filename']} ({second['id']}, {second['created_at']})")
    completion = scripted._ScriptedCompletion(
        scripted._response(("emit_pipeline_proposal", {"pipeline": scripted._pipeline(tmp_path, session_id=second["session_id"])}))
    )
    origin = replace(scripted._origin(), content=request.content, session_id=second["session_id"])
    await scripted._plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        information_aware=True,
        intent=request.content,
        originating_message=origin,
    )
    intent = json.loads(completion.requests[0]["messages"][2]["content"])["intent"]
    assert intent == request.content and first["id"] not in intent
