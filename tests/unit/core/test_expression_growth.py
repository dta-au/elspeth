"""A value that an expression makes has a bounded length, and the bound is known before the value is made.

Every test sets a small limit, so none makes a large value.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Any, NamedTuple
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core import expression_growth, expression_parser
from elspeth.core.expression_growth import GrowthBudget
from elspeth.core.expression_parser import ExpressionEvaluationError, ExpressionParser
from elspeth.testing import make_pipeline_row

LIMIT = 1_000
LONG = "t" * 5_000


@pytest.fixture(autouse=True)
def _small_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expression_growth, "MAX_GROWTH", LIMIT)


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every value that an operator made."""
    values: list[Any] = []

    def recording(operation: Any) -> Any:
        def run(left: Any, right: Any) -> Any:
            values.append(operation(left, right))
            return values[-1]

        return run

    monkeypatch.setattr(
        expression_parser, "_BINARY_OPS", MappingProxyType({op: recording(run) for op, run in expression_parser._BINARY_OPS.items()})
    )
    return values


def _refused(expression: str, row: dict[str, Any] | PipelineRow) -> str:
    with pytest.raises(ExpressionEvaluationError) as caught:
        ExpressionParser(expression).evaluate(row)
    assert caught.value.kind == "result_too_large"
    return str(caught.value)


def _holds_itself() -> list[Any]:
    value: list[Any] = []
    value.append(value)
    return value


