"""The persisted output shape is admitted before building a sink spec."""

from __future__ import annotations

import json
from typing import assert_type

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.pipeline_proposal import (
    composition_content_hash,
    owned_composition_state_authority,
    owned_composition_state_execution_arguments,
    owned_composition_state_execution_arguments_from_restored,
    owned_composition_state_review_arguments,
    restore_owned_composition_state_authority,
)
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec


def _output(**overrides: object) -> dict[str, object]:
    return {"name": "out", "plugin": "json", "options": {}, "on_write_failure": "discard", **overrides}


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


@pytest.mark.parametrize("field", ["name", "plugin", "options", "on_write_failure"])
def test_output_requires_each_written_field(field: str) -> None:
    raw = _output()
    del raw[field]
    with pytest.raises(KeyError) as error:
        OutputSpec.from_dict(raw)
    assert error.value.args == (field,)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("name", 17, r"output\.name must be text"),
        ("plugin", False, r"output\.plugin must be text"),
        ("options", None, r"output\.options must be an object"),
        ("on_write_failure", True, r"output\.on_write_failure must be text"),
        ("description", 17, r"output\.description must be text"),
        ("description", None, r"output\.description must be omitted"),
        ("unknown", 1, r"output contains undeclared fields"),
    ],
)
def test_output_refuses_invalid_stored_field(field: str, value: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CompositionState.from_dict(_state_payload(outputs=[_output(**{field: value})]))


def test_current_output_constructs_the_subclass_and_preserves_open_options() -> None:
    class DerivedOutput(OutputSpec):
        pass

    output = DerivedOutput.from_dict(_output(options={"arbitrary_plugin_key": {"values": [1, 1.0, False]}}))
    assert type(output) is DerivedOutput
    assert_type(output.name, str)
    assert output.name.upper() == "OUT"
    assert output.options["arbitrary_plugin_key"]["values"] == (1, 1.0, False)
    assert type(output.options["arbitrary_plugin_key"]["values"][1]) is float
    assert output.description is None


def test_authored_outputs_replay_writer_bytes_and_hash() -> None:
    state = CompositionState(
        source=SourceSpec("csv", "main", {}, "discard"),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec("main", "json", {"nested": {"items": [1, 2]}}, "fallback", "Write rows"),
            OutputSpec("fallback", "json", {}, "discard"),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )
    original = state.to_dict()
    expected = (
        '[{"name":"main","plugin":"json","options":{"nested":{"items":[1,2]}},"on_write_failure":"fallback","description":"Write rows"},'
        '{"name":"fallback","plugin":"json","options":{},"on_write_failure":"discard"}]'
    )
    assert json.dumps(original["outputs"], separators=(",", ":")) == expected
    ordinary = CompositionState.from_dict(original)
    proposal = restore_owned_composition_state_authority(owned_composition_state_authority(state), version=1)
    for restored in (ordinary, proposal):
        assert json.dumps(restored.to_dict(), separators=(",", ":")) == json.dumps(original, separators=(",", ":"))
        assert composition_content_hash(restored) == composition_content_hash(state)


def test_current_output_routes_and_sink_rename_round_trip_without_graph_admission() -> None:
    routes = [_output(on_write_failure=route) for route in ("", "   ", " missing-destination ", "discard")]
    state = CompositionState.from_dict(_state_payload(outputs=routes))
    authority = owned_composition_state_authority(state)
    restored = restore_owned_composition_state_authority(authority, version=1)
    assert restored.to_dict()["outputs"] == routes
    expected = [
        {"sink_name": entry["name"], **{key: value for key, value in entry.items() if key != "name"}}
        for entry in restored.to_dict()["outputs"]
    ]
    for projected in (
        owned_composition_state_execution_arguments_from_restored(restored),
        owned_composition_state_execution_arguments(authority, version=1),
        owned_composition_state_review_arguments(authority),
    ):
        assert json.dumps(projected["outputs"], separators=(",", ":")) == json.dumps(expected, separators=(",", ":"))


@pytest.mark.parametrize("bad_outputs", [None, [None]])
def test_owned_authority_checks_output_containers_before_reading_fields(bad_outputs: object) -> None:
    authority = owned_composition_state_authority(CompositionState.from_dict(_state_payload()))
    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority sections are malformed$"):
        restore_owned_composition_state_authority({**authority, "outputs": bad_outputs}, version=1)
