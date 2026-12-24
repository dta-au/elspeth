"""Holder reservations and exact, caller-owned publication authority."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import Connection, event, select

from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.payload_admission import ClaimRequest, RunPayloadAdmission, VerifiedMember
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAttemptError,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadRunMode,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    PayloadHolderState,
    payload_attempts_table,
    payload_digests_table,
    payload_holders_table,
)
from elspeth.core.payload_ledger.admission import admit_run_on
from elspeth.core.payload_ledger.attempts import claim_on, seal_on
from elspeth.core.payload_ledger.authority import require_authority_on, reserve_holder_on, retire_staging_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.fixtures.landscape import expire_leader_seat
from tests.unit.core.payload_ledger.test_admission import _header, _seat


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


@pytest.fixture
def skip_write(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_creation BEFORE INSERT ON payload_holders WHEN NEW.request_id='skip' BEGIN SELECT RAISE(IGNORE); END"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_retirement BEFORE UPDATE ON payload_holders WHEN NEW.retirement_id='skip' BEGIN SELECT RAISE(IGNORE); END"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_invalidation BEFORE UPDATE ON payload_attempts WHEN NEW.disposition_id='partial' "
            "BEGIN SELECT RAISE(IGNORE); END"
        )


def _reserve(
    conn: Connection,
    binding: PayloadBinding,
    *,
    kind: PayloadHolderKind = PayloadHolderKind.RUN,
    request_id: str = "create",
    expires_at: datetime | None = None,
) -> PayloadAuthority:
    return reserve_holder_on(
        conn,
        binding,
        kind=kind,
        holder_id="destination",
        owner_id="owner",
        request_id=request_id,
        expires_at=expires_at if expires_at is not None else read_landscape_decision_time(conn) + timedelta(minutes=10),
    )


@pytest.mark.parametrize("generation", [True, False, -1, 0, 2**63, 1.0])
def test_holder_generation_is_a_positive_storable_integer(generation: object) -> None:
    with pytest.raises(PayloadAuthorityError):
        HolderKey(PayloadHolderKind.RUN, "destination", cast(int, generation))


def test_holder_requires_nominal_kind_and_real_token() -> None:
    with pytest.raises(PayloadAuthorityError):
        HolderKey(cast(PayloadHolderKind, "RUN"), "destination", 1)
    key = HolderKey(PayloadHolderKind.RUN, "destination", 1)
    with pytest.raises(PayloadAuthorityError):
        PayloadAuthority(key, "worker", 1, reservation_id=uuid4().hex)
    with pytest.raises(PayloadAuthorityError):
        PayloadAuthority(key, "worker", 1, reservation_id=uuid4().hex, token=cast(CoordinationToken, object()))
    with pytest.raises(PayloadAuthorityError):
        PayloadAuthority(key, "worker", None, reservation_id="bad")


class AuthorityCases:
    @pytest.mark.parametrize("name", ["RUN", "SHARE"])
    def test_retry_requires_exact_reservation(self, ledger_db: LandscapeDB, tmp_path: Path, name: str) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        kind = PayloadHolderKind(name)
        with ledger_db.write_connection() as conn:
            until = read_landscape_decision_time(conn) + timedelta(minutes=10)
            first = reserve_holder_on(
                conn, binding, kind=kind, holder_id="destination", owner_id="owner", request_id="create", expires_at=until
            )
            assert first.holder == HolderKey(kind, "destination", 1)
            assert first.reservation_id == conn.execute(select(payload_holders_table.c.reservation_id)).scalar_one()

        with ledger_db.write_connection() as conn:
            replay = reserve_holder_on(
                conn, binding, kind=kind, holder_id="destination", owner_id="owner", request_id="create", expires_at=until
            )
            assert replay == first
            for owner, request, deadline in (
                ("different", "create", until),
                ("owner", "different", until),
                ("owner", "create", until + timedelta(microseconds=1)),
            ):
                with pytest.raises(PayloadAuthorityError):
                    reserve_holder_on(
                        conn, binding, kind=kind, holder_id="destination", owner_id=owner, request_id=request, expires_at=deadline
                    )
            require_authority_on(conn, binding, first)
            assert conn.execute(select(payload_holders_table.c.generation)).scalars().all() == [1]

    def test_reserved_generation_requires_matching_binding_and_owner(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            first = _reserve(conn, binding)
            for other in (
                replace(first, worker_id="another"),
                replace(first, holder=replace(first.holder, generation=2)),
                replace(first, holder=replace(first.holder, holder_id="another")),
                replace(first, holder=replace(first.holder, kind=PayloadHolderKind.SHARE)),
            ):
                with pytest.raises(PayloadAuthorityError):
                    require_authority_on(conn, binding, other)
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, replace(binding, namespace="another"), first)
            for other_binding in (replace(binding, root_id="invalid"), replace(binding, store_id="invalid")):
                with pytest.raises(PayloadBindingError):
                    require_authority_on(conn, other_binding, first)
                with pytest.raises(PayloadBindingError):
                    _reserve(conn, other_binding)
            require_authority_on(conn, binding, first)

    def test_caller_transaction_required_and_decides_commit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with pytest.raises(RuntimeError, match="discard"), ledger_db.write_connection() as conn:
            stage = _reserve(conn, binding)
            raise RuntimeError("discard")
        with ledger_db.engine.connect() as conn:
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, stage)
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, expires_at=datetime(2099, 1, 1, tzinfo=UTC))
            assert not conn.in_transaction()
            assert conn.execute(select(payload_holders_table)).all() == []
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, stage)

    @pytest.mark.parametrize("new_request", ["create", "different"])
    def test_rolled_back_handle_cannot_act_for_reused_generation(self, ledger_db: LandscapeDB, tmp_path: Path, new_request: str) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        until = datetime(2099, 1, 1, tzinfo=UTC)
        with pytest.raises(RuntimeError, match="discard"), ledger_db.write_connection() as conn:
            abandoned = _reserve(conn, binding, expires_at=until)
            raise RuntimeError("discard")
        with ledger_db.write_connection() as conn:
            current = _reserve(conn, binding, request_id=new_request, expires_at=until)
        assert current.holder == abandoned.holder
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, abandoned)
            with pytest.raises(PayloadAuthorityError):
                claim_on(conn, binding, abandoned, attempt_id=uuid4().hex, members=(ClaimRequest("b" * 64, True),))
            with pytest.raises(PayloadAuthorityError):
                retire_staging_on(conn, binding, abandoned, retirement_id="stale")
            require_authority_on(conn, binding, current)
            assert conn.execute(select(payload_attempts_table)).all() == []

    def test_staging_retirement_and_request_identity_survive_rollover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            until = read_landscape_decision_time(conn) + timedelta(minutes=5)
            first = _reserve(conn, binding, expires_at=until)
            with pytest.raises(PayloadAuthorityError):
                retire_staging_on(conn, binding, replace(first, worker_id="other"), retirement_id="cancel")
            retire_staging_on(conn, binding, first, retirement_id="cancel")
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, expires_at=until)
            with pytest.raises(PayloadAuthorityError):
                retire_staging_on(conn, binding, first, retirement_id="other")
            second = _reserve(conn, binding, request_id="next")
            assert second.holder == replace(first.holder, generation=2)
            retire_staging_on(conn, binding, first, retirement_id="cancel")
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, first)
            require_authority_on(conn, binding, second)
            retire_staging_on(conn, binding, second, retirement_id="finish")
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, expires_at=until)
            rows = conn.execute(select(payload_holders_table).order_by(payload_holders_table.c.generation)).all()
            assert [(row.generation, row.state, row.retirement_id) for row in rows] == [(1, "RETIRED", "cancel"), (2, "RETIRED", "finish")]

    def test_skipped_writes_and_partial_retirement_roll_back(self, ledger_db: LandscapeDB, tmp_path: Path, skip_write: None) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, request_id="skip")
            stage = _reserve(conn, binding)
            claim_on(conn, binding, stage, attempt_id=uuid4().hex, members=(ClaimRequest("a" * 64, True),))
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAuthorityError):
                retire_staging_on(conn, binding, stage, retirement_id="skip")
            with pytest.raises(PayloadAttemptError):
                retire_staging_on(conn, binding, stage, retirement_id="partial")
            require_authority_on(conn, binding, stage)
            assert conn.execute(select(payload_attempts_table.c.state)).scalar_one() == PayloadAttemptState.PENDING
            assert conn.execute(select(payload_digests_table.c.protection_hint)).scalar_one() == 1
            retire_staging_on(conn, binding, stage, retirement_id="finish")
            assert conn.execute(select(payload_attempts_table.c.state)).scalar_one() == PayloadAttemptState.INVALIDATED
            assert conn.execute(select(payload_digests_table.c.protection_hint)).scalar_one() == 0

    def test_retirement_preserves_another_holder_on_the_same_digest(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        shared, other = "a" * 64, "b" * 64
        with ledger_db.write_connection() as conn:
            stage = _reserve(conn, binding)
            share = _reserve(conn, binding, kind=PayloadHolderKind.SHARE)
        with ledger_db.write_connection() as conn:
            a = claim_on(conn, binding, stage, attempt_id=uuid4().hex, members=(ClaimRequest(shared, True),))
            b = claim_on(conn, binding, stage, attempt_id=uuid4().hex, members=(ClaimRequest(other, True),))
            c = claim_on(conn, binding, share, attempt_id=uuid4().hex, members=(ClaimRequest(shared, True),))
        with ledger_db.write_connection() as conn:
            seal_on(conn, binding, a, verified=(VerifiedMember.for_attempt(a, a.members[0], byte_receipt="receipt"),))
        with ledger_db.write_connection() as conn:
            retire_staging_on(conn, binding, stage, retirement_id="release")
        with ledger_db.write_connection() as conn:
            assert {row.attempt_id: (row.state, row.disposition_id) for row in conn.execute(select(payload_attempts_table))} == {
                a.attempt_id: (PayloadAttemptState.RETIRED, "release"),
                b.attempt_id: (PayloadAttemptState.INVALIDATED, "release"),
                c.attempt_id: (PayloadAttemptState.PENDING, None),
            }
            assert {row.sha256: row.protection_hint for row in conn.execute(select(payload_digests_table))} == {shared: 1, other: 0}
            seal_on(conn, binding, c, verified=(VerifiedMember.for_attempt(c, c.members[0], byte_receipt="receipt"),))

    @pytest.mark.parametrize("active", [False, True])
    def test_deadline_refuses_new_work_without_implicitly_releasing_the_holder(
        self, ledger_db: LandscapeDB, tmp_path: Path, active: bool
    ) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            now = read_landscape_decision_time(conn)
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, expires_at=now)
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, expires_at=now.replace(tzinfo=None) + timedelta(days=1))
            past = now - timedelta(minutes=5)
            reservation_id = uuid4().hex
            conn.execute(
                payload_holders_table.insert().values(
                    kind=PayloadHolderKind.SHARE,
                    holder_id="destination",
                    generation=1,
                    namespace=binding.namespace,
                    state=PayloadHolderState.STAGING,
                    owner_id="owner",
                    request_id="create",
                    reservation_id=reservation_id,
                    expire_unadmitted=False,
                    created_at=past - timedelta(minutes=1),
                    reserved_until=past,
                    expires_at=past,
                )
            )
            if active:
                conn.execute(payload_holders_table.update().values(state=PayloadHolderState.ACTIVE))
            authority = PayloadAuthority(HolderKey(PayloadHolderKind.SHARE, "destination", 1), "owner", None, reservation_id=reservation_id)
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, authority)
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, kind=PayloadHolderKind.SHARE, request_id="next")
            assert conn.execute(select(payload_holders_table.c.retired_at)).one() == (None,)
            if active:
                with pytest.raises(PayloadAuthorityError):
                    retire_staging_on(conn, binding, authority, retirement_id="expire")
            else:
                retire_staging_on(conn, binding, authority, retirement_id="expire")
                assert _reserve(conn, binding, kind=PayloadHolderKind.SHARE, request_id="next").holder.generation == 2

    def test_holder_and_binding_precede_fresh_database_clock(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            until = read_landscape_decision_time(conn) + timedelta(minutes=10)
            statements: list[str] = []

            @event.listens_for(conn, "before_cursor_execute")
            def record(connection: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
                statements.append(statement)

            def verify_order() -> None:
                holder = next(i for i, sql in enumerate(statements) if "FROM payload_holders" in sql)
                namespace = next(i for i, sql in enumerate(statements) if "FROM payload_namespaces" in sql)
                clock = next(i for i, sql in enumerate(statements) if "strftime(" in sql or "clock_timestamp(" in sql)
                assert holder < namespace < clock
                if conn.dialect.name == "postgresql":
                    assert "FOR UPDATE" in statements[holder] and "FOR UPDATE" in statements[namespace]

            stage = _reserve(conn, binding, expires_at=until)
            verify_order()
            statements.clear()
            require_authority_on(conn, binding, stage)
            verify_order()
            statements.clear()
            retire_staging_on(conn, binding, stage, retirement_id="cancel")
            verify_order()

    def test_active_share_requires_owner_and_cannot_be_restaged(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            until = read_landscape_decision_time(conn) + timedelta(minutes=10)
            share = _reserve(conn, binding, kind=PayloadHolderKind.SHARE, expires_at=until)
            conn.execute(payload_holders_table.update().values(state=PayloadHolderState.ACTIVE, expires_at=until - timedelta(minutes=1)))
            require_authority_on(conn, binding, share)
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, replace(share, worker_id="other"))
            with pytest.raises(PayloadAuthorityError):
                _reserve(conn, binding, kind=PayloadHolderKind.SHARE, expires_at=until)
            with pytest.raises(PayloadAuthorityError):
                retire_staging_on(conn, binding, share, retirement_id="cancel")

    def test_active_run_requires_current_leader_even_after_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            staging = _reserve(conn, binding)
        run_id = staging.holder.holder_id
        request = RunPayloadAdmission(binding, staging, "create", (), PayloadRunMode.RUNNABLE)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=run_id, admission=request, permit=None) as created:
            _header(conn, created, run_id=run_id, permit=None)
            token = _seat(conn, RunCoordinationRepository(ledger_db.engine), run_id=run_id)
            leader = PayloadAuthority(
                staging.holder, token.worker_id, token.leader_epoch, reservation_id=staging.reservation_id, token=token
            )
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, leader)
        with pytest.raises(PayloadAuthorityError):
            replace(leader, worker_id="other")
        with pytest.raises(PayloadAuthorityError):
            replace(leader, seat_epoch=True)
        with pytest.raises(PayloadAuthorityError):
            replace(leader, token=cast(CoordinationToken, token.membership))
        with ledger_db.write_connection() as conn, pytest.raises(PayloadAuthorityError):
            require_authority_on(conn, binding, staging)
        expire_leader_seat(ledger_db, run_id)
        with fenced_leader_transaction(ledger_db.engine, token=token, window_seconds=80, verb="claim") as conn:
            require_authority_on(conn, binding, leader)
        expire_leader_seat(ledger_db, run_id)
        successor = RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=80, entry_point="resume"
        )
        assert successor.leader_epoch == token.leader_epoch + 1
        with fenced_leader_transaction(ledger_db.engine, token=successor, window_seconds=80, verb="claim") as conn:
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, leader)
            current = PayloadAuthority(
                staging.holder, successor.worker_id, successor.leader_epoch, reservation_id=staging.reservation_id, token=successor
            )
            require_authority_on(conn, binding, current)
            other_epoch = replace(successor, leader_epoch=token.leader_epoch)
            with pytest.raises(PayloadAuthorityError):
                require_authority_on(conn, binding, replace(current, seat_epoch=other_epoch.leader_epoch, token=other_epoch))

        RunCoordinationRepository(ledger_db.engine).depart_worker(member_token=successor.membership)
        with ledger_db.write_connection() as conn, pytest.raises(PayloadAuthorityError, match="membership"):
            require_authority_on(conn, binding, current)


class TestSQLiteAuthority(AuthorityCases):
    """Exercise holder lifecycle on a file-backed SQLite database."""
