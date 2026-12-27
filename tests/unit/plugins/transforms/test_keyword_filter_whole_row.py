"""``keyword_filter`` with ``fields: all``: every text in the row counts, also inside objects and lists."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.contracts.evidence_excerpt import MAX_EVIDENCE_BYTES
from elspeth.contracts.freeze import FrozenJsonArray
from elspeth.contracts.hashing import canonical_json
from elspeth.engine.executors.evidence_limit import require_bounded_evidence
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.keyword_filter import KeywordFilter
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context


def _scan(row: dict[str, Any], *patterns: str, fields: str | list[str] = "all") -> TransformResult:
    transform = KeywordFilter({"fields": fields, "blocked_patterns": list(patterns or ("secret",)), "schema": {"mode": "observed"}})
    return transform.process(make_pipeline_row(row), make_context())


def _warnings(result: TransformResult) -> list[str]:
    assert result.status == "success"
    assert result.success_reason is not None
    return result.success_reason.get("validation_warnings", [])


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({"answer": {"text": "a secret"}}, id="two_levels_deep"),
        pytest.param({"secret": 1}, id="only_as_a_key"),
        pytest.param([{"text": "clean"}, {"text": "a secret"}], id="list_of_objects"),
        pytest.param([[["a secret"]]], id="list_in_a_list"),
        pytest.param({"count": 3, "rows": [None, 1.5, {"note": "a secret"}]}, id="behind_values_without_text"),
        pytest.param({"clean": {}, "empty": [], "note": "a secret"}, id="behind_empty_containers"),
        pytest.param(MappingProxyType({"rows": FrozenJsonArray(({"text": "clean"}, "a secret"))}), id="frozen_object"),
        pytest.param(FrozenJsonArray((MappingProxyType({"secret": 1}),)), id="frozen_list"),
    ],
)
def test_text_inside_an_object_or_list_blocks_the_row(value: object) -> None:
    result = _scan({"title": "clean", "report": value})

    assert result.status == "error"
    assert result.reason == {
        "reason": "blocked_content",
        "field": "report",
        "matched_pattern": "secret",
        "match_length": 6,
        "message": "The match is in a key or text inside the object or list this field holds",
    }


def test_a_row_holds_its_objects_and_lists_frozen() -> None:
    """The form in which a run hands them to the filter."""
    row = make_pipeline_row({"report": {"rows": ["clean"]}})

    assert type(row["report"]) is MappingProxyType
    assert type(row["report"]["rows"]) is tuple


@pytest.mark.parametrize("value", [{"a": "sec", "b": "ret"}, ["sec", "ret"], {"sec": "ret"}, [["sec"], ["ret"]]])
def test_a_word_split_over_two_texts_is_no_match(value: object) -> None:
    assert _warnings(_scan({"report": value})) == []


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("width", [200, 10_000])
def test_a_match_bounds_the_field_label_without_changing_the_lookup(nested: bool, width: int) -> None:
    field = "x" * width
    pattern = "a" * 999 + "+"
    text = "a" * (MAX_EVIDENCE_BYTES + 1)
    result = _scan({field: {"note": text} if nested else text}, pattern)

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["field"] == (field if width == 200 else "<invalid-field>")
    assert result.reason["matched_pattern"] == pattern
    assert result.reason["match_length"] == len(text)
    assert len(canonical_json(result.reason).encode("utf-8")) <= MAX_EVIDENCE_BYTES


def test_a_match_in_a_plain_text_keeps_its_position() -> None:
    result = _scan({"report": {"text": "clean"}, "title": "a secret"})

    assert result.reason == {
        "reason": "blocked_content",
        "field": "title",
        "matched_pattern": "secret",
        "match_position": 2,
        "match_length": 6,
        "field_length": 8,
    }


@pytest.mark.parametrize("pattern", [r"one\s+two", r"one.two", r"(?s)one.*two", "onetwo"])
def test_no_pattern_matches_across_two_texts(pattern: str) -> None:
    assert _warnings(_scan({"report": {"a": "one", "b": "two"}, "list": ["one", "two"]}, pattern)) == []


@pytest.mark.parametrize("pattern", [r"^secret", r"secret$", r"\Asecret\Z"])
def test_an_anchor_holds_for_each_text(pattern: str) -> None:
    assert _scan({"report": ["clean", "secret", "clean"]}, pattern).status == "error"


@pytest.mark.parametrize("row", [{"title": "a secret"}, {"report": {"text": "a secret"}}, {"report": {"secret": 1}}])
def test_every_pattern_is_tried(row: dict[str, Any]) -> None:
    result = _scan(row, "absent", "secret")

    assert result.reason is not None
    assert (result.reason["reason"], result.reason["matched_pattern"]) == ("blocked_content", "secret")


def test_the_name_of_a_field_is_not_searched_and_a_key_inside_it_is() -> None:
    assert _warnings(_scan({"secret": "clean"})) == []
    assert _warnings(_scan({"secret": {"text": "clean"}})) == []
    assert _scan({"report": {"secret": "clean"}}).status == "error"
    description = KeywordFilter.config_model.model_fields["fields"].description
    assert description is not None
    assert "including the keys inside them. The names of the fields themselves are not searched." in description


@pytest.mark.parametrize("value", [{"a": 1, "b": [2.5, True, None, Decimal("1.5")]}, [1, 2], {}, [], {"text": "clean"}])
def test_a_scanned_object_or_list_brings_no_warning(value: object) -> None:
    result = _scan({"report": value})

    assert _warnings(result) == []
    assert result.row is not None
    assert result.row.to_dict() == {"report": value}


@pytest.mark.parametrize("value", [73, 7.3, True, None])
def test_a_value_without_text_is_named_at_the_top_level_and_not_inside(value: object) -> None:
    """Neither place is searched, as the option says; nearly every object holds such a value."""
    result = _scan({"count": value, "report": {"count": value, "list": [value]}}, "73|7.3|True|None|null")

    assert _warnings(result) == [f"field 'count' not scanned: its value is no text (actual_type={type(value).__name__})"]
    description = KeywordFilter.config_model.model_fields["fields"].description
    assert description is not None
    assert description.endswith("Numbers, true, false and null are not searched.")


def test_what_was_not_scanned_is_named_without_its_value() -> None:
    result = _scan({"count": 987654, "nothing": None, "report": {"text": "clean", "blob": b"987654"}})

    assert _warnings(result) == [
        "field 'count' not scanned: its value is no text (actual_type=int)",
        "field 'nothing' not scanned: its value is no text (actual_type=NoneType)",
        "field 'report' not scanned: a value inside it is no text (actual_type=bytes)",
    ]


def test_the_first_value_inside_that_was_not_scanned_is_the_one_named() -> None:
    result = _scan({"report": {"blob": b"x", "day": date(2026, 1, 2)}})

    assert _warnings(result) == ["field 'report' not scanned: a value inside it is no text (actual_type=bytes)"]


def test_the_warnings_of_a_wide_row_are_stored() -> None:
    row = {f"field_{number}": (number if number % 2 else {"blob": b"x"}) for number in range(15_000)}
    result = _scan(row)

    assert sum(map(len, _warnings(result))) > MAX_EVIDENCE_BYTES
    stored = require_bounded_evidence(result, producer="keyword_filter", input_rows=[make_pipeline_row(row)])
    assert stored.success_reason_json is not None


@pytest.mark.parametrize("fields", ["report", ["report"]])
def test_an_object_in_a_field_named_on_purpose_fails_its_row(fields: str | list[str]) -> None:
    result = _scan({"report": {"text": "clean"}}, fields=fields)

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "non_string_field"


def test_a_very_deep_record_is_read_to_its_end() -> None:
    from elspeth.plugins.transforms.safety_utils import value_text

    value: object = "a secret"
    for level in range(50_000):
        value = {"next": value} if level % 2 else [value]

    assert value_text(value).texts[-1] == "a secret"


def test_the_texts_come_in_the_order_of_the_record() -> None:
    from elspeth.plugins.transforms.safety_utils import value_text

    texts, nested, unread_type = value_text({"a": "1", "b": ["2", {"c": "3"}, 4], "d": None})

    assert texts == ("a", "1", "b", "2", "c", "3", "d")
    assert nested
    assert unread_type is None
