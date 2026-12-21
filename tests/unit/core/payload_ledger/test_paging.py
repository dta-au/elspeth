"""Real cursor fetches, bounded member writes and rollback at the last page."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Select, Update, event, select
from sqlalchemy.engine import ExecutionContext

from elspeth.contracts.payload_admission import ClaimRequest, PendingAttempt, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAttemptError,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadPinError,
    UsePin,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadAuditEventKind, PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger import pins as pin_service
from elspeth.core.payload_ledger.attempts import abort_on, claim_on, matches_attempt_on, reap_on, require_seal_on, seal_on
from elspeth.core.payload_ledger.authority import reserve_holder_on, retire_staging_on
from elspeth.core.payload_ledger.pins import (
    GrantActivation,
    activate_share_on,
    close_grant_on,
    expire_pin_on,
    issue_share_pin_on,
    matches_activation_on,
    matches_close_on,
    matches_import_on,
    matches_pin_on,
    matches_release_on,
    release_pin_on,
)
from elspeth.core.payload_ledger.provisioning import provision_payload_root

KEYS = tuple(f"{index:064x}" for index in range(203))
REPORTS = tuple(f"report-{index:03}" for index in range(203))


@dataclass
class _Read:
    chunk: int | None
    requested: list[int] = field(default_factory=list)
    batches: list[int] = field(default_factory=list)
    buffered: list[int] = field(default_factory=list)


class RecordingCursor:
    """Only the SQLite driver cursor and actual named PostgreSQL cursor mix this in."""

    observed: _Read | None = None

    def fetched(self, size: int, count: int) -> None:
        if self.observed is not None:
            self.observed.requested.append(size)
            self.observed.batches.append(count)


class _SQLiteCursor(sqlite3.Cursor, RecordingCursor):
    def fetchmany(self, size: int = 1) -> list[Any]:
        rows = super().fetchmany(size)
        self.fetched(size, len(rows))
        return rows

    def fetchall(self) -> list[Any]:
        rows = super().fetchall()
        if self.observed is not None:
            self.observed.buffered.append(len(rows))
        return rows


class _SQLiteConnection(sqlite3.Connection):
    def cursor(self, factory: type[sqlite3.Cursor] = _SQLiteCursor) -> sqlite3.Cursor:
        return super().cursor(factory)


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}", connect_args={"factory": _SQLiteConnection}) as db:
        yield db


def omitted_update(target: str) -> tuple[str, str, str]:
    return {
        "claims": ("payload_claims", "UPDATE OF state", f"NEW.sha256 = '{KEYS[-1]}'"),
        "acquisitions": ("payload_acquisitions", "UPDATE OF byte_receipt", f"NEW.sha256 = '{KEYS[-1]}'"),
        "links": ("payload_acquisition_quarantines", "INSERT", f"NEW.original_event_id = '{REPORTS[-1]}'"),
        "end_claim": ("payload_claims", "UPDATE OF protection_ended_by", f"NEW.sha256 = '{KEYS[-1]}'"),
        "end_acquisition": ("payload_acquisitions", "UPDATE OF protection_ended_by", f"NEW.sha256 = '{KEYS[-1]}'"),
        "release_pin": ("payload_pin_members", "UPDATE OF released_at", f"NEW.sha256 = '{KEYS[-1]}'"),
    }[target]


@pytest.fixture
def omit_tail(ledger_db: LandscapeDB, target: str) -> None:
    table, operation, condition = omitted_update(target)
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(f"CREATE TRIGGER drop_last BEFORE {operation} ON {table} WHEN {condition} BEGIN SELECT RAISE(IGNORE); END")


@dataclass
class _Trace:
    writes: dict[str, list[int]] = field(default_factory=lambda: {"claims": [], "acquisitions": []})
    reads: dict[str, list[_Read]] = field(default_factory=dict)

    def observe(self, conn: Connection, cursor: Any, sql: str, parameters: object, context: ExecutionContext, many: bool) -> None:
        if context.compiled is None:
            return
        statement = context.compiled.statement
        if isinstance(statement, Update):
            if statement.table is claims:
                self.writes["claims"].append(cursor.rowcount)
            if statement.table is acquisitions:
                self.writes["acquisitions"].append(cursor.rowcount)
            if statement.table is pin_members:
                self.writes.setdefault("pin_members", []).append(cursor.rowcount)
        if not isinstance(statement, Select):
            return
        projection = tuple(statement.selected_columns)
        for label, first, second in (
            ("coverage", attempts.c.manifest_hash, manifest.c.sha256),
            ("reports", quarantine.c.sha256, quarantine.c.original_event_id),
            ("links", links.c.sha256, links.c.original_event_id),
            ("staging", attempts.c.attempt_id, attempts.c.state),
            ("share", obligations.c.sha256, obligations.c.incarnation),
            ("pin", pin_members.c.sha256, pin_members.c.incarnation),
        ):
            if len(projection) >= 2 and projection[0] is first and projection[1] is second:
                options = context.execution_options
                observed = _Read(options["yield_per"] if "yield_per" in options else None)
                self.reads.setdefault(label, []).append(observed)
                if isinstance(cursor, RecordingCursor):
                    cursor.observed = observed
                else:
                    # psycopg's ordinary cursor has already buffered the whole SELECT.
                    assert conn.dialect.name == "postgresql"
                    observed.buffered.append(cursor.rowcount)

    def require_stream(self, label: str, count: int) -> None:
        assert self.reads[label]
        for read in self.reads[label]:
            assert read.chunk == 100
            assert not read.buffered
            assert read.requested and 0 < min(read.requested) <= max(read.requested) <= 100
            assert sum(read.batches) == count


@contextmanager
def _observe(conn: Connection) -> Iterator[_Trace]:
    trace = _Trace()
    event.listen(conn, "after_cursor_execute", trace.observe)
    try:
        yield trace
    finally:
        event.remove(conn, "after_cursor_execute", trace.observe)


def _proof(pending: PendingAttempt) -> tuple[VerifiedMember, ...]:
    return tuple(VerifiedMember.for_attempt(pending, m, byte_receipt=m.sha256) for m in pending.members)


@dataclass
class _Scenario:
    db: LandscapeDB
    binding: PayloadBinding
    authority: PayloadAuthority

    def acquire(self, keys: tuple[str, ...]) -> PendingAttempt:
        with self.db.write_connection() as conn:
            return claim_on(
                conn, self.binding, self.authority, attempt_id=uuid4().hex, members=tuple(ClaimRequest(key, True) for key in keys)
            )

    def seal(self, keys: tuple[str, ...]) -> SealedAttempt:
        pending = self.acquire(keys)
        with self.db.write_connection() as conn:
            return seal_on(conn, self.binding, pending, verified=_proof(pending))

    def issue(self, conn: Connection, sealed: SealedAttempt) -> tuple[GrantActivation, UsePin]:
        activation = activate_share_on(
            conn,
            self.binding,
            self.authority,
            scope="review",
            grant_hash="c" * 64,
            expires_at=read_landscape_decision_time(conn) + timedelta(minutes=5),
            publication_id="publication",
            operation_id="operation",
            owner_table="payload_grants",
            owner_key="share",
            seals=(sealed,),
            associations=tuple(PayloadAssociation("entries", m.sha256, True) for m in sealed.members),
        )
        pin = issue_share_pin_on(
            conn, self.binding, activation.grant, pin_id="pending-copy", owner_id="reader", duration=timedelta(minutes=1)
        )
        return activation, pin

    def report(self, key: str, names: tuple[str, ...]) -> None:
        with self.db.write_connection() as conn:
            now = read_landscape_decision_time(conn)
            conn.execute(
                events.insert(),
                [
                    {
                        "event_id": name,
                        "namespace": self.binding.namespace,
                        "sha256": key,
                        "event_kind": PayloadAuditEventKind.DISCREPANCY,
                        "operation_id": "check",
                        "actor_id": "worker",
                        "recorded_at": now,
                        "evidence_json": "{}",
                    }
                    for name in names
                ],
            )
            conn.execute(
                quarantine.insert(), [{"original_event_id": name, "namespace": self.binding.namespace, "sha256": key} for name in names]
            )


class PagingCases:
    @pytest.fixture
    def scenario(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Scenario:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            authority = reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.SHARE,
                holder_id="share",
                owner_id="issuer",
                request_id="request",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
        return _Scenario(ledger_db, binding, authority)

    def test_cursor_instrument_distinguishes_buffering_streaming_and_other_queries(self, scenario: _Scenario) -> None:
        scenario.report(KEYS[0], REPORTS)
        query = select(quarantine.c.sha256, quarantine.c.original_event_id)
        with scenario.db.connection() as conn, _observe(conn) as trace:
            conn.execute(select(quarantine.c.namespace)).all()
            assert not trace.reads
            assert len(conn.execute(query).all()) == len(REPORTS)
            assert trace.reads.pop("reports")[0].buffered == [len(REPORTS)]
            with conn.execute(query.execution_options(yield_per=100)) as rows:
                assert len(tuple(rows)) == len(REPORTS)
            trace.require_stream("reports", len(REPORTS))

    def test_one_atomic_seal_pages_receipts_and_claims(self, scenario: _Scenario) -> None:
        pending = scenario.acquire(KEYS)
        with scenario.db.write_connection() as conn:
            with conn.begin_nested() as caller, _observe(conn) as observed:
                sealed = seal_on(conn, scenario.binding, pending, verified=_proof(pending))
                assert matches_attempt_on(conn, scenario.binding, sealed)
                assert observed.writes == {"acquisitions": [100, 100, 3], "claims": [100, 100, 3]}
                observed.require_stream("coverage", len(KEYS))
                caller.rollback()
            assert matches_attempt_on(conn, scenario.binding, pending)
            assert not matches_attempt_on(conn, scenario.binding, sealed)
        with scenario.db.connection() as conn:
            assert matches_attempt_on(conn, scenario.binding, pending)
            assert set(conn.scalars(select(digests.c.byte_receipt))) == {None}

    @pytest.mark.parametrize("target", ["claims", "acquisitions"])
    def test_last_page_missing_row_rolls_back_seal_inside_callers_savepoint(
        self, scenario: _Scenario, target: str, omit_tail: None
    ) -> None:
        pending = scenario.acquire(KEYS)
        with scenario.db.write_connection() as conn, conn.begin_nested() as caller:
            with _observe(conn) as observed, pytest.raises(PayloadAttemptError, match="Missing"):
                seal_on(conn, scenario.binding, pending, verified=_proof(pending))
            assert caller.is_active
            assert observed.writes[target] == [100, 100, 2]
            assert matches_attempt_on(conn, scenario.binding, pending)
        with scenario.db.connection() as conn:
            assert matches_attempt_on(conn, scenario.binding, pending)
            assert set(conn.execute(select(attempts.c.state, attempts.c.sealed_at))) == {("PENDING", None)}
            assert set(conn.execute(select(claims.c.sha256, claims.c.state))) == {(k, "PENDING") for k in KEYS}
            assert set(conn.execute(select(acquisitions.c.sha256, acquisitions.c.byte_receipt))) == {(k, None) for k in KEYS}
            assert set(conn.execute(select(digests.c.sha256, digests.c.byte_receipt))) == {(k, None) for k in KEYS}

    def test_open_discrepancies_page_within_one_digest_and_continue_to_the_next(self, scenario: _Scenario) -> None:
        first = scenario.acquire(KEYS[:2])
        with scenario.db.write_connection() as conn:
            seal_on(conn, scenario.binding, first, verified=_proof(first))
        scenario.report(KEYS[0], REPORTS)
        scenario.report(KEYS[1], ("other",))
        with scenario.db.write_connection() as conn, _observe(conn) as admission:
            pending = claim_on(
                conn,
                scenario.binding,
                scenario.authority,
                attempt_id=uuid4().hex,
                members=(ClaimRequest(KEYS[0], False), ClaimRequest(KEYS[1], False)),
            )
        assert [m.quarantine_ids for m in pending.members] == [REPORTS, ("other",)]
        assert [r.buffered for r in admission.reads["reports"]] == [[100], [100], [4]]
        with scenario.db.write_connection() as conn, _observe(conn) as coverage:
            assert matches_attempt_on(conn, scenario.binding, pending)
            sealed = seal_on(conn, scenario.binding, pending, verified=_proof(pending))
            require_seal_on(conn, scenario.binding, sealed)
            coverage.require_stream("links", len(REPORTS) + 1)
            coverage.require_stream("coverage", 2)
        with scenario.db.connection() as conn:
            assert not matches_attempt_on(
                conn,
                scenario.binding,
                replace(
                    sealed,
                    members=(
                        replace(sealed.members[0], quarantine_ids=REPORTS[:-1]),
                        sealed.members[1],
                    ),
                ),
            )
        scenario.report(KEYS[0], ("after-seal",))
        with scenario.db.write_connection() as conn, pytest.raises(PayloadAttemptError):
            require_seal_on(conn, scenario.binding, sealed)

    @pytest.mark.parametrize("target", ["links"])
    def test_lost_last_discrepancy_rolls_back_attempt_and_all_prior_link_pages(
        self, scenario: _Scenario, target: str, omit_tail: None
    ) -> None:
        original = scenario.acquire(KEYS[:1])
        scenario.report(KEYS[0], REPORTS)
        with scenario.db.write_connection() as conn, conn.begin_nested() as caller:
            with pytest.raises(PayloadAttemptError, match="exact coverage"):
                claim_on(conn, scenario.binding, scenario.authority, attempt_id=uuid4().hex, members=(ClaimRequest(KEYS[0], True),))
            assert caller.is_active
        with scenario.db.connection() as conn:
            assert conn.scalars(select(attempts.c.attempt_id)).all() == [original.attempt_id]
            assert conn.execute(select(links)).first() is None

    def test_confirmation_rejects_evidence_for_other_operations(self, scenario: _Scenario) -> None:
        pending = scenario.acquire(KEYS[:1])
        with scenario.db.connection() as conn:
            assert matches_attempt_on(conn, scenario.binding, pending)
            assert not matches_activation_on(conn, pending)
            assert not matches_close_on(conn, pending, retirement_id="other")
            assert not matches_import_on(conn, pending)
            assert not matches_pin_on(conn, pending)
            assert not matches_release_on(conn, pending)

    def test_share_and_pin_members_use_bounded_driver_reads(self, scenario: _Scenario) -> None:
        sealed = scenario.seal(KEYS)
        with scenario.db.write_connection() as conn, _observe(conn) as trace:
            _, pin = scenario.issue(conn, sealed)
        assert tuple(member.sha256 for member in pin.members) == KEYS
        with scenario.db.connection() as conn, _observe(conn) as committed:
            assert matches_pin_on(conn, pin)
        trace.require_stream("staging", 1)
        trace.require_stream("share", len(KEYS))
        trace.require_stream("pin", len(KEYS))
        committed.require_stream("pin", len(KEYS))

    def test_attempt_dispositions_page_pairs_and_preserve_earlier_reap(self, scenario: _Scenario) -> None:
        sealed = scenario.seal(KEYS)
        aborted = scenario.acquire(KEYS)
        pending = scenario.acquire(KEYS[:1])
        with scenario.db.write_connection() as conn, _observe(conn) as trace:
            abort_on(conn, scenario.binding, aborted, disposition_id="abort")
            reap_on(conn, scenario.binding, attempt_id=aborted.attempt_id)
            assert trace.writes == {"claims": [100, 100, 3], "acquisitions": [100, 100, 3]}
            for table in (claims, acquisitions):
                c = table.c
                assert set(conn.execute(select(c.attempt_id, c.sha256, c.protection_ended_by))) == {
                    *((aborted.attempt_id, k, "abort") for k in KEYS),
                    *((sealed.attempt_id, k, None) for k in KEYS),
                    (pending.attempt_id, KEYS[0], None),
                }
            assert set(conn.scalars(select(digests.c.protection_hint))) == {1}
        with scenario.db.write_connection() as conn, _observe(conn) as trace:
            retire_staging_on(conn, scenario.binding, scenario.authority, retirement_id="cancel")
            assert sorted(trace.writes["claims"]) == [1, 3, 100, 100]
            assert trace.writes["acquisitions"] == trace.writes["claims"]
        with scenario.db.write_connection() as conn, _observe(conn) as retry:
            retire_staging_on(conn, scenario.binding, scenario.authority, retirement_id="cancel")
            assert retry.writes == {"claims": [], "acquisitions": []}
            for table in (claims, acquisitions):
                c = table.c
                assert set(conn.execute(select(c.attempt_id, c.sha256, c.protection_ended_by))) == {
                    *((aborted.attempt_id, k, "abort") for k in KEYS),
                    *((sealed.attempt_id, k, "cancel") for k in KEYS),
                    (pending.attempt_id, KEYS[0], "cancel"),
                }
            assert set(conn.scalars(select(claims.c.retirement_id))) == {None}
            assert set(conn.scalars(select(digests.c.protection_hint))) == {0}

    @pytest.mark.parametrize("target", ["end_claim", "end_acquisition"])
    def test_skipped_disposition_rolls_back_parent_and_both_child_pages(self, scenario: _Scenario, target: str, omit_tail: None) -> None:
        attempt = scenario.acquire(KEYS) if target == "end_claim" else scenario.seal(KEYS)
        with scenario.db.write_connection() as conn, conn.begin_nested() as caller:
            with _observe(conn) as trace, pytest.raises(PayloadAttemptError):
                if isinstance(attempt, PendingAttempt):
                    abort_on(conn, scenario.binding, attempt, disposition_id="abort")
                else:
                    retire_staging_on(conn, scenario.binding, scenario.authority, retirement_id="retire")
            assert caller.is_active
            assert trace.writes["claims" if target == "end_claim" else "acquisitions"] == [100, 100, 2]
        with scenario.db.connection() as conn:
            assert matches_attempt_on(conn, scenario.binding, attempt)
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING
            assert conn.scalar(select(attempts.c.disposition_id)) is None
            for table in (claims, acquisitions):
                assert set(conn.execute(select(table.c.sha256, table.c.protection_ended_by))) == {(k, None) for k in KEYS}
            assert set(conn.scalars(select(digests.c.protection_hint))) == {1}

    def test_one_sided_disposition_cannot_be_reaped_or_confirmed(self, scenario: _Scenario) -> None:
        pending = scenario.acquire(KEYS[:1])
        with scenario.db.write_connection() as conn:
            conn.execute(
                attempts.update().values(
                    state=PayloadAttemptState.INVALIDATED, disposition_id="cancel", invalidated_at=read_landscape_decision_time(conn)
                )
            )
            conn.execute(claims.update().values(protection_ended_by="cancel"))
            with pytest.raises(PayloadAttemptError):
                reap_on(conn, scenario.binding, attempt_id=pending.attempt_id)
            assert conn.scalar(select(attempts.c.state)) == PayloadAttemptState.INVALIDATED
            with pytest.raises(PayloadAttemptError):
                retire_staging_on(conn, scenario.binding, scenario.authority, retirement_id="retire")
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING
            conn.execute(
                holders.update().values(
                    state=PayloadHolderState.RETIRED, retirement_id="retire", retired_at=read_landscape_decision_time(conn)
                )
            )
            with pytest.raises(PayloadAttemptError):
                retire_staging_on(conn, scenario.binding, scenario.authority, retirement_id="retire")

    @pytest.mark.parametrize("expired", [True, False])
    def test_pin_release_copies_exact_time_for_every_member(
        self, scenario: _Scenario, monkeypatch: pytest.MonkeyPatch, expired: bool
    ) -> None:
        sealed = scenario.seal(KEYS)
        with scenario.db.write_connection() as conn:
            activation, pin = scenario.issue(conn, sealed)
            close_grant_on(conn, scenario.binding, activation.grant, retirement_id="close")
        release = expire_pin_on if expired else release_pin_on
        decision = pin.expires_at if expired else pin.issued_at + timedelta(milliseconds=1)
        monkeypatch.setattr(pin_service, "read_landscape_decision_time", lambda _: decision)
        with scenario.db.write_connection() as conn, _observe(conn) as trace:
            assert matches_pin_on(conn, pin)
            assert set(conn.scalars(select(pin_members.c.released_at))) == {None}
            release(conn, scenario.binding, pin)
            assert trace.writes["pin_members"] == [100, 100, 3]
        with scenario.db.write_connection() as conn, _observe(conn) as retry:
            release(conn, scenario.binding, pin)
            assert "pin_members" not in retry.writes
            assert matches_release_on(conn, pin)
            assert not matches_pin_on(conn, pin)
            released = conn.execute(select(pins.c.released_at)).scalar_one()
            assert released.replace(tzinfo=UTC) == decision
            assert set(conn.execute(select(pin_members.c.sha256, pin_members.c.released_at))) == {(k, released) for k in KEYS}

    @pytest.mark.parametrize("target", ["release_pin"])
    def test_skipped_pin_member_rolls_back_all_release_pages(self, scenario: _Scenario, target: str, omit_tail: None) -> None:
        sealed = scenario.seal(KEYS)
        with scenario.db.write_connection() as conn:
            _, pin = scenario.issue(conn, sealed)
        with scenario.db.write_connection() as conn, conn.begin_nested() as caller:
            with _observe(conn) as trace, pytest.raises(PayloadPinError):
                release_pin_on(conn, scenario.binding, pin)
            assert caller.is_active
            assert trace.writes["pin_members"] == [100, 100, 2]
        with scenario.db.connection() as conn:
            assert matches_pin_on(conn, pin)
            assert not matches_release_on(conn, pin)
            assert conn.execute(select(pins.c.released_at)).scalar_one() is None
            assert set(conn.execute(select(pin_members.c.sha256, pin_members.c.released_at))) == {(k, None) for k in KEYS}

    def test_parent_only_release_does_not_confirm_pin_members(self, scenario: _Scenario) -> None:
        sealed = scenario.seal(KEYS[:1])
        with scenario.db.write_connection() as conn:
            _, pin = scenario.issue(conn, sealed)
            conn.execute(pins.update().values(released_at=pin.expires_at))
            assert not matches_release_on(conn, pin)
            with pytest.raises(PayloadPinError):
                release_pin_on(conn, scenario.binding, pin)


class TestSQLitePaging(PagingCases):
    """Test DBAPI fetch sizes using a real SQLite cursor."""
