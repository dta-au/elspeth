from __future__ import annotations

import ast
import copy
import inspect
import json
import random
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Literal, cast

import pytest
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError

import elspeth.web.composer.recorded_call as recorded_call_module
import elspeth.web.composer.tools._dispatch as tool_dispatch
from elspeth.composer_mcp.server import _recorded_mcp_arguments
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.literal_values import literal_values
from elspeth.plugins.infrastructure.hookspecs import hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager
from elspeth.plugins.infrastructure.secret_declarations import SECRET_CONFIG_FIELD_MARKER
from elspeth.plugins.sources.csv_source import CSVSourceConfig
from elspeth.web.composer.advisor_transcript import _redacted_call, _redacted_invocation
from elspeth.web.composer.call_arguments import INVALID_TOOL_ARGUMENTS_REDACTION_STATUS, UNKNOWN_TOOL_REDACTION_STATUS
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence, build_private_tool_evidence
from elspeth.web.composer.intercepted_tools import INTERCEPTED_TOOLS
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.provider_context import capture_provider_context
from elspeth.web.composer.recorded_call import (
    _admits_scalar,
    _alternatives,
    _plugin_schemas,
    _SchemaNode,
    recorded_call,
    recorded_call_text,
)
from elspeth.web.composer.tool_argument_schemas import ToolArgumentSchema
from elspeth.web.composer.tool_offer import TOOL_NOT_OFFERED_CODE
from elspeth.web.composer.tools._registry import _TOOL_DEFS_BY_NAME
from elspeth.web.composer.tools.wire_projection import decode_wire_arguments, encode_semantic_arguments
from elspeth.web.composer.visible_tool_event import _retained_text
from elspeth.web.credential_guard import (
    CredentialMaterialRefused,
    require_no_credential_material_for_tool,
    require_no_credential_material_in_tool_wire,
)
from elspeth.web.secrets.ref_policy import plugin_secret_config_paths
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, execute_tool
from tests.unit.web.composer.test_wire_decode import _PIPELINE, _SEEDS, _full_call
from tests.unit.web.composer.tool_dictionary.blocks import unfold

_VALUE = "one-unique-record-value"
_ROUNDS = 30
type _Kind = Literal["source", "transform", "sink"]


def _put(path: tuple[str, ...], value: JsonValue) -> dict[str, JsonValue]:
    result: JsonValue = value
    for name in reversed(path):
        result = {name: result}
    return cast(dict[str, JsonValue], result)


def _call(kind: str, plugin: str, options: dict[str, JsonValue], variant: int) -> tuple[str, dict[str, JsonValue]]:
    component: dict[str, JsonValue] = {"plugin": plugin, "options": options}
    if kind == "source":
        component |= {"on_success": "rows", "on_validation_failure": "discard"}
        return (
            ("set_source", component),
            ("patch_source_options", {"patch": options}),
            ("set_pipeline", {"sources": {"source": component}}),
        )[variant % 3]
    if kind == "transform":
        component |= {
            "id": "node",
            "node_type": "transform",
            "input": "rows",
            "on_success": "output",
            "on_error": "discard",
        }
        return (
            ("upsert_node", component),
            ("patch_node_options", {"node_id": "node", "patch": options}),
            ("set_pipeline", {"nodes": [component]}),
        )[variant % 3]
    component |= {"sink_name": "output", "on_write_failure": "discard"}
    return (
        ("set_output", component),
        ("patch_output_options", {"sink_name": "output", "patch": options}),
        ("set_pipeline", {"outputs": [component]}),
    )[variant % 3]


def _nodes(value: JsonValue, path: tuple[str | int, ...] = ()) -> Iterator[tuple[str | int, ...]]:
    yield path
    children = value.items() if type(value) is dict else enumerate(value) if type(value) is list else ()
    for name, child in children:
        yield from _nodes(child, (*path, name))


def _at_path(value: JsonValue, path: tuple[str | int, ...]) -> JsonValue:
    for step in path:
        if type(value) is dict:
            if type(step) is not str:
                raise AssertionError("Object schema path step is not text")
            value = value[step]
            continue
        if type(value) is list:
            if type(step) is not int:
                raise AssertionError("Array schema path step is not an integer")
            value = value[step]
            continue
        raise AssertionError("Registry schema path does not address JSON")
    return value