@pytest.mark.parametrize(
    ("expression", "row"),
    [
        pytest.param("row['t'] * 1002", {"t": "a"}, id="text repeated"),
        pytest.param("1002 * row['t']", {"t": "a"}, id="number first"),
        pytest.param("'ab' * row['n']", {"n": 502}, id="number from the row"),
        pytest.param("row['t'] * 1002", {"t": b"a"}, id="bytes repeated"),
        pytest.param("row['l'] * 1002", {"l": [1]}, id="list repeated"),
        pytest.param("(row['a'],) * 1002", {"a": 1}, id="tuple repeated"),
        pytest.param("row['l'] * 3", {"l": [["x" * 600]]}, id="nested content repeated"),
        pytest.param("row['l'] * 3", {"l": [{"k": "x" * 600}]}, id="mapping content repeated"),
        pytest.param("'%2000d' % row['n']", {"n": 1}, id="width"),
        pytest.param("'%.2000d' % row['n']", {"n": 1}, id="precision of a whole number"),
        pytest.param("'%.2000f' % row['n']", {"n": 1.5}, id="precision of a float"),
        pytest.param("'%*d' % (row['w'], 1)", {"w": 2_000}, id="width from the row"),
        pytest.param("'%*d' % (row['w'], 1)", {"w": -2_000}, id="width to the left"),
        pytest.param("'%.*f' % (row['w'], 1.5)", {"w": 2_000}, id="precision from the row"),
        pytest.param("'%%%2000s' % row['t']", {"t": "a"}, id="after a percent sign"),
        pytest.param("'%.9999999999999s' % row['t']", {"t": "a"}, id="precision of many digits"),
        pytest.param("'%0009999999999999d' % row['n']", {"n": 1}, id="width of many digits after zeros"),
        pytest.param("row['f'] % {'t': row['t']}", {"f": "%(t)s" * 5, "t": "x" * 300}, id="one name often"),
        pytest.param("row['f'] % {'a(b)c': row['t']}", {"f": "%(a(b)c)s" * 5, "t": "x" * 300}, id="name with parentheses"),
        pytest.param("row['f'] % row['m']", {"f": "%(t)s" * 5, "m": {"t": "x" * 300}}, id="values from the row"),
        pytest.param("'%s' % row['l']", {"l": [1] * 600}, id="list written"),
        pytest.param("'%s' % row['l']", {"l": {"k": [None] * 600}}, id="mapping written"),
        pytest.param("'%s' % row['l']", {"l": _holds_itself()}, id="written list that holds itself"),
        pytest.param("[row['l'], row['l']]", {"l": _holds_itself()}, id="joined list that holds itself"),
        pytest.param("'%d' % row['n']", {"n": Decimal("1E+1500")}, id="whole number of a decimal"),
        pytest.param("'%d' % row['n']", {"n": -(10**1_100)}, id="long whole number"),
        pytest.param("'%s' % row['l']", {"l": [10**1_100]}, id="long whole number in a list"),
        pytest.param("'%r' % row['t']", {"t": "\n" * 1_500}, id="escaped text"),
        pytest.param("'%s' % row['b']", {"b": b"\x00" * 400}, id="escaped bytes"),
        pytest.param("'%s' % row['b']", {"b": b"\xe9" * 400}, id="bytes above 127"),
        pytest.param("'%s' % row['b']", {"b": bytearray(b"'" * 1_100)}, id="quotes in a bytearray"),
        pytest.param("row['l'] * 3", {"l": [b"x" * 600]}, id="bytes in a list repeated"),
        pytest.param("'%s' % row['m']", {"m": {chr(256 + n): 1 for n in range(220)}}, id="signs around the pairs of a mapping"),
        pytest.param("'%a' % row['t']", {"t": "\u00e9" * 600}, id="text written in ASCII"),
        pytest.param("'%s' % row['l']", {"l": [MappingProxyType({})] * 70}, id="names of the containers"),
        pytest.param("row['f'] % row['t']", {"f": "%s" + "x" * 1_500, "t": "t" * 1_500}, id="long text after the piece"),
        pytest.param("row['f'] % row['t']", {"f": "x" * 1_500 + "%s", "t": "t" * 1_500}, id="long text before the piece"),
        pytest.param("row['a'] + row['b']", {"a": LONG, "b": LONG}, id="two long texts"),
        pytest.param("row['a'] + row['b']", {"a": [1] * 1_001, "b": [1] * 1_001}, id="two long lists"),
        pytest.param("[row['a'], row['a']]", {"a": LONG}, id="list of two"),
        pytest.param("(row['a'], row['a'])", {"a": LONG}, id="tuple of two"),
        pytest.param("'%s%s' % (row['a'], row['a'])", {"a": LONG}, id="two written texts"),
        pytest.param("'%s' % ([row['a'], row['a']],)", {"a": LONG}, id="list of two inside the arguments"),
        pytest.param("{row['a'], row['b']}", {"a": LONG, "b": LONG + "b"}, id="set of two"),
        pytest.param("{'a': row['a'], 'b': row['a']}", {"a": LONG}, id="mapping of two"),
        pytest.param("{row['a']: row['a']}", {"a": LONG}, id="key and value"),
    ],
)
def test_a_value_that_grows_too_much_is_refused_before_it_is_made(made: list[Any], expression: str, row: dict[str, Any]) -> None:
    message = _refused(expression, row)

    assert "would be more than 1,000 characters or items longer than the longest value it is made from" in message
    assert made == []


@pytest.mark.parametrize(
    "expression",
    ["row['t'] * 500 * 500", "row['t'] * 900 + row['t'] * 900", "[row['t'] * 900, row['t'] * 900]", "('%900s' % 1) + ('%900s' % 1)"],
)
def test_one_evaluation_has_one_budget(made: list[Any], expression: str) -> None:
    _refused(expression, {"t": "a"})
    assert all(len(value) <= LIMIT for value in made)


def test_a_value_that_shrinks_gives_no_budget_back() -> None:
    _refused("row['t'] * -4000 + row['a'] * 1500", {"t": LONG, "a": "a"})


def test_quotes_are_counted_across_the_pieces_of_a_long_text(monkeypatch: pytest.MonkeyPatch, made: list[Any]) -> None:
    # The written form escapes every single quote because the last character is a double one.
    monkeypatch.setattr(expression_growth, "_TEXT_PIECE", 100)
    _refused("'%r' % row['t']", {"t": "'" * 1_500 + '"'})
    assert made == []
    # Without a double quote it escapes none, and a piece with both kinds counts them once.
    assert ExpressionParser("'%r' % row['t']").evaluate({"t": "'" * 1_500}) == '"' + "'" * 1_500 + '"'
    mixed = "'\"" * 900
    assert ExpressionParser("'%r' % row['t']").evaluate({"t": mixed}) == repr(mixed)


