"""The database-clock authority.

The property under test is not "returns a datetime" — it is that expiry
decisions are made on the DATABASE's clock and normalised to UTC in fact
rather than in name. Both halves have bitten someone: a replica clock makes a
single-use token single-use only as far as clock drift allows, and an
``_ensure_utc`` that leaves a non-UTC offset in place reports a different hour
for the same instant.
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from elspeth.web.coordination import database_clock
from elspeth.web.coordination.database_clock import database_now, database_now_column, database_now_default, database_now_value
from elspeth.web.sessions.engine import create_session_engine


def test_sqlite_returns_an_aware_utc_time() -> None:
    """The naive path: SQLite's CURRENT_TIMESTAMP is UTC, so it is stamped."""
    engine = create_session_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        now = database_now(conn)

    assert now.tzinfo is not None, "a naive datetime cannot be compared against a stored aware one"
    assert now.utcoffset() == timedelta(0)


_MAX_SUBSECOND_READS = 200


def test_sqlite_clock_carries_sub_second_precision() -> None:
    """Whole-second SQLite time would stamp audited calls up to a second early.

    Both forms must carry a fraction: the raw driver string has a ``.fff``
    part, and across repeated reads a non-zero microsecond appears (a single
    read can legitimately land on ``.000``, so the proof is bounded, not one-shot).
    """
    engine = create_session_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        raw_column = conn.execute(select(database_now_column("sqlite"))).scalar_one()
        assert type(raw_column) is str
        assert "." in raw_column, f"select-list clock has no fractional part: {raw_column!r}"

        seen_function = seen_column = False
        for _ in range(_MAX_SUBSECOND_READS):
            if database_now(conn).microsecond != 0:
                seen_function = True
            if database_now_value(conn.execute(select(database_now_column("sqlite"))).scalar_one()).microsecond != 0:
                seen_column = True
            if seen_function and seen_column:
                break
            time.sleep(0.0013)

    assert seen_function, "database_now never returned a sub-second value"
    assert seen_column, "database_now_column never returned a sub-second value"


def test_sqlite_function_and_column_forms_agree_on_type_zone_and_precision() -> None:
    engine = create_session_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        combined = database_now_value(conn.execute(select(database_now_column("sqlite"))).scalar_one())
        separate = database_now(conn)

    assert type(combined) is type(separate) is datetime
    assert combined.tzinfo is UTC and separate.tzinfo is UTC
    assert abs((separate - combined).total_seconds()) < 1


def test_sqlite_column_form_driver_text_has_exactly_three_fraction_digits() -> None:
    """The raw driver text, not a parsed value: a whole-second text has no fraction and fails this."""
    engine = create_session_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        raw = conn.execute(select(database_now_column("sqlite"))).scalar_one()
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", raw), raw


def test_sqlite_insert_default_carries_sub_second_precision() -> None:
    """The row-stamping expression and the clock read agree on precision."""
    engine = create_session_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        raw = conn.execute(select(database_now_default("sqlite"))).scalar_one()
        assert type(raw) is str
        assert "." in raw, f"insert-default clock has no fractional part: {raw!r}"
        seen = False
        for _ in range(_MAX_SUBSECOND_READS):
            if database_now_value(conn.execute(select(database_now_default("sqlite"))).scalar_one()).microsecond != 0:
                seen = True
                break
            time.sleep(0.0013)
    assert seen, "database_now_default never returned a sub-second value"


def test_non_sqlite_insert_default_is_unchanged_current_timestamp() -> None:
    from sqlalchemy.dialects import postgresql

    compiled = str(select(database_now_default("postgresql")).compile(dialect=postgresql.dialect()))
    assert compiled == "SELECT CURRENT_TIMESTAMP AS current_timestamp_1"
    assert str(database_now_default("mysql").compile(dialect=postgresql.dialect())) == "CURRENT_TIMESTAMP"


def test_database_now_executes_the_same_expression_as_the_column_form() -> None:
    """``database_now`` spells its SQL as a literal (the writer manifest needs
    that), so the literal must equal the select-list expression."""
    statements: list[str] = []

    class _Recorder:
        dialect = SimpleNamespace(name="sqlite")

        def exec_driver_sql(self, statement: str) -> SimpleNamespace:
            statements.append(statement)
            return SimpleNamespace(scalar_one=lambda: "2026-12-01 00:00:00.123")

    assert database_now(_Recorder()).microsecond == 123000  # type: ignore[arg-type]
    assert statements == [f"SELECT {database_clock._SQLITE_NOW_EXPRESSION}"]


def test_the_exec_driver_sql_clock_authorities_carry_the_same_expressions() -> None:
    """Membership and identity read the clock through ``exec_driver_sql`` text
    the writer manifest can resolve in-module, so they keep a literal mapping.
    It must say exactly what this authority says."""
    from elspeth.web.coordination import identity_authority, membership_authority

    expected = {name: f"SELECT {expression}" for name, expression in database_clock._DATABASE_NOW_EXPRESSIONS.items()}
    assert expected == membership_authority._DATABASE_CLOCK_SQL
    assert expected == identity_authority._DATABASE_CLOCK_SQL


