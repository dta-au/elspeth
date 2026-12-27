"""Trust-boundary honesty tests for the CSV/schema source-option helpers.

These bind the malformed-input invariants claimed by the ``@trust_boundary``
decorators on the CSV-source and schema option extractors in
``elspeth.web.composer.tools.generation``. The ``options`` / ``schema``
mappings arrive inside external / LLM-authored composer source options
(Tier-3, zero-trust). A malformed value must be rejected with ``ValueError``
(offensive validation at the boundary) and never silently coerced. The
companion ``enforce_trust_boundary_honesty`` gate requires each raising-shape
test to exist and to invoke the decorated function directly through
``source_param``.
"""

from __future__ import annotations

import pytest

from elspeth.web.composer.state import SourceSpec
from elspeth.web.composer.tools.generation import (
    _csv_source_columns,
    _csv_source_delimiter,
    _csv_source_encoding,
    _csv_source_skip_rows,
)


def test_csv_source_delimiter_rejects_non_string() -> None:
    with pytest.raises(ValueError, match="must be str when present"):
        _csv_source_delimiter(options={"delimiter": 9})


def test_csv_source_delimiter_rejects_multichar() -> None:
    with pytest.raises(ValueError, match="must be one character"):
        _csv_source_delimiter(options={"delimiter": ",,"})


def test_csv_source_skip_rows_rejects_non_int() -> None:
    with pytest.raises(ValueError, match="must be int when present"):
        _csv_source_skip_rows(options={"skip_rows": "3"})


def test_csv_source_skip_rows_rejects_negative() -> None:
    with pytest.raises(ValueError, match="must be non-negative"):
        _csv_source_skip_rows(options={"skip_rows": -1})


def test_csv_source_columns_rejects_non_sequence() -> None:
    with pytest.raises(ValueError, match="must be a list of strings"):
        _csv_source_columns(options={"columns": "a,b,c"})


def test_csv_source_columns_rejects_non_string_element() -> None:
    with pytest.raises(ValueError, match=r"columns\[1\] must be str"):
        _csv_source_columns(options={"columns": ["a", 2, "c"]})


def test_csv_source_encoding_rejects_non_string() -> None:
    source = SourceSpec(plugin="csv", on_success="output", options={"encoding": None}, on_validation_failure="discard")
    with pytest.raises(ValueError, match="CSV source encoding must be a string"):
        _csv_source_encoding(source=source)


def test_csv_source_encoding_keeps_text_and_defaults_only_when_absent() -> None:
    for options, expected in (({}, "utf-8"), ({"encoding": "cp1252"}, "cp1252"), ({"encoding": ""}, "")):
        source = SourceSpec(plugin="csv", on_success="output", options=options, on_validation_failure="discard")
        assert _csv_source_encoding(source=source) == expected
