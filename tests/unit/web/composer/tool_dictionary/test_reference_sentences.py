"""The table of the reference's sentences notices a changed text and a changed language."""

from __future__ import annotations

from collections.abc import Callable
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.core import expression_parser
from elspeth.web.composer.tools import get_expression_grammar
from tests.unit.web.composer.tool_dictionary.reference_sentences import HEADINGS, SENTENCES, check_reference, sentences


def test_every_sentence_of_the_reference_is_shown_by_the_language() -> None:
    check_reference(get_expression_grammar())


def test_every_line_of_the_text_is_an_entry_or_a_heading() -> None:
    text = get_expression_grammar()
    title, underline, rest = text.split("\n", 2)
    assert set(underline) == {"="}
    assert " ".join(sentences(text)).split() == f"{title}\n{rest}".split()
    assert set(HEADINGS) <= set(sentences(text)) and not set(HEADINGS) & set(SENTENCES)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Nested subscript results may be any.", "Nested subscript results may be any. Dates compare as dates."),
        ("Nested subscript results may be any.\n", ""),
        ("  len(row['name']) > 0\n", "  len(row['name']) > 0\n  round(row['score']) > 0\n"),
        ("Inclusive absolute difference", "Exclusive absolute difference"),
        ("gives zero", "gives one"),
    ],
    ids=["added", "removed", "added-example", "reworded-entry", "reworded-prose"],
)
def test_a_changed_text_needs_a_changed_table(before: str, after: str) -> None:
    text = get_expression_grammar()
    assert text.count(before) == 1
    with pytest.raises(AssertionError):
        check_reference(text.replace(before, after))


def _with_epsilon(left: Any, right: Any, tolerance: Any) -> bool:
    return bool(abs(left - right) <= tolerance + 1e-9)


@pytest.mark.parametrize(
    ("name", "function"),
    [
        ("decimal_within", _with_epsilon),
        ("casefold", str.lower),
        ("word_count", lambda value: len(value.split(" "))),
        ("starts_with", lambda value, prefix: value.startswith(prefix)),
        ("round", round),
    ],
    ids=["epsilon", "plain-lowercase", "one-space", "tuple-prefix", "one-function-more"],
)
def test_a_changed_language_makes_the_text_false(monkeypatch: pytest.MonkeyPatch, name: str, function: Callable[..., Any]) -> None:
    changed = MappingProxyType({**expression_parser._SAFE_BUILTINS, name: function})
    monkeypatch.setattr(expression_parser, "_SAFE_BUILTINS", changed)
    monkeypatch.setattr("tests.unit.web.composer.tool_dictionary.reference_sentences._SAFE_BUILTINS", changed)
    with pytest.raises((AssertionError, pytest.fail.Exception)):
        check_reference(get_expression_grammar())
