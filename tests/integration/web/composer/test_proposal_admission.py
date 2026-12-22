"""A proposal keeps the operation the composer admitted, from staging through acceptance.

Every arm stages through the actual compose loop, reloads from the database and
settles through the HTTP route. Only the provider and the runtime preflight are
scripted.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from elspeth.contracts.composer_admission import AdmissionEvidence, AdmittedOperation
from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer import pipeline_commit
from elspeth.web.composer.authority_hashing import canonical_json_and_hash
from elspeth.web.composer.diagnostic_evidence import (
    DIAGNOSTIC_EVIDENCE_KIND,
    ComposerDiagnosticEvidence,
    is_diagnostic_evidence_envelope,
)
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.protocol import ComposerConvergenceError, ComposerPluginCrashError
from elspeth.web.composer.redaction import SetPipelineArgumentsModel, UpdateBlobArgumentsModel
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools import admitted_arguments
from elspeth.web.composer.tools.admitted_arguments import project_admitted_arguments
from elspeth.web.composer.tools.blobs import BlobIdArgumentsModel
from elspeth.web.composer.tools.transforms import _SetMetadataArgumentsModel
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    blobs_table,
    chat_messages_table,
    composition_proposals_table,
    composition_states_table,
    metadata,
    proposal_events_table,
    session_operation_fences_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.routes._helpers import _persist_turn_audit_cohort
from tests.helpers.composer_effect_receipts import read_tool_audit
from tests.helpers.session_fences import fenced_operation_context
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _approval_job,
    _clean_advisor_checkpoint,
    _compose_effect_receipt_case,
    _harness,
    _inline_pipeline_args,
    _raw_fake_llm_response,
    _raw_tool_turn,
    _ScriptedProvider,
)
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.composer.conftest import _make_settings
from tests.unit.web.sessions.test_routes import _async_return, _make_app


def _pipeline_args(tmp_path: Path, session_id: UUID, *, name: str = "Proposed pipeline") -> dict[str, Any]:
    source = tmp_path / "blobs" / str(session_id) / "input.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("value\n1\n", encoding="utf-8")
    return {
        "source": {
            "plugin": "csv",
            "on_success": "main",
            "options": {"path": str(source), "schema": {"mode": "observed"}},
            "on_validation_failure": "discard",
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "json",
                "options": {
                    "path": str(tmp_path / "outputs" / str(session_id) / "out.jsonl"),
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "fail_if_exists",
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": name, "description": "Admission evidence"},
    }


@asynccontextmanager
async def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, seeded: bool = True) -> AsyncIterator[SimpleNamespace]:
    from elspeth.web.execution.schemas import ValidationResult

    app, sessions = _make_app(tmp_path)
    session = await sessions.create_session("alice", "Proposal admission", "local")
    await sessions.update_composer_preferences(session.id, trust_mode="explicit_approve", density_default="high", actor="user:alice")
    message = await sessions.add_message(session.id, "user", "Change the pipeline.", writer_principal="route_user_message")
    record = None
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    if seeded:
        # A nonempty base keeps the request on the compose loop rather than the planner.
        source = _pipeline_args(tmp_path, session.id)["source"]
        record = await sessions.save_composition_state(
            session.id,
            CompositionStateData(
                sources={"source": source},
                nodes=[],
                edges=[],
                outputs=[],
                metadata_={"name": "Committed pipeline", "description": "Kept description"},
                is_valid=False,
                validation_errors=None,
            ),
            provenance="session_seed",
        )
        state = state_from_record(record)
    with patch(
        "elspeth.web.composer.service.compute_availability",
        return_value=ComposerAvailability(available=True, model="test-model", provider="test"),
    ):
        composer = ComposerServiceImpl.for_trained_operator(
            catalog=app.state.catalog_service,
            settings=_make_settings(tmp_path),
            sessions_service=sessions,
            session_engine=sessions._engine,
        )
    monkeypatch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    app.state.composer_service = composer
    monkeypatch.setattr(
        "elspeth.web.sessions.routes._helpers._runtime_preflight_for_state",
        _async_return(
            ValidationResult(
                is_valid=True,
                checks=[],
                errors=[],
                readiness={"authoring_valid": True, "execution_ready": True, "completion_ready": True, "blockers": []},
            )
        ),
    )
    yield SimpleNamespace(
        app=app,
        sessions=sessions,
        session=session,
        message=message,
        record=record,
        state=state,
        composer=composer,
        client=SyncASGITestClient(app),
        quiet_client=SyncASGITestClient(app, raise_server_exceptions=False),
        tmp_path=tmp_path,
    )


async def _compose(ws: SimpleNamespace, *responses: Any) -> Any:
    with patch("litellm.acompletion", new=_ScriptedProvider(*responses).complete):
        return await ws.composer.compose(
            ws.message.content,
            [],
            ws.state,
            session_id=str(ws.session.id),
            current_state_id=str(ws.record.id) if ws.record is not None else None,
            user_id="alice",
            user_message_id=str(ws.message.id),
        )


def _accept(ws: SimpleNamespace, proposal: Any, *, client: Any = None) -> Any:
    body = {"draft_hash": proposal.pipeline_metadata.draft_hash} if proposal.pipeline_metadata is not None else None
    return (client or ws.client).post(f"/api/sessions/{ws.session.id}/proposals/{proposal.id}/accept", json=body)


async def _blob_deletions(ws: SimpleNamespace, count: int) -> Sequence[dict[str, Any]]:
    deletions = []
    for index in range(count):
        with fenced_operation_context(ws.sessions._engine, str(ws.session.id), operation_kind=SessionOperationKind.CREATE) as operation:
            blob = await BlobServiceImpl(ws.sessions._engine, ws.tmp_path).create_blob(
                ws.session.id,
                f"retained-{index}.txt",
                b"original",
                "text/plain",
                session_operation_context=operation,
                origin=UserRequest(),
            )
        deletions.append({"id": f"call_delete_{index}", "name": "delete_blob", "arguments": {"blob_id": str(blob.id)}})
    return deletions


@pytest.mark.asyncio
async def test_staged_pipeline_retained_by_an_interrupted_batch_can_still_be_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staged call and its later commit share one call ID, and only the commit is a dispatch.

    A batch that stops part-way drains its attempted calls into history, so the
    successful staging result is stored beside the still-pending proposal.
    """
    async with _workspace(tmp_path, monkeypatch) as ws:
        batch = _raw_fake_llm_response(
            tool_calls=(
                {"id": "call_pipeline", "name": "set_pipeline", "arguments": _pipeline_args(tmp_path, ws.session.id)},
                *await _blob_deletions(ws, 10),
            )
        )
        with pytest.raises(ComposerConvergenceError) as stopped:
            await _compose(ws, batch)
        assert stopped.value.failed_turn is None
        staged = stopped.value.tool_invocations[0]
        assert (staged.tool_call_id, staged.status) == ("call_pipeline", ComposerToolStatus.SUCCESS)
        with fenced_operation_context(ws.sessions._engine, str(ws.session.id), operation_kind=SessionOperationKind.COMPOSE) as operation:
            # What the convergence response persists for this failure.
            bindings = await _persist_turn_audit_cohort(
                ws.sessions,
                ws.session.id,
                stopped.value.tool_invocations,
                (),
                tool_composition_state_id=None,
                llm_composition_state_id=None,
                plugin_crash_pending=True,
                session_operation_context=operation,
            )
        assert bindings == ()
        (proposal,) = [p for p in await ws.sessions.list_composition_proposals(ws.session.id) if p.tool_name == "set_pipeline"]
        response = _accept(ws, proposal)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "committed"
        # The committed proposal and its two same-ID records still verify on reload.
        assert _accept(ws, proposal).status_code == 200
        listed = ws.client.get(f"/api/sessions/{ws.session.id}/proposals")
        assert listed.status_code == 200
        assert {row["status"] for row in listed.json() if row["tool_name"] == "set_pipeline"} == {"committed"}


