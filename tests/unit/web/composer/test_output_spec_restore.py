"""Preserve historical OutputSpec reads separately from authored admission."""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.pipeline_proposal import (
    composition_content_hash,
    owned_composition_state_authority,
    owned_composition_state_execution_arguments,
    owned_composition_state_execution_arguments_from_restored,
    owned_composition_state_review_arguments,
    restore_owned_composition_state_authority,
)
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec

_REQUIRED = ("name", "plugin", "options", "on_write_failure")
_DESCRIPTION_CHECK = "contains:description"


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


class _ReadFailure(Exception):
    pass


class _DuckOutput:
    """Intentionally has neither Mapping methods nor a key iterator."""

    def __init__(self, values: dict[str, object], *, contains_description: bool | _ReadFailure) -> None:
        self.values = values
        self.contains_description = contains_description
        self.reads: list[str] = []

    def __getitem__(self, key: str) -> object:
        self.reads.append(key)
        value = self.values[key]
        if isinstance(value, _ReadFailure):
            raise value
        return value

    def __contains__(self, key: str) -> bool:
        self.reads.append(f"contains:{key}")
        assert key == "description"
        if isinstance(self.contains_description, _ReadFailure):
            raise self.contains_description
        return self.contains_description


@pytest.mark.parametrize("contains_description", [False, True])
def test_duck_output_preserves_reads_dynamic_constructor_and_options_freeze(contains_description: bool) -> None:
    opaque_name, opaque_route, opaque_description = object(), object(), object()
    items = [1]
    options = {"nested": {"items": items}}
    values = _output(name=opaque_name, plugin=False, options=options, on_write_failure=opaque_route, description=opaque_description)
    raw: Any = _DuckOutput(values, contains_description=contains_description)
    expected_description = opaque_description if contains_description else None
    calls: list[dict[str, object]] = []

    class ObservedOutput(OutputSpec):
        def __init__(self, **fields: Any) -> None:
            assert raw.reads == [*_REQUIRED, _DESCRIPTION_CHECK] + (["description"] if contains_description else [])
            calls.append(fields)
            super().__init__(**fields)

    restored = ObservedOutput.from_dict(raw)
    assert type(restored) is ObservedOutput
    assert len(calls) == 1
    assert tuple(calls[0]) == (*_REQUIRED, "description")
    assert all(calls[0][key] is values[key] for key in _REQUIRED)
    assert calls[0]["description"] is expected_description
    assert restored.name is opaque_name
    assert restored.plugin is False
    assert restored.on_write_failure is opaque_route
    assert restored.description is expected_description
    items.append(2)
    assert type(restored.options) is MappingProxyType
    assert type(restored.options["nested"]) is MappingProxyType
    assert restored.options["nested"]["items"] == (1,)


@pytest.mark.parametrize("first_missing", _REQUIRED)
def test_output_required_lookup_wins_over_later_inputs(first_missing: str) -> None:
    before = _REQUIRED.index(first_missing)
    raw: Any = _DuckOutput(dict.fromkeys(_REQUIRED[:before]), contains_description=_ReadFailure("membership reached"))
    with pytest.raises(KeyError) as missing:
        OutputSpec.from_dict(raw)
    assert missing.value.args == (first_missing,)
    assert raw.reads == list(_REQUIRED[: before + 1])


@pytest.mark.parametrize("failure_phase", ["membership", "subscription", "freeze"])
def test_description_access_precedes_options_freeze(failure_phase: str) -> None:
    sentinel = _ReadFailure(failure_phase)

    class UnfreezableOptions(dict[str, object]):
        def items(self):
            if failure_phase == "freeze":
                raise sentinel
            pytest.fail("options must not be frozen before description is extracted")

    raw: Any = _DuckOutput(
        _output(options=UnfreezableOptions(), description=sentinel if failure_phase == "subscription" else None),
        contains_description=sentinel if failure_phase == "membership" else True,
    )
    with pytest.raises(_ReadFailure) as failure:
        OutputSpec.from_dict(raw)
    assert failure.value is sentinel
    assert raw.reads == [*_REQUIRED, _DESCRIPTION_CHECK] + ([] if failure_phase == "membership" else ["description"])


def test_ordinary_output_section_and_first_entry_errors() -> None:
    omitted = _state_payload()
    del omitted["outputs"]
    with pytest.raises(KeyError) as missing:
        CompositionState.from_dict(omitted)
    assert missing.value.args == ("outputs",)
    with pytest.raises(TypeError, match=r"^'NoneType' object is not iterable$"):
        CompositionState.from_dict(_state_payload(outputs=None))
    with pytest.raises(TypeError, match=r"^'NoneType' object is not subscriptable$"):
        CompositionState.from_dict(_state_payload(outputs=(None,)))

    next_entry = _DuckOutput({}, contains_description=False)
    with pytest.raises(KeyError) as absent_route:
        CompositionState.from_dict(_state_payload(outputs=(dict.fromkeys(_REQUIRED[:-1]), next_entry), metadata=None))
    assert absent_route.value.args == ("on_write_failure",)
    assert next_entry.reads == []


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


def test_historical_output_leaves_and_renamed_sink_round_trip_without_admission() -> None:
    unchecked = _output(name=19, plugin=False, options=21, on_write_failure=22, description=23)
    all_null = dict.fromkeys(_REQUIRED)
    routes = [_output(on_write_failure=route) for route in ("", "   ", " missing-destination ", "discard")]
    state = CompositionState.from_dict(
        _state_payload(outputs=({**unchecked, "undeclared": 24}, {**all_null, "description": None}, *routes))
    )
    assert state.to_dict()["outputs"] == [unchecked, all_null, *routes]
    authority = owned_composition_state_authority(state)
    restored = restore_owned_composition_state_authority(authority, version=1)
    assert restored.to_dict()["outputs"] == [unchecked, all_null, *routes]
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
    assert qualify_editable_checkpoint(restored).reason_codes == ("checkpoint_spec_malformed",)


@pytest.mark.parametrize("bad_outputs", [None, [None]])
def test_owned_authority_checks_output_containers_before_reading_fields(bad_outputs: object) -> None:
    authority = owned_composition_state_authority(CompositionState.from_dict(_state_payload()))
    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority sections are malformed$"):
        restore_owned_composition_state_authority({**authority, "outputs": bad_outputs}, version=1)
