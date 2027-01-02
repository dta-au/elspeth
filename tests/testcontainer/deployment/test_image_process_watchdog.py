"""Process ownership in SMOKE_IMAGE, using a local Linux Docker daemon."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import select
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from email.parser import Parser
from pathlib import Path

import pytest

pytestmark = pytest.mark.testcontainer

_CLI = "/opt/venv/bin/elspeth"
_WEB = ("--no-dotenv", "web", "--port", "8452")

# Replace only the serving loop. The image starts the installed CLI, which
# calls run() in this module. The hung server owns the shipped watchdog.
_SERVER = r"""
import asyncio, json, os, signal, sys, threading
from pathlib import Path
from elspeth.web.process_recovery import ProcessRecovery
from elspeth.web.process_watchdog import create_process_watchdog

async def serve():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    if os.environ["HANG"] == "1":
        draining = threading.Event()
        recovery = ProcessRecovery(watchdog=create_process_watchdog(draining), instance_draining=draining)
    parent = os.getppid()
    command = Path(f"/proc/{parent}/cmdline").read_bytes().decode().split("\0")[:-1] if parent else []
    print(json.dumps([sys.argv, os.getpid(), parent, command, Path("/proc/1/comm").read_text().strip()]), flush=True)
    print("ready", flush=True)
    await stop.wait()
    print("received SIGTERM", flush=True)
    if os.environ["HANG"] == "1":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        recovery.request_shutdown()
        await recovery.join_escalation()
        print("armed", flush=True)
        await asyncio.Event().wait()

def run(app, **options):
    asyncio.run(serve())
