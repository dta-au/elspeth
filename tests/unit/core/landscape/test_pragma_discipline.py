"""Storage-discipline verification on scheduler-bearing SQLite connections.

The token scheduler (``TokenSchedulerRepository``) persists its work queue in
``token_work_items`` / ``scheduler_events`` and depends on four SQLite PRAGMA
invariants for correctness: ``journal_mode=WAL`` (writer/reader concurrency),
``synchronous=FULL`` (power-loss durability), ``foreign_keys=ON``
(composite-FK run ownership actually enforced), and ``busy_timeout=5000``
(claim races wait instead of failing fast).  ``LandscapeDB._configure_sqlite``
applies them per-connection and ``_verify_sqlite_pragmas`` probe-and-asserts
at engine open; ``TokenSchedulerRepository.__init__`` re-probes as defence in
depth.  These tests pin the discipline on the exact connection shapes the
scheduler uses (archived issue elspeth-8536552dcb, elspeth-97f8509b35,
elspeth-addd3dc41f):

1. Every pooled connection — including concurrent ones and the
   ``engine.begin()`` write-transaction shape the repository uses — carries
   the full PRAGMA contract.
2. FK enforcement on scheduler tables is IMMEDIATE, not deferred: the schema
   declares no DEFERRABLE constraints and ``defer_foreign_keys`` stays 0, so
   an orphan work item is rejected at statement time, not commit time.
3. G27: ``claim_ready``'s SELECT + CAS-UPDATE transaction cannot double-lease
   under a second writer connection.  A committed lease is refused via the
   READY filter (returns ``None``); a rival attempting to claim INSIDE the
   open SELECT→UPDATE window is excluded at its own ``BEGIN IMMEDIATE``
   (option-c slice-1 write-intent discipline holds the write lock from
   BEGIN), so the window in which the CAS rowcount-0 path used to be the
   only guard no longer exists — never two live leases either way.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import IntegrityError, OperationalError

from elspeth.contracts import NodeType
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape import database
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.scheduler import SchedulerEventStore, SchedulerLeaseRepository, SchedulerQueueRepository
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    nodes_table,
    rows_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import landscape_database_now, recorded_read_ordinal
from tests.fixtures.sqlite_sync import PlantedSQLiteConnections, assert_planted
from tests.fixtures.sqlite_sync import plant_sqlite_normal_sync as plant_sqlite_normal_sync

RUN_ID = "run-pragma"
SCHEDULER_TABLES = ("token_work_items", "scheduler_events")


@pytest.fixture
def landscape_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
    yield db
    db.close()


def _row_payload_json() -> str:
    return TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))


def _insert_run_node_row_token(db: LandscapeDB, *, now: datetime) -> None:
    """Insert the minimal FK graph one READY work item needs."""
    with db.engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=RUN_ID,
                started_at=now,
                config_hash=fake_sha256("config"),
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status="running",
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for node_id, node_type, plugin in (
            ("source-a", NodeType.SOURCE, "csv"),
            ("normalize", NodeType.TRANSFORM, "identity"),
        ):
            conn.execute(
                insert(nodes_table).values(
                    run_id=RUN_ID,
                    node_id=node_id,
                    plugin_name=plugin,
                    node_type=node_type.value,
                    plugin_version="1.0",
                    determinism="deterministic",
                    config_hash=fake_sha256("config"),
                    config_json="{}",
                    registered_at=now,
                )
            )
        conn.execute(
            insert(rows_table).values(
                row_id="row-1",
                run_id=RUN_ID,
                source_node_id="source-a",
                row_index=0,
                source_row_index=0,
                ingest_sequence=0,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("hash-row-1"),
                created_at=now,
            )
        )
        conn.execute(
            insert(tokens_table).values(
                token_id="token-1",
                row_id="row-1",
                run_id=RUN_ID,
                created_at=now,
            )
        )
        for worker_id in ("owner-a", "owner-b", "owner-rival"):
            conn.execute(
                insert(run_workers_table).values(
                    worker_id=worker_id,
                    run_id=RUN_ID,
                    role="follower",
                    status="active",
                    registered_at=now,
                    heartbeat_expires_at=now + timedelta(hours=1),
                )
            )


def _enqueue_one_ready(repo: TokenSchedulerRepository, *, now: datetime) -> TokenWorkItem:
    return repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="owner-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=0,
        ingest_sequence=0,
        row_payload_json=_row_payload_json(),
    )


def _assert_pragma_contract(conn: Connection, planted: PlantedSQLiteConnections) -> None:
    assert conn.execute(text("PRAGMA journal_mode")).scalar_one() == "wal"
    assert_planted(planted, conn.connection.driver_connection)
    assert conn.execute(text("PRAGMA synchronous")).scalar_one() == 2
    assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
    assert conn.execute(text("PRAGMA busy_timeout")).scalar_one() == 5000


class TestSchedulerConnectionPragmaDiscipline:
    """The PRAGMA contract holds on every connection shape the scheduler uses."""

    def test_every_pooled_connection_carries_the_pragma_contract(
        self, tmp_path: Path, sqlite_starts_at_normal_sync: PlantedSQLiteConnections
    ) -> None:
        """Three simultaneously open connections each honour all four PRAGMAs.

        Holding the connections open concurrently forces the pool to mint
        distinct DBAPI connections, proving the ``connect`` listener fires per
        connection — not just on the probe connection at engine open.
        """
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as landscape_db:
            conns = [landscape_db.engine.connect() for _ in range(3)]
            try:
                distinct = {id(conn.connection.dbapi_connection) for conn in conns}
                assert len(distinct) == 3
                for conn in conns:
                    _assert_pragma_contract(conn, sqlite_starts_at_normal_sync)
            finally:
                for conn in conns:
                    conn.close()

    def test_write_transaction_connection_carries_the_pragma_contract(
        self, tmp_path: Path, sqlite_starts_at_normal_sync: PlantedSQLiteConnections
    ) -> None:
        """The ``engine.begin()`` shape — the repository's only write path — is covered.

        Every mutating method on ``TokenSchedulerRepository`` opens
        ``self._engine.begin()``; this pins that the transaction-scoped
        connection carries the same contract as a bare ``connect()``.
        """
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as landscape_db, landscape_db.engine.begin() as conn:
            _assert_pragma_contract(conn, sqlite_starts_at_normal_sync)

    def test_foreign_key_enforcement_is_immediate_not_deferred(self, landscape_db: LandscapeDB) -> None:
        """Scheduler-table FKs enforce at statement time, not at COMMIT.

        The schema deliberately declares no DEFERRABLE constraints — the
        idempotent-insert reconcile path (``_insert_work_item_idempotent``)
        relies on ``IntegrityError`` surfacing at INSERT time.  Two facets:
        the DDL carries no DEFERRABLE clause, and ``defer_foreign_keys``
        (the per-connection override that would postpone enforcement) is off.
        """
        with landscape_db.engine.connect() as conn:
            assert conn.execute(text("PRAGMA defer_foreign_keys")).scalar_one() == 0
            for table in SCHEDULER_TABLES:
                ddl = conn.execute(
                    text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
                    {"name": table},
                ).scalar_one()
                assert "deferrable" not in ddl.lower(), f"{table} DDL declares a DEFERRABLE constraint: {ddl}"

    def test_orphan_work_item_insert_is_rejected_at_the_database(self, landscape_db: LandscapeDB) -> None:
        """``foreign_keys=ON`` is enforcement, not documentation.

        A raw INSERT into ``token_work_items`` referencing a token that does
        not exist must violate the composite ``(token_id, run_id)`` FK at the
        database layer — bypassing the repository's reference validation to
        prove the constraint itself is live on a scheduler-bearing connection.
        """
        now = landscape_database_now(landscape_db.engine)
        _insert_run_node_row_token(landscape_db, now=now)
        with pytest.raises(IntegrityError), landscape_db.engine.begin() as conn:
            conn.execute(
                insert(token_work_items_table).values(
                    work_item_id="orphan-item",
                    run_id=RUN_ID,
                    token_id="token-does-not-exist",
                    row_id="row-1",
                    node_id="normalize",
                    step_index=0,
                    ingest_sequence=0,
                    row_payload_json=_row_payload_json(),
                    status=TokenWorkStatus.READY.value,
                    attempt=1,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                    lineage_path_json="[]",
                )
            )


class _RivalInterposingLeases(SchedulerLeaseRepository):
    """Test seam: a rival connection tries to claim between our SELECT and CAS-UPDATE.

    ``claim_ready`` SELECTs the next READY row, then ``claim_ready_row``
    issues the CAS-UPDATE.  Overriding the seam lets a second writer
    connection attempt a full claim in exactly that window, then delegates
    to the real production code — the SQL under test is unchanged.  Under
    the write-intent discipline (option-c slice 1) the rival is excluded at
    its own ``BEGIN IMMEDIATE``; the seam records the outcome either way.
    """

    def __init__(
        self,
        engine: object,
        *,
        events: SchedulerEventStore,
        rival: TokenSchedulerRepository,
    ) -> None:
        super().__init__(engine, events=events)  # type: ignore[arg-type]  # branded engine forwarded verbatim
        self._rival = rival
        self.rival_outcome: TokenWorkItem | OperationalError | None = None

    def claim_ready_row(
        self,
        conn: Connection,
        *,
        row: RowMapping,
        run_id: str,
        lease_owner: str,
        lease_seconds: int,
        membership_fenced: bool = False,
        strict_membership_fenced: bool = False,
        names_earlier_claims: bool = False,
    ) -> RowMapping | None:
        try:
            self.rival_outcome = self._rival.claim_ready(
                member_token=WorkerMembershipToken(run_id=run_id, worker_id="owner-rival"),
                lease_owner="owner-rival",
                lease_seconds=300,
            )
        except OperationalError as exc:
            self.rival_outcome = exc
        return super().claim_ready_row(
            conn,
            row=row,
            run_id=run_id,
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
            membership_fenced=membership_fenced,
            strict_membership_fenced=strict_membership_fenced,
            names_earlier_claims=names_earlier_claims,
        )


class _RivalInterposingRepository(TokenSchedulerRepository):
    """Facade wired with the rival-interposing lease component.

    The claim seam lives on :class:`SchedulerLeaseRepository` since the god
    -repository split (archived issue elspeth-ef9c36d767); the queue component is
    re-wired too because it composes the same lease CAS.
    """

    def __init__(self, engine: object, rival: TokenSchedulerRepository) -> None:
        super().__init__(engine)  # type: ignore[arg-type]  # branded engine forwarded verbatim
        self.leases = _RivalInterposingLeases(engine, events=self.events, rival=rival)  # type: ignore[arg-type]
        self.queue = SchedulerQueueRepository(engine, events=self.events, leases=self.leases)  # type: ignore[arg-type]

    @property
    def rival_outcome(self) -> TokenWorkItem | OperationalError | None:
        interposing = self.leases
        assert isinstance(interposing, _RivalInterposingLeases)
        return interposing.rival_outcome


class TestClaimReadyUnderSecondWriterConnection:
    """G27: the SELECT + CAS-UPDATE claim cannot double-lease across connections."""

    def _open_second_db(self, db_path: Path) -> LandscapeDB:
        return LandscapeDB.from_url(f"sqlite:///{db_path}")

    def test_leased_item_is_not_reclaimable_from_a_second_connection(self, tmp_path: Path) -> None:
        """A live lease taken on connection A is refused to connection B.

        Two independent engines over the same file (the closest unit-level
        analogue to two processes) each pass the PRAGMA probe; once A holds
        the lease, B's claim returns ``None`` and exactly one CLAIM_READY
        event exists in the durable journal.
        """
        db_a = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
        now = landscape_database_now(db_a.engine)
        try:
            _insert_run_node_row_token(db_a, now=now)
            repo_a = TokenSchedulerRepository(db_a.engine)
            _enqueue_one_ready(repo_a, now=now)

            db_b = self._open_second_db(tmp_path / "audit.db")
            try:
                repo_b = TokenSchedulerRepository(db_b.engine)

                claimed_a = repo_a.claim_ready(
                    member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="owner-a"), lease_owner="owner-a", lease_seconds=300
                )
                assert claimed_a is not None
                assert claimed_a.lease_owner == "owner-a"

                claimed_b = repo_b.claim_ready(
                    member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="owner-b"), lease_owner="owner-b", lease_seconds=300
                )
                assert claimed_b is None

                with db_a.engine.connect() as conn:
                    events = conn.execute(
                        select(scheduler_events_table.c.event_type, scheduler_events_table.c.to_lease_owner).where(
                            scheduler_events_table.c.run_id == RUN_ID
                        )
                    ).all()
                claim_events = [event for event in events if event.event_type == SchedulerEventType.CLAIM_READY.value]
                assert len(claim_events) == 1
                assert claim_events[0].to_lease_owner == "owner-a"
            finally:
                db_b.close()
        finally:
            db_a.close()

    def test_rival_claim_between_select_and_cas_update_is_lock_excluded(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A rival claim inside the SELECT→UPDATE window is excluded at BEGIN — never a double lease.

        Write-intent discipline (option-c slice 1): ``claim_ready`` begins
        with ``BEGIN IMMEDIATE``, holding the WAL write lock from BEGIN.  The
        rival's own ``BEGIN IMMEDIATE`` inside the window polls busy_timeout
        and raises the retryable "database is locked" ``OperationalError`` —
        the "rival commits in the window" interleaving the CAS rowcount-0
        path used to absorb can no longer occur.  The caller's claim wins;
        exactly one lease and one CLAIM_READY event exist afterward — the
        work item is never executed twice and never wedged.  (The CAS WHERE
        still re-verifies ``status == READY`` as belt-and-braces.)
        """
        db_a = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
        now = landscape_database_now(db_a.engine)
        try:
            _insert_run_node_row_token(db_a, now=now)
            db_b = self._open_second_db(tmp_path / "audit.db")
            try:
                rival = TokenSchedulerRepository(db_b.engine)
                repo_a = _RivalInterposingRepository(db_a.engine, rival)
                _enqueue_one_ready(repo_a, now=now)

                # Shrink the rival's busy_timeout and the window for which it
                # asks again, so its lock exclusion fails fast instead of
                # waiting out the production 5000 ms and 80 s.
                monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 0.1)
                raw = db_b.engine.raw_connection()
                try:
                    driver = raw.driver_connection
                    assert driver is not None
                    driver.execute("PRAGMA busy_timeout=100")
                finally:
                    raw.close()

                claimed_a = repo_a.claim_ready(
                    member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="owner-a"), lease_owner="owner-a", lease_seconds=300
                )

                assert claimed_a is not None
                assert claimed_a.lease_owner == "owner-a"
                assert isinstance(repo_a.rival_outcome, OperationalError)
                assert "database is locked" in str(repo_a.rival_outcome)

                # Serialized retry after the commit: refused via the READY
                # filter — clean None, single owner.
                assert (
                    rival.claim_ready(
                        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="owner-rival"),
                        lease_owner="owner-rival",
                        lease_seconds=300,
                    )
                    is None
                )

                with db_a.engine.connect() as conn:
                    item = conn.execute(select(token_work_items_table).where(token_work_items_table.c.run_id == RUN_ID)).mappings().one()
                    events = conn.execute(
                        select(scheduler_events_table.c.event_type, scheduler_events_table.c.to_lease_owner).where(
                            scheduler_events_table.c.run_id == RUN_ID
                        )
                    ).all()
                assert item["status"] == TokenWorkStatus.LEASED.value
                assert item["lease_owner"] == "owner-a"
                assert item["attempt"] == 1
                claim_events = [event for event in events if event.event_type == SchedulerEventType.CLAIM_READY.value]
                assert len(claim_events) == 1
                assert claim_events[0].to_lease_owner == "owner-a"
            finally:
                db_b.close()
        finally:
            db_a.close()
