"""The CSV card describes the failure route each authoring path actually accepts."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import SchemaViolationCode
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.web.composer.hint_projection import project_wire_result
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_fork_repair_suggestion_size import _wire
from tests.unit.web.composer.test_tools import (
    _blob_operation,
    _empty_state,
    _session_engine_with_session,
    _verbatim_blob_context,
    execute_tool,
)

_PIPELINE_HINT = "Raw CSV config in a submitted pipeline requires on_validation_failure"
_BLOB_HINT = "With set_source_from_blob, provide on_validation_failure"

_CSV_OPTIONS = {"path": "rows.csv", "schema": {"mode": "observed"}}


def _pipeline_arguments(route: str | None = None) -> dict[str, object]:
    source: dict[str, object] = {"plugin": "csv", "on_success": "out", "options": _CSV_OPTIONS}
    if route is not None:
        source["on_validation_failure"] = route
    return {
        "source": source,
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "out",
                "plugin": "json",
                "options": {"path": "out.json", "schema": {"mode": "observed"}},
                "on_write_failure": "discard",
            }
        ],
    }


def test_plugin_schema_serves_the_csv_failure_route_hint() -> None:
    result = execute_tool(
        "get_plugin_schema", {"plugin_type": "source", "name": "csv"}, _empty_state(), create_catalog_service(), validate_arguments=True
    )
    assert result.success
    stored = _wire("get_plugin_schema", result)
    # The raw-config rule binds no tool: it holds for every submitted pipeline,
    # the planner's proposal included. The blob rule needs set_source_from_blob.
    for offer, expected, excluded in (
        (frozenset({"set_pipeline"}), (_PIPELINE_HINT,), (_BLOB_HINT,)),
        (frozenset({"set_source_from_blob"}), (_PIPELINE_HINT, _BLOB_HINT), ()),
        (frozenset(), (_PIPELINE_HINT,), (_BLOB_HINT,)),
    ):
        returned = project_wire_result(stored, offer, "get_plugin_schema", ToolResultVariant.COMPLETED)
        card = returned["data"]
        for text in expected:
            assert any(text in hint for hint in card["composer_hints"])
        for text in excluded:
            assert all(text not in hint for hint in card["composer_hints"])


def test_raw_csv_config_requires_a_route_and_accepts_explicit_discard() -> None:
    with pytest.raises(PluginConfigError, match="on_validation_failure"):
        CSVSource(dict(_CSV_OPTIONS))
    assert CSVSource({**_CSV_OPTIONS, "on_validation_failure": "discard"}).config["on_validation_failure"] == "discard"


def test_set_pipeline_requires_a_route_even_when_replacing_an_existing_source() -> None:
    catalog = create_catalog_service()
    empty = _empty_state()
    explicit = execute_tool("set_pipeline", _pipeline_arguments("discard"), empty, catalog, validate_arguments=True)
    assert explicit.success, explicit.to_dict()
    assert explicit.updated_state.sources["source"].on_validation_failure == "discard"
    for state in (empty, explicit.updated_state):
        with pytest.raises(ToolArgumentError) as refused:
            execute_tool("set_pipeline", _pipeline_arguments(), state, catalog, validate_arguments=True, raise_schema_argument_errors=True)
        assert [(v.loc, v.code) for v in refused.value.schema_violations] == [
            (("source", "on_validation_failure"), SchemaViolationCode.MISSING)
        ]


def test_blob_binding_requires_a_new_route_but_preserves_an_existing_named_route(tmp_path: Path) -> None:
    catalog = create_catalog_service()
    empty = _empty_state()
    seed = execute_tool("set_pipeline", _pipeline_arguments("out"), empty, catalog, validate_arguments=True)
    assert seed.success, seed.to_dict()
    assert seed.updated_state.sources["source"].on_validation_failure == "out"

    engine, session_id = _session_engine_with_session()
    try:
        with _blob_operation(engine, session_id) as (authority, operation):
            context = {
                "data_dir": str(tmp_path),
                "session_engine": engine,
                "session_id": session_id,
                "session_operation_authority": authority,
                "session_operation_context": operation,
                "validate_arguments": True,
            }
            content = "name\nAlice\n"
            created = execute_tool(
                "create_blob",
                {"filename": "rows.csv", "mime_type": "text/csv", "content": content},
                empty,
                catalog,
                **context,
                **_verbatim_blob_context(engine, session_id, content),
            )
            assert created.success and isinstance(created.data, Mapping), created.to_dict()
            arguments = {"blob_id": created.data["blob_id"], "on_success": "out", "options": {"schema": {"mode": "observed"}}}

            refused = execute_tool("set_source_from_blob", arguments, empty, catalog, **context)
            assert not refused.success
            assert refused.updated_state is empty
            assert refused.validation.errors[0].error_code == "failure_route_required"

            preserved = execute_tool("set_source_from_blob", arguments, seed.updated_state, catalog, **context)
            assert preserved.success, preserved.to_dict()
            assert preserved.updated_state.sources["source"].on_validation_failure == "out"

            explicit = execute_tool("set_source_from_blob", {**arguments, "on_validation_failure": "discard"}, empty, catalog, **context)
            assert explicit.success, explicit.to_dict()
            assert explicit.updated_state.sources["source"].on_validation_failure == "discard"
    finally:
        engine.dispose()


@pytest.mark.parametrize("field", ["on_error", "on_validation_failure", "on_write_failure"])
@pytest.mark.parametrize("route", [" discard", "rejected_rows\t"])
def test_failure_route_refuses_edge_whitespace(field, route):
    """Trimming routes silently would accept the first call."""
    from elspeth.web.composer.tools._common import (
        DiscardFailureRoute,
        FailureRouteChoiceError,
        NamedFailureRoute,
        SuppliedFailureRoute,
        resolve_failure_route_choice,
    )

    with pytest.raises(FailureRouteChoiceError, match=field + " has leading or trailing whitespace. Remove it"):
        resolve_failure_route_choice(SuppliedFailureRoute(route), field=field)
    plain = route.strip()
    assert resolve_failure_route_choice(SuppliedFailureRoute(plain), field=field) == (
        DiscardFailureRoute() if plain == "discard" else NamedFailureRoute(plain)
    )
