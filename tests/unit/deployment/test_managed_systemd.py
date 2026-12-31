"""Contract between the opt-in systemd units and the real managed launchers."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

BUNDLE = Path(__file__).resolve().parents[3] / "deploy/linux-systemd"
WEB = BUNDLE / "elspeth-web.service"
OVERRIDE = BUNDLE / "managed.conf"
ENROLL = BUNDLE / "elspeth-enroll.service"


def _service(*files: Path) -> dict[str, list[str]]:
    """Preserve repeated directives and their systemd empty-assignment resets."""
    directives: dict[str, list[str]] = {}
    for path in files:
        section = ""
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("["):
                section = line
            elif section == "[Service]" and line and not line.startswith("#"):
                key, value = line.split("=", 1)
                if value:
                    directives.setdefault(key, []).append(value)
                else:
                    directives[key] = []
    return directives


def test_managed_web_cannot_bootstrap_state_or_restart_itself() -> None:
    base = _service(WEB)
    assert base["ExecStartPre"] and base["StateDirectory"] and base["RestartForceExitStatus"]
    service = _service(WEB, OVERRIDE)
    for name in ("ExecStartPre", "StateDirectory", "RestartForceExitStatus"):
        assert service[name] == []
    assert service["Restart"][-1] == "no"
    assert service["User"][-1] == service["Group"][-1] == "elspeth-managed"
    assert service["RuntimeDirectory"] == ["elspeth-managed"]
    assert service["ReadWritePaths"] == ["/var/lib/elspeth-managed"]
    assert service["ProtectSystem"][-1] == "strict"
    assert "WEB_CONCURRENCY=1" in service["Environment"]


@pytest.mark.parametrize("enrolling", [False, True])
def test_installed_commands_refuse_unconfigured_deployment_before_storage(enrolling: bool, tmp_path: Path) -> None:
    service = _service(ENROLL) if enrolling else _service(WEB, OVERRIDE)
    assert service["EnvironmentFile"] == ["/etc/elspeth/managed-web.env", "/etc/elspeth/activation.env"]
    assert service["UMask"][-1] == "0077"
    (command,) = service["ExecStart"]
    executable, *args = shlex.split(command)
    if enrolling:
        assert service["Type"] == ["oneshot"]
        assert service["User"] == ["elspeth-enroll"]
        assert service["Group"] == ["elspeth-managed"]
        assert service["ReadWritePaths"] == ["/var/lib/elspeth-managed /var/lib/elspeth-control"]
        assert executable == "/opt/elspeth/.venv/bin/python"
        assert args == ["-m", "elspeth.web.enroll"]
    else:
        assert executable == "/opt/elspeth/.venv/bin/elspeth"
        assert args[:2] == ["--managed", "web"]
        assert "--no-reload" in args and "--reload" not in args
        args = ["-m", "elspeth.cli", *args]

    env = {key: value for key, value in os.environ.items() if not key.startswith(("ELSPETH_", "WEB_CONCURRENCY"))}
    for file in ("elspeth-web.env.example", "activation.env.example"):
        for line in (BUNDLE / file).read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                env[key] = value
    assert env["ELSPETH_ACTIVATION_DEPLOYMENT"] == ""
    assert env["ELSPETH_ACTIVATION_GENERATION"] == "1"
    assert env["WEB_CONCURRENCY"] == "1"
    assert env["ELSPETH_WEB__DEPLOYMENT_TARGET"] == "linux-systemd"
    assert env["ELSPETH_WEB__DEPLOYMENT_STATE_MODE"] == "sqlite-single"
    assert env["ELSPETH_ACTIVATION_RECORD"] == "/var/lib/elspeth-control/activation.json"
    assert env["ELSPETH_WEB__DATA_DIR"] == "/var/lib/elspeth-managed/data"
    assert env["ELSPETH_WEB__PAYLOAD_STORE_PATH"] == "/var/lib/elspeth-managed/payloads"
    env["ELSPETH_ACTIVATION_RECORD"] = str(tmp_path / "activation.json")
    env["ELSPETH_WEB__DATA_DIR"] = str(tmp_path / "data")
    env["ELSPETH_WEB__PAYLOAD_STORE_PATH"] = str(tmp_path / "payloads")
    result = subprocess.run([sys.executable, *args], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 1, result.stderr
    assert "ActivationError" in result.stderr
    assert list(tmp_path.iterdir()) == []
