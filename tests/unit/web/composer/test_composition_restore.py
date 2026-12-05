"""Strict root of the current persisted composition format."""

from __future__ import annotations

from typing import Any, assert_type

import pytest

from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec


def _authored(version: Any = 1) -> CompositionState:
    return CompositionState(
        source=SourceSpec(plugin="csv", on_success="rows", options={}, on_validation_failure="discard"),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=version,
    )


@pytest.mark.parametrize("version", [True, False, 1.5, "1", 0, -1])
def test_composition_version_is_a_positive_exact_integer_on_construction_and_restore(version: object) -> None:
    raw = {**_authored().to_dict(), "version": version}
    with pytest.raises(ValueError, match=r"version must be a positive exact integer"):
        _authored(version)
    with pytest.raises(ValueError, match=r"version must be a positive exact integer"):
        CompositionState.from_dict(raw)


@pytest.mark.parametrize("field", ["version", "metadata", "sources", "nodes", "edges", "outputs"])
def test_all_current_root_sections_are_required(field: str) -> None:
    raw: dict[str, object] = {**_authored().to_dict()}
    del raw[field]
    with pytest.raises(KeyError, match=field):
        CompositionState.from_dict(raw)


@pytest.mark.parametrize("field", ["nodes", "edges", "outputs"])
@pytest.mark.parametrize("bad", [None, {}, ()])
def test_root_graph_collections_must_be_plain_json_arrays(field: str, bad: object) -> None:
    with pytest.raises(ValueError, match=rf"composition\.{field} must be an array"):
        CompositionState.from_dict({**_authored().to_dict(), field: bad})


def test_only_plural_source_keys_are_current_persisted_shape() -> None:
    authored = _authored()
    payload = authored.to_dict()
    assert list(authored.sources) == ["source"]
    assert "source" not in payload
    assert CompositionState.from_dict(payload) == authored
    assert CompositionState.from_dict({**payload, "sources": {}}).sources == {}
    raw = {**payload, "source": payload["sources"]["source"]}
    with pytest.raises(ValueError, match="composition contains undeclared fields"):
        CompositionState.from_dict(raw)
    del raw["sources"]
    with pytest.raises(ValueError, match="composition contains undeclared fields"):
        CompositionState.from_dict(raw)


@pytest.mark.parametrize("sources", [None, {42: {}}])
def test_persisted_source_collection_is_a_text_keyed_object(sources: object) -> None:
    with pytest.raises(ValueError, match=r"composition\.sources must be an object with text keys"):
        CompositionState.from_dict({**_authored().to_dict(), "sources": sources})


def test_authored_source_map_cannot_put_a_non_text_key_in_owned_state() -> None:
    sources: Any = {42: next(iter(_authored().sources.values()))}
    with pytest.raises(ValueError, match=r"composition\.sources must be an object with text keys"):
        CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1, sources=sources)


def test_canonical_root_retains_hash_with_key_reordering_and_authored_copy() -> None:
    authored = _authored(2)
    payload = authored.to_dict()
    restored = CompositionState.from_dict(dict(reversed(list(payload.items()))))
    assert_type(payload["version"], int)
    assert_type(next(iter(payload["sources"])), str)
    assert restored == authored
    assert composition_content_hash(restored) == composition_content_hash(authored)
    assert restored.with_metadata({"name": "Renamed"}).version == 3
