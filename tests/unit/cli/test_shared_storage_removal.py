"""On shared network storage neither managed command removes a payload file. Each stops, says why and changes nothing."""

from __future__ import annotations

import hashlib
import os
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import ReproducibilityGrade
from elspeth.core.payload_ledger import effects
from tests.fixtures.public_purge import enrolled_deployment
from tests.unit.cli.test_purge_command import tree_listing
from tests.unit.cli.test_reconcile_payloads_command import _plain, _rows

runner = CliRunner()
_EXPIRED = b"recorded by a run older than the retention period"
_LEFT = b"written by a run that stopped before recording it"
_NEEDS_LOCAL = "A managed store needs local ext4, XFS or Btrfs storage. The mount that was checked is nfs4"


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
@pytest.mark.parametrize("only_the_payload_folder", [False, True], ids=["whole deployment", "payload folder only"])
def test_a_store_on_a_network_mount_is_refused_and_keeps_every_file(
    tmp_path: Path, command: tuple[str, ...], only_the_payload_folder: bool
) -> None:
    with ExitStack() as clients:
        case = clients.enter_context(enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path))
        case.published_run("old", _EXPIRED, grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=400)
        left = hashlib.sha256(_LEFT).hexdigest()
        leftover = case.binding.root / left[:2] / left
        leftover.parent.mkdir(mode=0o700, exist_ok=True)
        leftover.write_bytes(_LEFT)
        clients.close()
        files, rows = tree_listing(case.binding.root), _rows(case)
        names = {Path(name).name for name in files}
        assert hashlib.sha256(_EXPIRED).hexdigest() in names and left in names
        observe = effects._observe_mount
        payload_folder = os.stat(case.binding.root).st_ino

        def network_mount(root_fd: int) -> effects.MountObservation:
            # Either every folder of the deployment is on the network mount, or the payload folder alone.
            if only_the_payload_folder and os.fstat(root_fd).st_ino != payload_folder:
                return observe(root_fd)
            return replace(observe(root_fd), filesystem="nfs4")

        with patch.object(effects, "_observe_mount", network_mount):
            result = runner.invoke(app, ["--managed", command[0], "--settings", str(case.settings), *command[1:]], env=case.env)
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
        assert _NEEDS_LOCAL in _plain(result.output), result.output
        assert tree_listing(case.binding.root) == files
        assert _rows(case) == rows
