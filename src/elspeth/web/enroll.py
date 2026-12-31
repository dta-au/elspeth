"""Offline operator initialization for a fresh, single-host Web installation.

Run with python -m elspeth.web.enroll and the managed service's environment.
The operator must retain exclusive custody of all destinations. A failed
installation stays offline. This command never resumes or adopts a store.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from itertools import combinations
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import SchemaCompatibilityError
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.web.auth.local import initialize_local_auth_store
from elspeth.web.config import WebSettings, settings_from_env
from elspeth.web.landscape_access import open_landscape_db
from elspeth.web.local_store_admission import _sqlite_path, admit_local_stores
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema


def _database_path(url: str) -> Path:
    try:
        path = _sqlite_path(url)
    except ValueError as exc:
        raise ActivationError("Expected a local SQLite file") from exc
    if path is None:
        raise ActivationError("Expected a persistent SQLite database")
    return path


def _sync_directories(*directories: Path) -> None:
    """Persist new directory entries up to each filesystem root before activation."""
    synced: set[Path] = set()
    for directory in directories:
        for path in (directory, *directory.parents):
            if path in synced:
                break
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            synced.add(path)


def enroll(settings: WebSettings, target: ActivationTarget) -> None:
    """Publish ACTIVE only after all configured Web stores have been initialized and closed."""
    if sys.platform != "linux" or settings.deployment_target != "linux-systemd" or settings.deployment_state_mode != "sqlite-single":
        raise ActivationError("Enrollment requires a single-host Linux systemd installation with explicit sqlite-single state")
    landscape_url = settings.get_landscape_url()
    session_url = settings.get_session_db_url()
    landscape = _database_path(landscape_url)
    sessions = _database_path(session_url)
    payloads = settings.get_payload_store_path()
    blobs = settings.data_dir / "blobs"
    local_auth = settings.auth_provider == "local"
    databases = [landscape, sessions]
    if local_auth:
        databases.append(settings.data_dir / "auth.db")
    # SQLite creates and unlinks these siblings during normal operation.
    destinations = [payloads.resolve(), blobs]
    for database in databases:
        destinations.extend(database.with_name(database.name + suffix) for suffix in ("", "-wal", "-shm", "-journal"))
    for left, right in combinations(destinations, 2):
        if left.is_relative_to(right) or right.is_relative_to(left):
            raise ActivationError("Enrollment requires disjoint storage destinations")

    with target.provision(
        landscape_url,
        payloads,
        session_url=session_url,
        data_dir=settings.data_dir,
        local_auth=local_auth,
        fresh_only=True,
    ) as cold:
        for directory in (landscape.parent, sessions.parent, blobs):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open_landscape_db(settings, "sqlite-single") as db:
            parent = provision_payload_root(db, payloads)
            shares = provision_share_root(db, parent)
        library = FilesystemPayloadStore(parent.root / "library")
        engine = create_session_engine(session_url)
        try:
            initialize_session_schema(engine)
        finally:
            engine.dispose()
        if local_auth:
            initialize_local_auth_store(settings.data_dir / "auth.db")
        admit_local_stores(settings, require_current=True)
        _sync_directories(landscape.parent, sessions.parent, blobs, library.base_path)
        cold.bind(parent, shares)


def main() -> None:
    """Take the deployment pin and Web configuration only from the operator environment."""
    from elspeth.managed import activation_target

    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        target = activation_target()
        enroll(settings_from_env(), target)
    except (PayloadLedgerError, SchemaCompatibilityError, OSError, ValueError, RuntimeError, SQLAlchemyError, sqlite3.Error) as exc:
        parser.exit(1, f"Web enrollment failed ({type(exc).__name__}). Preserve the installation and check the operator configuration.\n")


if __name__ == "__main__":
    main()
