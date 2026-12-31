"""A resume right after a run or a resume ended takes over every row the former leader held.

The former leader ended with an error, was stopped or killed, or only stood still. Its
leases have time left in every case. The rows of a joined worker that is alive
stay with it.
"""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
import re
import signal
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import delete, func, select, update

from elspeth.cli import app
from elspeth.contracts import PipelineRow
from elspeth.contracts.audit import SinkEffect
from elspeth.contracts.coordination import WorkerMembershipToken, mint_worker_id
from elspeth.contracts.errors import GracefulShutdownError, RunMembershipLostError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.rate_limit import RateLimitPolicy
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, check_publication_wait
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import run_workers_table, runs_table, scheduler_events_table, token_work_items_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam
from elspeth.engine.orchestrator import leader_follower_drain
from elspeth.engine.orchestrator import resume as resume_module
from elspeth.engine.orchestrator.leader_follower_drain import LeaderFollowerDrain
from elspeth.engine.orchestrator.runtime_preflight import run_transform_runtime_preflights
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sinks import _local_file_effects
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery.test_follower_eof_convergence import join_as_follower
from tests.fixtures.landscape import expire_leader_seat
from tests.helpers.count_group_followers import at_source_end
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _SHAPES, _build, _mark
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _status
from tests.unit.core.landscape.test_claim_writes_after_lost_authority import _contents

_DOCS = [{"id": number, "text": "t"} for number in range(1, 13)]
# The buffer releases its rows at end of input only, so the source is read to
# its end before any row reaches the transform, and the run can be resumed.
_SHAPE = (
    at_source_end(_HEAD).partition("gates:")[0].replace("on_success: fork_input", "on_success: released")
    + "transforms:"
    + _mark("mark", "released", "out", "b")
)
_RESUME = SinkEffectExecutionPurpose.RESUME
_PLACES = ("in a transform", "before the output is written", "after the output is written")


