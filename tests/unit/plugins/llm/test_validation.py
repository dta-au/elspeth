# tests/unit/plugins/llm/test_validation.py
"""Tests for shared LLM validation helpers.

Covers:
- strip_markdown_fences: Markdown code block stripping
- extract_structured_fields: Tier 3 JSON object boundary and parse failures
- reject_nonfinite_constant: NaN/Infinity rejection
- parse_field_value: Output field type enforcement into the bound row type
"""

from __future__ import annotations

from types import MappingProxyType

import pytest

from elspeth.contracts.hashing import canonical_json
from elspeth.plugins.transforms.llm.multi_query import OutputFieldConfig, OutputFieldType
from elspeth.plugins.transforms.llm.validation import (
    extract_structured_fields,
    parse_field_value,
    reject_nonfinite_constant,
    strip_markdown_fences,
)

# ── strip_markdown_fences tests ───────────────────────────────────


class TestStripMarkdownFences:
    """Tests for markdown code block fence removal."""

    def test_strip_markdown_fences_removes_triple_backtick(self) -> None:
        content = '```\n{"key": "value"}\n```'
        result = strip_markdown_fences(content)
        assert result == '{"key": "value"}'

    def test_strip_markdown_fences_removes_language_tag(self) -> None:
        content = '```json\n{"key": "value"}\n```'
        result = strip_markdown_fences(content)
        assert result == '{"key": "value"}'

    def test_strip_markdown_fences_noop_when_no_fences(self) -> None:
        content = '{"key": "value"}'
        result = strip_markdown_fences(content)
        assert result == '{"key": "value"}'

    def test_strip_markdown_fences_trailing_whitespace_after_closing_fence(self) -> None:
        """Verify "```json\\n{}\\n``` " (trailing space) handled."""
        content = '```json\n{"key": "value"}\n```  '
        result = strip_markdown_fences(content)
        assert result == '{"key": "value"}'

    def test_strip_markdown_fences_no_closing_fence(self) -> None:
        """Content after opening fence is still returned when no closing fence."""
        content = '```json\n{"key": "value"}'
        result = strip_markdown_fences(content)
        assert result == '{"key": "value"}'

    def test_strip_markdown_fences_no_newline_after_opening(self) -> None:
        """Opening fence with no body (no newline) returns as-is."""
        content = "```json"
        result = strip_markdown_fences(content)
        # No newline found, so entire content after the ``` start is the "language tag"
        # Since there's no content after, it returns as-is (stripped)
        assert result == "```json"

    def test_strip_markdown_fences_preserves_inner_content(self) -> None:
        content = '```\n{\n  "a": 1,\n  "b": 2\n}\n```'
        result = strip_markdown_fences(content)
        assert result == '{\n  "a": 1,\n  "b": 2\n}'


# ── extract_structured_fields: the JSON-object boundary ──────────


class TestExtractStructuredFieldsObjectBoundary:
    """The Tier 3 object boundary of the production parser, with nothing declared."""

    @pytest.mark.parametrize(
        "content",
        ['{"category": "spam", "score": 0.9}', '{"outer": {"inner": "value"}, "list": [1, 2]}', "{}"],
    )
    def test_json_object_is_accepted(self, content: str) -> None:
        assert extract_structured_fields(content, ()) == ({}, None)

    @pytest.mark.parametrize(
        "content",
        ["{not valid json}", "", '{"value": NaN}', '{"value": Infinity}', '{"value": -Infinity}'],
    )
    def test_unparseable_json_is_a_parse_failure(self, content: str) -> None:
        extracted, reason = extract_structured_fields(content, ())
        assert extracted == {}
        assert reason is not None
        assert reason["reason"] == "json_parse_failed"
        assert reason["error"]

    @pytest.mark.parametrize(
        ("content", "actual"),
        [("[1, 2, 3]", "list"), ("null", "NoneType"), ("42", "int"), ('"hello"', "str"), ("true", "bool")],
    )
    def test_non_object_json_is_rejected_by_type(self, content: str, actual: str) -> None:
        assert extract_structured_fields(content, ()) == (
            {},
            {"reason": "invalid_json_type", "expected": "object", "actual": actual},
        )


