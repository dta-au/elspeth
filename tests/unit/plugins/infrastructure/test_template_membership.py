"""Literal membership uses the same projected fields as item access."""

import pytest
from pydantic import ValidationError

from elspeth.contracts.schema import SchemaConfig
from elspeth.core.templates import extract_jinja2_field_usage, extract_jinja2_fields_with_details
from elspeth.plugins.transforms.llm.base import LLMConfig


@pytest.mark.parametrize(
    "template,declared,refuse",
    [
        ("{{ 'other' in row }}", ["text", "tags"], True),
        ("{% if 'other' in row %}y{% endif %}", ["text", "tags"], True),
        ("{{ 'other' not in row }}", ["text", "tags"], True),
        ("{% set alias = row %}{{ 'other' in alias }}", ["text"], True),
        ("{{ 'other' in row.text }}", ["text"], False),
        ("{{ 'other' in ['a', 'other'] }}", ["text"], False),
        ("{{ row.other }}", ["text", "tags"], True),
        ("{{ 'other' in row }}", ["other"], False),
        ("{{ 'other' in row }}", [], False),
        ("{{ row.text | truncate(5) }}", ["text"], False),
    ],
)
def test_projection(template, declared, refuse):
    def configure():
        return LLMConfig(
            provider="azure",
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            prompt_template=template,
            required_input_fields=declared,
        )

    if refuse:
        with pytest.raises(ValidationError) as failure:
            configure()
        assert {error["type"] for error in failure.value.errors()} == {"value_error"}
        assert extract_jinja2_field_usage(template).fields == {"other"}
    else:
        configure()


@pytest.mark.parametrize("operator", ["in", "not in"])
@pytest.mark.parametrize("namespace", ["row", "source_row"])
def test_membership_is_an_item_lookup(operator, namespace):
    template = "{{ 'name' " + operator + " " + namespace + " }}"
    assert extract_jinja2_fields_with_details(template, namespace) == {"name": ["item"]}
    assert extract_jinja2_field_usage(template, namespace).fields == {"name"}
