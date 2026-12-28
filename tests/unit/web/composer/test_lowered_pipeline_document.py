"""The runtime pipeline document is a closed contract between the Composer and the engine.

The Composer writes it (``yaml_generator``); the engine's settings classes read
it (``core/config.py``). The records are compared with those classes directly by
field name and by whether a field is required, so neither side can gain, lose or
rename a field alone. Field types are not compared: where the lowering writes
less or more than the engine takes, the engine's own check of the entry decides.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Any, TypeAliasType, TypedDict, get_args, get_origin, get_type_hints, is_typeddict

import pytest
import yaml
from pydantic import BaseModel, JsonValue

from elspeth.contracts.composer_state import CompositionJsonObject
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.core.config import ElspethSettings
from elspeth.web.composer.state import (
    COMPOSER_NODE_TYPES,
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.yaml_generator import (
    LoweredPipelineDocument,
    generate_pipeline_dict,
    generate_public_yaml,
    generate_yaml,
)

_SECTIONS = tuple(get_type_hints(LoweredPipelineDocument))

# Settings fields that no record names, because the Composer has no way to write them.
_ENGINE_ONLY_FIELDS = {"coalesce": {"quorum_count", "select_branch", "union_collision_policy"}}


def _entry_type(section_type: Any) -> Any:
    """The entry of ``dict[str, Entry]`` or ``list[Entry]``."""
    assert get_origin(section_type) in (dict, list), section_type
    return get_args(section_type)[-1]


def _record(section: str) -> type:
    record = _entry_type(get_type_hints(LoweredPipelineDocument)[section])
    assert is_typeddict(record), f"{section}: entries are {record}, not a closed record"
    return record


def _settings(section: str) -> type[BaseModel]:
    settings = _entry_type(ElspethSettings.model_fields[section].annotation)
    assert issubclass(settings, BaseModel)
    return settings


def _open_parts(annotation: Any) -> list[Any]:
    """Every ``Any``, ``object`` or container without a content type inside ``annotation``.

    Aliases and nested records are entered. ``JsonValue`` is a closed value type and is not.
    """
    if annotation in (Any, object):
        return [annotation]
    if annotation is JsonValue:
        return []
    if isinstance(annotation, TypeAliasType):
        return _open_parts(annotation.__value__)
    if is_typeddict(annotation):
        return [part for hint in get_type_hints(annotation).values() for part in _open_parts(hint)]
    arguments = get_args(annotation)
    container = get_origin(annotation) or annotation
    if not arguments and isinstance(container, type) and issubclass(container, Collection) and container not in (str, bytes):
        return [annotation]
    return [part for argument in arguments for part in _open_parts(argument)]


def _node(node_id: str, node_type: Any, **fields: Any) -> NodeSpec:
    values: dict[str, Any] = {
        "plugin": None,
        "input": f"{node_id}_in",
        "on_success": None,
        "on_error": None,
        "options": {},
        "condition": None,
        "routes": None,
        "fork_to": None,
        "branches": None,
        "policy": None,
        "merge": None,
    }
    return NodeSpec(id=node_id, node_type=node_type, **(values | fields))


def _largest_state() -> CompositionState:
    """Every node kind, with every field that the lowering of its kind can write."""
    return CompositionState(
        source=None,
        sources={
            "orders": SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"path": "/data/orders.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
        },
        nodes=(
            _node("inbound", "queue", input="inbound", options={"description": "orders wait here"}),
            _node(
                "clean",
                "transform",
                plugin="passthrough",
                on_success="cleaned",
                on_error="discard",
                options={"limits": [1, 2.5, None, True], "schema": {"mode": "observed"}},
            ),
            _node(
                "split",
                "gate",
                on_error="discard",
                condition="row['amount'] > 10",
                routes={"true": "fork", "false": "discard"},
                fork_to=("left", "right"),
            ),
            _node(
                "ordered",
                "row_union",
                on_success="united",
                branches={"left": "left_done", "right": "right_done"},
                timeout_seconds=3.5,
            ),
            _node(
                "batch",
                "aggregation",
                plugin="batch_stats",
                on_success="counted",
                on_error="discard",
                options={"value_field": "amount"},
                trigger={"count": 10},
                output_mode="transform",
                expected_output_count=1,
            ),
            _node(
                "joined",
                "coalesce",
                on_success="done",
                branches=("left_done", "right_done"),
                policy="require_all",
                merge="nested",
                timeout_seconds=4,
            ),
            _node(
                "gathered",
                "collector",
                plugin="batch_stats",
                on_success="done",
                options={"value_field": "amount"},
                scope_name="lines",
                scope_opener="clean",
                scope_policy="best_effort",
            ),
        ),
        edges=(),
        outputs=(OutputSpec(name="done", plugin="json", options={"path": "/data/done.json"}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


_RUNTIME_YAML = """\
sources:
  orders:
    plugin: csv
    on_success: rows
    options:
      path: /data/orders.csv
      schema:
        mode: observed
      on_validation_failure: discard
