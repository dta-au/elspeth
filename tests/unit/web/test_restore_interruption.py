"""A Web installation stays offline across each component replacement."""

from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget, BackupSet, _Role, component_digest
from elspeth.web.config import WebSettings, settings_from_env
from elspeth.web.enroll import enroll
from elspeth.web.local_store_admission import admit_local_stores
from tests.fixtures.payload_restore import _preserve_sidecars
from tests.unit.web import test_enroll

profile = test_enroll.settings
deployment = test_enroll.target


def test_web_restore_interrupted_after_each_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: WebSettings, deployment: ActivationTarget
) -> None:
    enroll(profile, deployment)
    outgoing = deployment.require_active()
    successor = replace(deployment, generation=deployment.generation + 1)
    source = tmp_path / "backup"
    control = tmp_path / "backup-control"
    control.mkdir()
    monkeypatch.setenv("ELSPETH_WEB__DATA_DIR", str(source))
    enroll(settings_from_env(), ActivationTarget(control / "record", "backup", 1))
    (source / "blobs" / "marker").write_bytes(b"incoming")
    paths: dict[_Role, str] = {
        "landscape": "runs/audit.db",
        "payloads": "payloads",
        "sessions": "sessions.db",
        "blobs": "blobs",
        "auth": "auth.db",
    }
    backup = BackupSet(
        backup_id="replacement",
        landscape=component_digest(source / paths["landscape"]),
        payloads=component_digest(source / paths["payloads"]),
        sessions=component_digest(source / paths["sessions"]),
        blobs=component_digest(source / paths["blobs"]),
        auth=component_digest(source / paths["auth"]),
    )

    for role, relative in paths.items():
        installed = profile.data_dir / relative
        incoming = source / relative
        with deployment.restore(backup):
            if installed.is_file():
                _preserve_sidecars(installed, tmp_path / f"outgoing-{role}")
            installed.rename(tmp_path / f"old-{role}")
            incoming.rename(installed)
        # The installer stopped before recording completion. No launch lock
        # remains. Only the durable external state can keep the service offline.
        for pin in (deployment, successor):
            with pytest.raises(ActivationError):
                pin.require_active()
        with pytest.raises(ActivationError):
            outgoing.require_current()
        with deployment.restore(backup) as resumed:
            with pytest.raises(ActivationError, match="Incomplete deployment restore"):
                resumed.activate()
            resumed.complete(role)

    with pytest.raises(ActivationError):
        deployment.require_active()
    with deployment.restore(backup) as final:
        assert final.activate() == successor
    with successor.launch() as active:
        active.require_web(profile.get_session_db_url(), profile.data_dir, local_auth=True)
        active.verify_existing(landscape_url=profile.get_landscape_url())
        test_enroll.check_empty_pair(profile, successor)
        admit_local_stores(profile, require_current=True)
        assert (profile.data_dir / "blobs" / "marker").read_bytes() == b"incoming"
