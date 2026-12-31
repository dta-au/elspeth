"""Run and journal durability on a synchronous standby."""

from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import make_url
from tests.fixtures.run_payload_admission import active_run_payload
from tests.testcontainer.core.test_payload_authority_commit_postgres import _await, _Pair, disposable_pair
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def servers() -> Iterator[_Pair]:
    with disposable_pair() as pair:
        pair.replicate()
        yield pair


@pytest.fixture
def ledger_db(servers: _Pair, tmp_path: Path) -> Iterator[LandscapeDB]:
    name = f"standby_{uuid4().hex}"
    with servers.admin() as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = make_url(servers.url).set(database=name).render_as_string(hide_password=False)
    try:
        with LandscapeDB.from_url(
            url, dump_to_jsonl=True, dump_to_jsonl_path=str(tmp_path / "journal.jsonl"), dump_to_jsonl_fail_on_error=True
        ) as db:
            yield db
    finally:
        servers.standby_required(False)


def _names(db: LandscapeDB) -> str:
    with db.engine.connect() as conn:
        return str(conn.exec_driver_sql("SHOW synchronous_standby_names").scalar_one())


def _require(servers: _Pair, db: LandscapeDB) -> None:
    """Name the running standby and wait until it acknowledges commits."""
    servers.standby_required(True)
    with servers.admin() as admin:
        _await(
            lambda: admin.execute("SELECT state, sync_state FROM pg_stat_replication").fetchall() == [("streaming", "sync")],
            "Expected one synchronous streaming standby",
        )
    _await(lambda: _names(db) == "*", "Landscape connection missed the reload")


def test_run_start_claim_and_journal_succeed_with_a_synchronous_standby(servers: _Pair, ledger_db: LandscapeDB, tmp_path: Path) -> None:
    _require(servers, ledger_db)
    store = active_run_payload(ledger_db, tmp_path / "payload", "standby-run")
    reference = store.store(b"claimed")
    staged = sha256(b"staged").hexdigest()
    store.verify([staged], content={staged: b"staged"})
    assert store.settle_staged() == (1, 0)
    assert store.retrieve(reference) == b"claimed"
    assert _names(ledger_db) == "*"
    with ledger_db.read_only_connection() as conn:
        delivered = conn.exec_driver_sql("SELECT count(*) FROM sidecar_journal_receipts").scalar_one()
    assert delivered > 0
    journal = (tmp_path / "journal.jsonl").read_text()
    assert "standby-run" in journal and reference in journal and staged in journal
    query = ("psql", "-p", "5433", "-U", "test", "-d", str(ledger_db.engine.url.database), "-Atc", "SELECT run_id FROM runs")
    _await(lambda: servers.execute(*query) == "standby-run", "Standby did not receive the acknowledged run")

    _await(
        lambda: (
            servers.execute(*query[:-1], "SELECT digest FROM payload_uses WHERE owner_id='standby-run' ORDER BY digest")
            == "\n".join(sorted([reference, staged]))
        ),
        "Missing standby content",
    )


@pytest.mark.parametrize("command", ["purge", "reconcile-payloads"])
def test_maintenance_refuses_before_opening(command: str) -> None:
    with patch.object(LandscapeDB, "from_url", side_effect=AssertionError("opened Landscape")) as opening:
        result = CliRunner().invoke(app, [command])
    opening.assert_not_called()
    assert result.exit_code == 2
    assert "Payload cleanup is unavailable in this build, so no files were removed." in result.stderr