"""


@pytest.fixture(params=[False, True], ids=["image", "platform"])
def platform_init(request: pytest.FixtureRequest) -> bool:
    return request.param


def _docker(*args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True, timeout=timeout)


@contextmanager
def _container(platform_init: bool, *args: str, options: tuple[str, ...] = ()) -> Iterator[str]:
    image = os.environ.get("SMOKE_IMAGE")
    if not image:
        pytest.skip("Set SMOKE_IMAGE to the locally built release image")
    init = "--init" if platform_init else "--init=false"
    cid = _docker("create", "--pull=never", "--network=none", init, *options, image, *args).stdout.strip()
    try:
        yield cid
    finally:
        _docker("rm", "--force", cid)


def _exit(cid: str, expected: int) -> subprocess.CompletedProcess[str]:
    try:
        status = _docker("wait", cid, timeout=75)
    except subprocess.TimeoutExpired:
        pytest.fail(f"Container still running: {_docker('logs', cid)}")
    logs = _docker("logs", cid)
    state = json.loads(_docker("inspect", "--format", "{{json .State}}", cid).stdout)
    assert state["Status"] == "exited" and not state["OOMKilled"], state
    assert int(status.stdout) == state["ExitCode"] == expected, logs
    return logs


def test_init_package(tmp_path: Path) -> None:
    with _container(False) as cid:
        for source, name in (
            ("/usr/bin/tini", "binary"),
            ("/usr/share/doc/tini/copyright", "notice"),
            ("/var/lib/dpkg/status.d/tini", "status"),
        ):
            _docker("cp", f"{cid}:{source}", str(tmp_path / name))
    package = Parser().parsestr((tmp_path / "status").read_text())
    assert package["Package"] == "tini" and package["Status"] == "install ok installed"
    assert package["Version"] and package["Architecture"]
    assert (tmp_path / "notice").read_text().strip()
    binary = (tmp_path / "binary").read_bytes()
    assert binary
    print(package["Architecture"], package["Version"], len(binary), hashlib.sha256(binary).hexdigest())


@pytest.mark.parametrize(("argument", "status"), [("--version", 0), ("--unknown-option", 2)], ids=["success", "usage"])
def test_cli_exit(platform_init: bool, argument: str, status: int) -> None:
    with _container(False, argument, options=("--entrypoint", _CLI)) as direct:
        _docker("start", direct)
        baseline = _exit(direct, status)
    with _container(platform_init, argument) as cid:
        _docker("start", cid)
        actual = _exit(cid, status)
        assert (actual.stdout, actual.stderr) == (baseline.stdout, baseline.stderr)


@contextmanager
def _server(tmp_path: Path, platform_init: bool, *, hang: bool = False) -> Iterator[str]:
    module = tmp_path / "uvicorn.py"
    module.write_text(_SERVER, encoding="utf-8")
    module.chmod(0o644)
    options = ("-e", "PYTHONPATH=/app", "-e", f"HANG={int(hang)}")
    with _container(platform_init, *_WEB, options=options) as cid:
        _docker("cp", str(module), f"{cid}:/app/uvicorn.py")
        started = time.monotonic()
        _docker("start", cid)
        while time.monotonic() - started < 90:
            logs = _docker("logs", cid)
            if "ready" in logs.stdout.splitlines():
                print("startup seconds", time.monotonic() - started)
                yield cid
                return
            if _docker("inspect", "--format", "{{.State.Status}}", cid).stdout.strip() != "running":
                break
            time.sleep(0.1)
        pytest.fail(f"Server did not become ready: {_docker('logs', cid)}")


def test_process_one(tmp_path: Path, platform_init: bool) -> None:
    with _server(tmp_path, platform_init) as cid:
        logs = _docker("logs", cid)
        assert logs.stderr == ""
        argv, pid, parent, command, first = json.loads(logs.stdout.splitlines()[-2])
        assert argv == [_CLI, *_WEB]
        assert pid > 1
        assert command == ["/usr/bin/tini", "-s", "--", _CLI, *_WEB]
        if platform_init:
            assert parent > 1 and first == "docker-init"
        else:
            assert parent == 1 and first == "tini"


def test_sigterm(tmp_path: Path, platform_init: bool) -> None:
    with _server(tmp_path, platform_init) as cid:
        print(_docker("top", cid, "-eo", "pid,ppid,rss,comm").stdout)
        start = time.monotonic()
        _docker("kill", "--signal=TERM", cid)
        logs = _exit(cid, 0)
        print("termination seconds", time.monotonic() - start)
        assert logs.stderr == ""
        assert logs.stdout.splitlines()[-1] == "received SIGTERM"


def test_real_server_stops_on_sigterm(platform_init: bool) -> None:
    """The stand-in above returns after the signal. Uvicorn cleans up and then ends by the same signal."""
    settings = {
        "DATA_DIR": "/app/data",
        "SECRET_KEY": secrets.token_hex(32),
        "SHAREABLE_LINK_SIGNING_KEY": base64.b64encode(os.urandom(32)).decode(),
        "COMPOSER_MAX_COMPOSITION_TURNS": "15",
        "COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
        "COMPOSER_MAX_DISCOVERY_TURNS": "10",
        "COMPOSER_TIMEOUT_SECONDS": "300.0",
        "COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS": "360.0",
        "COMPOSER_RATE_LIMIT_PER_MINUTE": "60",
    }
    options = tuple(part for name, value in settings.items() for part in ("-e", f"ELSPETH_WEB__{name}={value}"))
    probe = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8452/api/health', timeout=2)"
    with _container(platform_init, *_WEB, options=options) as cid:
        _docker("start", cid)
        deadline = time.monotonic() + 90
        while subprocess.run(["docker", "exec", cid, "/opt/venv/bin/python", "-c", probe], capture_output=True, timeout=30).returncode:
            assert time.monotonic() < deadline, _docker("logs", cid)
            time.sleep(0.5)
        _docker("kill", "--signal=TERM", cid)
        logs = _exit(cid, 128 + signal.SIGTERM)
        assert "Application shutdown complete." in logs.stderr


def test_hung_server(tmp_path: Path, platform_init: bool) -> None:
    with _server(tmp_path, platform_init, hang=True) as cid, ExitStack() as stack:
        # Hold stable references to all processes, including the helper, before arming.
        table = _docker("top", cid, "-eo", "pid,args").stdout
        print(table)
        poller = select.poll()
        fds = set()
        for row in table.strip().splitlines()[1:]:
            fd = os.pidfd_open(int(row.split()[0]))
            stack.callback(os.close, fd)
            poller.register(fd, select.POLLIN)
            fds.add(fd)
        start = time.monotonic()
        _docker("kill", "--signal=TERM", cid)
        logs = _exit(cid, 137)
        print("watchdog termination seconds", time.monotonic() - start)
        assert logs.stdout.splitlines()[-2:] == ["received SIGTERM", "armed"]
        assert logs.stderr == ""
        # test_process_one owns the exact processes. This one needs the server and its helper.
        assert "process_watchdog_helper" in table and f"{_CLI} --no-dotenv web" in table, table
        assert {fd for fd, events in poller.poll(0) if events & select.POLLIN} == fds