def _mutate(value: dict[str, JsonValue], rng: random.Random) -> dict[str, JsonValue]:
    changed = copy.deepcopy(value)
    path = rng.choice(tuple(_nodes(changed)))
    holder: JsonValue = changed
    for name in path[:-1]:
        if type(holder) is dict:
            if type(name) is not str:
                return {"unexpected": changed}
            holder = holder[name]
        elif type(holder) is list:
            if type(name) is not int:
                return {"unexpected": changed}
            holder = holder[name]
        else:
            return {"unexpected": changed}
    if not path or type(holder) is not dict or type(path[-1]) is not str:
        return {"unexpected": changed}
    name = path[-1]
    child = holder.pop(name)
    holder[rng.choice(("unexpected", "alternate", "payload"))] = [child] if rng.randrange(2) else {"nested": child}
    return changed


def _without_plugin(value: JsonValue) -> JsonValue:
    if type(value) is dict:
        return {name: _without_plugin(child) for name, child in value.items() if name != "plugin"}
    return [_without_plugin(child) for child in value] if type(value) is list else value


def _writer_texts(
    tool: str,
    arguments: dict[str, JsonValue],
    received: dict[str, JsonValue] | None = None,
) -> tuple[str, ...]:
    wire = arguments if received is None else received
    raw = json.dumps(wire)
    evidence = build_private_tool_evidence(
        session_id="session",
        operation_id="operation",
        operation_epoch=1,
        tool_call_id="call",
        tool_name=tool,
        status="success",
        arguments_canonical=canonical_json(arguments),
        result_canonical=None,
        raw_arguments=raw,
    )
    gaps: list[str] = []
    visible = _retained_text(tool, "received_arguments", raw, gaps)
    context = capture_provider_context(
        messages=[
            {"role": "assistant", "tool_calls": [{"id": "call", "type": "function", "function": {"name": tool, "arguments": raw}}]},
            {"role": "tool", "tool_call_id": "call", "content": "{}"},
        ],
        tools=None,
    )
    visible_call = _redacted_call(
        {
            "tool_call_id": "call",
            "tool_name": tool,
            "received_arguments": raw,
            "argument_provenance": "provider_received",
        }
    )
    stored_arguments, _reasons = recorded_call(tool, arguments)
    invocation = _redacted_invocation(
        {
            "tool_call_id": "call",
            "tool_name": tool,
            "arguments_canonical": json.dumps(stored_arguments),
            "result_canonical": None,
            "error_message": None,
        }
    )
    return (
        json.dumps(evidence.to_envelope()),
        visible or json.dumps(gaps),
        context.canonical or json.dumps(context.reasons),
        _recorded_mcp_arguments(tool, wire).arguments_canonical,
        json.dumps(visible_call),
        json.dumps(invocation),
    )


def _secret_cases() -> list[tuple[str, str, tuple[str, ...]]]:
    return [
        (kind, plugin, path)
        for kind in ("source", "transform", "sink")
        for plugin in _plugin_schemas(cast(_Kind, kind))
        for path in plugin_secret_config_paths(kind, plugin)
        if path
    ]


def _assert_absent_cross_writer_and_dispatcher(tool: str, call: dict[str, JsonValue]) -> None:
    received = cast(dict[str, JsonValue], encode_semantic_arguments(tool, ToolContractDialect.NONE, call))
    assert all(_VALUE not in text for text in _writer_texts(tool, call, received))
    try:
        result = execute_tool(tool, call, _empty_state(), _mock_catalog())
    except (CredentialMaterialRefused, ToolArgumentError):
        return
    assert _VALUE not in json.dumps(deep_thaw(result.to_dict()), default=str)
    assert _VALUE not in json.dumps(deep_thaw(result.updated_state.to_dict()), default=str)


def _assert_cross_writer_exact(
    tool: str,
    call: dict[str, JsonValue],
    received: dict[str, JsonValue] | None = None,
    *,
    private_wire_mismatch: bool = False,
) -> None:
    wire = cast(dict[str, JsonValue], encode_semantic_arguments(tool, ToolContractDialect.NONE, call)) if received is None else received
    raw = json.dumps(wire)
    evidence_text, visible, context_text, mcp, advisor_call, advisor_invocation = _writer_texts(tool, call, wire)
    evidence = json.loads(evidence_text)["evidence"]
    assert evidence["arguments"]["content"] == canonical_json(call)
    if evidence["wire_arguments"]["disposition"] == "retained":
        assert not private_wire_mismatch
        assert evidence["wire_arguments"]["content"] == raw
    else:
        assert private_wire_mismatch
        assert evidence["wire_arguments"]["reasons"] == ["semantic_mismatch"]
    assert visible == raw
    assert json.loads(context_text)["messages"][0]["tool_calls"][0]["function"]["arguments"] == raw
    assert mcp == canonical_json(wire)
    assert json.loads(advisor_call)["received_arguments"] == raw
    assert json.loads(advisor_invocation)["arguments_canonical"] == json.dumps(call)


