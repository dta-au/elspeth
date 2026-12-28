"""Refusal leaves a concurrent run's uncommitted output alone."""

from __future__ import annotations

import json
import multiprocessing
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.execution.sink_effect_reservation import SinkEffectReservation
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from tests.fixtures.public_purge import PublicPurgeDeployment, assert_refused, enrolled_deployment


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


def _run_that_holds_its_transaction(settings: Path, env: dict[str, str], signals: Path, *, competing: PayloadBinding | None = None) -> None:
    reserve = SinkEffectReservation._reserve_pipeline_locked

    def held(self: SinkEffectReservation, conn: Connection, *args: Any, **kwargs: Any) -> Any:
        reserved = reserve(self, conn, *args, **kwargs)
        if competing is not None:
            # Hold namespace arbitration explicitly. Ordinary output writes can share a read lock.
            recheck_payload_binding(conn, competing)
        # The output's evidence is published in this transaction and is not committed yet.
        _hold(signals)
        return reserved

    (signals / "ready").touch()
    if competing is not None:
        _until(signals / "competing")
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
        (signals / "release").touch()
        process.join(60)
        if process.is_alive():
            process.kill()
            process.join()


def _run_statuses(case: PublicPurgeDeployment) -> list[str]:
    with case.db.read_only_connection() as conn:
        return list(conn.scalars(select(runs.c.status).where(runs.c.run_id != "old")))


class PurgeBesideARunCases:
    def test_purge_refuses_during_and_after_a_run_transaction(self, landscape_url: str, tmp_path: Path) -> None:
        with enrolled_deployment(landscape_url, tmp_path) as case:
            case.published_run("old", b"old", grade=Grade.REPLAY_REPRODUCIBLE, critical=True)
            old = sha256(b"old").hexdigest()
            signals = tmp_path / "signals"
            with _beside(case, _run_that_holds_its_transaction, signals) as run:
                _until(signals / "held", run.is_alive)
                assert_refused(_purge_arguments(case.settings), case.env)
                assert run.is_alive()
                assert case.store.retrieve(old) == b"old"
            assert run.exitcode == 0, (signals / "output").read_text()
            assert _run_statuses(case) == ["completed"]
            case.assert_unchanged("purge", "--yes", "--retention-days", "90")
            assert case.store.retrieve(old) == b"old"
            assert [json.loads(line) for line in (tmp_path / "output.jsonl").read_text().splitlines()] == [{"id": "1", "name": "alice"}]
            with case.db.read_only_connection() as conn:
                assert conn.scalar(select(func.count()).select_from(runs)) == 2


class TestPurgeBesideARunSQLite(PurgeBesideARunCases):
    """The file has one write lock for both processes."""
