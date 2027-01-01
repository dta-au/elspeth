"""Shared text collection and configuration validation for safety transforms."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from itertools import chain
from numbers import Number
from types import MappingProxyType
from typing import NamedTuple

from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.freeze import FrozenJsonArray

MAX_SAFETY_TEXT_PART_CHARS = 10_000
SAFETY_TEXT_PART_OVERLAP_CHARS = 1_000


def iter_safety_text_parts(text: str) -> Iterator[tuple[str, int, int, int, int]]:
    """Yield text, one-based index, total, start and exclusive end for each request.

    The fixed 1,000-character overlap keeps a boundary-spanning instruction of
    that length whole while aligning the extra AWS work with one text unit.
    Python string offsets count Unicode code points; neither service documents a different
    count for non-BMP text, so a service refusal still fails the row closed.
    """
    text_length = len(text)
    step = MAX_SAFETY_TEXT_PART_CHARS - SAFETY_TEXT_PART_OVERLAP_CHARS
    part_count = max(1, 1 + max(0, text_length - MAX_SAFETY_TEXT_PART_CHARS + step - 1) // step)
    start = 0
    for part_index in range(1, part_count + 1):
        end = min(start + MAX_SAFETY_TEXT_PART_CHARS, text_length)
        yield text[start:end], part_index, part_count, start, end
        start += step


def add_safety_text_part_position(
    reason: TransformErrorReason,
    *,
    field_name: str,
    part_index: int,
    part_count: int,
    part_start: int,
    part_end: int,
) -> None:
    """Attach the failed request part without retaining any row text."""
    if part_count > 1:
        reason.update(
            {
                "field": field_name,
                "part_index": part_index,
                "part_count": part_count,
                "part_start": part_start,
                "part_end": part_end,
            }
        )


class ValueText(NamedTuple):
    """All strings in one row value, and the first value that was not read.

    ``nested`` says that the value is an object or a list. ``unread_type`` is the
    type of a value that is no text, or of the first value inside an object or
    list that is neither text nor plain data.
    """

    texts: tuple[str, ...]
    nested: bool = False
    unread_type: str | None = None


def value_text(value: object, *, sort_keys: bool = False) -> ValueText:
    """Collect every string in one value, including ordered object keys.

    Numbers, true, false and null hold no text. Anything else inside, such as
    bytes, is reported by its type, so that the caller can say it was not read.
    Empty strings are retained. Keyword filtering searches each collected string
    separately; Azure safety joins the strings of one object or list with line
    breaks and asks for ``sort_keys``: replay gets a stored row back with sorted
    keys and must build the same text. The traversal is iterative, so record
    depth does not consume the Python call stack.
    """
    match value:
        case str():
            return ValueText((value,))
        case Mapping() | list() | tuple():
            pending: list[Iterable[object]] = [iter((value,))]
        case _:
            return ValueText((), unread_type=row_value_type_name(value))
    texts: list[str] = []
    unread_type: str | None = None
    while pending:
        for item in pending[-1]:
            match item:
                case str():
                    texts.append(item)
                case Mapping():
                    # A key need not be text, and keys of several types have no order of their own.
                    pairs = sorted(item.items(), key=lambda pair: str(pair[0])) if sort_keys else item.items()
                    pending.append(chain.from_iterable(pairs))
                    break
                case list() | tuple():
                    pending.append(iter(item))
                    break
                case None | int() | float() | Number():
                    pass
                case _:
                    unread_type = unread_type or row_value_type_name(item)
        else:
            pending.pop()
    return ValueText(tuple(texts), nested=True, unread_type=unread_type)


def safety_value_text(value: object, *, sort_keys: bool = False) -> ValueText:
    """Collect non-empty text while classifying scalar plain data as no text."""
    collected = value_text(value, sort_keys=sort_keys)
    unread_type = None if not collected.nested and (value is None or isinstance(value, Number)) else collected.unread_type
    return ValueText(tuple(text for text in collected.texts if text), collected.nested, unread_type)


def unscanned_value_warning(field_name: str, collected: ValueText) -> str | None:
    """Name unread content without retaining its value, or return no warning."""
    if collected.unread_type is None:
        return None
    place = "a value inside it" if collected.nested else "its value"
    return f"field {field_name!r} not scanned: {place} is no text (actual_type={collected.unread_type})"


def safety_unscanned_value_warning(field_name: str, collected: ValueText) -> str | None:
    """Name content a safety control did not send."""
    warning = unscanned_value_warning(field_name, collected)
    if warning is not None:
        return warning
    return None if collected.texts else f"field {field_name!r} not scanned: nothing to check"


# deep_freeze (contracts/freeze.py) turns an authored dict into a
# MappingProxyType and an authored list into a tuple or FrozenJsonArray;
# the warning names the authored shape, not the freeze wrapper.
_AUTHORED_TYPE_NAMES: dict[type, str] = {
    MappingProxyType: "dict",
    tuple: "list",
    FrozenJsonArray: "list",
}


def row_value_type_name(value: object) -> str:
    """Name a row value's type as the row's author wrote it."""
    value_type = type(value)
    if value_type in _AUTHORED_TYPE_NAMES:
        return _AUTHORED_TYPE_NAMES[value_type]
    return value_type.__name__


def validate_fields_not_empty(v: str | list[str]) -> str | list[str]:
    """Reject empty fields -- security transform must scan at least one field.

    Use as the implementation body for Pydantic field_validator on 'fields'.
    """
    if isinstance(v, str):
        if not v.strip():
            raise ValueError("fields cannot be empty")
        return v
    if len(v) == 0:
        raise ValueError("fields list cannot be empty — security transform must scan at least one field")
    for i, name in enumerate(v):
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"fields[{i}] cannot be empty")
    return v
