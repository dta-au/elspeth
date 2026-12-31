"""Refusing maintenance leaves live owners free to continue writing."""

from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.activation import ActivationTarget
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.public_purge import _database_rows, _write_settings, assert_refused, tree_listing
from tests.fixtures.run_payload_admission import staged
from tests.helpers.payload_writes import _another_process, _leader, owner_uses


@pytest.mark.parametrize("first", ["live", "abandoned"])
def test_live_writer_keeps_shared_content_and_can_continue(ledger_db: LandscapeDB, tmp_path: Path, first: str) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    settings = _write_settings(tmp_path, ledger_db.engine.dialect.name, store.binding.root)
    env = {"PURGE_TEST_URL": ledger_db.engine.url.render_as_string(hide_password=False)}
    data = b"shared with an abandoned start"
    key = sha256(data).hexdigest()
    if first == "live":
        assert store.store(data) == key
    with _another_process(ledger_db) as other:
        assert staged(other, tmp_path, run_id="abandoned").store.store(data) == key
    assert not owner_uses(ledger_db, "RUN", "abandoned")
    for mode in ("--dry-run", "--yes"):
        rows, tree = _database_rows(ledger_db), tree_listing(tmp_path)
        with (
            patch.object(ActivationTarget, "launch", side_effect=AssertionError("launch")),
            patch.object(LandscapeDB, "from_url", side_effect=AssertionError("database")),
        ):
            assert_refused(["--managed", "purge", "--settings", str(settings), mode], env)
        assert tree_listing(tmp_path) == tree
        assert _database_rows(ledger_db) == rows
        assert (store.binding.root / key[:2] / key).read_bytes() == data
        assert store.store(data) == key
        assert store.retrieve(key) == data
    later = b"after refusal"
    assert store.store(later) == sha256(later).hexdigest()
    assert owner_uses(ledger_db, "RUN", store.run_id) == {
        (store.binding.namespace, "RUN", store.run_id, "CONTENT", "", sha256(value).hexdigest()) for value in (data, later)
    }
