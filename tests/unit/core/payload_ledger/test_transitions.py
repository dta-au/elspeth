"""Caller-owned payload digest transitions. Import the API only inside cases."""

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, Table, Update, event, select
from sqlalchemy.exc import IntegrityError

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
from elspeth.core.landscape.schema import PayloadDigestState as State
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.payload_ledger.binding import PayloadBinding, PayloadBindingError
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.unit.core.payload_ledger.provisioning_cases import DIGEST, NAMESPACE, assert_ready, listing


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


def _writes(conn: Connection) -> list[str]:
    """Observe attempts on this connection even when a savepoint rolls back."""
    writes: list[str] = []

    @event.listens_for(conn, "before_execute")
    def observe(connection: Connection, statement: object, multiparams: object, params: object, options: object) -> None:
        if isinstance(statement, (Insert, Update)):
            assert isinstance(statement.table, Table)
            writes.append(f"{statement.__visit_name__} {statement.table.name}")

    return writes


def _prepare(db: LandscapeDB, root: Path, prior: State | None) -> PayloadBinding:
    binding = provision_payload_root(db, root)
    if prior is not None:
        with db.write_connection() as conn:
            conn.execute(
                digests.insert().values(
                    namespace=NAMESPACE, sha256=DIGEST, state=prior, incarnation=7, byte_receipt=None, protection_hint=0
                )
            )
    return binding


def _apply(
    conn: Connection,
    binding: PayloadBinding,
    prior: State | None,
    *,
    incarnation: int = 7,
    sha256: str = DIGEST,
    state: State = State.ACTIVE,
    actor_id: str = "writer-23",
) -> None:
    from elspeth.core.payload_ledger.transitions import DigestVersion, transition_digest

    transition_digest(
        conn,
        binding,
        sha256=sha256,
        expected=None if prior is None else DigestVersion(prior, incarnation),
        state=state,
        byte_receipt="receipt-23" if prior is State.ACTIVE else None,
        protection_hint=1,
        operation_id="operation-57",
        actor_id=actor_id,
    )


def _assert_unchanged(db: LandscapeDB, binding: PayloadBinding, prior: State | None) -> None:
    with db.connection() as conn:
        expected = [] if prior is None else [(NAMESPACE, DIGEST, prior, 7, None, 0)]
        assert conn.execute(select(digests)).tuples().all() == expected
        assert conn.execute(select(events)).all() == []
    assert_ready(db, binding.root, binding)


def _assert_decision(conn: Connection, prior: State | None, incarnation: int, receipt: str | None) -> str:
    assert conn.execute(select(digests)).one() == (NAMESPACE, DIGEST, "ACTIVE", incarnation, receipt, 1)
    decision = conn.execute(select(events)).one()
    assert (decision.namespace, decision.sha256, decision.event_kind) == (NAMESPACE, DIGEST, "DECISION")
    assert (decision.actor_id, decision.operation_id) == ("writer-23", "operation-57")
    assert json.loads(decision.evidence_json) == {
        "prior_state": prior,
        "prior_incarnation": None if prior is None else 7,
        "state": "ACTIVE",
        "incarnation": incarnation,
        "byte_receipt": receipt,
        "protection_hint": 1,
    }
    assert isinstance(decision.event_id, str) and decision.event_id
    return decision.event_id


