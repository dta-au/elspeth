"""Run admission and recovery behavior of the downloadable curl client."""

import runpy
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "docs/reference/remote-desktop-api/0.8.20/pdf-workflow/replay.py"
SESSION = "/sessions/session-1"
EXECUTE = SESSION + "/execute?state_id=approved"


@pytest.fixture
def replay():
    return SimpleNamespace(**runpy.run_path(str(SCRIPT)))


def test_approval_supplies_the_only_executable_revision(replay, monkeypatch):
    api = Mock()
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
    api = Mock()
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
        b"{}\n202",
    ],
)
def test_ambiguous_admission_points_to_the_original_session_runs(replay, tmp_path, monkeypatch, reply):
    transport = Mock(side_effect=reply) if isinstance(reply, Exception) else Mock(return_value=reply)
    monkeypatch.setattr(subprocess, "check_output", transport)
    with pytest.raises(RuntimeError, match=r"Unknown execution outcome.*GET /api/sessions/session-1/runs"):
        replay.Client("https://example.invalid", tmp_path).request("POST", EXECUTE, expected=(202, 428))
    transport.assert_called_once()


@pytest.mark.parametrize("method,route,status", [("GET", SESSION + "/state", 502), ("POST", EXECUTE, 403), ("POST", EXECUTE, 409)])
def test_other_requests_and_definitive_refusals_keep_the_http_status(replay, tmp_path, monkeypatch, method, route, status):
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value=f"error\n{status}".encode()))
    with pytest.raises(RuntimeError, match=f"Unexpected HTTP {status}"):
        replay.Client("https://example.invalid", tmp_path).request(method, route, expected=202)
