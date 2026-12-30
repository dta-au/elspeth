"""CLI runs whose second source, ``llm``, meets a provider error.

By then the first source's rows are processed, and ``elspeth resume`` refuses a
run whose source did not finish. A passing error must not cost that work.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from elspeth.cli import app

_COMPLETION = {
    "id": "local-1",
    "model": "local/model",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "A short brief."}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
}


class _ScriptedProvider(ThreadingHTTPServer):
    """Local chat-completion endpoint that answers from a list of statuses, then 200.

    Status 0 closes the connection without an answer.
    """

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.statuses: list[int] = []
        self.error_code: str | None = None
        self.answered: list[int] = []


class _Handler(BaseHTTPRequestHandler):
    server: _ScriptedProvider

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        status = self.server.statuses.pop(0) if self.server.statuses else 200
        self.server.answered.append(status)
        if status == 0:
            self.close_connection = True
            return
        body = json.dumps(
            _COMPLETION if status == 200 else {"error": {"message": "busy", "code": self.server.error_code or status}}
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@pytest.fixture
def provider() -> Iterator[_ScriptedProvider]:
    server = _ScriptedProvider()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def _write_settings(tmp_path: Path, provider: _ScriptedProvider, *, max_attempts: int = 3, extra: str = "") -> Path:
    (tmp_path / "input.csv").write_text("name\nada\ngrace\n")
    settings = tmp_path / "settings.yaml"
    settings.write_text(f"""\
sources:
  people:
    plugin: csv
    on_success: output
    options:
      path: {tmp_path / "input.csv"}
      on_validation_failure: discard
      schema: {{mode: observed}}
  brief:
    plugin: llm
    on_success: output
    options:
      provider: openrouter
      api_key: local-test-key
      base_url: http://127.0.0.1:{provider.server_address[1]}/v1
      model: local/model
      prompt_template: Write a brief.
      response_field: brief
      on_validation_failure: discard
      schema: {{mode: observed}}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {tmp_path / "out.jsonl"}
      format: jsonl
      schema: {{mode: observed}}
retry:
  max_attempts: {max_attempts}
  initial_delay_seconds: 0.1
  max_delay_seconds: 0.1
  exponential_base: 2.0
landscape:
  url: sqlite:///{tmp_path / "audit.db"}
payload_store:
  base_path: {tmp_path / "payloads"}
{extra}""")
    return settings


def _query(tmp_path: Path, sql: str) -> list[tuple[object, ...]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        with engine.connect() as connection:
            return [tuple(row) for row in connection.execute(text(sql))]
    finally:
        engine.dispose()


def _calls(tmp_path: Path) -> list[tuple[object, ...]]:
    """The provider calls of the run, in the order in which they were recorded."""
    return _query(
        tmp_path,
        "select o.operation_type, c.status from calls c join operations o on o.operation_id = c.operation_id "
        "where c.call_type = 'llm' order by c.operation_id, c.call_index",
    )


@pytest.mark.parametrize(
    ("status", "code"),
    [(429, None), (503, None), (0, None), (429, "insufficient_quota")],
    ids=["rate-limit", "server-error", "connection", "credit"],
)
def test_a_passing_provider_error_is_retried(tmp_path: Path, provider: _ScriptedProvider, status: int, code: str | None) -> None:
    settings = _write_settings(tmp_path, provider)
    provider.statuses = [status]
    provider.error_code = code

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    assert provider.answered == [status, 200]
    rows = [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()]
    assert [row["name"] for row in rows if "name" in row] == ["ada", "grace"]
    assert [row["brief"] for row in rows if "brief" in row] == ["A short brief."]
    assert _calls(tmp_path) == [("source_load", "error"), ("source_load", "success")]


def test_retries_stop_at_the_configured_attempts(tmp_path: Path, provider: _ScriptedProvider) -> None:
    settings = _write_settings(tmp_path, provider, max_attempts=2)
    provider.statuses = [429] * 5

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code != 0
    assert "Max retries (2) exceeded: Rate limited (HTTP 429)" in result.output
    assert provider.answered == [429, 429]
    assert _calls(tmp_path) == [("source_load", "error"), ("source_load", "error")]


@pytest.mark.parametrize(("status", "code"), [(429, "insufficient_quota"), (402, None)])
def test_a_source_with_no_credit_uses_only_its_configured_attempts(
    tmp_path: Path, provider: _ScriptedProvider, status: int, code: str | None
) -> None:
    settings = _write_settings(tmp_path, provider, max_attempts=2)
    provider.statuses = [status, status]
    provider.error_code = code
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code != 0
    assert provider.answered == [status, status]
    assert _calls(tmp_path) == [("source_load", "error"), ("source_load", "error")]


def test_a_permanent_provider_error_is_not_retried(tmp_path: Path, provider: _ScriptedProvider) -> None:
    settings = _write_settings(tmp_path, provider)
    provider.statuses = [401]

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code != 0
    assert provider.answered == [401]


def test_a_retry_waits_on_the_configured_rate_limit(tmp_path: Path, provider: _ScriptedProvider) -> None:
    """One request a minute and a short wait cap: the retry is refused before it is sent."""
    settings = _write_settings(
        tmp_path,
        provider,
        extra="rate_limit:\n  services:\n    openrouter: {requests_per_minute: 1, limiter_wait_seconds: 0.2}\n",
    )
    provider.statuses = [429]

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code != 0
    assert "Rate-limiter wait exceeded 0.2s for openrouter" in result.output
    assert provider.answered == [429]