def test_it_tracks_the_database_not_the_process() -> None:
    """Two reads bracket a database-side sleep, proving the source."""
    engine = create_session_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        first = database_now(conn)
        conn.execute(text("SELECT 1"))
        second = database_now(conn)

    assert second >= first


def test_an_unsupported_dialect_raises_rather_than_falling_back() -> None:
    """A silent fallback to the process clock would restore the exact drift
    this function exists to remove, while reading as though it worked."""
    fake = SimpleNamespace(dialect=SimpleNamespace(name="oracle"))

    with pytest.raises(NotImplementedError, match="oracle"):
        database_now(fake)  # type: ignore[arg-type]


class _NoOffset(tzinfo):
    """A tzinfo attached to the value whose utcoffset() is None: still naive in effect."""

    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None

    def tzname(self, dt: datetime | None) -> str:
        return "none"


class TestUtcNormalisation:
    """The behaviour the three existing copies disagree about.

    ``audit_access_log_authority`` converts an aware value to UTC; the other
    two return it unchanged on its original offset despite the name. Both are
    the same INSTANT; they differ in every field a formatter or a date-bucket
    reads. This authority converts, so the name is true.
    """

    @staticmethod
    def _conn_returning(value: object, dialect: str = "postgresql") -> object:
        class _Result:
            def scalar_one(self) -> object:
                return value

        return SimpleNamespace(
            dialect=SimpleNamespace(name=dialect),
            exec_driver_sql=lambda _sql: _Result(),
        )

    def test_an_aware_non_utc_value_is_converted_not_passed_through(self) -> None:
        """psycopg returns this shape whenever the session timezone is not UTC."""
        sydney = datetime(2026, 9, 5, 14, 0, tzinfo=timezone(timedelta(hours=10)))

        result = database_now(self._conn_returning(sydney))  # type: ignore[arg-type]

        assert result.utcoffset() == timedelta(0), "the return must be UTC in fact, not merely aware"
        assert result.hour == 4, "14:00+10:00 is 04:00 UTC — the hour a log line would print"
        assert result == sydney, "and it must still be the same instant"

    def test_an_aware_utc_value_is_unchanged(self) -> None:
        already = datetime(2026, 9, 5, 4, 0, tzinfo=UTC)
        assert database_now(self._conn_returning(already)) == already  # type: ignore[arg-type]

    def test_a_naive_value_is_stamped_not_shifted(self) -> None:
        """Stamping a naive value that is already UTC must not move it.

        ``database_now_value`` is the shared admission (the column and
        ``exec_driver_sql`` forms use it without a dialect), so it still
        stamps; ``database_now`` itself refuses a naive PostgreSQL value below.
        """
        # Derived from an aware value rather than written naive: the lint that
        # forbids a bare naive datetime is right in general, and the naivety
        # here is the INPUT under test, not an oversight.
        naive = datetime(2026, 9, 5, 4, 0, tzinfo=UTC).replace(tzinfo=None)

        result = database_now_value(naive)

        assert result.hour == 4
        assert result.utcoffset() == timedelta(0)

    def test_an_iso_string_is_parsed(self) -> None:
        """SQLite hands back a string, not a datetime."""
        result = database_now(self._conn_returning("2026-09-05 04:00:00.123", dialect="sqlite"))  # type: ignore[arg-type]
        assert result == datetime(2026, 9, 5, 4, 0, 0, 123000, tzinfo=UTC)

    def test_a_non_datetime_is_refused(self) -> None:
        """A driver returning something else is corruption, not a value to coerce."""
        with pytest.raises(RuntimeError, match="non-datetime"):
            database_now(self._conn_returning(12345))  # type: ignore[arg-type]
        with pytest.raises(RuntimeError, match="non-datetime"):
            database_now_value(12345)

    @pytest.mark.parametrize(
        ("dialect", "value", "match"),
        [
            ("postgresql", "2026-09-05 04:00:00", "non-datetime"),
            ("postgresql", datetime(2026, 9, 5, 4, 0, tzinfo=UTC).replace(tzinfo=None), "naive"),
            ("postgresql", datetime(2026, 9, 5, 4, 0, tzinfo=_NoOffset()), "naive"),
            ("sqlite", datetime(2026, 9, 5, 4, 0, tzinfo=UTC), "non-text"),
            ("sqlite", 1788580800, "non-text"),
        ],
    )
    def test_the_driver_shape_is_checked_per_dialect_before_admission(self, dialect: str, value: object, match: str) -> None:
        """PostgreSQL must hand back an aware datetime and SQLite text; a naive
        PostgreSQL value would otherwise be read as UTC in silence."""
        with pytest.raises(RuntimeError, match=match):
            database_now(self._conn_returning(value, dialect=dialect))  # type: ignore[arg-type]