class _Watched(list[Any]):
    """A list that fails the test when a walk goes on after the answer is certain."""

    def __iter__(self) -> Iterator[Any]:
        for position, item in enumerate(super().__iter__()):
            assert position < 1_100, "the walk went on"
            yield item


@pytest.mark.parametrize("expression", ["'%s' % row['l']", "[row['l'], row['l']]", "row['l'] * 2"])
def test_a_walk_stops_as_soon_as_the_answer_is_certain(expression: str) -> None:
    _refused(expression, {"l": _Watched([1] * 5_000)})


@pytest.mark.parametrize("expression", ["row['l'] + row['s']", "row['s'] + row['l']", "[row['l'], row['s']]"])
def test_joining_a_short_list_does_not_walk_the_long_one(expression: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expression_growth, "MAX_GROWTH", 100_000)
    ExpressionParser(expression).evaluate({"l": _Watched([1] * 5_000), "s": [2]})


def test_writing_a_list_of_texts_stops_as_soon_as_the_answer_is_certain(monkeypatch: pytest.MonkeyPatch, made: list[Any]) -> None:
    monkeypatch.setattr(expression_growth, "MAX_GROWTH", 100_000)
    with pytest.raises(ExpressionEvaluationError, match="more than 100,000 characters"):
        ExpressionParser("'%s' % row['l']").evaluate({"l": _Watched(["\n" * 200] * 5_000)})
    assert made == []


def test_two_long_lists_are_walked_until_the_answer_is_certain(monkeypatch: pytest.MonkeyPatch, made: list[Any]) -> None:
    monkeypatch.setattr(expression_growth, "MAX_GROWTH", 20_000)
    row = {"a": [1] * 15_000, "b": [1] * 15_000, "c": [1] * 25_000}
    assert len(ExpressionParser("row['a'] + row['b']").evaluate(row)) == 30_000
    made.clear()
    with pytest.raises(ExpressionEvaluationError, match="more than 20,000 characters"):
        ExpressionParser("row['c'] + row['c']").evaluate(row)
    with pytest.raises(ExpressionEvaluationError, match="more than 20,000 characters"):
        ExpressionParser("[row['a'], row['b'], row['a']]").evaluate(row)
    assert made == []


def test_every_evaluation_starts_with_a_full_budget() -> None:
    parser = ExpressionParser("row['t'] * 900")
    assert [len(parser.evaluate({"t": "a"})) for _ in range(3)] == [900] * 3


@pytest.mark.parametrize("expression", ["row['x'] + row['x']", "[row['x'], row['x']]"])
def test_a_value_carried_from_step_to_step_stops_growing(expression: str) -> None:
    parser = ExpressionParser(expression)
    value: Any = "ab"
    with pytest.raises(ExpressionEvaluationError, match=r"more than 1,000 characters"):
        for _ in range(12):
            value = parser.evaluate({"x": value})


def test_a_product_has_at_most_4300_digits(made: list[Any]) -> None:
    square = ExpressionParser("row['x'] * row['x']")
    assert square.evaluate({"x": 10**2_149}) == 10**4_298
    made.clear()
    assert "more than 4,300 digits" in _refused("row['x'] * row['x']", {"x": 10**2_151})
    assert made == []


