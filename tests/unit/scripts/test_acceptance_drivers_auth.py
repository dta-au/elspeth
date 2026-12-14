"""The remote acceptance drivers refuse a missing workload role and judge the run's terminal status.

Both drivers talk to an operator-owned instance and never grant roles. The Python driver is exercised through
``main`` with a fake ``requests.Session``; the shell driver's functions run in real bash with a fake ``curl``
first on PATH, as the deployment driver tests do. Nothing touches the network.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from scripts import acceptance_battery

BASE = "https://acceptance.example.test"
DRIVER = Path(__file__).resolve().parents[3] / "deploy/azure-container-apps/scripts/acceptance.sh"


# The body the instance sends with a 403 when the account lacks the deployment "user" role.
ROLE_REQUIRED = {
    "detail": {
        "error_type": "user_role_required",
        "detail": "A live deployment-wide user role is required for pipeline authoring and execution",
    }
}
ADMISSION_REFUSED = {"detail": {"error_type": "composer_admission_refused", "detail": "refused"}}


def refused_line(method: str, path: str) -> str:
    return (
        f'REFUSED: HTTP 403 at {method} {path}: this account lacks the deployment "user" role; '
        "an administrator must grant it before the battery can create sessions"
    )


class FakeResponse:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self) -> Any:
        return self._body


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Routes (method, path) to (status, body); records every request."""
    fake = SimpleNamespace(routes={}, calls=[])

    class FakeSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def request(self, method: str, url: str, timeout: int | None = None, **kwargs: Any) -> FakeResponse:
            assert url.startswith(BASE), url
            path = url.removeprefix(BASE)
            fake.calls.append((method, path))
            status, body = fake.routes[(method, path)]
            return FakeResponse(status, body)

        def post(self, url: str, timeout: int | None = None, **kwargs: Any) -> FakeResponse:
            return self.request("POST", url, timeout=timeout, **kwargs)

    monkeypatch.setattr(requests, "Session", FakeSession)
    return fake


def battery(tmp_path: Path, *argv: str) -> int:
    return acceptance_battery.main(["--base", BASE, "--state-dir", str(tmp_path / "state"), *argv])


def test_a_403_from_the_api_is_refused_naming_the_user_role(
    tmp_path: Path, http: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    http.routes[("POST", "/api/sessions")] = (403, ROLE_REQUIRED)
    assert battery(tmp_path, "api", "POST", "/api/sessions") == 1
    assert refused_line("POST", "/api/sessions") in capsys.readouterr().err.splitlines()


@pytest.mark.parametrize(
    "body,named",
    [(ADMISSION_REFUSED, "composer_admission_refused"), ({"detail": "Forbidden"}, "forbidden")],
)
def test_any_other_403_is_refused_without_naming_the_user_role(
    tmp_path: Path, http: SimpleNamespace, capsys: pytest.CaptureFixture[str], body: dict, named: str
) -> None:
    http.routes[("POST", "/api/sessions")] = (403, body)
    assert battery(tmp_path, "api", "POST", "/api/sessions") == 1
    err = capsys.readouterr().err.splitlines()
    assert f"REFUSED: HTTP 403 at POST /api/sessions: {named}" in err
    assert refused_line("POST", "/api/sessions") not in err


@pytest.mark.parametrize("refusing", ["register", "login", "me"])
def test_ensure_account_refuses_a_403(tmp_path: Path, http: SimpleNamespace, capsys: pytest.CaptureFixture[str], refusing: str) -> None:
    if refusing == "me":
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / "credentials.json").write_text(json.dumps({"access_token": secrets.token_hex(8)}))
        http.routes[("GET", "/api/auth/me")] = (403, ROLE_REQUIRED)
        expected = refused_line("GET", "/api/auth/me")
    else:
        register = (403, ROLE_REQUIRED) if refusing == "register" else (200, {"status": "pending"})
        http.routes[("POST", "/api/auth/register")] = register
        http.routes[("POST", "/api/auth/login")] = (403, ROLE_REQUIRED)
        expected = refused_line("POST", f"/api/auth/{refusing}")
    assert battery(tmp_path, "ensure-account") == 1
    assert expected in capsys.readouterr().err.splitlines()