@pytest.mark.asyncio
async def test_staged_pipeline_is_accepted_after_an_ordinary_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        await _compose(ws, _raw_tool_turn("call_pipeline", "set_pipeline", _pipeline_args(tmp_path, ws.session.id)))
        (proposal,) = await ws.sessions.list_composition_proposals(ws.session.id)
        response = _accept(ws, proposal)
        assert response.status_code == 200, response.text
        assert _accept(ws, proposal).status_code == 200


def _admission(result: Any, call_id: str) -> AdmittedOperation | None:
    (invocation,) = [item for item in result.tool_invocations if item.tool_call_id == call_id]
    return invocation.admission


def _meaning(model: Any) -> str:
    """The digest of the arguments a handler consumes, computed from its own model."""
    return stable_hash(project_admitted_arguments(model).to_dict())


def _authoring_evidence(engine: Any, session_id: Any, call_id: str) -> list[ComposerDiagnosticEvidence]:
    """Reload the durable private evidence for one call."""
    with engine.connect() as conn:
        rows = conn.execute(select(chat_messages_table.c.tool_calls).where(chat_messages_table.c.session_id == str(session_id))).scalars()
        evidence = [
            ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id=str(session_id))
            for calls in rows
            for envelope in calls or ()
            if is_diagnostic_evidence_envelope(envelope)
        ]
    return [item for item in evidence if item.tool_call_id == call_id and item.evidence_id.startswith("tool-authoring")]


