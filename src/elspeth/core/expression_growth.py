"""How much longer than its inputs a value may become while one expression is evaluated.

A value that repetition, joining or formatting makes may be at most
``MAX_GROWTH`` characters or items longer than the longest value it is made
from. The sum over one evaluation counts, and it is known BEFORE a value is
made. Reading, copying and comparing are free at any length, so
``'Title: %s' % row['text']`` works for a text of any size. ``MAX_GROWTH`` is
the output limit of a template
(``plugins.infrastructure.templates``).

A product of whole numbers may have ``MAX_NUMBER_BITS``, 4,300 decimal digits:
more cannot be written down (``sys.int_info.default_max_str_digits``).

What a container holds counts at every depth and as often as it occurs, since
that is what a comparison, a hash or a written form has to walk. A walk stops
as soon as the answer is certain, so it also ends for a list that holds itself.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from datetime import date, time, timedelta
from decimal import Decimal
from itertools import chain
from typing import Any
from uuid import UUID

MAX_GROWTH = 4 * 1024 * 1024
MAX_NUMBER_BITS = 14_284  # 10 ** 4300 has 14,285

_TOO_MANY_DIGITS = "would have more than 4,300 digits"
_UNKNOWN_LENGTH = "has a length that is not known before it is made"

_LARGEST_NUMBER = 10**4300 - 1
_TEXT_PIECE = 1 << 16
_FIRST_WALK = 1 << 10
# Values without content of their own; most items of a list are of these types.
_PLAIN = frozenset({int, float, bool, type(None)})
# An upper bound: any float written in full (%f).
_WRITTEN_NUMBER = 340
# "[]", "()", "{}", "set()"; ", " or ": " stands between two items.
_BRACKETS: dict[type, int] = {list: 2, tuple: 2, dict: 2, set: 5}


class _RefusedError(Exception):
    """This value must not be written; the message says why."""


def _too_long() -> str:
    return f"would be more than {MAX_GROWTH:,} characters or items longer than the longest value it is made from"


def growing_literals(tree: ast.AST) -> frozenset[ast.AST]:
    """The container literals with more than one part that reads data; the others only add what the author wrote.

    The tuple in ``template % (a, b)`` is left out: it only hands its parts to
    the operator, which counts them.
    """
    literals: set[ast.AST] = set()
    arguments: set[ast.AST] = set()
    for node in ast.walk(tree):
        match node:
            case ast.BinOp(op=ast.Mod(), right=ast.Tuple() as handed_over):
                arguments.add(handed_over)
                continue
            case ast.List() | ast.Tuple() | ast.Set():
                parts: list[ast.expr | None] = list(node.elts)
            case ast.Dict():
                parts = [*node.keys, *node.values]
            case _:
                continue
        if sum(part is not None and any(type(inner) is ast.Name for inner in ast.walk(part)) for part in parts) > 1:
            literals.add(node)
    return frozenset(literals - arguments)


class GrowthBudget:
    """The growth that is left for one evaluation. Each method returns why a value must not be made, or ``None``."""

    __slots__ = ("_left",)

    def __init__(self) -> None:
        self._left = MAX_GROWTH

    def _spend(self, growth: int) -> str | None:
        if growth > self._left:
            return _too_long()
        self._left -= growth
        return None

    def join(self, parts: list[Any]) -> str | None:
        """Several values become one: everything but the longest is growth.

        A walk ends early, so a long value beside short ones is not walked to its end.
        """
        stop = min(_FIRST_WALK, self._left)
        while True:
            extents = [_extent(part, stop=stop) for part in parts]
            if stop == self._left or sum(extent > stop for extent in extents) < 2:
                return self._spend(sum(extents) - max(extents))
            stop = min(8 * stop, self._left)

    def add(self, left: Any, right: Any) -> str | None:
        match left, right:
            case (str(), str()) | (list(), list()) | (tuple(), tuple()) | (bytes() | bytearray(), bytes() | bytearray()):
                return self.join([left, right])
        return None

    def multiply(self, left: Any, right: Any) -> str | None:
        if isinstance(left, int) and isinstance(right, int):
            # The product has as many bits as both together, or one less.
            bits = left.bit_length() + right.bit_length()
            if bits <= MAX_NUMBER_BITS or -2 < left < 2 or -2 < right < 2:
                return None
            if bits > MAX_NUMBER_BITS + 2 or abs(left) > _LARGEST_NUMBER // abs(right):
                return _TOO_MANY_DIGITS
            return None
        match left, right:
            case ((str() | bytes() | bytearray() | list() | tuple()) as sequence, int() as times) | (
                int() as times,
                (str() | bytes() | bytearray() | list() | tuple()) as sequence,
            ):
                if times < 2:
                    return None
                # The list or tuple around the items stays one.
                around = 1 if isinstance(sequence, (list, tuple)) else 0
                return self._spend((_extent(sequence, stop=self._left + around) - around) * (times - 1))
        return None

    def format(self, template: Any, values: Any) -> str | None:
        """``template % values``: what the written pieces add to the longest of the template and the values."""
        if isinstance(template, (bytes, bytearray)):
            return _UNKNOWN_LENGTH
        if not isinstance(template, str):
            return None
        longest = len(template)
        written = 0
        end = 0
        try:
            for start, stop, piece, extent in _pieces(template, values, limit=self._left):
                written += start - end + piece
                end = stop
                longest = max(longest, extent)
                if written - longest > self._left:
                    return _too_long()
        except _RefusedError as refused:
            return str(refused)
        return self._spend(max(0, written + len(template) - end - longest))


def _extent(value: Any, *, stop: int) -> int:
    """Characters and items in ``value``, exact up to ``stop`` and above ``stop`` where the walk was cut short."""
    if isinstance(value, (str, bytes, bytearray)):
        return len(value)
    total = 0
    pending = [iter((value,))]
    while pending:
        for item in pending[-1]:
            total += 1
            if isinstance(item, str):
                total += len(item)
            elif type(item) not in _PLAIN:
                inner = _items(item)
                if inner is not None:
                    pending.append(inner)
                    break
                total += _content_length(item)
            if total > stop:
                return total
        else:
            pending.pop()
        if total > stop:
            return total
    return total


def _items(value: Any) -> Iterator[Any] | None:
    match value:
        case list() | tuple() | set() | frozenset():
            return iter(value)
        case Mapping():
            return chain.from_iterable(value.items())
    return None


def _content_length(value: Any) -> int:
    return len(value) if isinstance(value, (str, bytes, bytearray)) else 0


def _repr_length(text: str, *, ascii_only: bool) -> int:
    """The length of ``repr(text)`` or ``ascii(text)``, written piece by piece."""
    write = ascii if ascii_only else repr
    # A single quote is escaped only in a text that also holds a double one, so it is counted for the whole text.
    pieces = (text[at : at + _TEXT_PIECE].replace("'", " ") for at in range(0, len(text), _TEXT_PIECE))
    escaped_quotes = text.count("'") if '"' in text else 0
    return 2 + escaped_quotes + sum(len(write(piece)) - 2 for piece in pieces)


def _digits(value: int) -> int:
    """An upper bound for a whole number in any base: at most one digit for every three bits, a sign and "0o"."""
    return value.bit_length() // 3 + 5


def _scalar_length(value: Any) -> int:
    match value:
        case int():
            return len(repr(value)) if value.bit_length() <= 64 else _digits(value)
        case bytes() | bytearray():
            # Written like the text of the same characters, inside "bytearray(b" and ")".
            # A bytearray escapes its single quotes also without a double one.
            escaped_quotes = value.count(b"'") if isinstance(value, bytearray) and b'"' not in value else 0
            return 12 + escaped_quotes + _repr_length(value.decode("latin-1"), ascii_only=True)
        case float() | None | date() | time() | timedelta() | Decimal() | UUID():
            return len(repr(value))
    raise _RefusedError(_UNKNOWN_LENGTH)


def _whole_number_length(value: Any) -> int | None:
    """The digits of ``value`` as a whole number, or ``None`` for a value that ``%d`` refuses."""
    match value:
        case int():
            return _digits(value)
        case UUID():
            return _digits(value.int)
        case float():
            return _WRITTEN_NUMBER
        case Decimal():
            return _WRITTEN_NUMBER + (max(0, value.adjusted()) if value.is_finite() else 0)
        case str() | bytes() | bytearray() | None | list() | tuple() | Mapping() | set() | frozenset():
            return None
        case date() | time() | timedelta():
            return None
    raise _RefusedError(_UNKNOWN_LENGTH)


def _written(value: Any, conversion: str, *, limit: int) -> tuple[int, int]:
    """An upper bound for the written form of ``value``, and the value's own extent.

    Refuses a container whose written form exceeds it by more than ``limit``,
    without walking the rest.
    """
    if isinstance(value, str):
        return (len(value) if conversion == "s" else _repr_length(value, ascii_only=conversion == "a")), len(value)
    if _items(value) is None:
        return _scalar_length(value), max(1, _content_length(value))
    written = 0
    extent = 1
    pending = [iter((value,))]
    while pending:
        for item in pending[-1]:
            if type(item) in _PLAIN:
                written += _scalar_length(item)
            elif isinstance(item, str):
                extent += len(item)
                written += _repr_length(item, ascii_only=conversion == "a")
            else:
                inner = _items(item)
                if inner is not None:
                    count = 2 * len(item) if isinstance(item, Mapping) else len(item)
                    extent += count
                    # Other types write their name as well, some of them brackets around each pair.
                    written += 2 * count + _BRACKETS[type(item)] if type(item) in _BRACKETS else 4 * count + 16
                    pending.append(inner)
                    break
                extent += _content_length(item)
                written += _scalar_length(item)
            if written - extent > limit:
                raise _RefusedError(_too_long())
        else:
            pending.pop()
        if written - extent > limit:
            raise _RefusedError(_too_long())
    return written, extent


class _Arguments:
    """The values of a ``%`` operation in the order in which its template takes them."""

    def __init__(self, values: Any) -> None:
        self._values = values
        self._rest: Iterator[Any] = iter(values if isinstance(values, tuple) else (values,))

    def select(self, key: str) -> None:
        """``%(key)s``: the value under ``key`` is the only one for this piece."""
        self._rest = iter((self._values[key],))

    def take(self) -> Any:
        return next(self._rest)


def _pieces(template: str, values: Any, *, limit: int) -> Iterator[tuple[int, int, int, int]]:
    """For each ``%`` piece: where it starts and ends, a bound for its written length, and its value's extent.

    Ends at the first piece that ``%`` itself refuses: nothing after it is
    written, and ``%`` reports the fault.
    """
    arguments = _Arguments(values)
    at = template.find("%")
    while at >= 0:
        try:
            position = at + 1
            if template[position] == "(":
                close = _closing_parenthesis(template, position)
                arguments.select(template[position + 1 : close])
                position = close + 1
            while template[position] in "#0- +":
                position += 1
            width, position = _number(template, position, arguments)
            precision = None
            if template[position] == ".":
                precision, position = _number(template, position + 1, arguments)
                precision = max(0, precision)
            if template[position] in "hlL":
                position += 1
            conversion = template[position]
            if conversion == "%":
                piece, extent = 1, 0
            elif conversion == "c":
                arguments.take()
                piece, extent = 1, 0
            elif conversion in "sra":
                value = arguments.take()
                piece, extent = _written(value, conversion, limit=limit)
                if precision is not None and isinstance(value, str):
                    piece = min(piece, precision)
            elif conversion in "eEfFgG":
                arguments.take()
                piece, extent = _WRITTEN_NUMBER + (precision or 0), 0
            elif conversion in "diuoxX":
                digits = _whole_number_length(arguments.take())
                if digits is None:
                    return
                piece, extent = digits + (precision or 0), 0
            else:
                return
        except (IndexError, KeyError, TypeError, StopIteration):
            return
        # A negative width from the values fills up on the other side.
        yield at, position + 1, max(piece, abs(width)), extent
        at = template.find("%", position + 1)


def _closing_parenthesis(template: str, opening: int) -> int:
    depth = 0
    for position in range(opening, len(template)):
        if template[position] == "(":
            depth += 1
        elif template[position] == ")":
            depth -= 1
            if depth == 0:
                return position
    raise IndexError


def _number(template: str, position: int, arguments: _Arguments) -> tuple[int, int]:
    """A width or precision, written in the template or taken from the values (``*``), and where it ends."""
    if template[position] == "*":
        value = arguments.take()
        if not isinstance(value, int):
            raise TypeError
        return value, position + 1
    start = position
    while template[position] in "0123456789":
        position += 1
    digits = template[start:position].lstrip("0")
    if len(digits) > 12:
        raise _RefusedError(_too_long())
    return int(digits or 0), position
