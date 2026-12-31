"""Tests for the Landscape SQLite PRAGMA startup probe (elspeth-458ef96b78).

The Landscape DB is the legal audit record.  Tier-1 doctrine requires that
the durability and concurrency PRAGMAs the audit subsystem depends on are
verified to have actually taken effect at engine creation — if SQLite
silently refuses any of them, we MUST refuse to open the database rather
than record audit events under weaker-than-contracted guarantees.

This module exercises two contracts:

1. **Positive contract** — under normal conditions, a fresh LandscapeDB
   reports the canonical PRAGMA set (WAL + synchronous=FULL +
   foreign_keys=ON + busy_timeout=5000).  This is the happy-path proof
   that the production hook applies what it claims to apply.

2. **Negative contract** — when the configure hook sets
   ``synchronous=NORMAL``, opening the DB raises
   :class:`AuditIntegrityError`.  This is the fault-injection proof that
   the probe will catch a regression in the hook, a future SQLite version
   that silently rejects a PRAGMA, or a downstream caller that overrides
   ``_configure_sqlite``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.interfaces import DBAPIConnection

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from tests.fixtures.sqlite_sync import PlantedSQLiteConnections, assert_planted
from tests.fixtures.sqlite_sync import plant_sqlite_normal_sync as plant_sqlite_normal_sync


class TestPragmaProbePositive:
    """Under normal construction, all four invariants are honoured."""

    @pytest.mark.parametrize("open_db", [LandscapeDB.from_url, LandscapeDB], ids=["from-url", "constructor"])
    def test_file_backed_reports_canonical_pragmas(
        self, tmp_path: Path, open_db: Callable[[str], LandscapeDB], sqlite_starts_at_normal_sync: PlantedSQLiteConnections
    ) -> None:
        """A freshly opened file-backed Landscape DB has WAL + FULL + FK + busy_timeout."""
        db_path = tmp_path / "pragma_probe.db"
        db = open_db(f"sqlite:///{db_path}")
        try:
            with db.connection() as conn:
                assert conn.execute(text("PRAGMA journal_mode")).scalar_one() == "wal"
                assert_planted(sqlite_starts_at_normal_sync, conn.connection.driver_connection)
                assert conn.execute(text("PRAGMA synchronous")).scalar_one() == 2
                assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
                assert conn.execute(text("PRAGMA busy_timeout")).scalar_one() == 5000
        finally:
            db.close()

    def test_memory_backed_reports_canonical_pragmas(self, sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
        """Memory-backed DBs report journal_mode=memory but otherwise match the file contract."""
        db = LandscapeDB.in_memory()
        try:
            with db.connection() as conn:
                # SQLite has no on-disk journal for :memory:; WAL silently
                # downgrades to 'memory'.  The probe accepts that, which
                # this test pins.
                assert conn.execute(text("PRAGMA journal_mode")).scalar_one() == "memory"
                assert_planted(sqlite_starts_at_normal_sync, conn.connection.driver_connection)
                assert conn.execute(text("PRAGMA synchronous")).scalar_one() == 2
                assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
                assert conn.execute(text("PRAGMA busy_timeout")).scalar_one() == 5000
        finally:
            db.close()


class TestPragmaProbeNegative:
    """If the configure hook fails to apply an invariant, opening MUST fail."""

    @pytest.mark.parametrize("memory", [False, True], ids=["file", "memory"])
    def test_normal_synchronous_pragma_raises_audit_integrity_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, memory: bool
    ) -> None:
        """Sabotage the hook to set synchronous=NORMAL; the probe must catch it.

        This is the regression gate the ticket asks for: the probe exists
        precisely so that a buggy/incomplete hook (or a future SQLite that
        silently rejects a PRAGMA) is converted into an immediate refusal
        rather than a silent downgrade of audit-integrity guarantees.
        """

        configure_sqlite = LandscapeDB._configure_sqlite

        def _sabotaged_configure(engine: Engine, *, read_only: bool = False) -> None:
            configure_sqlite(engine, read_only=read_only)

            @event.listens_for(engine, "connect")
            def _hook(dbapi_connection: DBAPIConnection, connection_record: object) -> None:
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA synchronous=NORMAL")
                finally:
                    cursor.close()

        monkeypatch.setattr(LandscapeDB, "_configure_sqlite", staticmethod(_sabotaged_configure))

        with pytest.raises(AuditIntegrityError) as excinfo:
            if memory:
                LandscapeDB.in_memory()
            else:
                LandscapeDB.from_url(f"sqlite:///{tmp_path / 'normal.db'}")

        # Message must name the offending PRAGMA so an operator can act
        # without re-instrumenting.
        msg = str(excinfo.value)
        assert "synchronous" in msg
        assert "'2'" in msg  # expected (FULL)
        assert "'1'" in msg  # observed (NORMAL)

    def test_wrong_busy_timeout_raises_audit_integrity_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hook that sets a non-canonical busy_timeout must also be caught.

        Pinning a second negative case proves the probe checks all four
        invariants, not just synchronous — so a future PRAGMA addition
        that we forget to wire into the hook will be flagged.
        """

        configure_sqlite = LandscapeDB._configure_sqlite

        def _sabotaged_configure(engine: Engine) -> None:
            configure_sqlite(engine)

            @event.listens_for(engine, "connect")
            def _hook(dbapi_connection: DBAPIConnection, connection_record: object) -> None:
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA busy_timeout=42")
                finally:
                    cursor.close()

        monkeypatch.setattr(LandscapeDB, "_configure_sqlite", staticmethod(_sabotaged_configure))

        with pytest.raises(AuditIntegrityError) as excinfo:
            LandscapeDB.in_memory()

        msg = str(excinfo.value)
        assert "busy_timeout" in msg
        assert "'5000'" in msg
        assert "'42'" in msg
