"""Refuse an oversized edit before any checkpoint or waiting proposal."""

import re
from uuid import UUID, uuid4

import pytest

from elspeth.web.composer import prompt_guard
from elspeth.web.composer.prompts import build_state_context_message
from elspeth.web.composer.tools._common import _authored_interpretation_requirement_id
from elspeth.web.sessions.converters import state_from_record
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.integration.web.composer._planner_session import CSV, MODES, WISH, accept, begin, calls, emit, listing, pipeline, text, world
from tests.unit.web.composer import test_prompt_guard_producer_parts as guard_helpers
from tests.unit.web.composer._helpers import _make_llm_response
from tests.unit.web.composer.test_planner_authoring_aids import _trained_view
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    _client,
    _session,
)


def answer(tool, arguments):
    return _make_llm_response(tool_calls=[{"id": str(uuid4()), "name": tool, "arguments": arguments}])


def prose(content="I have a question."):
    return _make_llm_response(content=content)


async def turn(h, request, *script):
    h.provider.load(*script)
    head = await h.service.get_current_state(h.session_id)
    body = message_body(request, state_id=head.id if head else None)
    async with _client(h) as client:
        return await submit_and_settle(client, h.app, path=f"/api/sessions/{h.session_id}/messages", body=body)


async def read(h, path, **params):
    async with _client(h) as client:
        response = await client.get(f"/api/sessions/{h.session_id}/{path}", params=params)
        return response.raise_for_status().json()


azure = guard_helpers.azure


def description(length):
    return "".join(f"Record {i:04d} in the report. " for i in range(800))[: length - 1] + "."


def require_length_advice(body, length):
    if body["status"] == "completed":
        message = body["result"]["message"]["content"]
    else:
        assert body["error"]["http_status"] == 422
        detail = body["error"]["body"]["detail"]
        message = detail["detail"] if isinstance(detail, dict) else detail
    counts = re.findall(r"\b\d+\b", message.replace(",", ""))
    assert "10000" in counts and str(length) in counts, message[:200]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["description", "name"])
@pytest.mark.parametrize("length", [8000, 10000, 10001, 12006])
async def test_guard_present_throughout(tmp_path, monkeypatch, field, length, azure):
    h = await _session(tmp_path, monkeypatch)
    client, sent = azure
    monkeypatch.setattr(h.composer._provider_gateway, "_prompt_guard_mount", prompt_guard.PromptGuardMount(client))
    # Multibyte, escaped characters still count once in the decoded state scalar.
    text = description(length) if length in (8000, 12006) else ('é"' * 5001)[:length]
    before = await read(h, "state")
    prior_ids = {v["id"] for v in await read(h, "state/versions")}
    result = await turn(h, f"Set the pipeline {field}.", answer("set_metadata", {"patch": {field: text}}), prose())
    assert sent and h.provider.calls >= 1
    versions = await read(h, "state/versions")
    written = [v for v in versions if (v.get("metadata") or {}).get(field) == text]

    if length > 10000:
        assert h.provider.calls == 1
        assert {v["id"] for v in versions} == prior_ids, "Edit reached a checkpoint, possibly shortened"
        assert (await read(h, "state"))["metadata"] == before["metadata"]
        require_length_advice(result.final.json(), length)
        (await turn(h, "Which fields?", prose())).result()
        return
    assert written, "No writer evidence for this length"
    result.result()
    assert (await read(h, "state"))["metadata"][field] == text
    assert any(text in d for batch in sent for d in batch["documents"])


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [8000, 12006])
async def test_written_description(tmp_path, monkeypatch, length, azure):
    h = await _session(tmp_path, monkeypatch)
    text = description(length)
    (
        await turn(
            h,
            "Write a detailed description.",
            answer("set_metadata", {"patch": {"description": text}}),
            prose("I updated the description."),
        )
    ).result()
    record = await h.service.get_current_state(h.session_id)
    assert record.metadata_["description"] == text
    view, snapshot = _trained_view()
    message = build_state_context_message(state_from_record(record), view, plugin_snapshot=snapshot)
    assert text in message.content
    units = []
    req, supported = prompt_guard._request(
        policy_fingerprint="0" * 64,
        role="composer",
        messages=[{"role": "user", "content": message.content}, {"role": "user", "content": "hello"}],
        tools=(),
        user_prompt="hello",
        trusted_message_indexes=frozenset(),
        content_parts=(message.content_parts, None),
        units_out=units,
    )

    client, sent = azure
    monkeypatch.setattr(h.composer._provider_gateway, "_prompt_guard_mount", prompt_guard.PromptGuardMount(client))
    before = h.provider.calls
    result = await turn(h, "hello", prose("What would you like to change?"))
    if result.final.json()["status"] == "failed":
        assert result.error()[0] == 422 and result.final.json()["error"]["error_type"] == "prompt_guard_unsupported_input"
        assert h.provider.calls == before and not sent
    if length > 10000:
        # The documented unmounted debug mode admits the scalar. Switching on
        # inspection must keep refusing it until an earlier version is restored.
        assert not supported and result.final.json()["status"] == "failed"
        async with _client(h) as client:
            restore = await client.post(
                f"/api/sessions/{h.session_id}/state/revert",
                json={
                    "operation_id": str(uuid4()),
                    "state_id": str(h.seed_state_id),
                    "expected_current_state_id": str(record.id),
                },
            )
            assert restore.raise_for_status().json()["derived_from_state_id"] == str(h.seed_state_id)
        (await turn(h, "Continue from the restored version", prose())).result()
        assert sent and h.provider.calls == before + 1
        return
    assert supported
    result.result()
    assert sent and h.provider.calls == before + 1
    assert all(len(d) <= 10000 for d in req.documents)
    assert any(text in unit for _, unit in units)
    assert any(text in doc for batch in sent for doc in batch["documents"])


