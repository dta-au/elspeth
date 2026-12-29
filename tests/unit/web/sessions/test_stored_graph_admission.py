"""One bad graph must not hide another version of the same draft."""

from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.sessions.converters import composition_save_columns, state_from_committed_record
from elspeth.web.sessions.inline_blob_preflight import InlinePreflightState, inline_blob_refs
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.pending_interpretation import StoredDraft, _find_interpretation_review_node, _find_llm_transform_node
from elspeth.web.sessions.protocol import CompositionStateData, UnavailableCompositionStateVersion
from elspeth.web.sessions.state_envelope import envelope_state_column
from tests.unit.web.sessions.test_routes import _make_app, _save_test_composition_state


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
    earlier = await service.get_state(first.id)
    restored = state_from_committed_record(earlier)
    assert restored.to_dict() == draft.to_dict()
    assert restored is state_from_committed_record(earlier)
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
