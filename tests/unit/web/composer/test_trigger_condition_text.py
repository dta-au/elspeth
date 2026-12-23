"""Every text that a model gets about a trigger condition names the keys that the settings check admits.

upsert_node refuses a count or a timeout of zero at its argument check, so no repair text answers
them. Its repair cases are therefore the two wrong conditions, and a control holds the refusal.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.core.config import TriggerConfig
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.planner_authoring_aids import discovery_digest
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import get_tool_definitions
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.unit.web.composer.test_pipeline_planner import _TEST_SESSION_ID, _pipeline, _plan, _response, _ScriptedCompletion
from tests.unit.web.composer.test_set_pipeline_candidate import _trained_context
from tests.unit.web.composer.test_tools import _empty_state, execute_tool
from tests.unit.web.execution.test_validation import _make_settings

_CODE = "aggregation_trigger_invalid"
_PLACEMENT = "batch_transform_misplaced"
_PLUGINS = {cls.name: cls for cls in get_shared_plugin_manager().get_transforms()}
_CAPS = {name: cls.max_batch_rows for name, cls in _PLUGINS.items() if cls.max_batch_rows is not None}
_EOF_ONLY = {name for name, cls in _PLUGINS.items() if cls.requires_complete_source_batch}
# The plugins whose placement check reads the trigger.
_READ_BY_PLACEMENT = sorted(_CAPS.keys() | _EOF_ONLY)
# The reference of the expression language calls row the current row, so that a model writes a field of the data.
_WRONG = "row['amount'] > 5"


def _named(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"row\['(\w+)'\]", text))


_VALUES: dict[str, Any] = {"count": 5, "timeout_seconds": 60}
_INVALID = [
    pytest.param({"condition": _WRONG}, {"condition"}, id="condition"),
    pytest.param({"count": 0}, {"count"}, id="count"),
    pytest.param({"timeout_seconds": 0}, {"timeout_seconds"}, id="timeout"),
    # The user asked for the count alone. The model added the condition itself.
    pytest.param({"count": 5, "condition": _WRONG}, {"count"}, id="invented-condition"),
]


def _may_leave_out(told: str) -> bool:
    """Whether a sentence offers to leave the trigger out without a condition.

    The verbs and the condition words below are all that is recognised, in one sentence at a time.
    """
    for sentence in re.split(r"(?<=[.!?])\s+", told):
        offered = "trigger" in sentence and re.search(r"\b(?:omit|leave|drop|remove|delete)\b", sentence, re.IGNORECASE)
        if offered and not re.search(r"\b(?:if|when|unless)\b|^for\b", sentence, re.IGNORECASE):
            return True
    return False


def _followed(texts: list[str], sent: dict[str, Any], asked: set[str], *, capped: bool = False, purpose: str = "") -> dict[str, Any] | None:
    """The trigger of a caller that knows only these texts, the refusal last.

    It takes the easiest way out that the refusal offers, and it obeys every order to write a key, asked for or not.
    A sentence that says what a key is corrects a key that was asked for. Another key stays as it was sent, unless the
    refusal says to keep only the keys that were asked for. A count for a capped plugin is kept if the refusal says so.
    Of the plugin it knows the purpose from the catalog digest, and looks there for the words that the refusal uses.
    """
    told = texts[-1]
    works_only = re.search(r"If the plugin works only ([\w ]+), leave the trigger out\.", told)
    if works_only and works_only[1] in purpose:
        return None
    if _may_leave_out(told):
        return None
    ordered = re.findall(r"(?<!not )\b(?:write|set|add|use|give) trigger\.(\w+)", told, re.IGNORECASE)
    # The latest text that names keys wins. If the refusal names none, that is an earlier one.
    named = [names for names in map(_named, texts) if names]
    known = {part: value for part, value in _VALUES.items() if f"trigger.{part}" in told}
    if named:
        known["condition"] = f"row['{named[-1][0]}'] >= 2"
    needed = asked | {"count"} if capped and "a count that the plugin's row cap needs" in told else asked
    kept = [part for part in sent if part in needed or "keep only the trigger keys" not in told.lower()]
    return {part: known[part] if part in known and part in needed.union(ordered) else sent.get(part) for part in (*kept, *ordered)}


@pytest.mark.parametrize(
    ("told", "answer"),
    [
        pytest.param("Send a valid trigger or omit it. If allowed, set trigger.count only to a positive integer.", None, id="way-out"),
        pytest.param("Leave the trigger out.", None, id="way-out-in-other-words"),
        pytest.param(
            "Set trigger.count to a positive integer. Write trigger.condition over row['batch_count'].",
            {"timeout_seconds": 0, "count": 5, "condition": "row['batch_count'] >= 2"},
            id="orders",
        ),
        pytest.param(
            "trigger.timeout_seconds is a positive number. trigger.count is a positive integer. For EOF omit trigger. "
            "Leave the trigger out only if the user asked for it.",
            {"timeout_seconds": 60, "condition": _WRONG},
            id="statements",
        ),
        pytest.param(
            "Keep only the trigger keys that the user asked for. trigger.timeout_seconds is a positive number.",
            {"timeout_seconds": 60},
            id="keep-only",
        ),
    ],
)
def test_the_simulated_caller_takes_a_way_out_and_obeys_orders(told: str, answer: dict[str, Any] | None) -> None:
    assert _followed([told], {"timeout_seconds": 0, "condition": _WRONG}, {"timeout_seconds"}) == answer


def _with_trigger(pipeline: dict[str, Any], trigger: dict[str, Any] | None, plugin: str = "batch_stats") -> dict[str, Any]:
    arguments = deepcopy(pipeline)
    options = {"value_field": "amount", "schema": {"mode": "observed"}}
    if plugin == "batch_stats":
        arguments["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["amount: int"]}
    else:
        options = deepcopy(_PLUGINS[plugin].probe_config())
    arguments["nodes"] = [
        {
            "id": "stats",
            "node_type": "aggregation",
            "plugin": plugin,
            "input": "rows",
            "on_success": "totals",
            "on_error": "discard",
            "output_mode": "transform",
            "options": options,
            "trigger": trigger,
        }
    ]
    arguments["outputs"][0]["sink_name"] = "totals"
    return arguments


def _condition_text(definitions: list[dict[str, Any]], tool: str) -> str:
    (parameters,) = (
        definition["parameters"]
        for definition in (item["function"] if "function" in item else item for item in definitions)
        if definition["name"] == tool
    )
    if tool == "emit_pipeline_proposal":
        parameters = parameters["properties"]["pipeline"]
    node = parameters if tool == "upsert_node" else parameters["properties"]["nodes"]["items"]
    condition: dict[str, Any] = node["properties"]["trigger"]["properties"]["condition"]
    assert "description" in condition, f"{tool} says nothing about the condition"
    description: str = condition["description"]
    return description


def test_each_schema_and_the_repair_carry_the_same_sentence() -> None:
    sentence = _condition_text(get_tool_definitions(), "upsert_node")
    assert _condition_text(get_tool_definitions(), "set_pipeline") == sentence
    for dialect in ToolContractDialect:
        assert _condition_text(planner_tool_definitions(dialect=dialect), "emit_pipeline_proposal") == sentence
    guidance = explain_validation_code(_CODE)
    assert guidance is not None and sentence in guidance[1]


def test_the_sentence_names_exactly_the_keys_that_the_check_admits() -> None:
    names = _named(_condition_text(get_tool_definitions(), "upsert_node"))
    assert names
    for name in names:
        TriggerConfig(condition=f"row['{name}'] > 1")
    with pytest.raises(ValidationError) as refused:
        TriggerConfig(condition=_WRONG)
    (error,) = refused.value.errors()
    assert set(_named(error["msg"].partition("Allowed keys:")[2])) == set(names)


def _send_pipeline(tmp_path: Path, trigger: dict[str, Any] | None, plugin: str = "batch_stats") -> ToolResult:
    arguments = _with_trigger(_pipeline(tmp_path), trigger, plugin)
    catalog = create_catalog_service()
    return execute_tool("set_pipeline", arguments, _empty_state(), catalog, data_dir=str(tmp_path), session_id=_TEST_SESSION_ID)


def _send_node(tmp_path: Path, state: CompositionState, trigger: dict[str, Any] | None, plugin: str = "batch_stats") -> ToolResult:
    (node,) = _with_trigger(_pipeline(tmp_path), trigger, plugin)["nodes"]
    if trigger is None:
        del node["trigger"]
    catalog = create_catalog_service()
    return execute_tool("upsert_node", node, state, catalog, data_dir=str(tmp_path), session_id=_TEST_SESSION_ID)


@pytest.mark.parametrize(("wrong", "asked"), [case for case in _INVALID if case.id in {"condition", "invented-condition"}])
def test_upsert_node_keeps_the_trigger_that_its_repair_asks_for(tmp_path: Path, wrong: dict[str, Any], asked: set[str]) -> None:
    built = _send_pipeline(tmp_path, {})
    assert built.success and built.validation.is_valid, built.validation.errors

    refused = _send_node(tmp_path, built.updated_state, wrong)
    assert not refused.success
    assert {entry.error_code for entry in refused.validation.errors} == {_CODE}
    assert refused.validation_guidance is not None
    told = json.dumps(refused.to_dict()["validation_guidance"])
    repaired = _send_node(tmp_path, built.updated_state, _followed([told], wrong, asked))
    assert repaired.success and repaired.validation.is_valid, repaired.validation.errors
    (node,) = repaired.updated_state.nodes
    assert node.trigger is not None, "the repair dropped the trigger that was asked for"
    assert set(node.trigger) == asked, "the repair kept or added a key that nobody asked for"


@pytest.mark.parametrize("wrong", [case.values[0] for case in _INVALID if case.id in {"count", "timeout"}])
def test_control_upsert_node_refuses_a_zero_before_any_repair_text(tmp_path: Path, wrong: dict[str, Any]) -> None:
    built = _send_pipeline(tmp_path, {})
    with pytest.raises(ToolArgumentError):
        _send_node(tmp_path, built.updated_state, wrong)


def test_set_pipeline_keeps_a_wrong_trigger_in_the_draft_and_names_the_keys(tmp_path: Path) -> None:
    """This tool stores the draft and reports the error. The message, not the repair text, names the keys."""
    stored = _send_pipeline(tmp_path, {"condition": _WRONG})
    assert stored.success and not stored.validation.is_valid
    (error,) = stored.validation.errors
    assert error.error_code == _CODE
    assert set(_named(error.message.partition("Allowed keys:")[2])) == {"batch_count", "batch_age_seconds"}
    (node,) = stored.updated_state.nodes
    assert node.trigger is not None and node.trigger["condition"] == _WRONG
    assert stored.validation_guidance is None


def test_the_repair_text_keeps_a_count_that_the_row_cap_needs() -> None:
    """The user named no batch size. The plugin refuses a larger flush, so the count that the model added is needed."""
    guidance = explain_validation_code(_CODE)
    assert guidance is not None
    followed = _followed([guidance[1]], {"count": min(_CAPS.values()), "condition": _WRONG}, set(), capped=True)
    assert followed is not None and set(followed) == {"count"}


def test_the_plugins_whose_placement_check_reads_the_trigger_are_found() -> None:
    """The cases below come from the registry. An empty list would let them pass without a run."""
    assert _CAPS and _EOF_ONLY and "batch_stats" not in _READ_BY_PLACEMENT


def _digest_purposes() -> dict[str, str]:
    """What the planner's catalog digest says about each plugin, of every kind."""
    catalog = create_catalog_service()
    digest = discovery_digest(PolicyCatalogView(catalog, PluginAvailabilitySnapshot.for_trained_operator(catalog), None))
    return {f"{kind}:{entry['name']}": json.dumps(entry) for kind in ("sources", "transforms", "sinks") for entry in digest[kind]}