def component_for(args, field):
    if field in ("metadata", "source"):
        return args[field]
    return args[{"node": "nodes", "output": "outputs"}[field]][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["metadata", "name", "source", "node", "output", "term"])
@pytest.mark.parametrize("length,mounted", [(8000, True), (12006, True), (12006, False)])
async def test_whole_pipeline_before_proposal(tmp_path, monkeypatch, azure, field, length, mounted):

    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        client, sent = azure
        mount = prompt_guard.PromptGuardMount(client)
        composer = s.app.state.composer_service

        def enable():
            monkeypatch.setattr(composer._provider_gateway, "_prompt_guard_mount", mount)
            monkeypatch.setattr(composer._planning_application, "_composer_prompt_guard_mount", mount)

        if mounted:
            enable()
        draft = pipeline((await s.upload("rows.csv", CSV))["id"], s.sid)
        value = description(length)
        if field == "term":
            # Keep the generated reference short. Its ID uses strip(), while the
            # actual stored term must keep its complete, untrimmed spelling.
            value = "tone".ljust(length)
            node = draft["nodes"][0]
            options = node["options"]
            term_id = _authored_interpretation_requirement_id(component_id=node["id"], user_term=value)
            prompt = options["prompt_template"] + " "
            definition = "Use a concise factual tone."
            options["prompt_template"] = prompt + definition
            options["prompt_template_parts"] = [
                {"kind": "text", "text": prompt},
                {"kind": "interpretation_ref", "requirement_id": term_id},
            ]
            options["interpretation_requirements"] = [{"kind": "vague_term", "user_term": value, "draft": definition}]
        elif field == "name":
            draft["metadata"]["name"] = value
        else:
            component_for(draft, field)["description"] = value
        result = await s.send(WISH, emit(draft))
        assert bool(sent) == mounted and len(s.prov.seen) == 1 and await s.head() is None
        proposals = await listing(s)
        status, versions = await s.r("GET", "/state/versions")
        assert status == 200 and versions == []
        if mounted and length > 10000:
            assert not proposals, "The oversized draft was staged"
            require_length_advice(result.body, length)
        else:
            assert result.st == "completed" and [p["status"] for p in proposals] == ["pending"]
            stored = await s.app.state.session_service.get_authoritative_pipeline_proposal(
                session_id=UUID(s.sid), proposal_id=UUID(proposals[0]["id"])
            )
            pipeline_args = stored.proposal.pipeline
            if field == "term":
                terms = pipeline_args["nodes"][0]["options"]["interpretation_requirements"]
                assert [t["user_term"] for t in terms if t["kind"] == "vague_term"] == [value]
            elif field == "name":
                assert pipeline_args["metadata"]["name"] == value
            else:
                assert component_for(pipeline_args, field)["description"] == value
        if not mounted:
            assert (await accept(s, proposals[0]))[0] == 200
            record = await s.app.state.session_service.get_current_state(UUID(s.sid))
            view, snapshot = _trained_view()
            message = build_state_context_message(state_from_record(record), view, plugin_snapshot=snapshot)
            assert any(p.trust is None and p.inspection_text == value for p in message.content_parts)
            enable()
            follow = await s.send("What fields are available?", text("Which output?"), state=str(record.id))

            assert follow.st == "failed" and follow.body["error"]["error_type"] == "prompt_guard_unsupported_input"
            assert not s.prov.seen and not sent