# ── reject_nonfinite_constant tests ──────────────────────────────


class TestRejectNonfiniteConstant:
    """Tests for reject_nonfinite_constant — parse_constant callback."""

    def test_nan_raises_value_error(self) -> None:
        """NaN should raise ValueError."""
        with pytest.raises(ValueError, match="NaN"):
            reject_nonfinite_constant("NaN")

    def test_infinity_raises_value_error(self) -> None:
        """Infinity should raise ValueError."""
        with pytest.raises(ValueError, match="Infinity"):
            reject_nonfinite_constant("Infinity")

    def test_negative_infinity_raises_value_error(self) -> None:
        """-Infinity should raise ValueError."""
        with pytest.raises(ValueError, match="-Infinity"):
            reject_nonfinite_constant("-Infinity")


# ── extract_structured_fields: json_parse_failed is value-free ──


class TestExtractStructuredFieldsParseFailure:
    """The json_parse_failed reason never carries the response text (C3 r3 F2).

    The response is external content that echoes the prompt, i.e. row data: it
    stays in the recorded call, never in the reason. The sentinel sits at the
    start, the middle and the end of each malformed body so a preview of any
    length or a tail would carry it.
    """

    _SENTINEL = "SNTL_LLM_RESPONSE_4417"

    @pytest.mark.parametrize(
        "content",
        [
            f"{_SENTINEL} is not json",
            f'{{"f": "{_SENTINEL}", "g": {_SENTINEL}}}',
            f'{{"f": "{_SENTINEL} unterminated',
            f'{{"f": NaN, "note": "{_SENTINEL}"}}',
            f'{{"note": "{_SENTINEL}", "f": 1,}}',
        ],
        ids=["bare_text", "bare_token", "unterminated_string", "nonfinite_constant", "trailing_comma"],
    )
    def test_reason_carries_no_response_text(self, content: str) -> None:
        fields = (OutputFieldConfig(suffix="f", type=OutputFieldType.STRING),)

        extracted, reason = extract_structured_fields(content, fields)

        assert extracted == {}
        assert reason is not None
        assert reason["reason"] == "json_parse_failed"
        assert reason["content_length"] == len(content)
        assert self._SENTINEL not in canonical_json(dict(reason))


# ── parse_field_value tests ──────────────────────────────────