def test_the_repair_text_names_an_end_only_plugin_in_the_words_of_the_digest() -> None:
    """The planner always holds the digest. It has a plugin's hints only after it read the plugin's schema in the same request."""
    guidance = explain_validation_code(_CODE)
    assert guidance is not None
    words = re.search(r"If the plugin works only ([\w ]+), leave the trigger out\.", guidance[1])
    assert words is not None
    assert {name for name, entry in _digest_purposes().items() if words[1] in entry} == {f"transforms:{name}" for name in _EOF_ONLY}


def _imported(tmp_path: Path, trigger: dict[str, Any], plugin: str) -> CompositionState:
    """A stored draft. The import keeps a wrong trigger, so this reaches the forms that the tools refuse as arguments."""
    source = tmp_path / "blobs" / _TEST_SESSION_ID / "input.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("amount\n5\n")
    sink = tmp_path / "outputs" / _TEST_SESSION_ID / "out.jsonl"
    sink.parent.mkdir(parents=True, exist_ok=True)
    aggregation = {"name": "stats", "plugin": plugin, "input": "rows", "on_success": "totals", "on_error": "discard", "trigger": trigger}
    read = {"path": str(source), "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    written = {"path": str(sink), "schema": {"mode": "observed"}, "format": "jsonl"}
    document = {
        "sources": {"source": {"plugin": "csv", "on_success": "rows", "options": read}},
        "aggregations": [aggregation | {"options": _PLUGINS[plugin].probe_config()}],
        "sinks": {"totals": {"plugin": "json", "on_write_failure": "discard", "options": written}},
    }
    return composition_state_from_runtime_yaml(json.dumps(document))


def _patch(tmp_path: Path, state: CompositionState) -> ToolResult:
    arguments = {"node_id": "stats", "patch": {"schema": {"mode": "observed"}}}
    catalog = create_catalog_service()
    return execute_tool("patch_node_options", arguments, state, catalog, data_dir=str(tmp_path), session_id=_TEST_SESSION_ID)


@pytest.mark.parametrize("plugin", _READ_BY_PLACEMENT)
@pytest.mark.parametrize(
    ("wrong", "field"),
    [
        pytest.param({"batch_size": 5}, "batch_size", id="key"),
        pytest.param({"count": "five"}, "count", id="value"),
        pytest.param({"count": 0}, "count", id="zero"),
        pytest.param({"condition": _WRONG}, "condition", id="condition"),
    ],
)
def test_a_wrong_trigger_gets_one_refusal_from_the_trigger_check(tmp_path: Path, plugin: str, wrong: dict[str, Any], field: str) -> None:
    state = _imported(tmp_path, wrong, plugin)
    assert [error.error_code for error in state.validate().errors] == [_CODE]

    patched = _patch(tmp_path, state)
    assert patched.success and not patched.validation.is_valid
    assert [error.error_code for error in patched.validation.errors] == [_CODE]

    # Run validation still refuses the draft, and names the field.
    settings = _make_settings(str(tmp_path))
    checked = validate_pipeline_for_trained_operator(state, settings, yaml_generator, session_id=_TEST_SESSION_ID)
    assert not checked.is_valid
    (refusal,) = checked.errors
    assert f"aggregations.0.trigger.{field}" in refusal.message

    guidance = explain_validation_code(_CODE)
    assert guidance is not None and set(_named(guidance[1])) == {"batch_count", "batch_age_seconds"}


@pytest.mark.parametrize("plugin", _READ_BY_PLACEMENT)
def test_the_tools_that_take_a_wrong_condition_name_the_trigger(tmp_path: Path, plugin: str) -> None:
    built = _send_pipeline(tmp_path, {}, plugin)
    assert built.success and built.validation.is_valid, built.validation.errors

    refused = _send_node(tmp_path, built.updated_state, {"condition": _WRONG}, plugin)
    assert not refused.success and refused.updated_state is built.updated_state
    assert [error.error_code for error in refused.validation.errors] == [_CODE]

    # As for every other batch plugin, set_pipeline keeps the draft and reports the error.
    stored = _send_pipeline(tmp_path, {"condition": _WRONG}, plugin)
    assert stored.success and not stored.validation.is_valid
    (error,) = stored.validation.errors
    assert error.error_code == _CODE
    assert set(_named(error.message.partition("Allowed keys:")[2])) == {"batch_count", "batch_age_seconds"}


@pytest.mark.parametrize("plugin", _READ_BY_PLACEMENT)
def test_control_a_readable_trigger_that_the_plugin_cannot_take_stays_a_placement_error(tmp_path: Path, plugin: str) -> None:
    misplaced: list[dict[str, Any]] = [{"count": _CAPS[plugin] + 1}] if plugin in _CAPS else []
    if plugin in _EOF_ONLY:
        misplaced += [{"count": 5}, {"timeout_seconds": 60}, {"condition": "row['batch_count'] >= 5"}]
    for trigger in misplaced:
        assert [error.error_code for error in _imported(tmp_path, trigger, plugin).validate().errors] == [_PLACEMENT]
        refused = _send_pipeline(tmp_path, trigger, plugin)
        assert not refused.success
        assert [error.error_code for error in refused.validation.errors] == [_PLACEMENT]
    fits = {} if plugin in _EOF_ONLY else {"count": _CAPS[plugin]}
    assert _imported(tmp_path, fits, plugin).validate().is_valid


@pytest.mark.parametrize("plugin", _READ_BY_PLACEMENT)
def test_control_a_wrong_node_type_stays_a_placement_error(tmp_path: Path, plugin: str) -> None:
    arguments = _with_trigger(_pipeline(tmp_path), {}, plugin)
    (node,) = arguments["nodes"]
    del node["trigger"], node["output_mode"]
    node["node_type"] = "transform"
    catalog = create_catalog_service()
    refused = execute_tool("set_pipeline", arguments, _empty_state(), catalog, data_dir=str(tmp_path), session_id=_TEST_SESSION_ID)
    assert not refused.success
    assert [error.error_code for error in refused.validation.errors] == [_PLACEMENT]


def _tool_texts(messages: list[dict[str, Any]]) -> list[str]:
    contents = [message["content"] for message in messages if message["role"] == "tool"]
    return [content if type(content) is str else "".join(part["text"] for part in content) for content in contents]


@pytest.mark.asyncio
@pytest.mark.parametrize("reads", [pytest.param(0, id="unread"), pytest.param(1, id="reference-read")])
@pytest.mark.parametrize(("wrong", "asked"), _INVALID)
async def test_the_planner_keeps_the_trigger_that_the_refusal_asks_for(
    tmp_path: Path, wrong: dict[str, Any], asked: set[str], reads: int
) -> None:
    """A model that has read the expression reference, where row is the current row, still ends with the refusal's keys."""
    sent: list[dict[str, Any] | None] = []

    class Obedient(_ScriptedCompletion):
        async def __call__(self, **kwargs: Any) -> Any:
            scripted = await super().__call__(**kwargs)
            if len(self.requests) <= reads + 1:
                return scripted
            texts = _tool_texts(kwargs["messages"])
            assert len(texts) == reads + 1 and _CODE in texts[-1]
            if reads:
                assert "The current row as a dict" in texts[0]
            sent.append(_followed(texts, wrong, asked))
            return _response(("emit_pipeline_proposal", {"pipeline": _with_trigger(_pipeline(tmp_path), sent[-1])}))

    reference = [_response(("get_expression_grammar", {}))] * reads
    first = _response(("emit_pipeline_proposal", {"pipeline": _with_trigger(_pipeline(tmp_path), wrong)}))
    completion = Obedient(*reference, first, first)
    planned = await _plan(tmp_path=tmp_path, tool_context=_trained_context(data_dir=tmp_path), completion=completion, repair_budget=1)
    assert planned.proposal.repair_count == 1 and len(completion.requests) == reads + 2
    (trigger,) = sent
    assert trigger is not None, "the repair dropped the trigger that was asked for"
    assert set(trigger) == asked, "the repair kept or added a key that nobody asked for"


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin", _READ_BY_PLACEMENT)
async def test_the_planner_repairs_the_trigger_of_a_capped_plugin_in_one_step(tmp_path: Path, plugin: str) -> None:
    """The refusal is about the trigger. It must not send the model to another plugin, another node type or a trigger that is refused."""
    cap = _CAPS.get(plugin)
    wrong = {"condition": _WRONG} if cap is None else {"count": cap, "condition": _WRONG}
    purpose = json.loads(_digest_purposes()[f"transforms:{plugin}"])["purpose"]
    sent: list[dict[str, Any] | None] = []

    class Obedient(_ScriptedCompletion):
        async def __call__(self, **kwargs: Any) -> Any:
            scripted = await super().__call__(**kwargs)
            if len(self.requests) == 1:
                return scripted
            (told,) = _tool_texts(kwargs["messages"])
            assert _CODE in told and _PLACEMENT not in told
            prompt = json.dumps([message for message in kwargs["messages"] if message["role"] != "tool"])
            assert purpose in prompt, "the planner does not hold the digest entry"
            sent.append(_followed([told], wrong, set(), capped=cap is not None, purpose=purpose))
            return _response(("emit_pipeline_proposal", {"pipeline": _with_trigger(_pipeline(tmp_path), sent[-1], plugin)}))

    first = _response(("emit_pipeline_proposal", {"pipeline": _with_trigger(_pipeline(tmp_path), wrong, plugin)}))
    completion = Obedient(first, first)
    planned = await _plan(tmp_path=tmp_path, tool_context=_trained_context(data_dir=tmp_path), completion=completion, repair_budget=1)
    assert planned.proposal.repair_count == 1 and len(completion.requests) == 2
    (trigger,) = sent
    kept = None if trigger is None else set(trigger)
    assert kept == (None if plugin in _EOF_ONLY else {"count"}), trigger
