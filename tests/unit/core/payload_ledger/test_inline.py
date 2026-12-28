"""Deferred supply and use evidence in real fenced owner transactions."""

import gc
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch
from weakref import ref

import pytest
from sqlalchemy import Table, false, select

from elspeth.contracts.errors import RunLeadershipLostError
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.fenced_proofs import PROVEN_TABLES, proofs_on
from elspeth.core.landscape.schema import operations_table, run_attributions_table, token_work_items_table
from elspeth.core.payload_ledger import row_references
from elspeth.core.payload_ledger.durability import PayloadDurabilityError
from elspeth.core.payload_ledger.row_references import Uses, prepare_uses, settle_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_files import _DATA, _KEY, _file, _leftover
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import WEB_POLICY, active_run_payload
from tests.helpers.payload_faults import _FLIGHT, _WRITE, _die_at, _die_in_a_write, _stage_and_publish
from tests.helpers.payload_writes import _another_process, _leader, _leading, owner_uses

_WRITE_DEATHS = ("first_file_synced", "first_renamed", "all_renamed", "first_directory_synced", "directories_synced", "staged")
_DEATHS = ("temp_written", "renamed", "staged", "registered", "commit", "committed")


def prepare(store: RunPayloadStore, name: str, data: bytes) -> dict[str, Uses]:
    prefix = stable_hash((store.run_id, "rows", name))
    key = sha256(data).hexdigest()
    return {prefix: prepare_uses(store, prefix, direct=(("source_data_ref", key),), manifest=DependencyManifest(), content={key: data})}


def expected(store: RunPayloadStore, name: str, data: bytes) -> tuple[str, str, str, str, str, str]:
    site = stable_hash((store.run_id, "rows", name)) + stable_hash("source_data_ref")
    return (store.binding.namespace, "RUN", store.run_id, "CONTENT", site, sha256(data).hexdigest())


class Abandon(Exception):
    pass


