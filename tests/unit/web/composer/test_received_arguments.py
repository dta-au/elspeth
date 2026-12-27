"""The arguments handed to a dispatcher say by type what was checked before."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.freeze import deep_freeze
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import received_arguments
from elspeth.web.composer.pipeline_proposal import owned_composition_state_authority
from elspeth.web.composer.received_arguments import ReceivedToolArguments, ReviewedPipelineArguments
from elspeth.web.composer.tools import _dispatch
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, RAW_HTML_CLEANUP_USER_TERM
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.call_arguments import stand_in_reviewed
from tests.helpers.tool_calls import execute_tool
from tests.helpers.tree_gate import iter_gate_files
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog
from tests.unit.web.composer.tools.test_interpretation_requirement_admission import _catalog, _execute

_SRC = Path(__file__).resolve().parents[4] / "src" / "elspeth"
_REVIEW_ROW = {
    "id": "row-1",
    "kind": "pipeline_decision",
    "user_term": RAW_HTML_CLEANUP_USER_TERM,
    "status": "pending",
    "draft": "Review this decision.",
    "event_id": None,
    "accepted_value": None,
    "accepted_artifact_hash": None,
    "resolved_prompt_template_hash": None,
}


def _draft() -> dict[str, Any]:
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "options": {"path": "input.csv", "schema": {"mode": "observed"}},
            "on_validation_failure": "discard",
        },
        "nodes": [
            {
                "id": "candidate",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "out",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, INTERPRETATION_REQUIREMENTS_KEY: [dict(_REVIEW_ROW)]},
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "out",
                "plugin": "csv",
                "options": {"path": "output.csv", "schema": {"mode": "observed"}},
                "on_write_failure": "discard",
            }
        ],
    }


def _candidate(*, acceptable: bool) -> Any:
    return SimpleNamespace(acceptable=acceptable)


def _stored(tool_name: str, pipeline: Mapping[str, Any]) -> Any:
    return SimpleNamespace(row=SimpleNamespace(tool_name=tool_name), proposal=SimpleNamespace(pipeline=deep_freeze(pipeline)))


def _exact_json(value: object) -> bool:
    if type(value) is dict:
        return all(type(key) is str and _exact_json(item) for key, item in value.items())
    if type(value) is list:
        return all(_exact_json(item) for item in value)
    return value is None or type(value) in {str, int, float, bool}


def test_received_arguments_are_held_frozen_and_copied_plain() -> None:
    sent: dict[str, Any] = {"b": [1, {"c": None}], "a": "PRIVATE"}
    received = ReceivedToolArguments(sent)
    sent["b"].append(2)
    assert type(received.value) is MappingProxyType
    plain = received.to_wire()
    assert plain == {"b": [1, {"c": None}], "a": "PRIVATE"} and list(plain) == ["b", "a"] and _exact_json(plain)
    plain["b"].append(3)
    assert received.to_wire() == {"b": [1, {"c": None}], "a": "PRIVATE"}
    assert "PRIVATE" not in repr(received)


def test_reviewed_arguments_have_no_open_constructor() -> None:
    with pytest.raises(AuditIntegrityError, match="named constructors"):
        ReviewedPipelineArguments(object(), {})


def test_an_unacceptable_candidate_is_no_evidence() -> None:
    with pytest.raises(AuditIntegrityError, match="accepted candidate"):
        ReviewedPipelineArguments.of_accepted_candidate(_draft(), _candidate(acceptable=False))
    assert ReviewedPipelineArguments.of_accepted_candidate(_draft(), _candidate(acceptable=True)).to_wire() == _draft()


@pytest.mark.parametrize("tool_name", ["upsert_node", "patch_node_options", "set_source"])
def test_another_stored_proposal_does_not_become_reviewed(tool_name: str) -> None:
    with pytest.raises(AuditIntegrityError, match="stored set_pipeline proposal"):
        ReviewedPipelineArguments.of_stored_proposal(_stored(tool_name, _draft()), restored=None)


def test_a_stored_pipeline_and_its_restored_state_belong_together() -> None:
    state = _empty_state()
    authority = owned_composition_state_authority(state)
    assert ReviewedPipelineArguments.of_stored_proposal(_stored("set_pipeline", _draft()), restored=None).to_wire() == _draft()
    execution = ReviewedPipelineArguments.of_stored_proposal(_stored("set_pipeline", authority), restored=state).to_wire()
    assert "authority_kind" in authority and "authority_kind" not in execution and _exact_json(execution)
    for pipeline, restored in ((authority, None), (_draft(), state)):
        with pytest.raises(AuditIntegrityError, match="not of one proposal"):
            ReviewedPipelineArguments.of_stored_proposal(_stored("set_pipeline", pipeline), restored=restored)


@pytest.mark.parametrize("tool_name", ["upsert_node", "get_pipeline_state", "no_such_tool"])
def test_the_dispatcher_takes_reviewed_arguments_for_one_tool_only(tool_name: str) -> None:
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(_mock_catalog())
    catalog = PolicyCatalogView.for_trained_operator(_mock_catalog(), snapshot)
    with pytest.raises(FrameworkBugError, match="only be dispatched to set_pipeline"):
        execute_tool(tool_name, stand_in_reviewed({}), _empty_state(), catalog, plugin_snapshot=snapshot)


def test_the_type_alone_decides_how_review_rows_are_read() -> None:
    received = _execute("set_pipeline", _draft(), _empty_state(), catalog=_catalog())
    reviewed = _execute("set_pipeline", _draft(), _empty_state(), catalog=_catalog(), interpretation_requirements_are_internal=True)
    assert not received.success and reviewed.success, (received.validation.errors, reviewed.validation.errors)
    expected = (
        "includes resolver-owned field(s): accepted_artifact_hash, accepted_value, event_id, id, resolved_prompt_template_hash, status."
    )
    assert [expected in error.message for error in received.validation.errors] == [True]


def test_the_checks_before_admission_get_exact_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    credential = _dispatch.require_no_credential_material_for_tool
    schema = _dispatch.require_schema_valid_arguments

    def observe_credential(tool_name: str, arguments: Any, **options: Any) -> None:
        seen["credential"] = arguments
        credential(tool_name, arguments, **options)

    def observe_schema(tool_name: str, arguments: object) -> None:
        seen["schema"] = arguments
        schema(tool_name, arguments)

    monkeypatch.setattr(_dispatch, "require_no_credential_material_for_tool", observe_credential)
    monkeypatch.setattr(_dispatch, "require_schema_valid_arguments", observe_schema)
    _execute("set_pipeline", _draft(), _empty_state(), catalog=_catalog())
    assert set(seen) == {"credential", "schema"}
    assert all(value == _draft() and _exact_json(value) for value in seen.values())


def test_only_the_reviewing_steps_make_reviewed_arguments() -> None:
    """The type states that a check has run, so the places that can say so are a closed set."""
    makers: set[tuple[str, str]] = set()
    seals: set[str] = set()
    for path in iter_gate_files(_SRC):
        relative = path.relative_to(_SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        if "ReviewedPipelineArguments" not in text and "received_arguments" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[0] == "ReviewedPipelineArguments":
                makers.add((relative, ast.unparse(node.func)))
            if isinstance(node, ast.ImportFrom) and node.module == received_arguments.__name__ and "_SEAL" in {a.name for a in node.names}:
                seals.add(relative)
            if isinstance(node, ast.Attribute) and ast.unparse(node) == "received_arguments._SEAL":
                seals.add(relative)
    assert makers == {
        ("web/composer/tool_batch.py", "ReviewedPipelineArguments.of_accepted_candidate"),
        ("web/composer/pipeline_planner.py", "ReviewedPipelineArguments.of_accepted_candidate"),
        ("web/composer/pipeline_commit.py", "ReviewedPipelineArguments.of_stored_proposal"),
    }
    assert seals == set()
