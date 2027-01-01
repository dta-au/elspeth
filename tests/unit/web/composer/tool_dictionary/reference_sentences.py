"""Every sentence of the expression reference, each with calls of the language that show it.

The sentences of the text and the keys of the table must be the same. A sentence that
is added or reworded is therefore red until it has a fact of its own.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

import pytest
from pydantic import ValidationError

from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.core.config import GateSettings
from elspeth.core.expression_parser import (
    _SAFE_BUILTINS,
    ExpressionEvaluationError,
    ExpressionParser,
    ExpressionSecurityError,
)
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.transforms.llm.result_checks import ResultCheck
from elspeth.plugins.transforms.type_coerce import TypeCoerce
from elspeth.plugins.transforms.value_transform import ValueTransform, ValueTransformConfig

type Fact = Callable[[], None]

_OBSERVED = {"schema": {"mode": "observed"}}


def _gives(expression: str, expected: Any, **row: Any) -> Fact:
    def fact() -> None:
        value = ExpressionParser(expression).evaluate(row)
        assert type(value) is type(expected) and value == expected, (expression, value)

    return fact


def _refuses(*expressions: str) -> Fact:
    """The language does not admit the expression at all."""

    def fact() -> None:
        for expression in expressions:
            with pytest.raises(ExpressionSecurityError):
                ExpressionParser(expression)

    return fact


def _fails(expression: str, kind: str | None = None, **row: Any) -> Fact:
    """The expression is admitted, and this row breaks it."""

    def fact() -> None:
        with pytest.raises(ExpressionEvaluationError) as error:
            ExpressionParser(expression).evaluate(row)
        assert kind is None or error.value.kind == kind, (expression, error.value.kind)

    return fact


def _target_type(expression: str, expected: str, **declared: Any) -> Fact:
    """The type that value_transform publishes for a target, given the types declared upstream."""

    def fact() -> None:
        transform = ValueTransform({**_OBSERVED, "operations": [{"target": "out", "expression": expression}]})
        transform.bind_upstream_input_types({name: FieldDefinition(name=name, field_type=kind) for name, kind in declared.items()})
        (field,) = transform.created_output_fields()
        assert (field.name, field.field_type) == ("out", expected), (expression, field)

    return fact


def _used_by_all_three() -> None:
    schema = SchemaConfig.from_dict({"mode": "observed"})

    def gate(expression: str) -> None:
        GateSettings(name="g", input="rows", condition=expression, routes={"true": "a", "false": "b"}, on_error="discard")

    def transform(expression: str) -> None:
        ValueTransformConfig(operations=[{"target": "out", "expression": expression}], schema_config=schema)

    def check(expression: str) -> None:
        ResultCheck(name="c", expression=expression)

    for use in (gate, transform, check):
        use("row['status'] == 'approved'")
        for refused in ("int(row['x']) > 1", "row.get('field', 1) > 0"):
            with pytest.raises(ValidationError):
                use(refused)


def _no_stored_set() -> None:
    schema = SchemaConfig.from_dict({"mode": "observed"})
    with pytest.raises(ValidationError, match="can produce a set"):
        ValueTransformConfig(operations=[{"target": "out", "expression": "{1, 2}"}], schema_config=schema)
    ValueTransformConfig(operations=[{"target": "out", "expression": "[1, 2]"}], schema_config=schema)


def _only_the_listed_functions() -> None:
    entries = (re.match(r"(\w+)\([\w, ]*\)  ", sentence) for sentence in SENTENCES)
    assert {entry.group(1) for entry in entries if entry is not None} == set(_SAFE_BUILTINS)
    _refuses("sum([1])", "min(1, 2)", "round(1.2)")()


def _conversion_declares_a_type() -> None:
    conversion = TypeCoerce({**_OBSERVED, "conversions": [{"field": "n", "to": "int"}]})
    assert {field.name: field.field_type for field in conversion.created_output_fields()} == {"n": "int"}


def _authored_output_keeps_its_type() -> None:
    config = {"schema": {"mode": "flexible", "fields": ["out: float"]}, "operations": [{"target": "out", "expression": "row['n']"}]}
    transform = ValueTransform(config)
    fields = transform._output_schema_config.fields if transform._output_schema_config is not None else None
    assert fields is not None and {field.name: field.field_type for field in fields} == {"out": "float"}


def _source_schema_converts() -> None:
    schema = SchemaConfig.from_dict({"mode": "fixed", "fields": ["x: int"]})
    assert create_schema_from_config(schema, "Source", allow_coercion=True).model_validate({"x": "2"}).model_dump() == {"x": 2}
    with pytest.raises(ValidationError):
        create_schema_from_config(schema, "Step", allow_coercion=False).model_validate({"x": "2"})


HEADINGS = (
    "Expression Syntax Reference",
    "Variables:",
    "Field access:",
    "Operators:",
    "Literals:",
    "Examples:",
    "Forbidden:",
)

SENTENCES: Mapping[str, tuple[Fact, ...]] = MappingProxyType(
    {
        "Applies to gate conditions, value_transform expressions and LLM result_checks.": (_used_by_all_three,),
        "row      - The current row as a dict. Access fields via row['field_name'].": (
            _gives("row['field_name']", 3, field_name=3),
            _refuses("row", "len(row)", "row == row"),
        ),
        "row['field_name']       Direct access (expression evaluation fails if missing)": (
            _gives("row['field_name']", None, field_name=None),
            _fails("row['field_name']", "missing_key"),
        ),
        "row.get('field_name')   Returns None if missing (NO default argument allowed)": (
            _gives("row.get('field_name')", None),
            _gives("row.get('field_name')", 0, field_name=0),
            _refuses("row.get('field_name', 0)"),
        ),
        "==, !=, <, >, <=, >=   Comparison": tuple(
            _gives(expression, expected)
            for expression, expected in (
                ("1 == 1", True),
                ("1 != 1", False),
                ("1 < 1", False),
                ("1 > 1", False),
                ("1 <= 1", True),
                ("1 >= 1", True),
                ("1 < 2", True),
                ("2 > 1", True),
            )
        ),
        "is, is not              Identity (None checks only, e.g. row.get('x') is not None)": (
            _gives("row.get('x') is not None", False),
            _gives("row.get('x') is None", True),
            _gives("row.get('x') is not None", True, x=0),
            _refuses("row['x'] is 1", "row['x'] is not True"),
        ),
        "and, or, not            Boolean logic": (
            _gives("True and False", False),
            _gives("True or False", True),
            _gives("not False", True),
        ),
        "in, not in              Membership test": (
            _gives("2 in [1, 2]", True),
            _gives("2 not in [1, 2]", False),
        ),
        "+, -, *, /, //, %       Arithmetic": (
            _gives("7 + 2", 9),
            _gives("7 - 2", 5),
            _gives("7 * 2", 14),
            _gives("7 / 2", 3.5),
            _gives("7 // 2", 3),
            _gives("7 % 2", 1),
            _refuses("7 ** 2"),
        ),
        "x if condition else y   Ternary conditional": (
            _gives("'x' if row['c'] else 'y'", "x", c=True),
            _gives("'x' if row['c'] else 'y'", "y", c=False),
        ),
        "Strings, numbers, and the constants True, False, None": (
            _gives("['a', 1, 1.5, -2, True, False, None]", ["a", 1, 1.5, -2, True, False, None]),
            _refuses("b'x'", "1j", "..."),
        ),
        "[..] lists, (..) tuples, {..} sets, {'k': v} dicts — consume sets inside expressions (e.g. membership or len); never store a set in a row value": (
            _gives("[1, 2]", [1, 2]),
            _gives("(1, 2)", (1, 2)),
            _gives("{'k': 1}", {"k": 1}),
            _gives("1 in {1, 2}", True),
            _gives("len({1, 2})", 2),
            _no_stored_set,
        ),
        "Built-in functions (only these are allowed):": (_only_the_listed_functions,),
        "len()       Length of a sequence or string": (
            _gives("len('ab')", 2),
            _gives("len(row['x'])", 3, x=[1, 2, 3]),
            _fails("len(1)"),
        ),
        "abs()       Absolute value of a number": (_gives("abs(-3)", 3), _gives("abs(-1.5)", 1.5), _fails("abs('3')")),
        "lower()     Lowercase a string, e.g. lower(row['name'])": (
            _gives("lower(row['name'])", "ab", name="AB"),
            _fails("lower(row['name'])", name=1),
        ),
        "upper()     Uppercase a string": (_gives("upper('ab')", "AB"), _fails("upper(1)")),
        "strip()     Trim whitespace (or given characters: strip(row['x'], 'z'))": (
            _gives("strip(row['x'])", "a", x=" \ta\n"),
            _gives("strip(row['x'], 'z')", "az a", x="zaz az"),
            _fails("strip(1)"),
        ),
        "casefold()  For comparing without case": (
            _gives("casefold('Straße') == casefold('STRASSE')", True),
            _gives("lower('Straße') == lower('STRASSE')", False),
            # Its result is no lowercase text. Some letters come out as capitals.
            _gives("casefold('\uab70')", "\u13a0"),
        ),
        "starts_with(value, prefix)  Exact case-sensitive leading prefix; exactly two strings, no offsets or tuple prefixes": (
            _gives("starts_with('Ab', 'A')", True),
            _gives("starts_with('Ab', 'a')", False),
            _gives("starts_with('Ab', 'b')", False),
            _refuses("starts_with('Ab')", "starts_with('Ab', 'A', 0)"),
            _fails("starts_with('Ab', ('A', 'B'))"),
            _fails("starts_with(1, '1')"),
        ),
        "word_count(value)  Whitespace-delimited token count of a string; punctuation within a token does not split it": (
            _gives("word_count('a b  c')", 3),
            _gives('word_count("it\'s a-b,c")', 2),
            _fails("word_count(1)"),
        ),
        "decimal_within(left, right, tolerance)  Inclusive absolute difference of numeric decimal spellings, no epsilon": (
            _gives("decimal_within(2.35, 2.30, 0.05)", True),
            _gives("decimal_within(2.30, 2.35, 0.05)", True),
            _gives("decimal_within(2.350000000000001, 2.30, 0.05)", False),
        ),
        "decimal_within requires finite int/float values (not bool or strings) and a nonnegative tolerance.": (
            _gives("decimal_within(1, 1.0, 0)", True),
            _fails("decimal_within(row['x'], 1, 1)", x=float("inf")),
            _fails("decimal_within(row['x'], 1, 1)", x=float("nan")),
            _fails("decimal_within(True, 1, 0)"),
            _fails("decimal_within('1', 1, 0)"),
            _fails("decimal_within(1, 1, -1)"),
        ),
        "It compares the values received; it does not recover source text or undo earlier binary-float arithmetic.": (
            _gives("decimal_within(0.1 + 0.2, 0.3, 0)", False),
            _gives("decimal_within(0.3, 0.3, 0)", True),
        ),
        "word_count scans the full string and temporarily splits on Python whitespace; empty/all-whitespace text gives zero.": (
            _gives("word_count(row['x'])", 3, x="a\u2003b\n" + " " * 100_000 + "c"),
            _gives("word_count('')", 0),
            _gives("word_count(row['x'])", 0, x=" \t\n\u2003"),
        ),
        "Helpers are function-call form only — row['x'].lower(), .startswith(), .split() and slices are rejected.": (
            _gives("lower(row['x'])", "a", x="A"),
            _refuses("row['x'].lower()", "row['x'].startswith('a')", "row['x'].split()", "row['x'][:1]", "row['x'][0:1]"),
        ),
        "int(), str(), float() and bool() are NOT available.": (_refuses("int('1')", "str(1)", "float(1)", "bool(1)"),),
        "Types come from upstream (source, conversions, authored outputs).": (
            _target_type("row['n']", "int", n="int"),
            _target_type("row['n']", "str", n="str"),
            _conversion_declares_a_type,
            _authored_output_keeps_its_type,
        ),
        "No field is cast, but text % x formats x, and True/False count as 1/0.": (
            _gives("row['n'] == 1", False, n="1"),
            _fails("row['n'] + 1", n="2"),
            _fails("row['n'] + 'a'", n=2),
            _gives("'%s' % row['n']", "7", n=7),
            _gives("'%d' % row['n']", "3", n=3.9),
            _gives("row['b'] + 1", 2, b=True),
            _gives("abs(row['b'])", 1, b=True),
            _gives("row['b'] == 0", True, b=False),
        ),
        "A stored value_transform result cannot be a set: use a list.": (_no_stored_set,),
        "Its target type is derived when the expression is provable over declared inputs; otherwise it is any.": (
            _target_type("row['n'] + 1", "int", n="int"),
            _target_type("row['n'] + 0.5", "float", n="int"),
            _target_type("row['n'] > 1", "bool", n="int"),
            _target_type("row['n']", "any"),
        ),
        "Nested subscript results may be any.": (_target_type("row['d']['k']", "any", d="any"),),
        "row['confidence'] >= 0.85": (
            _gives("row['confidence'] >= 0.85", True, confidence=0.85),
            _gives("row['confidence'] >= 0.85", False, confidence=0.849),
        ),
        "row['status'] == 'approved'": (
            _gives("row['status'] == 'approved'", True, status="approved"),
            _gives("row['status'] == 'approved'", False, status="Approved"),
        ),
        "row['category'] in ('A', 'B', 'C')": (
            _gives("row['category'] in ('A', 'B', 'C')", True, category="B"),
            _gives("row['category'] in ('A', 'B', 'C')", False, category="D"),
        ),
        "row.get('optional_field') is not None": (
            _gives("row.get('optional_field') is not None", True, optional_field=False),
            _gives("row.get('optional_field') is not None", False),
        ),
        "row['score'] > 0.5 and row['status'] != 'rejected'": (
            _gives("row['score'] > 0.5 and row['status'] != 'rejected'", True, score=0.6, status="ok"),
            _gives("row['score'] > 0.5 and row['status'] != 'rejected'", False, score=0.6, status="rejected"),
            _gives("row['score'] > 0.5 and row['status'] != 'rejected'", False, score=0.5, status="ok"),
        ),
        "len(row['name']) > 0": (
            _gives("len(row['name']) > 0", True, name="A"),
            _gives("len(row['name']) > 0", False, name=""),
        ),
        "row.get('field', default)   Default values fabricate data — use 'is not None' test": (
            _refuses("row.get('field', 1)", "row.get('field', None)"),
            _gives("row.get('field') is not None", False),
        ),
        "int(row['x'])               Type coercion — coerce at source schema instead": (_refuses("int(row['x'])"), _source_schema_converts),
        "row['x'] is row['y']        'is'/'is not' compare against None only": (
            _refuses("row['x'] is row['y']", "row['x'] is not row['y']"),
            _gives("row['x'] is None", True, x=None),
        ),
        "Imports, lambdas, comprehensions, attribute access (except row.get)": (
            _refuses("__import__('math')", "lambda: True", "[x for x in [1]]", "{x for x in [1]}", "{x: x for x in [1]}", "row.field"),
            _gives("row.get('field')", 1, field=1),
        ),
    }
)


def sentences(text: str) -> tuple[str, ...]:
    """An indented line is one entry. Lines at the margin are prose, which is split at each full stop."""
    found: list[str] = []
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        prose: list[str] = []
        for line in paragraph.splitlines():
            if set(line) == {"="}:
                found.extend(prose)
                prose = []
                continue
            if not line.startswith(" ") and not line.endswith(":"):
                prose.append(line)
                continue
            found.extend(_split(prose))
            prose = []
            found.append(line.strip())
        found.extend(_split(prose))
    return tuple(found)


def _split(prose: list[str]) -> list[str]:
    return re.split(r"(?<=\.)\s+(?=\w)", " ".join(prose)) if prose else []


def check_reference(text: str) -> None:
    """The text says what the table proves, no sentence more and none less, and every fact holds."""
    said = [sentence for sentence in sentences(text) if sentence not in HEADINGS]
    assert said == list(SENTENCES)
    for sentence, facts in SENTENCES.items():
        assert facts, sentence
        for fact in facts:
            fact()
