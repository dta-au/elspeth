"""SQLite payload root provisioning at the API."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from elspeth.core.landscape.database import LandscapeDB
from tests.unit.core.payload_ledger.provisioning_cases import ProvisioningCases


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class TestSQLitePayloadRootProvisioning(ProvisioningCases):
    """Apply the provisioning cases under SQLite."""
