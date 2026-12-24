# tests/integration/engine/_scheduler_contention_worker.py
"""Child-process entry point for the slice-1 two-process contention test.

Option-c design (docs/architecture/design-notes/option-c-multi-worker-coordination-design-2026-06-11.md
§H "Contention (slice 1)", landing plan slice 1): two real OS processes hammer
``claim_ready`` / ``recover_expired_leases`` against one WAL SQLite file via
the real ``TokenSchedulerRepository`` write-intent path, while a third process
runs dashboard-style reads over a ``read_only=True`` handle.  Each child
serializes a metrics artifact to ``--metrics-out``; the parent test
(``test_two_process_scheduler_contention.py``) owns all assertions.

Underscore-prefixed so pytest never collects it.  Imports ONLY ``elspeth.*``,
sqlalchemy, and stdlib — it is launched by absolute path with
``PYTHONPATH=<worktree>/src`` and must not depend on the ``tests`` package.

Roles
-----
hammer
    Single-threaded loop: ``claim_ready`` every iteration with
    ``--lease-seconds`` (default 30). With ``--expire-claims``, each committed
    lease is aged into the database clock's past, so the PEER's sweep
    genuinely reaps it and the hammer is self-feeding;
    ``recover_expired_leases`` every ``--sweep-every`` iterations (the
    self-steal guard means only the peer's leases are reaped — the exact
    multi-worker interleaving slice 1 must survive). The product's
    ``RunHeartbeatThread`` beats beside it every ``--beat-interval-ms``: it
    asks for the lock once per beat and tries again at the next one. Every
    beat is noted with its duration and whether the database answered. The
    configured claim and peer-recovery floors must also complete before the
    worker exits.

reader
    Dashboard-style read batches on a ``from_url(read_only=True)`` handle
    (the live-dashboard shape: ``mode=ro&uri=true``, non-immutable, WAL
    sidecar visible): work-item status counts, recent scheduler events,
    the run row.

Write-lock instrumentation
--------------------------
The slice-1 write-intent listener emits ``BEGIN IMMEDIATE`` via
``exec_driver_sql`` inside the engine-level ``begin`` event, and that
statement DOES fire ``before_cursor_execute`` / ``after_cursor_execute``
(verified empirically against this worktree's listener).  So:

- ``before_cursor_execute`` on a ``BEGIN*`` statement opens a transaction
  record stamped ``txn_started`` (lock acquisition starts here — for
  IMMEDIATE this is where the busy-timeout poll begins);
- ``after_cursor_execute`` on the same statement stamps ``lock_acquired``
  (BEGIN IMMEDIATE returns ⇒ the WAL write lock is held);
- the verb wrapper stamps verb-return time, so
  ``hold_ms   = t_verb_end - lock_acquired`` (includes COMMIT completion;
  conservative by microseconds of Python) and
  ``lock_wait_ms = lock_acquired - txn_started``. ``busy_timeout`` bounds one
  request for the lock. ``begin_write`` asks again after a refused request, so
  the wait of a call runs from its first request.

One verb call == one transaction that gets the lock (claim_ready /
recover_expired_leases each run a single ``begin_write`` block), so
finalization windows are unambiguous.
The heartbeat thread writes on the same engine; its statements are not stamped.
The recorded ``begin_stmt`` lets the parent additionally assert the verbs
actually went through ``BEGIN IMMEDIATE`` cross-process (instrumentation
self-check A12).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import event, update
from sqlalchemy.engine import Connection
from sqlalchemy.sql.dml import Insert

from elspeth.contracts.coordination import CoordinationSnapshot, CoordinationToken, WorkerMembershipLost, WorkerMembershipToken
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine, begin_write
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import token_work_items_table
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread

ROLE_HAMMER = "hammer"
ROLE_READER = "reader"

# Verb names used in the artifact's write_txns records (parent imports these).
VERB_CLAIM = "claim_ready"
VERB_RECOVER = "recover_expired_leases"
VERB_EXPIRE = "expire_claim"
# Where the artifact reports a failure of the heartbeat thread.
HEARTBEAT = "heartbeat"

# Poll interval while waiting for the parent's go-file (start barrier).
_GO_POLL_SECONDS = 0.005
# Reader pacing: dashboard-style polling, not a busy spin.
_READER_PAUSE_SECONDS = 0.010
# Once measurement finishes, waiting for peer progress must not remain a
# zero-pause writer loop: SQLite's busy timeout provides no FIFO admission.
_PROGRESS_PAUSE_SECONDS = 0.010


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-url", required=True)
    parser.add_argument("--role", required=True, choices=(ROLE_HAMMER, ROLE_READER))
    parser.add_argument("--owner", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--ready-file", required=True)
    parser.add_argument("--go-file", required=True)
    parser.add_argument("--duration-seconds", type=float, required=True)
    parser.add_argument("--metrics-out", required=True)
    parser.add_argument("--sweep-every", type=int, default=8)
    parser.add_argument("--lease-seconds", type=int, default=30)
    parser.add_argument("--expire-claims", action="store_true")
    parser.add_argument("--beat-interval-ms", type=int, default=250)
    # The cross-owner reap the parent asserts per hammer (A9). The measurement
    # window is a floor: a hammer keeps going past it until it has reaped this
    # many peer leases, because that needs the peer to have claimed before this
    # hammer's last sweep, and a lock-starved peer's first claim can land after
    # any fixed window. The parent's join timeout bounds the wait.
    parser.add_argument("--min-recovered", type=int, default=1)
    parser.add_argument("--min-claims", type=int, default=0)
    parser.add_argument("--peer-recovered-file", action="append", default=[])
    return parser.parse_args(argv)


def _read_pragmas(db: LandscapeDB) -> dict[str, str]:
    """Actual PRAGMA readback — proves cross-process PRAGMA inheritance (G28)."""
    with db.engine.connect() as conn:
        busy_timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        journal_mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar_one()
    return {"busy_timeout": str(busy_timeout), "journal_mode": str(journal_mode)}


def _await_start_barrier(ready_file: str, go_file: str) -> None:
    Path(ready_file).touch()
    go = Path(go_file)
    while not go.exists():
        time.sleep(_GO_POLL_SECONDS)


def _write_artifact(metrics_out: str, artifact: dict[str, Any]) -> None:
    tmp = f"{metrics_out}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(artifact, handle)
    os.replace(tmp, metrics_out)


class _ObservedBeats(RunCoordinationRepository):
    """The product's repository; notes how long each beat took and whether it was answered."""

    def __init__(self, engine: Tier1Engine) -> None:
        super().__init__(engine)
        self.beats: list[dict[str, Any]] = []

    def worker_heartbeat(
        self, *, member_token: WorkerMembershipToken, window_seconds: float
    ) -> CoordinationSnapshot | WorkerMembershipLost:
        started = time.perf_counter()
        answered = False
        try:
            outcome = super().worker_heartbeat(member_token=member_token, window_seconds=window_seconds)
            answered = True
            return outcome
        finally:
            self.beats.append({"round_trip_ms": (time.perf_counter() - started) * 1000.0, "answered": answered})