def _private_admission(ws: SimpleNamespace, call_id: str) -> AdmissionEvidence | None:
    (matching,) = _authoring_evidence(ws.sessions._engine, ws.session.id, call_id)
    return matching.admission


def _kept(operation: AdmittedOperation) -> AdmissionEvidence:
    """What private evidence keeps of an operation when it has the complete arguments."""
    return AdmissionEvidence(operation.reference, operation.arguments_hash, operation.scope)


def _derived_from_the_arguments(engine: Any, session_id: Any, operation: AdmittedOperation) -> list[str]:
    """Name every stored record that holds something computed from the arguments the call was admitted with."""
    found = []
    with engine.connect() as conn:
        for table in metadata.sorted_tables:
            if "session_id" not in table.c:
                continue
            for row in conn.execute(select(table).where(table.c.session_id == str(session_id))).mappings():
                for column, value in row.items():
                    if column == "tool_calls" and value:
                        for envelope in value:
                            if operation.arguments_hash in json.dumps(envelope) or operation.digest in json.dumps(envelope):
                                found.append(envelope["_kind"])
                    elif operation.arguments_hash in str(value) or operation.digest in str(value):
                        found.append(f"{table.name}.{column}")
    return sorted(found)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("patch_fields", "outcome"),
    [
        pytest.param({"name": "Renamed"}, ComposerToolStatus.SUCCESS, id="staged"),
        pytest.param({"name": "Committed pipeline"}, ComposerToolStatus.SUCCESS, id="unchanged"),
        pytest.param({"name": "   "}, ComposerToolStatus.ARG_ERROR, id="refused-arguments"),
    ],
)
async def test_an_approval_preview_records_the_operation_it_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch_fields: dict[str, str], outcome: ComposerToolStatus
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        result = await _compose(ws, _raw_tool_turn("call_metadata", "set_metadata", {"patch": patch_fields}))
        (invocation,) = result.tool_invocations
        assert invocation.status is outcome
        admission = invocation.admission
        if outcome is ComposerToolStatus.ARG_ERROR:
            assert admission is None
        else:
            assert admission is not None
            assert admission.arguments_hash == _meaning(_SetMetadataArgumentsModel.model_validate({"patch": patch_fields}))
            assert admission.scope.version == ws.state.version
            assert admission.scope.content_hash == composition_content_hash(ws.state)
        assert _private_admission(ws, "call_metadata") == (_kept(admission) if admission is not None else None)


@pytest.mark.asyncio
async def test_a_refused_preview_records_the_operation_it_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        result = await _compose(ws, _raw_tool_turn("call_remove", "remove_node", {"id": "absent"}))
        assert [item.status for item in result.tool_invocations] == [ComposerToolStatus.FAILED]
        admission = _admission(result, "call_remove")
        assert admission is not None
        assert admission.tool_name == "remove_node"
        assert await ws.sessions.list_composition_proposals(ws.session.id) == []