@pytest.mark.asyncio
async def test_earlier_edit_survives_refusal(tmp_path, monkeypatch, azure):
    h = await _session(tmp_path, monkeypatch)
    client, _ = azure
    monkeypatch.setattr(h.composer._provider_gateway, "_prompt_guard_mount", prompt_guard.PromptGuardMount(client))
    before = await read(h, "state")
    batch = _make_llm_response(
        tool_calls=[
            {"id": str(uuid4()), "name": "set_metadata", "arguments": {"patch": patch}}
            for patch in ({"name": "Edited name"}, {"description": description(12006)})
        ]
    )
    result = await turn(h, "Update the name and description.", batch)
    require_length_advice(result.final.json(), 12006)
    assert h.provider.calls == 1
    assert (await read(h, "state"))["metadata"] == {**before["metadata"], "name": "Edited name"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tool", ["set_metadata", "set_pipeline"])
async def test_no_oversized_replacement_or_proposal(tmp_path, monkeypatch, azure, mode, tool):
    async with world(tmp_path, monkeypatch, mode) as s:
        first, blob = await begin(s)
        assert (await accept(s, first))[0] == 200
        head = await s.head()
        history = await listing(s)
        versions = await s.r("GET", "/state/versions")
        assert versions[0] == 200
        client, sent = azure
        gateway = s.app.state.composer_service._provider_gateway
        monkeypatch.setattr(gateway, "_prompt_guard_mount", prompt_guard.PromptGuardMount(client))
        patch = {"description": description(12006)}
        draft = pipeline(blob, s.sid)
        draft["metadata"].update(patch)
        args = {"pipeline": draft} if tool == "set_pipeline" else {"patch": patch}
        result = await s.send("Describe the pipeline.", calls((tool, args)), state=head["id"])
        assert sent and len(s.prov.seen) == 1
        require_length_advice(result.body, 12006)
        assert await s.r("GET", "/state/versions") == versions
        assert await listing(s) == history
        assert (await s.head())["id"] == head["id"]


@pytest.mark.asyncio
async def test_long_chat_still_refused(tmp_path, monkeypatch):
    h = await _session(tmp_path, monkeypatch)
    async with _client(h) as client:
        r = await client.post(f"/api/sessions/{h.session_id}/messages", json=message_body("a" * 10001, state_id=h.seed_state_id))
        assert r.status_code == 422
    assert h.provider.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("field,framing", [("name", 10), ("description", 18)])
@pytest.mark.parametrize("extra", [0, 1])
async def test_independent_advisor_measures_selected_unit(tmp_path, monkeypatch, azure, field, framing, extra):
    h = await _session(tmp_path, monkeypatch)
    client, _ = azure
    monkeypatch.setattr(h.composer, "_advisor_prompt_guard_mount", prompt_guard.PromptGuardMount(client))
    length = 10000 - framing + extra
    value = description(length)
    before = await read(h, "state/versions")
    result = await turn(h, "Update the pipeline.", answer("set_metadata", {"patch": {field: value}}), prose())
    if extra:
        require_length_advice(result.final.json(), length)
        require_length_advice(result.final.json(), 10001)
        assert h.provider.calls == 1
        assert await read(h, "state/versions") == before
    else:
        result.result()
        assert (await read(h, "state"))["metadata"][field] == value


@pytest.mark.asyncio
async def test_independent_advisor_omits_optional_description(tmp_path, monkeypatch, azure):
    h = await _session(tmp_path, monkeypatch)
    client, _ = azure
    monkeypatch.setattr(h.composer, "_advisor_prompt_guard_mount", prompt_guard.PromptGuardMount(client))
    value = description(18000)
    (await turn(h, "Describe it.", answer("set_metadata", {"patch": {"description": value}}), prose())).result()
    assert (await read(h, "state"))["metadata"]["description"] == value


@pytest.mark.asyncio
async def test_a_table_too_long_to_check_goes_in_as_an_uploaded_file(tmp_path, monkeypatch, azure):
    """The refusal's advice works: the same rows, uploaded, are proposed, accepted and talked about."""
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        client, sent = azure
        mount = prompt_guard.PromptGuardMount(client)
        composer = s.app.state.composer_service
        monkeypatch.setattr(composer._provider_gateway, "_prompt_guard_mount", mount)
        monkeypatch.setattr(composer._planning_application, "_composer_prompt_guard_mount", mount)
        content = "id,text,amount\n" + "".join(f"{i},good thing {i},{i}\n" for i in range(900))
        assert len(content) > 2 * 10000

        written = pipeline("unused", s.sid)
        del written["source"]["blob_id"]
        written["source"]["inline_blob"] = {"filename": "rows.csv", "mime_type": "text/csv", "content": content}
        refused = await s.send(WISH, emit(written))
        require_length_advice(refused.body, len(content))
        assert "upload the data as a file" in str(refused.body)
        assert await listing(s) == [] and await s.head() is None

        blob = await s.upload("rows.csv", content.encode())
        offered = await s.send(WISH, emit(pipeline(blob["id"], s.sid)))
        assert offered.st == "completed", offered.body
        (proposal,) = await listing(s)
        assert (await accept(s, proposal))[0] == 200
        head = await s.head()
        follow = await s.send("What fields are available?", text("Which output?"), state=str(head["id"]))
        assert follow.st == "completed" and sent, follow.body
