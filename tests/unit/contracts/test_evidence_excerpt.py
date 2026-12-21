"""Canonical, scrubbed evidence for a single text excerpt or wrong-typed value."""

from __future__ import annotations

from datetime import datetime

import pytest

from elspeth.contracts import evidence_excerpt
from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.evidence_excerpt import MAX_EXCERPT_BYTES, describe_value, excerpt_text
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_payload_for_audit, scrub_text_for_audit


@pytest.mark.parametrize("size", [0, 199, 200, 201])
@pytest.mark.parametrize("character", ["a", "😀", "\x00"])
def test_excerpt_preserves_first_200_characters_within_canonical_budget(character: str, size: int) -> None:
    text = character * size
    result = excerpt_text(text)
    assert result == text[:200]
    assert len(canonical_json(result).encode()) <= MAX_EXCERPT_BYTES
    if character == "\x00" and size >= 200:
        assert len(canonical_json(result).encode()) == MAX_EXCERPT_BYTES == 1202


def test_excerpt_scrubs_before_slicing_through_a_credential() -> None:
    text = "a" * 191 + " sk-" + "a" * 32
    assert scrub_text_for_audit(text[:200]) == text[:200]
    assert scrub_text_for_audit(text) == REDACTED_SECRET_TEXT
    assert excerpt_text(text) == REDACTED_SECRET_TEXT


def test_excerpt_rechecks_new_token_boundary_at_cut() -> None:
    text = " " * 112 + "a" * 86 + "==a"
    assert scrub_text_for_audit(text) == text
    assert scrub_text_for_audit(text[:200]) == REDACTED_SECRET_TEXT
    assert excerpt_text(text) == REDACTED_SECRET_TEXT