@pytest.mark.asyncio
async def test_a_preview_that_fails_after_admission_keeps_its_operation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("preview finalizer failed")

    monkeypatch.setattr("elspeth.web.composer.tool_batch._finalize_completed_incremental_mutation", broken)
    async with _workspace(tmp_path, monkeypatch) as ws:
        with pytest.raises(ComposerPluginCrashError):
            await _compose(ws, _raw_tool_turn("call_metadata", "set_metadata", {"patch": {"name": "Renamed"}}))
        assert _private_admission(ws, "call_metadata") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["update_blob", "delete_blob"])
async def test_a_blob_preview_records_the_operation_it_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        (deletion,) = await _blob_deletions(ws, 1)
        arguments = deletion["arguments"] | ({"content": "replaced"} if tool_name == "update_blob" else {})
        result = await _compose(ws, _raw_tool_turn("call_blob", tool_name, arguments))
        admission = _admission(result, "call_blob")
        assert admission is not None
        model = UpdateBlobArgumentsModel if tool_name == "update_blob" else BlobIdArgumentsModel
        assert admission.arguments_hash == _meaning(model.model_validate(arguments))
        assert len(await ws.sessions.list_composition_proposals(ws.session.id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trust_mode", "inline"),
    [
        pytest.param("explicit_approve", False, id="approval-file"),
        pytest.param("auto_commit", False, id="auto-file"),
        pytest.param("auto_commit", True, id="auto-inline"),
    ],
)
async def test_pipeline_admission_keeps_the_authored_arguments_through_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust_mode: Any, inline: bool
) -> None:
    """Custody rewrites the stored pipeline; the admission stays with what the model sent."""
    async with _workspace(tmp_path, monkeypatch) as ws:
        await ws.sessions.update_composer_preferences(ws.session.id, trust_mode=trust_mode, density_default="high", actor="user:alice")
        arguments = _pipeline_args(tmp_path, ws.session.id)
        if inline:
            arguments["source"] = _inline_pipeline_args(tmp_path)["source"]
        result = await _compose(ws, _raw_tool_turn("call_pipeline", "set_pipeline", arguments))
        admission = _admission(result, "call_pipeline")
        assert admission is not None
        assert admission.arguments_hash == _meaning(SetPipelineArgumentsModel.model_validate(arguments))
        assert admission.scope.content_hash == composition_content_hash(ws.state)
        assert _private_admission(ws, "call_pipeline") == _kept(admission)


@pytest.mark.asyncio
async def test_an_inline_pipeline_proposal_keeps_the_authored_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Approval custody moves the inline file into a blob before the proposal is stored."""
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    arguments = _inline_pipeline_args(tmp_path)
    with _approval_job(harness) as context:
        await _compose_effect_receipt_case(
            harness,
            tmp_path,
            monkeypatch,
            context=context,
            call_id="call_inline",
            tool_name="set_pipeline",
            arguments=arguments,
            fail_audit=False,
        )
    _responses, (evidence,), _kinds = read_tool_audit(harness.engine, harness.session_id, "call_inline", expected_fence=context.fence)
    with harness.engine.connect() as conn:
        created = conn.execute(select(proposal_events_table.c.payload)).scalar_one()
    admission = evidence.admission
    assert admission is not None and created["admission_reference"] == admission.reference
    assert admission.arguments_hash == _meaning(SetPipelineArgumentsModel.model_validate(arguments))
    # The file's receipt names the same operation, though its own arguments are the prepared ones.
    (finding,) = await harness.sessions.read_composer_effect_receipts(UUID(harness.session_id))
    assert (finding.outcome, finding.receipt.admission_reference) == ("proposal_backed", admission.reference)
    assert finding.receipt.arguments_hash != admission.arguments_hash


def _event(ws: SimpleNamespace, proposal: Any, event_type: str) -> tuple[str, dict[str, Any]]:
    """Read one stored event's actor and payload, independently of the service."""
    with ws.sessions._engine.connect() as conn:
        row = conn.execute(
            select(proposal_events_table).where(
                proposal_events_table.c.proposal_id == str(proposal.id), proposal_events_table.c.event_type == event_type
            )
        ).one()
    return row.actor, row.payload


