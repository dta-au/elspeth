"""Review issues and private-copy decisions in the dedicated review namespace."""

from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from elspeth.contracts.payload_identity import ImportAcceptance, ShareGrant
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.payload_ledger.grants import HeldShare, ShareGrants
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root

_SNAPSHOT = b'{"id":"snapshot"}'
_DIGEST = sha256(_SNAPSHOT).hexdigest()
_FILES = tuple(f"object-{i}".encode() for i in range(6))
_COPY = sha256(b"verified destination").hexdigest()


def _deadline(db: LandscapeDB) -> datetime:
    with db.connection() as conn:
        return read_landscape_decision_time(conn) + timedelta(minutes=7)


def _issue(service: ShareGrants, *, scope: str = "import", grant_id: str | None = None) -> ShareGrant:
    return service.create(
        grant_id=grant_id or str(uuid4()), scope=scope, expires_at=_deadline(service.db), snapshot=_SNAPSHOT, files=_FILES
    )


def make_share(db: LandscapeDB, tmp_path: Path, *, scope: str = "import") -> tuple[ShareGrants, ShareGrant]:
    parent = provision_payload_root(db, tmp_path / "payloads")
    service = ShareGrants(db, provision_share_root(db, parent))
    return service, _issue(service, scope=scope)


def decide_import(
    service: ShareGrants, held: HeldShare, *, accept: bool, destination_id: str, manifest_hash: str
) -> ImportAcceptance | None:
    if accept:
        held.require_live()
        decision = held.accept_import(import_id=held.import_id, destination_id=destination_id, manifest_hash=manifest_hash)
    else:
        decision = None
    saved = service.resolve_import(held.grant, import_id=held.import_id, destination_id=destination_id, manifest_hash=manifest_hash)
    assert saved == decision
    return saved
