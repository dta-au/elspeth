"""SQLite payload root provisioning at the API."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import LOCK_NAME, provision_payload_root, require_ready_payload_root
from tests.unit.core.payload_ledger.provisioning_cases import ProvisioningCases
from tests.unit.core.payload_ledger.share_provisioning_cases import ShareProvisioningCases


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class TestSQLitePayloadRootProvisioning(ProvisioningCases, ShareProvisioningCases):
    """Apply the provisioning cases under SQLite."""


def test_inspection_verifies_the_lock_without_write_access(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'inspect.db'}"
    root = tmp_path / "payloads"
    with LandscapeDB.from_url(url) as writer:
        binding = provision_payload_root(writer, root)
    lock = root / LOCK_NAME
    lock.chmod(0o400)
    with LandscapeDB.from_url(url, read_only=True, create_tables=False) as reader:
        assert require_ready_payload_root(reader, root) == binding
        lock.chmod(0o600)
        lock.write_bytes(b"invalid")
        lock.chmod(0o400)
        with pytest.raises(PayloadBindingError, match="payload lock differs"):
            require_ready_payload_root(reader, root)