def _rewrite_creation(ws: SimpleNamespace, proposal: Any, change: Callable[[dict[str, Any]], None]) -> None:
    _actor, payload = _event(ws, proposal, "proposal.created")
    change(payload)
    with ws.sessions._engine.begin() as conn:
        conn.execute(
            update(proposal_events_table)
            .where(proposal_events_table.c.proposal_id == str(proposal.id), proposal_events_table.c.event_type == "proposal.created")
            .values(payload=payload)
        )


def _stored(payload: dict[str, Any]) -> AdmittedOperation:
    stored = payload["admission"]
    return AdmittedOperation.from_record(
        stored["canonical"], stored["hash"], tool_name=json.loads(stored["canonical"])["tool_name"], reference=stored["reference"]
    )


def _substitute(payload: dict[str, Any], operation: AdmittedOperation) -> None:
    """Replace the admission with another internally consistent one."""
    payload["admission"].update(canonical=operation.canonical, hash=operation.digest)


def _graph(ws: SimpleNamespace) -> tuple[Any, ...]:
    with ws.sessions._engine.connect() as conn:
        states = conn.execute(select(composition_states_table.c.id)).all()
        blobs = conn.execute(select(blobs_table.c.id, blobs_table.c.content_hash)).all()
    return states, blobs


def _staged_arguments(tmp_path: Path, ws: SimpleNamespace, tool_name: str, blob_id: str) -> dict[str, Any]:
    if tool_name == "set_metadata":
        return {"patch": {"name": "Renamed"}}
    if tool_name == "update_blob":
        return {"blob_id": blob_id, "content": "replaced"}
    return _pipeline_args(tmp_path, ws.session.id)


async def _staged(ws: SimpleNamespace, tool_name: str) -> tuple[Any, Any]:
    (deletion,) = await _blob_deletions(ws, 1)
    arguments = _staged_arguments(ws.tmp_path, ws, tool_name, deletion["arguments"]["blob_id"])
    result = await _compose(ws, _raw_tool_turn("call_staged", tool_name, arguments))
    (proposal,) = await ws.sessions.list_composition_proposals(ws.session.id)
    return result, proposal


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["set_metadata", "update_blob", "set_pipeline"])
async def test_a_proposal_is_created_with_the_admission_of_its_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        result, proposal = await _staged(ws, tool_name)
        _actor, payload = _event(ws, proposal, "proposal.created")
        admission = _admission(result, "call_staged")
        assert admission is not None
        if tool_name == "set_pipeline":
            # The row holds the prepared pipeline, so the event only refers to what the model sent.
            assert "admission" not in payload
            assert payload["admission_reference"] == admission.reference
        else:
            assert (_stored(payload), payload["admission"]["reference"]) == (admission, admission.reference)
        assert _private_admission(ws, "call_staged") == _kept(admission)
        listed = ws.client.get(f"/api/sessions/{ws.session.id}/proposal-events")
        assert listed.status_code == 200, listed.text
        created = [event for event in listed.json() if event["event_type"] == "proposal.created"]
        assert [event["payload"]["tool_name"] for event in created] == [tool_name]
        assert created[0]["payload"].keys().isdisjoint({"admission", "admission_reference"})


_CREATION_CHANGES: dict[str, Callable[[AdmittedOperation], AdmittedOperation]] = {
    "another-session": lambda op: replace(op, scope=replace(op.scope, subject_hash=stable_hash({"session_scope": f"session:{uuid4()}"}))),
    "another-base": lambda op: replace(op, scope=replace(op.scope, content_hash="0" * 64)),
    "another-tool": lambda op: replace(op, tool_name="remove_node"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "change"),
    [
        *(("set_metadata", change) for change in _CREATION_CHANGES),
        # A file change never reads the graph, so a later graph state is not a different change.
        *(("update_blob", change) for change in _CREATION_CHANGES if change != "another-base"),
    ],
)
async def test_acceptance_refuses_a_substituted_admission_before_any_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, change: str
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, tool_name)
        _rewrite_creation(ws, proposal, lambda payload: _substitute(payload, _CREATION_CHANGES[change](_stored(payload))))
        before = _graph(ws)
        with pytest.raises(AuditIntegrityError):
            _accept(ws, proposal)
        assert _graph(ws) == before


