"""Payload admission for CLI and dependency runs.

The CLI never stages payload bytes. The orchestrator rechecks the store and
takes the source pin before it copies any source data.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import preflight_payload_root, provision_payload_root, require_ready_payload_root

if TYPE_CHECKING:
    from pathlib import Path

    from elspeth.contracts.payload_policy import RunPayloadPolicy
    from elspeth.core.config import ElspethSettings, PayloadStoreSettings
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.payload_store import FilesystemPayloadStore


def _root(settings: PayloadStoreSettings) -> Path:
    if settings.backend != "filesystem":
        raise PayloadBindingError(f"Unsupported payload store backend '{settings.backend}'. Only 'filesystem' is currently supported.")
    return settings.base_path.expanduser()


def payload_policy(settings: PayloadStoreSettings) -> RunPayloadPolicy:
    """CLI storage visibility is a deployment setting, independent of dialect."""
    from elspeth.contracts.payload_policy import RunPayloadPolicy

    return RunPayloadPolicy.for_storage(shared=settings.shared)


def ready_binding(db: LandscapeDB, settings: PayloadStoreSettings) -> PayloadBinding:
    """Recovery, followers and inspection must never provision a new store."""
    root = _root(settings)
    try:
        root.lstat()
    except FileNotFoundError as exc:
        raise PayloadBindingError(f"Payload directory not found: {root}. Select the registered payload directory.") from exc
    except OSError as exc:
        raise PayloadBindingError(f"Cannot inspect payload directory: {root}. Check the configured path and permissions.") from exc
    return require_ready_payload_root(db, root)


def check_live_destination(config: ElspethSettings, *, passphrase: str | None) -> None:
    """Refuse a wrong root before dependencies, probes or directory creation."""
    from elspeth.core.landscape.database import LandscapeDB

    root = _root(config.payload_store)
    with LandscapeDB.checked_existing_or_empty(config.landscape.url, passphrase=passphrase) as existing:
        preflight_payload_root(existing, root)


def check_source(db: LandscapeDB, settings: PayloadStoreSettings, *, source_run_id: str) -> None:
    """Check source eligibility before hooks, secrets or archived settings."""
    from elspeth.core.payload_ledger.inheritance import check_source_payloads

    check_source_payloads(db, binding=ready_binding(db, settings), source_run_id=source_run_id)


def open_run_store(db: LandscapeDB, config: ElspethSettings) -> FilesystemPayloadStore:
    """Recheck at execution. Only a new LIVE run may finish provisioning."""
    from elspeth.core.payload_store import FilesystemPayloadStore

    if config.run_mode is RunMode.LIVE:
        binding = provision_payload_root(db, _root(config.payload_store))
    else:
        binding = ready_binding(db, config.payload_store)
    return FilesystemPayloadStore.open_existing(binding)
