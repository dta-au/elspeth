"""Damage to Composer tool history leaves the session's other evidence readable."""

from __future__ import annotations

import asyncio
import csv
import json
from contextlib import closing
from io import StringIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import yaml
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import select

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.schemas import RUN_STATUS_NON_TERMINAL_VALUES
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.models import session_operation_fences_table
from elspeth.web.sessions.protocol import RunRecord
from tests.helpers.composer_operations import SettledComposerOperation, message_body, settle_composer_operation
from tests.integration.web.workflow.test_governance_round_trip import GovernedApp, _bearer, _edge, _request, _state
from tests.integration.web.workflow.test_governance_round_trip import governed_app as governance_fixture
from tests.unit.web.composer.test_stored_tool_invocation import MISSING_VARIANT_CASES, _historical_invocation_payload

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
governed_app = governance_fixture


def _ok(response: Response) -> Any:
    assert response.status_code == 200, f"{response.request.url.path}: {response.text}"
    return response.json()


def _assert_damaged_history(status: int, body: dict[str, Any]) -> None:
    assert status == 500, body
    assert type(body["request_id"]) is str and body["request_id"]
    assert body["error_type"] == "audit_integrity_error"
    assert body["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."


async def _seed_damaged_history(app: GovernedApp, session_id: UUID, state_id: UUID) -> str:
    service = app.app.state.session_service
    async with await SessionOperationLease.acquire(
        service.session_operation_authority,
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    ) as lease:
        for name, fields, status, after in MISSING_VARIANT_CASES:
            content = '{"success": false}' if status == "failed" else '{"success": true}'
            invocation = _historical_invocation_payload(content, status=status, version_after=after)
            invocation.update(fields, tool_call_id=name)
            if "authority_arguments_canonical" in fields or after == 2:
                invocation["tool_name"] = "set_pipeline"
            await service.add_message(
                session_id,
                "audit",
                content,
                composition_state_id=state_id,
                tool_calls=[{"_kind": "audit", "invocation": invocation}],
                writer_principal="compose_loop",
                session_operation_context=lease.context,
            )
        evidence = build_private_tool_evidence(
            session_id=str(session_id),
            operation_id=lease.context.fence.operation_id,
            operation_epoch=lease.context.fence.operation_epoch,
            tool_call_id="private-evidence",
            tool_name="patch_node_options",
            status="success",
            arguments_canonical='{"node_id":"pass"}',
            result_canonical='{"success":true}',
        )
        await service.add_messages_atomic(
            session_id,
            (AuditMessageDraft(role="audit", content="Private evidence recorded.", tool_calls=(evidence.to_envelope(),)),),
            writer_principal="compose_loop",
            session_operation_context=lease.context,
        )
        record = (await service.get_messages(session_id, limit=None))[-1]
        assert record.tool_calls[0]["evidence_id"] == evidence.evidence_id
    return str(record.id)


async def _complete_run(app: GovernedApp, session_id: str, state_id: str, alice: dict[str, str], bob: dict[str, str]) -> RunRecord:
    approval_id = await _request(app, session_id, state_id, alice)
    _ok(await app.client.post(f"/api/approvals/{approval_id}/decide", headers=bob, json={"decision": "approved"}))
    launched = await app.client.post(f"/api/sessions/{session_id}/execute", headers=alice)
    assert launched.status_code == 202, launched.text
    run_id = UUID(launched.json()["run_id"])
    async with asyncio.timeout(30):
        while True:
            run = await app.app.state.session_service.get_run(run_id)
            with app.app.state.session_engine.connect() as conn:
                released_at = conn.execute(
                    select(session_operation_fences_table.c.released_at).where(session_operation_fences_table.c.session_id == session_id)
                ).scalar_one()
            if run.status not in RUN_STATUS_NON_TERMINAL_VALUES and released_at is not None:
                break
            await asyncio.sleep(0.05)
    assert run.status == "completed", run.error
    assert run.landscape_run_id
    return run


def _replay_terminal_event(app: GovernedApp, run_id: UUID, ticket: str) -> dict[str, Any]:
    # The governed fixture already owns the application's lifespan.
    with (
        closing(TestClient(app.app, base_url=str(app.client.base_url))) as websocket_client,
        websocket_client.websocket_connect(f"/ws/runs/{run_id}", params={"ticket": ticket}) as stream,
    ):
        while True:
            event = stream.receive_json()
            if event["event_type"] in {"completed", "cancelled", "failed"}:
                return event


async def test_refused_tool_history_keeps_pipeline_export_and_run_evidence_readable(
    governed_app: GovernedApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = governed_app.client
    alice = await _bearer(governed_app, "alice")
    bob = await _bearer(governed_app, "bob")
    carol = await _bearer(governed_app, "carol")
    session_id, state_id = await _state(governed_app, alice)
    session_url = f"/api/sessions/{session_id}"
    input_csv = "id,name,value\n1,one,10\n"
    uploaded = await client.post(
        f"{session_url}/blobs/inline",
        headers=alice,
        json={"filename": "rebuild-input.csv", "content": input_csv, "mime_type": "text/csv"},
    )
    assert uploaded.status_code == 201, uploaded.text
    blob_id = uploaded.json()["id"]
    run = await _complete_run(governed_app, session_id, state_id, alice, bob)
    run_url = f"/api/runs/{run.id}"

    edge = await _edge(governed_app, alice, "bob", "alice")
    assert edge.status_code == 201, edge.text
    review = await client.post(f"{session_url}/reviews", headers=alice, json={"state_id": state_id, "reviewer_identity_id": "carol"})
    assert review.status_code == 201, review.text
    private_id = await _seed_damaged_history(governed_app, UUID(session_id), UUID(state_id))

    for query in ("", "?include_tool_rows=true&include_llm_audit=true&include_rejection_reasons=true&include_raw_content=true"):
        listing = await client.get(f"{session_url}/messages{query}", headers=alice)
        # These are audit-only invocations. Both views count the unreadable
        # results without exposing the private evidence or inventing chat rows.
        assert _ok(listing) == []
        assert listing.headers["X-Elspeth-Tool-Results-Unavailable"] == str(len(MISSING_VARIANT_CASES))

    export = _ok(await client.get(f"{session_url}/state/yaml", headers=alice))
    pipeline = yaml.safe_load(export["yaml"])
    assert pipeline["sources"]["source"]["plugin"] == "csv"
    assert pipeline["transforms"][0]["plugin"] == "passthrough"
    state = _ok(await client.get(f"{session_url}/state", headers=alice))
    head = _ok(await client.get(f"{session_url}/state/head", headers=alice))
    versions = _ok(await client.get(f"{session_url}/state/versions", headers=alice))
    assert state["id"] == head["state_id"] == versions[0]["id"] == state_id

    readiness = _ok(await client.get(f"{session_url}/audit-readiness", headers=alice))
    assert readiness["session_id"] == session_id
    assert {row["id"] for row in readiness["rows"]} == {
        "validation",
        "plugin_trust",
        "provenance",
        "retention",
        "llm_interpretations",
        "secrets",
    }
    explanation = _ok(await client.get(f"{session_url}/audit-readiness/explain", headers=alice))
    assert explanation["session_id"] == session_id and explanation["narrative"]
    (private,) = _ok(await client.get(f"{session_url}/diagnostic-evidence", headers=alice))
    assert private["message_id"] == private_id
    assert json.loads(private["evidence"]["arguments"]["content"]) == {"node_id": "pass"}
    assert json.loads(private["evidence"]["result"]["content"]) == {"success": True}
    for suffix in ("proposals", "proposal-events"):
        assert _ok(await client.get(f"{session_url}/{suffix}", headers=alice)) == []
    for suffix in ("interpretations", "interpretations/opt_out_summary"):
        assert _ok(await client.get(f"{session_url}/{suffix}", headers=alice)) == {"events": [], "omitted_ids": []}

    blobs = _ok(await client.get(f"{session_url}/blobs", headers=alice))
    blob_url = f"{session_url}/blobs/{blob_id}"
    blob = _ok(await client.get(blob_url, headers=alice))
    assert blob in blobs and blob["filename"] == "rebuild-input.csv"
    for suffix in ("content", "preview"):
        source = await client.get(f"{blob_url}/{suffix}", headers=alice)
        assert source.status_code == 200, source.text
        assert source.text == input_csv

    files = _ok(await client.get(f"{session_url}/shareable-files", headers=alice))
    # Only the run's input belongs to this draft. The separate rebuild upload stays private.
    assert files["files"] == [
        {"filename": "audit_readiness_fixture.csv", "size_bytes": len(input_csv.encode()), "used_by": ["source 'source'"]}
    ]
    assert not any(item["filename"] == blob["filename"] for item in files["files"])
    share = _ok(await client.post(f"{session_url}/mark-ready-for-review", headers=alice))
    link = _ok(await client.get(f"{session_url}/shareable-link", headers=alice))
    assert link["state_id"] == state_id and link["payload_digest"] == share["payload_digest"]
    shared = _ok(await client.get(f"/api/sessions/shared/{link['token']}", headers=bob))
    assert shared["session_id"] == session_id
    assert yaml.safe_load(shared["yaml"]) == pipeline
    inspected = _ok(await client.get(f"/api/workflow/inspect/{session_id}/{state_id}", headers=carol))
    assert inspected["state_id"] == state_id and inspected["access_log_id"]
    assert yaml.safe_load(inspected["yaml"]) == pipeline
    audit_view = _ok(await client.get("/api/workflow/audit-view", headers=bob))
    assert any(row["session_id"] == session_id and row["state_id"] == state_id for row in audit_view["approvals"])
    assert any(row["run_id"] == run.landscape_run_id and row["status"] == "completed" for row in audit_view["runs"])

    (listed_run,) = _ok(await client.get(f"{session_url}/runs", headers=alice))
    assert listed_run["id"] == str(run.id) and listed_run["status"] == "completed"
    status = _ok(await client.get(run_url, headers=alice))
    results = _ok(await client.get(f"{run_url}/results", headers=alice))
    assert status["status"] == results["status"] == "completed"
    assert status["landscape_run_id"] == results["landscape_run_id"] == run.landscape_run_id
    assert status["accounting"] == results["accounting"] and results["accounting"] is not None
    story = _ok(await client.get(f"{session_url}/runs/{run.id}/audit-story", headers=alice))
    assert story["run_id"] == str(run.id) and story["session_id"] == session_id
    assert story["source_data_hash"] and story["plugin_versions"]

    diagnostics = _ok(await client.get(f"{run_url}/diagnostics", headers=alice))
    assert diagnostics["landscape_run_id"] == run.landscape_run_id
    assert diagnostics["summary"]["token_count"] > 0 and diagnostics["operations"]
    composer = governed_app.app.state.composer_service
    explain = AsyncMock(spec=composer.explain_run_diagnostics, return_value="The recorded run processed the source row.")
    monkeypatch.setattr(composer, "explain_run_diagnostics", explain)
    evaluation = _ok(await client.post(f"{run_url}/diagnostics/evaluate", headers=alice))
    assert evaluation["run_id"] == str(run.id)
    assert evaluation["explanation"] == "The recorded run processed the source row."
    explain.assert_awaited_once()
    assert explain.await_args.args[0]["run_id"] == str(run.id)

    manifest = _ok(await client.get(f"{run_url}/outputs", headers=alice))
    assert manifest["run_id"] == str(run.id)
    (artifact,) = (item for item in manifest["artifacts"] if item["downloadable"])
    artifact_url = f"{run_url}/outputs/{artifact['artifact_id']}"
    preview = _ok(await client.get(f"{artifact_url}/preview", headers=alice))
    assert preview["content_type"] == "csv" and preview["row_count_preview"] == 2
    download = await client.get(f"{artifact_url}/content", headers=alice)
    assert download.status_code == 200, download.text
    assert len(download.content) == artifact["size_bytes"]
    expected_rows = [{"id": "1", "name": "one", "value": "10"}]
    assert list(csv.DictReader(StringIO(download.text))) == expected_rows
    assert list(csv.DictReader(StringIO(preview["preview_text"]))) == expected_rows

    ticket = _ok(await client.post(f"{run_url}/ws-ticket", headers=alice))
    assert ticket["ticket"] and ticket["expires_at"]
    terminal = await asyncio.to_thread(_replay_terminal_event, governed_app, run.id, ticket["ticket"])
    assert terminal["event_type"] == "completed"
    assert terminal["run_id"] == str(run.id)
    assert terminal["data"]["landscape_run_id"] == run.landscape_run_id

    compose = AsyncMock(spec=composer.compose, side_effect=AssertionError("Damaged history must fail before Composer dispatch"))
    monkeypatch.setattr(composer, "compose", compose)
    request = message_body("Continue working on this pipeline.", state_id=state_id)
    accepted = await client.post(f"{session_url}/messages", headers=alice, json=request)
    assert accepted.status_code == 202, accepted.text
    with monkeypatch.context() as poll_auth:
        poll_auth.setitem(client.headers, "Authorization", alice["Authorization"])
        final = await settle_composer_operation(client, session_id=session_id, operation_id=request["operation_id"])
    assert final.json()["status"] == "failed", final.text
    _assert_damaged_history(*SettledComposerOperation(accepted, final).error())
    compose.assert_not_awaited()