def _install_later_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every argument model one more supplied path, as a later build with changed arguments would."""
    supplied = admitted_arguments._supplied_paths

    def changed(value: Any, prefix: Any = ()) -> Any:
        yield from supplied(value, prefix)
        if prefix == ():
            yield ("later_field",)

    monkeypatch.setattr(admitted_arguments, "_supplied_paths", changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["set_metadata", "update_blob"])
async def test_a_proposal_from_an_earlier_version_is_refused_and_can_be_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, tool_name)
        before = _graph(ws)
        _install_later_build(monkeypatch)
        for _attempt in range(2):
            refused = _accept(ws, proposal)
            assert refused.status_code == 409, refused.text
            detail = refused.json()["detail"]
            assert (detail["error_type"], detail["tool_name"]) == ("proposal_from_earlier_version", tool_name)
            assert "earlier version" in detail["detail"]
            assert "again" in detail["detail"]
        assert _graph(ws) == before
        (listed,) = await ws.sessions.list_composition_proposals(ws.session.id)
        assert listed.status == "pending"
        rejected = ws.client.post(f"/api/sessions/{ws.session.id}/proposals/{proposal.id}/reject", json={})
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "rejected"
        assert _graph(ws) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", list(_CREATION_CHANGES))
async def test_an_earlier_version_does_not_excuse_any_other_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, "set_metadata")
        _rewrite_creation(ws, proposal, lambda payload: _substitute(payload, _CREATION_CHANGES[change](_stored(payload))))
        before = _graph(ws)
        _install_later_build(monkeypatch)
        with pytest.raises(AuditIntegrityError):
            _accept(ws, proposal)
        assert _graph(ws) == before


@pytest.mark.asyncio
async def test_a_later_version_finishes_a_file_change_that_already_happened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The earlier version ran the recorded change, so only its settlement is left to do."""
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, "update_blob")

        async def interrupted(**_kwargs: Any) -> Any:
            raise RuntimeError("interrupted before settlement")

        with monkeypatch.context() as stop:
            stop.setattr(ws.sessions, "accept_composition_proposal", interrupted)
            assert _accept(ws, proposal, client=ws.quiet_client).status_code == 500
        changed = _graph(ws)[1]
        _install_later_build(monkeypatch)
        monkeypatch.setattr("elspeth.web.sessions.routes.composer.proposals.execute_tool", None)
        accepted = _accept(ws, proposal)
        assert accepted.status_code == 200, accepted.text
        assert _graph(ws)[1] == changed