class TestParseFieldValue:
    """Tests for parse_field_value — Tier 3 type enforcement on LLM output fields, into the bound row type."""

    def _field(self, type_: str, *, suffix: str = "f", values: list[str] | None = None) -> OutputFieldConfig:
        """Create an OutputFieldConfig for testing."""
        return OutputFieldConfig(suffix=suffix, type=OutputFieldType(type_), values=values)

    # -- STRING --

    def test_string_accepts_str(self) -> None:
        assert parse_field_value("hello", self._field("string")) == ("hello", None)

    def test_string_rejects_int(self) -> None:
        _, err = parse_field_value(42, self._field("string"))
        assert err is not None
        assert "expected string" in err

    def test_string_rejects_bool(self) -> None:
        _, err = parse_field_value(True, self._field("string"))
        assert err is not None
        assert "expected string" in err

    def test_string_rejects_none(self) -> None:
        _, err = parse_field_value(None, self._field("string"))
        assert err is not None

    # -- INTEGER --

    def test_integer_accepts_int(self) -> None:
        assert parse_field_value(42, self._field("integer")) == (42, None)

    @pytest.mark.parametrize("sign", [-1, 1])
    @pytest.mark.parametrize("conversion", [int, float])
    def test_integer_must_fit_canonical_output(self, sign: int, conversion: type[int] | type[float]) -> None:
        field = self._field("integer")
        boundary = sign * (2**53 - 1)
        value, error = parse_field_value(conversion(boundary), field)
        assert error is None and type(value) is int and value == boundary
        assert canonical_json(value) == str(boundary)
        outside = sign * 2**53
        with pytest.raises(ValueError):
            canonical_json(outside)
        value, error = parse_field_value(conversion(outside), field)
        assert value is None and error is not None
        assert str(outside) not in error

    def test_extracted_strings_must_be_valid_unicode(self) -> None:
        field = self._field("string", suffix="answer")
        assert extract_structured_fields(r'{"answer":"\ud83e\udd89"}', (field,)) == ({"answer": "🦉"}, None)
        values, failure = extract_structured_fields(r'{"answer":"\ud83e"}', (field,))
        assert values == {} and failure is not None and failure["reason"] == "field_type_mismatch"

    def test_integer_parses_an_integral_float_into_the_int_it_denotes(self) -> None:
        """JSON has one number type: ``5.0`` under ``integer`` is the int 5, exactly (bound type = int)."""
        parsed, err = parse_field_value(42.0, self._field("integer"))
        assert err is None
        assert parsed == 42 and type(parsed) is int

    def test_integer_keeps_an_int_an_int(self) -> None:
        parsed, err = parse_field_value(42, self._field("integer"))
        assert err is None
        assert type(parsed) is int

    def test_integer_rejects_bool(self) -> None:
        """bool is subclass of int — must be explicitly rejected."""
        _, err = parse_field_value(True, self._field("integer"))
        assert err is not None
        assert "boolean" in err

    def test_integer_rejects_string(self) -> None:
        _, err = parse_field_value("42", self._field("integer"))
        assert err is not None
        assert "expected integer" in err

    def test_integer_rejects_float_with_fraction(self) -> None:
        _, err = parse_field_value(3.14, self._field("integer"))
        assert err is not None

    def test_integer_rejects_nonfinite_float(self) -> None:
        _, err = parse_field_value(float("inf"), self._field("integer"))
        assert err is not None
        assert "non-finite" in err

    def test_integer_rejects_nan(self) -> None:
        _, err = parse_field_value(float("nan"), self._field("integer"))
        assert err is not None
        assert "non-finite" in err

    # -- NUMBER --

    def test_number_accepts_float(self) -> None:
        assert parse_field_value(3.14, self._field("number")) == (3.14, None)

    def test_number_parses_an_int_into_the_float_it_denotes(self) -> None:
        """``7`` under ``number`` is the float 7.0, exactly (bound type = float)."""
        parsed, err = parse_field_value(42, self._field("number"))
        assert err is None
        assert parsed == 42.0 and type(parsed) is float

    def test_number_keeps_a_float_a_float(self) -> None:
        parsed, err = parse_field_value(3.14, self._field("number"))
        assert err is None
        assert type(parsed) is float

    def test_number_rejects_an_int_outside_the_float_range(self) -> None:
        """A JSON integer too large for a float is a Tier-3 rejection, never an OverflowError escaping the parse."""
        parsed, err = parse_field_value(10**400, self._field("number"))
        assert parsed is None
        assert err is not None
        assert "outside the float range" in err

    def test_number_keeps_an_integral_float_a_float(self) -> None:
        """``5.0`` under ``number`` stays the float 5.0: only ``integer`` narrows an integral float."""
        parsed, err = parse_field_value(5.0, self._field("number"))
        assert err is None
        assert parsed == 5.0 and type(parsed) is float

    def test_number_rejects_bool(self) -> None:
        _, err = parse_field_value(False, self._field("number"))
        assert err is not None
        assert "boolean" in err

    def test_number_rejects_string(self) -> None:
        _, err = parse_field_value("3.14", self._field("number"))
        assert err is not None

    def test_number_rejects_nonfinite_float(self) -> None:
        _, err = parse_field_value(float("-inf"), self._field("number"))
        assert err is not None
        assert "non-finite" in err

    # -- BOOLEAN --

    def test_boolean_accepts_true(self) -> None:
        assert parse_field_value(True, self._field("boolean")) == (True, None)

    def test_boolean_accepts_false(self) -> None:
        assert parse_field_value(False, self._field("boolean")) == (False, None)

    def test_boolean_rejects_int(self) -> None:
        _, err = parse_field_value(1, self._field("boolean"))
        assert err is not None
        assert "expected boolean" in err

    def test_boolean_rejects_string(self) -> None:
        _, err = parse_field_value("true", self._field("boolean"))
        assert err is not None

    # -- ENUM --

    def test_enum_accepts_valid_value(self) -> None:
        assert parse_field_value("A", self._field("enum", values=["A", "B"])) == ("A", None)

    def test_enum_rejects_invalid_value(self) -> None:
        _, err = parse_field_value("SENTINEL_C", self._field("enum", values=["A", "B"]))
        assert err is not None
        assert "not in allowed values" in err
        # The rejected value is model output echoing row data: never in the text (C3).
        assert "SENTINEL_C" not in err

    def test_enum_rejects_non_string(self) -> None:
        _, err = parse_field_value(1, self._field("enum", values=["1", "2"]))
        assert err is not None
        assert "expected string (enum)" in err


