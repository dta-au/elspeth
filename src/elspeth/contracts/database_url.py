"""Database URL format validation for fail-fast config checking.

Shared between core/config.py and web/config.py to prevent validation
pattern drift — both subsystems must reject malformed URLs identically.
"""

from __future__ import annotations

from enum import StrEnum
from unicodedata import category

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from elspeth.contracts.database_dialect import DATABASE_DRIVERS


class DatabaseURLRejection(StrEnum):
    UNSUPPORTED_DRIVER = "unsupported_driver"
    BLANK = "blank"
    MALFORMED = "malformed"
    BAD_PORT = "bad_port"
    MISSING_DRIVER = "missing_driver"

    @property
    def marker(self) -> str:
        return f"<invalid database URL ({self.value})>"


class InvalidDatabaseURL(ValueError):
    """A database URL rejection carries only an owned category and its fixed diagnostic."""

    reason: DatabaseURLRejection

    def __init__(self, reason: DatabaseURLRejection) -> None:
        if type(reason) is not DatabaseURLRejection:
            raise TypeError("Expected a database URL rejection category")
        self.reason = reason
        if reason is DatabaseURLRejection.BLANK:
            message = "database URL must not be blank (omit the field to use the default)"
        else:
            message = f"invalid database URL format: {reason.value}"
        super().__init__(message)

    def __reduce__(self) -> tuple[type[InvalidDatabaseURL], tuple[DatabaseURLRejection]]:
        return type(self), (self.reason,)


def _is_malformed(parsed: URL) -> bool:
    """Check authority and parameter syntax before rendering a database target."""
    if parsed.host is not None and "@" in parsed.host:
        return True
    # Edge whitespace and = ; { } belong to connection-string syntax, never to a parameter name.
    return any(key != key.strip() or any(char in "=;{}" or category(char) == "Cc" for char in key) for key in parsed.query)


def parse_database_url(url: str) -> URL:
    """Parse a database URL and report input errors by category."""
    if not url.strip():
        raise InvalidDatabaseURL(DatabaseURLRejection.BLANK)
    try:
        parsed = make_url(url)
    except ArgumentError:
        reason = DatabaseURLRejection.MISSING_DRIVER if url.startswith("://") else DatabaseURLRejection.MALFORMED
    except ValueError:
        # SQLAlchemy converts the port to int in _parse_url or URL.create.
        reason = DatabaseURLRejection.BAD_PORT
    else:
        if not parsed.drivername:
            reason = DatabaseURLRejection.MISSING_DRIVER
        elif parsed.drivername not in DATABASE_DRIVERS:
            reason = DatabaseURLRejection.UNSUPPORTED_DRIVER
        elif _is_malformed(parsed):
            reason = DatabaseURLRejection.MALFORMED
        else:
            return parsed
    raise InvalidDatabaseURL(reason) from None


def database_url_location(url: str, *, sqlite_path: bool = False) -> str:
    """Render the configured target for an operator message."""
    from elspeth.contracts.url import _scrub_database_query

    parsed, _ = _scrub_database_query(parse_database_url(url))
    if sqlite_path and parsed.get_backend_name() == "sqlite" and parsed.database:
        return parsed.database
    return parsed.set(query={}).render_as_string()


def validate_database_url_format(url: str) -> str:
    """Require a nonblank, parseable URL with a driver and preserve the original spelling."""
    parse_database_url(url)
    return url