@pytest.mark.parametrize(
    ("left", "right", "allowed"),
    [
        pytest.param(3 * 10**4_299, 2, True, id="six and zeros"),
        pytest.param(-3 * 10**4_299, 2, True, id="minus six and zeros"),
        pytest.param(10**4_299, 9, True, id="nine and zeros"),
        pytest.param(10**4_299, 10, False, id="ten and zeros"),
        pytest.param(-(10**4_299), 10, False, id="minus ten and zeros"),
        pytest.param(10**2_150, 10**2_150 - 1, True, id="one below"),
        pytest.param(10**2_150, 10**2_150, False, id="the first too long"),
    ],
)
def test_the_last_digit_decides(left: int, right: int, allowed: bool) -> None:
    product = ExpressionParser("row['l'] * row['r']")
    for pair in ({"l": left, "r": right}, {"l": right, "r": left}):
        if allowed:
            assert product.evaluate(pair) == left * right
        else:
            assert "more than 4,300 digits" in _refused("row['l'] * row['r']", pair)


@pytest.mark.parametrize("factor", [-1, 0, 1, True])
def test_a_product_that_adds_no_digits_is_free(factor: int) -> None:
    assert ExpressionParser("row['x'] * row['f']").evaluate({"x": 10**5_000, "f": factor}) == 10**5_000 * factor


@pytest.mark.parametrize("value", [object(), complex(1, 2)])
@pytest.mark.parametrize("template", ["%s", "%d"])
def test_a_value_of_unknown_length_is_not_written(made: list[Any], value: Any, template: str) -> None:
    assert "has a length that is not known before it is made" in _refused("row['f'] % row['v']", {"f": template, "v": value})
    assert made == []


def test_a_template_of_bytes_is_not_used(made: list[Any]) -> None:
    assert "not known" in _refused("row['f'] % row['v']", {"f": b"%d", "v": 1})
    assert made == []


def test_the_message_names_neither_a_value_nor_its_size() -> None:
    message = _refused("row['t'] * row['n']", {"t": "secret", "n": 123_456})
    assert "secret" not in message and "123" not in message and "740" not in message


@pytest.mark.parametrize(
    ("expression", "row", "expected"),
    [
        ("row['t']", {"t": LONG}, LONG),
        ("lower(row['t'])", {"t": LONG}, LONG),
        ("'Title: %s' % row['t']", {"t": LONG}, "Title: " + LONG),
        ("'Title: ' + row['t'] + '.'", {"t": LONG}, "Title: " + LONG + "."),
        ("row['t'] + row['t']", {"t": "a" * 500}, "a" * 1_000),
        ("[row['t'], 1, None]", {"t": LONG}, [LONG, 1, None]),
        ("[row['t']]", {"t": LONG}, [LONG]),
        ("[row['t'], row['n']]", {"t": LONG, "n": 1}, [LONG, 1]),
        ("{'t': row['t']}", {"t": LONG}, {"t": LONG}),
        ("row['t'] * 1", {"t": LONG}, LONG),
        ("row['t'] * -4000", {"t": LONG}, ""),
        ("row['t'] * 4000", {"t": ""}, ""),
        ("row['l'] * 4000", {"l": []}, []),
        ("row['t'] * 1001", {"t": "a"}, "a" * 1_001),
        ("'%.1s%.1s' % (row['t'], row['t'])", {"t": LONG}, "tt"),
        ("'%s%s' % (row['t'], row['t'])", {"t": "t" * 900}, "t" * 1_800),
        ("row['l'] * 1001", {"l": [1]}, [1] * 1_001),
        ("(row['n'],) * 1001", {"n": 1}, (1,) * 1_001),
        ("'%s' % row['l']", {"l": [0] * 300}, str([0] * 300)),
        ("'%s' % row['l']", {"l": [1.0] * 190}, str([1.0] * 190)),
        ("'%s' % row['l']", {"l": [None] * 190}, str([None] * 190)),
        ("'%s' % row['b']", {"b": b"x" * 5_000}, str(b"x" * 5_000)),
        ("'%s' % row['l']", {"l": [b"x" * 5_000]}, str([b"x" * 5_000])),
        ("'%s' % row['b']", {"b": b"'" * 5_000}, str(b"'" * 5_000)),
        ("'%s' % row['b']", {"b": bytearray(b"'\"" * 900)}, str(bytearray(b"'\"" * 900))),
        ("'%.0000000000001s' % row['t']", {"t": "ab"}, "a"),
        ("'%.*f' % (row['n'], 1.0)", {"n": -5_000}, "1"),
        ("'%d' % row['u']", {"u": UUID(int=7)}, "7"),
        ("len({row['t'], row['u']})", {"t": LONG, "u": LONG}, 1),
        ("{row['k']: row['t'], row['l']: row['u']}", {"k": "a", "l": "a", "t": LONG, "u": LONG}, {"a": LONG}),
        ("'-' * 40", {}, "-" * 40),
        ("'%05d|%-8s|%.2f|%x|%c|%%' % (42, 'ab', 1.5, 255, 'z')", {}, "00042|ab      |1.50|ff|z|%"),
        ("'%s' % row['l']", {"l": [1.5, None, "it's"]}, '[1.5, None, "it\'s"]'),
        ("'%.3s' % row['t']", {"t": LONG}, "ttt"),
        ("row['a'] * 2 + 1", {"a": 20}, 41),
        ("row['a'] * 1.5", {"a": 20}, 30.0),
        ("row['a'] % 7", {"a": 20}, 6),
        ("row['s'] in ['new', 'old', -1]", {"s": "old"}, True),
        ("row['s'] in [row['a'], row['b']]", {"s": "x", "a": "x", "b": "y"}, True),
    ],
)
def test_ordinary_expressions_stay(expression: str, row: dict[str, Any], expected: Any) -> None:
    assert ExpressionParser(expression).evaluate(row) == expected


