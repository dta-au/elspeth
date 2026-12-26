"""Since when a run waits for the audit database, told from what the database says now."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from elspeth.web.execution import audit_waits
from elspeth.web.execution.audit_waits import AuditWaits

_POSTGRES = "postgresql+psycopg2://nobody@127.0.0.1:1/none"
_START = datetime(2026, 3, 4, 14, 32, tzinfo=UTC)


class _Clock:
    """One clock for the wall time and the running time of the module."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.seconds = 1000.0
        wall = SimpleNamespace(now=lambda _zone: _START + timedelta(seconds=self.seconds - 1000.0))
        monkeypatch.setattr(audit_waits, "datetime", wall)
        monkeypatch.setattr(audit_waits, "monotonic", lambda: self.seconds)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    yield _Clock(monkeypatch)


def _told(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, waits: list[tuple[float, float]], until: float, *, url: str = _POSTGRES
) -> list[tuple[float, float | None]]:
    """What a listener is told while the run waits in these spans, each time it changes, as seconds from the start."""
    asked: list[float] = []

    def seconds_waited(self: AuditWaits, run_id: str) -> float | None:
        now = clock.seconds - 1000.0
        asked.append(now)
        # Two readings of one wait differ a little.
        return next((now - begin + 0.01 * (len(asked) % 3) for begin, end in waits if begin <= now < end), None)

    monkeypatch.setattr(AuditWaits, "_seconds_waited", seconds_waited)
    subject, said, last = AuditWaits(url), [], None
    while clock.seconds - 1000.0 < until:
        since = subject.since("run")
        # A second listener of the same run costs nothing and is told the same.
        assert subject.since("run") == since
        if since != last:
            said.append((clock.seconds - 1000.0, None if since is None else round((since - _START).total_seconds())))
            last = since
        clock.seconds += 0.5
    assert len(asked) <= until / 2 + 1
    return said


def test_a_short_wait_is_not_told(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    assert _told(monkeypatch, clock, [(3, 7)], 30) == []


@pytest.mark.parametrize(("url", "gone_within"), [("sqlite:///audit.db", 2), (_POSTGRES, 7)], ids=["sqlite", "postgresql"])
def test_a_long_wait_is_told_with_one_beginning_and_goes_away(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, url: str, gone_within: int
) -> None:
    ((began, since), (ended, nothing)) = _told(monkeypatch, clock, [(3, 103)], 130, url=url)
    assert since == 3 and 8 <= began <= 10
    assert nothing is None and 103 <= ended <= 103 + gone_within


def test_the_pieces_of_one_wait_are_one_wait(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    """A payload step on PostgreSQL asks for 5 s, pauses for up to one and asks again."""
    pieces = [(3 + 6.0 * n, 3 + 6.0 * n + 5.0) for n in range(15)]
    ((_, since), (_, nothing)) = _told(monkeypatch, clock, pieces, 130)
    assert since == 3 and nothing is None


def test_many_short_waits_are_not_one_long_wait(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    """Two programs that work side by side wait for each other all the time."""
    assert _told(monkeypatch, clock, [(3 + 2.0 * n, 3 + 2.0 * n + 1.5) for n in range(40)], 100) == []


def test_a_database_that_does_not_answer_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object) -> float:
        raise OperationalError("SELECT", {}, Exception("away"))

    subject = AuditWaits(_POSTGRES)
    try:
        assert subject.since("run") is None
        monkeypatch.setattr(audit_waits, "longest_wait_of_run", refuse)
        assert subject.since("other") is None
    finally:
        subject.close()


def test_a_run_nobody_asks_about_is_forgotten(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    subject = AuditWaits("sqlite:///audit.db")
    for number in range(50):
        subject.since(str(number))
        clock.seconds += 30
    assert len(subject._seen) <= 3
