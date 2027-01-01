"""Select the rows an output receives, independently of the graph representation."""

from collections.abc import Callable, Iterable, Iterator

from elspeth.contracts.header_modes import first_free_fallback_name
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.sink_effects import FALLBACK_ROW_FIELDS


def sink_payloads[T](routes: Iterable[tuple[T, bool]], inputs: Callable[[T], Iterable[T]]) -> Iterator[tuple[T, T | None, bool]]:
    """Yield sender, payload origin and diversion flag. A rejected source row has no known origin."""
    for sender, diverted in routes:
        if not diverted:
            yield sender, sender, False
            continue
        for origin in tuple(inputs(sender)) or (None,):
            yield sender, origin, True


def diverted_missing(required: frozenset[str], schema: SchemaConfig | None, guaranteed: frozenset[str]) -> frozenset[str]:
    """Optional names can arrive. An observed source's explicit promises still govern source review."""
    if schema is None:
        return frozenset()
    closed = schema.closed_field_names()
    if closed is not None:
        return required - closed
    if schema.is_observed and schema.guaranteed_fields:
        return required - guaranteed
    return frozenset()


def fallback_missing(required: frozenset[str], origins: Iterable[SchemaConfig | None]) -> frozenset[str]:
    """The primary can refuse any incoming row, even before it fits the primary schema."""
    missing = required
    seen = False
    for schema in origins:
        seen = True
        possible = schema.closed_field_names() if schema is not None else None
        if possible is None:
            return frozenset()
        missing -= possible
        missing = missing.difference(first_free_fallback_name(name, possible) for name in FALLBACK_ROW_FIELDS)
    return missing if seen else frozenset()