def _pipeline(root: Path, purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(_SHAPES, "resume-right-after", (_SHAPE, lambda *_: False))
        return _build(root, "resume-right-after", docs=_DOCS, purpose=purpose)


def _shorten_the_waits(patch: pytest.MonkeyPatch) -> None:
    """Shorten what a resume waits for, but not the item leases, which keep their 300 seconds."""
    init = SinkEffectCoordinator.__init__

    def short_effect_lease(self: SinkEffectCoordinator, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **{"lease_ttl": timedelta(seconds=1), "poll_interval": 0.02, **kwargs})

    patch.setattr(SinkEffectCoordinator, "__init__", short_effect_lease)
    patch.setattr(leader_follower_drain, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 0.5)


@pytest.fixture
def short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    _shorten_the_waits(monkeypatch)


class _WriteFailed(RuntimeError):
    """An injected error while waiting to write the output."""


@contextmanager
def _output_locked(root: Path) -> Iterator[None]:
    """Fail the write once it has reached the busy lock, leaving the rows for a resume."""

    def fail_wait(*, acquired: bool) -> None:
        check_publication_wait(acquired=acquired)
        if not acquired:
            raise _WriteFailed

    root.mkdir(parents=True, exist_ok=True)
    with (root / ".out.jsonl.elspeth.lock").open("a+b") as handle, pytest.MonkeyPatch.context() as patch:
        patch.setattr(_local_file_effects, "check_publication_wait", fail_wait)
        os.fchmod(handle.fileno(), 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


@contextmanager
def _resumed(root: Path) -> Iterator[dict[str, Any]]:
    env = _pipeline(root, _RESUME)
    try:
        yield env
    finally:
        env["db"].close()


def _leased(env: dict[str, Any]) -> list[tuple[str, str, int]]:
    items = token_work_items_table.c
    with env["db"].connection() as conn:
        rows = conn.execute(select(items.token_id, items.lease_owner, items.attempt).where(items.status == "leased"))
        return sorted((token, owner, attempt) for token, owner, attempt in rows)


def _written(root: Path) -> list[int]:
    return sorted(json.loads(line)["id"] for line in (root / "out.jsonl").read_text().splitlines())


def _finish(root: Path) -> None:
    with _resumed(root) as env:
        assert _resume(env) is None
        assert _status(env) == "completed"
        assert _leased(env) == []
    assert _written(root) == [doc["id"] for doc in _DOCS]


def _end_a_run_with_its_rows_waiting(root: Path) -> None:
    env = _pipeline(root)
    try:
        with _output_locked(root), pytest.raises(_WriteFailed):
            _run(env, Event())
        assert _status(env) == "failed"
    finally:
        env["db"].close()


@pytest.mark.usefixtures("short_waits")
def test_two_retries_right_after_an_error_each_take_every_row(tmp_path: Path) -> None:
    _end_a_run_with_its_rows_waiting(tmp_path)
    with _output_locked(tmp_path):
        for _ in range(2):
            with _resumed(tmp_path) as env:
                with pytest.raises(_WriteFailed):
                    _resume(env)
                # The resume that ended had taken all rows, and their leases have time left.
                assert len(_leased(env)) == len(_DOCS)
    _finish(tmp_path)


def test_a_retry_right_after_an_error_waits_for_no_lease_with_the_shipped_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The resume ends after it took the rows and before the write has a lease of its own. No limit is shortened."""
    with monkeypatch.context() as patch:
        _shorten_the_waits(patch)
        _end_a_run_with_its_rows_waiting(tmp_path)

    def no_space(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no space left on device")

    with _resumed(tmp_path) as env:
        # The failed run's write still has its lease here, so that this resume meets it first.
        with monkeypatch.context() as patch:
            patch.setattr(SinkEffectCoordinator, "_execute", no_space)
            with pytest.raises(OSError, match="no space left"):
                _resume(env)
        assert len(_leased(env)) == len(_DOCS)
    _finish(tmp_path)


@pytest.mark.usefixtures("short_waits")
def test_rows_taken_for_a_write_that_was_never_reserved_are_not_waited_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run and its first resume each end between taking the rows and reserving the write, and the next resume follows at once.

    There is no open write to wait for at the start, and the last drain waits
    1.5 seconds without progress, far less than the 300 seconds of the leases.
    """

    def no_space(_self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        assert seam is SinkEffectExecutionSeam.BEFORE_RESERVATION
        raise OSError("no space left on device")

    env = _pipeline(tmp_path)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(SinkEffectCoordinator, "_fault", no_space)
            with pytest.raises(OSError, match="no space left"):
                _run(env, Event())
            with _resumed(tmp_path) as resumed, pytest.raises(OSError, match="no space left"):
                _resume(resumed)
        assert len(_leased(env)) == len(_DOCS)
        assert _seconds_until_free(env["db"], _run_id(env), "another worker") is None
    finally:
        env["db"].close()
    _finish(tmp_path)


@pytest.mark.usefixtures("short_waits")
def test_a_living_peer_keeps_its_row_until_the_end_of_the_run_signs_it_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run waits while a joined worker holds a row. The end of a run signs off
    every joined worker, so the next resume takes that row at once."""
    env, peer = _pipeline(tmp_path), _pipeline(tmp_path)
    original = ValueTransform.process
    joined: list[Any] = []
    held_while_waiting: list[Any] = []

    def stop_the_run_that_waits(self: LeaderFollowerDrain, _started: float, next_warning: float) -> float:
        held_while_waiting.append([lease for lease in _leased(env) if lease[1] == joined[0].worker_id])
        assert self._shutdown_event is not None
        if len(held_while_waiting) == 3:
            self._shutdown_event.set()
        return next_warning

    def after_the_peer_claimed(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if not joined:
            assert ctx.run_id is not None
            _, peer_ctx = join_as_follower(peer, ctx.run_id)
            member = peer_ctx.member_token
            assert member is not None
            joined.append(member)
            claim = RecorderFactory(peer["db"], payload_store=peer_ctx.payload_store).scheduler.claim_ready(
                member_token=member, lease_owner=member.worker_id, lease_seconds=300
            )
            assert claim is not None
            joined.append(claim)
        return original(self, row, ctx)

    try:
        monkeypatch.setattr(LeaderFollowerDrain, "_warn_while_waiting", stop_the_run_that_waits)
        with monkeypatch.context() as patch:
            patch.setattr(ValueTransform, "process", after_the_peer_claimed)
            with pytest.raises(GracefulShutdownError):
                _run(env, Event())
        member, claim = joined
        held = (claim.token_id, member.worker_id, claim.attempt)
        assert held_while_waiting == [[held]] * 3
        assert _leased(env) == [held]
        with pytest.raises(RunMembershipLostError):
            RecorderFactory(peer["db"]).scheduler.mark_failed(
                member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id
            )
        _finish(tmp_path)
        assert len(held_while_waiting) == 3, "the resume waited for a worker that had left"
    finally:
        peer["db"].close()
        env["db"].close()


def _pausing_once(original: Callable[..., Any], pause: Callable[[], None]) -> Callable[..., Any]:
    """Return this function with a pause before its first call."""
    met: list[bool] = []

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if not met:
            met.append(True)
            pause()
        return original(*args, **kwargs)

    return wrapped


def _leader(root: Path, pipe: Connection, place: str) -> None:
    """Lead the run up to a place and pause there. Report how it ended, if it is ever let go."""
    patch = pytest.MonkeyPatch()  # never undone: the process ends with it in place
    _shorten_the_waits(patch)

    def pause() -> None:
        pipe.send("paused")
        pipe.recv()

    if place == "in a transform":
        patch.setattr(ValueTransform, "process", _pausing_once(ValueTransform.process, pause))
        env = _pipeline(root)
    else:
        if place == "before the output is written":
            patch.setattr(SinkEffectCoordinator, "_execute", _pausing_once(SinkEffectCoordinator._execute, pause))
        else:
            patch.setattr(_local_file_effects, "_after_replace", _pausing_once(_local_file_effects._after_replace, pause))
        env = _pipeline(root, _RESUME)
    try:
        if place == "in a transform":
            _run(env, Event())
        else:
            _resume(env)
    except Exception as exc:
        pipe.send((type(exc).__name__, str(exc)))
    else:
        pipe.send(("no error", ""))
    finally:
        env["db"].close()


@contextmanager
def _paused_leader(root: Path, place: str) -> Iterator[tuple[dict[str, Any], BaseProcess, Connection]]:
    if place != "in a transform":
        _end_a_run_with_its_rows_waiting(root)
    spawn = multiprocessing.get_context("spawn")
    ours, theirs = spawn.Pipe()
    child = spawn.Process(target=_leader, args=(root, theirs, place))
    child.start()
    theirs.close()
    try:
        assert ours.poll(60) and ours.recv() == "paused"
        with _resumed(root) as env:
            assert len(_leased(env)) == (1 if place == "in a transform" else len(_DOCS))
            yield env, child, ours
    finally:
        ours.close()
        if child.is_alive():
            child.kill()
        child.join(30)


def _run_id(env: dict[str, Any]) -> str:
    with env["db"].connection() as conn:
        return str(conn.execute(select(token_work_items_table.c.run_id).limit(1)).scalar_one())


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("place", _PLACES)
def test_a_resume_at_the_first_moment_after_a_kill_takes_every_row(tmp_path: Path, short_waits: None, place: str) -> None:
    with _paused_leader(tmp_path, place) as (env, child, _pipe):
        child.kill()
        child.join(30)
        assert child.exitcode == -signal.SIGKILL
        expire_leader_seat(env["db"], _run_id(env))
        _finish(tmp_path)


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("place", _PLACES)
def test_a_stopped_leader_that_wakes_up_after_the_takeover_changes_nothing(tmp_path: Path, short_waits: None, place: str) -> None:
    with _paused_leader(tmp_path, place) as (env, child, pipe):
        assert child.pid is not None
        with closing(sqlite3.connect(tmp_path / "audit.db", timeout=30, isolation_level=None)) as conn:
            # Its heartbeat must not stop inside a transaction: the write lock would stay with it.
            conn.execute("BEGIN IMMEDIATE")
            os.kill(child.pid, signal.SIGSTOP)
            assert os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1])
            conn.execute("ROLLBACK")
        expire_leader_seat(env["db"], _run_id(env))
        _finish(tmp_path)
        before, output = _contents(env["db"]), (tmp_path / "out.jsonl").read_bytes()
        os.kill(child.pid, signal.SIGCONT)
        pipe.send("go on")
        assert pipe.poll(60)
        error, text = pipe.recv()
        # It wants to record its failure, and finds that the run is complete.
        assert error == "AuditIntegrityError" and "already terminal (status='completed')" in text
        child.join(30)
        assert child.exitcode == 0
        assert _contents(env["db"]) == before
        assert (tmp_path / "out.jsonl").read_bytes() == output
        assert _status(env) == "completed"


_CSV_ROWS = 200
_TWO_OUTPUTS = """
sources:
  rows:
    plugin: csv
    on_success: g0
    options: {{path: {root}/in.csv, schema: {{mode: fixed, fields: ["id: int", "name: str"]}}, on_validation_failure: discard, snapshot_for_resume: true}}
gates:
  - name: first
    input: g0
    condition: "row['id'] % 3 == 0"
    on_error: discard
    routes: {{'true': aux, 'false': g1}}
  - name: split
    input: g1
    condition: "row['id'] % 2 == 1"
    on_error: discard
    routes: {{'true': out, 'false': step}}
transforms:
  - name: pass
    plugin: passthrough
    input: step
    on_success: out
    on_error: discard
    options: {{schema: {{mode: observed}}}}
sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root}/out.csv, schema: {{mode: observed}}}}
  aux:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root}/aux.csv, schema: {{mode: observed}}}}