queues:
  inbound:
    description: orders wait here
transforms:
- name: clean
  plugin: passthrough
  input: clean_in
  on_success: cleaned
  on_error: discard
  options:
    limits:
    - 1
    - 2.5
    - null
    - true
    schema:
      mode: observed
gates:
- name: split
  input: split_in
  condition: row['amount'] > 10
  routes:
    'true': fork
    'false': discard
  on_error: discard
  fork_to:
  - left
  - right
row_unions:
- name: ordered
  branches:
    left: left_done
    right: right_done
  on_success: united
  timeout_seconds: 3.5
aggregations:
- name: batch
  plugin: batch_stats
  input: batch_in
  on_success: counted
  on_error: discard
  trigger:
    count: 10
  output_mode: transform
  expected_output_count: 1
  options:
    value_field: amount
coalesce:
- name: joined
  branches:
  - left_done
  - right_done
  policy: require_all
  merge: nested
  on_success: done
  timeout_seconds: 4
collectors:
- name: gathered
  plugin: batch_stats
  input: gathered_in
  on_success: done
  options:
    value_field: amount
scopes:
- name: lines
  opener: clean
  closer: gathered
  policy: best_effort
sinks:
  done:
    plugin: json
    on_write_failure: discard
    options:
      path: /data/done.json
