"""A primary with a real synchronous standby runs pipelines and refuses payload removals.

Every commit flushes the primary's own log. A removal cannot be undone, so its
permit stays refused while standby names are set. Each refused case ends with
the same command succeeding once the names are gone.
"""

from __future__ import annotations

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, func, make_url, select
from tests.fixtures.run_payload_admission import active_run_payload
from tests.testcontainer.core.test_payload_authority_commit_postgres import _await, _Pair, disposable_pair
from tests.unit.core.payload_ledger.test_arbitration import purge
from tests.unit.core.payload_ledger.test_effects import _local
from tests.unit.core.payload_ledger.test_executor import (
    _attestation,
    _connected,
    _execute,
    _file,
    _killed,
    _orphan,
    _outstanding,
    _reconcile,
    _recover,
    _retired,
    _supervised,
)
from tests.unit.core.payload_ledger.test_files import KEY, _Root, _temp
from tests.unit.core.payload_ledger.test_issuance import reserve_for_test
from tests.unit.core.payload_ledger.test_store import _store

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import effects, inline, issuance, reconciliation
from elspeth.core.payload_ledger.attempts import abort_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, PayloadDurabilityError
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer

_REFUSED = r"^Payload removal is refused while the Landscape database has synchronous standbys"


@pytest.fixture(scope="module")
def servers() -> Iterator[_Pair]:
    with disposable_pair() as pair:
        pair.replicate()
        yield pair


@pytest.fixture
def ledger_db(servers: _Pair, tmp_path: Path) -> Iterator[LandscapeDB]:
    name = f"standby_{uuid4().hex}"
    with servers.admin() as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = make_url(servers.url).set(database=name).render_as_string(hide_password=False)
    try:
        with LandscapeDB.from_url(
            url, dump_to_jsonl=True, dump_to_jsonl_path=str(tmp_path / "journal.jsonl"), dump_to_jsonl_fail_on_error=True
        ) as db:
            yield db
    finally:
        servers.standby_required(False)


def _names(db: LandscapeDB) -> str:
    with db.engine.connect() as conn:
        return str(conn.exec_driver_sql("SHOW synchronous_standby_names").scalar_one())


def _require(servers: _Pair, db: LandscapeDB) -> None:
    """Name the running standby and wait until it acknowledges commits."""
    servers.standby_required(True)
    with servers.admin() as admin:
        _await(
            lambda: admin.execute("SELECT state, sync_state FROM pg_stat_replication").fetchall() == [("streaming", "sync")],
            "Expected one synchronous streaming standby",
        )
    _await(lambda: _names(db) == "*", "Landscape connection missed the reload")


@contextmanager
def _refused(servers: _Pair, db: LandscapeDB) -> Iterator[None]:
    """Run one removal command with a standby named. It must refuse and remove nothing."""
    _require(servers, db)
    try:
        with patch.object(os, "unlink", wraps=os.unlink) as unlink:
            with pytest.raises(PayloadDurabilityError, match=_REFUSED) as refusal:
                yield
            assert not isinstance(refusal.value, PayloadCommitUnknown)
            unlink.assert_not_called()
    finally:
        servers.standby_required(False)
    _await(lambda: _names(db) == "", "Landscape connection missed the reload")


def _counts(db: LandscapeDB) -> tuple[int | None, ...]:
    with db.read_only_connection() as conn:
        return tuple(conn.scalar(select(func.count()).select_from(table)) for table in (retirements, work, epochs, permits))


def test_run_start_claim_and_journal_succeed_with_a_synchronous_standby(servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path) -> None:
    _require(servers, ledger_db)
    store = active_run_payload(ledger_db, tmp_path / "payload", "standby-run")
    # One claim of each kind: staged and registered at the end of the RUN, and two-phase.
    reference = store.store(b"claimed")
    assert inline.settle_held(store._ledger, deadline=lambda: monotonic() + 20) == (1, 0)
    two_phase = store._ledger.acquire(b"in two phases", deadline=monotonic() + 20).members[0].sha256
    assert store.retrieve(reference) == b"claimed"
    assert _names(ledger_db) == "*"
    with ledger_db.read_only_connection() as conn:
        delivered = conn.exec_driver_sql("SELECT count(*) FROM sidecar_journal_receipts").scalar_one()
    assert delivered > 0
    journal = (tmp_path / "journal.jsonl").read_text()
    assert "standby-run" in journal and reference in journal and two_phase in journal
    query = ("psql", "-p", "5433", "-U", "test", "-d", str(ledger_db.engine.url.database), "-Atc", "SELECT run_id FROM runs")
    _await(lambda: servers.execute(*query) == "standby-run", "Standby did not receive the acknowledged run")


