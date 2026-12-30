"""Lossless semantic parts for JSON serialized by owned prompt producers."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping

from pydantic import JsonValue

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import PromptGuardContentPart, PromptGuardTrust

type JsonPath = tuple[str | int, ...]

# Keep small complete objects/arrays together rather than paying a separate
# service evidence envelope for each punctuation token. Larger containers
# recurse at structural boundaries; scalar strings are never cut.
_COMPLETE_CONTAINER_CHARACTERS = 2_048


def _json_inspection_text(serialized: str) -> str:
    """Decode string bodies, retaining token boundaries, members and number spelling."""
    decoder = json.JSONDecoder()
    pieces: list[str] = []
    offset = 0
    while offset < len(serialized):
        start = serialized.find('"', offset)
        if start < 0:
            pieces.append(serialized[offset:])
            break
        pieces.append(serialized[offset:start])
        value, offset = decoder.raw_decode(serialized, start)
        if type(value) is not str:
            raise AuditIntegrityError("Prompt producer string token has no exact decoded text")
        pieces.append('"' + value + '"')
    return "".join(pieces)


def _json_value_ends(serialized: str) -> Iterator[int]:
    offset = 0
    while offset < len(serialized):
        character = serialized[offset]
        if character == '"':
            offset += 1
            while serialized[offset] != '"':
                offset += 2 if serialized[offset] == "\\" else 1
            offset += 1
            lookahead = offset
            while lookahead < len(serialized) and serialized[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead == len(serialized) or serialized[lookahead] != ":":
                yield offset
        else:
            offset += 1
            if character in "-0123456789tfn":
                while offset < len(serialized) and serialized[offset] not in ",]} \t\r\n":
                    offset += 1
            if character in "-0123456789tfn]}":
                yield offset


def _exact_argument_parts(serialized: str) -> tuple[PromptGuardContentPart, ...]:
    parts: list[str] = []
    start = 0
    candidate: int | None = None
    for end in _json_value_ends(serialized):
        if end - start > 10_000:
            cut = candidate if candidate is not None else end
            parts.append(serialized[start:cut])
            start = cut
        candidate = end
    if start < len(serialized):
        parts.append(serialized[start:])
    return tuple(PromptGuardContentPart(text, inspection_text=_json_inspection_text(text)) for text in parts)


def json_content_parts(
    serialized: str,
    *,
    reference_paths: frozenset[JsonPath] = frozenset(),
    ensure_ascii: bool = True,
    sort_keys: bool = False,
    indent: int | None = None,
    separators: tuple[str, str] | None = None,
    string_parts: Mapping[JsonPath, tuple[PromptGuardContentPart, ...]] | None = None,
    encoder: Callable[[JsonValue], str] | None = None,
    decoder: Callable[[str], JsonValue] = json.loads,
) -> tuple[PromptGuardContentPart, ...]:
    """Retain complete scalar tokens and exact original serializer bytes.

    Callers supply their own serialized JSON and explicit paths whose values
    they obtained from the current registered catalog. No key or decoded value
    grants trust. A formatting mismatch is an owned producer error.
    """
    value = decoder(serialized)
    partitions = {} if string_parts is None else dict(string_parts)
    for path, units in partitions.items():
        if type(path) is not tuple or type(units) is not tuple or any(type(unit) is not PromptGuardContentPart for unit in units):
            raise AuditIntegrityError("Prompt producer string partition lacks owned semantic units")
    # Two paths overlap when one is a prefix of the other. Every check below
    # is a set lookup of a path's own prefixes, so the cost grows with the
    # number of paths times their depth, never with the number of path pairs:
    # a long session transcript carries tens of thousands of string paths.
    reference_prefixes = {reference[:end] for reference in reference_paths for end in range(len(reference) + 1)}
    partition_proper_prefixes = {path[:end] for path in partitions for end in range(len(path))}
    for path in partitions:
        if path in reference_prefixes or any(path[:end] in reference_paths for end in range(len(path) + 1)):
            raise AuditIntegrityError("Prompt producer string partition overlaps a reference value")
        if path in partition_proper_prefixes or any(path[:end] in partitions for end in range(len(path))):
            raise AuditIntegrityError("Prompt producer string partitions overlap")
    # Paths at or above a reference or partition: such a container is never kept whole.
    covered_prefixes = reference_prefixes | partition_proper_prefixes | set(partitions)
    visited: set[JsonPath] = set()
    item_separator, key_separator = separators if separators is not None else ((",", ": ") if indent is not None else (", ", ": "))

    def encode(item: JsonValue) -> str:
        if encoder is not None:
            return encoder(item)
        return json.dumps(item, ensure_ascii=ensure_ascii, sort_keys=sort_keys, indent=indent, separators=separators)

    def render(item: JsonValue, path: JsonPath, depth: int) -> Iterator[PromptGuardContentPart]:
        encoded = encode(item)
        if indent is not None:
            encoded = encoded.replace("\n", "\n" + " " * (indent * depth))
        if path in partitions:
            units = partitions[path]
            if type(item) is not str or "".join(unit.text for unit in units) != item:
                raise AuditIntegrityError("Prompt producer string partition does not cover its complete value")
            visited.add(path)
            yield PromptGuardContentPart('"')
            for unit in units:
                yield PromptGuardContentPart(
                    encode(unit.text)[1:-1],
                    unit.trust,
                    inspection_text=unit.inspection_text if unit.inspection_text is not None else unit.text,
                )
            yield PromptGuardContentPart('"')
        elif path in reference_paths:
            yield PromptGuardContentPart(encoded, PromptGuardTrust.REFERENCE)
        elif isinstance(item, dict | list) and len(encoded) <= _COMPLETE_CONTAINER_CHARACTERS and path not in covered_prefixes:
            yield PromptGuardContentPart(encoded, inspection_text=_json_inspection_text(encoded))
        elif isinstance(item, dict | list) and item:
            is_object = isinstance(item, dict)
            yield PromptGuardContentPart("{" if is_object else "[")
            entries: Iterable[tuple[str | int, JsonValue]] = (
                (sorted(item.items()) if sort_keys and encoder is None else item.items()) if isinstance(item, dict) else enumerate(item)
            )
            for index, (key, child) in enumerate(entries):
                if index:
                    yield PromptGuardContentPart(item_separator)
                if indent is not None:
                    yield PromptGuardContentPart("\n" + " " * (indent * (depth + 1)))
                if is_object:
                    yield PromptGuardContentPart(json.dumps(key, ensure_ascii=ensure_ascii) + key_separator, inspection_text=str(key))
                yield from render(child, (*path, key), depth + 1)
            if indent is not None:
                yield PromptGuardContentPart("\n" + " " * (indent * depth))
            yield PromptGuardContentPart("}" if is_object else "]")
        else:
            yield PromptGuardContentPart(encoded, inspection_text=item if type(item) is str else None)

    parts = tuple(render(value, (), 0))
    if visited != set(partitions) or "".join(part.text for part in parts) != serialized:
        raise AuditIntegrityError("Prompt producer JSON partition changed its exact wire serialization")
    return parts


def json_argument_content_parts(serialized: str) -> tuple[PromptGuardContentPart, ...]:
    """Retain complete decoded argument values in supported wire renderings.

    Tool admission has already parsed this argument object. Accept the common
    JSON encoder renderings only when reconstruction is byte-identical. Any
    other formatting splits only at exact value boundaries without normalizing provider bytes.
    """
    for ensure_ascii in (True, False):
        for separators in (None, (",", ":")):
            try:
                return json_content_parts(serialized, ensure_ascii=ensure_ascii, separators=separators)
            except AuditIntegrityError:
                continue
    return _exact_argument_parts(serialized)
