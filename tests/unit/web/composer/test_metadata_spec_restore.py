"""Composer metadata admission at direct, aggregate, and writer boundaries."""

from __future__ import annotations

from typing import Any, assert_type

import pytest

from elspeth.web.composer.state import CompositionState, PipelineMetadata


def _current() -> CompositionState:
    return CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(name="   Example   "), version=1)


@pytest.mark.parametrize("name", [17, None, False, ["not a string"]])
def test_each_metadata_restore_rejects_a_non_text_name(name: object) -> None:
    raw = {"name": name, "description": ""}
    with pytest.raises(ValueError, match=r"metadata\.name must be text"):
        PipelineMetadata.from_dict(raw)
    with pytest.raises(ValueError, match=r"metadata\.name must be text"):
        CompositionState.from_dict({**_current().to_dict(), "metadata": raw})


def test_metadata_restore_rejects_bad_description_and_unknown_fields() -> None:
    with pytest.raises(ValueError, match=r"metadata\.description must be text"):
        PipelineMetadata.from_dict({"name": "Example", "description": None})
    with pytest.raises(ValueError, match=r"metadata contains undeclared fields"):
        CompositionState.from_dict({**_current().to_dict(), "metadata": {"name": "Example", "description": "", "extra": 17}})


def test_owned_and_restored_composition_refuse_null_metadata_description() -> None:
    null_description: Any = None
    with pytest.raises(ValueError, match=r"metadata\.description must be text"):
        PipelineMetadata(name="Example", description=null_description)
    with pytest.raises(ValueError, match=r"metadata\.description must be text"):
        CompositionState.from_dict({**_current().to_dict(), "metadata": {"name": "Example", "description": null_description}})


def test_authored_and_restored_metadata_remain_nominal_and_keep_exact_text() -> None:
    class DerivedMetadata(PipelineMetadata):
        pass

    state = _current()
    authored = state.to_dict()
    restored = CompositionState.from_dict(authored)
    assert type(DerivedMetadata.from_dict(authored["metadata"])) is DerivedMetadata
    assert_type(restored.metadata.name, str)
    assert_type(authored["metadata"]["name"], str)
    assert restored.metadata.name.upper() == "   EXAMPLE   "
    assert restored.to_dict() == authored


@pytest.mark.parametrize("field", ["name", "description"])
def test_metadata_patch_cannot_construct_non_text_fields(field: str) -> None:
    supplied: dict[str, Any] = {"name": "Authored", "description": "", field: 17}
    with pytest.raises(ValueError, match=rf"metadata\.{field} must be text"):
        _current().with_metadata(supplied)