@pytest.mark.parametrize("command", ["purge", "reconcile"])
def test_removal_command_refuses_before_it_changes_the_ledger(servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path, command: str) -> None:
    binding: PayloadBinding
    if command == "purge":
        binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    else:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        key = _orphan(binding, b"content")
    before = _counts(ledger_db)
    with _refused(servers, ledger_db):
        _execute(ledger_db, binding) if command == "purge" else _reconcile(ledger_db, binding, (key,))
    assert _counts(ledger_db) == before and _file(binding, key).read_bytes() == b"content"
    result = _execute(ledger_db, binding) if command == "purge" else _reconcile(ledger_db, binding, (key,))
    assert result.physical_removals == 1 and not _file(binding, key).exists()


@pytest.mark.parametrize("command", ["purge", "reconcile"])
def test_a_refused_command_gives_back_the_content_a_run_writes(
    servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path, command: str
) -> None:
    """An interrupted removal reserved a whole group. The standby is named before anyone finishes it."""
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    content = {key: _file(binding, key).read_bytes() for key in keys}
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding, cutoff=cutoff)
    _require(servers, ledger_db)
    try:
        with patch.object(os, "unlink", wraps=os.unlink) as unlink, pytest.raises(PayloadDurabilityError, match=_REFUSED):
            _execute(ledger_db, binding, cutoff=cutoff) if command == "purge" else _reconcile(ledger_db, binding, ())
        unlink.assert_not_called()
        store = active_run_payload(ledger_db, tmp_path / "payload", "later")
        assert {store.store(payload): payload for payload in content.values()} == content
        assert _names(ledger_db) == "*"
    finally:
        servers.standby_required(False)
    _await(lambda: _names(ledger_db) == "", "Landscape connection missed the reload")
    assert _execute(ledger_db, binding).physical_removals == 0
    assert {key: _file(binding, key).read_bytes() for key in keys} == content


@pytest.mark.parametrize("reconcile", [False, True])
@pytest.mark.parametrize("named", ["before", "during"])
def test_recovery_of_an_interrupted_removal_refuses(
    servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path, reconcile: bool, named: str
) -> None:
    approval, pending = _outstanding(ledger_db, tmp_path, reconcile=reconcile)
    path = _file(approval.binding, pending.reservation.member.sha256)
    waiting = named == "during"

    def verify(request: issuance.Issuance) -> issuance.D17Proof:
        if waiting:
            _require(servers, ledger_db)
        return _attestation(request)

    with _supervised(approval, verify) as qualified:
        if named == "before":
            with _refused(servers, ledger_db):
                _recover(qualified, reconcile=reconcile)
        else:
            try:
                with (
                    patch.object(os, "unlink", wraps=os.unlink) as unlink,
                    pytest.raises(PayloadDurabilityError, match=_REFUSED),
                ):
                    _recover(qualified, reconcile=reconcile)
                unlink.assert_not_called()
            finally:
                servers.standby_required(False)
            waiting = False
        # The interrupted request keeps its own permit, so a later command can settle it.
        with ledger_db.read_only_connection() as conn:
            assert issuance.confirm_pending_on(conn, pending)
        assert path.read_bytes() == b"original"
        assert _recover(qualified, reconcile=reconcile).physical_removals == 1
    assert not path.exists()