def _contract_steps(tool: str) -> list[dict[str, object]]:
    document = json.loads((Path(__file__).with_name("tool_contracts") / f"{tool}.json").read_text())
    return [
        step
        for surface in document.values()
        if type(surface) is dict and "blocks" in surface
        for variant in unfold(surface)
        for step in variant["steps"]
    ]


def _accepted_declared_samples() -> dict[str, dict[str, JsonValue]]:
    samples = {name: cast(dict[str, JsonValue], _full_call(name)) for name in _TOOL_DEFS_BY_NAME.keys() & _SEEDS.keys()}
    for name in _TOOL_DEFS_BY_NAME.keys() - samples.keys():
        steps = _contract_steps(name)
        if name == "set_pipeline":
            samples[name] = cast(dict[str, JsonValue], copy.deepcopy(_PIPELINE))
            continue
        accepted = [
            step
            for step in steps
            if type(step.get("receipt")) is dict
            and cast(dict[str, object], step["receipt"]).get("status") == "success"
            and cast(dict[str, object], step["receipt"]).get("conform") is True
        ]
        assert accepted, f"{name} has no accepted recorded sample"
        samples[name] = cast(dict[str, JsonValue], accepted[0]["arguments"])
    return samples


def _has_null(value: JsonValue) -> bool:
    if type(value) is dict:
        return any(_has_null(child) for child in value.values())
    if type(value) is list:
        return any(_has_null(child) for child in value)
    return value is None


def test_every_declared_tools_accepted_sample_is_exact_in_every_wire_dialect_and_record() -> None:
    samples = _accepted_declared_samples()
    assert samples.keys() == _TOOL_DEFS_BY_NAME.keys()
    for name, semantic in samples.items():
        for dialect in ToolContractDialect:
            wire = cast(dict[str, JsonValue], encode_semantic_arguments(name, dialect, semantic))
            decoded = decode_wire_arguments(name, dialect, wire)
            assert deep_thaw(decoded.semantic) == semantic
            mismatch = dialect is ToolContractDialect.OPENAI_STRICT and (
                wire == {"_elspeth_no_arguments": True} or (_has_null(wire) and wire != semantic)
            )
            _assert_cross_writer_exact(name, semantic, wire, private_wire_mismatch=mismatch)


def test_unknown_set_pipeline_envelope_is_not_kept_as_an_accepted_call() -> None:
    text = json.dumps({"unknown": {"nodes": [], "foreign": "ordinary"}})
    recorded = recorded_call_text("set_pipeline", text)
    assert recorded.text != text


@pytest.mark.parametrize(
    "arguments",
    [
        {"anything": UNKNOWN_TOOL_REDACTION_STATUS},
        {"anything": TOOL_NOT_OFFERED_CODE},
        {"anything": INVALID_TOOL_ARGUMENTS_REDACTION_STATUS, "another": "ValueError", "count": 2},
        {"anything": True},
        {"anything": True, "count": 2},
    ],
)
def test_owned_replacement_forms_are_recognized_only_by_their_closed_values(arguments: dict[str, JsonValue]) -> None:
    assert recorded_call("set_metadata", arguments) == (arguments, frozenset())
    changed = dict(arguments)
    changed[next(iter(changed))] = "foreign"
    for foreign in (changed, {**arguments, "extra": "foreign"}, {**arguments, "extra": {"nested": "foreign"}}):
        kept, reasons = recorded_call("set_metadata", foreign)
        assert reasons == frozenset({"unsupported"})
        assert "foreign" not in json.dumps(kept)


