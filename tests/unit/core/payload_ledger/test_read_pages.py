"""Source pages check registration once per bounded query and verify every file."""

from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import event, select

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_refusals_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import record_statement_binds
from tests.fixtures.payload_files import _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import WEB_POLICY, active_run_payload, completed_source, finish_run, promoted, staged
from tests.helpers.payload_writes import owner_uses
from tests.unit.core.landscape.test_token_payload_publication import _factory, _source


class ReadPageCases:
    @pytest.mark.parametrize("active", [False, True])
    def test_one_authority_check_per_page_and_each_lookup_verifies_bytes(
        self, ledger_db: LandscapeDB, tmp_path: Path, active: bool
    ) -> None:
        completed_source(ledger_db, tmp_path, payloads=40)
        stage = staged(ledger_db, tmp_path, source_run_id="origin")
        store = stage.activate(token=promoted(stage, mode=RunMode.REPLAY)) if active else stage.store
        content = {sha256(data).hexdigest(): data for i in range(40) if (data := f"source payload {i}".encode())}
        keys = list(content)[::-3]
        costs = []
        for page in ([keys[0]], [*keys, keys[0]]):
            with record_statement_binds() as statements, patch.object(files, "read", wraps=files.read) as reads, store.reading_page(page):
                for key in page:
                    assert store.retrieve(key) == content[key]
            assert [call.args[1] for call in reads.call_args_list] == page
            costs.append(statements.executions)
        assert 0 < costs[0] == costs[1]
        other = active_run_payload(ledger_db, tmp_path / "payload", "other")
        foreign = other.store(b"foreign")
        with (
            patch.object(files, "read", wraps=files.read) as reads,
            pytest.raises(IntegrityError, match="inaccessible"),
            store.reading_page([*keys, foreign]),
        ):
            pytest.fail("admitted a foreign digest")
        reads.assert_not_called()

    @pytest.mark.parametrize("paged", [False, True])
    def test_run_ending_during_a_read_refuses_the_result(self, ledger_db: LandscapeDB, tmp_path: Path, paged: bool) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "reader")
        key = store.store(b"read")
        original = files.read

        def finish(*args, **kwargs):
            data = original(*args, **kwargs)
            finish_run(store)
            return data

        with (
            patch.object(files, "read", finish),
            pytest.raises(PayloadAuthorityError),
            store.reading_page([key]) if paged else nullcontext(),
        ):
            store.retrieve(key)
        with pytest.raises(PayloadAuthorityError):
            store.retrieve(key)

    def test_each_page_rechecks_damage_and_restores_normal_reads(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "reader")
        key = store.store(b"read")
        path = _file(store.binding, key)
        with pytest.raises(IntegrityError), store.reading_page([key]):
            assert store.retrieve(key) == b"read"
            path.write_bytes(b"same")
            store.retrieve(key)
        path.write_bytes(b"read")
        assert store.retrieve(key) == b"read"
        finish_run(store)
        with pytest.raises(PayloadAuthorityError), store.reading_page([key]):
            pytest.fail("accepted an ended run")

    @pytest.mark.parametrize("count", [1, 1801])
    def test_cold_web_lookup_bounds_binds_and_caches_only_positive_supply(self, ledger_db: LandscapeDB, tmp_path: Path, count: int) -> None:
        stage = staged(ledger_db, tmp_path, run_id="origin", policy=WEB_POLICY)
        keys = set()
        for i in range(count):
            data = str(i).encode()
            keys.add(sha256(data).hexdigest())
            stage.store.store_as(data, field_name=f"input-{i}", critical=True)
        stage.activate(token=promoted(stage))
        reader = active_run_payload(ledger_db, tmp_path / "payload", "reader", policy=WEB_POLICY)
        statements = []

        def record(conn, cursor, statement, *args):
            if "FROM payload_uses" in statement and ("SELECT DISTINCT" in statement or ("VALUES" in statement and "EXISTS" in statement)):
                statements.append("supply" if "JOIN run_attributions" in statement else "registration")

        event.listen(ledger_db.engine, "before_cursor_execute", record)
        try:
            with record_statement_binds() as binds:
                assert reader.disallowed_user_digests(keys) == frozenset()
                pages = (count + 899) // 900
                assert statements == ["registration"] * pages + ["supply"] * pages
                statements.clear()
                assert reader.disallowed_user_digests(keys) == frozenset()
                assert statements == ["registration"] * pages
                assert binds.executions > 0 and binds.max_binds <= 999
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", record)
        assert not owner_uses(ledger_db, "RUN", reader.run_id)

    def test_borrow_does_not_grant_supply_on_a_cold_retry(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payload"
        key = active_run_payload(ledger_db, root, "operator").store(b"borrowed")
        ready = replace(WEB_POLICY, read_content_hashes=frozenset({key}))
        store = active_run_payload(ledger_db, root, "reader", policy=ready)
        assert store.read_registered(key, declared=False) == b"borrowed"
        assert owner_uses(ledger_db, "RUN", store.run_id) == {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", key)}
        token = store.authority.token
        assert token is not None
        fresh = RunPayloadStore.resume(ledger_db, binding=store.binding, token=token, policy=WEB_POLICY)
        with pytest.raises(PayloadNotFoundError):
            fresh.retrieve(key)
        assert fresh.store(b"borrowed") == key
        assert RunPayloadStore.resume(ledger_db, binding=store.binding, token=token, policy=WEB_POLICY).retrieve(key) == b"borrowed"

    def test_late_file_refusal_remains_local_to_the_recorded_reader(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(files, "sleep", lambda _: None)
        from elspeth.contracts.errors import PayloadNotYetVisibleError
        from elspeth.contracts.payload_policy import RunPayloadPolicy

        factory, store, leader = _factory(ledger_db, tmp_path, policy=RunPayloadPolicy.for_storage(shared=True))
        key = store.store(b"late")
        path = _file(store.binding, key)
        hidden = path.rename(path.with_name("hidden"))
        _source(factory, leader, key, scheduled=False)
        hidden.rename(path)
        with ledger_db.read_only_connection() as conn:
            before = conn.execute(select(payload_refusals_table)).one()
        assert (before.row_id, before.digest, before.worker_id) == ("row", key, leader.worker_id)
        import json

        evidence = json.loads(before.evidence_json)
        assert evidence["failure"] == "not_yet_visible"
        assert evidence["references"] == [{"field": "blob_ref", "kind": "scalar", "node_id": "read", "index": None, "limit": None}]
        cold = RunPayloadStore.resume(ledger_db, binding=store.binding, token=leader, policy=store.policy)
        with cold.reading_page([key]):
            with pytest.raises(PayloadNotYetVisibleError):
                cold.read_registered(key, declared=True, row_ids=("row",), step="read")
            assert cold.read_registered(key, declared=True, row_ids=("row",), step="other") == b"late"
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(payload_refusals_table)).one() == before


class TestSQLiteReadPages(ReadPageCases):
    """Real files and a file-backed database."""
