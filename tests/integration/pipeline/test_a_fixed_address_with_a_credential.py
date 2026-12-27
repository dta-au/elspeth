"""The fixed web address of a step is recorded in the form in which the step records its request."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import respx
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape.schema import nodes_table, runs_table
from tests.helpers.credential_search import files_holding
from tests.integration.cli.test_resume_output_content import _NOTHING_PUBLISHED, _cut_run, _start_directory
from tests.integration.pipeline.test_replay_failed_rows import (
    _BLOB_FETCH,
    _HTML,
    _IP,
    _WEB_SCRAPE,
    Names,
    _dns,
    _Pipeline,
)

_NAMES: Names = {"found.example": _IP}
_CREDENTIAL = "only-in-the-settings-Zq7"
_PAGE = "https://found.example/people?group=staff"
# More fields and characters than the record of a request keeps.
_LONG = "".join(f"&id{index}={index}" for index in range(600))
_PLUGINS = pytest.mark.parametrize(("plugin", "options"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])


@pytest.fixture(autouse=True)
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[respx.MockRouter]:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=r".*").respond(200, text="<p>text</p>", headers=_HTML)
        yield router


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, object], url: str) -> _Pipeline:
    fixed = {name: value for name, value in options.items() if name != "url_field"} | {"url": url}
    return _Pipeline(tmp_path, plugin, fixed, [{"id": 1}])


@_PLUGINS
@pytest.mark.parametrize("credential", ["api_key={}", "sv=1&sig={}"], ids=["key", "signature"])
def test_the_records_hold_the_address_and_not_its_credential(
    tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, object], credential: str
) -> None:
    pipeline = _pipeline(tmp_path, plugin, options, f"{_PAGE}&{credential.format(_CREDENTIAL)}")

    pipeline.live(_NAMES)

    assert pipeline.live_exit_code == 0
    assert _CREDENTIAL in str(server.calls.last.request.url)
    assert files_holding(tmp_path, _CREDENTIAL) == {"settings.yaml"}
    with pipeline.database() as db, db.engine.connect() as connection:
        settings = json.loads(connection.execute(select(runs_table.c.settings_json)).scalar_one())
        node = json.loads(connection.execute(select(nodes_table.c.config_json).where(nodes_table.c.plugin_name == plugin)).scalar_one())
    (row,) = json.loads(pipeline.artifacts[0].read_text())
    assert row["fetch_url_final"].startswith(_PAGE)
    assert settings["transforms"][0]["options"]["url"] == node["url"] == row["fetch_url_final"]


@_PLUGINS
def test_without_a_fingerprint_key_the_run_does_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: respx.MockRouter, plugin: str, options: dict[str, object]
) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    with _dns(_NAMES):
        result = _pipeline(tmp_path, plugin, options, f"{_PAGE}&api_key={_CREDENTIAL}").invoke()

    assert result.exit_code != 0
    assert "ELSPETH_FINGERPRINT_KEY" in result.output
    assert _CREDENTIAL not in result.output
    assert len(server.calls) == 0
    assert files_holding(tmp_path, _CREDENTIAL) == {"settings.yaml"}


@_PLUGINS
@pytest.mark.parametrize("more", ["", _LONG], ids=["short", "long"])
def test_an_address_without_a_credential_needs_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, options: dict[str, object], more: str
) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    pipeline = _pipeline(tmp_path, plugin, options, _PAGE + more)
    pipeline.live(_NAMES)
    assert pipeline.live_exit_code == 0


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<p>text</p>")

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def host() -> Iterator[str]:
    """A real server, because the run that is cut is another process."""
    with HTTPServer(("127.0.0.1", 0), _Page) as listener:
        thread = threading.Thread(target=listener.serve_forever)
        thread.start()
        yield f"http://127.0.0.1:{listener.server_port}"
        listener.shutdown()
        thread.join()


def test_a_resume_notices_another_value_in_a_long_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    root = tmp_path / "run"
    settings = _start_directory(root, "jsonl", "write", None, None)
    config = yaml.safe_load(settings.read_text())
    step = config["transforms"][0]
    step["plugin"] = "blob_fetch"
    step["options"] = {key: value for key, value in _BLOB_FETCH.items() if key != "url_field"}
    step["options"] |= {"schema": {"mode": "observed"}, "url": f"{host}/people?group=staff{_LONG}"}
    step["options"]["http"] = {"abuse_contact": "audit@example.org", "fetch_reason": "Resume test", "allowed_hosts": ["127.0.0.1/32"]}
    settings.write_text(yaml.safe_dump(config))
    run_id = _cut_run(root, settings, _NOTHING_PUBLISHED)

    def resume(url: str) -> tuple[int, str]:
        step["options"]["url"] = url
        settings.write_text(yaml.safe_dump(config))
        result = CliRunner().invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
        return result.exit_code, " ".join(result.output.split())

    started = step["options"]["url"]
    code, output = resume(started.replace("id599=599", "id599=598"))
    assert (code, "configuration changed" in output) == (1, True), output
    code, output = resume(started)
    assert code == 0, output
