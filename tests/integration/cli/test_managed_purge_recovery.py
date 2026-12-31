"""No maintenance may touch interrupted preflight data, even after replacement."""

import os
from hashlib import sha256
from pathlib import Path
from time import time
from unittest.mock import patch

from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from tests.fixtures.public_purge import enrolled_deployment
from tests.helpers.payload_writes import owner_uses


def assert_managed_purge_recovery(landscape_url: str, tmp_path: Path) -> None:
    with enrolled_deployment(landscape_url, tmp_path) as case:
        for run, contents in (("interrupted", (b"orphan", b"shared")), ("live", (b"shared",))):
            stage = RunPayloadContext.stage(case.db, root=case.binding.root, run_id=run)
            for data in contents:
                key = stage.store.store_as(data, field_name=data.decode(), critical=True)
                assert key == sha256(data).hexdigest()
                assert case.store.retrieve(key) == data
            assert not owner_uses(case.db, "RUN", run)
            if run == "interrupted":
                old = time() - 3600
                for role in stage.admission.inputs:
                    os.utime(case.binding.root / role.sha256[:2] / role.sha256, (old, old))
        with patch.object(ActivationTarget, "launch", side_effect=AssertionError("launch")):
            for mode in ("--dry-run", "--yes"):
                case.assert_unchanged("purge", "--retention-days", "1", mode)
        for data in (b"orphan", b"shared"):
            assert case.store.retrieve(sha256(data).hexdigest()) == data


def test_managed_purge_preserves_interrupted_and_live_stages(tmp_path: Path) -> None:
    assert_managed_purge_recovery(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path)
