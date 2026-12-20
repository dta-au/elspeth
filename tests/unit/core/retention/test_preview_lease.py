"""Managed previews must stay inside their own live inspection lease."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.activation import ActivationError, BackupSet, component_digest
from elspeth.core.payload_ledger.discovery import PurgeCursor, PurgeProjection, preview_purge
from elspeth.core.retention import purge
from elspeth.core.retention.purge import PurgeManager
from tests.fixtures.retention import enrolled_landscape


@pytest.mark.parametrize("kind", ["snapshot", "expired", "other-target", "ordinary"])
def test_preview_refuses_unleased_or_mismatched_inspection_before_reading(tmp_path: Path, kind: str) -> None:
    with enrolled_landscape(tmp_path) as deployment:
        manager = PurgeManager(deployment.db, deployment.store)
        target = deployment.target
        snapshot = target.require_active()
        snapshot.require_current()
        with target.launch(inspect_only=True) as expired:
            expired.require_current()
        with target.launch() as ordinary, target.launch(inspect_only=True) as current:
            wrong = replace(current, target=replace(target, generation=target.generation + 1))
            active = {"snapshot": snapshot, "expired": expired, "other-target": wrong, "ordinary": ordinary}[kind]
            with patch.object(manager, "_admit", wraps=manager._admit) as admit, pytest.raises(ActivationError, match="inspection"):
                manager.preview(active=active, retention_days=1)
            admit.assert_not_called()
            assert not manager.preview(active=current, retention_days=1).retirements


def test_preview_excludes_restore_through_projection_and_database_close(tmp_path: Path) -> None:
    with enrolled_landscape(tmp_path) as deployment:
        target, store, url = deployment.target, deployment.store, deployment.db.connection_string
    backup = BackupSet(backup_id="original", landscape=component_digest(tmp_path / "audit.db"), payloads=component_digest(store.base_path))

    def project(db: LandscapeDB, binding: PayloadBinding, *, cutoff: datetime, cursor: PurgeCursor, limit: int) -> PurgeProjection:
        with pytest.raises(ActivationError, match="in use"), target.restore(backup):
            pytest.fail("restore overlapped inspection")
        return preview_purge(db, binding, cutoff=cutoff, cursor=cursor, limit=limit)

    with target.launch(inspect_only=True) as active:
        with LandscapeDB.from_url(url, create_tables=False, read_only=True) as db:
            manager = PurgeManager(db, store)
            with patch.object(purge, "preview_purge", wraps=project) as preview:
                assert not manager.preview(active=active, retention_days=1).retirements
                preview.assert_called_once()
        with pytest.raises(ActivationError, match="in use"), target.restore(backup):
            pytest.fail("closing Landscape released the inspection lock")
    with target.restore(backup):
        pass