"""

# The public export leaves out the two local paths and is otherwise the same text.
_PUBLIC_YAML = _RUNTIME_YAML.replace("      path: /data/orders.csv\n", "").replace("    options:\n      path: /data/done.json\n", "")


type _LooseAlias = dict[str, Any]
type _AliasOfAlias = _LooseAlias | None


class _RecordWithLooseField(TypedDict):
    options: _LooseAlias


@pytest.mark.parametrize(
    "annotation",
    [Any, dict, list, Mapping, dict[str, Any], Mapping[str, object], list[dict], _LooseAlias, _AliasOfAlias, _RecordWithLooseField],
    ids=str,
)
def test_an_open_annotation_is_found_under_every_spelling(annotation: Any) -> None:
    assert _open_parts(annotation) != []


@pytest.mark.parametrize("annotation", [str, int | None, list[str] | dict[str, str], JsonValue, CompositionJsonObject], ids=str)
def test_a_closed_annotation_has_no_open_part(annotation: Any) -> None:
    assert _open_parts(annotation) == []


@pytest.mark.parametrize("section", _SECTIONS)
def test_every_section_entry_is_a_closed_record(section: str) -> None:
    record = _record(section)
    open_fields = {name: hint for name, hint in get_type_hints(record).items() if _open_parts(hint)}
    assert open_fields == {}


@pytest.mark.parametrize("section", _SECTIONS)
def test_record_fields_match_the_engine_settings(section: str) -> None:
    required, optional = resolve_payload_schema_key_sets(_record(section))
    fields = _settings(section).model_fields
    engine_only = _ENGINE_ONLY_FIELDS[section] if section in _ENGINE_ONLY_FIELDS else set()
    assert fields.keys() - (required | optional) == engine_only
    assert required | optional <= fields.keys()
    assert {name for name, field in fields.items() if field.is_required()} <= required


def test_largest_state_writes_every_field_and_the_engine_admits_every_entry() -> None:
    state = _largest_state()
    assert {node.node_type for node in state.nodes} == COMPOSER_NODE_TYPES
    document = generate_pipeline_dict(state)
    assert tuple(document) == _SECTIONS

    for section, entries in document.items():
        assert isinstance(entries, (dict, list))
        written = list(entries.values()) if isinstance(entries, dict) else entries
        required, optional = resolve_payload_schema_key_sets(_record(section))
        assert [set(entry) for entry in written] == [set(required | optional)], section
        for entry in written:
            _settings(section).model_validate(entry)


def test_unfinished_entries_write_only_the_required_fields() -> None:
    state = CompositionState(
        source=None,
        sources={},
        nodes=(
            _node("inbound", "queue", input="inbound"),
            _node("clean", "transform", on_error="discard"),
            _node("split", "gate", condition="True", routes={"true": "a", "false": "b"}, on_error="discard"),
            _node("ordered", "row_union", branches={"left": "a", "right": "b"}),
            _node("batch", "aggregation", on_error="discard"),
            _node("joined", "coalesce", branches=("a", "b")),
            _node(
                "gathered",
                "collector",
                plugin="batch_stats",
                on_success="done",
                scope_name="lines",
                scope_opener="clean",
                scope_policy="require_all",
            ),
        ),
        edges=(),
        outputs=(OutputSpec(name="done", plugin="json", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )
    document = generate_pipeline_dict(state)
    assert set(document) == set(_SECTIONS) - {"sources"}
    for section, entries in document.items():
        assert isinstance(entries, (dict, list))
        written = list(entries.values()) if isinstance(entries, dict) else entries
        required, _ = resolve_payload_schema_key_sets(_record(section))
        assert [set(entry) for entry in written] == [set(required)], section


def test_document_text_is_exact() -> None:
    """The run, the export and its content address all rest on these bytes, key order included."""
    state = _largest_state()
    assert generate_yaml(state) == _RUNTIME_YAML
    assert generate_public_yaml(state) == _PUBLIC_YAML
    assert list(yaml.safe_load(_RUNTIME_YAML)) == list(_SECTIONS)


def test_an_empty_fork_list_is_written_for_the_engine_to_refuse() -> None:
    gate = _node("split", "gate", condition="True", routes={"true": "a", "false": "b"}, on_error="discard", fork_to=())
    state = replace(_largest_state(), nodes=(gate,))
    assert generate_pipeline_dict(state)["gates"][0]["fork_to"] == []


def test_web_only_option_keys_stay_out_of_every_node_and_sink_entry() -> None:
    options = {"value_field": "amount", "blob_ref": "b1"}
    nodes = (
        _node("ask", "transform", plugin="llm", on_error="discard", options={"profile": "fast", "approved_prompt_artifact_hash": "a" * 64}),
        _node("clean", "transform", plugin="passthrough", on_error="discard", options=options),
        _node("batch", "aggregation", plugin="batch_stats", on_error="discard", options=options),
        _node(
            "gathered",
            "collector",
            plugin="batch_stats",
            on_success="done",
            options=options,
            scope_name="lines",
            scope_opener="clean",
            scope_policy="require_all",
        ),
    )
    outputs = (OutputSpec(name="done", plugin="json", options=options, on_write_failure="discard"),)
    document = generate_pipeline_dict(replace(_largest_state(), nodes=nodes, outputs=outputs))
    kept = {"value_field": "amount"}
    assert [entry["options"] for entry in document["transforms"]] == [{"profile": "fast"}, kept]
    assert document["aggregations"][0]["options"] == kept
    assert document["collectors"][0]["options"] == kept
    assert document["sinks"]["done"]["options"] == kept