def test_every_intercepted_tools_accepted_recording_is_exact_at_its_record_boundary() -> None:
    samples: dict[str, dict[str, JsonValue]] = {
        name: cast(dict[str, JsonValue], _full_call(name)) for name in INTERCEPTED_TOOLS.keys() & _SEEDS.keys()
    }
    for name in INTERCEPTED_TOOLS.keys() - samples.keys():
        steps = _contract_steps(name)
        selectors = {
            "emit_pipeline_proposal": "whole",
            "handoff_to_user": None,
            "restore_parked_graph": "restore",
        }
        if name in selectors:
            samples[name] = next(cast(dict[str, JsonValue], step["arguments"]) for step in steps if step.get("case") == selectors[name])
            continue
        accepted = [
            step
            for step in steps
            if type(step.get("receipt")) is dict and cast(dict[str, object], step["receipt"]).get("variant") == "completed"
        ]
        assert accepted, f"{name} has no accepted recorded sample"
        samples[name] = cast(dict[str, JsonValue], accepted[0]["arguments"])
    assert samples.keys() == INTERCEPTED_TOOLS.keys()
    for name, arguments in samples.items():
        raw = json.dumps(arguments)
        assert recorded_call_text(name, raw) == (raw, None)
        if INTERCEPTED_TOOLS[name].custody == "local_record":
            assert _recorded_mcp_arguments(name, arguments).arguments_canonical == canonical_json(arguments)


@pytest.mark.parametrize(
    ("raw", "marker"),
    [
        ('{"patch":{"description":"made-up"', "malformed_json"),
        ('{"patch":{"description":' + "[" * 70 + '"made-up"' + "]" * 70 + "}}", "bounds"),
        ('{"patch":{"description":"made-up","description":"other"}}', "duplicate_keys"),
        ('{"patch":{"description":NaN}}', "malformed_json"),
        (json.dumps({"patch": {"description": "\ud800made-up"}}), "malformed_json"),
        ('{"patch":{"description":' + "9" * 5_000 + "}}", "malformed_json"),
    ],
    ids=("broken", "deep", "repeated", "nan", "lone-surrogate", "long-number"),
)
def test_unrecordable_received_text_is_a_value_free_gap_in_every_text_record(raw: str, marker: str) -> None:
    require_no_credential_material_in_tool_wire("set_metadata", raw, surface="composer_provider_response")
    evidence = build_private_tool_evidence(
        session_id="session",
        operation_id="operation",
        operation_epoch=1,
        tool_call_id="call",
        tool_name="set_metadata",
        status="success",
        arguments_canonical=canonical_json({"patch": {}}),
        result_canonical=None,
        raw_arguments=raw,
    )
    gaps: list[str] = []
    visible = _retained_text("set_metadata", "received_arguments", raw, gaps)
    context = capture_provider_context(
        messages=[
            {
                "role": "assistant",
                "tool_calls": [{"id": "call", "type": "function", "function": {"name": "set_metadata", "arguments": raw}}],
            },
            {"role": "tool", "tool_call_id": "call", "content": "{}"},
        ],
        tools=None,
    )
    advisor = _redacted_call(
        {"tool_call_id": "call", "tool_name": "set_metadata", "received_arguments": raw, "argument_provenance": "provider_received"}
    )
    records = json.dumps([evidence.to_envelope(), visible, gaps, context.canonical, context.reasons, advisor])
    assert "made-up" not in records and "\\ud800" not in records
    assert marker in records or (marker == "bounds" and "malformed_json" in records)


def test_fixed_seed_declared_places_and_mutations_cross_every_writer_and_the_dispatcher() -> None:
    rng = random.Random(19)
    cases = _secret_cases()
    assert cases
    tools: set[str] = set()
    for turn in range(_ROUNDS):
        for index, (kind, plugin, path) in enumerate(cases):
            if turn < 3:
                control_tool, control = _call(kind, plugin, _put(path, {"secret_ref": "NAME"}), index + turn)
                _assert_cross_writer_exact(control_tool, control)
            tool, call = _call(kind, plugin, _put(path, _VALUE), index + turn)
            tools.add(tool)
            for _step in range(rng.randrange(5)):
                call = _mutate(call, rng)
            if rng.randrange(8) == 0:
                call = cast(dict[str, JsonValue], _without_plugin(call))
            if rng.randrange(8) == 0:
                assert all(_VALUE not in text for text in _writer_texts(f"{tool}s", call))
            _assert_absent_cross_writer_and_dispatcher(tool, call)
    assert tools == {
        "patch_node_options",
        "patch_output_options",
        "patch_source_options",
        "set_output",
        "set_pipeline",
        "set_source",
        "upsert_node",
    }
    _assert_absent_cross_writer_and_dispatcher(
        "set_source",
        {"plugin": "csv", "options": {"path": "input.csv", "skip_rows": _VALUE}, "on_success": "rows"},
    )


