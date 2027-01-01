"""Unit tests for Orchestrator.join_run() admission (ADR-030 §B.1, slice 5).

Pins contract (b) from the §H test matrix:
  test_join_attaches_follower_to_running_run — happy path: worker_id returned,
  run_workers row role=follower/status=active, worker_register event in ledger.

Plus the four refusal arms and atomicity guarantee:

- terminal run (COMPLETED) → JoinRefusedError("terminal")
- config_hash mismatch → JoinRefusedError("does not match")
- vacant seat / expired leader → JoinRefusedError("no live leader")
- filesystem preflight permission failure → JoinRefusedError(run_id, path)
- atomicity: the admission is ONE BEGIN IMMEDIATE transaction — leader +
  follower registered OR nothing (no ghost follower row on refusal)

Seat liveness is judged against the Landscape database clock (ADR-047):
``join_run`` carries no clock, the live seat is minted from database time and
the expired-seat arms lapse it through the database. Real file-backed SQLite
for the permission-failure test (in-memory has no filesystem).  The filesystem
preflight test uses ``unittest.mock.patch`` on ``os.access`` — no real chmod,
no process re-exec.
"""

from __future__ import annotations

import _thread
import dataclasses
import os
import sqlite3
import threading
import types
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, event, insert, select, update

from elspeth.contracts import ResumeCheck, RoutingMode
from elspeth.contracts.audit import Edge
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.coordination import WorkerMembershipToken, mint_worker_id
from elspeth.contracts.enums import NodeType, RunMode
from elspeth.contracts.errors import AuditIntegrityError, JoinNotReadyError, JoinRefusedError, OrchestrationInvariantError
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY, RateLimitPolicy
from elspeth.contracts.routing import EdgeInfo
from elspeth.contracts.types import NodeID
from elspeth.core.config import AggregationSettings, RateLimitSettings, TriggerConfig
from elspeth.core.landscape import database
from elspeth.core.landscape import run_coordination_repository as coordination_module
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time, read_landscape_transaction_time
from elspeth.core.landscape.factory import DataFlowReadRepository, RunLifecycleReadRepository
from elspeth.core.landscape.run_lifecycle_repository import RunSourceLifecycleRecord
from elspeth.core.landscape.schema import run_coordination_events_table, run_coordination_table, run_workers_table, runs_table
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.engine.orchestrator import join_admission
from elspeth.engine.orchestrator.core import Orchestrator
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import expire_leader_seat, make_landscape_db, make_recorder_with_run
from tests.helpers.run_coordination import make_worker_settings
from tests.helpers.state_engine import capture_state_engine_image

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RUN_ID = "run-join-test-1"
NOW = datetime(2026, 6, 13, 10, 0, 0, tzinfo=UTC)  # forensic seed stamps only
WINDOW = 80.0

# Sentinel config_hash used for all tests that need a matching hash.
# Raw insert bypasses begin_run so the seat image is fully controlled.
_SENTINEL_HASH = fake_sha256("sentinel-config-hash-abc123")

# Patches for resolve_config+stable_hash so joiner_config_hash == _SENTINEL_HASH.
_PATCH_RESOLVE = patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={})
_PATCH_HASH_SENTINEL = patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value=_SENTINEL_HASH)

_GRAPH_EDGE = EdgeInfo(from_node=NodeID("source"), to_node=NodeID("sink"), label="default", mode=RoutingMode.MOVE)
_RECORDED_EDGE = Edge(
    edge_id="edge-1",
    run_id=RUN_ID,
    from_node_id="source",
    to_node_id="sink",
    label="default",
    default_mode=RoutingMode.MOVE,
    created_at=NOW,
)
# The leader has started loading its source, so graph registration is complete.
_LOADING_SOURCE = RunSourceLifecycleRecord(source_node_id="source", source_name="primary", lifecycle_state="loading")
_SOURCE_NODE = types.SimpleNamespace(node_id="source", node_type=NodeType.SOURCE)
_SINK_NODE = types.SimpleNamespace(node_id="sink", node_type=NodeType.SINK)
_JOIN_INPUTS = {"config": types.SimpleNamespace(config={}), "graph": types.SimpleNamespace(get_edges=lambda: [_GRAPH_EDGE])}