landscape:
  url: sqlite:///{root}/audit.db
payload_store:
  base_path: {root}/payloads
"""


def _csv_pipeline(root: Path) -> None:
    root.mkdir()
    (root / "settings.yaml").write_text(_TWO_OUTPUTS.format(root=root))
    (root / "in.csv").write_text("id,name\n" + "".join(f"{number},n{number}\n" for number in range(_CSV_ROWS)))


def _command(args: list[str], die_at: tuple[SinkEffectExecutionSeam, int] | None, log: str, spread_leases_of: str | None) -> None:
    """Run the command line, and die hard when a write reaches this seam for this time.

    With a former leader named, its leases end one after another from the
    moment at which the resume is ready to take rows.
    """
    for number, stream in ((1, "stdout"), (2, "stderr")):
        os.dup2(os.open(f"{log}.{stream}", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), number)
    _shorten_the_waits(pytest.MonkeyPatch())
    met: list[SinkEffectExecutionSeam] = []

    def fault(_self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        met.append(seam)
        if die_at is not None and met.count(die_at[0]) == die_at[1]:
            os._exit(137)

    pytest.MonkeyPatch().setattr(SinkEffectCoordinator, "_fault", fault)

    def ready(factory: RecorderFactory, run_id: str, *args: Any, **kwargs: Any) -> None:
        run_transform_runtime_preflights(factory, run_id, *args, **kwargs)
        if spread_leases_of is not None:
            db = LandscapeDB.from_url(f"sqlite:///{Path(log).parent / 'audit.db'}", create_tables=False)
            _let_the_leases_end_one_after_another(db, spread_leases_of)
            db.close()

    pytest.MonkeyPatch().setattr(resume_module, "run_transform_runtime_preflights", ready)
    app(args)


def _exit_code(
    root: Path, *command: str, die_at: tuple[SinkEffectExecutionSeam, int] | None = None, spread_leases_of: str | None = None
) -> int | None:
    args = [*command, "--settings", str(root / "settings.yaml"), "--execute", "--format", "json"]
    child = multiprocessing.get_context("spawn").Process(target=_command, args=(args, die_at, str(root / command[0]), spread_leases_of))
    child.start()
    child.join()
    return child.exitcode


def _held(db: LandscapeDB) -> list[tuple[str, str]]:
    items = token_work_items_table.c
    with db.connection() as conn:
        rows = conn.execute(select(items.work_item_id, items.lease_owner).where(items.status == "leased").order_by(items.ingest_sequence))
        return [(item, owner) for item, owner in rows]


@contextmanager
def _resume_cut(
    root: Path, *, run_dies: SinkEffectExecutionSeam, resume_dies: SinkEffectExecutionSeam
) -> Iterator[tuple[LandscapeDB, str, str, WorkerMembershipToken]]:
    """Kill a run at one point of its first write and its resume at another.

    Yield the database, the run, the dead leader and a joined worker that is alive.
    """
    _csv_pipeline(root)
    assert _exit_code(root, "run", die_at=(run_dies, 1)) == 137
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
        expire_leader_seat(db, run_id)
        assert _exit_code(root, "resume", run_id, die_at=(resume_dies, 1)) == 137
        [owner] = {owner for _, owner in _held(db)}
        joined = _join(root, db, run_id)
        expire_leader_seat(db, run_id)
        yield db, run_id, owner, joined
    finally:
        db.close()


def _seconds_until_free(db: LandscapeDB, run_id: str, caller: str) -> float | None:
    return RecorderFactory(db).scheduler.reads.seconds_until_open_write_rows_are_free(run_id=run_id, caller_owner=caller)


def _let_the_leases_end_one_after_another(db: LandscapeDB, owner: str) -> None:
    """The holder's registration is gone, so only the time can end its leases."""
    items = token_work_items_table
    held = [item for item, holder in _held(db) if holder == owner]
    first = datetime.now(UTC) + timedelta(seconds=0.5)
    with db.write_connection() as conn:
        assert conn.execute(delete(run_workers_table).where(run_workers_table.c.worker_id == owner)).rowcount == 1
        for number, item in enumerate(held):
            conn.execute(
                update(items).where(items.c.work_item_id == item).values(lease_expires_at=first + timedelta(seconds=4 * number / len(held)))
            )


