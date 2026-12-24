"""Prepare external quarantine data for the row hash and durable sink handoff."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import numpy as np

from elspeth.contracts.errors import QuarantineSubstitution
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.canonical import canonical_json
from elspeth.core.checkpoint.serialization import checkpoint_dumps

QUARANTINE_SUBSTITUTION_REPR_MAX_CHARS = 200


@dataclass(frozen=True, slots=True)
class StorableQuarantineRow:
    value: Any
    substitutions: tuple[QuarantineSubstitution, ...]


def _bounded_integer(value: int, limit: int) -> str:
    if abs(value) >= 10 ** (limit - (value < 0)):
        return f"<int: {Decimal(value).adjusted() + 1} digits>"
    return str(value)


def _quoted_text(value: str, limit: int) -> str:
    prefix = value[:limit]
    quoted = ascii(prefix)
    if len(value) <= limit and len(quoted) <= limit:
        return quoted
    quote = quoted[0]
    pieces = [quote]
    length = 1
    for char in prefix:
        piece = "\\" + quote if char == quote else ascii(char)[1:-1]
        if length + len(piece) > limit - 4:
            break
        pieces.append(piece)
        length += len(piece)
    return "".join(pieces) + "..." + quote


def _describe(path: str, value: object) -> QuarantineSubstitution:
    limit = QUARANTINE_SUBSTITUTION_REPR_MAX_CHARS
    cls = type(value)
    module = type.__dict__["__module__"].__get__(cls)
    name = type.__dict__["__qualname__"].__get__(cls)
    # __module__ can be arbitrary plugin metadata. Never format such an object.
    module = module[:limit] if type(module) is str else "<unknown>"
    name = str.__getitem__(name, slice(limit))
    label = f"{module}.{name}"[:limit].encode("utf-8", "backslashreplace").decode()[:limit]
    if type(value) is str:
        description = _quoted_text(value, limit)
    elif type(value) is int:
        description = _bounded_integer(value, limit)
    elif cls is float or cls is bool or value is None:
        description = repr(value)
    else:
        suffix = " object>"
        if len(label) + len(suffix) + 1 > limit:
            label_prefix = label[: limit - len(suffix) - 4] + "..."
        else:
            label_prefix = label
        description = f"<{label_prefix}{suffix}"
    return QuarantineSubstitution(path, label, description)


def _valid_key(key: str) -> bool:
    try:
        str.encode(key, "utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _invalid_keys(value: dict[Any, Any]) -> str | None:
    descriptions: list[str] = []
    positions: dict[str, int] = {}
    for position, key in enumerate(dict.__iter__(value), 1):
        duplicate = None
        if issubclass(type(key), str) and _valid_key(key):
            text = str.__str__(key)
            duplicate = positions.setdefault(text, position)
            if duplicate == position:
                continue
        if len(descriptions) == 3:
            descriptions.append("...")
            break
        if issubclass(type(key), str):
            spelling = _quoted_text(str.__str__(key), 38)
        elif type(key) is bytes:
            spelling = repr(key[:8]) + ("..." if len(key) > 8 else "")
        else:
            spelling = _describe("", key).repr
            if len(spelling) > 38:
                spelling = spelling[:35] + "..."
        detail = f"#{position} {spelling}"
        if duplicate is not None:
            detail += f" (same text as #{duplicate})"
        descriptions.append(detail)
    description = "invalid keys: " + ", ".join(descriptions)
    if len(description) > QUARANTINE_SUBSTITUTION_REPR_MAX_CHARS:
        return description[: QUARANTINE_SUBSTITUTION_REPR_MAX_CHARS - 3] + "..."
    return description if descriptions else None


@trust_boundary(
    tier=3,
    source="Rejected row supplied by a source plugin",
    source_param="row",
    suppresses=("R5",),
    invariant="Storage encoder refusals become null with a substitution record. Plugin implementation errors propagate.",
    test_ref="tests/unit/core/test_quarantine_storable.py::test_plugin_integer_conversion_error_propagates",
    test_fingerprint="3d544bf0de29c28899ee3c9113e845a5e26b0a8c50f8e2ac7884cc8fb8fb35bf",
)
def storable_quarantine_row(row: Any) -> StorableQuarantineRow:
    """Copy recognized containers and test each leaf against both storage formats."""
    root: list[Any] = [None]
    records: list[QuarantineSubstitution] = []
    # An integer frame leaves the container after its children, so aliases are
    # visited independently and a cycle is recorded at its first back edge.
    active: dict[int, object] = {}
    stack: list[tuple[Any, Any, str | int, str] | int] = [(row, root, 0, "")]
    while stack:
        frame = stack.pop()
        if isinstance(frame, int):
            del active[frame]
            continue
        value, parent, key, path = frame
        cls = type(value)
        if (issubclass(cls, (dict, list, tuple)) or cls is np.ndarray) and id(value) not in active:
            if issubclass(cls, dict):
                invalid = _invalid_keys(value)
                if invalid is not None:
                    parent[key] = None
                    records.append(QuarantineSubstitution(path, _describe(path, value).type, invalid))
                    continue
                mapping: dict[str, object] = {}
                parent[key] = mapping
                active[id(value)] = value
                stack.append(id(value))
                for child_key, child in reversed(dict.items(value)):
                    child_key = str.__str__(child_key)
                    pointer = child_key.replace("~", "~0").replace("/", "~1")
                    stack.append((child, mapping, child_key, f"{path}/{pointer}"))
                continue
            if issubclass(cls, (list, tuple)):
                items = list(list.__iter__(value) if issubclass(cls, list) else tuple.__iter__(value))
                parent[key] = items
                active[id(value)] = value
                stack.append(id(value))
                for index in reversed(range(len(items))):
                    stack.append((items[index], items, index, f"{path}/{index}"))
                continue
            if type(value) is np.ndarray:
                active[id(value)] = value
                stack.extend((id(value), (value.tolist(), parent, key, path)))
                continue
        elif not issubclass(cls, (dict, list, tuple, np.ndarray)):
            try:
                if isinstance(value, float) and type(value) is not float:
                    # The numeric refusal includes the number in its diagnostic.
                    # Let the real encoder reject NaN/inf without invoking plugin repr.
                    canonical_json(float.__float__(value))
                canonical_json(value)
                checkpoint_dumps(value)
            except (TypeError, ValueError, ArithmeticError, RecursionError):
                # RFC 8785 CanonicalizationError is a ValueError.
                pass
            else:
                parent[key] = value
                continue
        parent[key] = None
        records.append(_describe(path, value))
    return StorableQuarantineRow(root[0], tuple(sorted(records, key=lambda record: record.path)))