class TransitionCases:
    @pytest.mark.parametrize(
        ("prior", "incarnation", "receipt"),
        [
            pytest.param(None, 1, None, id="insert"),
            pytest.param(State.ACTIVE, 7, "receipt-23", id="receipt"),
            pytest.param(State.DELETED, 8, None, id="revive"),
        ],
    )
    def test_digest_then_one_decision(
        self, ledger_db: LandscapeDB, tmp_path: Path, prior: State | None, incarnation: int, receipt: str | None
    ) -> None:
        """Prove ordered writes and exact committed decision identity, without claiming writer or byte authority."""
        binding = _prepare(ledger_db, tmp_path / "payloads", prior)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            _apply(conn, binding, prior)
            action = "insert" if prior is None else "update"
            assert writes == [f"{action} payload_digests", "insert payload_audit_events"]
            event_id = _assert_decision(conn, prior, incarnation, receipt)
        with ledger_db.connection() as conn:
            assert _assert_decision(conn, prior, incarnation, receipt) == event_id
        assert_ready(ledger_db, binding.root, binding)

    @pytest.mark.parametrize(
        ("expected", "incarnation", "sha256"),
        [
            pytest.param(State.DELETED, 7, DIGEST, id="state"),
            pytest.param(State.ACTIVE, 6, DIGEST, id="incarnation"),
            pytest.param(State.ACTIVE, 7, "b" * 64, id="digest"),
        ],
    )
    def test_stale_update(self, ledger_db: LandscapeDB, tmp_path: Path, expected: State, incarnation: int, sha256: str) -> None:
        """Prove zero matches refuse before an audit attempt, without exercising concurrent scheduling."""
        from elspeth.core.payload_ledger.transitions import PayloadTransitionError

        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError) as error:
                _apply(conn, binding, expected, incarnation=incarnation, sha256=sha256)
            assert type(error.value) is PayloadTransitionError
            assert writes == ["update payload_digests"]
        _assert_unchanged(ledger_db, binding, State.ACTIVE)

    def test_digest_in_other_namespace(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Prove a matching version in another namespace cannot satisfy the update, without testing namespace creation."""
        from elspeth.core.payload_ledger.transitions import PayloadTransitionError

        binding = _prepare(ledger_db, tmp_path / "payloads", None)
        before = listing(binding.root)
        with ledger_db.write_connection() as conn:
            conn.execute(
                namespaces.insert().values(
                    namespace="other", root_id="0" * 32, store_id=binding.store_id, state="READY", schema_epoch=SQLITE_SCHEMA_EPOCH
                )
            )
            conn.execute(
                digests.insert().values(
                    namespace="other", sha256=DIGEST, state="ACTIVE", incarnation=7, byte_receipt=None, protection_hint=0
                )
            )
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError) as error:
                _apply(conn, binding, State.ACTIVE)
            assert type(error.value) is PayloadTransitionError
            assert writes == ["update payload_digests"]
        with ledger_db.connection() as conn:
            assert conn.execute(select(digests)).one() == ("other", DIGEST, "ACTIVE", 7, None, 0)
            assert conn.execute(select(events)).all() == []
        assert listing(binding.root) == before

    @pytest.mark.parametrize("prior", [None, State.ACTIVE], ids=["insert", "update"])
    def test_binding_precedes_mutation(self, ledger_db: LandscapeDB, tmp_path: Path, prior: State | None) -> None:
        """Prove a mismatched root ID refuses before DML, without testing filesystem provisioning races."""
        binding = _prepare(ledger_db, tmp_path / "payloads", prior)
        other = replace(binding, root_id="0" * 32)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadBindingError) as error:
                _apply(conn, other, prior)
            assert type(error.value) is PayloadBindingError
            assert writes == []
        _assert_unchanged(ledger_db, binding, prior)

    def test_duplicate_insert(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Prove database refusal preserves the first digest and decision, without testing conflicting writers."""
        binding = _prepare(ledger_db, tmp_path / "payloads", None)
        with ledger_db.write_connection() as conn:
            _apply(conn, binding, None)
            event_id = _assert_decision(conn, None, 1, None)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(IntegrityError) as error:
                _apply(conn, binding, None)
            assert type(error.value) is IntegrityError
            assert writes == ["insert payload_digests"]
            if conn.dialect.name == "sqlite":
                assert str(error.value.orig) == "payload_digests already registered"
            else:
                from psycopg.errors import UniqueViolation

                assert type(error.value.orig) is UniqueViolation
                assert error.value.orig.diag.constraint_name == "payload_digests_pkey"
        with ledger_db.connection() as conn:
            assert _assert_decision(conn, None, 1, None) == event_id
        assert_ready(ledger_db, binding.root, binding)

    @pytest.mark.parametrize(("state", "receipt"), [(State.DELETED, None), (State.ACTIVE, "receipt")])
    def test_invalid_first_version(self, ledger_db: LandscapeDB, tmp_path: Path, state: State, receipt: str | None) -> None:
        """Prove the insert refuses other initial versions before DML, without testing byte installation."""
        from elspeth.core.payload_ledger.transitions import PayloadTransitionError, transition_digest

        binding = _prepare(ledger_db, tmp_path / "payloads", None)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError) as error:
                transition_digest(
                    conn,
                    binding,
                    sha256=DIGEST,
                    expected=None,
                    state=state,
                    byte_receipt=receipt,
                    protection_hint=0,
                    operation_id="operation-57",
                    actor_id="writer-23",
                )
            assert type(error.value) is PayloadTransitionError
            assert writes == []
        _assert_unchanged(ledger_db, binding, None)

    def test_decision_refusal(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Prove a handled decision failure rolls back the digest, without simulating a lost commit acknowledgement."""
        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(IntegrityError) as error:
                _apply(conn, binding, State.ACTIVE, actor_id="")
            assert type(error.value) is IntegrityError
            assert writes == ["update payload_digests", "insert payload_audit_events"]
        _assert_unchanged(ledger_db, binding, State.ACTIVE)

    def test_caller_rollback(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Prove outer rollback discards a successful pair, without simulating a database crash."""
        binding = _prepare(ledger_db, tmp_path / "payloads", None)
        with ledger_db.write_connection() as conn:
            _apply(conn, binding, None)
            _assert_decision(conn, None, 1, None)
            conn.rollback()
        _assert_unchanged(ledger_db, binding, None)

    @pytest.mark.parametrize(
        ("prior", "target"),
        [(None, State.DELETING), (State.ACTIVE, State.DELETING), (State.DELETED, State.DELETING), (State.DELETING, State.ACTIVE)],
    )
    def test_primitive_excludes_reservations(self, ledger_db: LandscapeDB, tmp_path: Path, prior: State | None, target: State) -> None:
        """Prove the primitive excludes reservation writes and returns, without testing CLOSED origin rules."""
        from elspeth.core.payload_ledger.transitions import PayloadTransitionError

        binding = _prepare(ledger_db, tmp_path / "payloads", prior)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError) as error:
                _apply(conn, binding, prior, state=target)
            assert type(error.value) is PayloadTransitionError
            assert writes == []
        _assert_unchanged(ledger_db, binding, prior)


class TestSQLiteTransitions(TransitionCases):
    """Exercise transitions on SQLite."""