@pytest.mark.asyncio
async def test_a_later_version_accepts_a_staged_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pipeline is stored whole after preparation, and the stored pipeline is what binds its acceptance."""
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, "set_pipeline")
        _install_later_build(monkeypatch)
        accepted = _accept(ws, proposal)
        assert accepted.status_code == 200, accepted.text


@pytest.mark.asyncio
async def test_a_later_version_recovers_an_interrupted_pipeline_settlement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws, _interrupted_settlement(ws, monkeypatch) as (proposal, executions):
        _install_later_build(monkeypatch)
        recovered = _accept(ws, proposal)
        assert recovered.status_code == 200, recovered.text
        assert executions == ["set_pipeline"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["set_metadata", "update_blob", "set_pipeline"])
@pytest.mark.parametrize("change", ["admission-absent", "arguments", "base"])
async def test_acceptance_refuses_a_proposal_detached_from_its_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, change: str
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, tool_name)
        if change == "admission-absent":
            _rewrite_creation(
                ws, proposal, lambda payload: payload.pop("admission_reference" if tool_name == "set_pipeline" else "admission")
            )
        else:
            values: dict[str, Any] = {"base_state_id": None}
            if change == "arguments":
                (deletion,) = await _blob_deletions(ws, 1)
                values = {"arguments_json": _staged_arguments(tmp_path, ws, tool_name, deletion["arguments"]["blob_id"])}
                if tool_name == "set_metadata":
                    values = {"arguments_json": {"patch": {"name": "Another name"}}}
                elif tool_name == "set_pipeline":
                    values = {"arguments_json": _pipeline_args(tmp_path, ws.session.id, name="Another name")}
            with ws.sessions._engine.begin() as conn:
                conn.execute(update(composition_proposals_table).values(**values))
        before = _graph(ws)
        # The stored row alone is refused, before anything is admitted from it.
        bound_in_the_event = tool_name != "set_pipeline" and change != "admission-absent"
        with pytest.raises(AuditIntegrityError, match="creation event binding is malformed" if bound_in_the_event else None):
            _accept(ws, proposal)
        assert _graph(ws) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["set_metadata", "update_blob"])
async def test_acceptance_records_the_operation_it_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str) -> None:
    """The user's acceptance is its own admitted attempt at the same change."""
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, tool_name)
        # Keep the comparison to the meaning: today's policy may legitimately differ.
        _rewrite_creation(
            ws,
            proposal,
            lambda payload: _substitute(payload, replace(_stored(payload), scope=replace(_stored(payload).scope, policy_hash="0" * 64))),
        )
        assert _accept(ws, proposal).status_code == 200
        actor, payload = _event(ws, proposal, "proposal.accepted")
        created = _stored(_event(ws, proposal, "proposal.created")[1])
        accepted = _stored(payload)
        assert actor == "user:alice"
        assert (accepted.tool_name, accepted.arguments_hash) == (created.tool_name, created.arguments_hash)
        assert accepted.scope.policy_hash != created.scope.policy_hash
        listed = ws.client.get(f"/api/sessions/{ws.session.id}/proposal-events").json()
        assert all("admission" not in event["payload"] for event in listed)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["set_metadata", "update_blob", "set_pipeline"])
async def test_only_a_record_with_the_complete_arguments_keeps_their_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    """The ordinary records of a call refer to its operation; an ordinary proposal's row stores the arguments themselves."""
    async with _workspace(tmp_path, monkeypatch) as ws:
        result, proposal = await _staged(ws, tool_name)
        admission = _admission(result, "call_staged")
        assert admission is not None
        assert _accept(ws, proposal).status_code == 200
        ordinary = [] if tool_name == "set_pipeline" else ["proposal_events.payload"] * 2
        # A pipeline named by path needs no preparation, so its acceptance admits the same arguments again.
        private = [DIAGNOSTIC_EVIDENCE_KIND] * (2 if tool_name == "set_pipeline" else 1)
        assert _derived_from_the_arguments(ws.sessions._engine, ws.session.id, admission) == [*private, *ordinary]


@pytest.mark.asyncio
async def test_a_refused_acceptance_records_the_operation_it_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, "set_metadata")
        monkeypatch.setattr(
            "elspeth.web.sessions.routes.composer.proposals.qualify_editable_checkpoint",
            lambda _state: SimpleNamespace(eligible=False, reason_codes=("edge_unknown_node",)),
        )
        assert _accept(ws, proposal).status_code == 422
        actor, payload = _event(ws, proposal, "proposal.rejected")
        assert actor == "system:auto_reject_validation_failed:user:alice"
        assert _stored(payload).arguments_hash == _stored(_event(ws, proposal, "proposal.created")[1]).arguments_hash
        (listed,) = await ws.sessions.list_composition_proposals(ws.session.id)
        assert listed.status == "rejected"


