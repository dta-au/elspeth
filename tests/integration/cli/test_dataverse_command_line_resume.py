"""A run that writes to Dataverse can be resumed from the command line, and no row is sent twice."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.contracts.sink_effect_timing import record_member_call_timing
from elspeth.core.landscape import LandscapeDB
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError
from elspeth.plugins.sinks import dataverse as dataverse_sink
from tests.fixtures.landscape import expire_leader_seat
from tests.integration.cli.test_output_that_cannot_be_reached import _recorded, _settings
from tests.unit.plugins.sinks import test_dataverse_sink as dataverse

runner = CliRunner()
_ROWS = ("a", "b", "c", "d")

# The child dies hard once Dataverse has stored the row whose key is given, or
# once ELSPETH has recorded that Dataverse refused a row.
_CHILD = """
import os
import sys
from pathlib import Path

root, die_at, refused, args = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]
from tests.integration.cli.test_dataverse_command_line_resume import StoredTable
from elspeth.plugins.sinks import dataverse

dataverse.DataverseClient = lambda **_options: StoredTable(root, die_at=die_at, refuses={refused: 429})
if refused:
    from elspeth.core.landscape.execution.sink_effects import SinkEffectRepository

    record = SinkEffectRepository.mark_response_lost

    def record_and_die(*args, **options):
        record(*args, **options)
        os._exit(137)

    SinkEffectRepository.mark_response_lost = record_and_die
from elspeth.cli import app

app(args)
"""


class StoredTable(dataverse._RecoverableDataverseClient):
    """A Dataverse table kept on disk, so that it outlives the process that wrote to it.

    ``sent`` lists every PATCH that reached it, stored or refused. A PATCH
    without a result reports its HTTP status as the real client does.
    """

    def __init__(
        self,
        root: Path,
        *,
        look_up_fails_at: str = "",
        look_up_status: int = 503,
        answer_lost_at: str = "",
        refuses: dict[str, int] | None = None,
        die_at: str = "",
    ) -> None:
        super().__init__()
        self._stored, self._sent = root / "table.json", root / "sent.txt"
        if self._stored.exists():
            self.records = json.loads(self._stored.read_text())
        self._look_up_fails_at, self._answer_lost_at, self._die_at = look_up_fails_at, answer_lost_at, die_at
        self._refuses, self._look_up_status = refuses or {}, look_up_status

    def get_page(self, url: str, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None]) -> Any:
        if self._look_up_fails_at == self._key(url):
            raise DataverseClientError("no use", retryable=self._look_up_status >= 500, status_code=self._look_up_status)
        return super().get_page(url, annotations=annotations, before_send=before_send)

    def upsert(self, url: str, body: dict[str, object], *, before_send: Callable[[], None]) -> Any:
        key = self._key(url)
        with self._sent.open("a") as sent:
            sent.write(key + "\n")
        if key in self._refuses:
            record_member_call_timing(latency_ms=1.0, limiter_wait_ms=None, status_code=self._refuses[key])
            raise DataverseClientError("refused", retryable=False, status_code=self._refuses[key])
        answer = super().upsert(url, body, before_send=before_send)
        self._stored.write_text(json.dumps(self.records))
        if key == self._die_at:
            os._exit(137)
        if key == self._answer_lost_at:
            record_member_call_timing(latency_ms=1.0, limiter_wait_ms=None)
            raise DataverseClientError("Request timed out", retryable=True)
        return answer

    def close(self) -> None:
        """Nothing to release."""


def _dataverse_settings(root: Path) -> Path:
    options = {
        "environment_url": dataverse._ENV_URL,
        "auth": {"method": "managed_identity"},
        "entity": "contacts",
        "alternate_key": "emailaddress1",
        "field_mapping": {"email": "emailaddress1", "name": "fullname"},
        "schema": {"mode": "observed"},
    }
    return _settings(root, {"plugin": "dataverse", "options": options}, rows=_ROWS)


def _sent(root: Path) -> list[str]:
    path = root / "sent.txt"
    return path.read_text().splitlines() if path.exists() else []


def _command(monkeypatch: pytest.MonkeyPatch, root: Path, settings: Path, *, resume: bool, **behaviour: Any) -> tuple[int, str]:
    """One command against the table; afterwards the leases its worker held are lapsed, so that no test waits for them."""
    monkeypatch.setattr(dataverse_sink, "DataverseClient", lambda **_options: StoredTable(root, **behaviour))
    args = ["resume", _recorded(root)[0]] if resume else ["run"]
    result = runner.invoke(app, [*args, "--settings", str(settings), "--execute"])
    _recorded(root, lapse_leases=True)
    return result.exit_code, result.output


def _assert_finished(root: Path) -> None:
    assert _recorded(root)[1:] == ("completed", ["default_flow"] * len(_ROWS))
    assert json.loads((root / "table.json").read_text()) == {key: {"emailaddress1": key, "fullname": key.upper()} for key in _ROWS}


@pytest.mark.parametrize("missing", ["a", "c"], ids=["first_lookup", "after_two_rows"])
def test_an_outage_at_a_lookup_is_resumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """Also when the first resume meets the same outage."""
    settings = _dataverse_settings(tmp_path)
    before = list(_ROWS[: _ROWS.index(missing)])
    for resume in (False, True):
        code, output = _command(monkeypatch, tmp_path, settings, resume=resume, look_up_fails_at=missing)
        assert (code, _recorded(tmp_path)[1:]) == (1, ("failed", [])), output
        assert "The output (dataverse) could not be reached to check what it already holds (DataverseClientError)." in output
        assert _sent(tmp_path) == before

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == list(_ROWS)
    _assert_finished(tmp_path)


def test_a_first_lookup_answered_400_is_resumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _dataverse_settings(tmp_path)
    for resume in (False, True):
        code, output = _command(monkeypatch, tmp_path, settings, resume=resume, look_up_fails_at="b", look_up_status=400)
        assert (code, _recorded(tmp_path)[1:], _sent(tmp_path)) == (1, ("failed", []), ["a"]), output
        assert "answered HTTP 400; check the key and column names (DataverseClientError)." in output

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == list(_ROWS)
    _assert_finished(tmp_path)


def test_a_stored_row_whose_answer_was_lost_is_not_sent_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _dataverse_settings(tmp_path)
    code, output = _command(monkeypatch, tmp_path, settings, resume=False, answer_lost_at="b")
    assert (code, _recorded(tmp_path)[1], _sent(tmp_path)) == (4, "failed", ["a", "b"]), output

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == list(_ROWS)
    _assert_finished(tmp_path)


@pytest.mark.parametrize("status", [400, 401, 403, 429, 503])
def test_a_row_that_was_refused_is_sent_once_more(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """The refusal stores nothing. The resume looks first, finds no record and sends the row."""
    settings = _dataverse_settings(tmp_path)
    code, output = _command(monkeypatch, tmp_path, settings, resume=False, refuses={"b": status})
    assert (code, _recorded(tmp_path)[1:], _sent(tmp_path)) == (4, ("failed", []), ["a", "b"]), output
    assert "b" not in json.loads((tmp_path / "table.json").read_text())

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == ["a", "b", "b", "c", "d"]
    _assert_finished(tmp_path)


def _killed_run(root: Path, settings: Path, *, die_at: str = "", refused: str = "") -> None:
    child = root / "child.py"
    child.write_text(_CHILD)
    roots = [Path(elspeth.__file__).resolve().parents[1], Path(__file__).resolve().parents[3]]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, roots)), "PYTHONDONTWRITEBYTECODE": "1"}
    command = [sys.executable, str(child), str(root), die_at, refused, "run", "--settings", str(settings), "--execute"]
    died = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, check=False)
    assert (died.returncode, _sent(root)) == (137, ["a", "b"]), died.stderr
    run_id, _status, _ends = _recorded(root, lapse_leases=True)
    with closing(LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)) as db:
        expire_leader_seat(db, run_id)


def test_a_process_that_died_between_rows_is_resumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``b`` was stored when the process died, so its answer was never recorded."""
    settings = _dataverse_settings(tmp_path)
    _killed_run(tmp_path, settings, die_at="b")

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == list(_ROWS)
    _assert_finished(tmp_path)


