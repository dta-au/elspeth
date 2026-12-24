"""A file that shared storage shows late leaves a record of the miss and no lasting mark.

``_late`` takes the file out of sight and brings the same file back, as the
view of a second server does. Each case has a control in which a local store
finds the file gone: that outcome is a quarantine, as before.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from time import monotonic
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyRejection
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAttemptError, PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadAuditEventKind
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger import discrepancy, files, rejections
from elspeth.core.payload_ledger.publication import matches_publication_on
from elspeth.core.payload_ledger.store import LedgerStore
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_executor import _execute, _file
from tests.unit.core.payload_ledger.test_files import DATA, KEY, SHARED
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_reconcile_retirement import _store
from tests.unit.core.payload_ledger.test_retirement import _finish


@pytest.fixture(name="ledger_db")
def sqlite_ledger(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _writer(db: LandscapeDB, root: Path, run_id: str) -> _Writer:
    store = active_run_payload(db, root / "payload", run_id)
    return _Writer(db, store.binding, store.authority)


def _shared(writer: _Writer) -> LedgerStore:
    return replace(_store(writer), reopen_policy=SHARED)


@contextmanager
def _late(binding: PayloadBinding) -> Iterator[None]:
    path = _file(binding, KEY)
    hidden = path.with_name("not-shown-yet")
    path.rename(hidden)
    try:
        yield
    finally:
        hidden.rename(path)


def _misses(db: LandscapeDB) -> list[str]:
    """The kind of each recorded miss."""
    with db.connection() as conn:
        found = conn.scalars(select(events.c.evidence_json).where(events.c.event_kind == PayloadAuditEventKind.DISCREPANCY)).all()
    return [json.loads(item)["kind"] for item in found]


def _quarantined(db: LandscapeDB) -> list[str]:
    with db.connection() as conn:
        return list(conn.scalars(select(quarantine.c.sha256)))


class LateFileCases:
    def test_a_late_read_is_recorded_without_a_quarantine_and_the_next_one_succeeds(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _shared(_writer(ledger_db, tmp_path, "reader"))
        sealed = store.acquire(DATA, deadline=monotonic() + 10)
        with _late(store.binding), pytest.raises(files.PayloadUnavailableError, match="has not shown this file yet") as missed:
            store.read_held(sealed, KEY)
        observation = missed.value.observation
        assert observation is not None and observation.kind is files.MissKind.VISIBILITY
        with ledger_db.connection() as conn:
            assert discrepancy.matches_observation_on(conn, store.binding, observation)
        assert _misses(ledger_db) == ["visibility"]
        assert _quarantined(ledger_db) == []
        assert store.read_held(sealed, KEY) == DATA

    @pytest.mark.parametrize("seen", ["late", "missing"])
    def test_another_run_that_does_not_see_the_file_leaves_an_earlier_hold_usable(
        self, ledger_db: LandscapeDB, tmp_path: Path, seen: str
    ) -> None:
        owner, peer = _writer(ledger_db, tmp_path, "owner"), _writer(ledger_db, tmp_path, "peer")
        sealed = _store(owner).acquire(DATA, deadline=monotonic() + 10)
        store, error = (_shared(peer), files.PayloadUnavailableError) if seen == "late" else (_store(peer), files.MissingPayloadError)
        with _late(owner.binding), pytest.raises(error) as refused:
            store.adopt(KEY, deadline=monotonic() + 10)
        with ledger_db.connection() as conn:
            attempt = select(attempts.c.state).where(attempts.c.attempt_id == refused.value.observation.attempt_id)
            assert conn.scalar(attempt) == "INVALIDATED"
        if seen == "missing":
            assert _quarantined(ledger_db) == [KEY]
            with pytest.raises(PayloadAttemptError, match="No complete current payload attempt"), owner.transaction() as conn:
                owner.publish(conn, (sealed,), (PayloadAssociation("payload", KEY, True),))
            return
        assert _quarantined(ledger_db) == []
        with owner.transaction() as conn:
            publication = owner.publish(conn, (sealed,), (PayloadAssociation("payload", KEY, True),))
        with ledger_db.connection() as conn:
            assert matches_publication_on(conn, publication)
        assert store.read_held(store.adopt(KEY, deadline=monotonic() + 10), KEY) == DATA

    @pytest.mark.parametrize("seen", ["late", "missing"])
    def test_purge_later_removes_the_content_that_was_late(self, ledger_db: LandscapeDB, tmp_path: Path, seen: str) -> None:
        writer = _writer(ledger_db, tmp_path, "writer")
        store = _shared(writer) if seen == "late" else _store(writer)
        sealed = store.acquire(DATA, deadline=monotonic() + 10)
        with _late(writer.binding), pytest.raises((files.PayloadUnavailableError, files.MissingPayloadError)):
            store.read_held(sealed, KEY)
        assert _misses(ledger_db) == ["visibility" if seen == "late" else "missing"]
        _finish(writer)
        removed = _execute(ledger_db, writer.binding).physical_removals
        assert removed == (1 if seen == "late" else 0)
        assert _file(writer.binding, KEY).exists() is (seen == "missing")

    @pytest.mark.parametrize("seen", ["late", "missing"])
    def test_bytes_at_hand_are_stored_again_under_the_same_receipt(self, ledger_db: LandscapeDB, tmp_path: Path, seen: str) -> None:
        writer = _writer(ledger_db, tmp_path, "writer")
        store = _shared(writer) if seen == "late" else _store(writer)
        (first,) = store.acquire(DATA, deadline=monotonic() + 10).members
        _file(writer.binding, KEY).unlink()
        again = store.acquire(DATA, deadline=monotonic() + 10)
        (member,) = again.members
        assert (member.byte_receipt, member.incarnation) == (first.byte_receipt, first.incarnation)
        assert store.read_held(again, KEY) == DATA
        with ledger_db.connection() as conn:
            repairs = conn.scalars(select(events.c.event_id).where(events.c.event_kind == PayloadAuditEventKind.REPAIR)).all()
        if seen == "late":
            # The name was only not shown, so there is nothing to repair and nothing to clear.
            assert (member.quarantine_ids, _quarantined(ledger_db), len(repairs)) == ((), [], 0)
        else:
            assert (len(member.quarantine_ids), _quarantined(ledger_db), len(repairs)) == (1, [KEY], 1)

    @pytest.mark.parametrize("steps", [("left", "right"), ("left", "left")], ids=["two-readers", "one-reader-twice"])
    def test_two_workers_name_readers_of_one_late_file_at_the_same_moment(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: tuple[str, str]
    ) -> None:
        """Each reader has its own record, and the lock on the run's holder puts the two decisions in order."""
        store = _shared(_writer(ledger_db, tmp_path, "run"))
        both_looked = Barrier(2, timeout=30)
        begin: Callable[..., Any] = rejections.durable_transaction

        def together(*args: Any, **options: Any) -> Any:
            # Neither worker has found a record when it opens its transaction.
            both_looked.wait()
            return begin(*args, **options)

        monkeypatch.setattr(rejections, "durable_transaction", together)

        def name(worker: int) -> None:
            reader = DependencyRejection(steps[worker], "blob_ref", DependencyKind.SCALAR, DependencyFailure.NOT_YET_VISIBLE)
            rejections.record_refused_references(
                store,
                row_id="row",
                unreadable={},
                further_steps={KEY: (reader,)},
                owner_table="tokens",
                owner_key=f"branch-{worker}",
                envelope_sha256=KEY,
            )

        with ThreadPoolExecutor(2) as workers:
            for done in [workers.submit(name, worker) for worker in range(2)]:
                done.result(timeout=60)
        expected = {("row", KEY, step) for step in steps}
        with ledger_db.read_only_connection() as conn:
            found = rejections.refused_references_on(
                conn, namespace=store.binding.namespace, holder=store.authority.holder, references=expected
            )
        assert {reference: refusal.steps for reference, refusal in found.items()} == {key: (key[2],) for key in expected}


class TestSQLiteLateFiles(LateFileCases):
    pass
