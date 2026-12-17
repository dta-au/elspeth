"""Resource cleanup when the startup probe refuses an engine."""

import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.engine.interfaces import DBAPIConnection

from elspeth.web.sessions import engine as session_engine


@pytest.mark.parametrize(
    ("pragma", "reason"),
    [
        pytest.param(
            "PRAGMA foreign_keys=OFF",
            "rejected PRAGMA foreign_keys=ON (got 0). Refusing to start — Tier 1 integrity requires foreign-key enforcement on SQLite.",
            id="foreign-keys",
        ),
        pytest.param(
            "PRAGMA synchronous=NORMAL",
            "rejected PRAGMA synchronous=FULL (got 1). Refusing to start — writable SQLite connections require full sync.",
            id="synchronous",
        ),
        pytest.param(
            "PRAGMA journal_mode=DELETE",
            "did not enter WAL mode (got 'delete'). Refusing to start — production requires WAL "
            "for concurrent read/write tolerance under the Phase 5b session DB workload.",
            id="wal",
        ),
    ],
)
def test_startup_refusal_disposes_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pragma: str, reason: str) -> None:
    created: list[Engine] = []
    disposed: list[Engine] = []

    def change_pragma(connection: DBAPIConnection, _record: object) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute(pragma)
        finally:
            cursor.close()

    def listens_for(engine: Engine, name: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
        def register(listener: Callable[..., None]) -> Callable[..., None]:
            event.listen(engine, name, listener)
            if name == "connect":
                created.append(engine)
                event.listen(engine, name, change_pragma)
                event.listen(engine, "engine_disposed", disposed.append)
            return listener

        return register

    url = f"sqlite:///{tmp_path / 'startup.db'}"
    message = f"Session engine {make_url(url)!r} {reason}"
    monkeypatch.setattr(session_engine, "event", SimpleNamespace(listens_for=listens_for))
    try:
        with pytest.raises(RuntimeError, match=rf"\A{re.escape(message)}\Z"):
            session_engine.create_session_engine(url)
        assert len(created) == 1
        assert disposed == created
    finally:
        for engine in created:
            engine.dispose()
