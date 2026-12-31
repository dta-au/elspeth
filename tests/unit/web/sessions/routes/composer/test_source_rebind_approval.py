"""A source rebind keeps the caller's choice about ``options`` through approval.

Omitted ``options`` keep the stored ones and an empty mapping replaces them, so
a proposal that turned one into the other would change what the user approved.
Kept options are checked against the new file when the call runs, whether the
turn applies it or the accept does.

Real: the compose loop, the tools, the session database, the HTTP accept route.
Scripted: the provider seam and the advisor checkpoint.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    _accept,
    _call,
    _compose_turn,
    _Harness,
    _harness,
    _last_tool_payload,
    _only_pending_proposal,
)

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.sessions.converters import state_from_record

_TOOL = "set_source_from_blob"
_KEPT = {"delimiter": ";", "schema": {"mode": "flexible", "fields": ["text: str"]}}
_SAME_LAYOUT = b"text;note\nhello;a\n"
_OTHER_LAYOUT = b"name,email\nx,y\n"


async def _upload(harness: _Harness, filename: str, content: bytes) -> UUID:
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        record = await harness.blob_service.create_blob(
            session_id=harness.session_id,
            filename=filename,
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=context,
            origin=UserRequest(),
        )
    return record.id


async def _source_options(harness: _Harness) -> dict[str, Any]:
    head = await harness.service.get_current_state(harness.session_id)
    (source,) = state_from_record(head).sources.values()
    return dict(deep_thaw(source.options))


async def _rebind_turn(
    harness: _Harness, blob_id: UUID, options: Mapping[str, Any] | None = None, *, plugin: str | None = None
) -> dict[str, Any]:
    """One turn that rebinds the source. Returns what the tool answered."""
    head = await harness.service.get_current_state(harness.session_id)
    ((name, source),) = state_from_record(head).sources.items()
    arguments = {"blob_id": str(blob_id), "source_name": name, "on_success": source.on_success, "on_validation_failure": "discard"}
    if plugin is not None:
        arguments["plugin"] = plugin
    if options is not None:
        arguments["options"] = dict(options)
    seen: dict[str, Any] = {}

    def after(messages: list[dict[str, Any]]) -> Any:
        seen.update(_last_tool_payload(messages))
        return _call("get_pipeline_state", {}, f"read-{uuid4()}")

    await _compose_turn(harness, lambda _state, _state_id: (_call(_TOOL, arguments, f"bind-{uuid4()}"), after), "Use the new file")
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
@pytest.mark.parametrize(("plugin", "content"), [("csv", "text\nhi\n"), ("json", '[{"text":"hi"}]'), ("text", "hi\nho\n")])
async def test_missing_byte_order_mark_refuses_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str, plugin: str, content: str
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit")
    options = {"schema": {"mode": "observed"}, **({"column": "text"} if plugin == "text" else {})}
    first = await _upload(harness, "first.csv", content.encode(encoding))
    assert (await _rebind_turn(harness, first, {**options, "encoding": encoding}, plugin=plugin))["success"]
    before = await _source_options(harness)
    assert before["encoding"] == encoding
    second = await _upload(harness, "second.csv", content.encode())
    answer = await _rebind_turn(harness, second, plugin=plugin)
    assert not answer["success"] and await _source_options(harness) == before
    (error,) = [entry for entry in answer["validation"]["errors"] if entry["error_code"] == "source_options_file_mismatch"]
    assert error["message"] == (
        "The kept encoding cannot read the new file. Nothing was changed. "
        "Retry with all source options except blob_ref, including schema, and set encoding to 'utf-8'. "
        "If the encoding is right and the file is damaged, send the same encoding."
    )
    assert (await _rebind_turn(harness, second, {**options, "encoding": "utf-8"}, plugin=plugin))["success"]
    saved = await _source_options(harness)
    assert saved["blob_ref"] == str(second) and saved["encoding"] == "utf-8"


async def _bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust_mode: str) -> _Harness:
    """A session whose source is bound to a first file with configured options."""
    harness = await _harness(tmp_path, monkeypatch, "auto_commit")
    await _rebind_turn(harness, await _upload(harness, "a.csv", _SAME_LAYOUT), _KEPT)
    assert (await _source_options(harness))["delimiter"] == ";"
    await harness.service.update_composer_preferences(harness.session_id, trust_mode=trust_mode, density_default="high", actor="user:alice")
    return harness


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_mode", ["auto_commit", "explicit_approve"])
async def test_the_same_layout_keeps_the_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust_mode: str) -> None:
    harness = await _bound(tmp_path, monkeypatch, trust_mode)
    second = await _upload(harness, "b.csv", _SAME_LAYOUT + b"bye;b\n")
    await _rebind_turn(harness, second)

    if trust_mode == "explicit_approve":
        proposal = await _only_pending_proposal(harness, _TOOL)
        assert "options" not in proposal.arguments_json
        accepted = await _accept(harness, proposal.id)
        assert accepted.status_code == 200, accepted.text
    options = await _source_options(harness)
    assert options["blob_ref"] == str(second)
    assert {key: options[key] for key in _KEPT} == _KEPT


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_mode", ["auto_commit", "explicit_approve"])
async def test_kept_options_that_do_not_fit_are_refused_before_a_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust_mode: str
) -> None:
    harness = await _bound(tmp_path, monkeypatch, trust_mode)
    before = await _source_options(harness)
    answer = await _rebind_turn(harness, await _upload(harness, "b.csv", _OTHER_LAYOUT))

    assert answer["success"] is False
    assert "source_options_file_mismatch" in {error["error_code"] for error in answer["validation"]["errors"]}
    assert "(delimiter, schema)" in str(answer)
    assert await harness.service.list_composition_proposals(harness.session_id, status="pending") == []
    assert await _source_options(harness) == before


@pytest.mark.asyncio
async def test_a_turn_is_told_when_the_new_header_could_not_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _bound(tmp_path, monkeypatch, "auto_commit")
    answer = await _rebind_turn(harness, await _upload(harness, "b.csv", b"\n\n"))
    assert answer["success"] is True
    assert [line for line in answer["post_call_hints"] if "were not checked against the new file" in line]
    assert (await _source_options(harness))["delimiter"] == ";"


@pytest.mark.asyncio
async def test_unreadable_bytes_require_a_corrected_binding_before_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _bound(tmp_path, monkeypatch, "explicit_approve")
    before = await _source_options(harness)
    second = await _upload(harness, "b.csv", "text;note\nhello;caf\u00e9\n".encode("latin-1"))

    def script(state: CompositionState, _state_id: UUID) -> tuple[Any, ...]:
        args = {"blob_id": str(second), "on_success": state.sources["source"].on_success, "on_validation_failure": "discard"}

        def correct(messages: list[dict[str, Any]]) -> Any:
            answer = _last_tool_payload(messages)
            assert not answer["success"]
            assert "set encoding to the file's encoding" in str(answer["validation"]["errors"])
            return _call(_TOOL, {**args, "options": {**_KEPT, "encoding": "latin-1"}}, "correct-encoding")

        return _call(_TOOL, args, "try-kept-encoding"), correct

    await _compose_turn(harness, script, "Use the new file")
    assert await _source_options(harness) == before
    proposal = await _only_pending_proposal(harness, _TOOL)
    assert proposal.arguments_json["options"]["encoding"] == "latin-1"
    accepted = await _accept(harness, proposal.id)
    assert accepted.status_code == 200, accepted.text
    options = await _source_options(harness)
    assert (options["blob_ref"], options["encoding"], options["delimiter"]) == (str(second), "latin-1", ";")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "note"),
    [
        (b"\n\n", "were not checked against the new file"),
        (_SAME_LAYOUT + b"bye;b\n", None),
    ],
    ids=["no-header", "fits"],
)
async def test_the_planner_and_the_approver_are_told_when_kept_options_were_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, note: str | None
) -> None:
    harness = await _bound(tmp_path, monkeypatch, "explicit_approve")
    answer = await _rebind_turn(harness, await _upload(harness, "b.csv", content))
    assert answer["data"]["status"] == "APPROVAL_REQUIRED"

    async with AsyncClient(transport=ASGITransport(app=harness.app), base_url="http://test") as client:
        listed = await client.get(f"/api/sessions/{harness.session_id}/proposals")
    assert listed.status_code == 200, listed.text
    (shown,) = listed.json()
    # The planner reads the sentence with its note; the approval card shows the same one, then a line per change.
    sentence, *changes = shown["summary"].split("\n")
    assert answer["data"]["summary"] == sentence
    assert changes == ['Source "source": other settings change. Their values are hidden.']
    assert "set_source_from_blob" in shown["summary"]
    if note is None:
        assert "checked" not in shown["summary"]
    else:
        assert note in sentence
    # The note is about the source, never about what the file holds.
    assert "hello" not in shown["summary"]
    accepted = await _accept(harness, (await _only_pending_proposal(harness, _TOOL)).id)
    assert accepted.status_code == 200, accepted.text
    assert (await _source_options(harness))["delimiter"] == ";"
