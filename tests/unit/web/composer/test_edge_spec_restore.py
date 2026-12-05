"""Preserve the historical EdgeSpec reader separately from authored admission."""

from __future__ import annotations

import json
from typing import Any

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
from elspeth.web.composer.state import CompositionState, EdgeSpec, OutputSpec, PipelineMetadata, SourceSpec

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


class _LookupFailure(Exception):
    pass


class _DuckEdge:
    """Intentionally not a Mapping or iterable of keys."""

    def __init__(self, values: dict[str, object], *, failure: _LookupFailure | None = None) -> None:
        self.values = values
        self.failure = failure
        self.reads: list[str] = []

    def __getitem__(self, key: str) -> object:
        self.reads.append(key)
        if key == "from_node" and self.failure is not None:
            raise self.failure
        return self.values[key]


def test_bare_edge_duck_preserves_read_order_unchecked_values_and_dynamic_constructor() -> None:
    endpoint = object()
    label: list[object] = [object()]
    values = _edge(id=7, from_node=endpoint, to_node=None, edge_type="legacy", label=label, undeclared=object())
    raw: Any = _DuckEdge(values)
    calls: list[dict[str, object]] = []

    class ObservedEdge(EdgeSpec):
        def __init__(self, **fields: Any) -> None:
            assert raw.reads == list(_KEYS)
            calls.append(fields)
            super().__init__(**fields)

    edge = ObservedEdge.from_dict(raw)
    assert type(edge) is ObservedEdge
    assert len(calls) == 1
    assert list(calls[0]) == list(_KEYS)
    assert all(calls[0][key] is values[key] for key in _KEYS)
    assert edge.from_node is endpoint
    assert edge.label is label


@pytest.mark.parametrize("first_missing", _KEYS)
def test_edge_subscription_stops_at_first_missing_key(first_missing: str) -> None:
    last = _KEYS.index(first_missing)
    raw: Any = _DuckEdge(dict.fromkeys(_KEYS[:last]))
    with pytest.raises(KeyError) as missing:
        EdgeSpec.from_dict(raw)
    assert missing.value.args == (first_missing,)
    assert raw.reads == list(_KEYS[: last + 1])


def test_edge_lookup_exception_wins_over_later_absent_fields_and_constructor() -> None:
    sentinel = _LookupFailure("the from_node getter failed")
    raw: Any = _DuckEdge({"id": None}, failure=sentinel)

    class UnreachedEdge(EdgeSpec):
        def __init__(self, **fields: Any) -> None:
            pytest.fail("construction must wait for all five reads")

    with pytest.raises(_LookupFailure) as failure:
        UnreachedEdge.from_dict(raw)
    assert failure.value is sentinel
    assert raw.reads == ["id", "from_node"]


def test_ordinary_edge_section_requires_an_iterable_and_preserves_first_failure() -> None:
    omitted = _state_payload()
    del omitted["edges"]
    with pytest.raises(KeyError) as missing:
        CompositionState.from_dict(omitted)
    assert missing.value.args == ("edges",)
    with pytest.raises(TypeError, match=r"^'NoneType' object is not iterable$"):
        CompositionState.from_dict(_state_payload(edges=None))
    with pytest.raises(TypeError, match=r"^'NoneType' object is not subscriptable$"):
        CompositionState.from_dict(_state_payload(edges=(None,)))

    later = _DuckEdge({})
    with pytest.raises(KeyError) as absent_label:
        CompositionState.from_dict(_state_payload(edges=(dict.fromkeys(_KEYS[:-1]), later), outputs=None, metadata=None))
    assert absent_label.value.args == ("label",)
    assert later.reads == []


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


def test_historical_edge_leaves_round_trip_without_authored_admission() -> None:
    unchecked = _edge(id=15, from_node=False, to_node=17, edge_type="legacy", label=18)
    all_null = dict.fromkeys(_KEYS)
    state = CompositionState.from_dict(_state_payload(edges=({**unchecked, "undeclared": 19}, all_null)))
    assert state.to_dict()["edges"] == [unchecked, all_null]
    authority = owned_composition_state_authority(state)
    restored = restore_owned_composition_state_authority(authority, version=1)
    for edges in (
        restored.to_dict()["edges"],
        owned_composition_state_execution_arguments_from_restored(restored)["edges"],
        owned_composition_state_review_arguments(authority)["edges"],
    ):
        assert json.dumps(edges, separators=(",", ":")) == json.dumps([unchecked, all_null], separators=(",", ":"))
    assert qualify_editable_checkpoint(restored).reason_codes == ("checkpoint_spec_malformed",)


@pytest.mark.parametrize("first_missing", ["id", "label"])
def test_owned_authority_wraps_first_missing_required_edge_key(first_missing: str) -> None:
    authority = owned_composition_state_authority(CompositionState.from_dict(_state_payload()))
    edge = dict.fromkeys(_KEYS[:-1])
    if first_missing == "id":
        del edge["id"]
    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as failure:
        restore_owned_composition_state_authority({**authority, "edges": [edge]}, version=1)
    assert type(failure.value.__cause__) is KeyError
    assert failure.value.__cause__.args == (first_missing,)
