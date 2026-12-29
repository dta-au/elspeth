"""A YAML import keeps some values as the user wrote them, also when they do not fit.

The draft is stored and marked invalid so that the user can repair it. Every
reader of the draft must therefore show such a value instead of failing on it.
An aggregation's trigger can be invalid. A gate must name its error route at import.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, get_args
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.config import TriggerConfig
from elspeth.web.composer import yaml_generator, yaml_importer
from elspeth.web.composer.advisor_context import summarize_pipeline_for_advisor
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import redact_source_storage_path, redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, NodeSpec, NodeType
from elspeth.web.composer.tools._common import (
    _serialize_full_pipeline_state,
    _serialize_node,
    _serialize_output,
    _serialize_set_pipeline_arguments,
)
from elspeth.web.composer.tools.state_responses import (
    PIPELINE_STATE_RESPONSE_CONTRACT,
    NodeStateResponse,
    parse_pipeline_state_response,
)
from elspeth.web.composer.yaml_importer import RuntimeYamlImportError, composition_state_from_runtime_yaml
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material_in_state
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from tests.fixtures.credential_samples import SYNTHETIC_OPENAI_KEY
from tests.unit.web.composer.test_compose_loop_context_budget import _passing_preflight, _RecordingProvider
from tests.unit.web.composer.test_compose_loop_llm_audit import _make_llm_response
from tests.unit.web.composer.test_tools import _empty_state, execute_tool
from tests.unit.web.composer.test_valid_message_always_goes import _discovery_turn, _web_policy_service
from tests.unit.web.execution.test_validation import _make_settings

_DRAFT = """
sources:
  source:
    plugin: csv
    on_success: rows
    options: {path: input.csv, schema: {mode: flexible, fields: ['amount: int']}, on_validation_failure: discard}
aggregations:
  - name: stats
    plugin: batch_stats
    input: rows
    on_success: totals
    on_error: discard
    options: {value_field: amount, schema: {mode: observed}}
    trigger: TRIGGER
sinks:
  totals:
    plugin: json
    on_write_failure: discard
    options: {path: out.jsonl, schema: {mode: observed}, format: jsonl}
"""

_GATE = """
sources:
  source:
    plugin: csv
    on_success: rows
    options: {path: input.csv, schema: {mode: flexible, fields: ['amount: int']}, on_validation_failure: discard}
gates:
  - {name: split, input: rows, condition: "row['amount'] > 5", routes: {'true': totals, 'false': discard}, on_error: ON_ERROR}
sinks:
  totals:
    plugin: json
    on_write_failure: discard
    options: {path: out.jsonl, schema: {mode: observed}, format: jsonl}