@pytest.fixture
def _registered_graph_baseline() -> object:
    with (
        patch.object(RunLifecycleReadRepository, "get_run_source_lifecycle_records", return_value={"source": _LOADING_SOURCE}),
        patch.object(DataFlowReadRepository, "get_nodes", return_value=[_SOURCE_NODE, _SINK_NODE]),
        patch.object(DataFlowReadRepository, "get_edges", return_value=[_RECORDED_EDGE]),
        patch("elspeth.engine.orchestrator.join_admission.check_implementation_compatibility", return_value=ResumeCheck(can_resume=True)),
    ):
        yield


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _orchestrator(db: LandscapeDB) -> Orchestrator:
    return Orchestrator(db)


def _begin_run_with_leader(
    db: LandscapeDB,
    *,
    run_id: str = RUN_ID,
    config_hash: str = _SENTINEL_HASH,
    policy: RateLimitPolicy = NO_RATE_LIMIT_REGISTRY,
    mode: RunMode = RunMode.LIVE,
) -> str:
    """Seed a RUNNING run via raw INSERT whose seat is live for WINDOW seconds of database time.

    Returns the minted leader worker_id.  Uses raw INSERT (not begin_run) so
    the seat image is fully controlled; the deadline is minted from the
    Landscape database clock because that is what admission compares against.
    """
    leader_id = mint_worker_id(run_id)
    with db.write_connection() as conn:
        live_until = read_landscape_transaction_time(conn) + timedelta(seconds=WINDOW)
        conn.execute(
            insert(runs_table).values(
                run_id=run_id,
                run_mode=mode.value,
                replay_from_run_id=None if mode is RunMode.LIVE else "source",
                started_at=NOW,
                config_hash=config_hash,
                settings_json="{}",
                rate_limit_policy_json=policy.to_json(),
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                canonical_version=CANONICAL_VERSION,
                status="running",
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        conn.execute(
            insert(run_coordination_table).values(
                run_id=run_id,
                leader_worker_id=leader_id,
                leader_epoch=1,
                leader_heartbeat_expires_at=live_until,
                updated_at=NOW,
            )
        )
        conn.execute(
            insert(run_workers_table).values(
                worker_id=leader_id,
                run_id=run_id,
                role="leader",
                status="active",
                registered_at=NOW,
                heartbeat_expires_at=live_until,
            )
        )
    return leader_id


def _worker_rows(db: LandscapeDB, run_id: str = RUN_ID) -> list[dict[str, object]]:
    with db.engine.connect() as conn:
        rows = conn.execute(select(run_workers_table).where(run_workers_table.c.run_id == run_id)).mappings().all()
    return [dict(r) for r in rows]


def _coord_events(db: LandscapeDB, run_id: str = RUN_ID) -> list[dict[str, object]]:
    with db.engine.connect() as conn:
        rows = (
            conn.execute(
                select(run_coordination_events_table)
                .where(run_coordination_events_table.c.run_id == run_id)
                .order_by(run_coordination_events_table.c.seq)
            )
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


class TestJoinRealReadiness:
    """Exercise the recorded graph through the read-only Landscape repository."""

    def test_live_leader_waits_for_recorded_edges(self) -> None:
        setup = make_recorder_with_run(run_id=RUN_ID, leader_worker_id=f"worker:{RUN_ID}:leader")
        with _PATCH_RESOLVE, pytest.raises(JoinNotReadyError, match="not finished registering its graph"):
            _orchestrator(setup.db).join_run(run_id=RUN_ID, settings=make_worker_settings(), **_JOIN_INPUTS)
        assert [row for row in _worker_rows(setup.db) if row["role"] == "follower"] == []
        setup.db.close()


@pytest.mark.usefixtures("_registered_graph_baseline")
class TestJoinSourceLifecycleEvidence:
    """Stored lifecycle evidence is parsed in full and must cover the recorded source nodes."""

    @pytest.mark.parametrize(
        "records",
        [
            pytest.param({"source": dataclasses.replace(_LOADING_SOURCE, lifecycle_state="bogus")}, id="only-row-corrupt"),
            pytest.param(
                {
                    "source": _LOADING_SOURCE,
                    "second": dataclasses.replace(_LOADING_SOURCE, source_node_id="second", lifecycle_state="bogus"),
                },
                id="corrupt-after-non-ready",
            ),
        ],
    )
    def test_lifecycle_state_outside_enum_is_integrity_failure(self, records: dict[str, RunSourceLifecycleRecord]) -> None:
        db = make_landscape_db()
        _begin_run_with_leader(db)
        with (
            _PATCH_RESOLVE,
            _PATCH_HASH_SENTINEL,
            patch.object(RunLifecycleReadRepository, "get_run_source_lifecycle_records", return_value=records),
            pytest.raises(AuditIntegrityError, match="outside RunSourceLifecycleState") as exc_info,
        ):
            _orchestrator(db).join_run(run_id=RUN_ID, settings=make_worker_settings(), **_JOIN_INPUTS)
        assert isinstance(exc_info.value.__cause__, ValueError)
        assert [row for row in _worker_rows(db) if row["role"] == "follower"] == []
        db.close()

    @pytest.mark.parametrize(
        "nodes",
        [
            pytest.param([_SINK_NODE], id="row-without-source-node"),
            pytest.param(
                [_SOURCE_NODE, types.SimpleNamespace(node_id="second", node_type=NodeType.SOURCE), _SINK_NODE],
                id="source-node-without-row",
            ),
        ],
    )
    def test_registered_marker_requires_rows_for_exactly_the_source_nodes(self, nodes: list[types.SimpleNamespace]) -> None:
        db = make_landscape_db()
        _begin_run_with_leader(db)
        with (
            _PATCH_RESOLVE,
            _PATCH_HASH_SENTINEL,
            patch.object(DataFlowReadRepository, "get_nodes", return_value=nodes),
            pytest.raises(AuditIntegrityError, match="do not cover its recorded source nodes"),
        ):
            _orchestrator(db).join_run(run_id=RUN_ID, settings=make_worker_settings(), **_JOIN_INPUTS)
        assert [row for row in _worker_rows(db) if row["role"] == "follower"] == []
        db.close()

    def test_ready_subset_mid_seeding_is_not_ready_not_integrity_failure(self) -> None:
        """While every row is READY the leader may still be seeding: coverage is not checked yet."""
        db = make_landscape_db()
        _begin_run_with_leader(db)
        with (
            _PATCH_RESOLVE,
            _PATCH_HASH_SENTINEL,
            patch.object(
                RunLifecycleReadRepository,
                "get_run_source_lifecycle_records",
                return_value={"source": dataclasses.replace(_LOADING_SOURCE, lifecycle_state="ready")},
            ),
            patch.object(
                DataFlowReadRepository,
                "get_nodes",
                return_value=[_SOURCE_NODE, types.SimpleNamespace(node_id="second", node_type=NodeType.SOURCE), _SINK_NODE],
            ),
            pytest.raises(JoinNotReadyError, match="not finished registering its graph"),
        ):
            _orchestrator(db).join_run(run_id=RUN_ID, settings=make_worker_settings(), **_JOIN_INPUTS)
        assert [row for row in _worker_rows(db) if row["role"] == "follower"] == []
        db.close()


# ---------------------------------------------------------------------------
# §H test #2(b): happy path — test_join_attaches_follower_to_running_run
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_registered_graph_baseline")
class TestJoinAdmissionHappyPath:
    """§H contract (b): join_run attaches a follower to a RUNNING run."""

    def test_join_requires_the_leaders_injected_rate_limit_policy(self) -> None:
        db = make_landscape_db()
        original = RuntimeRateLimitConfig.from_settings(RateLimitSettings())
        capped = RuntimeRateLimitConfig.from_settings(RateLimitSettings(default_limiter_wait_seconds=2.5))
        _begin_run_with_leader(db, policy=RateLimitRegistry(original).policy())
        settings = make_worker_settings()
        before = capture_state_engine_image(db, run_id=RUN_ID)
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL:
            for registry in (RateLimitRegistry(capped), None):
                joiner = Orchestrator(db, rate_limit_registry=registry)
                with pytest.raises(JoinRefusedError, match="rate limit policy"):
                    joiner.join_run(RUN_ID, settings, **_JOIN_INPUTS)
                assert capture_state_engine_image(db, run_id=RUN_ID) == before
            matching = Orchestrator(db, rate_limit_registry=RateLimitRegistry(original))
            token = matching.join_run(RUN_ID, settings, **_JOIN_INPUTS)
        assert token.worker_id in {row["worker_id"] for row in _worker_rows(db)}

    @pytest.mark.parametrize("corrupt", [False, True])
    def test_policy_is_checked_when_the_run_appears_after_preflight(self, corrupt: bool) -> None:
        db = make_landscape_db()
        _begin_run_with_leader(db, policy=RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings())).policy())
        if corrupt:
            with db.write_connection() as conn:
                conn.execute(update(runs_table).where(runs_table.c.run_id == RUN_ID).values(rate_limit_policy_json="{}"))
        before = capture_state_engine_image(db, run_id=RUN_ID)
        with (
            _PATCH_RESOLVE,
            _PATCH_HASH_SENTINEL,
            patch.object(RunLifecycleReadRepository, "get_run", return_value=None),
            pytest.raises(
                AuditIntegrityError if corrupt else JoinRefusedError, match="rate_limit_policy_json" if corrupt else "rate limit policy"
            ),
        ):
            _orchestrator(db).join_run(RUN_ID, make_worker_settings(), **_JOIN_INPUTS)
        assert capture_state_engine_image(db, run_id=RUN_ID) == before

    def test_count_groups_are_checked_when_the_run_appears_after_preflight(self) -> None:
        db = make_landscape_db()
        _begin_run_with_leader(db)
        step = AggregationSettings(name="pairs", plugin="batch_stats", input="rows", on_error="discard", trigger=TriggerConfig(count=2))
        settings = make_worker_settings().model_copy(update={"aggregations": [step]})
        read = RunLifecycleReadRepository.get_run
        with (
            _PATCH_RESOLVE,
            _PATCH_HASH_SENTINEL,
            patch.object(RunLifecycleReadRepository, "get_run", autospec=True) as late,
            pytest.raises(JoinRefusedError, match='The step "pairs" groups rows by count'),
        ):
            late.side_effect = lambda *args, **kwargs: None if late.call_count == 1 else read(*args, **kwargs)
            _orchestrator(db).join_run(RUN_ID, settings, **_JOIN_INPUTS)
        assert late.call_count > 1
        assert [row["status"] for row in _worker_rows(db) if row["role"] == "follower"] == ["departed"]

    def test_join_attaches_follower_to_running_run(self) -> None:
        """Happy path: returns worker_id; follower row active; event in ledger."""
        db = make_landscape_db()
        _begin_run_with_leader(db)  # seeds run with _SENTINEL_HASH, seat live for WINDOW s of database time

        fake_settings = make_worker_settings()
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL:
            orch = _orchestrator(db)
            member = orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        # join_run returns the follower's membership token — the exact value
        # admit_follower established — naming the run and a fresh identity.
        assert member == WorkerMembershipToken(run_id=RUN_ID, worker_id=member.worker_id)
        worker_id = member.worker_id
        # worker_id has the expected shape
        assert worker_id.startswith(f"worker:{RUN_ID}:")
        assert len(worker_id.rsplit(":", 1)[1]) == 32  # uuid4().hex

        # run_workers row: role=follower, status=active
        workers = _worker_rows(db)
        follower_rows = [w for w in workers if w["worker_id"] == worker_id]
        assert len(follower_rows) == 1
        follower = follower_rows[0]
        assert follower["role"] == "follower"
        assert follower["status"] == "active"
        assert follower["run_id"] == RUN_ID

        # worker_register event in ledger (last event for this run)
        events = _coord_events(db)
        register_events = [e for e in events if e["event_type"] == "worker_register" and e["worker_id"] == worker_id]
        assert len(register_events) == 1
        assert register_events[0]["worker_id"] == worker_id

    def test_returned_worker_id_is_unique_per_call(self) -> None:
        """Single-use identity: two successive joins yield different worker_ids."""
        db = make_landscape_db()
        _begin_run_with_leader(db)

        fake_settings = make_worker_settings()
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL:
            orch = _orchestrator(db)
            wid1 = orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)
            wid2 = orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        assert wid1 != wid2