def test_a_standby_named_between_reservation_and_permit_stops_the_removal(servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    issue = effects.PayloadIssuer.issue

    def named(issuer: effects.PayloadIssuer, reservation: issuance.Reservation, *, issuance_id: str) -> issuance.Issuance:
        _require(servers, ledger_db)
        return issue(issuer, reservation, issuance_id=issuance_id)

    with (
        patch.object(os, "unlink", wraps=os.unlink) as unlink,
        patch.object(effects.PayloadIssuer, "issue", autospec=True, side_effect=named),
        pytest.raises(PayloadDurabilityError, match=_REFUSED),
    ):
        _execute(ledger_db, binding)
    unlink.assert_not_called()
    with ledger_db.read_only_connection() as conn:
        assert conn.scalar(select(permits.c.issuance_id)) is None
        assert conn.scalars(select(epochs.c.state)).all() == ["CLOSED"]
    servers.standby_required(False)
    assert _file(binding, key).read_bytes() == b"content"
    assert _execute(ledger_db, binding).physical_removals == 1


def test_a_standby_named_after_the_permit_commit_reports_its_reason(servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """The permit is stored, then its readback is refused. The operator reads why, and nothing stays held."""
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    require = effects.require_removal_route
    calls = 0

    def named_before_readback(conn: Connection) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            _require(servers, ledger_db)
            _await(lambda: conn.exec_driver_sql("SHOW synchronous_standby_names").scalar_one() == "*", "Readback missed the reload")
        require(conn)

    try:
        with (
            patch.object(os, "unlink", wraps=os.unlink) as unlink,
            patch.object(effects, "require_removal_route", side_effect=named_before_readback),
            pytest.raises(PayloadDurabilityError, match=_REFUSED) as refusal,
        ):
            _execute(ledger_db, binding)
        unlink.assert_not_called()
        assert str(refusal.value).endswith("No unfinished removal holds content that a run needs.")
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(permits.c.state)).all() == ["UNSENT"]
        store = active_run_payload(ledger_db, tmp_path / "payload", "later")
        assert store.store(b"content") == key
    finally:
        servers.standby_required(False)


def test_permit_retry_and_dispatch_each_refuse(servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    key = _orphan(binding, b"content")
    with purge(ledger_db, binding) as scope:
        owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
        reservation = reserve_for_test(ledger_db, binding, owner.epoch, sha256=key)
        with _refused(servers, ledger_db):
            owner.issue(reservation, issuance_id="refused")
        assert owner.unconfirmed is None
        permit = owner.issue(reservation, issuance_id="first")
        with patch.object(os, "unlink", side_effect=OSError(errno.EACCES, "denied")):
            failed = owner.dispatch(permit)
        with _refused(servers, ledger_db):
            owner.retry(failed, disposition_id="failed", issuance_id="refused")
        again = owner.retry(failed, disposition_id="failed", issuance_id="second")
        with _refused(servers, ledger_db):
            owner.dispatch(again)
        assert _file(binding, key).read_bytes() == b"content"
        owner.join()


def test_the_outcome_of_a_removal_under_way_is_recorded_after_a_standby_is_named(
    servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path
) -> None:
    """A permit from before the change is settled or certified unsent. Neither starts another removal."""
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    keys = [_orphan(binding, payload) for payload in (b"removed", b"unsent")]
    with purge(ledger_db, binding) as scope:
        owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
        removed, unsent = (
            reserve_for_test(ledger_db, binding, owner.epoch, sha256=key, work_id=name) for name, key in zip(("a", "b"), keys, strict=True)
        )
        outcome = owner.dispatch(owner.issue(removed, issuance_id="removed"))
        _require(servers, ledger_db)
        try:
            with scope.transaction() as conn:
                issuance.settle_on(conn, binding, outcome, disposition_id="settled")
        finally:
            servers.standby_required(False)
        _await(lambda: _names(ledger_db) == "", "Landscape connection missed the reload")
        permit = owner.issue(unsent, issuance_id="unsent")
        _require(servers, ledger_db)
        try:
            joined = owner.join()
            certified = owner.certify_unsent(permit)
            with scope.transaction() as conn:
                issuance.certify_unsent_on(conn, binding, certified, disposition_id="stopped")
                issuance.close_epoch_on(conn, binding, joined, close_id="close")
        finally:
            servers.standby_required(False)
    with ledger_db.read_only_connection() as conn:
        assert dict(conn.execute(select(permits.c.issuance_id, permits.c.state)).all()) == {"removed": "REMOVED", "unsent": "UNSENT"}
        assert conn.scalars(select(epochs.c.state)).all() == ["CLOSED"]
    assert [_file(binding, key).exists() for key in keys] == [False, True]


def test_private_temp_cleanup_refuses(servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store = _store(ledger_db, tmp_path)
    root = _Root(ledger_db, store.binding, store.authority)
    ended = root.claim()
    temp = _temp(root, ended)
    temp.parent.mkdir(mode=0o700)
    temp.write_bytes(b"temp")
    with ledger_db.write_connection() as conn:
        abort_on(conn, root.binding, ended, disposition_id="ended")
    with purge(ledger_db, root.binding) as scope:
        expected = reconciliation._attribution(scope, effects.UnattributedName(KEY[:2], temp.name))
        assert expected is not None
        with _refused(servers, ledger_db):
            effects.cleanup_temp(scope, expected, local=_local(scope))
        assert temp.read_bytes() == b"temp"
        assert effects.cleanup_temp(scope, expected, local=_local(scope)) is effects.TempResult.REMOVED