@asynccontextmanager
async def _interrupted_settlement(ws: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, list[str]]]:
    """Accept a staged pipeline, stop after its execution is audited, then restore the service."""
    executions: list[str] = []
    execute = pipeline_commit.execute_tool

    def counted(tool_name: str, *args: Any, **kwargs: Any) -> Any:
        executions.append(tool_name)
        return execute(tool_name, *args, **kwargs)

    monkeypatch.setattr(pipeline_commit, "execute_tool", counted)
    _result, proposal = await _staged(ws, "set_pipeline")

    async def interrupted(**_kwargs: Any) -> Any:
        raise RuntimeError("interrupted before settlement")

    with monkeypatch.context() as stop:
        stop.setattr(ws.sessions, "settle_pipeline_composition_proposal_finish_once", interrupted)
        assert _accept(ws, proposal, client=ws.quiet_client).status_code == 500
    assert executions == ["set_pipeline"]
    # An interrupted process never closes its operation; its lease runs out.
    with ws.sessions._engine.begin() as conn:
        expired = datetime.now(UTC) - timedelta(minutes=1)
        conn.execute(update(session_operation_fences_table).values(lease_expires_at=expired))
    yield proposal, executions


def _executed_dispatch(ws: SimpleNamespace, proposal: Any) -> tuple[str, dict[str, Any]]:
    """Return the row and envelope of the one executed call; the staging call names its proposal."""
    found = []
    with ws.sessions._engine.connect() as conn:
        for row in conn.execute(select(chat_messages_table.c.id, chat_messages_table.c.tool_calls)):
            for envelope in row.tool_calls or ():
                invocation = envelope.get("invocation", {})
                if invocation.get("tool_call_id") == proposal.tool_call_id and "staged_proposal_id" not in invocation:
                    found.append((row.id, envelope))
    ((message_id, envelope),) = found
    return message_id, envelope


@pytest.mark.asyncio
async def test_pipeline_acceptance_binds_the_operation_it_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        _result, proposal = await _staged(ws, "set_pipeline")
        assert _accept(ws, proposal).status_code == 200
        _actor, payload = _event(ws, proposal, "proposal.accepted")
        _message_id, envelope = _executed_dispatch(ws, proposal)
        invocation = envelope["invocation"]
        assert payload["dispatch"]["admission_reference"] == invocation["admission_reference"]
        # The acceptance is its own admitted attempt. The executor admits the prepared pipeline.
        created = _event(ws, proposal, "proposal.created")[1]["admission_reference"]
        assert invocation["admission_reference"] != created
        recorded = {
            item.admission.reference: item.admission.scope
            for item in _authoring_evidence(ws.sessions._engine, ws.session.id, proposal.tool_call_id)
            if item.admission is not None
        }
        assert recorded.keys() == {created, invocation["admission_reference"]}
        staged, executed = recorded[created], recorded[invocation["admission_reference"]]
        assert (executed.subject_hash, executed.content_hash) == (staged.subject_hash, staged.content_hash)


@pytest.mark.asyncio
async def test_interrupted_pipeline_settlement_recovers_without_running_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws, _interrupted_settlement(ws, monkeypatch) as (proposal, executions):
        _message_id, envelope = _executed_dispatch(ws, proposal)
        recovered = _accept(ws, proposal)
        assert recovered.status_code == 200, recovered.text
        replayed = _accept(ws, proposal)
        assert replayed.status_code == 200, replayed.text
        assert executions == ["set_pipeline"]
        _actor, payload = _event(ws, proposal, "proposal.accepted")
        assert payload["dispatch"]["admission_reference"] == envelope["invocation"]["admission_reference"]
        assert _executed_dispatch(ws, proposal)[1] == envelope


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["no-operation", "another-base", "another-result"])
async def test_recovery_refuses_a_substituted_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws, _interrupted_settlement(ws, monkeypatch) as (proposal, executions):
        message_id, envelope = _executed_dispatch(ws, proposal)
        invocation = envelope["invocation"]
        if change == "no-operation":
            invocation["admission_reference"] = None
        elif change == "another-base":
            invocation["version_before"] += 1
        else:
            invocation["result_canonical"], invocation["result_hash"] = canonical_json_and_hash(
                {**json.loads(invocation["result_canonical"]), "pipeline_content_hash": "0" * 64}
            )
        with ws.sessions._engine.begin() as conn:
            conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == message_id).values(tool_calls=[envelope]))
        before = _graph(ws)
        assert _accept(ws, proposal, client=ws.quiet_client).status_code == 500
        assert _graph(ws) == before
        assert executions == ["set_pipeline"]
