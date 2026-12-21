"""Caller-owned payload digest transitions. Import the API only inside cases."""

import json
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import Connection, Insert, Table, Update, event, select
from sqlalchemy.exc import DBAPIError, IntegrityError

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
from elspeth.core.landscape.schema import PayloadDigestState as State
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.unit.core.landscape.payload_ledger_cases import _EPOCH
from tests.unit.core.payload_ledger.provisioning_cases import DIGEST, NAMESPACE, assert_ready, listing


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


@pytest.fixture
def ignore_digest_insert(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE TRIGGER ignore_digest BEFORE INSERT ON payload_digests BEGIN SELECT RAISE(IGNORE); END")


@pytest.fixture
def ignore_decision_insert(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_decision BEFORE INSERT ON payload_audit_events "
            "WHEN NEW.event_kind = 'DECISION' BEGIN SELECT RAISE(IGNORE); END"
        )


class _Text(str):
    """A string subclass with the same character content as a valid scalar."""


@dataclass(frozen=True)
class _Scalars:
    state: State = State.ACTIVE
    byte_receipt: str = "receipt"
    protection_hint: int = 1
    sha256: str = DIGEST
    operation_id: str = "operation"
    actor_id: str = "writer"


def _unexpected_recheck(conn: Connection, binding: PayloadBinding) -> None:
    raise AssertionError("Invalid transition input reached the payload binding recheck")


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
            if prior is State.DELETING:
                conn.execute(_EPOCH.values(namespace=NAMESPACE))
            conn.execute(
                digests.insert().values(
                    namespace=NAMESPACE,
                    sha256=DIGEST,
                    state=prior,
                    incarnation=7,
                    byte_receipt=None,
                    protection_hint=0,
                    purge_epoch="epoch" if prior is State.DELETING else None,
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
        byte_receipt="receipt-23" if prior is State.ACTIVE and state is State.ACTIVE else None,
        protection_hint=1,
        operation_id="operation-57",
        actor_id=actor_id,
    )


def _assert_unchanged(db: LandscapeDB, binding: PayloadBinding, prior: State | None) -> None:
    with db.connection() as conn:
        epoch = "epoch" if prior is State.DELETING else None
        expected = [] if prior is None else [(NAMESPACE, DIGEST, prior, 7, None, 0, epoch)]
        assert conn.execute(select(digests)).tuples().all() == expected
        assert conn.execute(select(events)).all() == []
    assert_ready(db, binding.root, binding)


def _assert_decision(conn: Connection, prior: State | None, incarnation: int, receipt: str | None) -> str:
    assert conn.execute(select(digests)).one() == (NAMESPACE, DIGEST, "ACTIVE", incarnation, receipt, 1, None)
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
        "invalid",
        [
            pytest.param(_Scalars(state=cast(State, "ACTIVE")), id="state-str"),
            pytest.param(_Scalars(byte_receipt=cast(str, 123)), id="receipt-int"),
            pytest.param(_Scalars(byte_receipt=_Text("receipt")), id="receipt-subclass"),
            pytest.param(_Scalars(byte_receipt=""), id="receipt-empty"),
            pytest.param(_Scalars(byte_receipt="r" * 65), id="receipt-long"),
            pytest.param(_Scalars(byte_receipt="receipt\x00suffix"), id="receipt-nul"),
            pytest.param(_Scalars(byte_receipt="receipt\ud800"), id="receipt-surrogate"),
            pytest.param(_Scalars(protection_hint=True), id="hint-bool"),
            pytest.param(_Scalars(protection_hint=2), id="hint-two"),
            pytest.param(_Scalars(sha256=_Text(DIGEST)), id="sha-subclass"),
            pytest.param(_Scalars(sha256=DIGEST.upper()), id="sha-uppercase"),
            pytest.param(_Scalars(sha256="g" * 64), id="sha-nonhex"),
            pytest.param(_Scalars(sha256="a" * 63), id="sha-short"),
            pytest.param(_Scalars(sha256="a" * 65), id="sha-long"),
            pytest.param(_Scalars(operation_id=_Text("operation")), id="operation-subclass"),
            pytest.param(_Scalars(operation_id=""), id="operation-empty"),
            pytest.param(_Scalars(operation_id="o" * 129), id="operation-long"),
            pytest.param(_Scalars(operation_id="operation\x00suffix"), id="operation-nul"),
            pytest.param(_Scalars(operation_id="operation\ud800"), id="operation-surrogate"),
            pytest.param(_Scalars(actor_id=_Text("writer")), id="actor-subclass"),
            pytest.param(_Scalars(actor_id=""), id="actor-empty"),
            pytest.param(_Scalars(actor_id="w" * 129), id="actor-long"),
            pytest.param(_Scalars(actor_id="writer\x00suffix"), id="actor-nul"),
            pytest.param(_Scalars(actor_id="writer\ud800"), id="actor-surrogate"),
        ],
    )
    def test_invalid_scalar(self, ledger_db: LandscapeDB, tmp_path: Path, invalid: _Scalars, monkeypatch: pytest.MonkeyPatch) -> None:
        """Prove typed refusal before recheck or DML for each input independently, without relying on database coercion."""
        from elspeth.core.payload_ledger import transitions
        from elspeth.core.payload_ledger.transitions import DigestVersion, PayloadTransitionError, transition_digest

        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        monkeypatch.setattr(transitions, "recheck_payload_binding", _unexpected_recheck)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            refusal = None
            try:
                transition_digest(
                    conn,
                    binding,
                    sha256=invalid.sha256,
                    expected=DigestVersion(State.ACTIVE, 7),
                    state=invalid.state,
                    byte_receipt=invalid.byte_receipt,
                    protection_hint=invalid.protection_hint,
                    operation_id=invalid.operation_id,
                    actor_id=invalid.actor_id,
                )
            except (PayloadTransitionError, DBAPIError) as exc:
                refusal = exc
            assert type(refusal) is PayloadTransitionError
            assert writes == []
        _assert_unchanged(ledger_db, binding, State.ACTIVE)

    def test_matching_fields_require_digest_version(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Prove a version twin is refused before recheck or DML, without testing stale versions."""
        from elspeth.core.payload_ledger import transitions

        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        other = SimpleNamespace(state=State.ACTIVE, incarnation=7)
        monkeypatch.setattr(transitions, "recheck_payload_binding", _unexpected_recheck)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(transitions.PayloadTransitionError) as error:
                transitions.transition_digest(
                    conn,
                    binding,
                    sha256=DIGEST,
                    expected=cast(transitions.DigestVersion, other),
                    state=State.ACTIVE,
                    byte_receipt="receipt",
                    protection_hint=1,
                    operation_id="operation",
                    actor_id="writer",
                )
            assert type(error.value) is transitions.PayloadTransitionError
            assert writes == []
        _assert_unchanged(ledger_db, binding, State.ACTIVE)

    def test_matching_fields_require_payload_binding(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Prove matching READY fields alone are refused before recheck or DML, without testing a change of registration."""
        from elspeth.core.payload_ledger import transitions

        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        other = SimpleNamespace(namespace=binding.namespace, store_id=binding.store_id, root_id=binding.root_id)
        monkeypatch.setattr(transitions, "recheck_payload_binding", _unexpected_recheck)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(transitions.PayloadTransitionError) as error:
                _apply(conn, cast(PayloadBinding, other), State.ACTIVE)
            assert type(error.value) is transitions.PayloadTransitionError
            assert writes == []
        _assert_unchanged(ledger_db, binding, State.ACTIVE)

    @pytest.mark.parametrize("hint", [0, 1])
    def test_stored_decision_scalars(self, ledger_db: LandscapeDB, tmp_path: Path, hint: int) -> None:
        """POSITIVE CONTROL for stored values and JSON scalar types at the text limits, without proving byte durability."""
        from elspeth.core.payload_ledger.transitions import DigestVersion, transition_digest

        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        receipt, operation, actor = "é" * 64, "o" * 128, "w" * 128
        with ledger_db.write_connection() as conn:
            transition_digest(
                conn,
                binding,
                sha256=DIGEST,
                expected=DigestVersion(State.ACTIVE, 7),
                state=State.ACTIVE,
                byte_receipt=receipt,
                protection_hint=hint,
                operation_id=operation,
                actor_id=actor,
            )
        with ledger_db.connection() as conn:
            row = conn.execute(select(digests)).one()
            decision = conn.execute(select(events)).one()
        assert row == (NAMESPACE, DIGEST, "ACTIVE", 7, receipt, hint, None)
        assert (decision.namespace, decision.sha256) == (row.namespace, row.sha256)
        assert (decision.event_kind, decision.operation_id, decision.actor_id) == ("DECISION", operation, actor)
        evidence = json.loads(decision.evidence_json)
        assert evidence == {
            "prior_state": "ACTIVE",
            "prior_incarnation": 7,
            "state": row.state,
            "incarnation": row.incarnation,
            "byte_receipt": row.byte_receipt,
            "protection_hint": row.protection_hint,
        }
        assert type(evidence["prior_state"]) is type(evidence["state"]) is type(row.state) is str
        assert type(evidence["prior_incarnation"]) is type(evidence["incarnation"]) is type(row.incarnation) is int
        assert type(evidence["byte_receipt"]) is type(row.byte_receipt) is str
        assert type(evidence["protection_hint"]) is type(row.protection_hint) is int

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
            assert conn.execute(select(digests)).one() == ("other", DIGEST, "ACTIVE", 7, None, 0, None)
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
        """Prove a handled decision failure preserves surrounding caller writes, without simulating a lost commit acknowledgement."""
        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        before, after = "b" * 64, "c" * 64
        with ledger_db.write_connection() as conn:
            # A test-local constraint makes only the middle decision conflict.
            conn.exec_driver_sql("CREATE UNIQUE INDEX one_decision_per_actor ON payload_audit_events (actor_id)")
            _apply(conn, binding, None, sha256=before)
            writes = _writes(conn)
            with pytest.raises(IntegrityError) as error:
                _apply(conn, binding, State.ACTIVE)
            assert type(error.value) is IntegrityError
            assert writes == ["update payload_digests", "insert payload_audit_events"]
            assert conn.in_transaction()
            _apply(conn, binding, None, sha256=after, actor_id="writer-24")
        with ledger_db.connection() as conn:
            assert set(conn.execute(select(digests)).tuples()) == {
                (NAMESPACE, before, "ACTIVE", 1, None, 1, None),
                (NAMESPACE, DIGEST, "ACTIVE", 7, None, 0, None),
                (NAMESPACE, after, "ACTIVE", 1, None, 1, None),
            }
            assert conn.execute(select(events.c.sha256, events.c.actor_id).order_by(events.c.sha256)).tuples().all() == [
                (before, "writer-23"),
                (after, "writer-24"),
            ]
        assert_ready(ledger_db, binding.root, binding)

    @pytest.mark.usefixtures("ignore_digest_insert")
    def test_zero_digest_insert(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """NEGATIVE CONTROL for refusal before a decision on a zero-row digest insert without a database exception."""
        from elspeth.core.payload_ledger.transitions import PayloadTransitionError

        binding = _prepare(ledger_db, tmp_path / "payloads", None)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError) as error:
                _apply(conn, binding, None)
            assert type(error.value) is PayloadTransitionError
            assert writes == ["insert payload_digests"]
        _assert_unchanged(ledger_db, binding, None)

    @pytest.mark.usefixtures("ignore_decision_insert")
    def test_zero_decisions(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """NEGATIVE CONTROL for rollback on a zero-row decision insert, without a database exception."""
        from elspeth.core.payload_ledger.transitions import PayloadTransitionError

        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError) as error:
                _apply(conn, binding, State.ACTIVE)
            assert type(error.value) is PayloadTransitionError
            assert writes == ["update payload_digests", "insert payload_audit_events"]
        _assert_unchanged(ledger_db, binding, State.ACTIVE)

    def test_guard_refusal_through_transition(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Prove a refused ACTIVE to DELETED update attempts no decision, without testing reservation authority."""
        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            refusal = None
            try:
                _apply(conn, binding, State.ACTIVE, state=State.DELETED)
            except IntegrityError as exc:
                refusal = exc
            assert writes == ["update payload_digests"]
            assert type(refusal) is IntegrityError
            assert str(refusal.orig).splitlines()[0] == "payload_digests transition refused"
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
        [
            (None, State.DELETING),
            (State.ACTIVE, State.DELETING),
            (State.DELETED, State.DELETING),
            (State.DELETING, State.ACTIVE),
            (State.DELETING, State.DELETED),
            (State.DELETING, State.DELETING),
        ],
    )
    def test_primitive_excludes_reservations(self, ledger_db: LandscapeDB, tmp_path: Path, prior: State | None, target: State) -> None:
        """Prove the primitive excludes reservation writes and returns, without testing CLOSED origin rules."""
        from elspeth.core.payload_ledger.transitions import PayloadTransitionError

        binding = _prepare(ledger_db, tmp_path / "payloads", prior)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError, match="payload reservation requires an epoch") as error:
                _apply(conn, binding, prior, state=target)
            assert type(error.value) is PayloadTransitionError
            assert writes == []
        _assert_unchanged(ledger_db, binding, prior)


class TestSQLiteTransitions(TransitionCases):
    """Exercise transitions on SQLite."""
