"""Run the steps recommended by the catalog."""

from elspeth.plugins.transforms.blob_json_expand import BlobJSONExpand
from elspeth.plugins.transforms.json_explode import JSONExplode
from elspeth.plugins.transforms.line_explode import LineExplode
from elspeth.testing import make_pipeline_row
from elspeth.web.dependencies import create_catalog_service
from tests.fixtures.factories import make_context
from tests.unit.web.composer.test_applied_component_echo import _empty_state
from tests.unit.web.composer.test_tools import execute_tool

SCHEMA = {"mode": "observed"}


def _advice(kind, name):
    return " ".join(h.text for h in create_catalog_service().get_schema(kind, name).composer_hints)


def test_json_list_inside_text_record():
    parsed = BlobJSONExpand({"source": "field", "format": "json", "text_field": "content", "fields": ["items"], "schema": SCHEMA}).process(
        make_pipeline_row({"content": '[{"items":[1,2]}]'}), make_context()
    )
    assert parsed.rows
    items = JSONExplode({"array_field": "items", "schema": SCHEMA, "output_field": "item"}).process(parsed.rows[0], make_context())
    assert [row["item"] for row in items.rows] == [1, 2]
    fixes = JSONExplode.get_agent_assistance(issue_code="json_explode.array_field.list").suggested_fixes
    for text in (_advice("transform", "json_explode"), " ".join(fixes)):
        assert "blob_json_expand" in text and "source: field" in text


def test_line_input_needs_line_breaks():
    split = LineExplode({"schema": SCHEMA, "source_field": "body", "output_field": "line"})
    for body, expected in (("a,b", ["a,b"]), ("a\nb", ["a", "b"])):
        result = split.process(make_pipeline_row({"body": body}), make_context())
        assert [row["line"] for row in result.rows] == expected
    hints = _advice("transform", "line_explode")
    assert "value_transform" not in hints and "one item per line" in hints


def test_csv_write_needs_explicit_policy(tmp_path):
    options = {"path": str(tmp_path / "outputs" / "test-session" / "rows.csv"), "mode": "write", "schema": SCHEMA}
    args = {"plugin": "csv", "sink_name": "main", "on_write_failure": "discard", "options": options}

    def attempt():
        return execute_tool("set_output", args, _empty_state(), create_catalog_service(), data_dir=str(tmp_path))

    refused = attempt()
    assert not refused.success and "collision_policy" in refused.validation.errors[0].message
    options["collision_policy"] = "auto_increment"
    assert attempt().success
    hints = _advice("sink", "csv")
    assert "Composer" in hints and "auto_increment" in hints and "explicit" in hints
