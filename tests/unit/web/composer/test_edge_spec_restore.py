"""Current persisted edges have required typed leaves and a nullable label."""

from __future__ import annotations

import json
from typing import assert_type

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.pipeline_proposal import (
    composition_content_hash,
    owned_composition_state_authority,
    owned_composition_state_execution_arguments_from_restored,
    owned_composition_state_review_arguments,
    restore_owned_composition_state_authority,
)
from elspeth.web.composer.state import CompositionRestoreError, CompositionState, EdgeSpec, OutputSpec, PipelineMetadata, SourceSpec

_KEYS = ("id", "from_node", "to_node", "edge_type", "label")


def _edge(**overrides: object) -> dict[str, object]:
    return {"id": "e1", "from_node": "source", "to_node": "out", "edge_type": "on_success", "label": None, **overrides}


def _state_payload(**overrides: object) -> dict[str, object]:
    return {
        "version": 1,
        "sources": {},
        "nodes": [],
        "edges": [],
        "outputs": [],
        "metadata": {"name": "History", "description": ""},
        **overrides,
    }


@pytest.mark.parametrize("field", _KEYS)
def test_edge_requires_each_field(field: str) -> None:
    raw = _edge()
    del raw[field]
    with pytest.raises(KeyError) as error:
        EdgeSpec.from_dict(raw)
    assert error.value.args == (field,)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("id", 17, r"edge\.id must be text"),
        ("from_node", False, r"edge\.from_node must be text"),
        ("to_node", None, r"edge\.to_node must be text"),
        ("edge_type", "not-an-edge-kind", r"edge\.edge_type must be a known composer edge kind"),
        ("label", 15, r"edge\.label must be text"),
        ("unknown", 1, r"edge contains undeclared fields"),
    ],
)
def test_edge_refuses_invalid_raw_field(field: str, value: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CompositionState.from_dict(_state_payload(edges=[_edge(**{field: value})]))


def test_edge_accepts_current_record_before_subclass_construction() -> None:
    class DerivedEdge(EdgeSpec):
        pass

    edge = DerivedEdge.from_dict(_edge(label=None))
    assert type(edge) is DerivedEdge
    assert_type(edge.id, str)
    assert edge.id.upper() == "E1"
    assert edge.label is None
    with pytest.raises(ValueError, match="edge must be an object with text keys"):
        DerivedEdge.from_dict([])


def test_authored_edges_replay_writer_bytes_hash_and_recovery_admission() -> None:
    state = CompositionState(
        source=SourceSpec("csv", "out", {}, "discard"),
        nodes=(),
        edges=(EdgeSpec("z", "source", "out", "on_success", None), EdgeSpec("a", "source", "out", "on_success", "display")),
        outputs=(OutputSpec("out", "json", {}, "discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )
    original = state.to_dict()
    ordinary = CompositionState.from_dict(original)
    authority = owned_composition_state_authority(state)
    proposed = restore_owned_composition_state_authority(authority, version=1)
    assert json.dumps(original["edges"], separators=(",", ":")) == (
        '[{"id":"z","from_node":"source","to_node":"out","edge_type":"on_success","label":null},'
        '{"id":"a","from_node":"source","to_node":"out","edge_type":"on_success","label":"display"}]'
    )
    for restored in (ordinary, proposed):
        assert json.dumps(restored.to_dict(), separators=(",", ":")) == json.dumps(original, separators=(",", ":"))
        assert composition_content_hash(restored) == composition_content_hash(state)
        assert qualify_editable_checkpoint(restored).eligible


def test_admitted_edges_keep_order_in_each_authority_projection() -> None:
    original = [_edge(id="first", label=""), _edge(id="second", label=None)]
    state = CompositionState.from_dict(_state_payload(edges=original))
    authority = owned_composition_state_authority(state)
    restored = restore_owned_composition_state_authority(authority, version=1)
    for edges in (
        restored.to_dict()["edges"],
        owned_composition_state_execution_arguments_from_restored(restored)["edges"],
        owned_composition_state_review_arguments(authority)["edges"],
    ):
        assert json.dumps(edges, separators=(",", ":")) == json.dumps(original, separators=(",", ":"))


@pytest.mark.parametrize("first_missing", ["id", "label"])
def test_owned_authority_wraps_first_missing_required_edge_key(first_missing: str) -> None:
    authority = owned_composition_state_authority(CompositionState.from_dict(_state_payload()))
    edge = _edge()
    del edge[first_missing]
    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as failure:
        restore_owned_composition_state_authority({**authority, "edges": [edge]}, version=1)
    assert type(failure.value.__cause__) is CompositionRestoreError
    assert type(failure.value.__cause__.__cause__) is KeyError
    assert failure.value.__cause__.__cause__.args == (first_missing,)
