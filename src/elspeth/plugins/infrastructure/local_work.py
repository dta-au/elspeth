"""An upper bound for local work on one row, from the size limits that are configured."""

from __future__ import annotations

# Far below what a loaded machine reaches. A hung worker is only found later
# when these are too low; a working one loses its row when they are too high.
_SLOWEST_BYTES_PER_SECOND = 100 * 1024
_SLOWEST_ROWS_PER_SECOND = 100


def local_call_seconds(*, input_bytes: int = 0, output_rows: int = 0) -> float:
    """Longest time to read this many bytes and emit this many rows, with the audit records of the rows."""
    return input_bytes / _SLOWEST_BYTES_PER_SECOND + output_rows / _SLOWEST_ROWS_PER_SECOND
