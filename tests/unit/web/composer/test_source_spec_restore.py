"""Admission of the current source shape before it becomes an owned spec."""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any, assert_type

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.pipeline_proposal import (
    composition_content_hash,
    owned_composition_state_authority,
    restore_owned_composition_state_authority,
)
from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec


def _source_fields() -> dict[str, object]:
    return {"plugin": "csv", "on_success": "rows", "options": {"schema": {"fields": ["amount"]}}, "on_validation_failure": "discard"}


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("plugin", 17, r"source\.plugin must be text"),
        ("on_success", None, r"source\.on_success must be text"),
        ("options", 2, r"source\.options must be an object with text keys"),
        ("options", {17: "not a JSON key"}, r"source\.options must be an object with text keys"),
        ("on_validation_failure", False, r"source\.on_validation_failure must be text"),
        ("description", 4, r"source\.description must be text"),
        ("extra", "do not silently drop", r"source contains undeclared fields"),
    ],
)
def test_source_restore_refuses_malformed_fields_before_constructing(field: str, value: object, message: str) -> None:
    class NeverConstructed(SourceSpec):
        def __post_init__(self) -> None:
            pytest.fail("malformed restore reached the owned constructor")

    with pytest.raises(ValueError, match=message):
        NeverConstructed.from_dict({**_source_fields(), field: value})


def test_source_restore_refuses_non_record_and_missing_required_fields() -> None:
    with pytest.raises(ValueError, match=r"source must be an object with text keys"):
        SourceSpec.from_dict([])
    missing = _source_fields()
    del missing["plugin"]
    with pytest.raises(KeyError, match="plugin"):
        SourceSpec.from_dict(missing)


@pytest.mark.parametrize("description", [None, "Read the quarterly numbers"])
def test_source_restore_preserves_current_bytes_types_and_subclasses(description: str | None) -> None:
    class ObservedSource(SourceSpec):
        pass

    authored = SourceSpec(
        plugin="csv",
        on_success="rows",
        options={"schema": {"fields": ["amount"]}},
        on_validation_failure="discard",
        description=description,
    )
    state = CompositionState(
        sources={"primary": authored}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(name="Current"), version=1
    )
    original = state.to_dict()
    assert_type(original["sources"]["primary"]["plugin"], str)
    assert ("description" in original["sources"]["primary"]) is (description is not None)
    assert type(ObservedSource.from_dict(original["sources"]["primary"])) is ObservedSource

    restored = CompositionState.from_dict(original)
    assert_type(SourceSpec.from_dict(original["sources"]["primary"]).plugin, str)
    assert_type(restored.sources["primary"].plugin, str)
    assert restored.sources["primary"].plugin.upper() == "CSV"
    assert restored.sources["primary"].description == description
    assert type(restored.sources["primary"].options) is MappingProxyType
    assert restored.sources["primary"].options["schema"]["fields"] == ("amount",)
    assert json.dumps(restored.to_dict(), separators=(",", ":")) == json.dumps(original, separators=(",", ":"))
    assert composition_content_hash(restored) == composition_content_hash(state)
    assert owned_composition_state_authority(restored) == owned_composition_state_authority(state)


def test_explicit_null_source_description_is_not_a_stored_optional() -> None:
    empty = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    source = {**_source_fields(), "description": None}
    with pytest.raises(ValueError, match=r"source\.description must be omitted when absent"):
        SourceSpec.from_dict(source)
    with pytest.raises(ValueError, match=r"source\.description must be omitted when absent"):
        CompositionState.from_dict({**empty.to_dict(), "sources": {"primary": source}})

    authority = {**owned_composition_state_authority(empty), "sources": {"primary": source}}
    with pytest.raises(AuditIntegrityError, match="encodes an absent optional field as an explicit null") as null_error:
        restore_owned_composition_state_authority(authority, version=1)
    assert str(null_error.value.__cause__) == "source.description must be omitted when absent"

    bad_plugin_first = {**authority, "sources": {"primary": {**source, "plugin": 17}}}
    with pytest.raises(AuditIntegrityError, match="authority payload is malformed") as malformed:
        restore_owned_composition_state_authority(bad_plugin_first, version=1)
    assert str(malformed.value.__cause__) == "source.plugin must be text"


@pytest.mark.parametrize("field", ["plugin", "on_success", "options", "on_validation_failure", "description"])
def test_source_writer_cannot_emit_a_malformed_owned_source(field: str) -> None:
    # Speed and precision on the proved path do not entitle an unchecked
    # Python caller to persist a value this reader would refuse.
    supplied: dict[str, Any] = {**_source_fields(), field: 17}
    state = CompositionState(
        sources={"primary": SourceSpec(**supplied)}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1
    )
    with pytest.raises(ValueError, match=rf"source\.{field} must be "):
        state.to_dict()