"""

_FITS = pytest.param({"count": 5}, id="control-fits")
_DOES_NOT_FIT = [
    pytest.param({"batch_size": 5}, id="unknown-key"),
    pytest.param({"count": "five"}, id="text-as-count"),
    pytest.param({"timeout_seconds": "60"}, id="number-as-text"),
    pytest.param({"batch": {"size": [5, None]}}, id="nested"),
    pytest.param({"batch_size": 4_111_111_111_111_111}, id="long-number"),
]
_VIEWS = [
    pytest.param({}, id="summary"),
    pytest.param({"component": "stats"}, id="node"),
    pytest.param({"component": "full"}, id="full"),
    pytest.param({"component": "set_pipeline_arguments"}, id="set-pipeline-arguments"),
]


def _imported(trigger: dict[str, Any]) -> CompositionState:
    return composition_state_from_runtime_yaml(_DRAFT.replace("TRIGGER", json.dumps(trigger)))


def _view(state: CompositionState, arguments: dict[str, Any]) -> dict[str, Any]:
    """The response as the model gets it, with the check that a compose turn makes."""
    result = execute_tool("get_pipeline_state", dict(arguments), state, create_catalog_service())
    payload: dict[str, Any] = json.loads(json.dumps(admit_discovery_result("get_pipeline_state", result).to_dict()))
    return payload


def _node(data: dict[str, Any]) -> dict[str, Any]:
    if "node" in data:
        node: dict[str, Any] = data["node"]
        return node
    (node,) = data["nodes"]
    return node


async def _turn(state: CompositionState, component: str) -> tuple[dict[str, Any], str]:
    """One turn that reads the draft: what the model saw, and the reply."""
    service, session_id = _web_policy_service(every_plugin=True, max_prompt_tokens=900_000)
    provider = _RecordingProvider(
        _discovery_turn(("call-read", "get_pipeline_state", {"component": component})),
        *[_make_llm_response(content="The trigger needs a repair.") for _ in range(6)],
    )
    with (
        patch("litellm.acompletion", new_callable=AsyncMock, side_effect=provider.complete),
        patch.object(service._preflight, "cached_runtime_preflight", new_callable=AsyncMock, return_value=_passing_preflight()),
    ):
        result = await service.compose("Repair the trigger.", [], state, session_id=session_id, user_id="test-user")

    (seen,) = [json.loads(message["content"]) for message in provider.requests[1]["messages"] if message["role"] == "tool"]
    assert seen["success"] is True
    return seen["data"], result.message


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", [_FITS, *_DOES_NOT_FIT])
async def test_a_turn_that_reads_an_imported_draft_shows_its_trigger_and_ends(trigger: dict[str, Any]) -> None:
    data, reply = await _turn(_imported(trigger), "stats")

    assert data["node"]["trigger"] == trigger
    assert reply


@pytest.mark.asyncio
@pytest.mark.parametrize("on_error", ["discard", "totals", ""])
async def test_a_turn_that_reads_a_gate_shows_its_stored_on_error_and_ends(on_error: str) -> None:
    if on_error:
        state = composition_state_from_runtime_yaml(_GATE.replace("ON_ERROR", json.dumps(on_error)))
    else:
        state = composition_state_from_runtime_yaml(_GATE.replace("ON_ERROR", "discard"))
        state = replace(state, nodes=(replace(state.nodes[0], on_error=""),))
    data, reply = await _turn(state, "set_pipeline_arguments")

    assert _node(data)["on_error"] == on_error
    assert reply


def test_import_refuses_an_empty_gate_error_route() -> None:
    with pytest.raises(RuntimeYamlImportError, match="on_error") as caught:
        composition_state_from_runtime_yaml(_GATE.replace("ON_ERROR", "''"))
    assert "sink name" in str(caught.value) and "'discard'" in str(caught.value)


@pytest.mark.parametrize("arguments", _VIEWS)
@pytest.mark.parametrize("trigger", [_FITS, *_DOES_NOT_FIT])
def test_every_view_shows_the_trigger_as_it_is_stored(trigger: dict[str, Any], arguments: dict[str, Any]) -> None:
    state = _imported(trigger)

    assert deep_thaw(state.nodes[0].trigger) == trigger
    assert _node(_view(state, arguments)["data"])["trigger"] == trigger


@pytest.mark.parametrize("component", ["stats", "full"])
@pytest.mark.parametrize(
    "trigger",
    [pytest.param({"count": True}, id="true-as-count"), pytest.param({"count": 5, "extra": "bad"}, id="extra-key")],
)
def test_a_trigger_that_an_earlier_rule_called_corrupt_is_shown_unchanged(trigger: dict[str, Any], component: str) -> None:
    """Such a trigger is what the user wrote. Compared as JSON text, because true equals 1 in Python."""
    shown = _node(_view(_imported(trigger), {"component": component})["data"])["trigger"]
    assert json.dumps(shown) == json.dumps(trigger)


@pytest.mark.parametrize("trigger", [_FITS, *_DOES_NOT_FIT])
def test_control_the_view_of_the_source_does_not_depend_on_the_trigger(trigger: dict[str, Any]) -> None:
    assert _view(_imported(trigger), {"component": "source"})["data"] == _view(_imported({"count": 5}), {"component": "source"})["data"]


@pytest.mark.parametrize("trigger", _DOES_NOT_FIT)
def test_a_draft_that_was_stored_before_is_shown_too(trigger: dict[str, Any]) -> None:
    stored = CompositionState.from_dict(json.loads(json.dumps(_imported(trigger).to_dict())))

    assert _node(_view(stored, {"component": "stats"})["data"])["trigger"] == trigger


@pytest.mark.parametrize("trigger", _DOES_NOT_FIT)
def test_set_pipeline_does_not_take_the_shown_trigger_back(trigger: dict[str, Any]) -> None:
    state = _imported(trigger)
    arguments = _view(state, {"component": "set_pipeline_arguments"})["data"]

    with pytest.raises(ToolArgumentError):
        execute_tool("set_pipeline", arguments, state, create_catalog_service())

    _node(arguments)["trigger"] = {"count": 5}
    repaired = execute_tool("set_pipeline", arguments, state, create_catalog_service())
    assert repaired.success is True
    assert repaired.updated_state.nodes[0].trigger is not None
    assert repaired.updated_state.nodes[0].trigger["count"] == 5


def test_a_field_other_than_the_trigger_must_still_fit_set_pipeline() -> None:
    data = _view(_imported({"batch_size": 5}), {"component": "set_pipeline_arguments"})["data"]
    parse_pipeline_state_response(data)

    _node(data)["description"] = 5
    with pytest.raises(FrameworkBugError):
        parse_pipeline_state_response(data)


def test_a_trigger_that_is_not_stored_json_is_still_refused() -> None:
    node = _imported({"batch_size": 5}).nodes[0]
    parse_pipeline_state_response(NodeStateResponse(node))

    for broken in ({"batch_size": 5}, MappingProxyType({"batch_size": [5]}), MappingProxyType({"batch_size": float("nan")})):
        changed = replace(node)
        object.__setattr__(changed, "trigger", broken)
        with pytest.raises(FrameworkBugError):
            parse_pipeline_state_response(NodeStateResponse(changed))


def _as_node_type(node_type: str) -> tuple[NodeSpec, dict[str, Any]]:
    """A stored node of this type, and the set_pipeline arguments that show it. Only what the reader checks matters here."""
    state = _imported({"count": 5})
    stored = replace(state.nodes[0], node_type=node_type)
    arguments = _view(state, {"component": "set_pipeline_arguments"})["data"]
    _node(arguments).update({"node_type": node_type, "policy": stored.policy, "merge": stored.merge})
    return stored, arguments


@pytest.mark.parametrize("node_type", sorted(set(get_args(NodeType)) - {"aggregation"}))
def test_only_an_aggregation_may_hold_a_trigger_that_does_not_fit(node_type: str) -> None:
    """The import keeps an unfit trigger on an aggregation only. The tools store a trigger on other nodes too, always one that fits."""
    stored, arguments = _as_node_type(node_type)
    parse_pipeline_state_response(NodeStateResponse(stored))
    parse_pipeline_state_response(arguments)

    for unfit in ({"batch_size": 5}, {"count": True}, {"timeout_seconds": "60"}, {"condition": 5}):
        with pytest.raises(FrameworkBugError):
            parse_pipeline_state_response(NodeStateResponse(replace(stored, trigger=unfit)))
        _node(arguments)["trigger"] = unfit
        with pytest.raises(FrameworkBugError):
            parse_pipeline_state_response(arguments)


@pytest.mark.parametrize("node_type", sorted(set(get_args(NodeType)) - {"gate"}))
def test_only_a_gate_may_hold_an_empty_on_error(node_type: str) -> None:
    _, arguments = _as_node_type(node_type)
    parse_pipeline_state_response(arguments)

    _node(arguments)["on_error"] = ""
    with pytest.raises(FrameworkBugError):
        parse_pipeline_state_response(arguments)


@pytest.mark.parametrize("node_type", ["transform", "gate", "coalesce"])
def test_control_a_trigger_that_a_tool_stored_on_another_node_is_shown(node_type: str) -> None:
    """upsert_node takes a trigger that fits on these nodes. The draft must stay readable."""
    plugin: dict[str, Any] = {
        "plugin": "passthrough",
        "options": {"schema": {"mode": "observed"}},
        "on_success": "out",
        "on_error": "discard",
    }
    fields = {
        "transform": plugin,
        "gate": {"condition": "row['amount'] > 1", "routes": {"true": "out", "false": "out"}, "on_error": "discard"},
        "coalesce": {"branches": ["rows", "more"], "policy": "require_all", "merge": "union", "on_success": "out"},
    }[node_type]
    arguments = {"id": "stats", "node_type": node_type, "input": "rows", "trigger": {"count": 5}, **fields}
    stored = execute_tool("upsert_node", arguments, _empty_state(), create_catalog_service())
    assert stored.success, stored.validation.errors
    for view in ({"component": "stats"}, {"component": "full"}, {"component": "set_pipeline_arguments"}):
        assert _node(_view(stored.updated_state, view)["data"])["trigger"] == {"count": 5}


@pytest.mark.parametrize("trigger", [_FITS, *_DOES_NOT_FIT])
def test_the_advisor_summary_shows_the_trigger(trigger: dict[str, Any]) -> None:
    assert f"trigger={json.dumps(trigger, separators=(',', ':'))}" in summarize_pipeline_for_advisor(_imported(trigger))


@pytest.mark.parametrize(
    ("trigger", "shown"),
    [
        ({"note": "ask " + SYNTHETIC_OPENAI_KEY, "count": 5}, {"note": "ask <redacted-sensitive:api_key>", "count": 5}),
        ({SYNTHETIC_OPENAI_KEY: 5}, {"<redacted-sensitive:api_key>": 5}),
        ({"any": [SYNTHETIC_OPENAI_KEY, 12_345_678_901]}, {"any": ["<redacted-sensitive:api_key>", 12_345_678_901]}),
    ],
    ids=["value", "key", "list-beside-a-number"],
)
def test_the_advisor_summary_replaces_a_known_key_in_the_trigger(trigger: dict[str, Any], shown: dict[str, Any]) -> None:
    summary = summarize_pipeline_for_advisor(_imported(trigger))

    assert f"trigger={json.dumps(shown, separators=(',', ':'))}" in summary
    assert SYNTHETIC_OPENAI_KEY not in summary


def test_the_kept_record_of_the_response_holds_neither_options_nor_trigger() -> None:
    response = _view(_imported({"batch_size": 987_654}), {"component": "stats"})
    assert "987654" in json.dumps(response)
    assert "value_field" in json.dumps(response)

    kept = json.dumps(redact_tool_call_response("get_pipeline_state", response, telemetry=NoopRedactionTelemetry()))

    assert "987654" not in kept
    assert "value_field" not in kept


@pytest.mark.parametrize("place", ["trigger", "options"])
def test_the_import_checks_the_trigger_for_credentials_like_the_options(place: str) -> None:
    value = "sk-" + "A1b2C3d4E5f6G7h8" * 3
    text = _DRAFT.replace("TRIGGER", json.dumps({"batch_size": value}) if place == "trigger" else '{"count": 5}')
    if place == "options":
        text = text.replace("value_field: amount", f"value_field: amount, extra: {value}")

    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_in_state(composition_state_from_runtime_yaml(text), surface="composer_yaml_import")
    require_no_credential_material_in_state(_imported({"batch_size": 5}), surface="composer_yaml_import")


@pytest.mark.parametrize(
    ("trigger", "detail"),
    [
        ({"batch_size": 5}, "unknown trigger key 'batch_size'; allowed keys: count, timeout_seconds, condition"),
        ({"a": 1, "b": 2, "c": 3, "d": 4}, "unknown trigger key 'a', 'b', 'c' and 1 more; allowed keys: count, timeout_seconds, condition"),
        ({"k" * 500: 1}, f"unknown trigger key '{'k' * 40}...'; allowed keys: count, timeout_seconds, condition"),
        ({"count": "five"}, "count: Input should be a valid integer, unable to parse string as an integer"),
        (
            {"count": 0, "size": 1},
            "count: Input should be greater than 0; unknown trigger key 'size'; allowed keys: count, timeout_seconds, condition",
        ),
    ],
    ids=["one", "four", "long", "wrong-type", "both"],
)
def test_the_message_names_the_key(trigger: dict[str, Any], detail: str) -> None:
    (error,) = [entry for entry in _imported(trigger).validate().errors if entry.error_code == "aggregation_trigger_invalid"]

    assert error.message == f"Aggregation 'stats' trigger is invalid: {detail}"


def test_the_message_lists_the_keys_that_the_trigger_has() -> None:
    assert tuple(TriggerConfig.model_fields) == ("count", "timeout_seconds", "condition")


def test_a_number_as_text_is_shown_and_not_reported() -> None:
    """The runtime reads "60" as 60, so the draft is valid. It is shown as text all the same."""
    state = _imported({"timeout_seconds": "60"})

    assert state.validate().is_valid
    assert TriggerConfig.model_validate(deep_thaw(state.nodes[0].trigger)).timeout_seconds == 60
    assert _node(_view(state, {"component": "stats"})["data"])["trigger"] == {"timeout_seconds": "60"}


def _nested(depth: int) -> Any:
    value: Any = 5
    for _ in range(depth):
        value = {"a": value}
    return value


_OBSERVED = {"mode": "observed"}
_ENTRIES: dict[str, dict[str, Any]] = {
    "sources": {
        "plugin": "csv",
        "on_success": "rows",
        "on_validation_failure": "discard",
        "options": {"path": "a.csv", "schema": _OBSERVED},
    },
    "transforms": {
        "name": "t",
        "plugin": "passthrough",
        "input": "rows",
        "on_success": "a",
        "on_error": "discard",
        "options": {"schema": _OBSERVED},
    },
    "gates": {
        "name": "g",
        "input": "a",
        "condition": "True",
        "routes": {"true": "fork", "false": "totals"},
        "fork_to": ["b", "c"],
        "on_error": "discard",
    },
    "row_unions": {"name": "u", "branches": {"p": "d", "q": "e"}, "input": "d", "on_success": "f", "timeout_seconds": 5},
    "aggregations": {
        "name": "s",
        "plugin": "batch_stats",
        "input": "f",
        "on_success": "totals",
        "on_error": "discard",
        "options": {"value_field": "amount", "schema": _OBSERVED},
        "trigger": {"count": 5},
        "output_mode": "transform",
        "expected_output_count": 1,
    },
    "coalesce": {
        "name": "j",
        "branches": {"b": "b", "c": "c"},
        "input": "b",
        "on_success": "totals",
        "policy": "best_effort",
        "merge": "union",
        "timeout_seconds": 5,
    },
    "collectors": {
        "name": "k",
        "plugin": "batch_stats",
        "input": "h",
        "on_success": "totals",
        "options": {"value_field": "amount", "schema": _OBSERVED},
    },
    "scopes": {"name": "sc", "opener": "t", "closer": "k", "policy": "require_all"},
    "queues": {"description": "waits"},
    "sinks": {"plugin": "json", "on_write_failure": "discard", "options": {"path": "o.jsonl", "schema": _OBSERVED}},
}
_NAMED = {"sources", "queues", "sinks"}
_FORMS: list[Any] = [
    *(None, 5, 2.5, -1, 0, True, "", " ", "x", "5", "nul\x00", "x" * 5000, 2**53 - 1, 1e300, 5e-324, 4_111_111_111_111_111),
    *([], [5], [None], ["x"], ["x", "x"], {}, {"a": 5}, {"a": "x"}, {"": 5}, {"a": {"b": [None]}}, _nested(20), _nested(120)),
]


class _PlainDumper(yaml.SafeDumper):
    """The import refuses aliases, so a value that is used twice is written twice."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _document(block: str, entry: dict[str, Any]) -> str:
    document: dict[str, Any] = {block: {"only": entry} if block in _NAMED else [entry]}
    if block == "scopes":
        document["collectors"] = [_ENTRIES["collectors"]]
    return yaml.dump(document, Dumper=_PlainDumper)


