"""Contract tests for Composer effect snapshots."""

from uuid import uuid4

import pytest

from elspeth.contracts.composer_effect_receipts import EffectResultSnapshot, EffectSnapshotStatus
from elspeth.contracts.errors import AuditIntegrityError


def test_deleted_snapshot_accepts_null_hash_at_zero_size() -> None:
    blob_id = str(uuid4())
    snapshot = EffectResultSnapshot(blob_id, None, 0, "deleted")
    assert snapshot.to_dict() == {"blob_id": blob_id, "content_hash": None, "size_bytes": 0, "status": "deleted"}


@pytest.mark.parametrize(
    ("content_hash", "size_bytes", "status"),
    [
        pytest.param(None, 1, "deleted", id="null-hash-with-bytes"),
        pytest.param(None, 0, "ready", id="null-hash-on-ready"),
        pytest.param("G" * 64, 0, "deleted", id="invalid-hash"),
    ],
)
def test_snapshot_refuses_inconsistent_blob_metadata(content_hash: str | None, size_bytes: int, status: EffectSnapshotStatus) -> None:
    with pytest.raises(AuditIntegrityError, match="invalid blob metadata"):
        EffectResultSnapshot(str(uuid4()), content_hash, size_bytes, status)
