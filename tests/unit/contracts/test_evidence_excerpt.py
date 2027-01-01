"""Bounded, scrubbed evidence for text, field names, types and counts."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from uuid import UUID

import pytest

from elspeth.contracts import evidence_excerpt
from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.evidence_excerpt import evidence_field, evidence_type, evidence_type_name, excerpt_text
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_payload_for_audit, scrub_text_for_audit


@pytest.mark.parametrize("size", [0, 199, 200])
@pytest.mark.parametrize("character", ["a", "😀", "\x00"])
def test_text_up_to_200_characters_is_kept_whole(character: str, size: int) -> None:
    assert excerpt_text(character * size) == character * size


@pytest.mark.parametrize("size", [201, 60_000])
@pytest.mark.parametrize("character", ["a", "😀", "\x00"])
def test_a_cut_text_says_so_and_how_long_it_was(character: str, size: int) -> None:
    result = excerpt_text(character * size)
    assert result == character * 160 + f"… (cut from {size} characters)"
    assert len(result) <= 200
    assert excerpt_text(result) == result


def test_excerpt_scrubs_before_slicing_through_a_credential() -> None:
    text = "a" * 191 + " sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20
    assert scrub_text_for_audit(text[:200]) == text[:200]
    assert scrub_text_for_audit(text) == REDACTED_SECRET_TEXT
    assert excerpt_text(text) == REDACTED_SECRET_TEXT


def test_excerpt_rechecks_new_token_boundary_at_cut() -> None:
    text = " " * 121 + "AIza" + "a" * 35 + "a" + " " * 50
    assert scrub_text_for_audit(text) == text
    assert scrub_text_for_audit(text[:160]) == REDACTED_SECRET_TEXT
    assert excerpt_text(text) == REDACTED_SECRET_TEXT


def test_excerpt_withholds_unscannable_text() -> None:
    limit = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes
    assert excerpt_text("😀" * (limit // 4)) == "😀" * 160 + f"… (cut from {limit // 4} characters)"
    assert excerpt_text("😀" * (limit // 4 + 1)) == REDACTED_SECRET_TEXT
    assert excerpt_text("a" * (limit + 1)) == REDACTED_SECRET_TEXT


@pytest.mark.parametrize("text", ["\ud800" * 100, "x" * 200 + "\udfff"])
def test_invalid_unicode_has_no_partial_excerpt(text: str) -> None:
    assert excerpt_text(text) == "<invalid-text>"


@pytest.mark.parametrize("field", ["", "   ", "a\nb", "x" * 201, "a\ud800"])
def test_invalid_field_is_not_a_truncated_field_identity(field: str) -> None:
    assert evidence_field(field) == "<invalid-field>"


def test_credential_in_field_is_scrubbed() -> None:
    assert evidence_field("Authorization: Bearer " + "o" * 24) == REDACTED_SECRET_TEXT


@pytest.mark.parametrize(
    ("value", "label"),
    [
        (None, "NoneType"),
        (True, "bool"),
        (2**90, "int"),
        (float("inf"), "float"),
        (["secret"], "list"),
        ("\ud800", "str"),
        (datetime(2026, 1, 1, tzinfo=UTC), "datetime"),
        (date(2026, 1, 1), "date"),
        (time(1, 2), "time"),
        (UUID(int=1), "UUID"),
        (NotImplemented, "other"),
    ],
)
def test_only_the_type_survives(value: object, label: str) -> None:
    assert evidence_type(value) == label
    assert evidence_type_name(label) == label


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
    assert evidence_field(value) == "<invalid-field>"
    assert evidence_type(value) == "other"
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
    fields = (
        "score",
        "sk-" + "o" * 20 + "T3Bl" + "bkFJ" + "O" * 20,
        "Authorization: Bearer " + "o" * 24,
        "\ud800",
        "a" * 201,
    )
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
