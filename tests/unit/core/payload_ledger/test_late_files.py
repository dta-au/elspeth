"""Late visibility affects only the reader and row that saw it."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyRejection
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_refusals_table as refusals
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger import files, rejections
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from tests.fixtures.payload_files import DATA, KEY, SHARED, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload


@contextmanager
def _late(binding: PayloadBinding) -> Iterator[None]:
    path = _file(binding, KEY)
    hidden = path.with_name("not-shown-yet")
    path.rename(hidden)
    try:
        yield
    finally:
        hidden.rename(path)


class LateFileCases:
    @pytest.mark.parametrize("shared", [True, False])
    def test_late_file_has_no_persistent_effect(self, ledger_db: LandscapeDB, tmp_path: Path, shared: bool) -> None:
        root = tmp_path / "payloads"
        owner = active_run_payload(ledger_db, root, "owner")
        assert owner.store(DATA) == KEY
        consumer = active_run_payload(ledger_db, root, "reader", policy=RunPayloadPolicy.for_storage(shared=shared))
        port = PluginPayloadStore(consumer)
        with _late(owner.binding), pytest.raises(files.PayloadUnavailableError if shared else files.MissingPayloadError) as error:
            consumer.verify((KEY,))
        if shared:
            assert isinstance(error.value, files.PayloadUnavailableError) and error.value.unseen_digest == KEY
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(uses)).one() == ("parent", "RUN", "owner", "CONTENT", "", KEY)
            assert conn.scalar(select(refusals.c.row_id)) is None
        assert owner.retrieve(KEY) == port.retrieve(KEY) == DATA
        path = _file(owner.binding, KEY)
        path.write_bytes(b"wrong")
        with pytest.raises(IntegrityError):
            port.retrieve(KEY)
        with pytest.raises(IntegrityError):
            owner.store(DATA)
        assert path.read_bytes() == b"wrong"
        path.unlink()
        assert owner.store(DATA) == KEY
        assert port.retrieve(KEY) == DATA

    @pytest.mark.parametrize("steps", [("left", "right"), ("left", "left")], ids=["two-readers", "one-reader-twice"])
    def test_two_workers_name_readers_of_one_late_file_at_the_same_moment(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: tuple[str, str]
    ) -> None:
        """Each reader has its own record, and the run lock puts the two decisions in order."""
        store = active_run_payload(ledger_db, tmp_path / "payloads", "run", policy=RunPayloadPolicy(reopen_policy=SHARED))._ledger
        both_looked = Barrier(2, timeout=30)
        save: Callable[..., None] = rejections._save_refusals

        def together(*args: Any) -> None:
            both_looked.wait()
            save(*args)

        monkeypatch.setattr(rejections, "_save_refusals", together)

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
                conn, namespace=store.binding.namespace, run_id=store.authority.run_id, references=expected
            )
        assert {reference: refusal.steps for reference, refusal in found.items()} == {key: (key[2],) for key in expected}


class TestSQLiteLateFiles(LateFileCases):
    pass
