"""An upper bound for local work on one row, from the size limits that are configured."""

from __future__ import annotations

# Assumed, not measured: rates that even an overloaded machine with payloads on
# a network drive should exceed. If they are too high, a working row can go to
# a second worker; if they are too low, only a hung worker is found later.
ASSUMED_SLOWEST_BYTES_PER_SECOND = 100 * 1024
ASSUMED_SLOWEST_ROWS_PER_SECOND = 100


def local_call_seconds(*, input_bytes: int = 0, output_rows: int = 0) -> float:
    """Longest time to read or store this many bytes and emit this many rows, with the audit records of the rows."""
    return input_bytes / ASSUMED_SLOWEST_BYTES_PER_SECOND + output_rows / ASSUMED_SLOWEST_ROWS_PER_SECOND