def test_excerpt_withholds_unscannable_text() -> None:
    limit = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes
    assert excerpt_text("😀" * (limit // 4)) == "😀" * 200
    assert excerpt_text("😀" * (limit // 4 + 1)) == REDACTED_SECRET_TEXT
    assert excerpt_text("a" * (limit + 1)) == REDACTED_SECRET_TEXT


@pytest.mark.parametrize("text", ["\ud800" * 100, "x" * 200 + "\udfff"])
def test_invalid_unicode_has_no_partial_excerpt(text: str) -> None:
    assert excerpt_text(text) == "<invalid-text>"


@pytest.mark.parametrize("field", ["", "   ", "a\nb", "x" * 201, "a\ud800"])
def test_invalid_field_is_not_a_truncated_field_identity(field: str) -> None:
    assert describe_value(field, str, {})["field"] == "<invalid-field>"


def test_credential_in_field_is_scrubbed() -> None:
    assert describe_value("Authorization: Bearer opaque-token", str, {})["field"] == REDACTED_SECRET_TEXT


@pytest.mark.parametrize("index", [None, 0, 2**53 - 1])
def test_description_is_shallow_and_canonical(index: int | None) -> None:
    field = "😀" * 200
    value = {"\udfff": [float("nan"), 2**53]}
    description = describe_value(field, datetime, value, index)
    assert description == {"field": field, "expected": "datetime", "found_type": "dict", "row_index": index}
    assert len(canonical_json(description).encode()) < 1400
    assert scrub_payload_for_audit(description) == description


@pytest.mark.parametrize("index", [-1, 2**53, True, 1.0, float("nan"), float("inf"), "1"])
def test_invalid_internal_index_refused(index: object) -> None:
    with pytest.raises(ValueError, match="row_index"):
        describe_value("score", int, "", index)


@pytest.mark.parametrize(
    ("value", "label"),
    [(None, "NoneType"), (True, "bool"), (2**90, "int"), (float("inf"), "float"), (["secret"], "list"), ("\ud800", "str")],
)
def test_only_the_type_survives(value: object, label: str) -> None:
    assert describe_value("score", int, value) == {"field": "score", "expected": "int", "found_type": label, "row_index": None}


def test_untrusted_types_and_text_subclasses_cannot_run_code() -> None:
    class Meta(type):
        def __hash__(self):
            raise AssertionError

        def __eq__(self, other):
            raise AssertionError

        def __getattribute__(self, name):
            raise AssertionError

    class External(str, metaclass=Meta):
        def __getattribute__(self, name):
            raise AssertionError

        def __getitem__(self, key):
            raise AssertionError

        def __repr__(self):
            raise AssertionError

    value = External("private")
    assert describe_value(value, External, value) == {
        "field": "<invalid-field>",
        "expected": "other",
        "found_type": "other",
        "row_index": None,
    }
    with pytest.raises(TypeError, match="str"):
        excerpt_text(value)


@pytest.mark.parametrize("value", [0, 1, 2**53 - 1])
def test_exact_canonical_indices_and_counts(value: int) -> None:
    assert evidence_excerpt.evidence_count(value) is value
    assert evidence_excerpt.evidence_index(value) is value


@pytest.mark.parametrize("value", [None, False, -1, 2**53, 1.0, float("inf"), float("nan"), "1"])
def test_indices_and_counts_do_not_coerce_or_clip(value: object) -> None:
    with pytest.raises(ValueError, match="count"):
        evidence_excerpt.evidence_count(value)
    with pytest.raises(ValueError, match="index"):
        evidence_excerpt.evidence_index(value)


def test_builder_refuses_subclasses_before_dispatch() -> None:
    class ExternalList(list[str]):
        def __len__(self):
            raise AssertionError

        def __iter__(self):
            raise AssertionError

    class ExternalInt(int):
        def __lt__(self, other):
            raise AssertionError

    with pytest.raises(TypeError, match="list or tuple"):
        evidence_excerpt.evidence_fields(ExternalList())
    with pytest.raises(ValueError, match="count"):
        evidence_excerpt.evidence_count(ExternalInt(1))


@pytest.mark.parametrize("count", [0, 512, 513, 4097])
def test_field_samples_count_every_label_without_changing_input(count: int) -> None:
    fields = [f"name_{i}" for i in range(count)]
    before = fields.copy()
    sample = evidence_excerpt.evidence_fields(fields)
    assert sample == {"fields": before[:512], "fields_count": count, "fields_omitted": max(0, count - 512)}
    assert fields == before and sample["fields"] is not fields
    assert scrub_payload_for_audit(sample) == sample


def test_field_samples_preserve_redaction_collisions_and_positions() -> None:
    fields = ("score", "client_secret=opaque", "Authorization: Bearer opaque-token", "\ud800", "a" * 201)
    assert evidence_excerpt.evidence_field(fields[1]) == REDACTED_SECRET_TEXT
    assert evidence_excerpt.evidence_fields(fields) == {
        "fields": ["score", REDACTED_SECRET_TEXT, REDACTED_SECRET_TEXT, "<invalid-field>", "<invalid-field>"],
        "fields_count": 5,
        "fields_omitted": 0,
    }


def test_field_sample_counts_entire_canonical_envelope_at_exact_byte_cut() -> None:
    limit = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes
    prefix = ["😀" * 200] * 326
    envelope = {"fields": [*prefix, ""], "fields_count": 328, "fields_omitted": 1}
    remaining = limit - len(canonical_json(envelope).encode())
    field = "😀" * (remaining // 4) + "a" * (remaining % 4)
    assert 0 < len(field) < 200
    exact = evidence_excerpt.evidence_fields([*prefix, field, "x"])
    assert len(canonical_json(exact).encode()) == limit
    assert exact == {"fields": [*prefix, field], "fields_count": 328, "fields_omitted": 1}
    over = evidence_excerpt.evidence_fields([*prefix, field + "a", "x"])
    assert over == {"fields": prefix, "fields_count": 328, "fields_omitted": 2}
