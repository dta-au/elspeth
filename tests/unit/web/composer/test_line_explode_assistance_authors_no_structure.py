"""line_explode assistance states framing facts without prescribing a topology."""

from __future__ import annotations

import re

from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state, execute_tool

_OLD_LINE_RECIPE = (
    "Writing generated text to a file: author llm -> line_explode -> text, "
    "with line_explode's source_field set to the llm response_field and the "
    "text sink's field set to line_explode's output_field."
)


def test_line_explode_suggested_fixes_do_not_author_topology() -> None:
    manager = get_shared_plugin_manager()
    plugins = {plugin.name for plugin in (*manager.get_sources(), *manager.get_transforms(), *manager.get_sinks())}
    names = "|".join(re.escape(name) for name in sorted(plugins))
    pair = re.compile(rf"(?<![\w-])(?:{names})[`'\"]?\s*(?:->|→)\s*[`'\"]?(?:{names})(?![\w-])")
    assert pair.search(_OLD_LINE_RECIPE)
    assert not pair.search("source_field -> output_field")

    result = execute_tool(
        "get_plugin_assistance",
        {
            "plugin_type": "transform",
            "plugin_name": "line_explode",
            "issue_code": "line_explode.source_field.line_framed_text",
        },
        _empty_state(),
        create_catalog_service(),
        validate_arguments=True,
    )
    assert result.success
    data = result.to_dict()["data"]
    assert isinstance(data, dict)
    fixes = data["suggested_fixes"]
    assert _OLD_LINE_RECIPE not in fixes
    assert all(not pair.search(fix) for fix in fixes)
    assert len(fixes) == 2
    assert all(key in data["summary"] for key in ("source_field", "output_field", "response_field"))


def test_line_explode_card_states_framing_without_inserting_nodes() -> None:
    result = execute_tool(
        "get_plugin_assistance",
        {"plugin_type": "transform", "plugin_name": "line_explode"},
        _empty_state(),
        create_catalog_service(),
        validate_arguments=True,
    )
    assert result.success
    data = result.to_dict()["data"]
    assert isinstance(data, dict)
    hints = " ".join(data["composer_hints"])
    assert "put line_explode between" not in hints
    assert "use field_mapper + value_transform first" not in hints
    assert "CR or LF" in hints
    assert "does not take a custom delimiter" in hints
