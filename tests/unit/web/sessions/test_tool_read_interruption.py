"""Tool reads interrupted after a successful edit retain the edit and its evidence."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from elspeth.contracts.composer_audit import ComposerToolStatus, public_result_variants
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer import turn_audit
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.hint_projection import project_listed_tool_result
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation
from elspeth.web.composer.tools import blobs
from elspeth.web.sessions.routes._helpers import _tool_call_outcome
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.unit.web.composer import test_compose_loop_interpretation_review_dispatch as reviews
from tests.unit.web.composer import test_operation_outcome_persistence as existing
from tests.unit.web.sessions import test_composer_async_worker as worker
from tests.unit.web.sessions import test_run_composer_turn as turns
from tests.unit.web.sessions.routes.composer import test_explicit_approve_accept_review_cards as edit

pytestmark = pytest.mark.asyncio


def install_review_provider(h, monkeypatch):
    import litellm

    from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner

    owner = h.composer._advisor_checkpoint
    monkeypatch.delattr(owner, "_run_advisor_checkpoint")
    assert owner._run_advisor_checkpoint.__func__ is AdvisorCheckpointOwner._run_advisor_checkpoint

    async def respond(**kwargs):
        # Same SDK split as test_inline_content_is_stored_previewed_and_accepted[loop].
        if kwargs["model"] != h.composer._settings.composer_advisor_model:
            return await h.provider(**kwargs)
        answer = {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None}
        if kwargs["response_format"]["json_schema"]["name"] == "advisor_end_response":
            answer["publication_verdict"] = "ADMIT"
        return litellm.ModelResponse(
            model=kwargs["model"],
            id=str(uuid4()),
            choices=[{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(answer)}}],
            usage={"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        )

    monkeypatch.setattr(litellm, "acompletion", respond)


async def seed(tmp_path, monkeypatch):
    h = await edit._empty_harness(tmp_path, monkeypatch, "auto_commit")
    h.app.state.composer_service = h.composer
    h.app.state.interpretation_surfacing = h.composer._interpretation_surfacing
    h.app.state.blob_service = h.blob_service
    state = reviews._state_with_llm_node()
    d = state.to_dict()
    head = await edit._save_composition_state(
        h.service,
        h.session_id,
        edit.CompositionStateData(
            sources=d["sources"],
            nodes=d["nodes"],
            edges=d["edges"],
            outputs=d["outputs"],
            metadata_=d["metadata"],
            is_valid=False,
        ),
        provenance="session_seed",
    )
    return h.with_start(head.id, state)


def admit(h, authority):
    operation = str(uuid4())
    request = worker.SendMessageRequest(operation_id=operation, content="Rename the draft and check it", state_id=h.seed_state_id)
    record, fresh = authority.admit(
        quota=h.app.state.rate_limiter.composer_admission,
        session_id=h.session_id,
        operation_id=operation,
        kind="compose_message",
        request_hash=worker.composer_operation_request_hash(session_id=h.session_id, kind="compose_message", request=request),
        actor_user_id="alice",
        request_id=str(uuid4()),
        base_state_id=h.seed_state_id,
        request_json=request.model_dump_json(),
        deadline_seconds=85.0,
        max_nonterminal=64,
        auth_provider_type=h.app.state.settings.auth_provider,
    )
    assert fresh
    return record


def batch(session):
    return edit._make_llm_response(
        tool_calls=[
            {"id": "edit", "name": "set_metadata", "arguments": {"patch": {"name": "Saved before failure"}}},
            {
                "id": "read",
                "name": "request_interpretation_review",
                "arguments": {
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "Visually appealing and well-organized.",
                },
            }
            if session
            else {"id": "read", "name": "list_blobs", "arguments": {}},
        ]
    )


def interrupt(monkeypatch, h, session, error):
    hits = []
    if session:
        original = h.service.list_interpretation_events

        async def read(*args, **kw):
            if not hits and kw.get("composition_state_id") is not None and kw.get("status") == "all" and kw.get("sources"):
                hits.append(error)
                raise error
            return await original(*args, **kw)

        monkeypatch.setattr(h.service, "list_interpretation_events", read)
    else:
        original = blobs._sync_read_blob_list

        def listing(engine: Any, *args: Any, **kwargs: Any) -> Any:
            def fail(*_args: Any) -> None:
                if not hits:
                    hits.append(error)
                    raise error

            event.listen(engine, "before_cursor_execute", fail)
            try:
                return original(engine, *args, **kwargs)
            finally:
                event.remove(engine, "before_cursor_execute", fail)

        monkeypatch.setattr(blobs, "_sync_read_blob_list", listing)
    return hits


def observe_invocations(monkeypatch):
    writer = turn_audit.persist_turn_audit
    observed = []

    async def observe(**kw):
        observed.extend(kw["private_invocations"])
        return await writer(**kw)

    monkeypatch.setattr(turn_audit, "persist_turn_audit", observe)
    return observed


def receipt_view(invocation, tool_row):
    """Also exercise the separate drain writer, using the real dispatch and its real row."""
    from evals.lib.battery_capture import Capture, tool_outcomes

    from elspeth.web.sessions.routes._helpers import _message_response

    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    receipt = StoredToolInvocation.from_envelope(envelope)
    assert project_listed_tool_result(content, envelope, receipt) == content
    for field, value in (("error_class", None), ("error_message", "other"), ("version_after", invocation.version_before + 1)):
        _, damaged = redacted_tool_invocation_content_and_envelope(invocation)
        damaged["invocation"][field] = value
        with pytest.raises(AuditIntegrityError):
            StoredToolInvocation.from_envelope(damaged)
    # Retain the writer's parent and call identity. No SQL or stored value is patched.
    _, fresh = redacted_tool_invocation_content_and_envelope(invocation)
    row = replace(tool_row, content=content, tool_calls=(fresh,))
    outcome = _tool_call_outcome(row, receipt, {}).outcome.value
    view = _message_response(row).model_dump(mode="json")
    capture = Capture(messages=[view], state=None, validate=None, reviews=[], meta={})
    return receipt, outcome, tool_outcomes(capture)[invocation.tool_call_id]


async def test_completed_refusal_still_requires_its_result() -> None:
    _, refusal = await existing._web_dispatch("inspect_prompt_targets", node_id="missing")
    assert refusal.status is ComposerToolStatus.FAILED
    assert refusal.result_hash and json.loads(refusal.result_canonical)["success"] is False
    assert refusal.version_after == refusal.version_before
    assert public_result_variants(refusal.status, True).display is ToolResultVariant.COMPLETED
    with pytest.raises(ValueError):
        replace(refusal, result_canonical=None, result_hash=None)


async def inspect_readers(h, operation):
    path = f"/api/sessions/{h.session_id}"
    export = await h.service.export_session_audit(h.session_id)
    assert all(f.tool_call_id != "read" for f in export.composer_effect_receipts)
    sent = []

    def respond(messages):
        sent.append(messages)
        return edit._make_llm_response(content="I can explain the draft.")

    async with AsyncClient(transport=ASGITransport(app=h.app), base_url="http://test") as client:
        chat = await client.get(path + "/messages")
        audit = await client.get(path + "/messages?include_tool_rows=true&include_rejection_reasons=true")
        exported = await client.get(path + "/audit-export")
        history = await client.get(path + "/operations", params={"operation_id": operation})
        for response in (chat, audit, exported, history):
            assert response.status_code == 200, response.status_code
        assert exported.json()["composer_effect_receipts"] == []
        (call,) = [c for m in chat.json() if m["role"] == "assistant" for c in m["tool_calls"] or () if c["id"] == "read"]
        (shown,) = [m for m in audit.json() if m["role"] == "tool" and m["tool_call_id"] == "read"]
        (retained,) = history.json()["items"]

        head = await h.service.get_current_state(h.session_id)
        h.provider.load(respond)
        next_turn = await submit_and_settle(
            client, h.app, path=path + "/messages", body=message_body("Explain the current draft.", state_id=head.id)
        )
        next_turn.result()
    assert sent and not any(m.get("tool_call_id") == "read" for m in sent[0])
    contexts = []
    for message in sent[0]:
        content = message.get("content")
        texts = [part.get("text") for part in content if isinstance(part, dict)] if isinstance(content, list) else [content]
        for text in texts:
            if not isinstance(text, str):
                continue
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            if isinstance(payload, dict) and "retained_operation_history" in payload:
                contexts.extend(payload["retained_operation_history"]["outcomes"])

    assert any(all(item[k] == retained[k] for k in ("operation_id", "error_type", "failure_code", "saved_revisions")) for item in contexts)
    assert call.get("outcome") == "failed" and not call.get("rejection")
    assert not audit.headers.get("X-Elspeth-Tool-Results-Unavailable")
    assert not shown.get("rejection")
    assert retained["error_type"] == "database_unavailable" and retained["saved_revisions"]["count"] >= 1
    return json.loads(shown["content"])


@pytest.mark.parametrize("session", [False, True], ids=["list", "review"])
@pytest.mark.parametrize("outage", [True, False], ids=["database", "plugin"])
async def test_tool_read_after_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outage: bool, session: bool) -> None:
    h = await seed(tmp_path, monkeypatch)
    if outage:
        install_review_provider(h, monkeypatch)
    observed = observe_invocations(monkeypatch)
    failure = OperationalError("read", {}, OSError("offline")) if outage else RuntimeError("plugin")
    hits = interrupt(monkeypatch, h, session, failure)
    h.provider.load(batch(session), edit._make_llm_response(content="Done."))
    authority = worker.ComposerAsyncOperationAuthority(
        h.service._engine, owner_instance_id=h.service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    task = worker._worker(h.app, authority)
    h.app.state.composer_async_worker = task
    operation = admit(h, authority).operation_id
    await task.run_until_idle()
    terminal = authority.get(session_id=h.session_id, operation_id=operation)
    assert terminal.status == "failed", terminal.status
    result = worker.ComposerOperationError.model_validate_json(terminal.result_json, strict=True)
    rows = await h.service.get_messages(h.session_id, limit=None)
    calls = [
        e["evidence"]
        for row in rows
        for e in row.tool_calls or ()
        if e.get("_kind") == "composer_diagnostic_evidence" and e["evidence"]["status"] != "tool_failure"
    ]
    versions = await h.service.get_state_versions(h.session_id)

    assert hits == [failure], "fault did not reach the requested tool"
    assert any(v.metadata_ and v.metadata_.get("name") == "Saved before failure" for v in versions)
    assert len(turns._llm_call_audit_rows(rows)) == 1
    (edit_call,) = [c for c in calls if c["tool_call_id"] == "edit"]
    (read,) = [c for c in calls if c["tool_call_id"] == "read"]
    assert edit_call["status"] == "success"

    if not outage:
        assert result.http_status == 500 and read["status"] == "plugin_crash"
        return
    assert (result.http_status, result.error_type) == (503, "database_unavailable")
    (invocation,) = [i for i in observed if i.tool_call_id == "read"]
    (tool_row,) = [r for r in rows if r.role == "tool" and r.tool_call_id == "read"]
    assert invocation.status is ComposerToolStatus.FAILED and read["status"] == "failed"
    assert read["result"]["disposition"] == "not_returned"
    assert invocation.result_canonical is invocation.result_hash is invocation.version_after is None
    assert public_result_variants(invocation.status, False).display is ToolResultVariant.SUBSTITUTION
    with pytest.raises(ValueError):
        replace(invocation, private_failure=None)
    with pytest.raises(ValueError):
        replace(invocation, version_after=invocation.version_before + 1)
    receipt, outcome, evaluation = receipt_view(invocation, tool_row)
    shown = await inspect_readers(h, operation)
    assert receipt.status is invocation.status and receipt.display_variant is ToolResultVariant.SUBSTITUTION
    assert receipt.result_canonical is receipt.result_hash is None
    assert outcome == evaluation == "failed"
    assert shown == {"_redaction_status": "failure", "error_class": "OperationalError", "error_message": "database_unavailable"}
    assert receipt.error_class == shown["error_class"] and receipt.error_message == shown["error_message"]
    assert invocation.private_failure is not None
    assert json.loads(invocation.private_failure.canonical)["nodes"][0]["class"] == "OperationalError"
    (facts,) = [
        e["evidence"]["result"]["content"]
        for row in rows
        for e in row.tool_calls or ()
        if e.get("_kind") == "composer_diagnostic_evidence" and e["evidence"]["status"] == "tool_failure" and e["tool_call_id"] == "read"
    ]
    assert json.loads(facts)["nodes"][0]["class"] == "OperationalError"
