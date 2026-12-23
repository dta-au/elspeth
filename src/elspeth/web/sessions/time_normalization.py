"""UTC for times read from the database and for times that a request sends."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime


def restore_utc(value: datetime) -> datetime:
    """SQLite strips timezone information from stored UTC timestamps."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


_FIRST_UTC_INSTANT = datetime.min.replace(tzinfo=UTC)
_LAST_UTC_INSTANT = datetime.max.replace(tzinfo=UTC)


def _utc_instant(value: datetime) -> datetime:
    """Admit an aware body timestamp as the UTC instant the authority stores.

    An offset can carry a representable wall-clock value past the last, or
    before the first, instant a datetime holds (``9999-12-31T23:00-05:00``).
    That instant has no UTC form, so converting it for storage raised
    ``OverflowError`` and the request failed as a 500. Comparing aware
    datetimes never builds the out-of-range value, so the range is checked
    first and the body refused as invalid input.
    """
    if not _FIRST_UTC_INSTANT <= value <= _LAST_UTC_INSTANT:
        raise ValueError("timestamp is outside the range a UTC datetime can represent")
    return value.astimezone(UTC)


UtcInstant = Annotated[AwareDatetime, AfterValidator(_utc_instant)]
