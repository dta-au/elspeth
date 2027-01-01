"""Literal membership uses the same projected fields as item access."""

import pytest
from pydantic import ValidationError

from elspeth.contracts.schema import SchemaConfig
from elspeth.core.templates import extract_jinja2_field_usage, extract_jinja2_fields_with_details
from elspeth.plugins.transforms.llm.base import LLMConfig


def _configure(template, declared):
    return LLMConfig(
        provider="azure",
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        prompt_template=template,
        required_input_fields=declared,
    )


@pytest.mark.parametrize(
    "template,declared,refuse",
    [
        ("{{ 'other' in row }}", ["text", "tags"], True),
        ("{% if 'other' in row %}y{% endif %}", ["text", "tags"], True),
        ("{{ 'other' not in row }}", ["text", "tags"], True),
        ("{% set alias = row %}{{ 'other' in alias }}", ["text"], True),
        ("{{ 'other' in row.text }}", ["text"], False),
        ("{{ row.text }} {{ 'other' in ['a', 'other'] }}", ["text"], False),
        ("{{ row.other }}", ["text", "tags"], True),
        ("{{ 'other' in row }}", ["other"], False),
        ("{{ 'other' in row }}", [], False),
        ("{{ row.text | truncate(5) }}", ["text"], False),
    ],
)
def test_projection(template, declared, refuse):
    if refuse:
        with pytest.raises(ValidationError) as failure:
            _configure(template, declared)
        assert {error["type"] for error in failure.value.errors()} == {"value_error"}
        assert extract_jinja2_field_usage(template).fields == {"other"}
    else:
        _configure(template, declared)


def test_literal_membership_does_not_read_a_declared_row_field():
    template = "{{ 'other' in ['a', 'other'] }}"
    assert not extract_jinja2_field_usage(template).fields
    _configure(template, [])
    with pytest.raises(ValidationError, match="prompt_template never reads 'row'"):
        _configure(template, ["text"])


@pytest.mark.parametrize("operator", ["in", "not in"])
@pytest.mark.parametrize("namespace", ["row", "source_row"])
def test_membership_is_an_item_lookup(operator, namespace):
    template = "{{ 'name' " + operator + " " + namespace + " }}"
    assert extract_jinja2_fields_with_details(template, namespace) == {"name": ["item"]}
    assert extract_jinja2_field_usage(template, namespace).fields == {"name"}
