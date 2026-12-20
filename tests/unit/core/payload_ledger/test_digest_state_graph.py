"""Direct digest guard cases, independent of the transition API."""

from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_digests_table as digests
from tests.unit.core.landscape.payload_ledger_cases import _DIGEST, _SHA256, _register


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class Row(NamedTuple):
    state: str
    incarnation: int = 7
    byte_receipt: str | None = None
    protection_hint: int = 0


def _seed(db: LandscapeDB, prior: Row) -> None:
    _register(db)
    with db.write_connection() as conn:
        conn.execute(_DIGEST.values(prior._asdict()))
    _assert_row(db, prior)


def _assert_row(db: LandscapeDB, expected: Row) -> None:
    with db.connection() as conn:
        assert conn.execute(select(digests)).one() == ("ns", _SHA256, *expected)


_ACTIVE = Row("ACTIVE")
_RESERVED = Row("DELETING")
_DELETED = Row("DELETED")
_RECEIPTED = Row("ACTIVE", byte_receipt="original")
_HELD = Row("DELETING", byte_receipt="original")


class DigestStateGraphCases:
    @pytest.mark.parametrize(
        ("prior", "target"),
        [
            pytest.param(_ACTIVE, _RECEIPTED, id="active-receipt"),
            pytest.param(_RECEIPTED, _ACTIVE, id="active-clear"),
            pytest.param(_ACTIVE, Row("ACTIVE", protection_hint=1), id="active-hint"),
            pytest.param(_DELETED, Row("DELETED", protection_hint=1), id="deleted-hint"),
            pytest.param(_RECEIPTED, _HELD, id="reserve-active"),
            pytest.param(_ACTIVE, _RESERVED, id="reserve-active-null"),
            pytest.param(_DELETED, _RESERVED, id="reserve-deleted"),
            pytest.param(_HELD, _DELETED, id="settle-clear"),
            pytest.param(_RESERVED, _DELETED, id="return-deleted"),
            pytest.param(_HELD, _RECEIPTED, id="return-active"),
            pytest.param(_RESERVED, _ACTIVE, id="return-active-null"),
            pytest.param(_DELETED, Row("ACTIVE", 8), id="revive"),
        ],
    )
    def test_guard_admits_edge(self, ledger_db: LandscapeDB, prior: Row, target: Row) -> None:
        """Prove trigger admission and the resulting row only, without establishing CLOSED origin or issuance."""
        _seed(ledger_db, prior)
        with ledger_db.write_connection() as conn:
            assert conn.execute(digests.update().values(target._asdict())).rowcount == 1
        _assert_row(ledger_db, target)

    @pytest.mark.parametrize(
        ("prior", "target"),
        [
            pytest.param(_ACTIVE, _DELETED, id="skip-reservation"),
            pytest.param(_DELETED, _ACTIVE, id="revive-no-bump"),
            pytest.param(_DELETED, Row("ACTIVE", 9), id="revive-plus-two"),
            pytest.param(_DELETED, Row("ACTIVE", 8, "new"), id="revive-receipted"),
            pytest.param(_DELETED, Row("ACTIVE", 6), id="revive-backwards"),
            pytest.param(_ACTIVE, Row("ACTIVE", 8), id="bump-active"),
            pytest.param(_ACTIVE, Row("DELETING", 8), id="bump-reserve-active"),
            pytest.param(_ACTIVE, Row("DELETED", 8), id="bump-skip-reservation"),
            pytest.param(_DELETED, Row("DELETED", 8), id="bump-deleted"),
            pytest.param(_DELETED, Row("DELETING", 8), id="bump-reserve-deleted"),
            pytest.param(_RESERVED, Row("DELETING", 8), id="bump-deleting"),
            pytest.param(_RESERVED, Row("ACTIVE", 8), id="bump-return"),
            pytest.param(_RESERVED, Row("DELETED", 8), id="bump-settle"),
            pytest.param(_HELD, Row("DELETING", byte_receipt="new"), id="deleting-change"),
            pytest.param(_RESERVED, Row("DELETING", protection_hint=1), id="deleting-hint"),
            pytest.param(_RESERVED, _RESERVED, id="deleting-noop"),
            pytest.param(_HELD, Row("ACTIVE", byte_receipt="new"), id="return-change"),
            pytest.param(_HELD, _ACTIVE, id="return-clear"),
            pytest.param(_RESERVED, _RECEIPTED, id="return-add"),
            pytest.param(_HELD, Row("DELETED", byte_receipt="original"), id="settle-retain"),
            pytest.param(_RECEIPTED, Row("DELETING", byte_receipt="new"), id="reserve-change"),
            pytest.param(_RECEIPTED, _RESERVED, id="reserve-clear"),
            pytest.param(_ACTIVE, _HELD, id="reserve-add"),
            pytest.param(_DELETED, _HELD, id="reserve-deleted-add"),
        ],
    )
    def test_guard_refuses_edge(self, ledger_db: LandscapeDB, prior: Row, target: Row) -> None:
        """Prove trigger refusal and an unchanged row only, without establishing CLOSED origin or issuance."""
        _seed(ledger_db, prior)
        refusal = None
        try:
            with ledger_db.write_connection() as conn:
                conn.execute(digests.update().values(target._asdict()))
        except IntegrityError as exc:
            refusal = exc
        _assert_row(ledger_db, prior)
        assert type(refusal) is IntegrityError
        assert str(refusal.orig).splitlines()[0] == "payload_digests transition refused"


class TestSQLiteDigestStateGraph(DigestStateGraphCases):
    """Exercise the digest guard on SQLite."""
