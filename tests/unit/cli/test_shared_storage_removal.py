"""On shared network storage neither managed command removes a payload file. Each stops, says why and changes nothing."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import ReproducibilityGrade
from tests.fixtures.public_purge import enrolled_deployment, tree_listing
from tests.unit.cli.test_reconcile_payloads_command import _rows

runner = CliRunner()
_EXPIRED = b"recorded by a run older than the retention period"
_LEFT = b"written by a run that stopped before recording it"


@pytest.mark.parametrize(
    "command",
    [
        ("purge", "--yes"),
        ("purge", "--dry-run"),
        ("reconcile-payloads",),
        ("reconcile-payloads", "--delete", "--yes"),
    ],
    ids=["purge", "purge preview", "reconcile report", "reconcile removal"],
)
def test_a_store_on_a_network_mount_is_refused_and_keeps_every_file(tmp_path: Path, command: tuple[str, ...]) -> None:
    with ExitStack() as clients:
        case = clients.enter_context(enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path))
        case.published_run("old", _EXPIRED, grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=400)
        left = hashlib.sha256(_LEFT).hexdigest()
        leftover = case.binding.root / left[:2] / left
        leftover.parent.mkdir(mode=0o700, exist_ok=True)
        leftover.write_bytes(_LEFT)
        config = yaml.safe_load(case.settings.read_text())
        config["payload_store"]["shared"] = True
        case.settings.write_text(yaml.safe_dump(config))
        clients.close()
        files, rows = tree_listing(case.binding.root), _rows(case)
        names = {Path(name).name for name in files}
        assert hashlib.sha256(_EXPIRED).hexdigest() in names and left in names
        with (
            patch("elspeth.cli.payload_policy", side_effect=AssertionError("storage classification")) as classification,
            patch("elspeth.core.payload_ledger.activation._require_local_mount", side_effect=AssertionError("mount inspection")) as mount,
        ):
            result = runner.invoke(app, ["--managed", command[0], "--settings", str(case.settings), *command[1:]], env=case.env)
        classification.assert_not_called()
        mount.assert_not_called()
        assert result.stdout == ""
        assert result.exit_code == 2 and isinstance(result.exception, SystemExit), (result.output, result.exception)
        assert result.stderr == "Payload cleanup is unavailable in this build, so no files were removed.\n"
        assert tree_listing(case.binding.root) == files
        assert _rows(case) == rows