# ---------------------------------------------------------------------------
# Refusal arms
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_registered_graph_baseline")
class TestJoinAdmissionRefusals:
    """Four refusal arms: terminal run, config_hash mismatch, dead/vacant seat,
    filesystem permission failure."""

    @pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
    @pytest.mark.parametrize("agree", [True, False], ids=["nonlive", "conflicting-settings"])
    def test_requested_nonlive_join_refused_before_registration(self, mode: RunMode, agree: bool) -> None:
        db = make_landscape_db()
        _begin_run_with_leader(db)
        settings = make_worker_settings(mode if agree else RunMode.LIVE)
        inputs = {**_JOIN_INPUTS, "config": types.SimpleNamespace(config={"run_mode": mode.value, "replay_from": "source"})}
        with (
            _PATCH_RESOLVE,
            _PATCH_HASH_SENTINEL,
            pytest.raises(JoinRefusedError if agree else OrchestrationInvariantError, match="single worker" if agree else "disagree"),
        ):
            _orchestrator(db).join_run(RUN_ID, settings, **inputs)
        assert [worker["role"] for worker in _worker_rows(db)] == ["leader"]
        assert _coord_events(db) == []

    @pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
    def test_nonlive_run_is_single_worker(self, mode: RunMode) -> None:
        db = make_landscape_db()
        _begin_run_with_leader(db, run_id="source")
        _begin_run_with_leader(db, mode=mode)

        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL, pytest.raises(JoinRefusedError, match="single worker"):
            _orchestrator(db).join_run(RUN_ID, make_worker_settings(), **_JOIN_INPUTS)
        assert [worker["role"] for worker in _worker_rows(db)] == ["leader"]
        assert _coord_events(db) == []

    def test_terminal_run_refused(self) -> None:
        """A COMPLETED run cannot be joined."""
        db = make_landscape_db()
        # Seed a COMPLETED run via raw insert (bypassing begin_run's status constraint).
        with db.write_connection() as conn:
            conn.execute(
                insert(runs_table).values(
                    run_id=RUN_ID,
                    started_at=NOW,
                    config_hash=_SENTINEL_HASH,
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version=CANONICAL_VERSION,
                    status="completed",
                    completed_at=NOW,
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
            conn.execute(
                insert(run_coordination_table).values(
                    run_id=RUN_ID,
                    leader_worker_id=None,
                    leader_epoch=1,
                    leader_heartbeat_expires_at=None,
                    updated_at=NOW,
                )
            )

        fake_settings = make_worker_settings()
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL, pytest.raises(JoinRefusedError) as exc_info:
            orch = _orchestrator(db)
            orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        assert exc_info.value.run_id == RUN_ID
        assert "terminal" in str(exc_info.value).lower()

    def test_failed_run_refused_with_resume_hint(self) -> None:
        """A FAILED run tells the operator to use elspeth resume."""
        db = make_landscape_db()
        with db.write_connection() as conn:
            conn.execute(
                insert(runs_table).values(
                    run_id=RUN_ID,
                    started_at=NOW,
                    config_hash=_SENTINEL_HASH,
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version=CANONICAL_VERSION,
                    status="failed",
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
            conn.execute(
                insert(run_coordination_table).values(
                    run_id=RUN_ID,
                    leader_worker_id=None,
                    leader_epoch=1,
                    leader_heartbeat_expires_at=None,
                    updated_at=NOW,
                )
            )

        fake_settings = make_worker_settings()
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL, pytest.raises(JoinRefusedError) as exc_info:
            orch = _orchestrator(db)
            orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        # Should mention resume (not terminal)
        assert "resume" in str(exc_info.value).lower()

    def test_config_hash_mismatch_refused(self) -> None:
        """A joiner with a different settings hash is refused."""
        db = make_landscape_db()
        _begin_run_with_leader(db, config_hash=fake_sha256("stored-hash-abc"))

        fake_settings = make_worker_settings()
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value="different-hash-xyz"),
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            orch = _orchestrator(db)
            orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        err = exc_info.value
        assert err.run_id == RUN_ID
        assert "does not match" in str(err)

        # Zero mutation: no follower row was inserted
        workers = _worker_rows(db)
        assert all(w["role"] == "leader" for w in workers)

    def test_expired_seat_refused_with_resume_hint(self) -> None:
        """No live leader — expired seat — tells operator to use resume."""
        db = make_landscape_db()
        _begin_run_with_leader(db)
        expire_leader_seat(db, RUN_ID)  # the seat lapsed in the database clock's past

        fake_settings = make_worker_settings()
        with (
            _PATCH_RESOLVE,
            _PATCH_HASH_SENTINEL,
            pytest.raises(JoinRefusedError) as exc_info,
        ):
            orch = _orchestrator(db)
            orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        err = exc_info.value
        assert err.run_id == RUN_ID
        assert "no live leader" in str(err).lower()
        assert "resume" in str(err).lower()

        # Zero mutation: no follower row
        workers = _worker_rows(db)
        assert all(w["role"] == "leader" for w in workers)

    def test_vacant_seat_refused(self) -> None:
        """A RUNNING run with a vacant seat (NULL leader_worker_id) is refused."""
        db = make_landscape_db()
        with db.write_connection() as conn:
            conn.execute(
                insert(runs_table).values(
                    run_id=RUN_ID,
                    started_at=NOW,
                    config_hash=_SENTINEL_HASH,
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version=CANONICAL_VERSION,
                    status="running",
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
            # Vacant seat: leader_worker_id=NULL
            conn.execute(
                insert(run_coordination_table).values(
                    run_id=RUN_ID,
                    leader_worker_id=None,
                    leader_epoch=1,
                    leader_heartbeat_expires_at=None,
                    updated_at=NOW,
                )
            )

        fake_settings = make_worker_settings()
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL, pytest.raises(JoinRefusedError) as exc_info:
            orch = _orchestrator(db)
            orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        assert "no live leader" in str(exc_info.value).lower()

    def test_preflight_db_file_permission_failure(self, tmp_path: Path) -> None:
        """Filesystem preflight: JoinRefusedError names the unwritable path."""
        db_file = tmp_path / "audit.db"
        db = LandscapeDB.from_url(f"sqlite:///{db_file}")

        # Patch os.access to simulate the DB file being unwritable.
        original_access = os.access

        def fake_access(path: object, mode: int) -> bool:
            if mode == os.W_OK and str(path) == str(db_file.resolve()):
                return False
            return original_access(path, mode)  # type: ignore[arg-type]

        fake_settings = make_worker_settings()
        with patch("elspeth.engine.orchestrator.join_admission.os.access", side_effect=fake_access):
            orch = _orchestrator(db)
            with pytest.raises(JoinRefusedError) as exc_info:
                orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        err = exc_info.value
        assert err.run_id == RUN_ID
        # The error message must name the problematic path (operator-actionable).
        assert str(db_file.resolve()) in str(err)

    def test_preflight_wal_sidecar_permission_failure(self, tmp_path: Path) -> None:
        """Filesystem preflight: unwritable -wal sidecar is caught and named."""
        db_file = tmp_path / "audit.db"
        wal_file = tmp_path / "audit.db-wal"
        db = LandscapeDB.from_url(f"sqlite:///{db_file}")

        # Create the -wal sidecar so the preflight checks it.
        wal_file.touch()

        original_access = os.access

        def fake_access(path: object, mode: int) -> bool:
            if mode == os.W_OK and str(path) == str(wal_file.resolve()):
                return False
            return original_access(path, mode)  # type: ignore[arg-type]

        fake_settings = make_worker_settings()
        with patch("elspeth.engine.orchestrator.join_admission.os.access", side_effect=fake_access):
            orch = _orchestrator(db)
            with pytest.raises(JoinRefusedError) as exc_info:
                orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        err = exc_info.value
        assert err.run_id == RUN_ID
        assert str(wal_file.resolve()) in str(err)


# ---------------------------------------------------------------------------
# Atomicity: one BEGIN IMMEDIATE — no ghost rows on refusal
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_registered_graph_baseline")
class TestJoinAdmissionAtomicity:
    """Admission is atomic: a refused join leaves ZERO mutation in the DB."""

    def test_no_follower_row_on_config_hash_mismatch(self) -> None:
        """Config-hash refusal: the DB has only the leader row, no ghost follower."""
        db = make_landscape_db()
        _begin_run_with_leader(db, config_hash=fake_sha256("canonical-hash"))

        events_before = _coord_events(db)

        fake_settings = make_worker_settings()
        with (
            patch("elspeth.engine.orchestrator.join_admission.resolve_config", return_value={}),
            patch("elspeth.engine.orchestrator.join_admission.stable_hash", return_value="wrong-hash"),
            pytest.raises(JoinRefusedError),
        ):
            orch = _orchestrator(db)
            orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        # run_workers: still only the leader row
        workers = _worker_rows(db)
        assert len(workers) == 1
        assert workers[0]["role"] == "leader"

        # coordination_events: no new rows (the transaction rolled back)
        assert _coord_events(db) == events_before

    def test_no_follower_row_on_expired_seat_refusal(self) -> None:
        """Dead-seat refusal: zero mutation — no ghost follower, no new event."""
        db = make_landscape_db()
        _begin_run_with_leader(db)
        expire_leader_seat(db, RUN_ID)

        events_before = _coord_events(db)

        fake_settings = make_worker_settings()
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL, pytest.raises(JoinRefusedError):
            orch = _orchestrator(db)
            orch.join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)

        workers = _worker_rows(db)
        assert len(workers) == 1
        assert workers[0]["role"] == "leader"
        assert _coord_events(db) == events_before


@pytest.mark.usefixtures("_registered_graph_baseline")
class TestSeatLivenessBoundary:
    """ADR-047: admission decides ``leader_heartbeat_expires_at >= database_now`` on the Landscape clock.

    The comparison moved from ``> now`` (process clock) to ``>= database_now``,
    which changes admission AT exact equality. Both sides of the boundary are
    pinned here: a seat whose deadline EQUALS database time is still live and
    admits the follower; one second past it is refused.
    """

    def test_seat_deadline_equal_to_database_time_admits_and_one_second_past_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db = make_landscape_db()
        _begin_run_with_leader(db)
        fake_settings = make_worker_settings()

        with db.write_connection() as conn:
            database_now = read_landscape_decision_time(conn)
            conn.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == RUN_ID)
                .values(leader_heartbeat_expires_at=database_now)
            )
        # Hold the exact DB-derived decision instant for this boundary proof;
        # real-clock PostgreSQL tests separately cover expiry during admission.
        monkeypatch.setattr(coordination_module, "read_landscape_decision_time", lambda _conn: database_now)
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL:
            worker_id = _orchestrator(db).join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS).worker_id
        assert worker_id.startswith(f"worker:{RUN_ID}:")
        assert [w["status"] for w in _worker_rows(db) if w["worker_id"] == worker_id] == ["active"]

        # Strictly-past arm: the seat lapsed one database second ago.
        with db.write_connection() as conn:
            conn.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == RUN_ID)
                .values(leader_heartbeat_expires_at=database_now - timedelta(seconds=1))
            )
        before_refusal = capture_state_engine_image(db, run_id=RUN_ID)
        with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL, pytest.raises(JoinRefusedError) as exc_info:
            _orchestrator(db).join_run(run_id=RUN_ID, settings=fake_settings, **_JOIN_INPUTS)
        assert "no live leader" in str(exc_info.value).lower()
        assert len([w for w in _worker_rows(db) if w["role"] == "follower"]) == 1, "the refused join registered no second follower"
        assert capture_state_engine_image(db, run_id=RUN_ID) == before_refusal


