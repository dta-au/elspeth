"""Run admission and recovery behavior of the downloadable curl client."""

import json
import runpy
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "docs/reference/remote-desktop-api/0.8.20/pdf-workflow/replay.py"
SESSION = "/sessions/session-1"
EXECUTE = SESSION + "/execute?state_id=approved"


@pytest.fixture
def replay():
    return SimpleNamespace(**runpy.run_path(str(SCRIPT)))


def test_replay_keeps_curl_header_in_private_temp_storage(tmp_path, monkeypatch):
    working_dir = tmp_path / "client"
    working_dir.mkdir()
    monkeypatch.chdir(working_dir)
    private_root = tmp_path / "temp"
    private_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private_root))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "https://example.invalid"])
    monkeypatch.setattr("builtins.input", lambda _: "reader")
    monkeypatch.setattr("getpass.getpass", lambda: "example")
    headers = []

    def transport(cmd, *, input):
        if cmd[-1].endswith("/auth/login"):
            return b'{"access_token":"example"}\n200'
        header = Path(cmd[cmd.index("--header") + 1].removeprefix("@")).resolve()
        headers.append(header)
        assert header.is_relative_to(private_root)
        assert stat.S_IMODE(header.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(header.stat().st_mode) == 0o600
        assert header.read_text() == "Authorization: Bearer example\n"
        if cmd[-1].endswith("/auth/me"):
            return b'{"username":"different-user"}\n200'
        assert cmd[-1].endswith("/auth/logout")
        return b"\n204"

    monkeypatch.setattr(subprocess, "check_output", transport)
    with pytest.raises(RuntimeError, match="Principal mismatch"):
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert len(headers) == 2
    assert not headers[0].parent.exists()


def test_approval_supplies_the_only_executable_revision(replay, monkeypatch):
    api = create_autospec(replay.Client, instance=True, spec_set=True)
    api.request.side_effect = [
        {"events": [{"id": "card", "kind": "llm_prompt_template"}]},
        {"authored_surface": {}, "is_live_review": True, "node_id": "read_page", "anchor": "anchor"},
        {"new_state": {"id": "approved"}},
        {"state_id": "edited"},
    ]
    monkeypatch.setattr("builtins.input", lambda _: "y")
    approved = replay.review_prompt(api, SESSION)
    assert approved == "approved"
    with pytest.raises(RuntimeError, match="review"):
        replay.execute(api, SESSION, approved)
    assert api.request.call_args.args == ("GET", SESSION + "/state/head")


def test_head_change_during_fanout_confirmation_stops_the_acknowledged_launch(replay, monkeypatch):
    api = create_autospec(replay.Client, instance=True, spec_set=True)
    head = {"state_id": "approved"}
    api.request.side_effect = [
        head,
        {"id": "approved", "nodes": [{"id": "extract_pages"}, {"id": "read_page", "options": {"profile": "standard"}}]},
        {"is_valid": True, "readiness": {"execution_ready": True}, "errors": []},
        head,
        (
            428,
            {
                "detail": {
                    "error_type": "execution_fanout_ack_required",
                    "fanout_guard": {
                        "risks": [{"node_id": "read_page", "provider_calls_per_row": 1}],
                        "summary": "One call",
                        "ack_token": "confirmation",
                    },
                }
            },
        ),
        {"state_id": "edited"},
    ]
    monkeypatch.setattr("builtins.input", lambda _: "y")
    with pytest.raises(RuntimeError, match="review"):
        replay.execute(api, SESSION, "approved")
    launches = [call for call in api.request.call_args_list if call.args == ("POST", EXECUTE)]
    assert len(launches) == 1
    assert "body" not in launches[0].kwargs


@pytest.mark.parametrize(
    "reply",
    [
        subprocess.CalledProcessError(28, "curl"),
        b"gateway\n502",
        b"timeout\n504",
        b"\n408",
        b"<html>\n200",
        b"bad json\n202",
        b"\xff\n202",
        b"\n202",
        b"null\n202",
        b"[]\n202",
        b'{"run_id":""}\n202',
        b'{"run_id":"unusable"}\n202',
        b'{"run_id":123}\n202',
        b"{}\n202",
    ],
)
def test_ambiguous_admission_points_to_the_original_session_runs(replay, tmp_path, monkeypatch, reply):
    transport = create_autospec(subprocess.check_output, side_effect=[reply])
    monkeypatch.setattr(subprocess, "check_output", transport)
    with pytest.raises(RuntimeError, match=r"Unknown execution outcome.*GET /api/sessions/session-1/runs"):
        replay.Client("https://example.invalid", tmp_path).request("POST", EXECUTE, expected=(202, 428))
    transport.assert_called_once()


def test_compose_displays_the_poll_url_before_submitting(replay, tmp_path, monkeypatch, capsys):
    def transport(cmd, *, input):
        if cmd[-1].endswith("/composer/preferences"):
            return b"{}\n200"
        assert cmd[-1].endswith(SESSION + "/messages")
        operation = json.loads(input)["operation_id"]
        assert f"/api{SESSION}/operations/{operation}" in capsys.readouterr().out
        raise subprocess.CalledProcessError(28, "curl")

    monkeypatch.setattr(subprocess, "check_output", transport)
    with pytest.raises(subprocess.CalledProcessError):
        replay.compose(replay.Client("https://example.invalid", tmp_path), SESSION, "approved")


def test_confirmed_admission_returns_a_pollable_uuid(replay, tmp_path, monkeypatch):
    run_id = "67d2772e-32b7-47af-b7f2-9abf49a516ff"
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: json.dumps({"run_id": run_id}).encode() + b"\n202")
    client = replay.Client("https://example.invalid", tmp_path)
    assert client.request("POST", EXECUTE, expected=(202, 428)) == (202, {"run_id": run_id})


@pytest.mark.parametrize("method,route,status", [("GET", SESSION + "/state", 502), ("POST", EXECUTE, 403), ("POST", EXECUTE, 409)])
def test_other_requests_and_definitive_refusals_keep_the_http_status(replay, tmp_path, monkeypatch, method, route, status):
    transport = create_autospec(subprocess.check_output, return_value=f"error\n{status}".encode())
    monkeypatch.setattr(subprocess, "check_output", transport)
    with pytest.raises(RuntimeError, match=f"Unexpected HTTP {status}"):
        replay.Client("https://example.invalid", tmp_path).request(method, route, expected=202)