def _install_write_lock_instrumentation(engine: Any, txns: list[dict[str, Any]]) -> None:
    """Stamp txn_started / lock_acquired off the BEGIN statement's cursor events.

    Only the calling thread is stamped, so ``txns[-1]`` is always its
    in-flight transaction; the heartbeat thread shares the engine.
    """
    hammer_thread = threading.get_ident()

    @event.listens_for(engine, "before_cursor_execute")
    def _begin_started(conn, cursor, statement, parameters, context, executemany) -> None:
        stmt = statement.lstrip().upper()
        if stmt.startswith("BEGIN") and threading.get_ident() == hammer_thread:
            txns.append({"txn_started": time.perf_counter(), "begin_stmt": statement.strip()})

    @event.listens_for(engine, "after_cursor_execute")
    def _begin_returned(conn, cursor, statement, parameters, context, executemany) -> None:
        stmt = statement.lstrip().upper()
        if stmt.startswith("BEGIN") and threading.get_ident() == hammer_thread and txns and "lock_acquired" not in txns[-1]:
            txns[-1]["lock_acquired"] = time.perf_counter()


def _run_hammer(args: argparse.Namespace) -> dict[str, Any]:
    db = LandscapeDB.from_url(args.db_url, create_tables=False)
    try:
        pragmas = _read_pragmas(db)  # BEFORE instrumentation: keeps txn records verb-only
        engine = db.engine
        repo = TokenSchedulerRepository(engine)
        coordination = RunCoordinationRepository(engine)
        member = coordination.admit_follower(run_id=args.run_id, worker_id=args.owner, config_hash=stable_hash({}), window_seconds=80)
        seat = coordination.seat_holder(run_id=args.run_id)
        assert seat is not None
        # Both contention hammers hold the same real coordinator grant for
        # maintenance. Their item claims use distinct admitted memberships.
        leader = CoordinationToken(run_id=args.run_id, worker_id=seat.leader_worker_id, leader_epoch=seat.leader_epoch)
        peer_recoveries: list[str] = []

        def observe_recovery_events(_conn: Any, clause: Any, multiparams: Any, params: Any, _options: Any, _result: Any) -> None:
            if not isinstance(clause, Insert) or clause.table.name != "scheduler_events":
                return
            if not multiparams and not params:
                return
            for values in multiparams or (params,):
                if values["event_type"] == "recover_expired_lease" and values["from_lease_owner"] != args.owner:
                    peer_recoveries.append(values["event_id"])

        event.listen(engine, "after_execute", observe_recovery_events)

        txns: list[dict[str, Any]] = []
        _install_write_lock_instrumentation(engine, txns)

        write_txns: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        claims = 0
        claim_none = 0
        sweeps = 0
        recovered_total = 0
        claimed_work_item_ids: list[str] = []
        observed = _ObservedBeats(engine)
        heartbeat = RunHeartbeatThread(
            observed, member_token=member, answered_beats=AnsweredBeats(), heartbeat_seconds=args.beat_interval_ms / 1000.0
        )

        def timed(verb: str, fn: Callable[[], Any]) -> Any:
            """Run one repository verb; finalize its write-transaction record."""
            idx = len(txns)
            t_start = time.perf_counter()
            try:
                return fn()
            finally:
                # Failed BEGIN waits are latency evidence too; the outer loop
                # records the error and the parent still rejects every error.
                t_end = time.perf_counter()
                record: dict[str, Any] = {"verb": verb, "round_trip_ms": (t_end - t_start) * 1000.0}
                opened = txns[idx:]
                # Only the last request of a call may have got the lock; the
                # ones before it were refused and belong to the wait. A12
                # checks this shape.
                if opened and not any("lock_acquired" in refused for refused in opened[:-1]):
                    rec = opened[-1]
                    asked_first = opened[0]["txn_started"]
                    record["begin_stmt"] = rec["begin_stmt"]
                    if "lock_acquired" in rec:
                        record["lock_wait_ms"] = (rec["lock_acquired"] - asked_first) * 1000.0
                        record["hold_ms"] = (t_end - rec["lock_acquired"]) * 1000.0
                    else:
                        record["lock_wait_ms"] = (t_end - asked_first) * 1000.0
                write_txns.append(record)

        def expire_claim(work_item_id: str) -> None:
            with begin_write(engine) as conn:
                conn.execute(
                    update(token_work_items_table)
                    .where(token_work_items_table.c.work_item_id == work_item_id)
                    .where(token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
                    .values(lease_expires_at=read_landscape_transaction_time(conn) - timedelta(seconds=1))
                )

        _await_start_barrier(args.ready_file, args.go_file)

        heartbeat.start()
        start = time.monotonic()
        deadline = start + args.duration_seconds
        iteration = 0
        while (
            time.monotonic() < deadline
            or claims < args.min_claims
            or recovered_total < args.min_recovered
            or not all(Path(path).exists() for path in args.peer_recovered_file)
        ):
            if time.monotonic() >= deadline:
                # Preserve the hot measurement window, then cooperate while
                # proving the claim/recovery floors. Sleep outside all writes
                # so a late peer can acquire the lock and supply its leases.
                time.sleep(_PROGRESS_PAUSE_SECONDS)
            iteration += 1
            try:
                item = timed(
                    VERB_CLAIM,
                    lambda: repo.claim_ready(
                        member_token=member,
                        lease_owner=args.owner,
                        lease_seconds=args.lease_seconds,
                    ),
                )
            except Exception as exc:
                errors.append({"where": VERB_CLAIM, "type": type(exc).__name__, "msg": str(exc)})
            else:
                if item is None:
                    claim_none += 1
                else:
                    claims += 1
                    claimed_work_item_ids.append(item.work_item_id)
                    if args.expire_claims:
                        # First commit a valid issued lease through the deadline
                        # guard. Then model its expiry in a separate fixture
                        # transaction so a peer must perform real recovery.
                        try:
                            timed(VERB_EXPIRE, partial(expire_claim, item.work_item_id))
                        except Exception as exc:
                            errors.append({"where": VERB_EXPIRE, "type": type(exc).__name__, "msg": str(exc)})

            if iteration % args.sweep_every == 0:
                try:
                    peer_count_before = len(peer_recoveries)
                    timed(
                        VERB_RECOVER,
                        lambda: repo.recover_expired_leases(
                            coordination_token=leader,
                            stall_budget_seconds=0,
                        ),
                    )
                    sweeps += 1
                    recovered_total += len(peer_recoveries) - peer_count_before
                    if recovered_total >= args.min_recovered:
                        # Continue providing peer leases until every hammer has
                        # observed its own committed cross-owner recovery. A
                        # coordinator sweep may also reclaim this worker's last
                        # lease, so unilateral exit can strand its waiting peer.
                        Path(args.ready_file + ".recovered").touch()
                except Exception as exc:
                    errors.append({"where": VERB_RECOVER, "type": type(exc).__name__, "msg": str(exc)})

        elapsed = time.monotonic() - start
        try:
            # As at the end of a run: join with a final beat, then ask whether
            # this worker lost its membership or met a failure that ends a run.
            heartbeat.stop()
            heartbeat.check_and_raise()
        except Exception as exc:
            errors.append({"where": HEARTBEAT, "type": type(exc).__name__, "msg": str(exc)})

        return {
            "role": ROLE_HAMMER,
            "owner": args.owner,
            "pragmas": pragmas,
            "errors": errors,
            "elapsed_seconds": elapsed,
            "claims": claims,
            "claim_none": claim_none,
            "sweeps": sweeps,
            "recovered_total": recovered_total,
            "claimed_work_item_ids": claimed_work_item_ids,
            "write_txns": write_txns,
            "beats": observed.beats,
            "reads": [],
            "read_batches": 0,
        }
    finally:
        db.close()


def _run_reader(args: argparse.Namespace) -> dict[str, Any]:
    db = LandscapeDB.from_url(args.db_url, read_only=True, create_tables=False)
    try:
        # Read-only engines skip the PRAGMA probe; read back what actually
        # applies on this handle so the parent can assert the contract.
        pragmas = _read_pragmas(db)

        errors: list[dict[str, str]] = []
        reads: list[float] = []
        read_batches = 0

        def read_batch(conn: Connection) -> None:
            """The dashboard read surfaces named at design §0/F10."""
            status_counts = conn.exec_driver_sql(
                "SELECT status, COUNT(*) FROM token_work_items WHERE run_id = ? GROUP BY status",
                (args.run_id,),
            ).all()
            conn.exec_driver_sql(
                "SELECT * FROM scheduler_events WHERE run_id = ? ORDER BY event_id DESC LIMIT 50",
                (args.run_id,),
            ).all()
            run_rows = conn.exec_driver_sql("SELECT * FROM runs WHERE run_id = ?", (args.run_id,)).all()
            total_items = sum(count for _status, count in status_counts)
            if total_items <= 0:
                raise RuntimeError(f"dashboard sanity: work-item status counts sum to {total_items}")
            if len(run_rows) != 1:
                raise RuntimeError(f"dashboard sanity: expected 1 run row, saw {len(run_rows)}")

        _await_start_barrier(args.ready_file, args.go_file)

        deadline = time.monotonic() + args.duration_seconds
        while time.monotonic() < deadline:
            t_start = time.perf_counter()
            try:
                with db.read_only_connection() as conn:
                    read_batch(conn)
            except Exception as exc:
                errors.append({"where": "read_batch", "type": type(exc).__name__, "msg": str(exc)})
            else:
                reads.append((time.perf_counter() - t_start) * 1000.0)
                read_batches += 1
            time.sleep(_READER_PAUSE_SECONDS)

        return {
            "role": ROLE_READER,
            "owner": args.owner,
            "pragmas": pragmas,
            "errors": errors,
            "claims": 0,
            "claim_none": 0,
            "sweeps": 0,
            "recovered_total": 0,
            "claimed_work_item_ids": [],
            "write_txns": [],
            "beats": [],
            "reads": reads,
            "read_batches": read_batches,
        }
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.role == ROLE_HAMMER:
            artifact = _run_hammer(args)
        else:
            artifact = _run_reader(args)
    except Exception as exc:
        print(f"contention worker internal failure: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    _write_artifact(args.metrics_out, artifact)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
