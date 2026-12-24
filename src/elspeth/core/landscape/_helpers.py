"""Common helper functions for landscape modules.

These are extracted from recorder.py to be shared across landscape modules.
"""

import hashlib
from datetime import UTC, datetime

from elspeth.core.ids import generate_id

__all__ = ["generate_id", "mismatch_diagnostic_value", "now"]

# Fields of an audit record that carry free text. A mismatch message names the
# field and gives the size and digest of the text on each side.
_FREE_TEXT_MISMATCH_FIELDS = frozenset(
    {
        "context_after_json",
        "context_before_json",
        "error_json",
        "pending_error_message",
        "row_payload_json",
        "success_reason_json",
    }
)


def now() -> datetime:
    """Get current UTC timestamp."""
    return datetime.now(UTC)


def mismatch_diagnostic_value(field_name: str, value: object) -> object:
    """Return what a mismatch message reports for one side of a compared field."""
    if field_name not in _FREE_TEXT_MISMATCH_FIELDS:
        return value
    if value is None:
        return "<redacted none>"
    encoded = str(value).encode("utf-8", errors="replace")
    return f"<redacted bytes={len(encoded)} sha256={hashlib.sha256(encoded).hexdigest()}>"
