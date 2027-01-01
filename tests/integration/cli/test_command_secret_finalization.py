"""Process proofs for bounded and interrupted command-final audit writes."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from tests.integration.cli.test_cli import _make_minimal_settings


@contextmanager
def _silent_postgres() -> Iterator[tuple[str, threading.Event]]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    accepted = threading.Event()
    connections: list[socket.socket] = []

    def receive() -> None:
        try:
            connection, _address = server.accept()
        except OSError:
            return
        connections.append(connection)
        accepted.set()

    thread = threading.Thread(target=receive)
    thread.start()
    try:
        port = server.getsockname()[1]
        yield f"postgresql+psycopg://operator@127.0.0.1:{port}/audit", accepted
    finally:
        server.close()
        for connection in connections:
            connection.close()
        thread.join(timeout=2)


def _settings(tmp_path: Path) -> Path:
    settings = _make_minimal_settings(tmp_path)
    document = yaml.safe_load(settings.read_text(encoding="utf-8"))
    document["landscape"] = {"url": "${LANDSCAPE_ADDRESS}", "backend": "postgresql"}
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")
    return settings


@pytest.mark.timing_sensitive
def test_validate_final_postgres_open_has_a_short_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _silent_postgres() as (address, accepted):
        settings = _settings(tmp_path)
        monkeypatch.setenv("LANDSCAPE_ADDRESS", address)
        started = time.monotonic()
        result = CliRunner().invoke(app, ["validate", "--settings", str(settings)])
        elapsed = time.monotonic() - started

    assert result.exit_code == 0, result.output
    assert accepted.is_set()
    assert elapsed < 6
    assert "secret_access" in result.output
    assert "LANDSCAPE_ADDRESS" in result.output


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("signals", [1, 2])
def test_sigint_during_final_open_logs_then_keeps_exit_130(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signals: int,
) -> None:
    with _silent_postgres() as (address, accepted):
        settings = _settings(tmp_path)
        monkeypatch.setenv("LANDSCAPE_ADDRESS", address)
        environment = os.environ.copy()
        process = subprocess.Popen(
            [sys.executable, "-c", "from elspeth.cli import app; app()", "validate", "--settings", str(settings)],
            cwd=tmp_path,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            assert accepted.wait(10)
            for _ in range(signals):
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
                time.sleep(0.05)
            output, _ = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    # A second Ctrl-C can reach the interpreter after the command has ended. A shell reports 130 for both.
    assert process.returncode in ({130} if signals == 1 else {130, -signal.SIGINT}), output
    assert "secret_access" in output
    assert "LANDSCAPE_ADDRESS" in output
