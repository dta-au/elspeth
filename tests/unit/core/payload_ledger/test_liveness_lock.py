"""A file operation rechecks the registered root before touching a payload."""

from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import IDENTITY_RECORD_NAME, provision_payload_root
from tests.fixtures.payload_files import DATA, KEY, LOCAL, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger


@pytest.mark.parametrize("change", ["root_id", "namespace", "store_id", "symlink", "root", "missing"])
def test_refuse_wrong_root_before_read_or_install(ledger_db: LandscapeDB, tmp_path: Path, change: str) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    files.install(binding, KEY, DATA, policy=LOCAL)
    assert files.read(binding, KEY, policy=LOCAL) == DATA
    record = binding.root / IDENTITY_RECORD_NAME
    if change in ("symlink", "missing"):
        saved = record.rename(tmp_path / "saved")
        if change == "symlink":
            record.symlink_to(saved)
    elif change == "root":
        alias = tmp_path / "alias"
        alias.symlink_to(binding.root, target_is_directory=True)
        binding = replace(binding, root=alias)
    elif change == "namespace":
        binding = replace(binding, namespace="shares")
    else:
        current = binding.store_id if change == "store_id" else binding.root_id
        binding = replace(binding, **{change: f"{int(current, 16) ^ 1:032x}"})
    before = _file(binding, KEY).stat()
    with pytest.raises(PayloadBindingError):
        files.read(binding, KEY, policy=LOCAL)
    with pytest.raises(PayloadBindingError):
        files.install(binding, KEY, DATA, policy=LOCAL)
    assert _file(binding, KEY).stat() == before
    assert _file(binding, KEY).read_bytes() == DATA