def test_a_row_reads_its_fields_by_name_in_a_template() -> None:
    row = make_pipeline_row({"m": {"a": 1, "b": "x"}})
    assert ExpressionParser("'%(a)s-%(b)s' % row['m']").evaluate(row) == "1-x"


@pytest.mark.parametrize(
    ("expression", "row", "kind"),
    [
        ("'%d' % row['v']", {"v": "x"}, "incompatible_types"),
        ("'%s %s' % row['v']", {"v": "x"}, "incompatible_types"),
        ("'%(b)s' % row['v']", {"v": {"a": 1}}, "missing_key"),
        ("'%(b)s' % row['v']", {"v": "x"}, "incompatible_types"),
        ("'%*d' % (row['v'], 1)", {"v": "x"}, "incompatible_types"),
        ("row['v'] * 'x'", {"v": "x"}, "incompatible_types"),
        ("row['v'] + 1", {"v": "x"}, "incompatible_types"),
        ("{row['v'], row['w']}", {"v": [1], "w": 1}, "incompatible_types"),
        ("{row['v']: 1}", {"v": [1]}, "incompatible_types"),
        ("{row['v'], 1 / row['z']}", {"v": [1], "z": 0}, "incompatible_types"),
        ("{row['v']: 0, 0: 1 / row['z']}", {"v": [1], "z": 0}, "incompatible_types"),
        ("'%d' % row['v']", {"v": date(2026, 1, 2)}, "incompatible_types"),
        ("'%d' % row['v']", {"v": time(1, 2)}, "incompatible_types"),
        ("'%d' % row['v']", {"v": timedelta(days=1)}, "incompatible_types"),
    ],
)
def test_other_faults_keep_their_kind(expression: str, row: dict[str, Any], kind: str) -> None:
    with pytest.raises(ExpressionEvaluationError) as caught:
        ExpressionParser(expression).evaluate(row)
    assert caught.value.kind == kind


@pytest.mark.parametrize("template", ["%", "%(a", "%5", "%.", "%q", "%*", "%(a)", "%l", "%2000q"])
def test_a_broken_template_is_left_to_the_operator_to_report(template: str) -> None:
    with pytest.raises(ExpressionEvaluationError) as caught:
        ExpressionParser("row['f'] % row['v']").evaluate({"f": template, "v": {"a": 1}})
    assert caught.value.kind != "result_too_large"