def _whole_pipeline(kind: str, component: dict[str, JsonValue]) -> dict[str, JsonValue]:
    source: JsonValue = {"plugin": "csv", "options": {"path": "in.csv"}, "on_success": "rows", "on_validation_failure": "discard"}
    output: JsonValue = {"sink_name": "output", "plugin": "csv", "options": {"path": "out.csv"}, "on_write_failure": "discard"}
    return {
        "sources": {"source": component if kind == "source" else source},
        "nodes": [component] if kind == "transform" else [],
        "edges": [],
        "outputs": [component if kind == "sink" else output],
    }


@pytest.mark.parametrize("guard", [True, False], ids=["with the guard", "the tools alone"])
def test_no_real_result_and_no_state_ever_holds_a_literal_from_a_secret_option(guard: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Records filter a tool's result by format only, because no result can hold such a literal: this test carries that sentence."""
    if not guard:
        monkeypatch.setattr(tool_dispatch, "require_no_credential_material_for_tool", lambda *_args, **_kwargs: None)
    refused: Counter[str] = Counter()
    precise: set[str] = set()
    for kind, plugin, path in _secret_cases():
        tool, component = _call(kind, plugin, _put(path, _VALUE), 0)
        for name, arguments in ((tool, component), ("set_pipeline", _whole_pipeline(kind, component))):
            state = _empty_state()
            try:
                result = execute_tool(name, arguments, state, _mock_catalog())
            except CredentialMaterialRefused as refusal:
                assert guard
                assert _VALUE not in repr((refusal, refusal.args, refusal.to_payload()))
            else:
                assert not result.success
                assert _VALUE not in json.dumps(deep_thaw(result.to_dict()), default=str)
                state = result.updated_state
                precise |= {name for error in result.validation.errors if error.error_code == "credential_literal_forbidden"}
            refused[name] += 1
            shown = execute_tool("get_pipeline_state", {}, state, _mock_catalog())
            assert shown.success
            assert _VALUE not in json.dumps([deep_thaw(shown.to_dict()), deep_thaw(state.to_dict())], default=str)
    assert refused.keys() == {"set_source", "upsert_node", "set_output", "set_pipeline"}
    assert precise == (set() if guard else refused.keys())


@pytest.mark.parametrize("name", ["secret_key", "connection_string"])
@pytest.mark.parametrize("variant", range(3))
def test_a_secret_inside_the_free_tracing_mapping_is_in_no_record(name: str, variant: int) -> None:
    tool, call = _call("transform", "llm", {"tracing": {name: _VALUE}}, variant)
    _assert_absent_cross_writer_and_dispatcher(tool, call)


def test_a_recognized_format_used_as_an_undeclared_object_name_reaches_no_record() -> None:
    candidate = "sk-or-v1-" + "a" * 40
    call: dict[str, JsonValue] = {"patch": {"description": "ordinary"}, "unexpected": {candidate: True}}
    records = _writer_texts("set_metadata", call)
    assert all(candidate not in records[index] for index in (0, 1, 2, 4, 5))
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool("set_metadata", call, surface="composer_mcp_tool_arguments")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("set_source", {"plugin": "csv", "options": {"path": "input.csv", "skip_rows": 5}, "on_success": "rows"}),
        ("patch_node_options", {"node_id": "node", "patch": {"pool_size": 5}}),
        ("set_pipeline", {"nodes": []}),
    ],
)
def test_calls_that_fit_their_schema_are_kept_byte_for_byte(tool: str, arguments: dict[str, JsonValue]) -> None:
    assert recorded_call(tool, arguments) == (arguments, frozenset())


@pytest.mark.parametrize(
    ("tool", "arguments", "path"),
    [
        ("set_source", {"plugin": "csv", "options": {"path": "input.csv", "skip_rows": _VALUE}}, ("options", "skip_rows")),
        ("patch_node_options", {"node_id": "node", "patch": {"pool_size": _VALUE}}, ("patch", "pool_size")),
    ],
)
def test_text_at_a_number_place_is_filtered(tool: str, arguments: dict[str, JsonValue], path: tuple[str, str]) -> None:
    kept, reasons = recorded_call(tool, arguments)
    assert reasons == frozenset({"unsupported"})
    assert type(kept) is dict
    assert "filtered: unsupported" in cast(str, cast(dict[str, JsonValue], kept[path[0]])[path[1]])


