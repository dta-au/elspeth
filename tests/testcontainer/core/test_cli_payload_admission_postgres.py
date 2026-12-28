"""Read-only cold admission on a pristine and a bound PostgreSQL target."""

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_inspection import InspectionCases

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import provision_payload_root, require_ready_payload_root

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def target(postgres_url: str) -> str:
    schema = f"diagnostic_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    return make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)


@pytest.fixture
def ledger_db(target: str) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(target) as db:
        yield db


class TestPostgresInspection(InspectionCases):
    """Exercise the same reader against independently committed transactions."""


def test_cold_landscape_admission_before_and_after_provisioning(tmp_path: Path, target: str) -> None:
    with LandscapeDB.checked_existing_or_empty(target) as fresh:
        assert fresh is None
    with LandscapeDB.from_url(target):
        pass
    with LandscapeDB.checked_existing_or_empty(target) as unpaired:
        assert unpaired is not None and unpaired.is_read_only
        with pytest.raises(PayloadBindingError, match="READY parent"):
            require_ready_payload_root(unpaired, tmp_path / "payloads")
        assert not (tmp_path / "payloads").exists()
    with LandscapeDB.from_url(target, create_tables=False) as writer:
        binding = provision_payload_root(writer, tmp_path / "payloads")
    with LandscapeDB.checked_existing_or_empty(target) as existing:
        assert existing is not None and existing.is_read_only
        assert require_ready_payload_root(existing, binding.root) == binding