@pytest.mark.usefixtures("_registered_graph_baseline")
class TestJoinWaitsForAHeldLock:
    @pytest.mark.parametrize("interrupted", [False, True])
    def test_a_join_waits_as_long_as_the_lock_is_held_and_ctrl_c_ends_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
    ) -> None:
        # In place of the shipped 80 s and 30 s, so that a hold of two seconds outlasts both.
        monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 0.3)
        monkeypatch.setattr(join_admission, "RunPayloadPolicy", lambda: RunPayloadPolicy(operation_seconds=0.3))
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
            _begin_run_with_leader(db)
            holder = sqlite3.connect(tmp_path / "landscape.db", isolation_level=None, check_same_thread=False)
            holder.execute("BEGIN IMMEDIATE")
            timer = threading.Timer(2.0, _thread.interrupt_main if interrupted else lambda: holder.execute("COMMIT"))

            @event.listens_for(db.engine, "begin", insert=True)
            def shorten(conn: Connection) -> None:
                conn.exec_driver_sql("PRAGMA busy_timeout=100")

            timer.start()
            try:
                with _PATCH_RESOLVE, _PATCH_HASH_SENTINEL, pytest.raises(KeyboardInterrupt) if interrupted else nullcontext():
                    _orchestrator(db).join_run(run_id=RUN_ID, settings=make_worker_settings(), **_JOIN_INPUTS)
            finally:
                timer.join()
                holder.close()
            assert len([row for row in _worker_rows(db) if row["role"] == "follower"]) == (0 if interrupted else 1)