def test_an_accepted_numeric_text_is_kept_when_the_effective_plugin_config_normalizes_it() -> None:
    arguments: dict[str, JsonValue] = {
        "plugin": "csv",
        "options": {"path": "input.csv", "schema": {"mode": "observed"}, "skip_rows": "5"},
        "on_success": "rows",
        "on_validation_failure": "discard",
    }
    result = execute_tool("set_source", arguments, _empty_state(), _mock_catalog())
    assert result.success
    source = result.updated_state.sources["source"]
    stored_options = deep_thaw(source.options)
    assert stored_options["skip_rows"] == "5"
    effective_options = {**stored_options, "on_validation_failure": source.on_validation_failure}
    assert CSVSourceConfig.model_validate(effective_options).skip_rows == 5
    assert recorded_call("set_source", arguments) == (arguments, frozenset())


def test_dispatcher_accepted_scalar_conversions_are_kept_exactly() -> None:
    source_arguments: dict[str, JsonValue] = {
        "plugin": "csv",
        "options": {"path": "input.csv", "schema": {"mode": "observed"}, "skip_rows": "5"},
        "on_success": "rows",
        "on_validation_failure": "discard",
    }
    source = execute_tool("set_source", source_arguments, _empty_state(), _mock_catalog())
    assert source.success
    _assert_cross_writer_exact("set_source", source_arguments)
    cases: tuple[dict[str, JsonValue], ...] = (
        {
            "id": "stats-text",
            "node_type": "aggregation",
            "plugin": "batch_stats",
            "input": "rows",
            "on_success": "stats-text",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "value_field": "value", "compute_mean": "true"},
        },
        {
            "id": "stats-number",
            "node_type": "aggregation",
            "plugin": "batch_stats",
            "input": "rows",
            "on_success": "stats-number",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "value_field": "value", "compute_mean": 1},
        },
        {
            "id": "stats-trigger",
            "node_type": "aggregation",
            "plugin": "batch_stats",
            "input": "rows",
            "on_success": "stats-trigger",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "value_field": "value"},
            "trigger": {"count": 5.0},
        },
    )
    assert recorded_call("set_source", source_arguments) == (source_arguments, frozenset())
    for arguments in cases:
        assert execute_tool("upsert_node", arguments, source.updated_state, _mock_catalog()).success
        _assert_cross_writer_exact("upsert_node", arguments)
        assert recorded_call("upsert_node", arguments) == (arguments, frozenset())


@pytest.mark.parametrize("source_name", ("outputs", "nodes", "sources", "options"))
def test_dynamic_source_names_do_not_change_the_declared_component(source_name: str) -> None:
    source: dict[str, JsonValue] = {
        "plugin": "csv",
        "options": {"path": "input.csv", "schema": {"mode": "observed"}, "skip_rows": 1},
        "on_success": "rows",
        "on_validation_failure": "discard",
    }
    arguments: dict[str, JsonValue] = {"sources": {source_name: source}, "nodes": [], "edges": [], "outputs": []}
    assert recorded_call("set_pipeline", arguments) == (arguments, frozenset())


def test_every_registry_scalar_schema_uses_the_models_ordinary_conversion() -> None:
    adapters = {"integer": TypeAdapter(int), "number": TypeAdapter(float), "boolean": TypeAdapter(bool)}
    samples = {"integer": "5", "number": "5", "boolean": "true"}
    checked = 0
    for kind in ("source", "transform", "sink"):
        for schemas in _plugin_schemas(cast(_Kind, kind)).values():
            for schema in schemas:
                for node in (item for item in _nodes(cast(JsonValue, schema)) if item):
                    value = _at_path(cast(JsonValue, schema), node)
                    if type(value) is not dict:
                        continue
                    value_type = value.get("type")
                    if type(value_type) is not str or value_type not in adapters or "enum" in value or "const" in value:
                        continue
                    scalar_kind = cast(Literal["integer", "number", "boolean"], value_type)
                    sample = samples[scalar_kind]
                    adapters[scalar_kind].validate_python(sample)
                    assert _admits_scalar(sample, cast(ToolArgumentSchema, value))
                    with pytest.raises(ValidationError):
                        adapters[scalar_kind].validate_python(_VALUE)
                    assert not _admits_scalar(_VALUE, cast(ToolArgumentSchema, value))
                    checked += 1
    assert checked > 0


