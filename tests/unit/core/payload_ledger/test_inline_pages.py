"""An executing RUN publishes a page of records together: one proof, one decision, one set of inserts."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.payload_admission import SealedAttempt
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAttemptError, PayloadPublicationError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    payload_acquisitions_table,
    payload_attempts_table,
    payload_audit_events_table,
    payload_claims_table,
    payload_digests_table,
    payload_manifest_members_table,
    payload_obligations_table,
    payload_publications_table,
)
from elspeth.core.payload_ledger import inline, runtime
from elspeth.core.payload_ledger.protection import PayloadProtectionError
from elspeth.core.payload_ledger.publication import matches_publication_on
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore, publish_page_on, require_prior_page_on
from elspeth.core.payload_ledger.store import LedgerStore
from tests.fixtures.landscape import lowered_sqlite_variable_limit
from tests.unit.core.payload_ledger import test_runtime as runtime_cases
from tests.unit.core.payload_ledger.test_inline import _leader, _leading
from tests.unit.core.payload_ledger.test_pins import _freeze

ledger_db = runtime_cases.ledger_db

_PAGE = 100
_TABLES = (
    payload_digests_table,
    payload_audit_events_table,
    payload_attempts_table,
    payload_manifest_members_table,
    payload_acquisitions_table,
    payload_claims_table,
    payload_publications_table,
    payload_obligations_table,
)


def _rows(db: LandscapeDB) -> dict[str, int]:
    with db.read_only_connection() as conn:
        return {table.name: conn.scalar(select(func.count()).select_from(table)) or 0 for table in _TABLES}


def _record(store: RunPayloadStore, content: bytes, name: str) -> RunPayloadPublication:
    return _naming(store, store.store(content), name)


def _naming(store: RunPayloadStore, ref: str, name: str) -> RunPayloadPublication:
    return store.prepare(
        (PayloadAssociation("field", ref, True),),
        operation_id=f"op-{name}",
        publication_id=f"pub-{name}",
        owner_table="rows",
        owner_key=name,
    )


def _publish_page(store: RunPayloadStore, token: CoordinationToken, page: tuple[RunPayloadPublication, ...]) -> None:
    with _leading(store, token) as conn:
        publish_page_on(conn, page)


def _matching(db: LandscapeDB, page: tuple[RunPayloadPublication, ...]) -> list[bool]:
    with db.read_only_connection() as conn:
        return [matches_publication_on(conn, publication.receipt) for publication in page]


@contextmanager
def _statements(db: LandscapeDB) -> Iterator[list[str]]:
    """Every statement that reaches the driver, also each page of a multi-row insert."""
    seen: list[str] = []

    def note(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        seen.append(statement)

    event.listen(db.engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(db.engine, "before_cursor_execute", note)


@dataclass(frozen=True)
class _Mixed:
    """A page with new payloads, a payload named twice, registered payloads and one earlier publication."""

    store: RunPayloadStore
    token: CoordinationToken
    page: tuple[RunPayloadPublication, ...]
    gained: dict[str, int]


def _mixed(db: LandscapeDB, tmp_path: Path) -> _Mixed:
    store, token = _leader(db, tmp_path)
    page = []
    earlier: list[RunPayloadPublication] = []
    for index in range(_PAGE):
        # The first, the middle and the last member are new, and so is most of the rest.
        content = f"new {index}".encode()
        if index in (20, 21):
            content = b"new, named twice"
        known = index in (10, 60, 90)
        if known:
            content = f"known {index}".encode()
            earlier.append(_record(store, content, f"earlier-{index}"))
        page.append(_record(store, content, str(index)))
    _publish_page(store, token, tuple(earlier))
    _publish_page(store, token, (page[60],))
    # Member 60 was published here. Member 20 was registered when 21 named the same new content.
    # The members 10 and 90 bring an attempt of their own on a payload that has its digest row.
    attempts = _PAGE - 2
    gained = dict.fromkeys((table.name for table in _TABLES), attempts)
    gained |= dict.fromkeys((payload_digests_table.name, payload_audit_events_table.name), attempts - 3)
    gained |= dict.fromkeys((payload_publications_table.name, payload_obligations_table.name), _PAGE - 1)
    return _Mixed(store, token, tuple(page), gained)


def _wrong_incarnation(publication: RunPayloadPublication) -> tuple[SealedAttempt, ...]:
    (seal,) = publication.seals
    return (replace(seal, members=(replace(seal.members[0], incarnation=2),)),)


def _wrong_attempt(publication: RunPayloadPublication) -> tuple[SealedAttempt, ...]:
    (seal,) = publication.seals
    return (replace(seal, attempt_id="0" * 32, members=tuple(replace(m, attempt_id="0" * 32) for m in seal.members)),)


def _with_seals(publication: RunPayloadPublication, seals: tuple[SealedAttempt, ...]) -> RunPayloadPublication:
    """The publication that ``seals`` would give, so that only the check of the seals can refuse it."""
    receipt = publication.receipt
    ledger = publication._ledger
    changed = runtime.prepare_receipt(
        ledger.binding,
        ledger.authority,
        publication_id=receipt.publication_id,
        operation_id=receipt.operation_id,
        owner_table=receipt.owner_table,
        owner_key=receipt.owner_key,
        seals=seals,
        associations=receipt.associations,
        source_load=receipt.source_load,
    )
    return replace(publication, seals=seals, receipt=changed)


class InlinePageCases:
    """The database fixture belongs to the class that runs these."""

    @pytest.mark.parametrize("wrong", [_wrong_incarnation, _wrong_attempt], ids=["changed seal", "unknown attempt"])
    @pytest.mark.parametrize("place", [0, 50, _PAGE - 1], ids=["first", "middle", "last"])
    def test_one_wrong_seal_refuses_a_mixed_page_and_leaves_nothing(
        self, ledger_db: LandscapeDB, tmp_path: Path, place: int, wrong: Callable[[RunPayloadPublication], tuple[SealedAttempt, ...]]
    ) -> None:
        mixed = _mixed(ledger_db, tmp_path)
        before = _rows(ledger_db)
        spoiled = _with_seals(mixed.page[place], wrong(mixed.page[place]))
        page = (*mixed.page[:place], spoiled, *mixed.page[place + 1 :])
        with pytest.raises(PayloadAttemptError) as alone, _leading(mixed.store, mixed.token) as conn:
            spoiled.publish_on(conn)
        for paged in (publish_page_on, require_prior_page_on):
            with pytest.raises(PayloadAttemptError) as refused, _leading(mixed.store, mixed.token) as conn:
                paged(conn, page)
            # The page is refused for the same reason as its member alone.
            assert (type(refused.value), str(refused.value)) == (type(alone.value), str(alone.value))
            assert _rows(ledger_db) == before
        # The refusal used nothing up: the page as it was prepared is recorded whole.
        _publish_page(mixed.store, mixed.token, mixed.page)
        assert all(_matching(ledger_db, mixed.page))

    def test_a_mixed_page_records_each_payload_once_and_each_publication(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        mixed = _mixed(ledger_db, tmp_path)
        before = _rows(ledger_db)
        _publish_page(mixed.store, mixed.token, mixed.page)
        after = _rows(ledger_db)
        assert all(_matching(ledger_db, mixed.page))
        assert {name: after[name] - before[name] for name in before} == mixed.gained
        with _leading(mixed.store, mixed.token) as conn:
            require_prior_page_on(conn, mixed.page)
        assert _rows(ledger_db) == after

    @pytest.mark.parametrize("committed", [True, False], ids=["reply-lost", "commit-failed"])
    def test_a_page_whose_commit_answer_is_lost_is_repeated_to_the_same_records(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
    ) -> None:
        mixed = _mixed(ledger_db, tmp_path)
        before = _rows(ledger_db)
        commit = ledger_db.engine.dialect.do_commit
        armed = [True]

        def lose_the_answer(raw: Any) -> None:
            if armed:
                armed.clear()
                if committed:
                    commit(raw)
                raise OperationalError("COMMIT", {}, ConnectionResetError("reply lost"), connection_invalidated=True)
            commit(raw)

        with pytest.raises(OperationalError, match="reply lost"), _leading(mixed.store, mixed.token) as conn:
            publish_page_on(conn, mixed.page)
            monkeypatch.setattr(ledger_db.engine.dialect, "do_commit", lose_the_answer)
        assert not armed
        lost = _rows(ledger_db)
        assert (lost != before) is committed
        _publish_page(mixed.store, mixed.token, mixed.page)
        repeated = _rows(ledger_db)
        assert all(_matching(ledger_db, mixed.page))
        # All of the page or nothing of it was there, and the repeat ends at the same count in both cases.
        assert not committed or repeated == lost
        assert {name: repeated[name] - before[name] for name in before} == mixed.gained

    def test_a_page_costs_the_same_statements_for_any_length_and_late_in_a_run(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        sent: dict[str, int] = {}

        def measure(name: str, count: int) -> None:
            page = tuple(_record(store, f"{name} {index}".encode(), f"{name}-{index}") for index in range(count))
            with _leading(store, token) as conn, _statements(ledger_db) as statements:
                publish_page_on(conn, page)
            assert all(_matching(ledger_db, page))
            sent[name] = len(statements)

        measure("two", 2)
        # As many rows as every multi-row insert of a page takes in one statement.
        measure("ninety", 90)
        measure("full", _PAGE)
        for index in range(5):
            measure(f"more-{index}", _PAGE)
        measure("late", _PAGE)
        assert 0 < sent["two"] == sent["ninety"]
        # A full page needs a second statement for at most each of the five inserts that return their rows.
        assert sent["ninety"] < sent["full"] <= sent["ninety"] + 5
        assert {count for name, count in sent.items() if name.startswith(("full", "more", "late"))} == {sent["full"]}

    def test_payloads_of_one_page_are_read_in_bounded_parts(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """A record can name several payloads, so a page of records can name more than one read may."""
        store, token = _leader(ledger_db, tmp_path)
        page = []
        for index in range(60):
            refs = [store.store(f"payload {index} {part}".encode()) for part in range(3)]
            page.append(
                store.prepare(
                    tuple(PayloadAssociation(f"field-{part}", ref, True) for part, ref in enumerate(refs)),
                    operation_id=f"op-{index}",
                    publication_id=f"pub-{index}",
                    owner_table="rows",
                    owner_key=str(index),
                )
            )
        with patch.object(inline, "decide_on", wraps=inline.decide_on) as decided:
            _publish_page(store, token, tuple(page))
        assert [len(call.args[3]) for call in decided.call_args_list] == [33, 27]
        assert all(_matching(ledger_db, tuple(page)))

    def test_two_records_of_one_page_that_name_one_staged_payload_register_it_once(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _rows(ledger_db)
        ref = store.store(b"new, in two records")
        page = tuple(_naming(store, ref, name) for name in ("one", "two"))
        (seal,) = page[0].seals
        assert page[1].seals == (seal,), "both records rest on the same staged attempt"
        _publish_page(store, token, page)
        assert all(_matching(ledger_db, page))
        after = _rows(ledger_db)
        assert {name: after[name] - before[name] for name in before} == {
            table.name: 2 if table in (payload_publications_table, payload_obligations_table) else 1 for table in _TABLES
        }

    def test_an_earlier_publication_of_one_record_never_stands_for_another(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Whether a record was published before is decided for each record of the page, not for the page."""
        store, token = _leader(ledger_db, tmp_path)
        page = tuple(_record(store, f"new {index}".encode(), str(index)) for index in range(3))
        _publish_page(store, token, page[1:2])
        with pytest.raises(PayloadPublicationError), _leading(store, token) as conn:
            require_prior_page_on(conn, page)
        assert _matching(ledger_db, page) == [False, True, False]
        _publish_page(store, token, page)
        assert _matching(ledger_db, page) == [True, True, True]

    def test_a_payload_that_retention_took_refuses_the_page_and_the_refusal_names_its_record(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        page = tuple(_record(store, f"new {index}".encode(), str(index)) for index in range(3))
        with ledger_db.write_connection() as conn:
            _freeze(conn, store.binding, page[1].receipt.associations[0].sha256, 1)
        before = _rows(ledger_db)
        refused = []
        # Alone in the same transaction, the record would have ended the whole write too.
        for paged in ((page[1],), page):
            with pytest.raises(inline.PayloadRegistrationRace) as raised, _leading(store, token) as conn:
                publish_page_on(conn, paged)
            refused.append(str(raised.value))
        assert refused == ["Payload was frozen for retention after staging: rows 1"] * 2
        assert _rows(ledger_db) == before
        # The other records are not touched by it.
        _publish_page(store, token, (page[0], page[2]))
        assert _matching(ledger_db, page) == [True, False, True]

    def test_every_payload_of_a_page_has_the_whole_time_for_its_file(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        page = tuple(_record(store, f"new {index}".encode(), str(index)) for index in range(5))
        budget = store._ledger.limits.statement_timeout_ms / 1000
        left: list[float] = []
        current = inline._current

        def slow(ledger: LedgerStore, entry: inline.Staged, *, deadline: float) -> bool:
            left.append(deadline - monotonic())
            sleep(0.2)
            return current(ledger, entry, deadline=deadline)

        with patch.object(inline, "_current", slow):
            _publish_page(store, token, page)
        assert len(left) == 5
        assert min(left) > budget - 0.2, "the time that one file takes is not taken from the next one"

    def test_validating_a_staged_publication_writes_nothing(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        publication = _record(store, b"validated", "one")
        before = _rows(ledger_db)
        with _leading(store, token) as conn, _statements(ledger_db) as statements:
            publication.validate_on(conn)
            sent = list(statements)
        assert sent and not [text for text in sent if text.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "SAVEPOINT"))]
        assert _rows(ledger_db) == before
        _publish_page(store, token, (publication,))
        assert _matching(ledger_db, (publication,)) == [True]

    def test_a_page_takes_distinct_publications_only(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        one = _record(store, b"one", "one")
        before = _rows(ledger_db)
        for page in ((one, one), (one, _with_name(one, "two", operation="op-one"))):
            with (
                pytest.raises(PayloadPublicationError, match="bounded page of distinct publications"),
                _leading(store, token) as conn,
            ):
                publish_page_on(conn, page)
        assert _rows(ledger_db) == before
        # A longer page is read and written in parts.
        many = tuple(_with_name(one, str(index)) for index in range(_PAGE + 1))
        _publish_page(store, token, many)
        assert all(_matching(ledger_db, many))

    @pytest.mark.parametrize("registered", [0, 1])
    def test_a_registered_payload_does_not_hide_another_that_is_frozen(
        self, ledger_db: LandscapeDB, tmp_path: Path, registered: int
    ) -> None:
        """One read names one frozen payload of the attempts it decides, whichever comes first."""
        store, _ = _leader(ledger_db, tmp_path)
        refs = sorted(store.store(content) for content in (b"one", b"two"))
        entries = [store._ledger.staging.naming([ref])[0] for ref in refs]
        assert inline.settle(store._ledger, entries[registered], deadline=monotonic() + 20)
        before = _rows(ledger_db)
        with ledger_db.write_connection() as conn:
            for ref in refs:
                _freeze(conn, store.binding, ref, 1)
        with pytest.raises(inline.PayloadRegistrationRace, match="frozen"):
            inline._settle_together(store._ledger, entries, deadline=monotonic() + 20)
        assert _rows(ledger_db) == before and not entries[1 - registered].registered

    @pytest.mark.parametrize("registered", [0, 1])
    def test_a_page_with_a_registered_payload_does_not_hide_another_that_is_frozen(
        self, ledger_db: LandscapeDB, tmp_path: Path, registered: int
    ) -> None:
        """The read of a page names one frozen payload too, and it may be the one that needs no registration."""
        store, token = _leader(ledger_db, tmp_path)
        page = sorted(
            (_record(store, f"new {index}".encode(), str(index)) for index in range(2)), key=lambda one: one.receipt.associations[0].sha256
        )
        refs = [one.receipt.associations[0].sha256 for one in page]
        entries = [store._ledger.staging.naming([ref])[0] for ref in refs]
        assert inline.settle(store._ledger, entries[registered], deadline=monotonic() + 20)
        with ledger_db.write_connection() as conn:
            for ref in refs:
                _freeze(conn, store.binding, ref, 1)
        before = _rows(ledger_db)
        refused = pytest.raises((inline.PayloadRegistrationRace, PayloadProtectionError), match="frozen for retention")
        with refused, _leading(store, token) as conn:
            publish_page_on(conn, page)
        assert _rows(ledger_db) == before and not entries[1 - registered].registered


def _with_name(publication: RunPayloadPublication, name: str, *, operation: str | None = None) -> RunPayloadPublication:
    receipt = replace(publication.receipt, publication_id=f"pub-{name}", operation_id=operation or f"op-{name}", owner_key=name)
    return _with_seals(replace(publication, receipt=receipt), publication.seals)


class TestSQLiteInlinePages(InlinePageCases):
    """SQLite."""


def test_a_full_page_stays_within_the_traditional_variable_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with lowered_sqlite_variable_limit(monkeypatch, 999):
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}")
        try:
            store, token = _leader(db, tmp_path)
            page = tuple(_record(store, f"new {index}".encode(), str(index)) for index in range(_PAGE))
            _publish_page(store, token, page)
            with _leading(store, token) as conn:
                require_prior_page_on(conn, page)
            assert all(_matching(db, page))
        finally:
            db.close()


def test_a_caller_that_handles_a_failed_insert_commits_nothing_of_the_page(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """SQLite does not abort a transaction at a failed statement, so the page takes its own inserts back."""
    mixed = _mixed(ledger_db, tmp_path)
    before = _rows(ledger_db)
    # Without the member that was published before, whose page is written by the exact comparison.
    new = (*mixed.page[:60], *mixed.page[61:])
    failure = pytest.raises(PayloadPublicationError, match="the last insert")
    fail = patch.object(inline, "write_publications_on", side_effect=PayloadPublicationError("the last insert"))
    with _leading(mixed.store, mixed.token) as conn, fail, failure:
        publish_page_on(conn, new)
    assert _rows(ledger_db) == before
    _publish_page(mixed.store, mixed.token, mixed.page)
    assert all(_matching(ledger_db, mixed.page))


def test_the_inserts_of_a_page_are_one_savepoint(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store, token = _leader(ledger_db, tmp_path)
    savepoints: list[str] = []
    page = tuple(_record(store, f"new {index}".encode(), str(index)) for index in range(_PAGE))
    event.listen(ledger_db.engine, "savepoint", lambda _conn, name: savepoints.append(name))
    with _leading(store, token) as conn:
        savepoints.clear()
        publish_page_on(conn, page)
        assert len(savepoints) == 1