# ── the binding and the parse agree for every type (operator ruling 2026-09-25) ──


_ACCEPTED_SPELLINGS: MappingProxyType[OutputFieldType, tuple[object, ...]] = MappingProxyType(
    {
        OutputFieldType.STRING: ("hello", ""),
        OutputFieldType.INTEGER: (0, 42, -7, 5.0, -3.0),
        OutputFieldType.NUMBER: (7, 0, 3.14, -2.5, 5.0),
        OutputFieldType.BOOLEAN: (True, False),
        OutputFieldType.ENUM: ("A", "B"),
    }
)


class TestOutputFieldTypeBinding:
    """Every accepted spelling of every ``OutputFieldType`` parses into exactly the row type the
    declaration binds it to: ``_OUTPUT_FIELD_TYPE_TO_SCHEMA`` (what ``created_output_fields``
    declares and the engine enforces, ADR-050) and ``parse_field_value`` (what reaches the row)
    cannot drift apart, because this test walks the enum."""

    def test_the_table_covers_every_output_field_type(self) -> None:
        from elspeth.plugins.transforms.llm import _OUTPUT_FIELD_TYPE_TO_SCHEMA

        assert set(_OUTPUT_FIELD_TYPE_TO_SCHEMA) == {member.value for member in OutputFieldType}
        assert set(_ACCEPTED_SPELLINGS) == set(OutputFieldType)

    @pytest.mark.parametrize("field_type", list(OutputFieldType), ids=lambda t: t.value)
    def test_every_accepted_value_parses_into_the_bound_row_type(self, field_type: OutputFieldType) -> None:
        from elspeth.contracts.schema import FieldDefinition
        from elspeth.contracts.schema_contract_factory import field_definition_python_type
        from elspeth.plugins.transforms.llm import _OUTPUT_FIELD_TYPE_TO_SCHEMA

        bound = field_definition_python_type(FieldDefinition("f", _OUTPUT_FIELD_TYPE_TO_SCHEMA[field_type.value]))
        values = ["A", "B"] if field_type is OutputFieldType.ENUM else None
        config = OutputFieldConfig(suffix="f", type=field_type, values=values)
        for value in _ACCEPTED_SPELLINGS[field_type]:
            parsed, err = parse_field_value(value, config)
            assert err is None, (value, err)
            assert type(parsed) is bound, (field_type, value, type(parsed), bound)
            assert parsed == value


def test_a_repeated_key_in_the_answer_is_refused_without_its_name() -> None:
    field = OutputFieldConfig(suffix="amount", type=OutputFieldType.INTEGER)
    fields, reason = extract_structured_fields('{"amount": 100, "amount": 5}', [field])
    assert fields == {} and reason is not None
    assert reason["reason"] == "json_parse_failed" and reason["error"] == "A JSON key appears twice in one object"