@pytest.mark.parametrize(
    ("value", "schema", "admitted"),
    [
        ("text", {"type": "string"}, True),
        ("text", {}, True),
        ("text", {"enum": ["text", "other"]}, True),
        ("text", {"enum": ["other"]}, False),
        ("text", {"const": "text"}, True),
        ("text", {"const": "other"}, False),
        (5, {"type": "number"}, True),
        (5.5, {"type": "number"}, True),
        (5, {"type": "string"}, False),
        ("5", {"type": "integer"}, True),
        ("true", {"type": "boolean"}, True),
        ("1", {"type": "integer", "const": 1}, False),
        (1.0, {"type": "integer", "const": 1}, True),
    ],
)
def test_scalar_text_and_number_admission_uses_the_actual_schema_alternative(
    value: JsonValue, schema: dict[str, JsonValue], admitted: bool
) -> None:
    assert _admits_scalar(value, schema) is admitted


def test_visible_repeated_names_and_other_broken_json_are_distinct_gaps() -> None:
    gaps: list[str] = []
    repeated = _retained_text("upsert_node", "received_arguments", '{"id":"first","id":7}', gaps)
    assert repeated is None
    assert gaps == ["received_arguments_duplicate_keys"]

    gaps = []
    assert _retained_text("upsert_node", "received_arguments", '{"id":', gaps) is None
    assert gaps == ["received_arguments_malformed_json"]


def test_results_use_only_the_format_scan_even_when_a_cell_is_named_options() -> None:
    value = "ordinary result text"
    evidence = build_private_tool_evidence(
        session_id="session",
        operation_id="operation",
        operation_epoch=1,
        tool_call_id="call",
        tool_name="upsert_node",
        status="success",
        arguments_canonical=canonical_json({"id": "node", "plugin": "passthrough", "options": {}}),
        result_canonical=canonical_json({"options": value}),
    )
    assert evidence.result.disposition == "retained"
    assert json.loads(cast(str, evidence.result.content)) == {"options": value}


def test_unsupported_reduction_stays_filtered_through_owned_read_and_api_encoding() -> None:
    arguments: dict[str, JsonValue] = {"patch": {"name": "kept"}, "outside": _VALUE}
    evidence = build_private_tool_evidence(
        session_id="session",
        operation_id="operation",
        operation_epoch=1,
        tool_call_id="call",
        tool_name="set_metadata",
        status="success",
        arguments_canonical=canonical_json(arguments),
        result_canonical=None,
    )
    restored = ComposerDiagnosticEvidence.from_envelope(evidence.to_envelope(), expected_session_id="session")
    encoded = jsonable_encoder(restored)

    assert restored.arguments.disposition == encoded["arguments"]["disposition"] == "filtered"
    assert restored.arguments.reasons == ("unsupported",)
    assert encoded["arguments"]["content"] is not None
    assert "filtered: unsupported" in encoded["arguments"]["content"]


def _schema_paths(nodes: list[_SchemaNode], prefix: tuple[str, ...] = ()) -> tuple[set[tuple[str, ...]], set[tuple[str, ...]]]:
    declared: set[tuple[str, ...]] = set()
    secret: set[tuple[str, ...]] = set()
    for schema, root in _alternatives(nodes):
        marker = schema.get(SECRET_CONFIG_FIELD_MARKER)
        if type(marker) is list:
            secret.update((*prefix, name) for name in marker if type(name) is str)
        properties = schema.get("properties")
        if type(properties) is not dict:
            continue
        for name, child in properties.items():
            if type(child) is not dict:
                continue
            path = (*prefix, name)
            declared.add(path)
            child_declared, child_secret = _schema_paths([_SchemaNode(child, root)], path)
            declared.update(child_declared)
            secret.update(child_secret)
    return declared, secret


def _mixed_names(schemas: Mapping[str, tuple[ToolArgumentSchema, ...]]) -> set[tuple[str, ...]]:
    paths = {name: _schema_paths([_SchemaNode(schema, schema) for schema in alternatives]) for name, alternatives in schemas.items()}
    declared = {name: value[0] for name, value in paths.items()}
    secret = {name: value[1] for name, value in paths.items()}
    all_secret = set().union(*secret.values())
    return {field for field in all_secret if any(field in names and field not in secret[name] for name, names in declared.items())}


