"""The single authority for "what time does the sessions database think it is".

Anything that expires a lease, a handoff or a claim must ask the DATABASE, not
the replica. Two replicas disagree by however far their clocks have drifted,
and a single-use token whose expiry is judged by the redeeming replica's clock
is single-use only as far as that drift allows.

ONE AUTHORITY
-------------
This is the authority for the sessions database's clock. (Membership and
identity keep a literal copy of the per-dialect SQL text because the writer
manifest resolves it in-module; a test pins both equal to this module.)
Every authority that needs "now" calls ``database_now`` (its own query) or
carries ``database_now_column`` (one more column of a SELECT it already
runs) and admits the driver's value with ``database_now_value``. Insert
defaults that stamp a row with the database clock take
``database_now_default``. Nothing else in ``src/elspeth`` may read
``CURRENT_TIMESTAMP`` on SQLite: it truncates to the whole second, so a value
anchored on it can sit up to a second before the work it describes. An
architecture test enforces that.

The return is always aware UTC. An aware non-UTC value (psycopg returns one
from ``clock_timestamp()`` when the session timezone is not UTC) is CONVERTED,
not passed through: a function that promises UTC should return UTC. The
instant is unchanged; only ``tzinfo`` and the fields a formatter or date
bucket would read differ.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import ColumnElement, func, literal_column
from sqlalchemy.engine import Connection

# The select-list form of the same two clock expressions ``database_now``
# executes on its own. A read that needs a row AND the time can carry the
# clock as one more column of its own SELECT instead of paying a second round
# trip; the value still comes from the database (ADR-047) and is admitted by
# ``database_now_value``, so both forms return the same type, zone and
# precision.
#
# SQLite uses ``strftime('%Y-%m-%d %H:%M:%f', 'now')`` rather than
# ``CURRENT_TIMESTAMP``: the latter truncates to the whole second, so a value
# anchored on it (the provider-attempt start that stamps audited call times)
# could sit up to a second before the work it describes. ``%f`` gives
# millisecond precision, the same choice the Landscape clock makes.
#
# ``database_now`` repeats this text as a literal rather than formatting it in:
# the writer manifest proves a forwarded connection read-only from the literal
# SELECT text, and a formatted string cannot be proven. A test pins the two
# spellings equal.
_SQLITE_NOW_EXPRESSION: Final = "strftime('%Y-%m-%d %H:%M:%f', 'now')"
_DATABASE_NOW_EXPRESSIONS: Final[dict[str, str]] = {
    "postgresql": "clock_timestamp()",
    "sqlite": _SQLITE_NOW_EXPRESSION,
}


def database_now_column(dialect_name: str) -> ColumnElement[Any]:
    """Return the database clock as a labelled select-list column.

    The column is untyped on purpose: SQLAlchemy then hands the driver's
    value through unchanged, exactly as ``exec_driver_sql`` does for
    ``database_now``, and ``database_now_value`` admits it. An unsupported
    dialect raises for the same reason ``database_now`` does.
    """
    if dialect_name not in _DATABASE_NOW_EXPRESSIONS:
        raise NotImplementedError(f"sessions database time not implemented for {dialect_name}")
    return literal_column(_DATABASE_NOW_EXPRESSIONS[dialect_name]).label("database_now")


def database_now_default(dialect_name: str) -> ColumnElement[Any]:
    """Return the database clock as an INSERT/UPDATE value expression.

    SQLite gets the millisecond expression ``database_now`` reads, so a row
    stamped by the database and a clock read agree on precision. Every other
    dialect keeps ``CURRENT_TIMESTAMP`` unchanged (PostgreSQL: transaction
    start time, as before; the MySQL family is a supported store for user
    secrets; its reads of these columns do not need sub-second ordering).
    """
    if dialect_name == "sqlite":
        return func.strftime("%Y-%m-%d %H:%M:%f", "now")
    return func.current_timestamp()


def database_now_value(value: object) -> datetime:
    """Admit the driver's clock value as an aware UTC datetime.

    SQLite hands back a string; PostgreSQL hands back a datetime. Exactly
    those two: the driver's value is foreign data, and a subclass of either
    is not something a driver produces.

    Naive values are UTC by construction — SQLite's ``'now'`` time value is
    documented as UTC — so they are stamped, not converted. Aware values are
    CONVERTED, so the return is UTC in fact and not merely in name.
    """
    if type(value) is str:
        value = datetime.fromisoformat(value)
    if type(value) is not datetime:
        raise RuntimeError("sessions database clock returned a non-datetime value")
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def database_now(conn: Connection) -> datetime:
    """Return the sessions database's own current time, in UTC.

    ``clock_timestamp()`` rather than ``now()`` on PostgreSQL: ``now()`` is
    the TRANSACTION start time and is frozen for the transaction's whole
    life, so a long transaction judging an expiry with it would use a
    timestamp from before its own work began.

    The driver's shape is checked per dialect before admission: PostgreSQL
    must return an aware ``datetime`` and SQLite text, anything else raises.
    An unsupported dialect raises rather than falling back to the process
    clock. A silent fallback would read as working while quietly restoring
    the exact drift this function exists to remove.
    """
    dialect = conn.dialect.name
    if dialect == "postgresql":
        value = conn.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        # timestamptz comes back aware; a naive value would be silently read as UTC.
        if type(value) is not datetime:
            raise RuntimeError("sessions database clock returned a non-datetime value on PostgreSQL")
        if value.tzinfo is None or value.utcoffset() is None:
            raise RuntimeError("sessions database clock returned a naive datetime on PostgreSQL")
    elif dialect == "sqlite":
        value = conn.exec_driver_sql("SELECT strftime('%Y-%m-%d %H:%M:%f', 'now')").scalar_one()
        if type(value) is not str:
            raise RuntimeError("sessions database clock returned a non-text value on SQLite")
    else:
        raise NotImplementedError(f"sessions database time not implemented for {dialect}")
    return database_now_value(value)
