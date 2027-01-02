# tests/integration/engine/test_two_process_scheduler_contention.py
"""Slice-1 two-process scheduler contention test (option-c design §H, slice 1).

Two real OS processes hammer ``claim_ready`` / ``recover_expired_leases``
against ONE file-backed WAL SQLite audit DB through the real
``TokenSchedulerRepository`` (write-intent ``BEGIN IMMEDIATE`` path), while a
third process runs dashboard-style reads over a ``read_only=True`` handle —
the design's contention scenario: "two-process claim hammer + dashboard-style
concurrent reads ⇒ heartbeat latency stays inside the liveness window; max
write-lock hold time measured against ``busy_timeout``"
(docs/architecture/design-notes/option-c-multi-worker-coordination-design-2026-06-11.md §H).

This is the correctness gate for slice 1 itself: under the old DEFERRED begin,
thousands of contended SELECT-then-UPDATE claim transactions across two
processes would produce non-retryable ``SQLITE_BUSY_SNAPSHOT``
("database is locked") aborts that ``busy_timeout`` cannot retry; assertion A1
(zero recorded errors) is the regression gate.  The printed
``SLICE1-CONTENTION`` line is the measured baseline that ADR-030's
barrier-size ceiling guidance (design risk 2) and the slice-4 rerun
(design risk 5) are compared against.

Children are launched by script path (no pickling, no pytest sys.path
dependency) with ``PYTHONPATH=<worktree>/src``; the worker module is imported
here only for its artifact-schema constants.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, insert, select

import elspeth
from elspeth.contracts import NodeType
from elspeth.contracts.coordination import DEFAULT_RUN_HEARTBEAT_SECONDS
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import _SQLITE_PRAGMA_INVARIANTS_FILE, LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    nodes_table,
    rows_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import leader_coordination_token, make_factory, recorded_read_ordinal
from tests.integration.engine import _scheduler_contention_worker as worker

WORKER_PATH = Path(worker.__file__).resolve()

RUN_ID = "run-slice1-contention"
WORK_ITEMS = 64

# --- Thresholds, derived from the audit DB's probe-enforced PRAGMA contract
# and the design's §A.3 liveness-window form, NOT hardcoded guesses. ----------
#
# busy_timeout: the probe-enforced PRAGMA invariant (database.py
# _SQLITE_PRAGMA_INVARIANTS_FILE) — every cross-process waiter polls for up to
# this long before BEGIN IMMEDIATE raises a retryable OperationalError.
BUSY_TIMEOUT_MS = int(dict(_SQLITE_PRAGMA_INVARIANTS_FILE)["busy_timeout"])  # 5000
# §A.3 heartbeat cadence — imported from the module constant added in slice 4.
RUN_HEARTBEAT_MS = int(DEFAULT_RUN_HEARTBEAT_SECONDS * 1000)  # 15_000
# One beat "allotment": a beat issued at any point must land within its
# interval plus the worst busy-timeout poll.
BEAT_ALLOTMENT_MS = RUN_HEARTBEAT_MS + BUSY_TIMEOUT_MS  # 20_000
# §A.3 window sizing rule: window >= 4 x (beat interval + busy_timeout) —
# four consecutive beat attempts must ALL fail before a worker is evicted.
LIVENESS_WINDOW_MS = 4 * BEAT_ALLOTMENT_MS  # 80_000

# A3: no single write-lock hold may consume more than half of any waiter's
# busy budget.  Expected actual is <5 ms, so this carries ~500x margin.
MAX_HOLD_MS = BUSY_TIMEOUT_MS / 2  # 2_500
# A4: typical-case hold ceiling; thousands of samples make p95 robust to
# isolated CI stalls.
P95_HOLD_MS = 100.0
# A5: a beat asks for the lock once and gives up after busy_timeout, so it
# returns within half of one beat allotment, answered or not.
MAX_BEAT_RT_MS = BEAT_ALLOTMENT_MS / 2  # 10_000
# A6: what keeps a worker alive. The window is sized so that this many beats
# in a row must fail before a worker is evicted. A refusal takes one
# busy_timeout, so only the 30 s soak is long enough to reach this many.
BEATS_TO_EVICTION = LIVENESS_WINDOW_MS // BEAT_ALLOTMENT_MS  # 4
# A7: hottest-verb latency stays interactive under contention. The longest
# single write is printed and has no limit: SQLite hands the lock to waiters
# in no order, so under writers that never pause it only grows with the length
# of the run. begin_write asks again for up to the liveness window and then
# raises, which A1 reports.
P99_WRITE_RT_MS = 1_000.0
# A8: dashboard reads stay live while two writers hammer (F10 scenario).
MAX_READ_MS = float(BUSY_TIMEOUT_MS)  # 5_000
P95_READ_MS = 500.0
# A9: progress floors (~100x under expected throughput) proving both hammers
# genuinely ran concurrently and both verbs did real cross-owner work.
MIN_CLAIMS_PER_HAMMER = 10
MIN_SWEEPS_PER_HAMMER = 1
MIN_RECOVERED_PER_HAMMER = 1
MIN_READ_BATCHES = 20
# A12: instrumentation self-check — the IMMEDIATE listener must be observable.
MIN_STAMPED_FRACTION = 0.99

READY_DEADLINE_SECONDS = 30.0
JOIN_TIMEOUT_SECONDS = 60.0


# ---------------------------------------------------------------------------
# Seeding (local copies of the canonical unit-fixture shapes from
# tests/unit/engine/test_lease_recovery_sweep.py — deliberately NOT
# imported from a unit-test module).
# ---------------------------------------------------------------------------


def _seed_database(db_path: Path, *, now: datetime) -> None:
    db = LandscapeDB(f"sqlite:///{db_path}")
    try:
        engine = db.engine
        factory = make_factory(db)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=RUN_ID)
        leader = leader_coordination_token(factory, RUN_ID)
        with engine.begin() as conn:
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
        payload = TokenSchedulerRepository.serialize_row_payload(
            PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
        )
        repo = TokenSchedulerRepository(engine)
        for ingest_sequence in range(WORK_ITEMS):
            row_id = f"row-{ingest_sequence}"
            token_id = f"token-{ingest_sequence}"
            with engine.begin() as conn:
                conn.execute(
                    insert(rows_table).values(
                        row_id=row_id,
                        run_id=RUN_ID,
                        source_node_id="source-a",
                        row_index=ingest_sequence,
                        source_row_index=ingest_sequence,
                        ingest_sequence=ingest_sequence,
                        source_read_ordinal=recorded_read_ordinal(),
                        source_data_hash=fake_sha256(f"hash-{row_id}"),
                        created_at=now,
                    )
                )
                conn.execute(
                    insert(tokens_table).values(
                        token_id=token_id,
                        row_id=row_id,
                        run_id=RUN_ID,
                        created_at=now,
                    )
                )
            repo.enqueue_ready(
                member_token=leader.membership,
                token_id=token_id,
                row_id=row_id,
                node_id="normalize",
                step_index=1,
                ingest_sequence=ingest_sequence,
                row_payload_json=payload,
            )
    finally:
        # Parent must hold NO connection while the hammers run.
        db.close()


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _spawn_children(
    tmp_path: Path,
    db_url: str,
    *,
    duration_seconds: float,
    hammer_owners: tuple[str, ...],
    held_back_owner: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run N hammers + 1 reader concurrently; return (hammer_artifacts, reader_artifact).

    ``held_back_owner`` names one hammer whose go-signal is withheld until the
    others' measurement window has elapsed — the deterministic image of a
    lock-starved peer whose first claim lands after its rival's last sweep.
    """
    src_dir = Path(elspeth.__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_dir) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    go_file = tmp_path / "go"
    held_back_go_file = tmp_path / "go-held-back"
    specs: list[tuple[str, str]] = [(worker.ROLE_HAMMER, owner) for owner in hammer_owners]
    specs.append((worker.ROLE_READER, "dashboard-reader"))
    assert held_back_owner is None or held_back_owner in hammer_owners

    procs: list[subprocess.Popen[bytes]] = []
    ready_files: list[Path] = []
    metric_files: list[Path] = []
    log_files: list[Path] = []
    try:
        for role, owner in specs:
            ready = tmp_path / f"ready-{owner}"
            metrics = tmp_path / f"metrics-{owner}.json"
            log = tmp_path / f"log-{owner}.txt"
            ready_files.append(ready)
            metric_files.append(metrics)
            log_files.append(log)
            own_go_file = held_back_go_file if owner == held_back_owner else go_file
            with open(log, "wb") as log_handle:
                procs.append(
                    subprocess.Popen(
                        [
                            sys.executable,
                            str(WORKER_PATH),
                            "--db-url",
                            db_url,
                            "--role",
                            role,
                            "--owner",
                            owner,
                            "--run-id",
                            RUN_ID,
                            "--ready-file",
                            str(ready),
                            "--go-file",
                            str(own_go_file),
                            "--duration-seconds",
                            str(duration_seconds),
                            "--metrics-out",
                            str(metrics),
                            "--min-recovered",
                            str(MIN_RECOVERED_PER_HAMMER),
                            "--min-claims",
                            str(MIN_CLAIMS_PER_HAMMER),
                            "--expire-claims",
                            *[
                                argument
                                for peer in hammer_owners
                                if peer != owner
                                for argument in ("--peer-recovered-file", str(tmp_path / f"ready-{peer}.recovered"))
                            ],
                        ],
                        env=env,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                    )
                )

        # Start barrier: all children up and connected before anyone runs.
        deadline = time.monotonic() + READY_DEADLINE_SECONDS
        while not all(ready.exists() for ready in ready_files):
            for proc, log in zip(procs, log_files, strict=True):
                if proc.poll() is not None:
                    raise AssertionError(f"child exited rc={proc.returncode} before the start barrier:\n{log.read_text()}")
            if time.monotonic() > deadline:
                raise AssertionError(f"children not ready within {READY_DEADLINE_SECONDS}s")
            time.sleep(0.01)
        go_file.touch()
        if held_back_owner is not None:
            released_at = time.monotonic()
            while time.monotonic() - released_at < duration_seconds:
                time.sleep(0.01)
            held_back_go_file.touch()

        for (role, owner), proc, log in zip(specs, procs, log_files, strict=True):
            try:
                rc = proc.wait(timeout=JOIN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                raise AssertionError(
                    f"{role} {owner} did not finish within {JOIN_TIMEOUT_SECONDS}s: "
                    f"a hammer stops only once it has reaped {MIN_RECOVERED_PER_HAMMER} peer lease(s), "
                    f"and every peer has observed a committed recovery:\n{log.read_text()}"
                ) from None
            # A1 (exit codes): exit 1 is harness-internal failure, never a
            # recorded contention error — those land in the artifact.
            assert rc == 0, f"child exited rc={rc}:\n{log.read_text()}"
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=60)

    artifacts = [json.loads(path.read_text()) for path in metric_files]
    return artifacts[:-1], artifacts[-1]


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile (no interpolation; conservative for upper tails)."""
    assert values, "percentile of empty series"
    ordered = sorted(values)
    rank = math.ceil(fraction * len(ordered))
    return ordered[max(rank, 1) - 1]


def _longest_refused_streak(beats: list[dict[str, Any]]) -> int:
    """The most beats in a row that the database did not answer."""
    longest = streak = 0
    for beat in beats:
        streak = 0 if beat["answered"] else streak + 1
        longest = max(longest, streak)
    return longest


def _run_contention_scenario(
    tmp_path: Path,
    *,
    duration_seconds: float,
    hammer_owners: tuple[str, ...],
    held_back_owner: str | None = None,
) -> None:
    db_path = tmp_path / "audit.db"
    _seed_database(db_path, now=datetime.now(UTC))
    db_url = f"sqlite:///{db_path}"

    hammers, reader = _spawn_children(
        tmp_path,
        db_url,
        duration_seconds=duration_seconds,
        hammer_owners=hammer_owners,
        held_back_owner=held_back_owner,
    )

    # ---- Aggregate ----------------------------------------------------------
    write_txns = [rec for hammer in hammers for rec in hammer["write_txns"]]
    holds = [rec["hold_ms"] for rec in write_txns if "hold_ms" in rec]
    lock_waits = [rec["lock_wait_ms"] for rec in write_txns if "lock_wait_ms" in rec]
    verb_rts = [rec["round_trip_ms"] for rec in write_txns]
    beat_rts = [beat["round_trip_ms"] for hammer in hammers for beat in hammer["beats"]]
    refused_total = sum(not beat["answered"] for hammer in hammers for beat in hammer["beats"])
    refused_beats = {hammer["owner"]: _longest_refused_streak(hammer["beats"]) for hammer in hammers}
    read_rts = list(reader["reads"])

    assert holds and verb_rts and beat_rts and read_rts, (
        f"degenerate run: missing samples (holds={len(holds)} verbs={len(verb_rts)} beats={len(beat_rts)} reads={len(read_rts)})"
    )

    max_hold = max(holds)
    p95_hold = _percentile(holds, 0.95)
    max_lock_wait = max(lock_waits)
    max_beat_rt = max(beat_rts)
    max_write_rt = max(verb_rts)
    p99_write_rt = _percentile(verb_rts, 0.99)
    max_read = max(read_rts)
    p95_read = _percentile(read_rts, 0.95)

    # ---- The measurement line: printed BEFORE any assertion (this is the
    # deliverable that ADR-030 risk 2 and the slice-4 rerun depend on). -------
    claims_by_owner = " ".join(f"claims_{h['owner']}={h['claims']}" for h in hammers)
    recovered_by_owner = " ".join(f"recovered_{h['owner']}={h['recovered_total']}" for h in hammers)
    elapsed_by_owner = " ".join(f"elapsed_{h['owner']}={h['elapsed_seconds']:.2f}s" for h in hammers)
    print(
        f"SLICE1-CONTENTION hammers={len(hammers)} duration_s={duration_seconds} {elapsed_by_owner} "
        f"max_hold_ms={max_hold:.2f} p95_hold_ms={p95_hold:.2f} "
        f"max_lock_wait_ms={max_lock_wait:.2f} max_beat_rt_ms={max_beat_rt:.2f} "
        f"max_write_rt_ms={max_write_rt:.2f} p99_write_rt_ms={p99_write_rt:.2f} "
        f"beats={len(beat_rts)} refused_beats={refused_total} refused_beats_in_a_row={max(refused_beats.values())} max_read_ms={max_read:.2f} p95_read_ms={p95_read:.2f} "
        f"{claims_by_owner} {recovered_by_owner} read_batches={reader['read_batches']}"
    )

    # ---- A1: zero contention errors (SQLITE_BUSY_SNAPSHOT closure gate) -----
    for artifact in [*hammers, reader]:
        assert artifact["errors"] == [], f"{artifact['owner']} recorded errors: {artifact['errors']}"

    # ---- A2: cross-process PRAGMA inheritance (G28) --------------------------
    for artifact in [*hammers, reader]:
        assert artifact["pragmas"]["busy_timeout"] == str(BUSY_TIMEOUT_MS), artifact["pragmas"]
        assert artifact["pragmas"]["journal_mode"] == "wal", artifact["pragmas"]

    # ---- A3/A4: max write-lock hold time vs busy_timeout (risk 2) -----------
    assert max_hold <= MAX_HOLD_MS, f"max hold {max_hold:.1f}ms > {MAX_HOLD_MS}ms (busy_timeout/2)"
    assert p95_hold <= P95_HOLD_MS, f"p95 hold {p95_hold:.1f}ms > {P95_HOLD_MS}ms"

    # ---- A5/A6: the real heartbeat keeps every worker alive (§A.3 window) ----
    assert max_beat_rt <= MAX_BEAT_RT_MS, f"max beat {max_beat_rt:.1f}ms > {MAX_BEAT_RT_MS}ms (allotment/2)"
    for hammer in hammers:
        assert any(beat["answered"] for beat in hammer["beats"]), f"{hammer['owner']}: no beat was answered"
    assert max(refused_beats.values()) < BEATS_TO_EVICTION, (
        f"beats refused in a row: {refused_beats}; {BEATS_TO_EVICTION} in a row use up the {LIVENESS_WINDOW_MS}ms window"
    )

    # ---- A7: claim/recover stay interactive under contention ----------------
    assert p99_write_rt <= P99_WRITE_RT_MS, f"p99 verb round-trip {p99_write_rt:.1f}ms > {P99_WRITE_RT_MS}ms"

    # ---- A8: dashboard reads stay live (F10) ---------------------------------
    assert max_read <= MAX_READ_MS, f"max read batch {max_read:.1f}ms > {MAX_READ_MS}ms"
    assert p95_read <= P95_READ_MS, f"p95 read batch {p95_read:.1f}ms > {P95_READ_MS}ms"

    # ---- A9: genuine concurrent progress on both verb paths -----------------
    for hammer in hammers:
        owner = hammer["owner"]
        assert hammer["claims"] >= MIN_CLAIMS_PER_HAMMER, f"{owner}: claims={hammer['claims']}"
        assert hammer["sweeps"] >= MIN_SWEEPS_PER_HAMMER, f"{owner}: sweeps={hammer['sweeps']}"
        assert hammer["recovered_total"] >= MIN_RECOVERED_PER_HAMMER, (
            f"{owner}: recovered_total={hammer['recovered_total']} — peer-lease reaping never happened"
        )
    assert reader["read_batches"] >= MIN_READ_BATCHES, f"read_batches={reader['read_batches']}"

    # ---- A12: instrumentation self-check (must precede trusting A3/A4) ------
    stamped = [rec for rec in write_txns if "hold_ms" in rec]
    fraction = len(stamped) / len(write_txns)
    assert fraction >= MIN_STAMPED_FRACTION, (
        f"IMMEDIATE listener not observable — only {fraction:.1%} of write txns stamped; adapt instrumentation"
    )
    non_immediate = {rec["begin_stmt"] for rec in stamped if rec["begin_stmt"].upper() != "BEGIN IMMEDIATE"}
    assert not non_immediate, f"write verbs began without IMMEDIATE: {non_immediate}"

    # ---- A10: exactly-once claim under cross-process racing -----------------
    union: list[str] = [wid for hammer in hammers for wid in hammer["claimed_work_item_ids"]]
    assert len(union) == len(set(union)), "a work_item_id was claimed twice across processes"

    verify_db = LandscapeDB.from_url(db_url, read_only=True, create_tables=False)
    try:
        with verify_db.read_only_connection() as conn:
            duplicate_claims = conn.exec_driver_sql(
                "SELECT work_item_id, COUNT(*) AS n FROM scheduler_events "
                "WHERE run_id = ? AND event_type = 'claim_ready' "
                "GROUP BY work_item_id HAVING COUNT(*) > 1",
                (RUN_ID,),
            ).all()
            assert duplicate_claims == [], f"duplicate claim_ready events: {duplicate_claims}"

            # ---- A11: final-state consistency (no wedged/corrupt rows) ------
            rows = conn.execute(
                select(
                    token_work_items_table.c.status,
                    token_work_items_table.c.lease_owner,
                    token_work_items_table.c.attempt,
                ).where(token_work_items_table.c.run_id == RUN_ID)
            ).all()
            assert len(rows) == WORK_ITEMS
            for status, lease_owner, attempt in rows:
                assert status in (TokenWorkStatus.READY.value, TokenWorkStatus.LEASED.value), f"wedged status {status!r}"
                if status == TokenWorkStatus.LEASED.value:
                    assert lease_owner in hammer_owners, f"foreign lease_owner {lease_owner!r}"
                assert attempt >= 1

            # Event-ledger sanity: every claim in the artifacts is in the ledger.
            (claim_events,) = conn.exec_driver_sql(
                "SELECT COUNT(*) FROM scheduler_events WHERE run_id = ? AND event_type = 'claim_ready'",
                (RUN_ID,),
            ).one()
            assert claim_events == len(union), f"ledger has {claim_events} claim events, artifacts {len(union)}"
    finally:
        verify_db.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.timeout(120)
def test_two_process_claim_hammer_with_dashboard_reads(tmp_path: Path) -> None:
    """Default-suite gate: 2 hammers + 1 dashboard reader, 3 s, ~10-15 s wall."""
    _run_contention_scenario(
        tmp_path,
        duration_seconds=3.0,
        hammer_owners=("contender-a", "contender-b"),
    )


@pytest.mark.timeout(120)
def test_short_window_hammer_completes_claim_progress_floor_before_exit(tmp_path: Path) -> None:
    """A short measurement window cannot bypass the worker's A9 claim floor."""
    db_path = tmp_path / "audit.db"
    _seed_database(db_path, now=datetime.now(UTC))
    go_file = tmp_path / "go"
    go_file.touch()
    metrics = tmp_path / "metrics.json"
    result = subprocess.run(
        [
            sys.executable,
            str(WORKER_PATH),
            "--db-url",
            f"sqlite:///{db_path}",
            "--role",
            worker.ROLE_HAMMER,
            "--owner",
            "late-contender",
            "--run-id",
            RUN_ID,
            "--ready-file",
            str(tmp_path / "ready"),
            "--go-file",
            str(go_file),
            "--duration-seconds",
            "0.001",
            "--metrics-out",
            str(metrics),
            "--min-recovered",
            "0",
            "--min-claims",
            str(MIN_CLAIMS_PER_HAMMER),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(metrics.read_text())["claims"] >= MIN_CLAIMS_PER_HAMMER


@pytest.mark.timeout(120)
@pytest.mark.parametrize("fail_first_claim", [False, True])
@pytest.mark.parametrize("fail_first_expiry", [False, True])
def test_post_window_progress_wait_allows_an_independent_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_first_claim: bool, fail_first_expiry: bool
) -> None:
    """A finished hammer must yield outside its transaction while meeting its claim floor."""
    db_path = tmp_path / "audit.db"
    _seed_database(db_path, now=datetime.now(UTC))
    go_file = tmp_path / "go"
    go_file.touch()
    args = worker._parse_args(
        [
            "--db-url",
            f"sqlite:///{db_path}",
            "--role",
            worker.ROLE_HAMMER,
            "--owner",
            "deadline-contender",
            "--run-id",
            RUN_ID,
            "--ready-file",
            str(tmp_path / "ready"),
            "--go-file",
            str(go_file),
            "--duration-seconds",
            "1",
            "--metrics-out",
            str(tmp_path / "metrics.json"),
            "--min-recovered",
            "0",
            "--min-claims",
            str(MIN_CLAIMS_PER_HAMMER),
            "--expire-claims",
            # Only the final beat: a beat beside the loop could hold the lock
            # that the independent writer below takes without waiting.
            "--beat-interval-ms",
            "3600000",
        ]
    )
    clock = 0.0
    attempts = 0
    independent_writes = 0
    expirations = 0
    original_claim = TokenSchedulerRepository.claim_ready
    original_expiry_time = worker.read_landscape_transaction_time

    def claim(repo: TokenSchedulerRepository, **kwargs: Any) -> TokenWorkItem | None:
        nonlocal clock, attempts
        if attempts == 0:
            assert independent_writes == 0, "the active measurement window must still hammer without pacing"
        attempts += 1
        clock = 2.0  # The first claim exhausts the measurement window deterministically.
        if fail_first_claim and attempts == 1:
            raise sqlite3.OperationalError("injected acquisition failure")
        return original_claim(repo, **kwargs)

    def expiry_time(conn: Connection) -> datetime:
        nonlocal expirations
        expirations += 1
        if fail_first_expiry and expirations == 1:
            raise sqlite3.OperationalError("injected fixture expiry failure")
        return original_expiry_time(conn)

    def let_peer_write(seconds: float) -> None:
        nonlocal independent_writes
        assert clock >= 1.0 and seconds > 0
        # A real second connection must acquire the writer lock at each yield;
        # sleeping inside a transaction would fail immediately with timeout=0.
        with sqlite3.connect(db_path, timeout=0) as peer:
            peer.execute("BEGIN IMMEDIATE")
            peer.execute("UPDATE runs SET status = status WHERE run_id = ?", (RUN_ID,))
        independent_writes += 1

    monkeypatch.setattr(worker.time, "monotonic", lambda: clock)
    monkeypatch.setattr(worker.time, "sleep", let_peer_write)
    monkeypatch.setattr(TokenSchedulerRepository, "claim_ready", claim)
    monkeypatch.setattr(worker, "read_landscape_transaction_time", expiry_time)
    artifact = worker._run_hammer(args)

    assert artifact["claims"] == MIN_CLAIMS_PER_HAMMER
    assert independent_writes > 0, "post-window progress polling monopolized the writer without yielding"
    expected_error_verbs = ([worker.VERB_CLAIM] if fail_first_claim else []) + ([worker.VERB_EXPIRE] if fail_first_expiry else [])
    assert [error["where"] for error in artifact["errors"]] == expected_error_verbs
    recorded_claims = [record for record in artifact["write_txns"] if record["verb"] == worker.VERB_CLAIM]
    assert len(recorded_claims) == attempts, "failed acquisitions must remain in latency evidence"
    recorded_expirations = [record for record in artifact["write_txns"] if record["verb"] == worker.VERB_EXPIRE]
    assert len(recorded_expirations) == artifact["claims"], "fixture writes must remain in latency evidence"
    assert all("hold_ms" in record and record["begin_stmt"] == "BEGIN IMMEDIATE" for record in recorded_expirations)


@pytest.mark.timeout(120)
def test_a_lock_held_past_busy_timeout_shows_in_the_wait_and_in_the_beats(tmp_path: Path) -> None:
    """The write that waited keeps its whole wait; a beat is refused at least once and answered in the end."""
    db_path = tmp_path / "audit.db"
    _seed_database(db_path, now=datetime.now(UTC))
    ready_file, go_file, metrics = tmp_path / "ready", tmp_path / "go", tmp_path / "metrics.json"
    blocker = sqlite3.connect(db_path, timeout=0, isolation_level=None)
    args = ["--db-url", f"sqlite:///{db_path}", "--role", worker.ROLE_HAMMER, "--owner", "waiting-contender", "--run-id", RUN_ID]
    args += ["--ready-file", str(ready_file), "--go-file", str(go_file), "--metrics-out", str(metrics)]
    args += ["--duration-seconds", "0.001", "--min-recovered", "0", "--min-claims", str(MIN_CLAIMS_PER_HAMMER)]
    proc = subprocess.Popen([sys.executable, str(WORKER_PATH), *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + READY_DEADLINE_SECONDS
        while not ready_file.exists():
            assert proc.poll() is None and time.monotonic() < deadline, "the hammer never reached the start barrier"
            time.sleep(0.01)
        blocker.execute("BEGIN IMMEDIATE")
        go_file.touch()
        # Refusals need a first request early in this hold: 4 s allow a child
        # that starts slowly. A late wake-up here may add a second refusal.
        time.sleep(BUSY_TIMEOUT_MS / 1000 + 4)
        blocker.execute("ROLLBACK")
        output, _ = proc.communicate(timeout=JOIN_TIMEOUT_SECONDS)
    finally:
        blocker.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=60)
    assert proc.returncode == 0, output
    artifact = json.loads(metrics.read_text())
    assert artifact["errors"] == []
    waited = max(artifact["write_txns"], key=lambda record: record["round_trip_ms"])
    assert waited["lock_wait_ms"] > BUSY_TIMEOUT_MS, waited
    assert waited["lock_wait_ms"] + waited["hold_ms"] == pytest.approx(waited["round_trip_ms"], abs=100), waited
    assert 1 <= _longest_refused_streak(artifact["beats"]) < BEATS_TO_EVICTION, artifact["beats"]
    assert artifact["beats"][-1]["answered"]


@pytest.mark.timeout(120)
def test_two_process_claim_hammer_reaps_a_peer_whose_first_claim_lands_after_its_window(tmp_path: Path) -> None:
    """Control for the load-sensitive default gate: A9's cross-owner reap is an event, not a clock.

    contender-b's go-signal is withheld until contender-a's whole measurement
    window has elapsed — the deterministic image of a lock-starved peer whose
    first claim lands after its rival's last sweep. contender-a must still
    reap at least one of contender-b's lapsed leases before it stops.
    """
    _run_contention_scenario(
        tmp_path,
        duration_seconds=3.0,
        hammer_owners=("contender-a", "contender-b"),
        held_back_owner="contender-b",
    )


@pytest.mark.slow
@pytest.mark.timeout(300)
def test_three_process_claim_hammer_soak(tmp_path: Path) -> None:
    """Pre-release soak: 3 hammers + 1 dashboard reader, 30 s (deselected by default)."""
    _run_contention_scenario(
        tmp_path,
        duration_seconds=30.0,
        hammer_owners=("contender-a", "contender-b", "contender-c"),
    )
