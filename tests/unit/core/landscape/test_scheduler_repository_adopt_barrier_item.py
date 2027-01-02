"""Slice 3 (ADR-030 §E.2): ``adopt_blocked_barrier_item`` — fenced, backdated adoption.

The journal-first intake verb: epoch fence, then the
``barrier_adopted_epoch NULL → epoch`` CAS, then (aggregation arm) the
``batch_members`` row and the BUFFERED ``token_outcomes`` row — ONE
``BEGIN IMMEDIATE`` transaction. ``token_outcomes`` has NO non-terminal
uniqueness (the only unique index is partial on ``completed=1``), so the
adoption CAS is the ONLY double-BUFFERED guard: the idempotent
``adopted=False`` skip is what makes the F2 duplicate-acceptance regression
structurally impossible.

Stale-epoch refusal mirrors tests/unit/core/landscape/test_leader_fence_stale_token.py:
raise :class:`RunLeadershipLostError` + exactly one ``fence_refusal`` event +
ZERO payload mutation.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, insert, select, update

from elspeth.contracts import BatchStatus, NodeType, RunStatus
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.landscape.scheduler_repository import (
    BatchMembershipSpec,
    BufferedOutcomeSpec,
    TokenSchedulerRepository,
)
from elspeth.core.landscape.schema import (
    batch_members_table,
    batches_table,
    nodes_table,
    rows_table,
    run_coordination_events_table,
    run_coordination_table,
    runs_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import landscape_database_now, make_landscape_db, recorded_read_ordinal
from tests.helpers.run_coordination import register_run_leader

RUN_ID = "run-adopt-1"
WORKER = f"worker:{RUN_ID}:deadbeef"
NOW = datetime(2026, 6, 12, 12, 0, 0, tzinfo=UTC)
NODE_ID = "transform-1"
SOURCE_NODE_ID = "source-1"
BARRIER_KEY = "agg-node-1"
BATCH_ID = "batch-1"


def _payload_json() -> str:
    return TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))


@pytest.fixture
def db() -> LandscapeDB:
    return make_landscape_db()


@pytest.fixture
def token(db: LandscapeDB) -> CoordinationToken:
    """Seed a RUNNING run + nodes + a DRAFT batch; mint the epoch-1 seat."""
    with db.engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=RUN_ID,
                started_at=NOW,
                config_hash=fake_sha256("cfg"),
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status=RunStatus.RUNNING.value,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for node_id, node_type in ((SOURCE_NODE_ID, NodeType.SOURCE), (NODE_ID, NodeType.TRANSFORM)):
            conn.execute(
                insert(nodes_table).values(
                    run_id=RUN_ID,
                    node_id=node_id,
                    plugin_name="test",
                    node_type=node_type.value,
                    plugin_version="1.0",
                    determinism="deterministic",
                    config_hash=fake_sha256("cfg"),
                    config_json="{}",
                    registered_at=NOW,
                )
            )
        conn.execute(
            insert(batches_table).values(
                batch_id=BATCH_ID,
                run_id=RUN_ID,
                aggregation_node_id=NODE_ID,
                attempt=0,
                status="draft",
                created_at=NOW,
            )
        )
    return register_run_leader(RunCoordinationRepository(db.engine), run_id=RUN_ID, worker_id=WORKER, window_seconds=80.0)


def _bump_epoch(db: LandscapeDB) -> None:
    with db.engine.begin() as conn:
        conn.execute(
            update(run_coordination_table)
            .where(run_coordination_table.c.run_id == RUN_ID)
            .values(leader_epoch=run_coordination_table.c.leader_epoch + 1)
        )


def _fence_refusals(db: LandscapeDB, verb: str) -> list[dict[str, object]]:
    with db.engine.connect() as conn:
        rows = (
            conn.execute(
                select(run_coordination_events_table)
                .where(run_coordination_events_table.c.run_id == RUN_ID)
                .where(run_coordination_events_table.c.event_type == "fence_refusal")
                .order_by(run_coordination_events_table.c.seq)
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows if json.loads(str(row["context_json"])).get("verb") == verb]


def _seed_blocked_barrier_hold(db: LandscapeDB, *, sequence: int, barrier_key: str = BARRIER_KEY) -> tuple[str, str, datetime]:
    """READY → LEASED → BLOCKED barrier hold; returns (token_id, work_item_id, blocked_at)."""
    repo = TokenSchedulerRepository(db.engine)
    token_id = f"token-{sequence}"
    row_id = f"row-{sequence}"
    with db.engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id=row_id,
                run_id=RUN_ID,
                source_node_id=SOURCE_NODE_ID,
                row_index=sequence,
                source_row_index=sequence,
                ingest_sequence=sequence,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256(f"hash-{row_id}"),
                created_at=NOW,
            )
        )
        conn.execute(insert(tokens_table).values(token_id=token_id, row_id=row_id, run_id=RUN_ID, created_at=NOW))
    repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER),
        token_id=token_id,
        row_id=row_id,
        node_id=NODE_ID,
        step_index=1,
        ingest_sequence=sequence,
        row_payload_json=_payload_json(),
    )
    claimed = repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER), lease_owner=WORKER, lease_seconds=60)
    assert claimed is not None and claimed.token_id == token_id
    repo.mark_blocked(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER),
        work_item_id=claimed.work_item_id,
        row_payload_json=claimed.row_payload_json,
        queue_key=None,
        barrier_key=barrier_key,
        expected_lease_owner=WORKER,
    )
    # The hold instant is Landscape database time stamped by mark_blocked
    # (ADR-047); the adoption backdates its BUFFERED outcome to it.
    blocked_at = _work_item(db, token_id)["barrier_blocked_at"]
    assert isinstance(blocked_at, datetime)
    return token_id, claimed.work_item_id, blocked_at.replace(tzinfo=UTC)


def _seed_blocked_collector_hold(db: LandscapeDB, *, sequence: int, collector_name: str) -> tuple[str, str, datetime]:
    """READY → LEASED → BLOCKED collector hold; returns (token_id, work_item_id, blocked_at).

    Seeds ``collector_name`` at the READY enqueue via ``repo.queue`` directly
    (``SchedulerQueueRepository``, WS4 Task 6's lane) rather than
    ``TokenSchedulerRepository.enqueue_ready`` (the compatibility facade):
    the facade's own passthrough was not extended to forward
    ``collector_name`` in this fix round — it is a WS3-owned file under the
    same shared-checkout deconfliction as barrier.py/dispositions.py, out of
    this task's lane. ``mark_blocked`` (used below via the facade normally)
    only transitions status/queue_key/barrier_key/lease fields, so it never
    touches ``collector_name`` — the value seeded at enqueue time survives
    the block transition unchanged.
    """
    repo = TokenSchedulerRepository(db.engine)
    token_id = f"token-collector-{sequence}"
    row_id = f"row-collector-{sequence}"
    with db.engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id=row_id,
                run_id=RUN_ID,
                source_node_id=SOURCE_NODE_ID,
                row_index=sequence,
                source_row_index=sequence,
                ingest_sequence=sequence,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256(f"hash-{row_id}"),
                created_at=NOW,
            )
        )
        conn.execute(insert(tokens_table).values(token_id=token_id, row_id=row_id, run_id=RUN_ID, created_at=NOW))
    repo.queue.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER),
        token_id=token_id,
        row_id=row_id,
        node_id=NODE_ID,
        step_index=1,
        ingest_sequence=sequence,
        row_payload_json=_payload_json(),
        collector_name=collector_name,
    )
    claimed = repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER), lease_owner=WORKER, lease_seconds=60)
    assert claimed is not None and claimed.token_id == token_id
    repo.mark_blocked(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER),
        work_item_id=claimed.work_item_id,
        row_payload_json=claimed.row_payload_json,
        queue_key=None,
        barrier_key=collector_barrier_key(collector_name, "g-1"),
        expected_lease_owner=WORKER,
    )
    blocked_at = _work_item(db, token_id)["barrier_blocked_at"]
    assert isinstance(blocked_at, datetime)
    return token_id, claimed.work_item_id, blocked_at.replace(tzinfo=UTC)


def test_facade_enqueue_ready_forwards_collector_name(db: LandscapeDB, token: CoordinationToken) -> None:
    """I-3 (fix round): the durable round-trip tests above are strong, but
    they all reach the durable table through repo.queue.enqueue_ready
    directly (see _seed_blocked_collector_hold's own docstring for why —
    at the time it was written, TokenSchedulerRepository.enqueue_ready
    itself, the FACADE every real production caller actually uses, had no
    collector_name parameter at all). That was the one silent-NULL site:
    a caller going through the facade with collector_name set would have
    it dropped with no error. Now that the facade forwards it (held-hunk
    item 3), pin the round trip through the facade specifically, not the
    sub-repository."""
    repo = TokenSchedulerRepository(db.engine)
    token_id = "token-facade-collector"
    row_id = "row-facade-collector"
    with db.engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id=row_id,
                run_id=RUN_ID,
                source_node_id=SOURCE_NODE_ID,
                row_index=0,
                source_row_index=0,
                ingest_sequence=0,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256(f"hash-{row_id}"),
                created_at=NOW,
            )
        )
        conn.execute(insert(tokens_table).values(token_id=token_id, row_id=row_id, run_id=RUN_ID, created_at=NOW))
    repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER),
        token_id=token_id,
        row_id=row_id,
        node_id=NODE_ID,
        step_index=1,
        ingest_sequence=0,
        row_payload_json=_payload_json(),
        collector_name="stitch",
    )
    assert _work_item(db, token_id)["collector_name"] == "stitch"


def _work_item(db: LandscapeDB, token_id: str) -> dict[str, object]:
    with db.engine.connect() as conn:
        row = conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == token_id)).mappings().one()
    return dict(row)


def _batch_members(db: LandscapeDB) -> list[dict[str, object]]:
    with db.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(batch_members_table)).mappings().all()]


def _outcomes(db: LandscapeDB, token_id: str) -> list[dict[str, object]]:
    with db.engine.connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                select(token_outcomes_table)
                .where(token_outcomes_table.c.token_id == token_id)
                .order_by(token_outcomes_table.c.recorded_at, token_outcomes_table.c.outcome_id)
            )
            .mappings()
            .all()
        ]


def _count(db: LandscapeDB, table) -> int:  # type: ignore[no-untyped-def]
    with db.engine.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


ADOPT_NOW = NOW + timedelta(seconds=30)


def _adopt(db: LandscapeDB, token: CoordinationToken, *, token_id: str, work_item_id: str, aggregation: bool = True, **overrides):  # type: ignore[no-untyped-def]
    repo = TokenSchedulerRepository(db.engine)
    kwargs = {
        "work_item_id": work_item_id,
        "token_id": token_id,
        "barrier_key": BARRIER_KEY,
        "membership": BatchMembershipSpec(batch_id=BATCH_ID, ordinal=0) if aggregation else None,
        "buffered_outcome": BufferedOutcomeSpec(batch_id=BATCH_ID, context={"branch": "left"}) if aggregation else None,
        "coordination_token": token,
    }
    kwargs.update(overrides)
    return repo.adopt_blocked_barrier_item(**kwargs)


class TestAdoption:
    def test_aggregation_arm_adopts_with_membership_and_backdated_buffered_outcome(self, db: LandscapeDB, token: CoordinationToken) -> None:
        token_id, work_item_id, blocked_at = _seed_blocked_barrier_hold(db, sequence=0)

        adopt_from = landscape_database_now(db.engine)
        result = _adopt(db, token, token_id=token_id, work_item_id=work_item_id)
        adopt_until = landscape_database_now(db.engine)

        assert result.adopted is True
        assert result.barrier_adopted_epoch == token.leader_epoch
        assert result.outcome_id is not None

        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.BLOCKED.value, "adoption marks, it does not transition"
        assert item["barrier_adopted_epoch"] == token.leader_epoch

        members = _batch_members(db)
        assert len(members) == 1
        assert members[0] == {"batch_id": BATCH_ID, "run_id": RUN_ID, "token_id": token_id, "ordinal": 0}

        outcomes = _outcomes(db, token_id)
        assert len(outcomes) == 1
        (outcome,) = outcomes
        assert outcome["outcome_id"] == result.outcome_id
        assert outcome["outcome"] is None
        assert outcome["path"] == "buffered"
        assert outcome["completed"] == 0
        assert outcome["batch_id"] == BATCH_ID
        recorded_at = outcome["recorded_at"]
        assert recorded_at.replace(tzinfo=UTC) == blocked_at, "§E.2 backdated accept: recorded_at == barrier_blocked_at, NOT now"
        context = json.loads(str(outcome["context_json"]))
        assert context["adopted_epoch"] == token.leader_epoch
        # The adoption instant is Landscape database time read inside the
        # fenced transaction (ADR-047), not a caller-supplied stamp.
        assert adopt_from <= datetime.fromisoformat(context["adopted_at"]) <= adopt_until
        assert context["branch"] == "left", "caller context merges in"

    def test_idempotent_readoption_skips_all_inserts(self, db: LandscapeDB, token: CoordinationToken) -> None:
        """The F2 regression pin: re-adoption is a success-SKIP — no second
        batch_members row, no second BUFFERED outcome (the adoption CAS is the
        ONLY double-BUFFERED guard)."""
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)
        first = _adopt(db, token, token_id=token_id, work_item_id=work_item_id)
        assert first.adopted is True

        second = _adopt(db, token, token_id=token_id, work_item_id=work_item_id)

        assert second.adopted is False
        assert second.barrier_adopted_epoch == token.leader_epoch
        assert second.outcome_id is None
        assert len(_batch_members(db)) == 1, "no second batch_members row"
        assert len(_outcomes(db, token_id)) == 1, "no second BUFFERED outcome"

    def test_earlier_epoch_marker_is_still_idempotent_skip(self, db: LandscapeDB, token: CoordinationToken) -> None:
        """Any non-NULL epoch counts as adopted: §E.4 treats adopted-at-any-epoch
        rows as restorable members; the intake filter is epoch-NULL."""
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)
        prior_epoch = token.leader_epoch  # pretend a prior leader at this epoch adopted
        with db.engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.token_id == token_id)
                .values(barrier_adopted_epoch=prior_epoch)
            )
        # A NEW epoch's leader (same worker identity, bumped seat epoch)
        # re-encounters the row (e.g. restore/intake re-entry).
        _bump_epoch(db)
        new_token = CoordinationToken(run_id=RUN_ID, worker_id=WORKER, leader_epoch=token.leader_epoch + 1)

        result = _adopt(db, new_token, token_id=token_id, work_item_id=work_item_id)

        assert result.adopted is False
        assert result.barrier_adopted_epoch == prior_epoch, "the prior adopter's epoch is reported, not ours"
        assert _batch_members(db) == []
        assert _outcomes(db, token_id) == []

    def test_coalesce_arm_is_cas_only(self, db: LandscapeDB, token: CoordinationToken) -> None:
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0, barrier_key="coalesce:merge")

        repo = TokenSchedulerRepository(db.engine)
        result = repo.adopt_blocked_barrier_item(
            work_item_id=work_item_id,
            token_id=token_id,
            barrier_key="coalesce:merge",
            membership=None,
            buffered_outcome=None,
            coordination_token=token,
        )

        assert result.adopted is True
        assert result.outcome_id is None
        assert _work_item(db, token_id)["barrier_adopted_epoch"] == token.leader_epoch
        assert _batch_members(db) == []
        assert _outcomes(db, token_id) == []

    def test_adopt_blocked_collector_item_is_cas_fenced(self, db: LandscapeDB, token: CoordinationToken) -> None:
        """Collector arrivals ride the SAME barrier_adopted_epoch CAS as coalesce
        (spec §5 decision 10: duplicate same-token arrival via lease-expiry
        redelivery is a CAS-fenced idempotent skip). adopt_blocked_barrier_item
        is generic over barrier_key's shape (barrier.py:908-990 has no
        collector-specific branch) — the compound "collector:<name>:<group_id>"
        key is just another string to the CAS UPDATE predicate."""
        token_id, work_item_id, _blocked_at = _seed_blocked_collector_hold(db, sequence=0, collector_name="stitch")

        repo = TokenSchedulerRepository(db.engine)
        adopt_kwargs = {
            "work_item_id": work_item_id,
            "token_id": token_id,
            "barrier_key": collector_barrier_key("stitch", "g-1"),
            "membership": None,
            "buffered_outcome": None,
            "coordination_token": token,
        }
        first = repo.adopt_blocked_barrier_item(**adopt_kwargs)
        assert first.adopted is True
        assert first.outcome_id is None
        assert _work_item(db, token_id)["barrier_adopted_epoch"] == token.leader_epoch

        second = repo.adopt_blocked_barrier_item(**adopt_kwargs)
        assert second.adopted is False  # idempotent skip — the double-accept guard
        assert _batch_members(db) == []
        assert _outcomes(db, token_id) == []

    def test_blocked_collector_item_counts_as_blocked_barrier_work(self, db: LandscapeDB, token: CoordinationToken) -> None:
        """leader_drain.py's EOF fixpoint gate: collector-buffered members keep
        the drain loop alive via list_blocked_barrier_items, which is
        non-filtered by barrier_key shape by design (barrier.py:1071). This is
        the journal-row half of the ratified always-journal pin (canon item
        11, executor half in test_collector_executor.py): every collector
        arrival is a durable BLOCKED row, and it carries collector_name."""
        _token_id, _work_item_id, _blocked_at = _seed_blocked_collector_hold(db, sequence=0, collector_name="stitch")

        repo = TokenSchedulerRepository(db.engine)
        items = repo.list_blocked_barrier_items(run_id=RUN_ID)
        assert [item.collector_name for item in items] == ["stitch"]
        assert [item.barrier_key for item in items] == [collector_barrier_key("stitch", "g-1")]


class TestAdoptionRefusals:
    @pytest.mark.parametrize(
        "status",
        [BatchStatus.EXECUTING, BatchStatus.COMPLETED, BatchStatus.FAILED],
    )
    def test_non_draft_batch_refusal_rolls_back_entire_adoption(
        self,
        db: LandscapeDB,
        token: CoordinationToken,
        status: BatchStatus,
    ) -> None:
        """A closed membership boundary rolls back CAS, member, and outcome."""
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)
        with db.write_connection() as conn:
            conn.execute(update(batches_table).where(batches_table.c.batch_id == BATCH_ID).values(status=status.value))

        with pytest.raises(AuditIntegrityError, match=rf"status {status.value!r}.*immutable"):
            _adopt(db, token, token_id=token_id, work_item_id=work_item_id)

        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.BLOCKED.value
        assert item["barrier_adopted_epoch"] is None, "adoption CAS must roll back"
        assert _batch_members(db) == [], "membership insert must roll back"
        assert _outcomes(db, token_id) == [], "BUFFERED outcome must not survive refusal"

    def test_stale_token_refused_with_fence_refusal_and_zero_mutation(self, db: LandscapeDB, token: CoordinationToken) -> None:
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)
        _bump_epoch(db)

        with pytest.raises(RunLeadershipLostError) as exc_info:
            _adopt(db, token, token_id=token_id, work_item_id=work_item_id)
        assert not isinstance(exc_info.value, AuditIntegrityError)

        item = _work_item(db, token_id)
        assert item["barrier_adopted_epoch"] is None, "CAS marker untouched"
        assert item["status"] == TokenWorkStatus.BLOCKED.value
        assert _batch_members(db) == [], "zero batch_members rows"
        assert _outcomes(db, token_id) == [], "zero token_outcomes rows"
        refusals = _fence_refusals(db, "adopt_blocked_barrier_item")
        assert len(refusals) == 1
        assert refusals[0]["worker_id"] == WORKER
        assert refusals[0]["leader_epoch"] == token.leader_epoch

    def test_row_not_blocked_is_tier1_with_zero_mutation(self, db: LandscapeDB, token: CoordinationToken) -> None:
        repo = TokenSchedulerRepository(db.engine)
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)
        # Terminalize it out from under the (hypothetical) intake listing.
        repo.mark_blocked_barrier_terminal(
            barrier_key=BARRIER_KEY,
            token_ids=(token_id,),
            coordination_token=token,
        )

        with pytest.raises(AuditIntegrityError, match="journal corruption"):
            _adopt(db, token, token_id=token_id, work_item_id=work_item_id)

        assert _batch_members(db) == []
        assert _outcomes(db, token_id) == []

    def test_missing_row_is_tier1(self, db: LandscapeDB, token: CoordinationToken) -> None:
        token_id, _work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)

        with pytest.raises(AuditIntegrityError, match="missing"):
            _adopt(db, token, token_id=token_id, work_item_id="no-such-work-item")

        assert _work_item(db, token_id)["barrier_adopted_epoch"] is None

    def test_wrong_barrier_key_is_tier1(self, db: LandscapeDB, token: CoordinationToken) -> None:
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)

        with pytest.raises(AuditIntegrityError, match="journal corruption"):
            _adopt(db, token, token_id=token_id, work_item_id=work_item_id, barrier_key="some-other-barrier")

        assert _work_item(db, token_id)["barrier_adopted_epoch"] is None

    def test_mixed_specs_are_tier1(self, db: LandscapeDB, token: CoordinationToken) -> None:
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)

        with pytest.raises(AuditIntegrityError, match="BOTH specs"):
            _adopt(db, token, token_id=token_id, work_item_id=work_item_id, buffered_outcome=None)
        with pytest.raises(AuditIntegrityError, match="BOTH specs"):
            _adopt(db, token, token_id=token_id, work_item_id=work_item_id, membership=None)

        assert _work_item(db, token_id)["barrier_adopted_epoch"] is None

    def test_batch_id_mismatch_between_specs_is_tier1(self, db: LandscapeDB, token: CoordinationToken) -> None:
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)

        with pytest.raises(AuditIntegrityError, match="exactly one batch"):
            _adopt(
                db,
                token,
                token_id=token_id,
                work_item_id=work_item_id,
                buffered_outcome=BufferedOutcomeSpec(batch_id="some-other-batch"),
            )

        assert _work_item(db, token_id)["barrier_adopted_epoch"] is None

    def test_crash_after_cas_rolls_back_everything(self, db: LandscapeDB, token: CoordinationToken) -> None:
        """Atomicity: a Tier-1 raised AFTER the CAS (missing batches row) rolls
        the whole transaction back — barrier_adopted_epoch stays NULL, the
        legitimate restore-reconcile disposition (crash-walk: leader crash
        mid-adoption). Mirrors test_complete_barrier_crash_atomicity."""
        token_id, work_item_id, _blocked_at = _seed_blocked_barrier_hold(db, sequence=0)

        with pytest.raises(AuditIntegrityError, match="not found"):
            _adopt(
                db,
                token,
                token_id=token_id,
                work_item_id=work_item_id,
                membership=BatchMembershipSpec(batch_id="batch-missing", ordinal=0),
                buffered_outcome=BufferedOutcomeSpec(batch_id="batch-missing"),
            )

        item = _work_item(db, token_id)
        assert item["barrier_adopted_epoch"] is None, "the CAS rolled back with the failed insert"
        assert item["status"] == TokenWorkStatus.BLOCKED.value
        assert _batch_members(db) == []
        assert _outcomes(db, token_id) == []
