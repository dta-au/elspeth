"""One check of the holds covers a page of payload reads, and content that was given up is never taken for a miss."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, event

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts import RunStatus
from elspeth.contracts.payload_admission import SealedAttempt
from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadLedgerError, UsePin
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import cleanup, files
from elspeth.core.payload_ledger.arbitration import LockMode, arbitrate
from elspeth.core.payload_ledger.authority import PREPARATION_RELEASED
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import make_factory
from tests.unit.core.payload_ledger.test_adoption_time import _begin, _clean, _Clock, _completed, clock, ledger_db
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_executor import _cutoff, _pass
from tests.unit.core.payload_ledger.test_runtime import promoted

__all__ = ["clock", "ledger_db"]

type _Adopted = tuple[RunPayloadContext, UsePin]


def _adopted(db: LandscapeDB, path: Path) -> _Adopted:
    _completed(db, path, grade=Grade.ATTRIBUTABLE_ONLY)
    context, pin = _begin(db, path)
    return context.inherit(pin), pin


@contextmanager
def _statements(db: LandscapeDB) -> Iterator[Counter[str]]:
    seen: Counter[str] = Counter()

    def count(conn: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
        seen[statement] += 1

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        yield seen
    finally:
        event.remove(db.engine, "before_cursor_execute", count)


@contextmanager
def _during_the_next_read(act: Callable[[], None]) -> Iterator[None]:
    """Act after everything that comes before a file is opened, and before it is opened."""
    shipped, done = files.read_held, []

    def read(*args: Any, **options: Any) -> bytes | None:
        if not done:
            done.append(True)
            act()
        return shipped(*args, **options)

    with patch.object(files, "read_held", read):
        yield
    assert done


def _seal_of(seal: SealedAttempt, attempt_id: str) -> SealedAttempt:
    members = tuple(replace(member, attempt_id=attempt_id) for member in seal.members)
    return replace(seal, attempt_id=attempt_id, members=members)


class ReadPageCases:
    @pytest.mark.parametrize("promote", [False, True], ids=["staged", "running"])
    def test_a_page_of_reads_costs_one_check(self, ledger_db: LandscapeDB, tmp_path: Path, promote: bool) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        store = adopted.activate(token=promoted(adopted)) if promote else adopted.store
        # A caller reads in the order of its rows, which is not the order of the pin.
        keys = [member.sha256 for member in pin.members[::-3]]
        costs = []
        for page in (keys[:1], keys):
            with _statements(ledger_db) as seen, store.reading_page():
                assert [sha256(store.retrieve(key)).hexdigest() for key in page] == page
            costs.append(seen.total())
        assert costs[0] == costs[1] > 0
        with _statements(ledger_db) as seen:
            store.retrieve(keys[0])
        assert seen.total() == costs[0]

    def test_a_long_page_is_checked_in_parts(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        monkeypatch.setattr("elspeth.core.payload_ledger.runtime._ROLE_PAGE", 7)
        checked: list[int] = []
        shipped = RunPayloadStore._check_reads

        def check(store: RunPayloadStore, reads: dict[str, Any], **options: Any) -> None:
            checked.append(len(reads))
            shipped(store, reads, **options)

        with patch.object(RunPayloadStore, "_check_reads", check), adopted.store.reading_page():
            for member in (*pin.members[1::2], *pin.members[::2]):
                adopted.store.retrieve(member.sha256)
        assert checked == [7, 7, 7, 7, 7, 5]

    @pytest.mark.parametrize("paged", [False, True], ids=["single", "page"])
    @pytest.mark.parametrize("removed", [False, True], ids=["file-still-there", "file-removed"])
    def test_content_that_a_purge_takes_before_the_read_ends_with_the_reason(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, paged: bool, removed: bool
    ) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        store = adopted.store
        used: list[bytes] = []

        def give_up() -> None:
            clock.ahead += timedelta(minutes=11)
            assert _clean(ledger_db, adopted, clock) == (1, 1)
            if removed:
                purged = _pass(ledger_db, store.binding, cutoff=_cutoff(ledger_db), page_size=100)
                assert sum(batch.physical_removals for batch in purged.batches) == len(pin.members)

        def read() -> None:
            if not paged:
                used.append(store.retrieve(pin.members[0].sha256))
                return
            with store.reading_page():
                contents = [store.retrieve(member.sha256) for member in pin.members]
            used.extend(contents)

        with _during_the_next_read(give_up), pytest.raises(PayloadLedgerError) as refused:
            read()
        assert str(refused.value) == PREPARATION_RELEASED
        assert used == []

    @pytest.mark.parametrize("paged", [False, True], ids=["single", "page"])
    def test_a_run_that_ended_during_its_read_gets_nothing(self, ledger_db: LandscapeDB, tmp_path: Path, paged: bool) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        token = promoted(adopted)
        store = adopted.activate(token=token)
        used: list[bytes] = []

        def end() -> None:
            make_factory(ledger_db).run_lifecycle.finalize_run(RunStatus.FAILED, coordination_token=token)

        def read() -> None:
            if not paged:
                used.append(store.retrieve(pin.members[0].sha256))
                return
            with store.reading_page():
                contents = [store.retrieve(member.sha256) for member in pin.members]
            used.extend(contents)

        with _during_the_next_read(end), pytest.raises(PayloadLedgerError, match="No matching live payload seal"):
            read()
        assert used == []

    @pytest.mark.parametrize("paged", [False, True], ids=["single", "page"])
    def test_a_released_pin_alone_refuses_what_was_read(self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, paged: bool) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        store = adopted.store

        def release() -> None:
            clock.ahead += timedelta(minutes=11)
            patient = replace(limits(), lock_timeout_ms=5_000, statement_timeout_ms=10_000)
            with arbitrate(
                ledger_db, store.binding, LockMode.EXCLUSIVE, limits=patient, deadline=clock.process() + 10, owner_id="purger"
            ) as scope:
                assert cleanup.expire_source_pins(scope, limit=10) == 1

        with (
            _during_the_next_read(release),
            pytest.raises(PayloadLedgerError) as refused,
            store.reading_page() if paged else nullcontext(),
        ):
            store.retrieve(pin.members[0].sha256)
        assert str(refused.value) == PREPARATION_RELEASED

    @pytest.mark.parametrize("promote", [False, True], ids=["staged", "running"])
    def test_one_foreign_role_refuses_its_whole_page(self, ledger_db: LandscapeDB, tmp_path: Path, promote: bool) -> None:
        adopted, _ = _adopted(ledger_db, tmp_path)
        store = adopted.activate(token=promoted(adopted)) if promote else adopted.store
        roles = {(sha256(f"source payload {number}".encode()).hexdigest(), f"input_{number}") for number in range(40)}
        store.require_inherited_roles(roles, source_run_id="origin")
        store.require_inherited_roles(sorted(roles)[::3], source_run_id="origin")
        for wrong in ((min(roles)[0], "input_none"), (sha256(b"never stored").hexdigest(), "input_1")):
            with pytest.raises(PayloadAuthorityError, match=r"role|member"):
                store.require_inherited_roles({*roles, wrong}, source_run_id="origin")
        with pytest.raises(PayloadAuthorityError):
            store.require_inherited_roles(roles, source_run_id="another")

    def test_changed_bytes_are_refused_at_once_also_inside_a_page(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        key = pin.members[3].sha256
        path = tmp_path / "payload" / key[:2] / key
        path.chmod(0o600)
        path.write_bytes(b"x" * path.stat().st_size)
        with adopted.store.reading_page():
            adopted.store.retrieve(pin.members[0].sha256)
            with pytest.raises((IntegrityError, PayloadLedgerError)):
                adopted.store.retrieve(key)

    def test_one_ended_hold_refuses_its_whole_page(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        store = adopted.store
        seals = list({seal.attempt_id: seal for seal in store._receipts.by_digest.values()}.values())
        assert len(seals) > 2 and sum(len(seal.members) for seal in seals) == len(pin.members)
        store._ledger.check_holds(seals)
        for index in (0, len(seals) - 1):
            unknown = list(seals)
            unknown[index] = _seal_of(seals[index], "0" * 32)
            with pytest.raises(PayloadLedgerError):
                store._ledger.check_holds(unknown)

    def test_a_failed_page_leaves_the_next_read_with_its_own_check(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        adopted, pin = _adopted(ledger_db, tmp_path)
        store, key = adopted.store, pin.members[0].sha256
        with pytest.raises(LookupError), store.reading_page():
            store.retrieve(key)
            raise LookupError("the caller failed")
        with store.reading_page(), pytest.raises(PayloadAuthorityError, match="already open"), store.reading_page():
            pytest.fail("a page inside a page")
        with _statements(ledger_db) as seen:
            store.retrieve(key)
        assert seen.total() > 0


class TestReadPages(ReadPageCases):
    """SQLite."""