def _entries_with_one_wrong_value(block: str) -> list[tuple[str, dict[str, Any]]]:
    changed: list[tuple[str, dict[str, Any]]] = []
    for field, good in _ENTRIES[block].items():
        for form in _FORMS:
            entry = copy.deepcopy(_ENTRIES[block])
            entry[field] = form
            changed.append((f"{field} = {form!r:.60}", entry))
            if field in {"trigger", "options"}:
                for key in (*good, "other"):
                    entry = copy.deepcopy(_ENTRIES[block])
                    entry[field][key] = form
                    changed.append((f"{field}.{key} = {form!r:.60}", entry))
        entry = copy.deepcopy(_ENTRIES[block])
        del entry[field]
        changed.append((f"{field} absent", entry))
    return changed


def _show_everywhere(state: CompositionState) -> None:
    """The four views and each component, as get_pipeline_state builds them, and the advisor's summary."""
    arguments, unavailable = _serialize_set_pipeline_arguments(state)
    full = _serialize_full_pipeline_state(state, requested_component=None)
    views: list[Any] = [full, *({"node": _serialize_node(node)} for node in state.nodes)]
    views += [{"output": _serialize_output(output)} for output in state.outputs]
    if unavailable is None:
        views.append(arguments)
    for view in views:
        PIPELINE_STATE_RESPONSE_CONTRACT.admit(redact_source_storage_path(view)).to_wire()
    summarize_pipeline_for_advisor(state)


