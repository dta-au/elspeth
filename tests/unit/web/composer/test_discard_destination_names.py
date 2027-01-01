"""The virtual discard destination cannot also name an output or connection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects.sqlite import dialect

from elspeth.core.config import ElspethSettings
from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.tools.schema_contract import canonical_set_pipeline_validator
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.sessions.routes.composer.state import require_draft_that_can_be_opened
from tests.integration.pipeline.test_composer_runtime_agreement_fan_in_walk import _dump
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, _valid_pipeline_args, execute_tool


def _settings_document(tmp_path: Path, kind: str, name: str) -> dict[str, Any]:
    document: dict[str, Any] = {
        "sources": {
            "src": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {
                    "path": str(tmp_path / "in.csv"),
                    "on_validation_failure": "discard",
                    "schema": {"mode": "observed"},
                },
            }
        },
        "transforms": [
            {
                "name": "copy",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "main",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            }
        ],
        "sinks": {
            "main": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": str(tmp_path / "out.jsonl"), "schema": {"mode": "observed"}},
            }
        },
    }
    if kind == "output":
        document["transforms"][0]["on_success"] = name
        document["sinks"][name] = {
            "plugin": "json",
            "on_write_failure": "discard",
            "options": {"path": str(tmp_path / f"{name}.jsonl"), "schema": {"mode": "observed"}},
        }
    elif kind == "connection":
        document["sources"]["src"]["on_success"] = name
        document["transforms"][0]["input"] = name
    elif kind == "publisher":
        document["sources"]["src"]["on_success"] = name
    else:
        assert kind == "queue"
        document["queues"] = {name: {}}
    return document


@pytest.mark.parametrize("kind", ["output", "connection", "publisher", "queue"])
def test_settings_refuse_discard_destinations_and_accept_an_ordinary_name(tmp_path: Path, kind: str) -> None:
    ElspethSettings.model_validate(_settings_document(tmp_path, kind, "retained"))

    with pytest.raises(ValidationError) as exc:
        ElspethSettings.model_validate(_settings_document(tmp_path, kind, "discard"))

    assert exc.value.errors()


def _pipeline(kind: str, name: str) -> dict[str, Any]:
    arguments = _valid_pipeline_args()
    if kind == "output":
        arguments["outputs"][0]["sink_name"] = name
        arguments["nodes"][0]["on_success"] = name
    else:
        arguments["source"]["on_success"] = name
        arguments["nodes"][0]["input"] = name
    return arguments


def _assert_refused(result: Any, prior: Any, expected_code: str) -> None:
    assert result.success is False
    assert result.updated_state == prior
    assert expected_code in {entry.error_code for entry in result.validation.errors}


@pytest.mark.parametrize(("kind", "expected_code"), [("output", "output_name_invalid"), ("connection", "connection_label_invalid")])
@pytest.mark.parametrize("replacement", [False, True], ids=["new", "replacement"])
def test_set_pipeline_refuses_discard_and_leaves_the_draft_unchanged(
    kind: str,
    expected_code: str,
    replacement: bool,
) -> None:
    catalog = _mock_catalog()
    initial = _empty_state()
    seeded = execute_tool("set_pipeline", _valid_pipeline_args(), initial, catalog)
    assert seeded.success and seeded.validation.is_valid
    prior = seeded.updated_state if replacement else initial

    control = execute_tool("set_pipeline", _pipeline(kind, "retained"), prior, catalog)
    assert control.success and control.validation.is_valid
    _assert_refused(execute_tool("set_pipeline", _pipeline(kind, "discard"), prior, catalog), prior, expected_code)


@pytest.mark.parametrize(
    ("kind", "tool", "expected_code"),
    [("output", "set_output", "output_name_invalid"), ("connection", "upsert_node", "connection_label_invalid")],
)
def test_incremental_tools_refuse_discard_and_leave_the_draft_unchanged(
    kind: str,
    tool: str,
    expected_code: str,
) -> None:
    catalog = _mock_catalog()
    prior = _empty_state()
    arguments = _pipeline(kind, "discard")
    call = arguments["outputs"][0] if kind == "output" else arguments["nodes"][0]

    _assert_refused(execute_tool(tool, call, prior, catalog), prior, expected_code)


@pytest.mark.parametrize("slot", ["input", "on_success"])
def test_upsert_node_refuses_a_discard_rewire(slot: str) -> None:
    catalog = _mock_catalog()
    seeded = execute_tool("set_pipeline", _valid_pipeline_args(), _empty_state(), catalog)
    assert seeded.success and seeded.validation.is_valid
    prior = seeded.updated_state
    arguments: dict[str, Any] = {
        "id": "t1",
        "node_type": "transform",
        "routing_only": True,
        "input": "source_out",
    }
    arguments[slot] = "discard"

    _assert_refused(execute_tool("upsert_node", arguments, prior, catalog), prior, "connection_label_invalid")


def test_upsert_node_refuses_a_discard_queue_name() -> None:
    catalog = _mock_catalog()
    prior = _empty_state()
    control = execute_tool("upsert_node", {"id": "retained", "node_type": "queue", "input": "retained"}, prior, catalog)
    assert control.success

    _assert_refused(
        execute_tool("upsert_node", {"id": "discard", "node_type": "queue", "input": "discard"}, prior, catalog),
        prior,
        "node_id_invalid",
    )


@pytest.mark.parametrize("kind", ["output", "connection"])
def test_saved_draft_with_a_discard_destination_is_not_opened(tmp_path: Path, kind: str) -> None:
    control = composition_state_from_runtime_yaml(_dump(_settings_document(tmp_path, kind, "retained")))
    assert qualify_editable_checkpoint(require_draft_that_can_be_opened(control, dialect=dialect())).eligible

    stored = composition_state_from_runtime_yaml(_dump(_settings_document(tmp_path, kind, "discard")))
    with pytest.raises(HTTPException) as exc:
        require_draft_that_can_be_opened(stored, dialect=dialect())
    assert exc.value.status_code == 400


@pytest.mark.parametrize("kind", ["output", "connection"])
def test_set_pipeline_schema_excludes_discard_only_at_published_destinations(kind: str) -> None:
    validator = canonical_set_pipeline_validator()
    validator.validate(_pipeline(kind, "retained"))
    paths = {tuple(error.absolute_path) for error in validator.iter_errors(_pipeline(kind, "discard"))}
    expected = {("outputs", 0, "sink_name"), ("nodes", 0, "on_success")} if kind == "output" else {("source", "on_success")}
    assert expected <= paths


def test_discard_remains_a_gate_label_and_virtual_destination(tmp_path: Path) -> None:
    document = _settings_document(tmp_path, "publisher", "rows")
    document["transforms"] = []
    document["gates"] = [
        {
            "name": "route",
            "input": "rows",
            "condition": "row['choice']",
            "routes": {"discard": "main", "skip": "discard"},
            "on_error": "discard",
        }
    ]

    ElspethSettings.model_validate(document)
    state = composition_state_from_runtime_yaml(_dump(document))
    assert state.validate().is_valid


@pytest.mark.parametrize(("connection", "refused"), [("arm_a", False), ("discard", True)])
def test_row_union_allows_discard_as_a_branch_name_but_not_as_its_connection(tmp_path: Path, connection: str, refused: bool) -> None:
    document = _settings_document(tmp_path, "publisher", "rows")
    document["row_unions"] = [{"name": "joined", "branches": {"discard": connection, "other": "arm_b"}, "on_success": "main"}]

    errors = composition_state_from_runtime_yaml(_dump(document)).validate().errors

    lines = [entry.message for entry in errors if entry.component == "node:joined" and entry.error_code == "row_union_branch_invalid"]
    assert lines == (["Choose another name. An output or connection cannot be called 'discard'."] if refused else [])
