# tests/unit/cli/test_explain_command.py
"""Tests for elspeth explain command basics.

Migrated from tests/cli/test_explain_command.py.
Tests that require LandscapeDB (JSON mode, text mode with real data)
are deferred to integration tier.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.audit import NodeStateCompleted, TransformErrorRecord
from elspeth.contracts.enums import NodeStateStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from tests.unit.core.landscape.test_lineage import _make_factory, _make_outcome, _make_row_lineage, _make_token

runner = CliRunner()


@pytest.mark.parametrize("mode", ["--no-tui", "--json"])
@pytest.mark.parametrize("settings", ["", ".", "missing.yaml"])
def test_explain_refuses_non_file_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: str, mode: str) -> None:
    monkeypatch.chdir(tmp_path)
    database = tmp_path / "audit.db"
    LandscapeDB.from_url(f"sqlite:///{database}").close()
    result = runner.invoke(app, ["explain", "--database", str(database), "--run", "latest", "--settings", settings, mode])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    if mode == "--json":
        assert json.loads(result.stdout)["error"].startswith("Settings YAML error:")
    else:
        assert result.stderr.startswith("Error loading settings:")


@pytest.mark.parametrize("mode", ["--no-tui", "--json"])
@pytest.mark.parametrize("selector", [("--row", "row-1"), ("--token", "tok-1")])
def test_damaged_attempt_ends_explanation_after_successful_retry(tmp_path: Path, mode: str, selector: tuple[str, str]) -> None:
    token = _make_token()
    retry = NodeStateCompleted(
        state_id="retry",
        token_id=token.token_id,
        node_id="transform",
        step_index=1,
        attempt=1,
        claim_first_attempt=0,
        status=NodeStateStatus.COMPLETED,
        input_hash="input",
        output_hash="output",
        started_at=token.created_at,
        completed_at=token.created_at,
        duration_ms=1.0,
    )
    error = TransformErrorRecord(
        error_id="first",
        run_id="run-1",
        token_id=token.token_id,
        transform_id=retry.node_id,
        row_hash="hash",
        destination="discard",
        created_at=token.created_at,
        error_details_json='{"reason":"bogus"}',
    )
    factory = _make_factory(
        token=token,
        row_lineage=_make_row_lineage(),
        node_states=[retry],
        token_outcomes=[_make_outcome(sink_name="output")],
        transform_errors=[error],
    )
    path = tmp_path / "audit.db"
    path.touch()
    with patch.object(LandscapeDB, "from_url"), patch.object(RecorderFactory, "read_only", return_value=factory):
        result = runner.invoke(app, ["explain", "--database", str(path), "--run", "run-1", *selector, mode])
    assert result.exit_code == 1
    message = "Run run-1 has damaged attempt evidence for token tok-1."
    if mode == "--json":
        assert json.loads(result.stdout) == {"error": message}
    else:
        assert not result.stdout
        assert result.stderr.strip() == f"Error: {message}"


class TestExplainCommandBasics:
    """Basic CLI tests for explain command."""

    def test_explain_requires_run_id(self) -> None:
        """explain requires --run option and exits with specific error."""
        result = runner.invoke(app, ["explain"])
        # Typer exits with code 2 for missing required options
        assert result.exit_code == 2, f"Expected exit code 2 for missing --run, got {result.exit_code}"
        # Error message should mention the missing option (output includes stderr)
        output = result.output.lower()
        assert "missing option" in output or "--run" in output, f"Expected error about missing --run option, got: {output}"