def test_reading_and_comparing_never_makes_a_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected() -> GrowthBudget:
        raise AssertionError("a budget was made")

    monkeypatch.setattr(expression_parser, "GrowthBudget", unexpected)
    row = {"t": LONG, "n": 3, "f": 2.5}
    for expression in (
        "row['t'] == 'x' or row['n'] > 2 and row['f'] < 3",
        "row['t'] in ['new', 'old'] or row['n'] in (-1, 3)",
        "len(row['t']) > 10 and lower(row['t']) != 'x'",
        "row['f'] * 2.0 + 1.0 > row['n'] - 1",
        "row['n'] if row.get('missing') is None else 0",
    ):
        ExpressionParser(expression).evaluate(row)


class _Pair(NamedTuple):
    left: Any
    right: Any


def test_a_named_tuple_fills_a_template_like_any_tuple(made: list[Any]) -> None:
    assert ExpressionParser("'%s-%s' % row['p']").evaluate({"p": _Pair(1, 2)}) == "1-2"
    made.clear()
    _refused("'%s%2000s' % row['p']", {"p": _Pair(1, 2)})
    assert made == []


_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.integers(min_value=-(10**60), max_value=10**60),
    st.floats(),
    st.text(max_size=40),
    st.text(alphabet="'\"\\\n\x00é\U0001f600", max_size=20),
    st.binary(max_size=20),
    st.lists(st.sampled_from(list(b"'\"\\\n\x00a\xe9")), max_size=20).flatmap(
        lambda codes: st.sampled_from([bytes(codes), bytearray(codes)])
    ),
    st.sampled_from(
        [
            Decimal("1E+300"),
            Decimal("-1.25"),
            Decimal("NaN"),
            date(2026, 1, 2),
            time(1, 2, 3, 4),
            timedelta(days=-1, seconds=3),
            datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC),
            UUID(int=2**127),
        ]
    ),
)
_values = st.recursive(
    _scalars,
    lambda inner: st.one_of(
        st.lists(inner, max_size=5),
        st.lists(inner, max_size=5).map(tuple),
        st.dictionaries(st.text(max_size=5), inner, max_size=4),
        st.dictionaries(st.text(max_size=5), inner, max_size=4).map(MappingProxyType),
        st.frozensets(st.integers() | st.text(max_size=5), max_size=5),
    ),
    max_leaves=12,
)
_pieces = st.builds(
    "%{}{}{}{}{}".format,
    st.sampled_from(["", "#", "0", "-", " ", "+", "#0-"]),
    st.sampled_from(["", "1", "30", "200"]),
    st.sampled_from(["", ".", ".0", ".7", ".150"]),
    st.sampled_from(["", "l", "h"]),
    st.sampled_from("srasraduioxXeEfFgGc%"),
)


@given(
    template=st.lists(st.one_of(_pieces, st.text(alphabet="ab %", max_size=8)), max_size=6).map("".join),
    values=st.one_of(_values, st.lists(_values, max_size=6).map(tuple)),
    limit=st.integers(min_value=0, max_value=600),
)
def test_what_is_allowed_never_grows_more_than_the_limit(template: str, values: Any, limit: int) -> None:
    try:
        written = template % values
    except (TypeError, ValueError, OverflowError):
        return
    budget = GrowthBudget()
    budget._left = limit
    if budget.format(template, values) is None:
        taken = values if isinstance(values, tuple) else (values,)
        longest = max([len(template), *(expression_growth._extent(value, stop=10**9) for value in taken)])
        assert len(written) - longest <= limit


@given(values=st.lists(_values, min_size=1, max_size=6))
def test_an_ordinary_text_of_the_values_is_allowed(values: list[Any]) -> None:
    # A bound that is far too high would refuse what an author writes every day.
    template = "%s " * len(values)
    budget = GrowthBudget()
    budget._left = 4 * len(template % tuple(values)) + 32
    assert budget.format(template, tuple(values)) is None


def test_the_limits_are_those_of_a_template_and_of_a_written_number(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    assert expression_growth.MAX_GROWTH == 4 * 1024 * 1024
    digits = 10**4_300
    assert digits.bit_length() - 1 == expression_growth.MAX_NUMBER_BITS
