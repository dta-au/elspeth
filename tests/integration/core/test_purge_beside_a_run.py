"""A purge and a run on one Landscape, in two processes: each outlives the other's transaction."""

from __future__ import annotations

import json
import multiprocessing
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from multiprocessing.process import BaseProcess
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, func, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape import database
from elspeth.core.landscape.execution.sink_effect_reservation import SinkEffectReservation
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import runtime
from elspeth.core.payload_ledger.arbitration import ArbitrationScope
from elspeth.core.payload_ledger.liveness import LockMode
from tests.fixtures.public_purge import PublicPurgeDeployment, enrolled_deployment

_HOLD_SECONDS = 2.5


@pytest.fixture
def landscape_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'landscape.db'}"


def _until(path: Path, alive: Callable[[], bool] = lambda: True) -> None:
    end = monotonic() + 60
    while not path.exists():
        assert alive() and monotonic() < end, f"{path.name} never came"
        sleep(0.02)


def _hold(signals: Path) -> None:
    (signals / "held").touch()
    _until(signals / "release")


def _purge_arguments(settings: Path) -> list[str]:
    return ["--managed", "purge", "--settings", str(settings), "--yes", "--retention-days", "90"]


def _run_arguments(settings: Path) -> list[str]:
    return ["--managed", "run", "--settings", str(settings), "--execute"]


def _purge_that_holds_its_transaction(settings: Path, env: dict[str, str], signals: Path) -> None:
    transaction = ArbitrationScope.transaction

    @contextmanager
    def held(self: ArbitrationScope, **options: Any) -> Iterator[Connection]:
        with transaction(self, **options) as conn:
            if self.lock_report.mode is LockMode.EXCLUSIVE and not (signals / "held").exists():
                _hold(signals)
            yield conn

    (signals / "ready").touch()
    _until(signals / "go")
    with patch.object(ArbitrationScope, "transaction", held):
        result = CliRunner().invoke(app, _purge_arguments(settings), env=env)
    (signals / "output").write_text(result.output)
    os._exit(result.exit_code)


def _run_that_holds_its_transaction(settings: Path, env: dict[str, str], signals: Path) -> None:
    reserve = SinkEffectReservation._reserve_pipeline_locked

    def held(self: SinkEffectReservation, *args: Any, **kwargs: Any) -> Any:
        reserved = reserve(self, *args, **kwargs)
        # The output's evidence is published in this transaction and is not committed yet.
        _hold(signals)
        return reserved

    (signals / "ready").touch()
    with patch.object(SinkEffectReservation, "_reserve_pipeline_locked", held):
        result = CliRunner().invoke(app, _run_arguments(settings), env=env)
    (signals / "output").write_text(result.output)
    os._exit(result.exit_code)


@contextmanager
def _beside(case: PublicPurgeDeployment, action: Callable[[Path, dict[str, str], Path], None], signals: Path) -> Iterator[BaseProcess]:
    signals.mkdir()
    process = multiprocessing.get_context("spawn").Process(target=action, args=(case.settings, case.env, signals))
    process.start()
    try:
        _until(signals / "ready", process.is_alive)
        yield process
    finally:
        (signals / "go").touch()
        (signals / "release").touch()
        process.join(60)
        if process.is_alive():
            process.kill()
            process.join()


def _run_statuses(case: PublicPurgeDeployment) -> list[str]:
    with case.db.read_only_connection() as conn:
        return list(conn.scalars(select(runs.c.status).where(runs.c.run_id != "old")))


class PurgeBesideARunCases:
    def test_a_run_waits_for_a_purge_batch(self, landscape_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with enrolled_deployment(landscape_url, tmp_path) as case:
            case.published_run("old", b"old", grade=Grade.REPLAY_REPRODUCIBLE, critical=True)
            shipped = RunPayloadPolicy.for_storage

            def brief(*, shared: bool) -> RunPayloadPolicy:
                policy = shipped(shared=shared)
                return replace(policy, operation_seconds=0.5, limits=replace(policy.limits, lock_timeout_ms=100))

            signals = tmp_path / "signals"
            with _beside(case, _purge_that_holds_its_transaction, signals) as purge:
                entered = threading.Event()
                store_as = runtime.RunPayloadStore.store_as

                def storing(self: runtime.RunPayloadStore, *args: Any, **kwargs: Any) -> Any:
                    if self.authority.active_run and not entered.is_set():
                        # The run is at work. Its next ledger step meets the batch.
                        entered.set()
                        (signals / "go").touch()
                        _until(signals / "held", purge.is_alive)
                        threading.Timer(_HOLD_SECONDS, (signals / "release").touch).start()
                    return store_as(self, *args, **kwargs)

                monkeypatch.setattr(runtime.RunPayloadPolicy, "for_storage", brief)
                monkeypatch.setattr(runtime.RunPayloadStore, "store_as", storing)
                monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 1)
                result = CliRunner().invoke(app, _run_arguments(case.settings), env=case.env)
                purge.join(60)
                assert purge.exitcode == 0, (signals / "output").read_text()
            assert entered.is_set()
            assert result.exit_code == 0, (result.output, result.exception)
            assert [json.loads(line) for line in (tmp_path / "output.jsonl").read_text().splitlines()] == [{"id": "1", "name": "alice"}]
            assert not case.store.exists(sha256(b"old").hexdigest())

    def test_a_purge_that_meets_a_long_transaction_of_a_run_ends_and_is_repeated(self, landscape_url: str, tmp_path: Path) -> None:
        with enrolled_deployment(landscape_url, tmp_path) as case:
            case.published_run("old", b"old", grade=Grade.REPLAY_REPRODUCIBLE, critical=True)
            old = sha256(b"old").hexdigest()
            signals = tmp_path / "signals"
            with _beside(case, _run_that_holds_its_transaction, signals) as run:
                _until(signals / "held", run.is_alive)
                blocked = CliRunner().invoke(app, _purge_arguments(case.settings), env=case.env)
                # The batch gave up within its own limits, removed nothing and says what to do.
                assert run.is_alive()
                assert case.store.exists(old)
                assert blocked.exit_code == 1, (blocked.output, blocked.exception)
                assert "database contention yes" in blocked.output
                assert "invoke purge again" in blocked.output
            assert run.exitcode == 0, (signals / "output").read_text()
            assert _run_statuses(case) == ["completed"]
            repeated = CliRunner().invoke(app, _purge_arguments(case.settings), env=case.env)
            assert repeated.exit_code == 0, (repeated.output, repeated.exception)
            assert not case.store.exists(old)
            with case.db.read_only_connection() as conn:
                assert conn.scalar(select(func.count()).select_from(runs)) == 2


class TestPurgeBesideARunSQLite(PurgeBesideARunCases):
    """The file has one write lock for both processes."""