_KEPT = {"emailaddress1": "b", "fullname": "earlier"}


@pytest.mark.parametrize("status", [400, 401, 429])
def test_a_refused_update_of_an_existing_record_is_sent_once_more(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """The record differs from the row, and the recorded refusal shows that the update did not happen."""
    settings = _dataverse_settings(tmp_path)
    (tmp_path / "table.json").write_text(json.dumps({"b": _KEPT}))
    code, output = _command(monkeypatch, tmp_path, settings, resume=False, refuses={"b": status})
    assert (code, _sent(tmp_path)) == (4, ["a", "b"]), output
    assert json.loads((tmp_path / "table.json").read_text())["b"] == _KEPT

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == ["a", "b", "b", "c", "d"]
    _assert_finished(tmp_path)


def test_a_process_that_died_after_a_recorded_refusal_is_resumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _dataverse_settings(tmp_path)
    (tmp_path / "table.json").write_text(json.dumps({"b": _KEPT}))
    _killed_run(tmp_path, settings, refused="b")
    assert json.loads((tmp_path / "table.json").read_text())["b"] == _KEPT

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == ["a", "b", "b", "c", "d"]
    _assert_finished(tmp_path)


def test_a_server_error_at_an_existing_record_stays_undecided(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The update may have been applied and changed again by another user, so the row is not sent again."""
    settings = _dataverse_settings(tmp_path)
    (tmp_path / "table.json").write_text(json.dumps({"b": _KEPT}))
    code, output = _command(monkeypatch, tmp_path, settings, resume=False, refuses={"b": 503})
    assert (code, _sent(tmp_path)) == (4, ["a", "b"]), output

    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert (code, _sent(tmp_path)) == (4, list(_ROWS)), output
    assert "SinkEffectUnknownError" in output
    assert "start a new run" not in " ".join(output.split())
    assert "person must check" in " ".join(output.split())
    assert json.loads((tmp_path / "table.json").read_text())["b"] == _KEPT