def test_the_entries_hold_every_field_that_the_import_reads() -> None:
    reads = {block: set(fields) for block, fields in yaml_importer._CONSUMED_RUNTIME_FIELDS_BY_SECTION.items()}
    reads["sources"] |= {"on_validation_failure"}
    for block in ("row_unions", "coalesce"):
        reads[block] |= {"input"}
    reads |= {"collectors": set(yaml_importer._COLLECTOR_FIELDS), "scopes": set(yaml_importer._SCOPE_FIELDS), "queues": {"description"}}

    assert {block: set(entry) for block, entry in _ENTRIES.items()} == reads
    assert set(_ENTRIES) == yaml_importer._PIPELINE_SECTION_KEYS


@pytest.mark.parametrize("block", sorted(_ENTRIES))
def test_whatever_the_import_stores_can_be_shown(block: str) -> None:
    _show_everywhere(composition_state_from_runtime_yaml(_document(block, _ENTRIES[block])))
    stored = 0
    refused = 0
    failed: list[str] = []
    for label, entry in _entries_with_one_wrong_value(block):
        try:
            state = composition_state_from_runtime_yaml(_document(block, entry))
        except RuntimeYamlImportError:
            refused += 1
            continue
        stored += 1
        try:
            _show_everywhere(state)
        except Exception as error:
            failed.append(f"{label}: {type(error).__name__}: {error}"[:200])

    assert stored
    assert refused
    assert failed == []