@pytest.mark.parametrize("kind", ("source", "transform", "sink"))
def test_one_kinds_plugin_schemas_never_disagree_whether_an_option_is_secret(kind: str) -> None:
    schemas = dict(_plugin_schemas(cast(_Kind, kind)))
    assert _mixed_names(schemas) == set()
    schemas["injected-secret"] = (
        {
            "type": "object",
            "properties": {
                "outer": {
                    "type": "object",
                    "properties": {"injected": {"type": "string"}},
                    SECRET_CONFIG_FIELD_MARKER: ["injected"],
                }
            },
        },
    )
    schemas["injected-ordinary"] = (
        {
            "type": "object",
            "properties": {"outer": {"type": "object", "properties": {"injected": {"type": "string"}}}},
        },
    )
    assert _mixed_names(schemas) == {("outer", "injected")}


def test_a_test_registry_gets_a_fresh_schema_view_after_clearing_the_process_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    class FirstTransform:
        name = "cache_first"

        @classmethod
        def get_config_schema(cls) -> dict[str, JsonValue]:
            return {"type": "object", "properties": {}}

        @classmethod
        def get_config_model(cls) -> None:
            return None

    class SecondTransform:
        name = "cache_second"

        @classmethod
        def get_config_schema(cls) -> dict[str, JsonValue]:
            return {"type": "object", "properties": {}}

        @classmethod
        def get_config_model(cls) -> None:
            return None

    class FirstRegistration:
        @hookimpl
        def elspeth_get_transforms(self) -> list[type[FirstTransform]]:
            return [FirstTransform]

    class SecondRegistration:
        @hookimpl
        def elspeth_get_transforms(self) -> list[type[SecondTransform]]:
            return [SecondTransform]

    manager = PluginManager()
    manager.register(FirstRegistration())
    monkeypatch.setattr(recorded_call_module, "get_shared_plugin_manager", lambda: manager)
    _plugin_schemas.cache_clear()
    try:
        assert set(_plugin_schemas("transform")) == {"cache_first"}
        manager.register(SecondRegistration())
        assert set(_plugin_schemas("transform")) == {"cache_first"}
        _plugin_schemas.cache_clear()
        assert set(_plugin_schemas("transform")) == {"cache_first", "cache_second"}
    finally:
        _plugin_schemas.cache_clear()


def test_plugin_lookup_covers_exactly_the_plugin_kinds() -> None:
    tree = ast.parse(inspect.getsource(_plugin_schemas))
    [lookup] = [node for node in ast.walk(tree) if isinstance(node, ast.Dict) and node.keys]
    kinds = [ast.literal_eval(key) for key in lookup.keys if key is not None]

    assert len(kinds) == len(lookup.keys)
    assert sorted(kinds) == sorted(literal_values(recorded_call_module._PluginComponent))


def test_option_alias_and_field_name_share_the_declared_secret_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    class Options(BaseModel):
        model_config = ConfigDict(populate_by_name=True)

        credential_field: str = Field(alias="credential_alias", json_schema_extra={SECRET_CONFIG_FIELD_MARKER: True})

    class AliasedTransform:
        name = "aliased_secret"

        @classmethod
        def get_config_schema(cls) -> dict[str, JsonValue]:
            return cast(dict[str, JsonValue], Options.model_json_schema())

        @classmethod
        def get_config_model(cls) -> type[Options]:
            return Options

    class Registration:
        @hookimpl
        def elspeth_get_transforms(self) -> list[type[AliasedTransform]]:
            return [AliasedTransform]

    manager = PluginManager()
    manager.register(Registration())
    monkeypatch.setattr(recorded_call_module, "get_shared_plugin_manager", lambda: manager)
    _plugin_schemas.cache_clear()
    try:
        for option_name in ("credential_alias", "credential_field"):
            arguments: dict[str, JsonValue] = {
                "id": "node",
                "node_type": "transform",
                "plugin": "aliased_secret",
                "input": "rows",
                "on_success": "output",
                "on_error": "discard",
                "options": {option_name: _VALUE},
            }
            kept, reasons = recorded_call("upsert_node", arguments)
            assert reasons == frozenset({"credential_field"})
            assert _VALUE not in json.dumps(kept)
    finally:
        _plugin_schemas.cache_clear()