def _join(root: Path, db: LandscapeDB, run_id: str) -> WorkerMembershipToken:
    with db.connection() as conn:
        run = conn.execute(select(runs_table.c.config_hash, runs_table.c.rate_limit_policy_json)).one()
    return RecorderFactory(db).run_coordination.admit_follower(
        run_id=run_id,
        worker_id="joined-worker",
        config_hash=run.config_hash,
        window_seconds=300,
        rate_limit_policy=RateLimitPolicy.from_json(run.rate_limit_policy_json),
        payload_binding=require_ready_payload_root(db, root / "payloads"),
    )


_CUT_IN_THE_SECOND_WRITE = {"run_dies": SinkEffectExecutionSeam.AFTER_PLAN_CAS, "resume_dies": SinkEffectExecutionSeam.AFTER_INSPECTION}


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("by_time_only", [False, True], ids=["holder left the run", "leases end by time only"])
def test_a_write_cut_while_it_was_prepared_gets_all_of_its_rows(tmp_path: Path, by_time_only: bool) -> None:
    """The resume finishes the first of three writes and dies in the second one, with the 134 rows of the last two leased."""
    whole, cut = tmp_path / "whole", tmp_path / "cut"
    _csv_pipeline(whole)
    assert _exit_code(whole, "run") == 0
    with _resume_cut(cut, **_CUT_IN_THE_SECOND_WRITE) as (db, run_id, owner, _):
        assert len(_held(db)) == 134
        seconds = _seconds_until_free(db, run_id, "another worker")
        assert seconds is not None and 200 < seconds <= 300
        assert _seconds_until_free(db, run_id, owner) is None
        assert _seconds_until_free(db, "another run", "another worker") is None
        assert _exit_code(cut, "resume", run_id, spread_leases_of=owner if by_time_only else None) == 0
        with db.connection() as conn:
            assert conn.execute(select(runs_table.c.status)).scalar_one() == "completed"
            assert conn.execute(select(token_work_items_table.c.status).distinct()).scalars().all() == ["terminal"]
    for name in ("out.csv", "aux.csv"):
        assert (cut / name).read_bytes() == (whole / name).read_bytes()
    assert "The resume waits" not in (cut / "resume.stdout").read_text()
    told = re.findall(r"The resume waits for rows of a worker that has ended.* at most (\d+) s\.", (cut / "resume.stderr").read_text())
    assert [int(seconds) <= 10 for seconds in told] == [True] * by_time_only


