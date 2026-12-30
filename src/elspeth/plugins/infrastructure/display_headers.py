"""Display header resolution for sink plugins.

Provides shared display header infrastructure used by CSV, JSON, and Azure Blob
sinks. The functions in this module operate on sink instances that have been
initialized with init_display_headers().

Design: Functions rather than mixin class. This avoids MRO complexity and makes
the dependency on sink state explicit. Each function takes the sink instance as
its first argument, typed via DisplayHeaderHost protocol.

Ordering requirement: The host sink MUST have _output_contract already
initialized (by BaseSink.__init__) BEFORE calling init_display_headers().
init_display_headers() asserts this precondition.

State attributes set by init_display_headers():
    _headers_mode: HeaderMode — which header mode is active
    _headers_custom_mapping: dict | None — explicit field→display mapping (CUSTOM mode)
    _resolved_display_headers: dict | None — lazily populated from Landscape (ORIGINAL mode)
    _display_headers_resolved: bool — guard flag for lazy resolution
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING

from elspeth.contracts.header_modes import HeaderMode, merge_original_header_contracts, resolve_headers
from elspeth.contracts.plugin_protocols import DisplayHeaderHost

if TYPE_CHECKING:
    from elspeth.contracts.contexts import SinkContext
    from elspeth.contracts.schema import SchemaConfig
    from elspeth.contracts.schema_contract import SchemaContract


def init_display_headers(
    sink: DisplayHeaderHost,
    headers_mode: HeaderMode,
    headers_custom_mapping: dict[str, str] | None = None,
) -> None:
    """Initialize display header state on a sink instance.

    Called from sink __init__ to set up the attributes that the other
    functions in this module depend on.

    Args:
        sink: The sink instance to initialize.
        headers_mode: The resolved HeaderMode (NORMALIZED, ORIGINAL, CUSTOM).
        headers_custom_mapping: Explicit mapping for CUSTOM mode.

    Raises:
        RuntimeError: If _output_contract is not set on the sink (forgot super().__init__()).
    """
    # Offensive assertion: _output_contract must already be set by BaseSink.__init__().
    # Access directly — if it's missing, AttributeError IS the correct crash.
    # Per the engine-patterns-reference skill §hasattr Alternatives, "hasattr() is
    # unconditionally banned" and try/except AttributeError is equivalent banned
    # defensive programming.
    _ = sink._output_contract  # Crashes with AttributeError if super().__init__() not called

    if headers_mode == HeaderMode.CUSTOM and headers_custom_mapping is None:
        raise ValueError(
            "CUSTOM header mode requires an explicit headers_custom_mapping dict. "
            "Got headers_mode=CUSTOM with headers_custom_mapping=None — "
            "this would silently fall back to NORMALIZED mode."
        )

    sink._headers_mode = headers_mode
    sink._headers_custom_mapping = headers_custom_mapping
    sink._resolved_display_headers = None
    sink._display_headers_resolved = False
    sink._needs_resume_field_resolution = headers_mode == HeaderMode.ORIGINAL


def get_effective_display_headers(sink: DisplayHeaderHost) -> dict[str, str] | None:
    """Get the effective display header mapping.

    Priority order:
    1. NORMALIZED mode — no mapping
    2. CUSTOM mode — use custom mapping from 'headers' config
    3. ORIGINAL mode with contract — use resolve_headers()
    4. ORIGINAL mode with resolved headers (from Landscape query)
    5. None (fallback to normalized names)

    Args:
        sink: Sink instance with display header state.

    Returns:
        Dict mapping normalized field name → display name, or None if no
        display headers are configured or if using NORMALIZED mode.
    """
    if sink._headers_mode == HeaderMode.NORMALIZED:
        return None

    if sink._headers_mode == HeaderMode.CUSTOM:
        return sink._headers_custom_mapping

    # ORIGINAL mode — use contract to resolve headers
    if sink._output_contract is not None:
        observed = resolve_headers(
            contract=sink._output_contract,
            mode=HeaderMode.ORIGINAL,
            custom_mapping=None,
        )
        if sink._resolved_display_headers is not None:
            # A rename transfers the original spelling to its new key. Never
            # leave the obsolete source key in the reverse map used for CSV.
            observed_spellings = set(observed.values())
            fallback = {key: name for key, name in sink._resolved_display_headers.items() if name not in observed_spellings}
            return fallback | observed
        return observed
    # Fallback to lazily-resolved display headers from Landscape
    if sink._resolved_display_headers is not None:
        return sink._resolved_display_headers
    return None


def display_name_for(display_map: dict[str, str] | None, field: str) -> str:
    """Return the configured display name for a field, preserving identity on miss.

    ORIGINAL mode allows transform-added fields that have no original source
    header, so identity-on-miss is the intended behavior there. CUSTOM mode
    must validate full coverage before using this helper.
    """
    if display_map is None:
        return field
    if field in display_map:
        return display_map[field]
    return field


def resolve_contract_from_context_if_needed(sink: DisplayHeaderHost, ctx: SinkContext) -> None:
    """Lazily resolve output contract from context for headers: original mode.

    Called on first write() to capture ctx.contract if _output_contract is not
    already set. This allows headers: original mode to work without explicit
    orchestrator wiring of set_output_contract().

    Args:
        sink: Sink instance with display header state.
        ctx: Plugin context with potential contract from orchestrator.
    """
    if ctx.contract is not None:
        bind_original_header_contract(sink, ctx.contract)


def bind_original_header_contract(sink: DisplayHeaderHost, incoming: SchemaContract) -> None:
    """Preserve each original spelling before batch joins can discard disagreement."""
    if sink._headers_mode != HeaderMode.ORIGINAL or sink._output_contract is incoming:
        return
    if sink._output_contract is None:
        sink._output_contract = incoming
        return

    sink._output_contract = merge_original_header_contracts(sink._output_contract, incoming)


def set_resume_field_resolution(sink: DisplayHeaderHost, resolution_mapping: dict[str, str]) -> None:
    """Set field resolution mapping for resume validation.

    Called by CLI during `elspeth resume` to provide the source field resolution
    mapping BEFORE calling validate_output_target(). This allows validation to
    correctly compare expected display names against existing output when
    headers mode is ORIGINAL.

    Args:
        sink: Sink instance with display header state.
        resolution_mapping: Dict mapping original header name → normalized field name.
            This is the same format returned by Landscape.get_source_field_resolution().
    """
    if sink._headers_mode != HeaderMode.ORIGINAL:
        return  # Only needed for ORIGINAL mode

    # Build reverse mapping: normalized → original (display name)
    reverse = {v: k for k, v in resolution_mapping.items()}
    if len(reverse) != len(resolution_mapping):
        # Duplicate normalized names in the mapping — two original names collapsed
        # to the same normalized name. This is Tier 1 data (from Landscape), so crash.
        duplicates = [k for k, count in Counter(resolution_mapping.values()).items() if count > 1]
        raise ValueError(
            f"Field resolution mapping has duplicate normalized names: {duplicates}. "
            f"Multiple original names map to the same normalized name — data integrity issue."
        )
    sink._resolved_display_headers = reverse
    sink._display_headers_resolved = True


def resolve_display_headers_if_needed(sink: DisplayHeaderHost, ctx: SinkContext) -> None:
    """Lazily resolve display headers from Landscape if headers mode is ORIGINAL.

    Called on first write() to fetch field resolution mapping. This MUST be lazy
    because the orchestrator calls sink.on_start() BEFORE source.load() iterates,
    and record_source_field_resolution() only happens after the first source row.

    The _display_headers_resolved flag is set AFTER successful resolution (not
    before) so that if the Landscape query raises, the next write() call retries.

    Args:
        sink: Sink instance with display header state.
        ctx: Plugin context with Landscape access.

    Raises:
        ValueError: If Landscape is unavailable or source didn't record resolution.
    """
    if sink._display_headers_resolved:
        return  # Already resolved (or not needed)

    if sink._headers_mode != HeaderMode.ORIGINAL:
        sink._display_headers_resolved = True  # Nothing to resolve — mark done
        return

    # Skip if contract already provides header resolution (takes precedence)
    if sink._output_contract is not None:
        sink._display_headers_resolved = True
        return

    # Fetch source field resolution from Landscape
    if ctx.landscape is None:
        raise ValueError(
            "headers: original requires Landscape to be available. This is a framework bug - context should have landscape set."
        )

    resolution_mapping = ctx.landscape.get_source_field_resolution(ctx.run_id)
    if resolution_mapping is None:
        raise ValueError(
            "headers: original but source did not record field resolution. "
            "Field normalization records the resolution mapping automatically."
        )

    # Build reverse mapping: final (normalized) → original
    reverse = {v: k for k, v in resolution_mapping.items()}
    if len(reverse) != len(resolution_mapping):
        duplicates = [k for k, count in Counter(resolution_mapping.values()).items() if count > 1]
        raise ValueError(
            f"Field resolution mapping has duplicate normalized names: {duplicates}. "
            f"Multiple original names map to the same normalized name — data integrity issue."
        )
    sink._resolved_display_headers = reverse
    # Flag set AFTER success — if the query raised, next write() retries
    sink._display_headers_resolved = True


def missing_header_reason(sink: DisplayHeaderHost, fields: Iterable[str], schema: SchemaConfig) -> str | None:
    """Only refuse extras. Leave declared fields to the strict row or column mapper."""
    if sink._headers_mode is not HeaderMode.CUSTOM:
        return None
    mapping = sink._headers_custom_mapping
    if mapping is None:
        raise ValueError("CUSTOM header mode requires an explicit headers_custom_mapping dict.")
    missing = sorted(field for field in fields if field not in mapping)
    if not missing:
        return None
    declared = frozenset(field.name for field in schema.fields) if schema.fields else schema.get_effective_required_fields()
    if not declared.isdisjoint(missing):
        return None
    return f"Row has fields without a custom header: {', '.join(missing)}. Add them to `headers`, or remove them before this output."


def fallback_headers(display_map: dict[str, str]) -> dict[str, str]:
    """Only an unmapped field hidden by a display name needs a generated label."""
    hidden = {name: f"{name}__fallback" for name in display_map.values() if name not in display_map}
    return hidden | display_map


def outside_columns_reason(fields: Iterable[str]) -> str:
    return "CSV row contains fields outside the established columns: " + ", ".join(sorted(fields))


class HeaderCollision(ValueError):
    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            f"Header collision: multiple fields map to output key '{key}'. Check display_headers mapping for duplicate targets."
        )


def map_display_row[V](row: dict[str, V], display_map: dict[str, str] | None, *, require_mapping: bool) -> dict[str, V]:
    """Apply one write's resolved names, retaining extra fields on fallback rows."""
    if display_map is None:
        return row
    mapped: dict[str, V] = {}
    for key, value in row.items():
        if require_mapping and key not in display_map:
            raise ValueError(
                f"CUSTOM header mode has no mapping for field '{key}'. "
                f"All fields must be explicitly mapped — silent fallback to normalized "
                f"names risks data corruption in external system handover. "
                f"Mapped fields: {sorted(display_map.keys())}"
            )
        display_key = display_name_for(display_map, key)
        if display_key in mapped:
            raise HeaderCollision(display_key)
        mapped[display_key] = value
    return mapped


def apply_display_headers[V](sink: DisplayHeaderHost, rows: list[dict[str, V]], *, fallback: bool = False) -> list[dict[str, V]]:
    """Apply display header mapping to row keys.

    Args:
        sink: Sink instance with display header state.
        rows: List of row dicts with normalized field names.
        fallback: Keep extra fields carried by a diverted row.

    Returns:
        List of row dicts with display names as keys. If no display headers
        are configured, returns the original rows unchanged.

    Raises:
        ValueError: If multiple fields map to the same output key (collision).
    """
    display_map = get_effective_display_headers(sink)
    if display_map is None:
        return rows

    is_custom = sink._headers_mode == HeaderMode.CUSTOM
    if is_custom and fallback:
        display_map = fallback_headers(display_map)
    return [map_display_row(row, display_map, require_mapping=is_custom and not fallback) for row in rows]
