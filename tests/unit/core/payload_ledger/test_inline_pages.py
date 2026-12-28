"""A whole page belongs to the transaction that wrote its owners."""

from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.row_references import Uses, settle_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import lowered_sqlite_variable_limit
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.helpers.payload_clock import moved_clock
from tests.helpers.payload_faults import at_owner_commit
from tests.helpers.payload_sqlite import _sqlite_work
from tests.helpers.payload_writes import _another_process, _leader, _leading, owner_uses
from tests.unit.core.payload_ledger.test_inline import Abandon, expected, prepare


def _page(store: RunPayloadStore, rows: dict[str, bytes]) -> dict[str, Uses]:
    return {prefix: uses for name, data in rows.items() for prefix, uses in prepare(store, name, data).items()}


def _assert_all(store: RunPayloadStore, rows: dict[str, bytes]) -> None:
    with _another_process(store.db) as other:
        assert owner_uses(other, "RUN", store.run_id) == {expected(store, name, data) for name, data in rows.items()}


class InlinePageCases:
    @pytest.mark.parametrize("after", [False, True])
    def test_interrupted_commit_and_retry(self, ledger_db: LandscapeDB, tmp_path: Path, after: bool) -> None:
        store, token = _leader(ledger_db, tmp_path)
        rows = {str(i): str(i % 17).encode() for i in range(100)}
        page = _page(store, rows)
        _assert_all(store, {})

        def interrupt() -> None:
            raise Abandon

        with pytest.raises(Abandon), at_owner_commit(ledger_db, interrupt, after=after), _leading(store, token) as conn:
            settle_on(conn, store, page, prior=False)
        _assert_all(store, rows if after else {})
        with _leading(store, token) as conn:
            settle_on(conn, store, page, prior=after)
            settle_on(conn, store, page, prior=False)
        _assert_all(store, rows)

    def test_duplicate_sites_and_conflicting_page(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        first = prepare(store, "existing", b"first")
        with _leading(store, token) as conn:
            settle_on(conn, store, {p: uses * 2 for p, uses in first.items()}, prior=False)
        original = {"existing": b"first"}
        _assert_all(store, original)
        rows = {str(i): b"first" for i in range(100)} | {"existing": b"second"}
        page = _page(store, rows)
        with pytest.raises(IntegrityError), _leading(store, token) as conn:
            settle_on(conn, store, page, prior=False)
        _assert_all(store, original)
        with pytest.raises(AuditIntegrityError), _leading(store, token) as conn:
            settle_on(conn, store, {next(iter(first)): ()}, prior=True)
        rows.update(original)
        page = _page(store, rows)
        with pytest.raises(AuditIntegrityError), _leading(store, token) as conn:
            settle_on(conn, store, page, prior=True)
        _assert_all(store, original)
        with _leading(store, token) as conn:
            settle_on(conn, store, page, prior=False)
        _assert_all(store, rows)

    def test_statement_cost_independent_of_length_and_history(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        counts = []
        rows: dict[str, bytes] = {}
        for number, size in enumerate((1, 100, 100, 1)):
            batch = {f"{number}/{i}": str(i).encode() for i in range(size)}
            page = _page(store, batch)
            statements: list[str] = []

            def sent(_conn: object, _cursor: object, sql: str, *args: object, observed: list[str] = statements) -> None:
                observed.append(sql)

            with _leading(store, token) as conn:
                event.listen(conn, "before_cursor_execute", sent)
                settle_on(conn, store, page, prior=False)
                event.remove(conn, "before_cursor_execute", sent)
            counts.append(len(statements))
            rows.update(batch)
            _assert_all(store, rows)
        assert counts[0] > 0 and len(set(counts)) == 1, counts

    def test_slow_files_each_get_their_own_budget(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        rows = {str(i): str(i).encode() for i in range(100)}
        install = files.install
        with moved_clock() as clock:

            def slow(*args: Any, **kwargs: Any) -> None:
                install(*args, **kwargs)
                clock.ahead += timedelta(seconds=10)

            with patch.object(files, "install", slow):
                page = _page(store, rows)
            assert clock.ahead == timedelta(seconds=1000)
            _assert_all(store, {})
            with _leading(store, token) as conn:
                settle_on(conn, store, page, prior=False)
        _assert_all(store, rows)


class TestSQLiteInlinePages(InlinePageCases):
    def test_full_page_under_traditional_bind_limit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with lowered_sqlite_variable_limit(monkeypatch, 999), LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
            store, token = _leader(db, tmp_path)
            rows = {str(i): str(i).encode() for i in range(201)}
            page = _page(store, rows)
            with _leading(store, token) as conn:
                settle_on(conn, store, page, prior=False)
            with _leading(store, token) as conn:
                settle_on(conn, store, page, prior=True)
            _assert_all(store, rows)

    def test_handled_insert_failure_cannot_leave_a_partial_page(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        rows = {str(i): str(i).encode() for i in range(100)}
        page = _page(store, rows)
        last = max(use.site for uses in page.values() for use in uses)
        with _leading(store, token) as conn:
            conn.exec_driver_sql(
                f"CREATE TEMP TRIGGER refuse_last BEFORE INSERT ON payload_uses WHEN NEW.site='{last}' BEGIN SELECT RAISE(ABORT,'last insert'); END"
            )
            with pytest.raises(IntegrityError, match="last insert"):
                settle_on(conn, store, page, prior=False)
            conn.exec_driver_sql("DROP TRIGGER refuse_last")
        _assert_all(store, {})
        with _leading(store, token) as conn:
            settle_on(conn, store, page, prior=False)
        _assert_all(store, rows)

    def test_single_site_read_and_insert_do_not_scan_the_run(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        costs = []
        rows: dict[str, bytes] = {}
        for size in (100, 2500):
            batch = {str(i): b"shared" for i in range(size) if str(i) not in rows}
            page = _page(store, batch)
            with _leading(store, token) as conn:
                settle_on(conn, store, page, prior=False)
            rows.update(batch)
            name = f"probe-{size}"
            probe = prepare(store, name, b"shared")
            with _leading(store, token) as conn:
                with _sqlite_work(conn) as work:
                    settle_on(conn, store, probe, prior=False)
                    settle_on(conn, store, probe, prior=True)
                costs.append(work.steps)
            rows[name] = b"shared"
            _assert_all(store, rows)
        assert 0 < costs[1] < 2 * costs[0], costs
