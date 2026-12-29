"""One bad graph must not hide another version of the same draft."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions import converters
from elspeth.web.sessions.converters import composition_save_columns, state_from_committed_record, state_from_record
from elspeth.web.sessions.inline_blob_preflight import InlinePreflightState, inline_blob_refs
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.pending_interpretation import StoredDraft, _find_interpretation_review_node, _find_llm_transform_node
from elspeth.web.sessions.protocol import CompositionStateData, UnavailableCompositionStateVersion
from elspeth.web.sessions.state_envelope import envelope_state_column
from tests.unit.web.composer.test_tools import execute_tool
from tests.unit.web.sessions.test_routes import _install_stored_review_handlers, _make_app, _save_test_composition_state


def _draft() -> CompositionState:
    return CompositionState(
        sources={"s": SourceSpec("unknown", "in", {}, "discard")},
        nodes=(NodeSpec("n", "transform", "llm", "in", "out", "discard", {"prompt_template": "ask"}, None, None, None, None, None, None),),
        edges=(EdgeSpec("e", "s", "n", "on_success", None),),
        outputs=(OutputSpec("out", "unknown", {}, "discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


@pytest.mark.asyncio
async def test_node_option_named_source_authoring_survives_tool_and_import(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Options", "local")
    result = execute_tool(
        "upsert_node",
        {
            "id": "n",
            "node_type": "transform",
            "plugin": "passthrough",
            "input": "in",
            "on_success": "out",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "source_authoring": {}},
        },
        _draft(),
        create_catalog_service(),
    )
    assert result.success
    data = CompositionStateData(**composition_save_columns(result.updated_state), is_valid=False)
    row = await _save_test_composition_state(service, session.id, data, provenance="session_seed")
    assert state_from_committed_record(await service.get_state(row.id)).nodes[0].options["source_authoring"] == {}

    url = f"/api/sessions/{session.id}/state/yaml"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        node = (
            "transforms: [{name: n, plugin: passthrough, input: rows, on_success: out, on_error: discard, options: {source_authoring: 7}}]"
        )
        imported = await client.post(url, json={"yaml": node})
        assert imported.status_code == 200, imported.text
        current = await service.get_current_state(session.id)
        assert current is not None and state_from_committed_record(current).nodes[0].options["source_authoring"] == 7
        source = "sources: {orders: {plugin: csv, on_success: rows, on_validation_failure: discard, options: {source_authoring: 7}}}"
        refused = await client.post(url, json={"yaml": source})
        assert refused.status_code == 400
        assert all(word in refused.json()["detail"] for word in ("orders", "source_authoring", "Remove", "re-import"))
        assert await service.get_current_state(session.id) == current


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [False, True])
async def test_unreadable_checkpoint_reports_recovery_on_each_route(tmp_path: Path, old: bool) -> None:
    app, service = _make_app(tmp_path)
    _install_stored_review_handlers(app, tmp_path)
    app.state.blob_service = BlobServiceImpl(app.state.session_engine, app.state.settings.data_dir)
    session = await service.create_session("alice", "Graphs", "local")
    data = CompositionStateData(**composition_save_columns(_draft()), is_valid=True)
    first = await _save_test_composition_state(service, session.id, data, provenance="session_seed")
    bad = await _save_test_composition_state(service, session.id, data, provenance="session_seed")
    if old:
        await _save_test_composition_state(service, session.id, data, provenance="session_seed")
    message = await service.add_message(session.id, "user", "Go", composition_state_id=bad.id, writer_principal="route_user_message")
    with service._engine.begin() as conn:
        if old:
            conn.exec_driver_sql("UPDATE composition_states SET nodes = ? WHERE id = ?", ("{", str(bad.id)))
        else:
            conn.execute(composition_states_table.update().where(composition_states_table.c.id == str(bad.id)).values(metadata_=None))
    base = f"/api/sessions/{session.id}"
    other = await service.create_session("alice", "Unrelated", "local")
    with pytest.raises(AuditIntegrityError, match="checkpoint belongs to another session"):
        await service.get_state_in_session(bad.id, other.id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        state = await client.get(base + "/state")
        assert state.status_code == (200 if old else 409)
        responses = [
            await client.post(base + "/state/revert", json={"operation_id": str(uuid4()), "state_id": str(bad.id)}),
            await client.post(
                base + "/fork",
                json={"operation_id": str(uuid4()), "from_message_id": str(message.id), "new_message_content": "Edit"},
            ),
        ]
        if not old:
            responses.append(await client.get(base + "/state/yaml"))
        for response in responses:
            assert response.status_code == 409, response.text
            detail = response.json()["detail"]
            assert detail["error_type"] == "composition_state_unavailable"
            assert "Revert" in detail["detail"]
            assert detail["state_id"] == str(bad.id) and detail["version"] == bad.version
            assert detail["revert_target"] == {"state_id": str(first.id), "version": first.version}
            if not old:
                assert response.json() == state.json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "damaged"),
    [
        ("undecodable", "{"),
        ("sources", {"s": 1}),
        ("sources", []),
        ("nodes", [{}]),
        ("nodes", {"id": "n"}),
        ("edges", [{}]),
        ("outputs", [{}]),
        ("metadata_", []),
        ("metadata_", None),
    ],
)
async def test_hydrate_before_selection_or_review(tmp_path: Path, column: str, damaged: object) -> None:
    _, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Graphs", "local")
    draft = _draft()
    data = CompositionStateData(**composition_save_columns(draft), is_valid=True)
    first = await _save_test_composition_state(service, session.id, data, provenance="session_seed")
    last = await _save_test_composition_state(service, session.id, data, provenance="session_seed")
    with service._engine.begin() as conn:
        if column == "undecodable":
            conn.exec_driver_sql("UPDATE composition_states SET nodes = ? WHERE id = ?", (damaged, str(last.id)))
        else:
            conn.execute(
                composition_states_table.update()
                .where(composition_states_table.c.id == str(last.id))
                .values({column: envelope_state_column(damaged)})
            )
    with pytest.raises(AuditIntegrityError):
        await service.get_state(last.id)
    baseline = await service.get_last_validated_state(session.id, through_version=2, exclude_version=3)
    assert baseline is not None and baseline.id == first.id
    good, bad = await service.get_state_history_page(session.id, limit=2, offset=0)
    assert good.id == first.id
    assert isinstance(bad, UnavailableCompositionStateVersion) and bad.id == last.id
    with patch.object(converters, "_read_decision_refs", wraps=converters._read_decision_refs) as read_reviews:
        earlier = await service.get_state(first.id)
        restored = state_from_committed_record(earlier)
        read_reviews.assert_called_once()
    assert restored.to_dict() == draft.to_dict()
    assert restored is state_from_committed_record(earlier)
    assert restored is state_from_record(earlier)
    assert state_from_committed_record(replace(earlier, nodes=None)).nodes == ()
    assert inline_blob_refs(InlinePreflightState.from_stored_state(earlier)) == ()
    for lookup in (_find_llm_transform_node, _find_interpretation_review_node):
        assert lookup(StoredDraft(earlier), affected_node_id="n", context="review")["plugin"] == "llm"


@pytest.mark.asyncio
async def test_null_collections_and_unfinished_draft_are_readable(tmp_path: Path) -> None:
    _, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Graphs", "local")
    empty = CompositionStateData(metadata_=_draft().to_dict()["metadata"])
    row = await _save_test_composition_state(service, session.id, empty, provenance="session_seed")
    loaded = await service.get_state(row.id)
    assert loaded.sources is loaded.nodes is loaded.edges is loaded.outputs is None
    assert state_from_committed_record(loaded).nodes == ()
    data = CompositionStateData(**composition_save_columns(replace(_draft(), outputs=())))
    row = await _save_test_composition_state(service, session.id, data, provenance="session_seed")
    assert state_from_committed_record(await service.get_state(row.id)).outputs == ()
