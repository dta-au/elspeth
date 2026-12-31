"""Every tool a model can call has one owner, checked on the lists that are sent."""

from __future__ import annotations

from typing import Any

import pytest

from elspeth.composer_mcp import server
from elspeth.composer_mcp.session_tools import SESSION_TOOL_DEFS, SESSION_TOOL_MODELS
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.errors import FrameworkBugError
from elspeth.web.composer import intercepted_tools, recovery_controls
from elspeth.web.composer.intercepted_tools import INTERCEPTED_TOOLS, require_owned_tools
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.redaction import MANIFEST
from elspeth.web.composer.tool_admission import AdmissionCapture, admit_intercepted
from elspeth.web.composer.tools import _dispatch
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from tests.unit.web.composer.test_tools import _empty_state


def _sent() -> dict[str, set[str]]:
    dialect = ToolContractDialect.OPENAI_STRICT
    return {
        "freeform": {tool["function"]["name"] for tool in composer_loop_tool_definitions(dialect)},
        "planner": {tool["function"]["name"] for tool in planner_tool_definitions(dialect=dialect)},
        "mcp": {tool["name"] for tool in server._build_tool_defs()},
    }


def test_every_sent_tool_is_declared_once() -> None:
    sent = _sent()
    offered = set().union(*sent.values())
    assert offered == _DECLARATIONS_BY_NAME.keys() | INTERCEPTED_TOOLS.keys()
    for name, tool in INTERCEPTED_TOOLS.items():
        assert {surface for surface, names in sent.items() if name in names} == tool.surfaces


def test_a_control_added_only_to_the_sent_list_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    original = recovery_controls.recovery_tool_definitions

    def with_stray(dialect: ToolContractDialect) -> list[dict[str, Any]]:
        definitions = original(dialect)
        stray = {**definitions[0], "function": {**definitions[0]["function"], "name": "undeclared_control"}}
        return [*definitions, stray]

    monkeypatch.setattr(recovery_controls, "recovery_tool_definitions", with_stray)
    with pytest.raises(FrameworkBugError, match="freeform tool list"):
        composer_loop_tool_definitions(ToolContractDialect.NONE)
    monkeypatch.setattr("elspeth.web.composer.pipeline_planner.recovery_tool_definitions", with_stray)
    with pytest.raises(FrameworkBugError, match="planner tool list"):
        planner_tool_definitions(dialect=ToolContractDialect.NONE)
    monkeypatch.setattr(server, "_SESSION_TOOL_DEFS", (*SESSION_TOOL_DEFS, {**SESSION_TOOL_DEFS[0], "name": "undeclared_session_tool"}))
    with pytest.raises(FrameworkBugError, match="mcp tool list"):
        server._build_tool_defs()


def test_a_registered_tool_missing_from_the_sent_list_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = {**_DECLARATIONS_BY_NAME, "unsent_tool": _DECLARATIONS_BY_NAME["set_metadata"]}
    monkeypatch.setattr(intercepted_tools, "_DECLARATIONS_BY_NAME", registry)
    with pytest.raises(FrameworkBugError, match="freeform tool list"):
        composer_loop_tool_definitions(ToolContractDialect.NONE)


@pytest.mark.parametrize(
    ("grown", "message"),
    [
        (("declared",), "shipped tool definitions"),
        (("defined",), "shipped tool definitions"),
        (("declared", "defined"), "registered but no MANIFEST entry"),
        (("manifest",), "without a registered tool"),
        (("session_aware",), "async dispatch authority"),
        (("async_effects",), "async dispatch authority"),
        (("declared", "session_aware", "async_effects", "manifest", "defined"), "appears in both"),
        ((), None),
    ],
)
def test_the_registry_check_names_a_tool_one_side_does_not_know(grown: tuple[str, ...], message: str | None) -> None:
    freeform = _sent()["freeform"] - {"handoff_to_user", "restore_parked_graph"}
    names: dict[str, set[str]] = {
        "declared": set(_DECLARATIONS_BY_NAME),
        "session_aware": {"request_interpretation_review"},
        "async_effects": {"request_interpretation_review", "request_advisor_hint"},
        "manifest": set(MANIFEST),
        "defined": freeform,
    }
    for side in grown:
        names[side].add("one_extra_tool")
    if message is None:
        _dispatch._require_tool_parity(**names)
        return
    with pytest.raises(RuntimeError, match=message):
        _dispatch._require_tool_parity(**names)


@pytest.mark.parametrize("change", ["missing", "repeated", "other-surface"])
def test_a_surface_offers_exactly_the_tools_it_answers(change: str) -> None:
    names = sorted(_sent()["freeform"])
    require_owned_tools("freeform", names)
    if change == "missing":
        names.remove("handoff_to_user")
    elif change == "repeated":
        names.append("handoff_to_user")
    else:
        names.append("emit_pipeline_proposal")
    with pytest.raises(FrameworkBugError):
        require_owned_tools("freeform", names)


def test_session_tool_models_accept_exactly_the_advertised_fields() -> None:
    assert SESSION_TOOL_MODELS.keys() == {definition["name"] for definition in SESSION_TOOL_DEFS}
    for definition in SESSION_TOOL_DEFS:
        schema, model = definition["parameters"], SESSION_TOOL_MODELS[definition["name"]]
        assert model.model_fields.keys() == schema["properties"].keys()
        assert {name for name, field in model.model_fields.items() if field.is_required()} == set(schema["required"])


def test_only_the_declared_model_can_admit_an_intercepted_tool() -> None:
    state = _empty_state()

    def capture(name: str) -> AdmissionCapture:
        return AdmissionCapture.for_call(name, state, session_scope="session:a", plugin_snapshot=None)

    model = INTERCEPTED_TOOLS["handoff_to_user"].model.model_validate({"action": "park", "message": "Over to you."})
    operation = admit_intercepted(capture("handoff_to_user"), model)
    assert operation.tool_name == "handoff_to_user" and "Over to you." not in operation.canonical
    for other in ("restore_parked_graph", "set_metadata"):
        with pytest.raises(FrameworkBugError):
            admit_intercepted(capture(other), model)