@pytest.mark.timing_sensitive
def test_rows_of_a_finished_write_are_not_waited_for(tmp_path: Path) -> None:
    """The resume dies after a write is finished and before its rows are, so they are still leased."""
    with _resume_cut(
        tmp_path / "cut",
        run_dies=SinkEffectExecutionSeam.BEFORE_RESERVATION,
        resume_dies=SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE,
    ) as (db, run_id, _, _):
        assert len(_held(db)) == _CSV_ROWS
        assert _seconds_until_free(db, run_id, "another worker") is None


def _command_with_a_held_write(args: list[str], stop_in_the_wait: bool, log: str) -> None:
    """Run the command line. ``run`` ends with an error in its first write, whose lease lasts for 60 seconds.

    A resume can be told to send itself SIGTERM when it finds that lease.
    """
    for number, stream in ((1, "stdout"), (2, "stderr")):
        os.dup2(os.open(f"{log}.{stream}", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), number)
    init, remaining = SinkEffectCoordinator.__init__, SinkEffectCoordinator._held_lease_remaining_seconds

    def lease_of_a_minute(self: SinkEffectCoordinator, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **{**kwargs, "lease_ttl": timedelta(seconds=60)})

    def fail(_self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise OSError("no space left on device")

    def stop(self: SinkEffectCoordinator, effect: SinkEffect) -> float | None:
        seconds = remaining(self, effect)
        if seconds is not None:
            os.kill(os.getpid(), signal.SIGTERM)
        return seconds

    patch = pytest.MonkeyPatch()
    patch.setattr(SinkEffectCoordinator, "__init__", lease_of_a_minute)
    if args[0] == "run":
        patch.setattr(SinkEffectCoordinator, "_fault", fail)
    if stop_in_the_wait:
        patch.setattr(SinkEffectCoordinator, "_held_lease_remaining_seconds", stop)
    app(args)


@pytest.mark.slow
@pytest.mark.timing_sensitive
@pytest.mark.timeout(300)
def test_a_resume_right_after_a_resume_that_was_stopped_in_its_wait_takes_every_row(tmp_path: Path) -> None:
    """The first resume has taken all rows and waits for the lease of an open write when it is stopped."""
    whole, cut = tmp_path / "whole", tmp_path / "cut"
    _csv_pipeline(whole)
    assert _exit_code(whole, "run") == 0
    _csv_pipeline(cut)

    def go(name: str, *command: str, stop_in_the_wait: bool = False) -> int | None:
        args = [*command, "--settings", str(cut / "settings.yaml"), "--execute", "--format", "json"]
        child = multiprocessing.get_context("spawn").Process(
            target=_command_with_a_held_write, args=(args, stop_in_the_wait, str(cut / name))
        )
        child.start()
        child.join()
        return child.exitcode

    assert go("run", "run") == 4
    db = LandscapeDB.from_url(f"sqlite:///{cut / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
        assert go("stopped", "resume", run_id, stop_in_the_wait=True) == 3
        said = re.findall(r"The run waits for at most (\d+) s for an output write", (cut / "stopped.stderr").read_text())
        assert [0 < int(seconds) <= 62 for seconds in said] == [True]
        assert len(_held(db)) == _CSV_ROWS
        assert go("resumed", "resume", run_id) == 0
        events = scheduler_events_table.c
        with db.connection() as conn:
            assert conn.execute(select(runs_table.c.status)).scalar_one() == "completed"
            taken_back = select(func.count()).where(events.run_id == run_id, events.event_type == "recover_expired_lease")
            assert conn.execute(taken_back).scalar_one() == _CSV_ROWS
    finally:
        db.close()
    for name in ("out.csv", "aux.csv"):
        assert (cut / name).read_bytes() == (whole / name).read_bytes()


@pytest.mark.usefixtures("short_waits")
def test_the_row_of_a_living_joined_worker_neither_extends_nor_starts_the_wait(tmp_path: Path) -> None:
    """A joined worker has a row of the open write itself, at a step before the output, with 300 seconds on its lease."""
    _end_a_run_with_its_rows_waiting(tmp_path)
    with _output_locked(tmp_path), _resumed(tmp_path) as env, pytest.raises(_WriteFailed):
        _resume(env)
    with _resumed(tmp_path) as env, _resumed(tmp_path) as peer:
        db, run_id = env["db"], _run_id(env)
        held = _held(db)
        [owner] = {holder for _, holder in held}
        assert len(held) == len(_DOCS)
        binding = require_ready_payload_root(db, env["payload_store"].base_path)
        seat = RecorderFactory(db).run_coordination.acquire_run_leadership(
            run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=300.0, entry_point="resume", payload_binding=binding
        )
        plan = PayloadDependencyPlan.from_graph(env["graph"])
        scheduler = RecorderFactory(db, payload_store=RunPayloadStore.resume(db, binding=binding, token=seat, dependencies=plan)).scheduler
        peer_ctx = join_as_follower(peer, run_id)[1]
        joined = peer_ctx.member_token
        assert joined is not None
        items = token_work_items_table
        with db.connection() as conn:
            row = conn.execute(select(items).where(items.c.work_item_id == held[0][0])).one()
        scheduler.enqueue_ready(
            member_token=seat.membership,
            token_id=row.token_id,
            row_id=row.row_id,
            node_id=row.node_id,
            step_index=row.step_index,
            ingest_sequence=row.ingest_sequence,
            row_payload_json=row.row_payload_json,
            attempt=9,
        )
        claim = RecorderFactory(peer["db"], payload_store=peer_ctx.payload_store).scheduler.claim_ready(
            member_token=joined, lease_owner=joined.worker_id, lease_seconds=300
        )
        assert claim is not None and claim.token_id == row.token_id
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            time.sleep(seconds)

        processor = SimpleNamespace(
            seconds_until_open_write_rows_are_free=lambda: _seconds_until_free(db, run_id, seat.worker_id),
            reap_expired_peer_leases=lambda: scheduler.recover_expired_leases(coordination_token=seat),
        )
        drain = leader_follower_drain.LeaderFollowerDrain(
            processor=cast(leader_follower_drain.PeerLeaseProcessor, processor),
            run_id=run_id,
            shutdown_event=None,
            check_coordination_latch=None,
            make_shutdown_error=lambda: pytest.fail("no stop was requested"),
            sleep=sleep,
        )
        _let_the_leases_end_one_after_another(db, owner)
        drain.wait_for_rows_of_open_writes()
        assert _held(db) == [(claim.work_item_id, joined.worker_id)]
        assert 0 < len(sleeps) < 40
        sleeps.clear()
        drain.wait_for_rows_of_open_writes()
        assert sleeps == []
