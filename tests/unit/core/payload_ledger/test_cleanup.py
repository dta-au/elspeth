"""Competing recovery cannot displace a prepared Web admission."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.core.landscape.database import LandscapeDB
from tests.fixtures.landscape import expire_leader_seat, leader_token_for, make_factory
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import _BODY, _FIRST, _PERMIT, _RUN, promoted, stage_blobs, staged
from tests.helpers.payload_writes import owner_uses


class CleanupCases:
    @pytest.mark.parametrize("lost", [False, True])
    def test_only_original_prepared_inputs_survive_contending_retries(self, ledger_db: LandscapeDB, tmp_path: Path, lost: bool) -> None:
        original = stage_blobs(ledger_db, tmp_path / "payload", _PERMIT, (("first", _BODY),))
        token = promoted(original, permit=_PERMIT)
        if lost:
            expire_leader_seat(ledger_db, _RUN)
        before = owner_uses(ledger_db, "RUN", _RUN)
        assert before == {(original.store.binding.namespace, "RUN", _RUN, p, "", _FIRST.sha256) for p in ("CONTENT", "SUPPLIED")}
        with ThreadPoolExecutor(max_workers=2) as pool:
            valid = pool.submit(staged, ledger_db, tmp_path, permit=_PERMIT, expected_blobs=(_FIRST,))
            wrong = pool.submit(staged, ledger_db, tmp_path, permit=_PERMIT)
            with pytest.raises(PayloadAdmissionError, match="roles"):
                wrong.result()
            recovered = valid.result()
        assert recovered.admission == original.admission
        assert leader_token_for(ledger_db, _RUN) == token
        if lost:
            next_leader = make_factory(ledger_db).run_coordination.acquire_run_leadership(
                run_id=_RUN,
                worker_id=mint_worker_id(_RUN),
                entry_point="prepared-restart",
                window_seconds=80,
                payload_binding=original.store.binding,
            )
            assert next_leader.leader_epoch == token.leader_epoch + 1
            token = next_leader
        assert recovered.activate(token=token, prepared_permit=_PERMIT).retrieve(_FIRST.sha256) == _BODY
        assert owner_uses(ledger_db, "RUN", _RUN) == before


class TestSQLiteCleanup(CleanupCases):
    """File-backed SQLite."""
