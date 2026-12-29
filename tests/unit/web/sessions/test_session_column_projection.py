"""Session reads, recovery and fork disclosure agree on the stored graph columns."""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Engine, insert, null

from elspeth.contracts.composer_state import CompositionStatePayload
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.state import CompositionMetadataNameError, CompositionRestoreError, CompositionState
from elspeth.web.sessions import converters
from elspeth.web.sessions.converters import CompositionColumnPayload, state_from_record
from elspeth.web.sessions.graph_recovery import GraphRecoveryTargetUnavailable, read_editable_checkpoint
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord
from elspeth.web.sessions.routes.sessions import _rewrite_fork_state_blob_custody
from elspeth.web.sessions.state_envelope import envelope_state_column
from tests.unit.web.conftest import _make_session


def _record(form: str) -> CompositionStateRecord:
    record = CompositionStateRecord(
        id=uuid4(),
        session_id=uuid4(),
        version=3,
        nodes=None,
        edges=None,
        outputs=None,
        metadata_={"name": "Saved draft", "description": ""},
        is_valid=False,
        validation_errors=None,
        created_at=datetime.now(UTC),
        derived_from_state_id=None,
        composer_meta={"implicit_decisions": {"schema_version": 2, "entries": []}},
    )
    if form == "null":
        return record
    if form == "empty":
        return replace(record, sources={}, nodes=[], edges=[], outputs=[])
    assert form == "named"
    left = {"plugin": "csv", "on_success": "left_rows", "on_validation_failure": "discard", "options": {"path": "left.csv"}}
    right = {"plugin": "csv", "on_success": "right_rows", "on_validation_failure": "discard", "options": {"path": "right.csv"}}
    return replace(record, sources={"left": left, "right": right}, nodes=[], edges=[], outputs=[])


def _recover(engine: Engine, record: CompositionStateRecord) -> CompositionState:
    with engine.begin() as conn:
        _make_session(conn, session_id=str(record.session_id))
        conn.execute(
            insert(composition_states_table).values(
                id=str(record.id),
                session_id=str(record.session_id),
                version=record.version,
                sources=null() if record.sources is None else envelope_state_column(record.sources),
                nodes=null() if record.nodes is None else envelope_state_column(record.nodes),
                edges=null() if record.edges is None else envelope_state_column(record.edges),
                outputs=null() if record.outputs is None else envelope_state_column(record.outputs),
                metadata_=envelope_state_column(record.metadata_),
                is_valid=False,
                created_at=record.created_at,
                provenance="session_seed",
            )
        )
    with engine.connect() as conn:
        return read_editable_checkpoint(conn, record.session_id, record.id)


def _fork(record: CompositionStateRecord, data_dir: Path) -> CompositionStateData:
    rewritten = _rewrite_fork_state_blob_custody(
        record,
        {},
        {},
        parent_blob_refs=frozenset(),
        data_dir=data_dir,
        parent_session_id=record.session_id,
        child_session_id=uuid4(),
    )
    assert rewritten is not None
    return rewritten


@pytest.mark.parametrize("form", ["null", "empty", "named"])
@pytest.mark.parametrize("surface", ["read", "recovery", "fork"])
def test_session_column_projection_preserves_current_shapes(engine: Engine, tmp_path: Path, form: str, surface: str) -> None:
    record = _record(form)
    if surface == "fork":
        forked = _fork(record, tmp_path)
        # The reconstructed graph drives disclosure, not the columns to write.
        assert (forked.sources, forked.nodes, forked.edges, forked.outputs, forked.metadata_) == (
            record.sources,
            record.nodes,
            record.edges,
            record.outputs,
            record.metadata_,
        ), "fork changed persisted column presence or content"
        assert forked.composer_meta is not None
        entries = forked.composer_meta["implicit_decisions"]["entries"]
        if form == "named":
            assert [entry["value"] for entry in entries if entry["path"] == "source.path"] == ["left.csv", "right.csv"]
        else:
            assert entries == (), "fork disclosure reconstructed content from empty columns"
        return

    state = state_from_record(record) if surface == "read" else _recover(engine, record)
    written = state.to_dict()
    assert written["version"] == 3
    assert written["metadata"] == {"name": "Saved draft", "description": ""}
    assert written["nodes"] == written["edges"] == written["outputs"] == [], surface
    assert written["sources"] == (deep_thaw(record.sources) if form == "named" else {}), surface


@pytest.mark.parametrize(
    ("column", "bad"),
    [
        pytest.param("sources", [], id="sources-array"),
        pytest.param("nodes", {}, id="nodes-object"),
        pytest.param("edges", {}, id="edges-object"),
        pytest.param("outputs", {}, id="outputs-object"),
    ],
)
@pytest.mark.parametrize("surface", ["read", "recovery", "fork"])
def test_session_column_projection_refuses_one_wrong_container(
    engine: Engine, tmp_path: Path, surface: str, column: str, bad: list[None] | dict[str, None]
) -> None:
    record = replace(_record("empty"), **{column: bad})
    if surface == "fork":
        # Custody traversal checks sources, nodes and outputs before disclosure restore.
        error = CompositionRestoreError if column == "edges" else AuditIntegrityError
        with pytest.raises(error, match=column):
            _fork(record, tmp_path)
    elif surface == "recovery":
        with pytest.raises(CompositionRestoreError, match=column):
            _recover(engine, record)
    else:
        with pytest.raises(CompositionRestoreError, match=column):
            state_from_record(record)


def test_recovery_rejects_original_and_writer_disagreement(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    write_state = CompositionState.to_dict

    def changed_writer(state: CompositionState) -> CompositionStatePayload:
        written = write_state(state)
        written["metadata"]["name"] = "Rewritten by the writer"
        return written

    monkeypatch.setattr(CompositionState, "to_dict", changed_writer)
    with pytest.raises(GraphRecoveryTargetUnavailable, match="cannot be reconstructed without changing content"):
        _recover(engine, _record("named"))


def test_recovery_compares_pre_admission_content_even_when_admission_mutates_input(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    class MutatingAdmission:
        @staticmethod
        def from_dict(payload: CompositionColumnPayload) -> CompositionState:
            state = replace(CompositionState.from_dict(payload), version=payload["version"] + 1)
            written = state.to_dict()
            payload["version"] = written["version"]
            assert canonical_json(payload) == canonical_json(written)
            return state

    monkeypatch.setattr(converters, "CompositionState", MutatingAdmission)
    recovered: CompositionState | None
    try:
        recovered = _recover(engine, _record("empty"))
    except GraphRecoveryTargetUnavailable as exc:
        assert str(exc) == "Recovery target cannot be reconstructed without changing content"
        recovered = None
    assert recovered is None, "Recovery accepted a version that differs from the stored row"


def test_recovery_preserves_admission_refusal_when_projection_cannot_be_canonicalized(engine: Engine) -> None:
    # This value is neither a valid metadata name nor a canonical JSON integer.
    record = replace(_record("empty"), metadata_={"name": 2**53, "description": ""})
    with pytest.raises(AuditIntegrityError, match=r"^Saved composition state cannot be restored$") as refused:
        _recover(engine, record)
    assert isinstance(refused.value.__cause__, CompositionMetadataNameError)
    assert str(refused.value.__cause__) == "metadata.name must be text"
