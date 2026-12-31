"""Long replay and verification work between authority checks."""

from datetime import timedelta
from hashlib import sha256
from itertools import batched
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import run_coordination_table, run_workers_table
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import completed_source, promoted, staged
from tests.helpers.payload_clock import _Clock
from tests.helpers.payload_clock import controlled_clock as controlled_clock
from tests.helpers.payload_writes import _another_process, _leader, owner_uses


class AdoptionTimeCases:
    @pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
    def test_slow_pages_allow_renewal_and_independent_writes(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, mode: RunMode
    ) -> None:
        data = [f"source payload {i}".encode() for i in range(201)]
        contents = {sha256(d).hexdigest(): d for d in data}
        completed_source(ledger_db, tmp_path, payloads=len(data))
        context = staged(ledger_db, tmp_path, source_run_id="origin")
        token = promoted(context, mode=mode)
        store = context.activate(token=token)
        inherited = {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", key) for key in contents}
        assert owner_uses(ledger_db, "RUN", store.run_id) == inherited
        seat, worker = run_coordination_table.c, run_workers_table.c
        deadlines = (
            select(seat.leader_heartbeat_expires_at, worker.heartbeat_expires_at)
            .join_from(run_coordination_table, run_workers_table, seat.run_id == worker.run_id)
            .where(seat.run_id == store.run_id, worker.worker_id == token.worker_id)
        )
        seen = []
        with _another_process(ledger_db) as other:
            for index, page in enumerate(batched(contents, 100, strict=False)):
                with store.reading_page(page):
                    for key in page:
                        assert store.retrieve(key) == contents[key]
                        seen.append(key)
                    clock.ahead += timedelta(minutes=10)
                    if index == 1:
                        peer, _ = _leader(other, tmp_path, run_id="peer")
                        assert peer.store(b"concurrent") == sha256(b"concurrent").hexdigest()
                    with other.read_only_connection() as conn:
                        before = conn.execute(deadlines).one()
                    make_factory(other).run_coordination.worker_heartbeat(member_token=token.membership, window_seconds=600 + index * 60)
                    with other.read_only_connection() as conn:
                        after = conn.execute(deadlines).one()
                    assert after[0] == after[1] and after[0] > max(before)
        assert seen == list(contents)
        assert owner_uses(ledger_db, "RUN", store.run_id) == inherited

    def test_lost_seat_discards_in_flight_page_and_refuses_the_next(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        completed_source(ledger_db, tmp_path, payloads=3)
        context = staged(ledger_db, tmp_path, source_run_id="origin")
        token = promoted(context, mode=RunMode.REPLAY)
        store = context.activate(token=token)
        keys = [sha256(f"source payload {i}".encode()).hexdigest() for i in range(3)]
        with store.reading_page(keys[:1]):
            assert store.retrieve(keys[0]) == b"source payload 0"
        with _another_process(ledger_db) as other, pytest.raises(PayloadAuthorityError), store.reading_page(keys[1:2]):
            assert store.retrieve(keys[1]) == b"source payload 1"
            make_factory(other).run_coordination.release_seat(token=token)
        with pytest.raises(PayloadAuthorityError), store.reading_page(keys[2:]):
            pytest.fail("stale leader started the next page")
        assert owner_uses(ledger_db, "RUN", store.run_id) == {
            (store.binding.namespace, "RUN", store.run_id, "CONTENT", "", key) for key in keys
        }


class TestAdoptionTime(AdoptionTimeCases):
    pass