def run_graph(tmp_path: Path, http: SimpleNamespace, run_status: str, *flags: str, poll_status: int = 200) -> int:
    http.routes.update(
        {
            ("POST", "/api/sessions/session-1/validate"): (200, {"is_valid": True}),
            ("POST", "/api/sessions/session-1/execute"): (202, {"run_id": "run-1"}),
            ("GET", "/api/runs/run-1"): (poll_status, {"status": run_status} if poll_status == 200 else {"detail": "error"}),
            ("GET", "/api/runs/run-1/diagnostics"): (200, {}),
            ("GET", "/api/runs/run-1/outputs"): (200, {}),
        }
    )
    rc = battery(tmp_path, "run-graph", "session-1", "g01", *flags)
    # The evidence is archived whatever the verdict.
    assert ("GET", "/api/runs/run-1/diagnostics") in http.calls
    assert ("GET", "/api/runs/run-1/outputs") in http.calls
    return rc


def test_run_graph_exits_0_on_completed(tmp_path: Path, http: SimpleNamespace) -> None:
    assert run_graph(tmp_path, http, "completed") == 0


def test_run_graph_exits_1_on_failed(tmp_path: Path, http: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_graph(tmp_path, http, "failed") == 1
    assert "RUN run-1 -> failed (expected completed)" in capsys.readouterr().out.splitlines()


def test_run_graph_exits_0_only_on_the_expected_status(tmp_path: Path, http: SimpleNamespace) -> None:
    assert run_graph(tmp_path, http, "completed_with_failures", "--expect-status", "completed_with_failures") == 0
    assert run_graph(tmp_path / "default", http, "completed_with_failures") == 1


def test_run_graph_exits_3_when_the_run_outlives_its_budget(
    tmp_path: Path, http: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The deadline is set at 0 s; the first check (0 s) polls once; every later check is past the 1 s budget.
    clock = iter([0.0, 0.0] + [100.0] * 20)
    sleeps: list[float] = []
    monkeypatch.setattr(acceptance_battery, "time", SimpleNamespace(time=lambda: next(clock), sleep=sleeps.append))
    assert run_graph(tmp_path, http, "running", "--budget", "1") == 3
    assert "TIMEOUT: run run-1 still running after 1 s" in capsys.readouterr().out.splitlines()
    assert http.calls.count(("GET", "/api/runs/run-1")) == 1
    assert sleeps == [12]


@pytest.mark.parametrize("poll_status", [401, 404, 500])
def test_run_graph_exits_1_when_the_status_poll_fails(
    tmp_path: Path, http: SimpleNamespace, capsys: pytest.CaptureFixture[str], poll_status: int
) -> None:
    assert run_graph(tmp_path, http, "running", poll_status=poll_status) == 1
    out = capsys.readouterr().out.splitlines()
    assert f"RUN POLL FAILED: HTTP {poll_status} for run run-1" in out
    assert not any(line.startswith("TIMEOUT:") for line in out)
    assert http.calls.count(("GET", "/api/runs/run-1")) == 1


FAKE_CURL = r"""
import json
import os
import pathlib
import sys

args = sys.argv[1:]
url = args[-1]
statuses = json.loads(os.environ["FAKE_HTTP_STATUSES"])
status = next(value for suffix, value in statuses.items() if url.endswith(suffix))
pathlib.Path(args[args.index("--output") + 1]).write_text(os.environ["FAKE_HTTP_BODY"])
with open(os.environ["CURL_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
if "--write-out" in args:
    print(status)
# curl --fail-with-body prints the --write-out status and exits 22 on an HTTP error.
sys.exit(22 if int(status) >= 400 and "--fail-with-body" in args else 0)
"""


def shell(
    tmp_path: Path, statuses: dict[str, str], script: str, *args: str, body: str = '{"detail": "fake"}'
) -> tuple[subprocess.CompletedProcess[str], list]:
    """Run the driver's functions (every line but its final ``main "$@"``) in real bash with a fake curl answering ``body``."""
    lines = DRIVER.read_text(encoding="utf-8").rstrip("\n").splitlines()
    assert lines[-1] == 'main "$@"'
    functions = tmp_path / "functions.sh"
    functions.write_text("\n".join(lines[:-1]) + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f"#!{sys.executable}\n{FAKE_CURL}")
    curl.chmod(0o700)
    log = tmp_path / "curl.jsonl"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_HTTP_STATUSES": json.dumps(statuses),
        "FAKE_HTTP_BODY": body,
        "CURL_LOG": str(log),
        "ELSPETH_ACCEPTANCE_BEARER_TOKEN": secrets.token_hex(16),
        "PREPARATION_ORIGIN": BASE,
        "APP_DOMAIN": "acceptance.example.test",
    }
    result = subprocess.run(
        ["/bin/bash", "-c", f'source "$1"; shift; {script} "$@"', "_", str(functions), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return result, calls


def api_post(
    tmp_path: Path, status: str, *expected: str, answer: str = '{"detail": "fake"}'
) -> tuple[subprocess.CompletedProcess[str], list]:
    body = tmp_path / "body.json"
    body.write_text("{}\n")
    return shell(
        tmp_path,
        {"/api/sessions": status},
        "api_post",
        "/api/sessions",
        str(body),
        str(tmp_path / "out.json"),
        *expected,
        body=answer,
    )


@pytest.mark.parametrize("expected", [[], ["201"]])
def test_api_post_refuses_a_403_as_user_role_missing(tmp_path: Path, expected: list[str]) -> None:
    result, calls = api_post(tmp_path, "403", *expected, answer=json.dumps(ROLE_REQUIRED))
    assert len(calls) == 1
    assert result.returncode == 1
    assert "user_role_missing" in result.stderr.splitlines()
    assert "http_forbidden" not in result.stderr.splitlines()


@pytest.mark.parametrize("answer", [json.dumps(ADMISSION_REFUSED), '{"detail": "Forbidden"}', "<html>forbidden</html>"])
@pytest.mark.parametrize("expected", [[], ["201"]])
def test_api_post_refuses_any_other_403_as_http_forbidden(tmp_path: Path, expected: list[str], answer: str) -> None:
    result, calls = api_post(tmp_path, "403", *expected, answer=answer)
    assert len(calls) == 1
    assert result.returncode == 1
    assert "http_forbidden" in result.stderr.splitlines()
    assert "user_role_missing" not in result.stderr.splitlines()


def test_api_post_fails_on_an_http_error_with_no_expected_status(tmp_path: Path) -> None:
    result, calls = api_post(tmp_path, "500")
    assert len(calls) == 1
    assert result.returncode != 0
    assert "http_request_failed" in result.stderr.splitlines()


def test_api_post_accepts_a_201_with_no_expected_status(tmp_path: Path) -> None:
    result, calls = api_post(tmp_path, "201")
    assert len(calls) == 1
    assert result.returncode == 0, result.stderr
    assert "user_role_missing" not in result.stderr


def test_prepare_auth_fails_a_403_at_login_as_an_http_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Login never answers 403, so one there is an ordinary HTTP failure, even with a role-shaped body."""
    monkeypatch.delenv("ELSPETH_ACCEPTANCE_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("ELSPETH_ACCEPTANCE_USERNAME", "acceptance-" + secrets.token_hex(4))
    monkeypatch.setenv("ELSPETH_ACCEPTANCE_PASSWORD", secrets.token_urlsafe(16))
    statuses = {"/api/auth/register": "409", "/api/auth/login": "403"}
    result, calls = shell(tmp_path, statuses, "unset ELSPETH_ACCEPTANCE_BEARER_TOKEN; prepare_auth", body=json.dumps(ROLE_REQUIRED))
    assert [call[-1].rsplit("/", 1)[-1] for call in calls] == ["register", "login"]
    # curl --fail-with-body exits 22 on the 403; prepare_auth passes that code on.
    assert result.returncode == 22
    assert "http_request_failed" in result.stderr.splitlines()
    assert "user_role_missing" not in result.stderr.splitlines()