class InlineCases:
    @pytest.mark.parametrize("web", [True, False])
    def test_deferred_supply_becomes_readable_only_with_the_owner(self, ledger_db: LandscapeDB, tmp_path: Path, web: bool) -> None:
        policy = WEB_POLICY if web else None
        store = active_run_payload(ledger_db, tmp_path / "payload", "writer", policy=policy)
        token = store.authority.token
        assert token is not None
        with _another_process(ledger_db) as other:
            peer = active_run_payload(other, store.binding.root, "peer", policy=policy)
            page = prepare(store, "row", _DATA)
            assert _file(store.binding, _KEY).read_bytes() == _DATA
            assert owner_uses(other, "RUN", "writer") == set()
            with pytest.raises(Abandon), _leading(store, token) as conn:
                settle_on(conn, store, page, prior=False)
                assert owner_uses(other, "RUN", "writer") == set()
                with pytest.raises(PayloadNotFoundError):
                    peer.read_registered(_KEY, declared=False)
                raise Abandon
            assert owner_uses(other, "RUN", "writer") == set()
            for reader in (peer, store):
                with pytest.raises(PayloadNotFoundError):
                    reader.read_registered(_KEY, declared=False)
            with _leading(store, token) as conn:
                settle_on(conn, store, page, prior=False)
            facts = {expected(store, "row", _DATA)}
            if web:
                facts.add((store.binding.namespace, "RUN", "writer", "SUPPLIED", "", _KEY))
            assert owner_uses(other, "RUN", "writer") == facts
            assert peer.read_registered(_KEY, declared=False) == _DATA
            assert owner_uses(other, "RUN", "peer") == {(store.binding.namespace, "RUN", "peer", "CONTENT", "", _KEY)}
            assert store.settle_staged() == (0, 1)
            assert owner_uses(other, "RUN", "writer") == facts

    def test_savepoint_rollback_requires_new_fence_and_new_insert(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        page = prepare(store, "one", _DATA)
        with _leading(store, token) as conn:
            proofs = proofs_on(conn)
            assert proofs is not None
            undo = conn.begin_nested()
            settle_on(conn, store, page, prior=False)
            with conn.begin_nested():
                assert conn.scalar(select(1)) == 1
            assert store in proofs
            undo.rollback()
            assert store not in proofs
            settle_on(conn, store, page, prior=False)
            assert store in proofs
        assert owner_uses(ledger_db, "RUN", store.run_id) == {expected(store, "one", _DATA)}

    @pytest.mark.parametrize(
        "table",
        sorted((PROVEN_TABLES - {token_work_items_table}) | {operations_table, run_attributions_table}, key=lambda table: table.name),
        ids=lambda table: table.name,
    )
    def test_writing_authority_invalidates_the_fence(self, ledger_db: LandscapeDB, tmp_path: Path, table: Table) -> None:
        store, token = _leader(ledger_db, tmp_path)
        page = prepare(store, "one", _DATA)
        with _leading(store, token) as conn:
            settle_on(conn, store, page, prior=False)
            proofs = proofs_on(conn)
            assert proofs is not None and store in proofs
            column = next(iter(table.primary_key.columns))
            conn.execute(table.update().where(false()).values({column: column}))
            assert store not in proofs
            settle_on(conn, store, page, prior=False)
            assert store in proofs

    def test_lost_seat_after_preparation_refuses_owner_and_end(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        page = prepare(store, "one", _DATA)
        make_factory(ledger_db).run_coordination.release_seat(token=token)
        with pytest.raises(RunLeadershipLostError), _leading(store, token) as conn:
            settle_on(conn, store, page, prior=False)
        from elspeth.contracts.payload_identity import PayloadAuthorityError

        with pytest.raises(PayloadAuthorityError):
            store.settle_staged()
        assert owner_uses(ledger_db, "RUN", store.run_id) == set()

    def test_each_transaction_checks_durability(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        first = prepare(store, "one", _DATA)
        second = prepare(store, "two", _DATA)
        with _leading(store, token) as conn:
            settle_on(conn, store, first, prior=False)
        with pytest.raises(PayloadDurabilityError), _leading(store, token) as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
                settle_on(conn, store, second, prior=False)
            else:
                with patch.object(row_references, "_require_local", side_effect=PayloadDurabilityError("off")):
                    settle_on(conn, store, second, prior=False)
        assert owner_uses(ledger_db, "RUN", store.run_id) == {expected(store, "one", _DATA)}

    def test_transaction_ending_its_authority_cannot_publish_more(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.contracts.payload_identity import PayloadAuthorityError
        from elspeth.core.landscape.schema import run_workers_table

        store, token = _leader(ledger_db, tmp_path)
        first = prepare(store, "one", _DATA)
        second = prepare(store, "two", b"different")
        with pytest.raises(PayloadAuthorityError), _leading(store, token) as conn:
            settle_on(conn, store, first, prior=False)
            workers = run_workers_table.c
            result = conn.execute(
                run_workers_table.update()
                .where(workers.run_id == store.run_id, workers.worker_id == token.worker_id)
                .values(status="departed")
            )
            assert result.rowcount == 1
            settle_on(conn, store, second, prior=False)
        assert owner_uses(ledger_db, "RUN", store.run_id) == set()
        with _leading(store, token) as conn:
            settle_on(conn, store, first | second, prior=False)
        assert owner_uses(ledger_db, "RUN", store.run_id) == {expected(store, "one", _DATA), expected(store, "two", b"different")}

    @pytest.mark.parametrize("leftover", [False, True])
    def test_independent_writers_share_bytes_and_keep_distinct_sites(self, ledger_db: LandscapeDB, tmp_path: Path, leftover: bool) -> None:
        gate = Barrier(2, timeout=20)

        def write(store: RunPayloadStore) -> None:
            token = store.authority.token
            assert token is not None
            gate.wait()
            page = prepare(store, "one", _DATA)
            gate.wait()
            with _leading(store, token) as conn:
                settle_on(conn, store, page, prior=False)

        with _another_process(ledger_db) as other, ThreadPoolExecutor(2) as workers:
            stores = [_leader(db, tmp_path, run_id=name)[0] for db, name in ((ledger_db, "a"), (other, "b"))]
            if leftover:
                _leftover(stores[0].binding.root, _DATA)
            list(workers.map(write, stores))
            for store in stores:
                assert owner_uses(ledger_db, "RUN", store.run_id) == {expected(store, "one", _DATA)}
                assert store.retrieve(_KEY) == _DATA

    @pytest.mark.parametrize("writers", [2, 3])
    @pytest.mark.parametrize("kind", ["threads", "processes"])
    def test_concurrent_publishers_of_an_unregistered_file(self, ledger_db: LandscapeDB, tmp_path: Path, writers: int, kind: str) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        data = os.urandom(1024) * 8192
        url = ledger_db.engine.url.render_as_string(hide_password=False)
        for attempt in range(3):
            payload = data + bytes([attempt])
            key = _leftover(store.binding.root, payload)
            names = [f"writer-{index}-{attempt}" for index in range(writers)]
            if kind == "threads":
                gate: Any = Barrier(writers)
                with ThreadPoolExecutor(writers) as pool:
                    work = [pool.submit(_stage_and_publish, url, tmp_path, name, payload, gate) for name in names]
                    for item in work:
                        item.result(180)
            else:
                context = multiprocessing.get_context("spawn")
                gate = context.Barrier(writers)
                spawned = [context.Process(target=_stage_and_publish, args=(url, tmp_path, name, payload, gate)) for name in names]
                for process in spawned:
                    process.start()
                for process in spawned:
                    process.join(timeout=180)
                assert [process.exitcode for process in spawned] == [0] * writers
            assert _file(store.binding, key).read_bytes() == payload
            for name in names:
                assert owner_uses(ledger_db, "RUN", name) == {(store.binding.namespace, "RUN", name, "CONTENT", "", key)}
        assert owner_uses(ledger_db, "RUN", store.run_id) == set()

    def test_released_item_cannot_settle_prepared_content(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.contracts.payload_identity import PayloadAuthorityError
        from elspeth.core.payload_ledger.member import for_claim
        from tests.fixtures.payload_members import _claimed_item, _writers

        leader, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(leader, member)
        scoped = for_claim(writer, member_token=member, work_item=item)
        before = owner_uses(ledger_db, "RUN", leader.run_id)
        page = prepare(scoped, "other", _DATA)
        make_factory(ledger_db, payload_store=writer).scheduler.mark_failed(
            member_token=member, work_item_id=item.work_item_id, expected_lease_owner=member.worker_id
        )
        with pytest.raises(PayloadAuthorityError), ledger_db.write_connection() as conn:
            settle_on(conn, scoped, page, prior=False)
        assert owner_uses(ledger_db, "RUN", leader.run_id) == before

    def test_end_reverifies_unsaved_files_and_leaves_others_alone(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        first = prepare(store, "one", _DATA)
        with _leading(store, token) as conn:
            settle_on(conn, store, first, prior=False)
        prepare(store, "two", b"pending")
        key = sha256(b"pending").hexdigest()
        _leftover(store.binding.root, b"unrelated")
        path = _file(store.binding, key)
        path.write_bytes(b"changed")
        with pytest.raises(IntegrityError):
            store.settle_staged()
        assert owner_uses(ledger_db, "RUN", store.run_id) == {expected(store, "one", _DATA)}
        path.write_bytes(b"pending")
        assert store.settle_staged() == (1, 1)
        assert owner_uses(ledger_db, "RUN", store.run_id) == {
            expected(store, "one", _DATA),
            (store.binding.namespace, "RUN", store.run_id, "CONTENT", "", key),
        }

    @pytest.mark.timing_sensitive
    @pytest.mark.parametrize("multiple,point", [(False, p) for p in _DEATHS] + [(True, p) for p in _WRITE_DEATHS])
    def test_process_death_at_file_or_transaction_boundary(
        self, ledger_db: LandscapeDB, tmp_path: Path, multiple: bool, point: str
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        assert store.store(_DATA) == _KEY
        prior = {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", _KEY)}
        url = ledger_db.engine.url.render_as_string(hide_password=False)
        child = multiprocessing.get_context("spawn").Process(
            target=_die_in_a_write if multiple else _die_at, args=(url, store.binding, token, point)
        )
        child.start()
        child.join(120)
        assert child.exitcode == 73
        content = {sha256(data).hexdigest(): data for data in (_WRITE if multiple else (_FLIGHT,))}
        facts = {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", key) for key in content}
        if not multiple:
            (flight,) = content
            temps = sorted(path.name.split(".")[1] for path in store.binding.root.rglob(".*.tmp"))
            assert temps == ([flight] if point == "temp_written" else [])
            assert _file(store.binding, flight).exists() == (point != "temp_written")
        with _another_process(ledger_db) as other:
            assert owner_uses(other, "RUN", store.run_id) == (prior | facts if point == "committed" else prior)
        store = RunPayloadStore.resume(ledger_db, binding=store.binding, token=token)
        store.verify(tuple(content), content=content)
        assert store.settle_staged() == ((0, 1) if point == "committed" else (len(content), 0))
        assert owner_uses(ledger_db, "RUN", store.run_id) == prior | facts
        assert store.retrieve(_KEY) == _DATA
        assert {key: store.retrieve(key) for key in content} == content


class TestSQLiteInline(InlineCases):
    def test_a_closed_store_gives_back_its_engine(self, tmp_path: Path) -> None:
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'closed.db'}")
        store, token = _leader(db, tmp_path)
        page = prepare(store, "one", _DATA)
        with _leading(store, token) as conn:
            settle_on(conn, store, page, prior=False)
        engine = ref(db.engine)
        db.close()
        del db, store, token, conn
        gc.collect()
        assert engine() is None