@pytest.mark.parametrize("on_error", ["5", "[discard]", "''"])
def test_control_the_import_refuses_a_wrong_failure_choice_of_an_aggregation(on_error: str) -> None:
    text = _DRAFT.replace("TRIGGER", '{"count": 5}')
    composition_state_from_runtime_yaml(text)

    with pytest.raises(RuntimeYamlImportError, match="on_error"):
        composition_state_from_runtime_yaml(text.replace("    on_error: discard", f"    on_error: {on_error}"))


@pytest.mark.parametrize(
    ("text", "refusal"),
    [
        pytest.param(_DRAFT.replace("TRIGGER", '{"count": 5}'), None, id="control-trigger-fits"),
        pytest.param(_DRAFT.replace("TRIGGER", '{"timeout_seconds": "60"}'), None, id="number-as-text"),
        pytest.param(_DRAFT.replace("TRIGGER", '{"batch_size": 5}'), "aggregations.0.trigger.batch_size", id="unknown-key"),
        pytest.param(_DRAFT.replace("TRIGGER", '{"count": 5, "extra": "bad"}'), "aggregations.0.trigger.extra", id="extra-key"),
        pytest.param(_DRAFT.replace("TRIGGER", '{"count": "five"}'), "aggregations.0.trigger.count", id="text-as-count"),
        pytest.param(_DRAFT.replace("TRIGGER", '{"batch": {"size": 5}}'), "aggregations.0.trigger.batch", id="nested"),
        pytest.param(_GATE.replace("ON_ERROR", "discard"), None, id="control-on-error-fits"),
        pytest.param(_GATE.replace("ON_ERROR", "discard"), "Gate 'split' has no on_error", id="empty-on-error"),
    ],
)
def test_the_run_check_refuses_an_unfit_draft_and_names_the_field(tmp_path: Path, text: str, refusal: str | None) -> None:
    source = tmp_path / "blobs" / "offline-test" / "input.csv"
    source.parent.mkdir(parents=True)
    source.write_text("amount\n5\n")
    sink = tmp_path / "outputs" / "offline-test" / "out.jsonl"
    sink.parent.mkdir(parents=True)
    state = composition_state_from_runtime_yaml(text.replace("input.csv", str(source)).replace("out.jsonl", str(sink)))
    if refusal == "Gate 'split' has no on_error":
        state = replace(state, nodes=(replace(state.nodes[0], on_error=""),))

    result = validate_pipeline_for_trained_operator(state, _make_settings(str(tmp_path)), yaml_generator, session_id="offline-test")

    assert result.is_valid is (refusal is None)
    assert [refusal in error.message for error in result.errors if refusal is not None] == ([] if refusal is None else [True])
